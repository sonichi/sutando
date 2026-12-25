"""Library-based secret detection for inbound bridge messages.

Phase 1 of issue #1354: provides a scanner module that detects known secret
patterns in arbitrary chat text via `detect-secrets`. Phase 2 (bridge
integration: pending-secrets buffer, ask-for-KEY follow-up, Keychain store)
lands in a separate PR.

Why a library, not hand-written regex: see PR description for the empirical
comparison. Briefly: detect-secrets ships 25+ secret-type plugins (AWS,
GitHub, Slack, JWT, PEM, OpenAI, Stripe, Twilio, Discord, etc.) maintained
externally, far broader than what a hand-maintained regex could realistically
cover; and it adds entropy checks that the regex path can't easily reproduce.

One patch on top of stock detect-secrets:

**Whole-secret redaction** — stock `s.secret_value` from detect-secrets can
contain only the matched-prefix segment for some secret types (e.g. for a
40-char GitHub PAT, the value field carries the `ghp_` head but not the rest
of the token). Naive `text.replace(secret_value, placeholder)` leaves the
suffix exposed in the bridge's task file. `redact_secrets` re-runs the
per-type pattern against the source line and replaces the full secret span.
"""

import importlib
import re
import sys
from dataclasses import dataclass
from typing import Iterable

# Slack's token family has one owner; a private copy here missed xapp-/xoxe- tokens.
from chat_secret_filter import PRIVATE_KEY_PATTERN, SLACK_TOKEN_PATTERN, _RunPattern

# Guarded: a module-scope import let detect-secrets' ABSENCE disable the
# repo-local rules written to cover its blind spots (issue #3100).
try:
    from detect_secrets.core.scan import _process_line_based_plugins
    from detect_secrets.settings import transient_settings
    DETECT_SECRETS_ACTIVE = True
except ModuleNotFoundError as e:
    # Only true package ABSENCE degrades; a broken installed graph (missing
    # submodule or transitive dep) must surface, never read as intentional.
    if e.name != "detect_secrets":
        raise
    _process_line_based_plugins = None
    transient_settings = None
    DETECT_SECRETS_ACTIVE = False

# Loud ONLY when degraded (healthy paths stay silent — repo convention,
# pinned by DegradedRedactorAnnouncesItself.test_the_healthy_path_is_silent).
if not DETECT_SECRETS_ACTIVE:
    print("[secret-scanner] mode: DEGRADED — detect-secrets missing; "
          "repo-local whole-line rules only", file=sys.stderr)


# Plugins enabled for the scan. detect-secrets v1.5+ ships these out of the
# box; we explicitly enumerate them so the bridge behavior doesn't drift if
# the library default set changes upstream.
_PLUGINS_CONFIG = [
    {"name": "AWSKeyDetector"},
    {"name": "AzureStorageKeyDetector"},
    {"name": "DiscordBotTokenDetector"},
    {"name": "GitHubTokenDetector"},
    {"name": "GitLabTokenDetector"},
    {"name": "JwtTokenDetector"},
    {"name": "MailchimpDetector"},
    {"name": "NpmDetector"},
    {"name": "OpenAIDetector"},
    {"name": "PrivateKeyDetector"},
    {"name": "PypiTokenDetector"},
    {"name": "SendGridDetector"},
    {"name": "SlackDetector"},
    {"name": "SquareOAuthDetector"},
    {"name": "StripeDetector"},
    {"name": "TelegramBotTokenDetector"},
    {"name": "TwilioKeyDetector"},
    {"name": "Base64HighEntropyString", "limit": 4.5},
    {"name": "HexHighEntropyString", "limit": 3.0},
]


class _OnePass:
    """A rule that reads long text in one pass and finds what `pattern` finds. Subclasses give `matches`."""
    pattern = ""

    def matches(self, text: str):
        """(start, end, what re.findall gives) of each match, in order."""
        raise NotImplementedError

    def findall(self, text: str) -> list:
        return [found for _start, _end, found in self.matches(text)]

    def sub(self, replacement: str, text: str) -> str:
        out, at = [], 0
        for start, end, _found in self.matches(text):
            out += (text[at:start], replacement)
            at = end
        return "".join(out) + text[at:]


