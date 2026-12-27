#!/usr/bin/env python3
"""Which 64-hex digests in an outgoing body have verified public provenance.

A SHA-256 digest is shaped exactly like an opaque hex credential, so the secret
filters hold it. This module is the single place that decides a digest is safe:
only when the guard itself fetched the record that published it, from a source
the owner allowlisted. Text in the body is a pointer, never evidence, and a
field name or label never clears anything.

Three parts, shared by every filter:
  * `configured_sources` reads the owner's allowlist (fail closed).
  * `verified_public_digests` (egress only) returns the digests proven public.
  * `mask_digests` hides exactly those digests, standing alone, from the
    detectors and returns how to put them back; `CLEARABLE_TYPES` names the
    only detections masking may remove.

Evidence today: a GitHub check run, cited in the body by URL, in an
allowlisted repository that is public (every record is read without credentials, so a
record only this host can see never counts), with the allowlisted check name, created by GitHub
Actions, whose own output states ``Assessment digest: <digest>`` in backticks, and whose
workflow run ran in that repository itself, on its default branch (a fork's pull request
is not the repository's pipeline). Anything else, any fetch error, a redirect, an oversized
answer, a spent time budget, or a missing or invalid allowlist clears nothing.

The allowlist is the config key `SUTANDO_VERIFIED_DIGEST_SOURCES`, declared in
`public_digest.manifest.json` beside this module and read per skills/MANIFEST.md:
env > that manifest's `config` > sutando config `egress.verified_digest_sources`.
The first tier that is set decides; a set tier that does not parse clears nothing.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional

DIGEST = re.compile(r"(?<![0-9A-Fa-f])[0-9a-f]{64}(?![0-9A-Fa-f])")
CHECK_RUN_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/"
    r"(?:runs|actions/runs/\d+/job)/(\d+)"
)
PUBLISHED_DIGEST = re.compile(r"Assessment digest: `([0-9a-f]{64})`")
CHECK_RUN_APP = "github-actions"
MAX_CITED_RUNS = 5
FETCH_TIMEOUT_S = 10
TOTAL_BUDGET_S = 15
MAX_LOOKUP_WORKERS = 4
GITHUB_API = "https://api.github.com/"
MAX_RESPONSE_BYTES = 1 << 20

# A digest is masked only as a whole token; next to a token character it may be part of a credential.
_TOKEN_CHAR = r"[A-Za-z0-9_+/=.-]"
CLEARABLE_TYPES = frozenset({"Hex High Entropy String", "Bare Hex Token"})

CONFIG_KEY = "SUTANDO_VERIFIED_DIGEST_SOURCES"
MANIFEST = Path(__file__).with_name("public_digest.manifest.json")
_REPO_SLUG = re.compile(r"^(?!\.{1,2}/)[A-Za-z0-9_.-]+/(?!\.{1,2}$)[A-Za-z0-9_.-]+$")

Fetch = Callable[[str, float], dict]


def _warn(message: str) -> None:
    print(f"[public-digest] {message}; no digest is released", file=sys.stderr)


def parse_sources(raw) -> Optional[tuple]:
    """((owner/repo lowercased, check name), ...) or None when `raw` is malformed in any way."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(raw, list):
        return None
    sources = []
    for entry in raw:
        if not isinstance(entry, dict) or set(entry) != {"repo", "check_name"}:
            return None
        repo, check = entry["repo"], entry["check_name"]
        if not (isinstance(repo, str) and _REPO_SLUG.match(repo)
                and isinstance(check, str) and check.strip()):
            return None
        sources.append((repo.lower(), check))
    return tuple(sources)


def _is_set(raw) -> bool:
    return raw is not None and not (isinstance(raw, str) and not raw.strip())


def _config_file_value(repo_root):
    if repo_root is None:
        return None
    try:
        from sutando_config import load_config
    except ImportError:
        return None  # packaged install: only env and manifest apply
    return (load_config(Path(repo_root)).get("egress") or {}).get("verified_digest_sources")


