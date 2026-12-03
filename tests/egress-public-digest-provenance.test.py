#!/usr/bin/env python3
"""A 64-hex digest is released only on verified public provenance (#6296).

Drives the real chat filter and the real Team result guard. The GitHub fetch is
the only stub: it stands in for the check run the guard would read itself.

Positive controls must stay held: a vendor token, an unverified 64-hex value,
a token under a digest label, a real 64-hex secret, and a verified digest whose
check run is not allowlisted, has another name, another author app, or does
not state that digest.

Run: python3 tests/egress-public-digest-provenance.test.py
"""

import hashlib
import importlib
import json
import os
import stat
import subprocess
import sys
import tempfile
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


def run_record(digest=DIGEST, name=CHECK, app="github-actions", owner=OWNER, repo=NAME):
    return {
        "name": name,
        "app": {"slug": app},
        "html_url": f"https://github.com/{owner}/{repo}/runs/{RUN_ID}",
        "output": {"summary": f"Assessment digest: `{digest}`", "text": ""},
    }


class Fetch:
    def __init__(self, record=None, error=None):
        self.record, self.error, self.calls = record or run_record(), error, []

    def __call__(self, path):
        self.calls.append(path)
        if self.error:
            raise self.error
        return self.record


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

    def test_gh_fetch_reads_the_api_path(self):
        done = subprocess.CompletedProcess([], 0, stdout='{"name": "x"}', stderr="")
        with mock.patch.object(self.mod.subprocess, "run", return_value=done) as run:
            self.assertEqual(self.mod.gh_fetch("repos/a/b/check-runs/1"), {"name": "x"})
        self.assertEqual(run.call_args.args[0], ["gh", "api", "repos/a/b/check-runs/1"])


class SrcHelper(HelperContract, unittest.TestCase):
    mod = public_digest


class VendoredHelper(HelperContract, unittest.TestCase):
    mod = importlib.import_module("ag2_sparrow.public_digest")


FAKE_GH = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_GH_LOG"
cat "$FAKE_GH_RECORD"
"""


class DeliveryPath:
    """The guard entry the adapters call, with the real filter, real config read and real `gh` subprocess.

    Only the `gh` binary is a stand-in: a script on PATH that prints the check run it was given.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
        self.log = Path(self.tmp.name) / "gh.log"
        self.record = Path(self.tmp.name) / "run.json"
        self.serve(run_record())
        self.env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                    "FAKE_GH_LOG": str(self.log), "FAKE_GH_RECORD": str(self.record),
                    public_digest.CONFIG_KEY: json.dumps(
                        [{"repo": f"{OWNER}/{NAME}", "check_name": CHECK}])}

    def serve(self, record):
        self.record.write_text(json.dumps(record))

    def fetches(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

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
        self.assertEqual(self.fetches(), [f"api repos/{OWNER}/{NAME}/check-runs/{RUN_ID}"])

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