class _Run(_OnePass):
    """A run and its tail; see `_RunPattern`."""

    def __init__(self, run: str, tail: str, pattern: str = ""):
        self._rule, self.pattern = _RunPattern(run, tail), pattern or run + tail

    def matches(self, text: str):
        return ((m.start(), m.end(), m[0]) for m in self._rule.finditer(text))


class _OpenAIKeys(_OnePass):
    """A key lies inside one run of its letters, from the first `sk-` there to the last marker with 20 on each side."""
    pattern = r"sk-[A-Za-z0-9-_]*[A-Za-z0-9]{20}T3BlbkFJ[A-Za-z0-9]{20}"
    _RUN = re.compile(r"[A-Za-z0-9_-]+")
    _MARKER = re.compile(r"(?<=[A-Za-z0-9]{20})T3BlbkFJ(?=[A-Za-z0-9]{20})")

    def matches(self, text: str):
        for run in self._RUN.finditer(text):
            start = text.find("sk-", run.start(), run.end())
            if start < 0:
                continue
            markers = [m.end() + 20 for m in self._MARKER.finditer(text, start, run.end()) if m.start() >= start + 23]
            if markers:
                yield start, markers[-1], text[start:markers[-1]]


class _NpmTokens(_OnePass):
    """At most one in a line: from its first `//` to its end, by the last setting that holds a token. The scan hands
    over single lines; in a text with line breaks a token may stand on the line after its setting, so there the
    pattern itself reads."""
    pattern = r"\/\/.+\/:_authToken=\s*((npm_.+)|([A-Fa-f0-9-]{36})).*"
    _SETTING = re.compile(r"(?=\/:_authToken=\s*(?:npm_.|[A-Fa-f0-9-]{36}))")
    _REST = re.compile(r"\/:_authToken=\s*((npm_.+)|([A-Fa-f0-9-]{36})).*")

    def matches(self, text: str):
        if "\n" in text:
            for m in re.finditer(self.pattern, text):
                yield m.start(), m.end(), m.groups("")
            return
        first = text.find("//")
        settings = [m.start() for m in self._SETTING.finditer(text)] if first >= 0 else []
        if settings and settings[-1] >= first + 3:
            rest = self._REST.match(text, settings[-1])
            yield first, rest.end(), rest.groups("")


# The library's rule for each of these detectors, word for word, and the one that takes its place.
_LIBRARY_RULES = (
    ("openai", "OpenAIDetector", _OpenAIKeys()),
    ("npm", "NpmDetector", _NpmTokens()),
    ("jwt", "JwtTokenDetector", _Run(
        r"eyJ[A-Za-z0-9-_=]+", r"\.[A-Za-z0-9-_=]+\.?",
        pattern=r"eyJ[A-Za-z0-9-_=]+\.[A-Za-z0-9-_=]+\.?[A-Za-z0-9-_.+/=]*?")),
)


def _read_library_rules_in_one_pass() -> None:
    """Only a rule that is exactly the known one is replaced: a library that changes a rule, or how it holds its
    rules, keeps its own."""
    for module, name, rule in _LIBRARY_RULES:
        try:
            detector = getattr(importlib.import_module(f"detect_secrets.plugins.{module}"), name)
        except (ImportError, AttributeError):
            continue
        held = getattr(detector, "denylist", None)
        if (isinstance(held, list) and len(held) == 1 and isinstance(held[0], re.Pattern)
                and (held[0].pattern, held[0].flags) == (rule.pattern, re.compile("").flags)):
            detector.denylist = [rule]


if DETECT_SECRETS_ACTIVE:
    _read_library_rules_in_one_pass()