def configured_sources(repo_root=None, environ: Optional[Mapping[str, str]] = None,
                       manifest: Path = MANIFEST) -> tuple:
    """The owner's allowlist, read env > manifest > config file; () when unset, invalid or unreadable."""
    env = os.environ if environ is None else environ
    try:
        tiers = (
            ("env", lambda: env.get(CONFIG_KEY)),
            ("manifest", lambda: (json.loads(Path(manifest).read_text(encoding="utf-8"))
                                  .get("config") or {}).get(CONFIG_KEY)),
            ("config file", lambda: _config_file_value(repo_root)),
        )
        for tier, read in tiers:
            raw = read()
            if not _is_set(raw):
                continue
            sources = parse_sources(raw)
            if sources is None:
                _warn(f"{CONFIG_KEY} from the {tier} is invalid")
                return ()
            return sources
    except Exception as exc:  # noqa: BLE001 - an unreadable allowlist is an empty one
        _warn(f"{CONFIG_KEY} could not be read ({type(exc).__name__})")
    return ()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an error: the answer must come from the URL that was asked."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)
# A worker abandoned at the budget holds its slot until it ends, so stalled lookups cannot pile up threads.
_LOOKUP_SLOTS = threading.BoundedSemaphore(MAX_LOOKUP_WORKERS)


def anonymous_fetch(api_path: str, timeout: float = FETCH_TIMEOUT_S) -> dict:
    """GET one GitHub API path with no credentials, so only what anyone can read is returned."""
    request = urllib.request.Request(GITHUB_API + api_path, headers={
        "Accept": "application/vnd.github+json", "User-Agent": "sutando-egress-guard"})
    with _OPENER.open(request, timeout=timeout) as response:
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("response exceeds the size cap")
    return json.loads(raw)


def _is_public_repo(record, owner: str, name: str) -> bool:
    """Only an explicit public record counts; a missing or odd field is not public."""
    return (isinstance(record, dict) and record.get("private") is False
            and record.get("visibility") == "public"
            and str(record.get("full_name") or "").lower() == f"{owner}/{name}".lower())


def _published_digests(run: dict, owner: str, name: str, check: str) -> set:
    if not isinstance(run, dict) or run.get("name") != check:
        return set()
    if (run.get("app") or {}).get("slug") != CHECK_RUN_APP:
        return set()
    html_url = str(run.get("html_url") or "").lower()
    if not html_url.startswith(f"https://github.com/{owner}/{name}/".lower()):
        return set()
    output = run.get("output") or {}
    text = "\n".join(str(output.get(k) or "") for k in ("title", "summary", "text"))
    return set(PUBLISHED_DIGEST.findall(text))


def _suite_id(run: dict):
    suite = (run.get("check_suite") or {}).get("id")
    return suite if isinstance(suite, int) and not isinstance(suite, bool) and suite > 0 else None


def _same_repo_pulls(pulls) -> bool:
    """True when every listed pull request has its head in the base repository."""
    if not isinstance(pulls, list):
        return False
    for pull in pulls:
        head, base = pull["head"]["repo"]["id"], pull["base"]["repo"]["id"]
        if head is None or head != base:
            return False
    return True


def _ran_on_default_branch(run: dict, listing, repo: dict, owner: str, name: str) -> bool:
    """The check run's one workflow run ran in this repository, on its default branch."""
    slug, branch = f"{owner}/{name}".lower(), repo.get("default_branch")
    runs = listing.get("workflow_runs") if isinstance(listing, dict) else None
    if not (isinstance(branch, str) and branch and isinstance(runs, list) and len(runs) == 1):
        return False
    workflow = runs[0]
    # A fork's pull request keeps the fork's branch name, so the head repository is checked too.
    homes = [str(workflow[key]["full_name"]).lower() for key in ("repository", "head_repository")]
    return (workflow.get("check_suite_id") == _suite_id(run) and bool(run.get("head_sha"))
            and workflow.get("head_sha") == run.get("head_sha")
            and workflow.get("head_branch") == branch and homes == [slug, slug]
            and _same_repo_pulls(run.get("pull_requests"))
            and _same_repo_pulls(workflow.get("pull_requests")))


