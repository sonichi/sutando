#!/usr/bin/env python3
"""A 64-hex digest is released only on verified public provenance (#6296).

Drives the real chat filter and the real Team result guard. The GitHub fetch is
the only stub: it stands in for the check run the guard would read itself.

Positive controls must stay held: a vendor token, an unverified 64-hex value,
a token under a digest label, a real 64-hex secret, and a verified digest whose
check run is not allowlisted, has another name, another author app, does
not state that digest, or did not run on the repository's own default branch.

Run: python3 tests/egress-public-digest-provenance.test.py
"""

import hashlib
import importlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))

import secret_scanner
from chat_secret_filter import filter_chat_secrets
from policy.egress import public_digest
from policy.egress.result import TeamResultLeakError, guard_result_for_tier, scan_team_result

OWNER, NAME, CHECK = "example-org", "example-repo", "behavior-review-package"
SOURCES = ((f"{OWNER}/{NAME}", CHECK),)
RUN_ID = "424242"
RUN_URL = f"https://github.com/{OWNER}/{NAME}/runs/{RUN_ID}"
DIGEST = hashlib.sha256(b"public reproducible assessment fixture; not a credential").hexdigest()
OTHER_HEX = hashlib.sha256(b"an unrelated 64-hex value nobody published").hexdigest()
# Assembled at runtime so no literal token sits in the source tree.
VENDOR_TOKEN = "ghp" + "_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0"


SUITE_ID, HEAD_SHA, REPO_ID = 777, "c0ffee" * 6 + "c0ff", 11
_KEEP = object()


def pull(head_repo=REPO_ID, base_repo=REPO_ID):
    return {"head": {"repo": {"id": head_repo}}, "base": {"repo": {"id": base_repo}}}


def run_record(digest=DIGEST, name=CHECK, app="github-actions", owner=OWNER, repo=NAME,
               summary=None, suite=SUITE_ID, head_sha=HEAD_SHA, pulls=_KEEP):
    return {
        "name": name,
        "app": {"slug": app},
        "html_url": f"https://github.com/{owner}/{repo}/runs/{RUN_ID}",
        "output": {"summary": f"Assessment digest: `{digest}`" if summary is None else summary,
                   "text": ""},
        "head_sha": head_sha,
        "check_suite": {"id": suite},
        "pull_requests": [] if pulls is _KEEP else pulls,
    }


def repo_record(private=False, visibility="public", owner=OWNER, repo=NAME, default_branch="main"):
    return {"full_name": f"{owner}/{repo}", "private": private, "visibility": visibility,
            "default_branch": default_branch}


def workflow_listing(branch="main", head_repo=f"{OWNER}/{NAME}", repo=f"{OWNER}/{NAME}",
                     suite=SUITE_ID, head_sha=HEAD_SHA, pulls=_KEEP, runs=1):
    run = {"check_suite_id": suite, "head_sha": head_sha, "head_branch": branch,
           "repository": {"full_name": repo}, "head_repository": {"full_name": head_repo},
           "pull_requests": [] if pulls is _KEEP else pulls}
    return {"total_count": runs, "workflow_runs": [dict(run) for _ in range(runs)]}


REPO_PATH = f"repos/{OWNER}/{NAME}"
RUN_PATH = f"{REPO_PATH}/check-runs/{RUN_ID}"
WORKFLOW_PATH = f"{REPO_PATH}/actions/runs?check_suite_id={SUITE_ID}"
ALL_PATHS = [REPO_PATH, RUN_PATH, WORKFLOW_PATH]


class Fetch:
    """Answers the repository path with `repo`, a check-run path with `record` (or `runs[path]`)
    and the workflow-run lookup with `workflow`; records each path and the timeout it was given."""

    def __init__(self, record=None, error=None, repo=None, repo_error=None, workflow=None,
                 workflow_error=None, runs=None):
        self.record, self.error, self.calls = record or run_record(), error, []
        self.repo, self.repo_error = repo or repo_record(), repo_error
        self.workflow, self.workflow_error = workflow or workflow_listing(), workflow_error
        self.runs, self.timeouts = runs, []

    def __call__(self, path, timeout=None):
        self.calls.append(path)
        self.timeouts.append(timeout)
        if "/actions/runs?" in path:
            if self.workflow_error:
                raise self.workflow_error
            return self.workflow
        if "/check-runs/" not in path:
            if self.repo_error:
                raise self.repo_error
            return self.repo
        if self.error:
            raise self.error
        return self.record if self.runs is None else self.runs[path]