# Per-type fallback regex for whole-secret redaction. detect-secrets' internal
# patterns aren't all stably exposed, so we keep our own anchored patterns
# here keyed by `secret_type` strings. Adding a new type means enabling its
# plugin above AND adding an entry here.
_FULL_PATTERNS: "dict[str, re.Pattern | _OnePass]" = {
    "AWS Access Key": re.compile(r"AKIA[A-Z0-9]{16}"),
    "GitHub Token": re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}"),
    "JSON Web Token": _Run(r"eyJ[A-Za-z0-9_-]+", r"\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),
    "Slack Token": SLACK_TOKEN_PATTERN,
    "Private Key": PRIVATE_KEY_PATTERN,
    "OpenAI Token": _OpenAIKeys(),  # what detect-secrets' OpenAIDetector finds
    "Stripe Access Key": re.compile(r"sk_(?:live|test)_[A-Za-z0-9]{24,}"),
    "Discord Bot Token": _Run(r"[MNO][A-Za-z\d_-]{23,}", r"\.[A-Za-z\d_-]{6,}\.[A-Za-z\d_-]{27,}"),
    "Telegram Bot Token": re.compile(r"\d{8,10}:[A-Za-z0-9_-]{35}"),
    "Bare UUID Token": re.compile(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    ),
    "Bare Hex Token": re.compile(r"[0-9a-fA-F]{32,}"),
}


# Whole-line-only patterns: detect-secrets has no plugin for these because the
# shape (e.g. a bare UUID) has no vendor-specific prefix to key a plugin on —
# a UUID appearing inside ordinary prose is not evidence of anything. The only
# caller of scan_secrets() that matters today is vault_intercept.py, which
# calls it on the already-isolated VALUE token of `vault set KEY <token>` (see
# _VAULT_SET_RE's bare-token capture group) — never on freeform text — so
# requiring a FULL-line match here (anchored, not `search`) keeps this from
# ever firing on a UUID that's merely mentioned inside a longer message.
# Found 2026-07-09: Bright Data's API tokens are bare UUIDv4, which fell
# through the FP guard undetected and landed in plaintext on disk.
# Generalized 2026-07-12 (reviewer sweep, #2052): the UUID-with-dashes shape
# was only one instance of the broader "bare opaque token, no vendor prefix"
# problem — a dash-less 32-hex token (some vendors ship UUIDs without
# hyphens) or a raw hex digest (SHA-1/SHA-256-length API keys) is exactly as
# opaque to detect-secrets and would fall through the same gap. "Bare Hex
# Token" covers any 32+-char pure-hex whole-line value; it can't collide with
# "Bare UUID Token" since the UUID shape contains dashes, which aren't in the
# hex character class.
_WHOLE_LINE_PATTERNS: dict[str, re.Pattern] = {
    "Bare UUID Token": re.compile(
        r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
    ),
    "Bare Hex Token": re.compile(r"^[0-9a-fA-F]{32,}$"),
    # detect-secrets has no xapp-/xoxe- rule, so a bare Slack token handed to
    # `vault set` read as prose; the shared family anchored whole-line closes that.
    "Slack Token": re.compile(rf"^(?:{SLACK_TOKEN_PATTERN.pattern})$"),
}


@dataclass
class SecretHit:
    """One detected secret. `secret_type` is e.g. "GitHub Token"."""

    secret_type: str
    line_number: int


# Longer than any gap a rule counts, so shortening a run of blanks to it hides nothing from one.
_LONG_BLANKS = re.compile(r"([ \t]{64})[ \t]+")