def _verify(cited, allowed: dict, fetch: Fetch, deadline: float) -> set:
    """Digests the cited runs published; any lookup that fails, or starts past `deadline`, adds none."""
    def get(path: str):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("lookup budget spent")
        return fetch(path, min(FETCH_TIMEOUT_S, remaining))

    verified: set = set()
    repos: dict = {}
    for owner, name, run_id in cited:
        slug = f"{owner}/{name}".lower()
        try:
            if slug not in repos:
                repos[slug] = get(f"repos/{owner}/{name}")
            if not _is_public_repo(repos[slug], owner, name):
                continue
            run = get(f"repos/{owner}/{name}/check-runs/{run_id}")
            published = set()
            for check in allowed[slug]:
                published |= _published_digests(run, owner, name, check)
            suite = _suite_id(run) if published else None
            if suite is None:
                continue
            listing = get(f"repos/{owner}/{name}/actions/runs?check_suite_id={suite}")
            if _ran_on_default_branch(run, listing, repos[slug], owner, name):
                verified |= published
        except Exception:  # noqa: BLE001 - an unreadable or malformed record releases nothing
            continue
    return verified


def verified_public_digests(body: str, sources: Iterable, fetch: Fetch = anonymous_fetch) -> frozenset:
    """Digests in `body` that a cited, allowlisted check run in a public repository itself published.

    Returns within TOTAL_BUDGET_S: the lookups run on a worker that is abandoned, releasing nothing, at the budget.
    With MAX_LOOKUP_WORKERS workers still running, it starts none and releases nothing.
    """
    allowed = {}
    for repo, check in sources or ():
        allowed.setdefault(str(repo).lower(), set()).add(check)
    candidates = set(DIGEST.findall(body or ""))
    if not allowed or not candidates:
        return frozenset()
    cited = [c for c in list(dict.fromkeys(CHECK_RUN_URL.findall(body)))[:MAX_CITED_RUNS]
             if f"{c[0]}/{c[1]}".lower() in allowed]
    if not cited:
        return frozenset()
    if not _LOOKUP_SLOTS.acquire(blocking=False):
        _warn("too many digest lookups are still running")
        return frozenset()
    done: list = []
    deadline = time.monotonic() + TOTAL_BUDGET_S

    def work():
        try:
            done.append(_verify(cited, allowed, fetch, deadline))
        finally:
            _LOOKUP_SLOTS.release()

    worker = threading.Thread(target=work, name="public-digest-lookup", daemon=True)
    try:
        worker.start()
    except RuntimeError:  # no thread could be started
        _LOOKUP_SLOTS.release()
        return frozenset()
    worker.join(TOTAL_BUDGET_S)
    return frozenset(done[0] & candidates) if done else frozenset()


def mask_digests(text: str, digests: Iterable[str]):
    """Return (masked text, restore) with each verified digest swapped for a placeholder.

    Only a digest standing alone as a token is masked: one joined to other token
    characters (`ghp_<digest>`, `<digest>.x`) stays visible to every detector.
    Returns the text unchanged when a placeholder already occurs in it, so a
    body cannot pre-plant one to have arbitrary text substituted back.
    """
    pairs = [(f"verified-public-digest-{i}-end", d)
             for i, d in enumerate(sorted(set(digests or ())))]
    if not pairs or any(p in text for p, _ in pairs):
        return text, (lambda redacted: redacted)
    masked = text
    for placeholder, digest in pairs:
        masked = re.sub(rf"(?<!{_TOKEN_CHAR}){digest}(?!{_TOKEN_CHAR}*[A-Za-z0-9_+/=-])",
                        placeholder, masked)

    def restore(redacted: str) -> str:
        for placeholder, digest in pairs:
            redacted = redacted.replace(placeholder, digest)
        return redacted

    return masked, restore
