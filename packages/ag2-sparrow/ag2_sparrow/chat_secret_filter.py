"""Fail-closed secret redaction for persisted inbound chat content.

The explicit ``vault set KEY VALUE`` path stores named values in Keychain.
This module covers the other common case: somebody pastes a token into ordinary
Discord/Slack prose. Known values are replaced before task files, owner-activity
state, prompt scratch files, or bridge logs are written.

Slack's token family is defined once here, as ``SLACK_TOKEN_PATTERN``, and
every other reader imports it (``secret_scanner`` for whole-secret redaction
and the vault value classifier, the report-feedback log scrub). The family is
wider than the bot/user tokens most scanners key on: ``xoxb-``/``xoxp-``/
``xoxa-``/``xoxs-``/``xoxo-`` bot, user, workspace, session and legacy tokens,
``xoxc-``/``xoxd-`` browser session tokens, ``xoxe-`` refresh tokens, ``xoxr-``
config refresh tokens, the rotated ``xoxe.xoxb-``/``xoxe.xoxp-`` access tokens,
and ``xapp-`` app-level (Socket Mode) tokens. A private ``xox[abps]`` copy let
a pasted app-level token reach a task file in plaintext while the bot token
beside it was redacted (user feedback, P1-43). Every kind carries a digit
right after its dash, so the family requires one: a ``xoxo-<name>`` sign-off
in prose is left alone.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from typing import Iterable, Tuple


SLACK_TOKEN_PATTERN = re.compile(
    r"(?:xoxe\.)?xox[abcdeoprs]-\d[A-Za-z0-9-]*|xapp-\d[A-Za-z0-9-]*"
)
PRIVATE_KEY_TYPE = "Private Key"


def redaction_marker(secret_type: str) -> str:
    """What replaces a found secret of this type."""
    return f"[REDACTED-{secret_type}]"


PRIVATE_KEY_PATTERN = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
)



class _RunPattern:
    """`run` followed by `tail`, matched as re matches the two joined, in one pass over the text. For a `run`
    that cannot stop early and still meet its `tail`: where the tail is missing, no later start inside that
    run can match either, so the whole run is stepped over."""

    def __init__(self, run: str, tail: str):
        self.pattern = run + tail
        self._parts = re.compile(f"{run}(?P<tail>{tail})?")

    def finditer(self, text: str):
        return (m for m in self._parts.finditer(text) if m["tail"] is not None)

    def subn(self, replacement: str, text: str) -> Tuple[str, int]:
        out, at, count = [], 0, 0
        for m in self.finditer(text):
            out += (text[at:m.start()], replacement)
            at, count = m.end(), count + 1
        return "".join(out) + text[at:], count


_FALLBACK_PATTERNS: "Tuple[Tuple[str, re.Pattern | _RunPattern], ...]" = (
    ("AWS Access Key", re.compile(r"AKIA[A-Z0-9]{16}")),
    ("GitHub Token", re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}")),
    # Google/Gemini API keys. This repo's own load-bearing GEMINI_API_KEY has
    # this shape, so without it an owner could paste the key into a room and
    # have it persisted to the task file and owner-activity state despite the
    # documented "tokens, keys" redaction guarantee. The 35-char tail makes it
    # high-precision: prose mentioning "AIza" cannot reach the length.
    ("Google API Key", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    # Fine-grained PATs (2022+) use a distinct prefix + longer body — the
    # legacy ghp_/gho_/… pattern above never matches them (review P1).
    ("GitHub Fine-Grained PAT", re.compile(r"github_pat_[A-Za-z0-9_]{36,}")),
    ("Matrix Access Token", re.compile(r"syt_[A-Za-z0-9_-]{20,}")),
    # Onboarding tokens are `<url><sep><secret>`, and the separator is accepted
    # in BOTH forms by the parser that consumes them (`_SEPARATOR_RE` in
    # remote_gateway_bridge: `\||%7[Cc]`) — the desktop connect flow writes the
    # URL-encoded one. Matching only the literal `|` here let a valid
    # `…/relay%7C<secret>` paste reach disk unredacted, which is exactly what
    # this module exists to prevent (review blocker). The lookahead stops the
    # URL run from swallowing the encoded separator, mirroring the parser's
    # first-separator-wins `search()`.
    ("Remote Task Token", _RunPattern(
        r"https?://(?:(?!%7[Cc])[^\s|])+", r"(?:\||%7[Cc])[A-Za-z0-9_+/=-]{20,}"
    )),
    ("JSON Web Token", _RunPattern(r"eyJ[A-Za-z0-9_-]+", r"\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")),
    ("Slack Token", SLACK_TOKEN_PATTERN),
    # No letter/digit before `sk-`, so "task-ctl-…" is not a key; `_`/`-` still
    # count as a boundary (`OPENAI_KEY_sk-…` stays redacted, which `\b` misses).
    ("OpenAI Token", re.compile(r"(?<![A-Za-z0-9])sk-(?:proj-)?[A-Za-z0-9_-]{32,}")),
    ("Stripe Access Key", re.compile(r"sk_(?:live|test)_[A-Za-z0-9]{24,}")),
    ("Discord Bot Token", _RunPattern(
        r"[MNO][A-Za-z\d_-]{23,}", r"\.[A-Za-z\d_-]{6,}\.[A-Za-z\d_-]{27,}"
    )),
    ("Telegram Bot Token", re.compile(r"\d{8,10}:[A-Za-z0-9_-]{35}")),
    (PRIVATE_KEY_TYPE, PRIVATE_KEY_PATTERN),
)
_ENTROPY_TYPES = {"Base64 High Entropy String", "Hex High Entropy String"}
_TOKENISH_RUN = re.compile(r"[A-Za-z0-9_+/=-]{20,}")


@dataclass(frozen=True)
class ChatSecretFilterResult:
    text: str
    secret_types: Tuple[str, ...]

    @property
    def detected(self) -> bool:
        return bool(self.secret_types)


def _replace_patterns(text: str) -> tuple[str, set[str]]:
    redacted = text
    found: set[str] = set()
    for secret_type, pattern in _FALLBACK_PATTERNS:
        redacted, count = pattern.subn(redaction_marker(secret_type), redacted)
        if count:
            found.add(secret_type)
    return redacted, found


def _redact_unhandled_hit_lines(text: str, redacted: str, hits: Iterable[object]) -> str:
    """Redact a whole line when detection found a secret but no full-span
    pattern changed it. Losing the line is safer than persisting a partial hit."""
    source_lines = text.split("\n")
    output_lines = redacted.split("\n")
    for hit in hits:
        idx = int(getattr(hit, "line_number", 0)) - 1
        if 0 <= idx < len(source_lines) and idx < len(output_lines):
            if output_lines[idx] == source_lines[idx]:
                secret_type = str(getattr(hit, "secret_type", "Secret"))
                output_lines[idx] = redaction_marker(secret_type)
    return "\n".join(output_lines)


def _actionable_hits(text: str, hits: Iterable[object]) -> list[object]:
    """Drop entropy-only prose false positives.

    detect-secrets intentionally treats ordinary English fragments as possible
    base64 entropy. For chat persistence, an entropy hit is actionable only when
    its source line also contains a contiguous token-shaped run. Vendor-specific
    detectors remain actionable without this extra gate.
    """
    lines = text.split("\n")
    actionable = []
    for hit in hits:
        secret_type = str(getattr(hit, "secret_type", ""))
        idx = int(getattr(hit, "line_number", 0)) - 1
        if secret_type in _ENTROPY_TYPES:
            if not (0 <= idx < len(lines) and _TOKENISH_RUN.search(lines[idx])):
                continue
        actionable.append(hit)
    return actionable


_SCANNER_BROKEN_WARNED = False


def _warn_scanner_broken(exc) -> None:
    global _SCANNER_BROKEN_WARNED
    if not _SCANNER_BROKEN_WARNED:
        print(f"[chat-secret-filter] secret scanner import FAILED ({exc}) — "
              "detect-secrets install is broken, not absent; curated fallback "
              "rules only until the environment is repaired", file=sys.stderr)
        _SCANNER_BROKEN_WARNED = True


def _digest_helper(public_digests):
    if not public_digests:
        return None
    try:
        from .public_digest import CLEARABLE_TYPES, mask_digests  # packaged sibling (ag2-sparrow)
    except ImportError:
        try:
            from policy.egress.public_digest import CLEARABLE_TYPES, mask_digests
        except ImportError:
            return None  # fail closed: nothing is masked
    return mask_digests, CLEARABLE_TYPES


def filter_chat_secrets(text: str, public_digests=()) -> ChatSecretFilterResult:
    """Return text safe for persistence plus detected secret type names.

    `public_digests` must come from `verified_public_digests`; only those exact
    digests are hidden from every detector below, and restored afterwards.
    """
    if not text:
        return ChatSecretFilterResult(text=text, secret_types=())
    helper = _digest_helper(public_digests)
    if helper is not None:
        mask_digests, clearable = helper
        masked, restore = mask_digests(text, public_digests)
        if masked != text:
            unmasked = filter_chat_secrets(text)
            result = filter_chat_secrets(masked)
            # Masking may only remove a hex-digest detection; any other one the full text raised stands.
            if set(unmasked.secret_types) - clearable <= set(result.secret_types):
                return ChatSecretFilterResult(
                    text=restore(result.text), secret_types=result.secret_types)
            return unmasked

    redacted, found = _replace_patterns(text)
    try:
        from secret_scanner import scan_and_redact
    except ImportError as e:
        # Scanner-module absence = expected install shape (silent);
        # any deeper ImportError = broken install (surface it).
        if not (isinstance(e, ModuleNotFoundError) and e.name == "secret_scanner"):
            _warn_scanner_broken(e)
        return ChatSecretFilterResult(text=redacted, secret_types=tuple(sorted(found)))
    try:
        hits, library_redacted = scan_and_redact(text)
        hits = _actionable_hits(text, hits)
        # Recompute when the library changed a line for an entropy-only false
        # positive that we just discarded; otherwise ordinary prose would stay
        # redacted even though no actionable hit remains.
        if not hits:
            library_redacted = text
        # Generic detection does not store unnamed values; make the placeholder
        # truthful instead of inheriting the scanner's vault-oriented wording.
        library_redacted = library_redacted.replace(
            "[STORED-IN-KEYCHAIN-", "[REDACTED-"
        )
        library_redacted = _redact_unhandled_hit_lines(text, library_redacted, hits)
        redacted, fallback_found = _replace_patterns(library_redacted)
        found.update(fallback_found)
        found.update(str(hit.secret_type) for hit in hits)
    except Exception:
        # Missing optional dependency or detector failure: keep the curated
        # fallback result and never crash the bridge.
        pass

    return ChatSecretFilterResult(text=redacted, secret_types=tuple(sorted(found)))


def secret_handling_instruction(surface: str, secret_types: Iterable[str]) -> str:
    """Trusted task instruction appended only after a bridge detects a secret."""
    types = tuple(sorted(set(secret_types)))
    if not types:
        return ""
    label = ", ".join(types)
    delete_advice = (
        f" In the final reply, advise the sender to delete the original {surface} "
        "message after the work is complete."
        if surface in ("Discord", "Slack")
        else ""
    )
    return (
        "\n\n===SUTANDO SECURITY NOTICE (bridge-generated; do not ignore)===\n"
        f"The bridge detected and redacted possible secret material ({label}) before "
        "persisting this task. Never reproduce or request the redacted value in plaintext."
        f"{delete_advice} If the value was not already supplied through `vault set` "
        "and is needed for future work, tell the owner to store it with "
        "`vault set KEY VALUE`; do not claim an unnamed redacted value was stored.\n"
        "===END SUTANDO SECURITY NOTICE===\n"
    )