class FakeResponse:
    """A response whose `read(n)` honours `n`, as a socket does."""

    def __init__(self, raw):
        self.raw = raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n=-1):
        return self.raw if n is None or n < 0 else self.raw[:n]


def review_body(value=DIGEST, cite=True, extra=""):
    block = json.dumps({"assessment_digest": value, "verdict": "review complete"}, indent=2)
    cited = f"Package check run: {RUN_URL}\n" if cite else ""
    return f"Review complete.\n{cited}```behavior-review\n{block}\n```\n{extra}"


def guard(body, fetch=None, sources=SOURCES):
    return scan_team_result(body, REPO, digest_sources=sources, digest_fetch=fetch or Fetch())


class FullScanner(unittest.TestCase):
    def test_detect_secrets_is_active(self):
        # Without the library the false positive this file pins cannot occur.
        self.assertTrue(secret_scanner.DETECT_SECRETS_ACTIVE)


class TheFalsePositive(unittest.TestCase):
    def test_unverified_digest_is_still_held_today(self):
        self.assertIn("Hex High Entropy String", filter_chat_secrets(review_body()).secret_types)
        with self.assertRaises(TeamResultLeakError):
            guard(review_body(), sources=())

    def test_verified_digest_is_delivered_unchanged(self):
        body = review_body()
        self.assertEqual(guard(body), body)

    def test_filter_clears_only_the_verified_digest_and_restores_it(self):
        body = review_body()
        result = filter_chat_secrets(body, public_digests=frozenset({DIGEST}))
        self.assertEqual(result.secret_types, ())
        self.assertEqual(result.text, body)

    def test_whole_line_bare_digest_is_cleared_through_the_same_helper(self):
        body = f"{RUN_URL}\n{DIGEST}\n"
        self.assertIn("Bare Hex Token", filter_chat_secrets(body).secret_types)
        self.assertEqual(guard(body), body)

    def test_job_url_form_is_accepted(self):
        body = review_body().replace(RUN_URL, f"https://github.com/{OWNER}/{NAME}/actions/runs/9/job/{RUN_ID}")
        self.assertEqual(guard(body), body)


class PositiveControls(unittest.TestCase):
    def assertHeld(self, body, fetch=None, sources=SOURCES):
        with self.assertRaises(TeamResultLeakError) as held:
            guard(body, fetch, sources)
        return str(held.exception)

    def test_vendor_token_beside_a_verified_digest(self):
        reason = self.assertHeld(review_body(extra=f"token: {VENDOR_TOKEN}\n"))
        self.assertIn("GitHub Token", reason)
        self.assertNotIn("Hex High Entropy String", reason)  # the digest itself was cleared

    def test_verified_digest_inside_a_vendor_token(self):
        self.assertIn("GitHub Token", self.assertHeld(review_body(extra=f"token: ghp_{DIGEST}\n")))

    def test_masking_never_removes_a_non_hex_detection(self):
        # ':' is a token boundary, so the digest is masked; the Telegram match it completed must stand.
        body = review_body(extra=f"bot: 12345678:{DIGEST}\n")
        self.assertIn("Telegram Bot Token", filter_chat_secrets(body).secret_types)
        result = filter_chat_secrets(body, public_digests=frozenset({DIGEST}))
        self.assertIn("Telegram Bot Token", result.secret_types)
        self.assertIn("Telegram Bot Token", self.assertHeld(body))

    def test_unverified_64_hex(self):
        self.assertHeld(review_body(value=OTHER_HEX))

    def test_token_under_a_misleading_digest_label(self):
        self.assertHeld(review_body(value=VENDOR_TOKEN))

    def test_real_64_hex_secret_beside_a_verified_digest(self):
        body = review_body(extra=json.dumps({"api_key": OTHER_HEX}) + "\n")
        self.assertIn("Hex High Entropy String", self.assertHeld(body))
        self.assertEqual(guard(review_body()), review_body())  # held for the secret alone

    def test_no_cited_run(self):
        fetch = Fetch()
        self.assertHeld(review_body(cite=False), fetch)
        self.assertEqual(fetch.calls, [])

    def test_repository_not_allowlisted(self):
        fetch = Fetch()
        self.assertHeld(review_body(), fetch, sources=(("someone/else", CHECK),))
        self.assertEqual(fetch.calls, [])

    def test_empty_allowlist_is_the_default_and_clears_nothing(self):
        self.assertEqual(public_digest.configured_sources(REPO, environ={}), ())
        with self.assertRaises(TeamResultLeakError):
            scan_team_result(review_body(), REPO, digest_fetch=Fetch())

    def test_run_with_another_name(self):
        self.assertHeld(review_body(), Fetch(run_record(name="anything-else")))

    def test_run_not_created_by_github_actions(self):
        self.assertHeld(review_body(), Fetch(run_record(app="some-app")))

    def test_run_from_another_repository(self):
        self.assertHeld(review_body(), Fetch(run_record(repo="other-repo")))

    def test_run_that_published_a_different_digest(self):
        self.assertHeld(review_body(), Fetch(run_record(digest=OTHER_HEX)))

    def test_fetch_failure_fails_closed(self):
        self.assertHeld(review_body(), Fetch(error=OSError("offline")))