def scan_secrets(text: str) -> list[SecretHit]:
    """Return list of SecretHit for every known-secret-pattern match in `text`.

    Scanning runs against the full text (multi-line); each hit carries the
    line number where the secret was found so `redact_secrets` can rewrite
    precisely that line without disturbing the rest of the message.
    """
    # Use the same line-processing pipeline as scan_file, but feed it in-memory
    # lines. The public scan_line() enables eager search and flags ordinary
    # words such as "works" as entropy secrets; this pipeline preserves the
    # production filters without writing raw chat text to a temporary file.
    hits: list[SecretHit] = []
    if DETECT_SECRETS_ACTIVE:
        with transient_settings({"plugins_used": _PLUGINS_CONFIG}):
            hits = [
                SecretHit(secret_type=secret.type, line_number=secret.line_number)
                for secret in _process_line_based_plugins(
                    lines=list(enumerate(_LONG_BLANKS.sub(r"\1", text).split("\n"), start=1)),
                    filename="adhoc-string-scan",
                )
            ]

    for stype, pattern in _WHOLE_LINE_PATTERNS.items():
        for i, line in enumerate(text.split("\n"), start=1):
            if pattern.match(line.strip()):
                hits.append(SecretHit(secret_type=stype, line_number=i))
    return hits


def redact_secrets(text: str, hits: Iterable[SecretHit]) -> str:
    """Replace each hit's full secret span with `[STORED-IN-KEYCHAIN-{type}]`.

    Single-line secrets: re-run the per-type pattern against the source line
    of each hit (catches the full secret value even when detect-secrets only
    returned a matched-prefix segment).

    Multi-line PEM blocks: detect-secrets hits on the `-----BEGIN ... -----`
    marker line; the actual key bytes span subsequent lines until the
    matching `-----END ... -----` marker. Redact the entire BEGIN..END span,
    since a partial redact would leave the key payload exposed.

    Lines without a matching pattern are left alone (safer than partial
    redaction of an unknown secret format).
    """
    lines = text.split("\n")
    redact_ranges: list[tuple[int, int, str]] = []  # (begin_idx, end_idx, type)
    for h in hits:
        idx = h.line_number - 1
        if not (0 <= idx < len(lines)):
            continue
        if h.secret_type == "Private Key":
            # Find END marker on or after the hit line.
            end_idx = len(lines) - 1
            for j in range(idx, len(lines)):
                if "-----END " in lines[j] and "PRIVATE KEY-----" in lines[j]:
                    end_idx = j
                    break
            redact_ranges.append((idx, end_idx, h.secret_type))
        else:
            redact_ranges.append((idx, idx, h.secret_type))
    # Apply highest-line-number first so earlier indexes stay valid.
    for begin_idx, end_idx, stype in sorted(redact_ranges, key=lambda r: -r[0]):
        if begin_idx == end_idx and stype != "Private Key":
            pattern = _FULL_PATTERNS.get(stype)
            if pattern is not None:
                lines[begin_idx] = pattern.sub(
                    f"[STORED-IN-KEYCHAIN-{stype}]", lines[begin_idx]
                )
        else:
            # Multi-line redact: replace the whole span with one placeholder.
            lines[begin_idx : end_idx + 1] = [f"[STORED-IN-KEYCHAIN-{stype}]"]
    return "\n".join(lines)


def scan_and_redact(text: str) -> tuple[list[SecretHit], str]:
    """Convenience wrapper for the common scan-then-redact path."""
    hits = scan_secrets(text)
    return hits, redact_secrets(text, hits)


# The desktop's bundled interpreter lives inside the engine tree the app replaces
# on every update, so a pip install there is erased by the next update.
BUNDLED_PY_MARKER = "/engine/runtime/python/"


def is_bundled_interpreter(interpreter: str) -> bool:
    return BUNDLED_PY_MARKER in str(interpreter)


def install_hint(interpreter: str) -> str:
    """What fixes a missing detect-secrets for THIS interpreter. The desktop's bundled
    python gets it from the app build (engine/fetch-scanner-deps.sh), never from pip;
    a host python gets the pip line, with the PEP 668 fallback named up front. Twin of
    the bash `case` in src/startup.sh's _vault_scanner_check."""
    if is_bundled_interpreter(interpreter):
        return (
            "update the app — this Sutando build did not vendor detect-secrets into its bundled "
            "Python (engine/fetch-scanner-deps.sh); a pip install into the bundle is erased by "
            "the next engine update. Until then, quote the value to store it now."
        )
    return (
        f"{interpreter} -m pip install detect-secrets "
        "(add --break-system-packages if PEP 668 blocks it)"
    )