class Masking(unittest.TestCase):
    def test_digest_inside_a_longer_hex_run_is_not_masked(self):
        body = f'{{"k": "{DIGEST}{OTHER_HEX}"}}'
        masked, _ = public_digest.mask_digests(body, {DIGEST})
        self.assertEqual(masked, body)

    def test_digest_joined_to_other_token_characters_is_not_masked(self):
        for body in (f"ghp_{DIGEST}", f"x{DIGEST}", f".{DIGEST}", f"{DIGEST}.x", f"{DIGEST}=",
                     f"{DIGEST}_k", f"/{DIGEST}"):
            with self.subTest(body=body):
                self.assertEqual(public_digest.mask_digests(body, {DIGEST})[0], body)

    def test_standalone_digest_is_masked(self):
        for body in (f'"{DIGEST}"', f"`{DIGEST}`", f"sha256:{DIGEST}", f"{DIGEST}.", f"{DIGEST}\n"):
            with self.subTest(body=body):
                self.assertNotIn(DIGEST, public_digest.mask_digests(body, {DIGEST})[0])

    def test_preplanted_placeholder_disables_masking(self):
        body = f'{{"k": "{DIGEST}"}} verified-public-digest-0-end'
        masked, _ = public_digest.mask_digests(body, {DIGEST})
        self.assertEqual(masked, body)

    def test_clean_body_never_fetches(self):
        fetch = Fetch()
        self.assertEqual(guard(f"All good. {RUN_URL}", fetch), f"All good. {RUN_URL}")
        self.assertEqual(fetch.calls, [])


class HelperContract:
    """Run against the src module and its vendored ag2-sparrow copy."""

    mod = None

    def test_verifies_only_a_published_cited_digest(self):
        body = review_body()
        self.assertEqual(self.mod.verified_public_digests(body, SOURCES, Fetch()), {DIGEST})
        self.assertEqual(self.mod.verified_public_digests(body, (), Fetch()), frozenset())
        rejected = [Fetch(run_record(app="x")), Fetch(run_record(name="x")),
                    Fetch(run_record(repo="x")), Fetch(run_record(digest=OTHER_HEX)),
                    Fetch(record=["not", "a", "run"]), Fetch(error=OSError("offline"))]
        for fetch in rejected:
            self.assertEqual(self.mod.verified_public_digests(body, SOURCES, fetch), frozenset())
        for other in (review_body(cite=False), "no digest here " + RUN_URL):
            self.assertEqual(self.mod.verified_public_digests(other, SOURCES, Fetch()), frozenset())
        self.assertEqual(self.mod.verified_public_digests(
            body, (("someone/else", CHECK),), Fetch()), frozenset())

    def test_mask_round_trips(self):
        body = f'{{"k": "{DIGEST}"}}'
        masked, restore = self.mod.mask_digests(body, {DIGEST})
        self.assertNotIn(DIGEST, masked)
        self.assertEqual(restore(masked), body)
        planted = body + " verified-public-digest-0-end"
        unchanged, keep = self.mod.mask_digests(planted, {DIGEST})
        self.assertEqual((unchanged, keep("x")), (planted, "x"))

    def test_manifest_declares_the_key_empty(self):
        manifest = json.loads(self.mod.MANIFEST.read_text(encoding="utf-8"))
        self.assertEqual(manifest["config"], {self.mod.CONFIG_KEY: ""})

    def sources(self, env=None, manifest_value="", config=None, config_error=None):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "m.json"
            manifest.write_text(json.dumps({"config": {self.mod.CONFIG_KEY: manifest_value}}))
            loaded = mock.patch("sutando_config.load_config", side_effect=config_error,
                                return_value={"egress": {"verified_digest_sources": config}}
                                if config is not None else {})
            with loaded:
                return self.mod.configured_sources(REPO, environ=env or {}, manifest=manifest)

    def test_each_tier_is_read(self):
        entry = [{"repo": "Example-Org/Example-Repo", "check_name": CHECK}]
        self.assertEqual(self.sources(env={self.mod.CONFIG_KEY: json.dumps(entry)}), SOURCES)
        self.assertEqual(self.sources(manifest_value=entry), SOURCES)
        self.assertEqual(self.sources(manifest_value=json.dumps(entry)), SOURCES)
        self.assertEqual(self.sources(config=entry), SOURCES)
        self.assertEqual(self.sources(), ())

    def test_first_set_tier_wins(self):
        other = [{"repo": "someone/else", "check_name": CHECK}]
        mine = [{"repo": f"{OWNER}/{NAME}", "check_name": CHECK}]
        self.assertEqual(self.sources(env={self.mod.CONFIG_KEY: json.dumps(mine)},
                                      manifest_value=other, config=other), SOURCES)
        self.assertEqual(self.sources(manifest_value=mine, config=other), SOURCES)
        self.assertEqual(self.sources(env={self.mod.CONFIG_KEY: "[]"}, config=mine), ())
        self.assertEqual(self.sources(env={self.mod.CONFIG_KEY: "  "}, config=mine), SOURCES)

    def test_invalid_config_fails_closed_without_falling_through(self):
        good = [{"repo": f"{OWNER}/{NAME}", "check_name": CHECK}]
        for bad in ("not json", "{}", '"x"',
                    json.dumps(good + [{"repo": "", "check_name": CHECK}]),
                    json.dumps(good + ["a/b"]), json.dumps(good + [{"repo": "a/b"}]),
                    json.dumps([{"repo": "a/b"}]),
                    json.dumps([{"repo": "a/b", "check_name": CHECK, "extra": 1}]),
                    json.dumps([{"repo": "../b", "check_name": CHECK}]),
                    json.dumps([{"repo": "a/..", "check_name": CHECK}]),
                    json.dumps([{"repo": "a/b/c", "check_name": CHECK}]),
                    json.dumps([{"repo": "a/b", "check_name": " "}]),
                    json.dumps(["a/b"])):
            with self.subTest(bad=bad):
                self.assertEqual(self.sources(env={self.mod.CONFIG_KEY: bad}, config=good), ())
        self.assertEqual(self.sources(config="x"), ())
        self.assertEqual(self.sources(config_error=RuntimeError("bad json")), ())

    def test_unreadable_manifest_fails_closed(self):
        self.assertEqual(self.mod.configured_sources(
            REPO, environ={}, manifest=Path(tempfile.gettempdir()) / "absent-manifest.json"), ())

    def test_packaged_install_without_sutando_config_reads_env(self):
        entry = json.dumps([{"repo": f"{OWNER}/{NAME}", "check_name": CHECK}])
        with mock.patch.dict(sys.modules, {"sutando_config": None}):
            self.assertEqual(self.mod.configured_sources(None, environ={self.mod.CONFIG_KEY: entry}),
                             SOURCES)
            self.assertEqual(self.mod.configured_sources(REPO, environ={}), ())

    def test_anonymous_fetch_sends_no_credentials(self):
        with mock.patch.object(self.mod._OPENER, "open",
                               return_value=FakeResponse(b'{"name": "x"}')) as opened:
            self.assertEqual(self.mod.anonymous_fetch("repos/a/b/check-runs/1"), {"name": "x"})
        request = opened.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.github.com/repos/a/b/check-runs/1")
        self.assertFalse(request.has_header("Authorization"))

    def test_every_request_carries_a_timeout_of_at_most_ten_seconds(self):
        with mock.patch.object(self.mod._OPENER, "open", return_value=FakeResponse(b"{}")) as opened:
            self.mod.anonymous_fetch("repos/a/b")
            self.assertEqual(opened.call_args.kwargs, {"timeout": 10})
            self.mod.anonymous_fetch("repos/a/b", 2.5)
            self.assertEqual(opened.call_args.kwargs, {"timeout": 2.5})
        fetch = Fetch()
        self.assertEqual(self.mod.verified_public_digests(review_body(), SOURCES, fetch), {DIGEST})
        self.assertEqual(len(fetch.timeouts), 3)
        for timeout in fetch.timeouts:
            self.assertTrue(0 < timeout <= 10, timeout)

    def test_answer_over_the_size_cap_is_rejected(self):
        cap = self.mod.MAX_RESPONSE_BYTES
        self.assertEqual(cap, 1 << 20)
        answer = json.dumps(repo_record()).encode()
        for size, accepted in ((cap, True), (cap + 1, False)):
            # Valid JSON padded with whitespace: only the size differs, and a cut copy still parses.
            raw = answer + b" " * (size - len(answer))
            with self.subTest(size=size), \
                    mock.patch.object(self.mod._OPENER, "open", return_value=FakeResponse(raw)):
                if accepted:
                    self.assertEqual(self.mod.anonymous_fetch(REPO_PATH), repo_record())
                    continue
                with self.assertRaises(ValueError):
                    self.mod.anonymous_fetch(REPO_PATH)
                self.assertEqual(self.mod.verified_public_digests(
                    review_body(), SOURCES, self.mod.anonymous_fetch), frozenset())

    def test_redirect_is_not_followed(self):
        import http.server
        import urllib.error
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                moved = self.path != "/final"
                body = b"" if moved else json.dumps(repo_record()).encode()
                self.send_response(int(self.path[1:4]) if moved else 200)
                if moved:
                    self.send_header("Location", "/final")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with mock.patch.object(self.mod, "GITHUB_API", f"http://127.0.0.1:{server.server_port}/"):
            self.assertEqual(self.mod.anonymous_fetch("final"), repo_record())  # the server works
            for status in (301, 302, 303, 307, 308):
                with self.subTest(status=status):
                    with self.assertRaises(urllib.error.HTTPError) as refused:
                        self.mod.anonymous_fetch(str(status))
                    self.assertEqual(refused.exception.code, status)
        self.assertEqual(seen, ["/final", "/301", "/302", "/303", "/307", "/308"])

    def test_only_the_first_five_cited_runs_are_read(self):
        self.assertEqual(self.mod.MAX_CITED_RUNS, 5)
        silent = run_record(summary="nothing published")
        for publisher, released in ((5, {DIGEST}), (6, frozenset())):
            paths = {f"{REPO_PATH}/check-runs/{i}": run_record() if i == publisher else silent
                     for i in range(1, 7)}
            cites = "".join(f"https://github.com/{OWNER}/{NAME}/runs/{i}\n" for i in range(1, 7))
            with self.subTest(publisher=publisher):
                fetch = Fetch(runs=paths)
                self.assertEqual(self.mod.verified_public_digests(
                    review_body(cite=False, extra=cites), SOURCES, fetch), released)
                read = [c for c in fetch.calls if "/check-runs/" in c]
                self.assertEqual(read, list(paths)[:5])  # the sixth cited run is never fetched
                self.assertEqual(fetch.calls.count(REPO_PATH), 1)  # one visibility read per repository

    def test_only_the_marked_digest_line_is_evidence(self):
        for summary in (DIGEST, f"`{DIGEST}`", f"digest: `{DIGEST}`", f"sha256:{DIGEST}",
                        f"Assessment digest: {DIGEST}", f"assessment digest: `{DIGEST}`",
                        f"Assessment digest: `{DIGEST}0`", f"Assessment digest:\n`{DIGEST}`"):
            with self.subTest(summary=summary):
                self.assertEqual(self.mod.verified_public_digests(
                    review_body(), SOURCES, Fetch(run_record(summary=summary))), frozenset())
        marked = f"Built.\nAssessment digest: `{DIGEST}`\nOther hash: `{OTHER_HEX}`"
        both = review_body(extra=f"{OTHER_HEX}\n")
        self.assertEqual(self.mod.verified_public_digests(
            both, SOURCES, Fetch(run_record(summary=marked))), {DIGEST})

    def test_only_a_run_on_the_repositorys_own_default_branch_counts(self):
        body = review_body()
        accepted = [Fetch(), Fetch(record=run_record(pulls=[pull()]), workflow=workflow_listing(pulls=[pull()])),
                    Fetch(repo=repo_record(default_branch="trunk"), workflow=workflow_listing(branch="trunk"))]
        for fetch in accepted:
            self.assertEqual(self.mod.verified_public_digests(body, SOURCES, fetch), {DIGEST})
            self.assertEqual(fetch.calls, ALL_PATHS)
        rejected = {
            "another branch": Fetch(workflow=workflow_listing(branch="feature")),
            "the default branch is not main": Fetch(repo=repo_record(default_branch="trunk")),
            "no default branch": Fetch(repo=repo_record(default_branch=None)),
            "no branch": Fetch(workflow=workflow_listing(branch=None)),
            "a fork's branch of the same name": Fetch(workflow=workflow_listing(head_repo=f"someone/{NAME}")),
            "no head repository": Fetch(workflow=workflow_listing(head_repo=None)),
            "a workflow run of another repository": Fetch(workflow=workflow_listing(repo="someone/else")),
            "a fork pull request on the check run": Fetch(record=run_record(pulls=[pull(head_repo=12)])),
            "a fork pull request on the workflow run": Fetch(
                workflow=workflow_listing(pulls=[pull(), pull(head_repo=12)])),
            "a pull request with no head repository": Fetch(record=run_record(pulls=[pull(None, None)])),
            "a malformed pull request": Fetch(record=run_record(pulls=[{"head": None}])),
            "pull requests missing": Fetch(record=run_record(pulls=None)),
            "workflow pull requests missing": Fetch(workflow=workflow_listing(pulls=None)),
            "another check suite": Fetch(workflow=workflow_listing(suite=SUITE_ID + 1)),
            "another commit": Fetch(workflow=workflow_listing(head_sha="f" * 40)),
            "no commit": Fetch(record=run_record(head_sha=None), workflow=workflow_listing(head_sha=None)),
            "no workflow run": Fetch(workflow=workflow_listing(runs=0)),
            "two workflow runs": Fetch(workflow=workflow_listing(runs=2)),
            "a malformed listing": Fetch(workflow=["not", "a", "listing"]),
            "a malformed workflow run": Fetch(workflow={"workflow_runs": ["x"]}),
            "an unreadable workflow run": Fetch(workflow_error=OSError("offline")),
        }
        for why, fetch in rejected.items():
            with self.subTest(why=why):
                self.assertEqual(self.mod.verified_public_digests(body, SOURCES, fetch), frozenset())
                self.assertEqual(fetch.calls, ALL_PATHS)
        for suite in (None, "777", True, 0, -1, "1&per_page=100"):
            with self.subTest(suite=suite):
                fetch = Fetch(record=run_record(suite=suite), workflow=workflow_listing(suite=suite))
                self.assertEqual(self.mod.verified_public_digests(body, SOURCES, fetch), frozenset())
                self.assertEqual(fetch.calls, [REPO_PATH, RUN_PATH])  # nothing is asked with that id

    def test_lookups_stop_at_the_total_time_budget(self):
        self.assertEqual(self.mod.TOTAL_BUDGET_S, 15)
        body = review_body()
        for now, calls, last in (([0.0, 0.0, 6.0, 12.5], ALL_PATHS, 2.5),   # 2.5 s left of 15
                                 ([0.0, 0.0, 6.0, 15.0], ALL_PATHS[:2], 9.0),
                                 ([0.0, 15.0], [], None), ([0.0, 99.0], [], None)):
            with self.subTest(now=now):
                fetch, clock = Fetch(), iter(now)
                with mock.patch.object(self.mod.time, "monotonic", lambda: next(clock)):
                    found = self.mod.verified_public_digests(body, SOURCES, fetch)
                self.assertEqual(fetch.calls, calls)
                self.assertEqual(found, {DIGEST} if calls == ALL_PATHS else frozenset())
                self.assertEqual(fetch.timeouts[-1] if calls else None, last)

    def test_the_caller_waits_no_longer_than_the_budget(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def stalled(path, timeout=None):
            release.wait(20)  # a lookup that ignores its own timeout
            return Fetch()(path)

        with mock.patch.object(self.mod, "TOTAL_BUDGET_S", 0.3):
            started = time.monotonic()
            found = self.mod.verified_public_digests(review_body(), SOURCES, stalled)
            waited = time.monotonic() - started
        self.assertEqual(found, frozenset())
        self.assertLess(waited, 5)

    def test_lookup_workers_are_capped_and_a_finished_worker_frees_its_slot(self):
        self.assertEqual(self.mod.MAX_LOOKUP_WORKERS, 4)
        release, entered, body = threading.Event(), threading.Semaphore(0), review_body()
        self.addCleanup(release.set)

        def stalled(path, timeout=None):
            entered.release()
            release.wait(20)
            raise OSError("stalled")

        def lookup_threads():
            return [t for t in threading.enumerate() if t.name == "public-digest-lookup"]

        deadline = time.monotonic() + 10  # workers left by earlier tests end first
        while lookup_threads() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(lookup_threads(), [])
        with mock.patch.object(self.mod, "TOTAL_BUDGET_S", 0.05):
            for _ in range(4):
                self.assertEqual(self.mod.verified_public_digests(body, SOURCES, stalled), frozenset())
                self.assertTrue(entered.acquire(timeout=5))
        workers = lookup_threads()
        self.assertEqual(len(workers), 4)
        self.assertTrue(all(t.daemon for t in workers))
        refused = Fetch()
        with mock.patch.object(self.mod.threading, "Thread") as started:
            self.assertEqual(self.mod.verified_public_digests(body, SOURCES, refused), frozenset())
        started.assert_not_called()
        self.assertEqual(refused.calls, [])
        self.assertEqual(len(lookup_threads()), 4)
        if self.mod is public_digest:  # the source guard shares these slots: the result is withheld
            with self.assertRaises(TeamResultLeakError):
                guard(body, Fetch())
        release.set()
        for worker in workers:
            worker.join(5)
        self.assertEqual(lookup_threads(), [])
        for _ in range(6):  # every slot is free again, and a finished lookup returns its own
            self.assertEqual(self.mod.verified_public_digests(body, SOURCES, Fetch()), {DIGEST})

    def test_a_worker_that_cannot_start_returns_its_slot(self):
        with mock.patch.object(self.mod.threading.Thread, "start", side_effect=RuntimeError("no threads")):
            for _ in range(6):
                self.assertEqual(self.mod.verified_public_digests(review_body(), SOURCES, Fetch()),
                                 frozenset())
        self.assertEqual(self.mod.verified_public_digests(review_body(), SOURCES, Fetch()), {DIGEST})

    def test_only_an_explicitly_public_repository_counts(self):
        body = review_body()
        self.assertEqual(self.mod.verified_public_digests(body, SOURCES, Fetch()), {DIGEST})
        for repo in (repo_record(private=True, visibility="private"), repo_record(private=True),
                     repo_record(visibility="internal"), repo_record(visibility=None),
                     {"full_name": f"{OWNER}/{NAME}", "visibility": "public"},
                     {"full_name": f"{OWNER}/{NAME}", "private": None, "visibility": "public"},
                     repo_record(repo="other-repo"), ["not", "a", "repo"]):
            with self.subTest(repo=repo):
                fetch = Fetch(repo=repo)
                self.assertEqual(self.mod.verified_public_digests(body, SOURCES, fetch), frozenset())
                self.assertEqual(fetch.calls, [REPO_PATH])  # the run is never read

    def test_unknown_visibility_releases_nothing(self):
        import urllib.error
        for error in (urllib.error.HTTPError("u", 403, "rate limited", {}, None),
                      urllib.error.HTTPError("u", 404, "not found", {}, None),
                      urllib.error.URLError("offline"), ValueError("bad json")):
            with self.subTest(error=error):
                fetch = Fetch(repo_error=error)
                self.assertEqual(self.mod.verified_public_digests(review_body(), SOURCES, fetch),
                                 frozenset())
                self.assertEqual(fetch.calls, [REPO_PATH])


class SrcHelper(HelperContract, unittest.TestCase):
    mod = public_digest


class VendoredHelper(HelperContract, unittest.TestCase):
    mod = importlib.import_module("ag2_sparrow.public_digest")


class DeliveryPath:
    """The guard entry the adapters call, with the real filter, real config read and real anonymous fetch.

    Only GitHub itself is a stand-in: `urlopen` answers from `self.served` and records each URL.
    """

    def setUp(self):
        self.urls, self.served = [], {REPO_PATH: repo_record(), RUN_PATH: run_record(),
                                      WORKFLOW_PATH: workflow_listing()}
        patcher = mock.patch("urllib.request.OpenerDirector.open", side_effect=self.urlopen)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.env = {public_digest.CONFIG_KEY: json.dumps(
            [{"repo": f"{OWNER}/{NAME}", "check_name": CHECK}])}

    def urlopen(self, request, timeout=None):
        import urllib.error
        self.assertFalse(request.has_header("Authorization"))
        url = request.full_url
        self.urls.append(url)
        answer = self.served.get(url.removeprefix("https://api.github.com/"))
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return FakeResponse(json.dumps(answer).encode())

    def serve(self, record):
        self.served[RUN_PATH] = record

    def fetches(self):
        return [u.removeprefix("https://api.github.com/") for u in self.urls]

    def deliver(self, body, **env):
        merged = {k: v for k, v in {**self.env, **env}.items() if v is not None}
        with mock.patch.dict(os.environ, merged):
            if public_digest.CONFIG_KEY not in merged:
                os.environ.pop(public_digest.CONFIG_KEY, None)
            return self.classify(body)

    def assertDelivered(self, body, **env):
        self.assertEqual(self.deliver(body, **env), (body, None))

    def assertWithheld(self, body, **env):
        safe, reason = self.deliver(body, **env)
        self.assertNotEqual(safe, body)
        self.assertNotIn(DIGEST if DIGEST in body else body, safe)
        return reason

    def test_public_checksum_from_a_trusted_source_is_released(self):
        self.assertDelivered(review_body())
        self.assertEqual(self.fetches(), ALL_PATHS)

    def test_matching_check_in_a_private_repository_is_held(self):
        self.served[REPO_PATH] = repo_record(private=True, visibility="private")
        self.assertWithheld(review_body())
        self.assertEqual(self.fetches(), [REPO_PATH])

    def test_repository_the_anonymous_client_cannot_see_is_held(self):
        del self.served[REPO_PATH]  # what a private repository looks like without credentials
        self.assertWithheld(review_body())

    def test_unknown_visibility_is_held(self):
        import urllib.error
        for answer in (urllib.error.HTTPError("u", 403, "rate limit exceeded", {}, None),
                       {"full_name": f"{OWNER}/{NAME}"}):
            with self.subTest(answer=answer):
                self.served[REPO_PATH] = answer
                self.assertWithheld(review_body())

    def test_check_run_the_anonymous_client_cannot_read_is_held(self):
        del self.served[RUN_PATH]
        self.assertWithheld(review_body())

    def test_check_run_from_a_fork_pull_request_is_held(self):
        # A fork keeps its own branch name, so `main` alone proves nothing.
        self.served[WORKFLOW_PATH] = workflow_listing(head_repo=f"someone/{NAME}")
        self.assertWithheld(review_body())
        self.assertEqual(self.fetches(), ALL_PATHS)

    def test_check_run_off_the_default_branch_is_held(self):
        self.served[WORKFLOW_PATH] = workflow_listing(branch="feature")
        self.assertWithheld(review_body())
        del self.served[WORKFLOW_PATH]  # the workflow run cannot be read
        self.assertWithheld(review_body())

    def test_redirected_answer_is_held(self):
        import urllib.error
        self.served[RUN_PATH] = urllib.error.HTTPError("u", 302, "Found", {"Location": "http://x/"}, None)
        self.assertWithheld(review_body())

    def test_same_checksum_from_an_untrusted_source_is_held(self):
        untrusted = json.dumps([{"repo": "someone/else", "check_name": CHECK}])
        self.assertIn("Hex High Entropy String",
                      self.assertWithheld(review_body(), **{public_digest.CONFIG_KEY: untrusted}))
        self.assertEqual(self.fetches(), [])

    def test_same_checksum_with_no_configured_source_is_held(self):
        self.assertWithheld(review_body(), **{public_digest.CONFIG_KEY: None})
        self.assertEqual(self.fetches(), [])

    def test_same_checksum_with_an_invalid_config_is_held(self):
        self.assertWithheld(review_body(), **{public_digest.CONFIG_KEY: "owner/name"})

    def test_same_checksum_when_the_run_is_not_the_trusted_check_is_held(self):
        self.serve(run_record(name="anything-else"))
        self.assertWithheld(review_body())

    def test_real_secret_looking_value_is_held(self):
        self.assertIn("GitHub Token", self.assertWithheld(
            review_body(extra=f"token: {VENDOR_TOKEN}\n")))
        self.assertWithheld(review_body(extra=json.dumps({"api_key": OTHER_HEX}) + "\n"))
        self.assertWithheld(review_body(extra=f"token: ghp_{DIGEST}\n"))

    def test_body_cannot_supply_its_own_provenance(self):
        # The body claims the run published OTHER_HEX; the run itself says DIGEST.
        claim = f"Assessment digest: `{OTHER_HEX}`\n"
        self.assertWithheld(review_body(value=OTHER_HEX, extra=claim))
        # A look-alike host is not GitHub, so nothing is fetched.
        spoof = review_body().replace("https://github.com/", "https://github.com.example.net/")
        self.assertWithheld(spoof)
        # A run record pasted into the body is not read; the fetched one is.
        self.serve(run_record(digest=OTHER_HEX))
        self.assertWithheld(review_body(extra=json.dumps(run_record()) + "\n"))


class SrcDeliveryPath(DeliveryPath, unittest.TestCase):
    def classify(self, body):
        return guard_result_for_tier(body, "team", REPO)


class GatewayDeliveryPath(DeliveryPath, unittest.TestCase):
    """The ag2-sparrow gateway's call: bundled guard and filter, no repository."""

    def classify(self, body):
        guard_mod = importlib.import_module("ag2_sparrow.team_result_guard")
        packaged = importlib.import_module("ag2_sparrow.chat_secret_filter")
        verdict = guard_mod.classify_result_for_tier(
            body, "team", None, secret_filter=packaged.filter_chat_secrets)
        return verdict.body, (verdict.reason if verdict.kind != guard_mod.VERDICT_DELIVER else None)


class FilterWithoutTheHelper(unittest.TestCase):
    def test_missing_helper_masks_nothing(self):
        with mock.patch.dict(sys.modules, {"policy.egress.public_digest": None}):
            result = filter_chat_secrets(review_body(), public_digests=frozenset({DIGEST}))
        self.assertIn("Hex High Entropy String", result.secret_types)


if __name__ == "__main__":
    unittest.main()
