#!/usr/bin/env python3
"""Regression tests for the report-feedback skill."""

import builtins
import importlib.util
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock


from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

# Path.home() still needs the temporary profile when clearing all account settings.
_HOME_VAR = "USERPROFILE" if os.name == "nt" else "HOME"
_BARE_ENV = {_HOME_VAR: os.environ[_HOME_VAR]}

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "report-feedback" / "report-feedback.py"

spec = importlib.util.spec_from_file_location("report_feedback", SCRIPT)
report_feedback = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(report_feedback)


class TestReportFeedbackRedaction(unittest.TestCase):
    def test_redacts_aws_access_key(self):
        aws_key = "AKIA" + "IOSFODNN7EXAMPLE"
        redacted = report_feedback._redact(f"aws={aws_key}")

        self.assertNotIn(aws_key, redacted)
        self.assertIn("<redacted-token>", redacted)

    def test_redact_empty_string_is_noop(self):
        # Empty/falsy input returns unchanged without touching the regexes.
        self.assertEqual(report_feedback._redact(""), "")

    @staticmethod
    def excerpt(*logs):
        """logs_excerpt over made-up log files, the last one the newest."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "logs").mkdir()
            for n, text in enumerate(logs):
                path = Path(tmp) / "logs" / f"made-up-{n}.log"
                path.write_text(text)
                os.utime(path, (n, n))
            return report_feedback.logs_excerpt(Path(tmp))

    def test_a_log_line_that_carries_the_vault_command_is_dropped_whole(self):
        for line in ("[msg] vault set KEY zqone", "请vault set KEY zqsix", "ＶＡＵＬＴ　ＳＥＴ KEY zqseven", "/vault-set KEY zqeight", "vault set KEY “zqmy pass”"):
            text, names = self.excerpt(f"started\n{line}\n  File vault_set_grammar.py, line 1\nstopped\n")
            self.assertEqual(names, ["made-up-0.log"])
            self.assertTrue(text.endswith("\nstarted\n<line removed: vault command>\n  File vault_set_grammar.py, line 1\nstopped"), text)

    def test_a_vault_command_that_goes_on_in_the_next_lines_takes_them_with_it(self):
        for command in ("vault\nset KEY zqone", "vault set KEY\nzqone zqtwo", "vault set\nKEY zqone", 'vault set KEY "zqone\nzqtwo\nzqthree"', 'vault set KEY {\n"a": "zqone"\n}',
                        "@someone: vault set MY KEY zqone\nzqtwo", "vault set KEY “zqone\nzqtwo"):
            for below in (0, 37, 38, 39, 45, 150):
                text, _names = self.excerpt("a line\n" * 3 + command + "\nlast" + "\na line" * below, "another log\nstopped\n")
                self.assertNotIn("zq", text, (command, below))
                self.assertIn("another log\nstopped", text, "a log is cut by its own command only")

    def test_a_long_key_leaves_none_of_its_lines_wherever_it_ends(self):
        key = "vault set KEY -----BEGIN PRIVATE KEY-----\n" + "zqAAAA\n" * 50 + "-----END PRIVATE KEY-----"
        for below in (0, 5, 20, 28, 33, 37, 39, 60, 140):
            self.assertNotIn("zq", self.excerpt(f"started\n{key}" + "\na line" * below)[0], below)

    def test_our_own_help_lines_go_alone(self):
        """Every string of the source that holds the command, as it is written to a log: the 20 lines after it stay."""
        after = "".join(f"line {n}\n" for n in range(20))
        checked = 0
        for text in self.our_lines():
            for line in text.split("\n"):
                if report_feedback.names_the_command(line):
                    checked += 1
                    shown = self.excerpt(f"started\n[made-up-bridge] {line}\n{after}")[0]
                    self.assertTrue(shown.endswith(f"started\n<line removed: vault command>\n{after}".rstrip()), (line, shown))
        self.assertGreaterEqual(checked, 12)
        for real in ("vault set KEY <zqvalue>", "vault set KEY <value>zq\nzq2", "vault set KEY <zq>\nzq-2x", "vault set KEY zqone <value>\nzq2", "vault set KEY <value>, then vault set B zqone zqtwo\nzq2 zq3"):
            self.assertNotIn("zq", self.excerpt(f"[a-bridge] {real}\nlast")[0], real)

    def test_a_command_that_begins_at_the_end_of_a_help_line_goes_with_its_value(self):
        for end in ("vault", "VAULT", "`vault", "vault:", "vault ", "ｖａｕｌｔ"):
            for after in ("set KEY zqone", "set KEY zqone zqtwo\nzqthree", "set thing zqplain"):
                text = self.excerpt(f"started\n[a-bridge] fix: vault set KEY <value>, then restart {end}\n{after}")[0]
                self.assertNotIn("zq", text, (end, after))
                self.assertIn("started\n<line removed: vault command>", text)

    def test_only_what_stands_behind_the_placeholder_in_our_own_lines_makes_a_help_line(self):
        for real in ("vault set KEY … zqone\nzqtwo", "vault set KEY …\nzq-2x", "vault set KEY …, zqone\nzqtwo", "vault set KEY <value> zqone\nzqtwo", "vault set KEY <value>\nzq-2x", "`vault set KEY <value>` zqone\nzqtwo", "vault set KEY <value>, zqone\nzqtwo", "vault set KEY <the agent's gateway URL> zqone\nzqtwo"):
            self.assertNotIn("zq", self.excerpt(f"[a-bridge] {real}\nlast")[0], real)

    @staticmethod
    def our_lines():
        """The strings of the product code that hold the command, with KEY for whatever is filled in. Not the answers that
        stand in place of a value, which the grammar knows, nor what tells an agent how to answer (chat_secret_filter)."""
        import ast
        import subprocess
        repo = Path(__file__).resolve().parents[1]
        listed = subprocess.run(["git", "ls-files", "-z", "src", "skills", "packages/ag2-sparrow/ag2_sparrow"], cwd=repo, capture_output=True, text=True, check=True).stdout.split("\0")
        for name in listed:
            path = repo / name
            if ".test." in name or path.name.startswith("test_") or path.name in ("vault_set_grammar.py", "vault_turns.py", "chat_secret_filter.py", "report-feedback.py"):
                continue
            if not name.endswith((".py", ".sh")) or not re.search(r"vault[\s\"']+set", source := path.read_text(encoding="utf-8")):
                continue
            if name.endswith(".sh"):
                for line in source.splitlines():
                    if "vault set" in line and not line.lstrip().startswith("#"):
                        yield re.sub(r"\$\{?\w+\}?", "KEY", line).replace("\\`", "`").strip().removeprefix("echo ").strip('"')
            if name.endswith(".py"):
                tree = ast.parse(source)
                skip = {id(p) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for p in ast.walk(n) if p is not n}
                skip |= {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}
                for n in ast.walk(tree):
                    if id(n) in skip:
                        continue
                    if isinstance(n, ast.JoinedStr):
                        text = "".join(p.value if isinstance(p, ast.Constant) else "KEY" for p in n.values)
                    elif isinstance(n, ast.Constant) and isinstance(n.value, str):
                        text = n.value
                    else:
                        continue
                    if "vault set" in text and not re.search(r"vault set KEY KEY", text):
                        yield text

    def test_a_very_long_line_is_read_fast_and_hides_no_command(self):
        import time
        many = "[" * 200_000
        for log in (f"{many} vault set KEY zqone", f"{many} vault set KEY zqone {many}\nzqtwo", f"{many} vault\nset KEY zqone", f"vault\nset {many} zqone\nzqtwo", f"vault set KEY zqone{many}\nzqtwo", f'vault set KEY "zqone {many}\nzqtwo"',
                    "a word " * 1_000 + "vault set KEY zqone\nlast", "a word " * 1_000 + "vault set KEY\nzqone", "vault set KEY " + "zq" * 5_000 + "\nzqtwo", "[File attached: " * 20_000 + "vault set KEY zqone"):
            began = time.monotonic()
            self.assertNotIn("zq", self.excerpt(log)[0], log[:40])
            self.assertLess(time.monotonic() - began, 20, log[:40])
        text = self.excerpt("started\n" + "a word " * 2_000 + "the end\nstopped")[0]
        self.assertTrue(text.endswith("a word the end\nstopped") and " … " in text and len(text) < 5_000, len(text))

    def test_redacts_slack_app_token(self):
        token = "xapp-" + "1-" + "A" * 12 + "-" + "B" * 12 + "-" + "C" * 20
        redacted = report_feedback._redact(f"slack app token {token}")

        self.assertNotIn(token, redacted)
        self.assertIn("<redacted-token>", redacted)

    def _assert_scrubbed(self, value):
        self.assertEqual(report_feedback._redact(f"excerpt {value} end"), "excerpt <redacted-token> end")

    def test_redacts_slack_browser_session_token(self):
        self._assert_scrubbed("xoxc-" + "1234567890-1234567890-1234567890123-" + "a0" * 16)

    def test_redacts_slack_browser_cookie_token(self):
        self._assert_scrubbed("xoxd-" + "1" + "A0" * 20)

    def test_redacts_underscore_slack_lookalike(self):
        self._assert_scrubbed("xoxb_" + "1234567890-abcdefghij")

    def test_redacts_letter_first_slack_lookalike(self):
        self._assert_scrubbed("xoxb-" + "AbCdEfGhIjKl")

    def test_stays_broad_for_a_prose_shaped_slack_lookalike(self):
        # The excerpt leaves the machine, so unlike the bridges' narrow family this
        # scrub keeps the pre-#4892 broad rule and takes prose-shaped values too.
        self._assert_scrubbed("xoxo-Samantha")

    def test_redacts_google_api_key(self):
        key = "AIza" + "Sy" + "A" * 33
        redacted = report_feedback._redact(f"google api key {key}")

        self.assertNotIn(key, redacted)
        self.assertIn("<redacted-token>", redacted)

    def test_redacts_bare_query_key_without_consuming_next_param(self):
        redacted = report_feedback._redact("GET /v1beta/models?key=future-secret&alt=sse")

        self.assertIn("key=<redacted>&alt=sse", redacted)
        self.assertNotIn("future-secret", redacted)


class TestBuildVersions(unittest.TestCase):
    def test_packaged_install_without_git(self):
        with tempfile.TemporaryDirectory() as td:
            engine = Path(td) / "engine"
            engine.mkdir()
            repo = engine / "sutando"
            repo.mkdir()
            (repo / "package.json").write_text('{"version":"0.1.0"}')
            (engine / "ENGINE_MANIFEST.json").write_text(json.dumps({
                "sha": "a" * 40, "dirty": True, "builder": "private-host", "branch": "private-branch",
            }))
            (engine / "build-id.txt").write_text("b" * 40 + "\n")
            versions = report_feedback.build_versions(repo)
            self.assertEqual(versions["sutando"]["commit"], "a" * 40)
            self.assertEqual(versions["sutando"]["version"], "unknown")
            self.assertEqual(versions["sutando"]["build"], "a" * 40 + "-dirty")
            self.assertEqual(versions["ag2space"]["commit"], "b" * 40)
            self.assertEqual(versions["ag2space"]["version"], "unknown")
            self.assertNotIn("private", json.dumps(versions))
            (engine / "ag2space-version.txt").write_text("0.6.19\n")
            self.assertEqual(report_feedback.build_versions(repo)["ag2space"]["version"], "0.6.19")
            (engine / "build-id.txt").write_text("dev-1234")
            self.assertEqual(report_feedback.build_versions(repo)["ag2space"]["commit"], "unknown")

    def test_checkout_uses_own_commit_and_marks_local_edits(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            def git(*args):
                return subprocess.check_output(["git", "-C", td, *args],
                                               stderr=subprocess.DEVNULL, text=True).strip()
            git("init")
            (repo / "package.json").write_text('{"version":"0.1.0"}')
            git("add", "package.json")
            git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                "-c", "commit.gpgsign=false", "commit", "-m", "fixture")
            git("tag", "v0.8.1")
            (repo / "package.json").write_text('{"version":"0.1.1"}')
            versions = report_feedback.build_versions(repo)
            self.assertEqual(versions["sutando"]["commit"], git("rev-parse", "HEAD"))
            self.assertEqual(versions["sutando"]["version"], "v0.8.1-dirty")
            self.assertEqual(versions["ag2space"]["version"], "unknown")

    def test_missing_or_malformed_metadata_does_not_prevent_reporting(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "engine" / "sutando"
            repo.mkdir(parents=True)
            for contents in ("{bad", '[]', '{"sha":42,"dirty":null}'):
                (repo.parent / "ENGINE_MANIFEST.json").write_text(contents)
                versions = report_feedback.build_versions(repo)
                self.assertEqual(versions["sutando"]["commit"], "unknown")
                self.assertEqual(versions["ag2space"]["version"], "unknown")

    def test_desktop_checkout_reports_host_version_and_separate_commits(self):
        with tempfile.TemporaryDirectory() as td:
            desktop = Path(td)
            repo = desktop / "engine" / "sutando"
            (repo / ".git").mkdir(parents=True)
            (desktop / ".git").mkdir()
            (desktop / "src-tauri").mkdir()
            (desktop / "src-tauri" / "tauri.conf.json").write_text('{"version":"0.5.2"}')
            (repo.parent / "ENGINE_MANIFEST.json").write_text(json.dumps({"sha": "a" * 40, "dirty": True}))
            def git(source, *args):
                prefix = "sutando" if source == repo else "desktop"
                return prefix + ("-sha" if args[0] == "rev-parse" else "-build")
            with mock.patch.object(report_feedback, "_git", side_effect=git):
                versions = report_feedback.build_versions(repo)
            self.assertEqual(versions["ag2space"]["version"], "0.5.2")
            self.assertEqual(versions["ag2space"]["commit"], "desktop-sha")
            self.assertEqual(versions["sutando"]["commit"], "sutando-sha")
            self.assertEqual(versions["sutando"]["bundled_commit"], "a" * 40)
            self.assertIn("bundled build: " + "a" * 40 + "-dirty", report_feedback.body_with_versions("", versions))

    def test_standalone_ignores_unrelated_neighbor_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "sutando"
            repo.mkdir()
            (repo.parent / "ENGINE_MANIFEST.json").write_text(json.dumps({
                "ag2space": {"version": "8.8.8", "commit": "foreign"},
            }))
            self.assertEqual(report_feedback.build_versions(repo)["ag2space"]["version"], "unknown")

    def test_git_uses_resolver_and_skips_unavailable_binary(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".git").mkdir()
            with mock.patch.object(report_feedback, "git_argv", side_effect=OSError("no runnable git")), \
                    mock.patch.object(subprocess, "check_output") as run:
                self.assertIsNone(report_feedback._git(repo, "rev-parse", "HEAD"))
                run.assert_not_called()
            with mock.patch.object(report_feedback, "git_argv", return_value=["resolved-git", "arg"]), \
                    mock.patch.object(subprocess, "check_output", return_value="abc") as run:
                self.assertEqual(report_feedback._git(repo, "rev-parse", "HEAD"), "abc")
                self.assertEqual(run.call_args.args[0], ["resolved-git", "arg"])
                self.assertEqual(run.call_args.kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")

    def test_git_never_inherits_a_parent_repository(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(subprocess, "check_output") as run:
            self.assertIsNone(report_feedback._git(Path(td), "rev-parse", "HEAD"))
            run.assert_not_called()

    def test_body_tolerates_incomplete_old_draft_versions(self):
        body = report_feedback.body_with_versions("details", {"sutando": {"version": "v1"}})
        self.assertIn("Sutando: v1 (commit: unknown)", body)
        self.assertIn("AG2Space: unknown (commit: unknown)", body)

    def test_git_failure_does_not_prevent_reporting(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".git").mkdir()
            with mock.patch.object(subprocess, "check_output", side_effect=OSError("missing git")):
                self.assertEqual(report_feedback.build_versions(repo)["sutando"]["commit"], "unknown")


class TestReportFeedbackCloudAuth(unittest.TestCase):
    def test_clearing_account_settings_keeps_the_temporary_home(self):
        home = Path.home()
        with mock.patch.dict(os.environ, _BARE_ENV, clear=True):
            self.assertEqual(Path.home(), home)

    def test_reads_migrated_workspace_auth_before_legacy_root(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            migrated = ws / "state" / "auth" / "cloud-auth.json"
            migrated.parent.mkdir(parents=True)
            migrated.write_text(
                json.dumps({"apiBase": "https://canonical.example", "token": "canonical-token"})
            )
            (ws / "cloud-auth.json").write_text(
                json.dumps({"apiBase": "https://legacy.example", "token": "legacy-token"})
            )

            with mock.patch.object(report_feedback, "_keychain_get", return_value=None), \
                    mock.patch.dict(os.environ, _BARE_ENV, clear=True):
                self.assertEqual(
                    report_feedback.read_cloud_auth(ws),
                    ("https://canonical.example", "canonical-token"),
                )

    def test_skips_malformed_auth_file_and_returns_none_when_unsigned(self):
        # Invalid JSON in the canonical file must be swallowed (except: continue),
        # and with no other source and no metering env, the result is (None, None).
        # Isolate from the real machine's ~/.sutando auth by pinning a fake home,
        # and from its Keychain by stubbing the keychain tier.
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as fake_home:
            ws = Path(td)
            bad = ws / "state" / "auth" / "cloud-auth.json"
            bad.parent.mkdir(parents=True)
            bad.write_text("{not valid json")
            with mock.patch("pathlib.Path.home", return_value=Path(fake_home)), \
                    mock.patch.object(report_feedback, "_keychain_get", return_value=None), \
                    mock.patch.dict(os.environ, _BARE_ENV, clear=True):
                self.assertEqual(report_feedback.read_cloud_auth(ws), (None, None))

    def test_dedupes_repeated_candidate_paths(self):
        # When the passed workspace IS the packaged-app workspace, two candidate
        # probe paths collide; the second must be skipped (seen-set continue).
        with tempfile.TemporaryDirectory() as fake_home:
            app_ws = Path(fake_home) / ".sutando" / "repo" / "workspace"
            with mock.patch("pathlib.Path.home", return_value=Path(fake_home)), \
                    mock.patch.object(report_feedback, "_keychain_get", return_value=None), \
                    mock.patch.dict(os.environ, _BARE_ENV, clear=True):
                # No files exist under the fake home, so this returns (None, None)
                # after exercising the dedup continue on the colliding path.
                self.assertEqual(report_feedback.read_cloud_auth(app_ws), (None, None))

    def test_reads_token_from_metering_env(self):
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as fake_home:
            ws = Path(td)  # no auth files present
            env = {
                "SUTANDO_METERING_HEADERS": json.dumps({"Authorization": "Bearer env-tok"}),
                "SUTANDO_METERING_ENDPOINT": "https://metered.example/api/usage/v2",
            }
            with mock.patch("pathlib.Path.home", return_value=Path(fake_home)), \
                    mock.patch.object(report_feedback, "_keychain_get", return_value=None), \
                    mock.patch.dict(os.environ, env, clear=True):
                base, token = report_feedback.read_cloud_auth(ws)
            self.assertEqual(token, "env-tok")
            self.assertEqual(base, "https://metered.example")

    def test_malformed_metering_env_is_swallowed(self):
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as fake_home:
            ws = Path(td)
            with mock.patch("pathlib.Path.home", return_value=Path(fake_home)), \
                    mock.patch.object(report_feedback, "_keychain_get", return_value=None), \
                    mock.patch.dict(os.environ, {"SUTANDO_METERING_HEADERS": "{bad"}, clear=True):
                self.assertEqual(report_feedback.read_cloud_auth(ws), (None, None))

    def test_retired_apibase_in_auth_file_is_normalized(self):
        # A stale Electron-era file recording the retired .ai origin must not
        # steer the bearer into the redirect that drops it.
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            rec = ws / "state" / "auth" / "cloud-auth.json"
            rec.parent.mkdir(parents=True)
            rec.write_text(json.dumps({"apiBase": "https://sutando.ag2.ai", "token": "t"}))
            with mock.patch.object(report_feedback, "_keychain_get", return_value=None), \
                    mock.patch.dict(os.environ, _BARE_ENV, clear=True):
                self.assertEqual(
                    report_feedback.read_cloud_auth(ws),
                    ("https://sutando.s.space", "t"),
                )

    def test_keychain_tier_used_when_no_auth_file(self):
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as fake_home:
            ws = Path(td)
            with mock.patch("pathlib.Path.home", return_value=Path(fake_home)), \
                    mock.patch.object(
                        report_feedback, "_keychain_get",
                        side_effect=lambda k: "sutk_key" if k == report_feedback.origin_vault_key(
                            "https://sutando.s.space") else None,
                    ), \
                    mock.patch.dict(os.environ, _BARE_ENV, clear=True):
                self.assertEqual(
                    report_feedback.read_cloud_auth(ws),
                    ("https://sutando.s.space", "sutk_key"),
                )


class TestReportFeedbackStampedAccount(unittest.TestCase):
    def test_under_a_stamp_every_keychain_key_is_a_candidate(self):
        cur = report_feedback.origin_vault_key("https://sutando.s.space")
        store = {cur: "sutk_B", "AG2_CLOUD_TOKEN": "sutk_A"}
        ids = {"sutk_A": "u-A", "sutk_B": "u-B"}
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as fake_home:
            ws = Path(td)
            (ws / "state").mkdir()
            (ws / "state" / "station-core-stamp.json").write_text(json.dumps({"version": 1, "cloud_user_id": "u-A"}))
            with mock.patch("pathlib.Path.home", return_value=Path(fake_home)), \
                    mock.patch.object(report_feedback, "_keychain_get", side_effect=store.get), \
                    mock.patch.object(report_feedback.cloud_auth, "_USER_IDS", {}), \
                    mock.patch.object(report_feedback.cloud_auth, "cloud_request",
                                      side_effect=lambda b, t, *a, **k: {"id": ids[t]}), \
                    mock.patch.dict(os.environ, _BARE_ENV, clear=True):
                self.assertEqual(report_feedback.read_cloud_auth(ws), ("https://sutando.s.space", "sutk_A"))


class TestKeychainAuth(unittest.TestCase):
    # Exact key strings the host derives (cloud_session.rs origin_key_suffix):
    # a drifted slug or FNV hash silently orphans every stored session.
    def test_origin_vault_key_matches_host_derivation(self):
        self.assertEqual(
            report_feedback.origin_vault_key("https://sutando.ag2.space"),
            "AG2_CLOUD_TOKEN_HTTPS___SUTANDO_AG2_SPACE_F35E6C6AC0ABE4A4",
        )
        self.assertEqual(
            report_feedback.origin_vault_key("https://sutando.ag2.ai"),
            "AG2_CLOUD_TOKEN_HTTPS___SUTANDO_AG2_AI_9BCEA08BA2108268",
        )

    def test_signed_out_sentinel_reads_as_not_signed_in(self):
        with mock.patch.object(
            report_feedback, "_keychain_get", return_value=report_feedback.SIGNED_OUT_SENTINEL
        ), mock.patch.dict(os.environ, _BARE_ENV, clear=True):
            self.assertEqual(report_feedback.read_keychain_auth(), (None, None))

    def test_retired_origin_key_carries_over_to_default_origin(self):
        retired_key = report_feedback.origin_vault_key("https://sutando.ag2.ai")

        def keychain(key):
            return "sutk_old" if key == retired_key else None

        with mock.patch.object(report_feedback, "_keychain_get", side_effect=keychain), \
                mock.patch.dict(os.environ, _BARE_ENV, clear=True):
            # The base returned is the ACTIVE origin, never the retired one
            # (sending a bearer to the retired host drops it on the redirect).
            self.assertEqual(
                report_feedback.read_keychain_auth(),
                ("https://sutando.s.space", "sutk_old"),
            )

    def test_no_retired_fallback_for_non_default_origin(self):
        retired_key = report_feedback.origin_vault_key("https://sutando.ag2.ai")

        def keychain(key):
            return "sutk_old" if key == retired_key else None

        with mock.patch.object(report_feedback, "_keychain_get", side_effect=keychain), \
                mock.patch.dict(os.environ, {"AG2_CLOUD_ORIGIN": "http://localhost:3000"}, clear=True):
            self.assertEqual(report_feedback.read_keychain_auth(), (None, None))

    def test_keychain_get_reads_via_security_cli(self):
        ok = mock.Mock(returncode=0, stdout=b"sutk_tok\n")
        with mock.patch.object(report_feedback.sys, "platform", "darwin"), \
                mock.patch.object(report_feedback.subprocess, "run", return_value=ok) as run:
            self.assertEqual(report_feedback._keychain_get("K"), "sutk_tok")
        self.assertIn("find-generic-password", run.call_args.args[0])

    def test_keychain_get_absent_key_empty_value_and_error_read_as_none(self):
        missing = mock.Mock(returncode=44, stdout=b"")
        empty = mock.Mock(returncode=0, stdout=b"\n")
        with mock.patch.object(report_feedback.sys, "platform", "darwin"):
            with mock.patch.object(report_feedback.subprocess, "run", return_value=missing):
                self.assertIsNone(report_feedback._keychain_get("K"))
            with mock.patch.object(report_feedback.subprocess, "run", return_value=empty):
                self.assertIsNone(report_feedback._keychain_get("K"))
            with mock.patch.object(report_feedback.subprocess, "run", side_effect=OSError("no cli")):
                self.assertIsNone(report_feedback._keychain_get("K"))

    def test_keychain_get_is_darwin_only(self):
        with mock.patch.object(report_feedback.sys, "platform", "linux"), \
                mock.patch.object(report_feedback.subprocess, "run") as run:
            self.assertIsNone(report_feedback._keychain_get("K"))
        self.assertEqual(run.call_count, 0)

    def test_bare_legacy_key_is_last_resort(self):
        def keychain(key):
            return "sutk_bare" if key == "AG2_CLOUD_TOKEN" else None

        with mock.patch.object(report_feedback, "_keychain_get", side_effect=keychain), \
                mock.patch.dict(os.environ, _BARE_ENV, clear=True):
            self.assertEqual(
                report_feedback.read_keychain_auth(),
                ("https://sutando.s.space", "sutk_bare"),
            )


class TestPrefs(unittest.TestCase):
    def test_missing_file_files_nothing_automatically(self):
        # Absence is not consent: no automatic report and no log excerpt.
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(
                report_feedback.read_prefs(Path(td)),
                {"autoReport": False, "sendLogs": False, "askFirst": False},
            )

    def test_only_an_explicit_true_enables_automatic_reports(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "state").mkdir()
            p = ws / "state" / "feedback-prefs.json"
            p.write_text(json.dumps({"sendLogs": True}))
            self.assertFalse(report_feedback.read_prefs(ws)["autoReport"])
            p.write_text(json.dumps({"autoReport": True}))
            self.assertTrue(report_feedback.read_prefs(ws)["autoReport"])

    def test_reads_written_values(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "state").mkdir()
            (ws / "state" / "feedback-prefs.json").write_text(
                json.dumps({"autoReport": False, "sendLogs": False, "askFirst": False})
            )
            self.assertEqual(
                report_feedback.read_prefs(ws),
                {"autoReport": False, "sendLogs": False, "askFirst": False},
            )

    def test_corrupt_or_nonbool_values_fall_back_to_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "state").mkdir()
            p = ws / "state" / "feedback-prefs.json"
            p.write_text("{not json")
            self.assertEqual(report_feedback.read_prefs(ws), {"autoReport": False, "sendLogs": False, "askFirst": False})
            # Each key falls back to its OWN default, and an explicit True for
            # sendLogs must still be honoured or the opt-in is unusable.
            p.write_text(json.dumps({"autoReport": "no", "sendLogs": True}))
            self.assertEqual(report_feedback.read_prefs(ws), {"autoReport": False, "sendLogs": True, "askFirst": False})


class TestAskFirst(unittest.TestCase):
    """Ask-first parks the report and registers its card in the HITL store; the click files or drops it."""

    def _run(self, argv):
        with mock.patch.object(sys, "argv", ["report-feedback.py", *argv]):
            report_feedback.main()

    def _ws(self, td, prefs=None):
        ws = Path(td); (ws / "state").mkdir()
        if prefs is not None:
            # Ask-first cases exercise automatic reporting, so they opt in explicitly.
            (ws / "state" / "feedback-prefs.json").write_text(json.dumps({"autoReport": True, **prefs}))
        return ws

    def test_decide_skip_drops_the_draft_without_filing(self):
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td)
            did = report_feedback.write_draft(ws, {"kind": "bug", "severity": "medium", "title": "t", "body": "b", "auto": True})
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.object(report_feedback, "read_cloud_auth", side_effect=AssertionError("must not file")):
                self._run(["--decide", did, "skip"])  # the documented form: no --title
            self.assertEqual(report_feedback.list_drafts(ws), [])

    def test_decide_file_posts_the_parked_report_and_records_it(self):
        posted = []
        def _capture(req, timeout=None):
            posted.append((req.full_url, json.loads(req.data.decode()))); return _FakeResp()
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td, {"sendLogs": False})
            incident_versions = {"sutando": {"version": "v1", "commit": "abc"},
                                 "ag2space": {"version": "v2", "commit": "def"}}
            with mock.patch.object(report_feedback, "build_versions", return_value=incident_versions):
                did = report_feedback.write_draft(ws, {"kind": "bug", "severity": "high", "title": "relay down", "body": "details", "auto": True})
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                    mock.patch.object(report_feedback.urllib.request, "urlopen", side_effect=_capture):
                self._run(["--decide", did, "file"])
            self.assertEqual(posted[0][0], "https://x/api/feedback")
            body = posted[0][1]
            self.assertEqual((body["title"], body["severity"], body["context"]["owner_approved"]), ("relay down", "high", True))
            self.assertIn("- Sutando: v1 (commit: abc)", body["body"])
            self.assertIn("- AG2Space: v2 (commit: def)", body["body"])
            self.assertEqual(body["context"]["versions"], incident_versions)
            self.assertTrue(body["context"]["logs_opted_out"])
            self.assertEqual(report_feedback.list_drafts(ws), [])

    def test_drafts_runs_without_a_title_and_lists_what_is_parked(self):
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td)
            did = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "t", "body": "b"})
            buf = io.StringIO()
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    contextlib.redirect_stdout(buf):
                self._run(["--drafts"])
            self.assertEqual([d["id"] for d in json.loads(buf.getvalue())], [did])

    def test_filing_still_requires_a_title(self):
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td)
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    self.assertRaises(SystemExit) as cm:
                self._run(["--body", "no title given"])
            self.assertEqual(cm.exception.code, 1)

    def test_draft_store_tolerates_junk_and_absence(self):
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td)
            did = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "t", "body": "b"})
            (report_feedback._drafts_dir(ws) / "fb_corrupt.json").write_text("{not json")
            self.assertEqual([d["id"] for d in report_feedback.list_drafts(ws)], [did])
            self.assertIsNone(report_feedback.load_draft(ws, "fb_0123456789"))
            report_feedback.drop_draft(ws, "fb_0123456789")  # absent is the dropped state, not an error

    def test_decide_refuses_a_bad_choice_a_missing_draft_and_a_signed_out_host(self):
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td)
            did = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "t", "body": "b", "auto": True})
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws):
                with self.assertRaises(SystemExit) as cm:
                    self._run(["--decide", did, "maybe"])
                self.assertEqual(cm.exception.code, 1)
                with self.assertRaises(SystemExit) as cm:
                    self._run(["--decide", "fb_nope", "file"])
                self.assertEqual(cm.exception.code, 1)
                with mock.patch.object(report_feedback, "read_cloud_auth", return_value=(None, None)):
                    with self.assertRaises(SystemExit) as cm:
                        self._run(["--decide", did, "file"])
                    self.assertEqual(cm.exception.code, 2)
                refused = type("Refused", (tuple,), {"refused": "account_changed", "stamp_user_id": "u-A",
                                                      "credential_user_ids": ("u-B",)})((None, None))
                out = io.StringIO()
                with mock.patch.object(report_feedback, "read_cloud_auth", return_value=refused), \
                        contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
                    self._run(["--decide", did, "file"])
                self.assertEqual(cm.exception.code, 2)
                self.assertIn("ACCOUNT_REFUSED: This agent's AG2 Cloud credentials belong to u-B", out.getvalue())
            self.assertEqual(len(report_feedback.list_drafts(ws)), 1, "a refused decision keeps the draft parked")

    def test_decide_file_attaches_logs_when_allowed_and_explains_their_absence(self):
        posted = []
        def _capture(req, timeout=None):
            posted.append(json.loads(req.data.decode())); return _FakeResp()
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td, {"sendLogs": True})
            d1 = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "with logs", "body": "b", "auto": False})
            d2 = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "no logs on disk", "body": "b", "auto": False})
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                    mock.patch.object(report_feedback.urllib.request, "urlopen", side_effect=_capture):
                with mock.patch.object(report_feedback, "logs_excerpt", return_value=("tail of log", ["a.log"])):
                    self._run(["--decide", d1, "file"])
                with mock.patch.object(report_feedback, "logs_excerpt", return_value=("", [])), \
                        mock.patch.object(report_feedback, "why_no_logs", return_value="no logs dir"):
                    self._run(["--decide", d2, "file"])
            self.assertEqual((posted[0]["context"]["last_logs_excerpt"], posted[0]["context"]["log_files"]), ("tail of log", ["a.log"]))
            self.assertEqual(posted[1]["context"]["logs_omitted"], "no logs dir")
            self.assertEqual(report_feedback.list_drafts(ws), [])

    def test_decide_file_reports_api_and_transport_errors_and_keeps_the_draft(self):
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td)
            did = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "t", "body": "b", "auto": True})
            http_err = urllib.error.HTTPError("https://x/api/feedback", 500, "boom", {}, io.BytesIO(b"server said no"))
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")):
                with mock.patch.object(report_feedback, "post_feedback", side_effect=http_err):
                    with self.assertRaises(SystemExit) as cm:
                        self._run(["--decide", did, "file"])
                    self.assertEqual(cm.exception.code, 1)
                with mock.patch.object(report_feedback, "post_feedback", side_effect=OSError("offline")):
                    with self.assertRaises(SystemExit) as cm:
                        self._run(["--decide", did, "file"])
                    self.assertEqual(cm.exception.code, 1)
            # a 5xx and a transport error both leave the draft in flight: held for the owner, not a
            # plain draft a retry would post again
            self.assertEqual(report_feedback.list_drafts(ws), [])
            self.assertEqual([d["id"] for d in report_feedback.list_drafts(ws, state="posting")], [did])

    def _hitl(self, ws):
        return report_feedback.hitl_manager(ws)

    def test_auto_with_ask_first_registers_a_card_in_the_hitl_store_and_files_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td, {"askFirst": True, "autoReport": True})
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.dict(os.environ, {"REMOTE_TASK_URL": "", "REMOTE_TASK_TOKEN": ""}), \
                    mock.patch.object(report_feedback.urllib.request, "urlopen", side_effect=AssertionError("nothing is posted")), \
                    mock.patch.object(report_feedback, "read_cloud_auth", side_effect=AssertionError("must not file")):
                self._run(["--title", "gateway dropped the relay", "--auto"])
                self._run(["--recovery", report_feedback.list_drafts(ws)[0]["id"], "failed"])
            drafts = report_feedback.list_drafts(ws)
            self.assertEqual(len(drafts), 1)
            reqs = self._hitl(ws).active()
            self.assertEqual(len(reqs), 1)
            req = reqs[0]
            self.assertEqual((req.runtime, req.kind, req.guard, req.status), ("report-feedback", "choice", drafts[0]["id"], "pending"))
            self.assertEqual([a.id for a in req.actions], ["file", "file_no_logs", "skip"])
            self.assertEqual(req.subject["draft_id"], drafts[0]["id"])
            # the ask is the throttled event: the ledger is written now, not at filing
            self.assertFalse(report_feedback.check_auto_gate(ws, "gateway dropped the relay")[0])
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    self.assertRaises(SystemExit) as cm:
                self._run(["--title", "gateway dropped the relay", "--auto"])
                self._run(["--recovery", report_feedback.list_drafts(ws)[0]["id"], "failed"])
            self.assertEqual(cm.exception.code, 3, "an identical ask is deduped")
            self.assertEqual(len(self._hitl(ws).active()), 1, "no second card")

    def test_bare_ask_honours_the_off_switch_and_the_cap(self):
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td, {"autoReport": False})
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    self.assertRaises(SystemExit) as cm:
                self._run(["--title", "x", "--ask"])
            self.assertEqual(cm.exception.code, 3)
            self.assertEqual(report_feedback.list_drafts(ws), [])
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td)
            for i in range(report_feedback.AUTO_DAILY_CAP):
                report_feedback.record_auto_report(ws, f"bug {i}")
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    self.assertRaises(SystemExit) as cm:
                self._run(["--title", "one more", "--ask"])
            self.assertEqual(cm.exception.code, 3)
            self.assertEqual(report_feedback.list_drafts(ws), [], "a capped ask parks nothing")

    def test_a_failed_registration_keeps_the_draft_and_apply_retries_it(self):
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td, {})
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.object(report_feedback, "register_ask", side_effect=OSError("store locked")), \
                    self.assertRaises(SystemExit) as cm:
                self._run(["--title", "kept", "--ask"])
            self.assertEqual(cm.exception.code, 3, "retryable, not an error")
            self.assertEqual(len(report_feedback.list_drafts(ws)), 1, "the report is not lost")
            self.assertEqual(self._hitl(ws).active(), [])
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws):
                self._run(["--apply"])
            self.assertEqual(len(self._hitl(ws).active()), 1, "--apply registered the parked draft")

    def test_draft_ids_outside_the_grammar_never_become_paths(self):
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td)
            victim = ws / "victim.json"
            victim.write_text(json.dumps({"id": "x", "payload": {"title": "t"}}))
            # The drafts dir must exist for `..` to resolve through it: without it every path fails
            # ENOENT and the traversal is masked, not refused (a control that cannot go red).
            good = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "t", "body": "b"})
            for bad in ("../../victim", "../victim", "fb_../victim", "fb_ABCDEF0123", "fb_short", "", "hitl_deadbeef00"):
                self.assertIsNone(report_feedback.load_draft(ws, bad), bad)
                self.assertEqual(report_feedback.decide(ws, {}, bad, "skip"), 1, bad)
                with self.assertRaises(ValueError):
                    report_feedback.drop_draft(ws, bad)
            self.assertTrue(victim.exists(), "a traversal id must not read or unlink outside the drafts dir")
            self.assertRegex(good, r"^fb_[0-9a-f]{10}$")
            self.assertEqual(report_feedback.decide(ws, {}, good, "skip"), 0)

    def test_a_relay_click_is_applied_by_the_bridge_and_apply_files_the_draft(self):
        """The real round trip: ask → requirement in the store → the bridge's task-relay click
        handler applies the click → --apply files the parked report and resolves the card."""
        import importlib
        for pth in (str(Path(__file__).resolve().parent.parent / "packages" / "ag2-sparrow"),):
            if pth not in sys.path:
                sys.path.insert(0, pth)
        posted = []
        def _capture(req, timeout=None):
            posted.append((req.full_url, json.loads(req.data.decode()))); return _FakeResp()
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td, {"askFirst": True, "sendLogs": False})
            (ws / "tasks").mkdir(); (ws / "results").mkdir()
            from ag2_sparrow._dirs import set_dirs
            set_dirs(task_dir=ws / "tasks", result_dir=ws / "results", state_dir=ws / "state")
            rgb = importlib.import_module("ag2_sparrow.remote_gateway_bridge")
            owner = "@owner:ag2.space"
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.dict(os.environ, {"SPARROW_HA_OWNER": owner}):
                self._run(["--title", "relay down", "--body", "details", "--severity", "high", "--auto"])
                self._run(["--recovery", report_feedback.list_drafts(ws)[0]["id"], "failed"])
                req = self._hitl(ws).active()[0]
                click = {"id": "task-click1", "channel_id": "!dm:ag2.space", "user_id": owner, "source_message_id": "$c",
                         "task": "File this bug report",
                         "hitl_action": {"hitl_id": req.id, "expected_revision": req.revision, "action_id": "file", "guard": req.guard}}
                with mock.patch.object(rgb, "_STATE", ws / "state"):
                    out = rgb._handle_hitl_action(click)
                # False = the bridge keeps the click on the task path: the core takes a turn on it,
                # and the turn's Stop hook is what files the draft. Nobody types --apply.
                self.assertIs(out, False)
                after = self._hitl(ws).get(req.id)
                self.assertEqual((after.status, after.chosen_action), ("in_progress", "file"))
                # a stranger's click on the same card is ignored and changes nothing
                stranger = dict(click, user_id="@someone:ag2.space", id="task-click2")
                with mock.patch.object(rgb, "_STATE", ws / "state"):
                    self.assertEqual(rgb._handle_hitl_action(stranger), "ignored")
                import importlib.util
                spec = importlib.util.spec_from_file_location("apply_clicks_hook_rt", Path(__file__).resolve().parent.parent / "skills" / "report-feedback" / "hooks" / "apply-clicks.py")
                hook = importlib.util.module_from_spec(spec); spec.loader.exec_module(hook)
                with mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                        mock.patch.object(report_feedback.urllib.request, "urlopen", side_effect=_capture):
                    self.assertEqual(hook.main(workspace=ws, rf=report_feedback), 0)
            self.assertEqual(posted[0][0], "https://x/api/feedback")
            body = posted[0][1]
            self.assertEqual((body["title"], body["severity"], body["context"]["owner_approved"]), ("relay down", "high", True))
            self.assertEqual(report_feedback.list_drafts(ws), [])
            self.assertEqual(self._hitl(ws).get(req.id).status, "resolved")
            self.assertEqual(len(report_feedback._read_auto_state(ws)), 1, "asked once, filed once: one ledger entry")

    def test_apply_keeps_a_click_it_cannot_complete_and_cancels_one_whose_draft_is_gone(self):
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td)
            did = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "t", "body": "b", "auto": True})
            m = self._hitl(ws)
            rid = report_feedback.register_ask(ws, did, "t", "host")
            from hitl.schema import ActionReply
            m.apply_action(ActionReply(hitl_id=rid, expected_revision=1, action_id="file", guard=did))
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.object(report_feedback, "read_cloud_auth", return_value=(None, None)):
                self._run(["--apply"])
            self.assertEqual(m.get(rid).status, "in_progress", "signed out: the click waits")
            self.assertEqual(len(report_feedback.list_drafts(ws)), 1)
            report_feedback.drop_draft(ws, did)  # decided by hand meanwhile
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws):
                self._run(["--apply"])
            self.assertEqual(m.get(rid).status, "cancelled")

    def test_decide_by_hand_resolves_the_card(self):
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td)
            did = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "t", "body": "b", "auto": True})
            rid = report_feedback.register_ask(ws, did, "t", "host")
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws):
                self._run(["--decide", did, "skip"])  # a clean decision returns; only failures exit
            self.assertEqual(self._hitl(ws).get(rid).status, "resolved")
            self.assertEqual(report_feedback.list_drafts(ws), [])

    def test_a_clean_process_asks_and_registers_the_card(self):
        """Codex's control: a fresh interpreter, nothing imported before the ask. At 68e48b61 the
        schema import ran before the engine path was set and every first ask parked with exit 3."""
        import subprocess
        script = Path(__file__).resolve().parent.parent / "skills" / "report-feedback" / "report-feedback.py"
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td, {"askFirst": True})
            code = (
                "import importlib.util, sys; from pathlib import Path\n"
                f"spec = importlib.util.spec_from_file_location('rf', {str(script)!r}); rf = importlib.util.module_from_spec(spec); spec.loader.exec_module(rf)\n"
                f"rf.resolve_workspace = lambda: Path({td!r})\n"
                "sys.argv = ['report-feedback.py', '--title', 'clean run', '--auto']; rf.main()\n"
                "sys.argv = ['report-feedback.py', '--recovery', rf.list_drafts(rf.resolve_workspace())[0]['id'], 'failed']; rf.main()"
            )
            r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("RECOVERY:", r.stdout)
            self.assertEqual(len(self._hitl(ws).active()), 1, "the card exists after one clean ask")

    def test_a_retry_after_the_post_landed_does_not_post_again(self):
        """Receipt transition: post → rename the draft to its receipt → resolve. A failure after the
        post leaves the receipt; the retry closes the card from it and posts nothing."""
        posted = []
        def _capture(req, timeout=None):
            posted.append(json.loads(req.data.decode())); return _FakeResp()
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td, {"sendLogs": False})
            did = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "once", "body": "b", "auto": True})
            m = self._hitl(ws)
            rid = report_feedback.register_ask(ws, did, "once", "host")
            from hitl.schema import ActionReply
            from hitl.manager import HitlManager
            m.apply_action(ActionReply(hitl_id=rid, expected_revision=1, action_id="file", guard=did))
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                    mock.patch.object(report_feedback.urllib.request, "urlopen", side_effect=_capture):
                with mock.patch.object(HitlManager, "resolve", side_effect=OSError("store lock lost")):
                    with self.assertRaises(OSError):
                        self._run(["--apply"])
                self.assertEqual(len(posted), 1)
                self.assertTrue(report_feedback.filed_receipt(ws, did).exists(), "the receipt survives the failure")
                self.assertEqual(m.get(rid).status, "in_progress")
                self._run(["--apply"])
            self.assertEqual(len(posted), 1, "the retry must not post a second report")
            self.assertEqual(m.get(rid).status, "resolved")
            self.assertFalse(report_feedback.filed_receipt(ws, did).exists())
            self.assertEqual(report_feedback.list_drafts(ws), [])
            self.assertEqual(posted[0]["context"]["idempotency_key"], did)

    def test_the_stop_hook_applies_a_click_without_anyone_running_apply(self):
        """The skill-owned executor: the manifest declares a Stop hook, discovery sees it, and the
        hook's entry point finishes an answered card with nobody typing --apply. A hook must never
        raise (it would block the agent), so a broken store is swallowed and retried next turn."""
        import importlib.util
        repo = Path(__file__).resolve().parent.parent
        sys.path.insert(0, str(repo / "src"))
        from skill_hooks import discover
        hooks = [r for r in discover(repo) if r[1] == "apply-clicks.py"]
        self.assertEqual([h[0] for h in hooks], ["Stop"])
        spec = importlib.util.spec_from_file_location("apply_clicks_hook", repo / "skills" / "report-feedback" / "hooks" / "apply-clicks.py")
        h = importlib.util.module_from_spec(spec); spec.loader.exec_module(h)
        self.assertTrue(hasattr(h.load_rf(), "apply_clicks"), "the hook loads the sibling script from disk")
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td)
            self.assertEqual(h.main(workspace=ws, rf=report_feedback), 0, "nothing pending: a no-op")
            did = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "t", "body": "b", "auto": True})
            m = self._hitl(ws)
            rid = report_feedback.register_ask(ws, did, "t", "host")
            from hitl.schema import ActionReply
            m.apply_action(ActionReply(hitl_id=rid, expected_revision=1, action_id="skip", guard=did))
            self.assertEqual(report_feedback.pending_clicks(ws), 1)
            self.assertEqual(h.main(workspace=ws, rf=report_feedback), 0)
            self.assertEqual(m.get(rid).status, "resolved", "the hook finished the click")
            self.assertEqual(report_feedback.list_drafts(ws), [])
            self.assertEqual(report_feedback.pending_clicks(ws), 0)
            with mock.patch.object(report_feedback, "apply_clicks", side_effect=RuntimeError("store gone")):
                m.create(report_feedback.hitl_manager(ws).get(rid).__class__(kind="choice", runtime="report-feedback", message="x", guard="fb_0000000000", chosen_action="skip", status="in_progress"))
                self.assertEqual(h.main(workspace=ws, rf=report_feedback), 0, "a raising apply never escapes the hook")

    def test_apply_cancels_a_card_with_a_foreign_guard_and_a_receipt_is_a_finished_filing(self):
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td)
            m = self._hitl(ws)
            from hitl.schema import Action, ActionReply, HumanRequirement
            # A requirement in this skill's runtime whose guard is not a draft id can only be foreign or forged.
            odd = m.create(HumanRequirement(kind="choice", runtime="report-feedback", message="x", guard="../../etc",
                                            device={"id": "report-feedback:odd"},
                                            actions=[Action(id="skip", kind="confirmation", label="Skip")]))
            m.apply_action(ActionReply(hitl_id=odd.id, expected_revision=1, action_id="skip", guard="../../etc"))
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws):
                self._run(["--apply"])
            self.assertEqual(m.get(odd.id).status, "cancelled")
            # A receipt means the post landed: deciding again is a no-op success, never a second post.
            did = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "t", "body": "b"})
            report_feedback.mark_posting(ws, did)
            report_feedback.mark_filed(ws, did)
            with mock.patch.object(report_feedback, "read_cloud_auth", side_effect=AssertionError("must not post")):
                self.assertEqual(report_feedback.decide(ws, {}, did, "file"), 0)
            self.assertTrue(report_feedback.filed_receipt(ws, did).exists())
            with mock.patch.object(report_feedback, "hitl_manager", side_effect=OSError("no store")):
                self.assertEqual(report_feedback.pending_clicks(ws), 0, "no store reads as nothing pending")

    def test_an_indeterminate_post_is_held_and_never_re_posted_on_a_guess(self):
        """The in-flight marker covers the window Codex named: a death between the 2xx and the receipt
        (here: mark_filed raising) and a transport error with no answer both leave <id>.posting, and the
        next --apply holds it instead of posting again. A definite server error restores the draft."""
        posted = []
        def _capture(req, timeout=None):
            posted.append(json.loads(req.data.decode())); return _FakeResp()
        from hitl.schema import ActionReply
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td, {"sendLogs": False})
            did = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "once", "body": "b", "auto": True})
            m = self._hitl(ws)
            rid = report_feedback.register_ask(ws, did, "once", "host")
            m.apply_action(ActionReply(hitl_id=rid, expected_revision=1, action_id="file", guard=did))
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                    mock.patch.object(report_feedback.urllib.request, "urlopen", side_effect=_capture):
                # crash after the 2xx, before the receipt
                with mock.patch.object(report_feedback, "mark_filed", side_effect=OSError("died")):
                    with self.assertRaises(OSError):
                        self._run(["--apply"])
                self.assertEqual(len(posted), 1)
                self.assertTrue(report_feedback.posting_marker(ws, did).exists())
                self.assertEqual(report_feedback.list_drafts(ws), [])
                self.assertEqual([d["id"] for d in report_feedback.list_drafts(ws, state="posting")], [did])
                self._run(["--apply"])  # held: no second post; the answered card closes and a new card asks
                self.assertEqual(len(posted), 1, "an indeterminate outcome is never re-posted on a guess")
                self.assertEqual(m.get(rid).status, "resolved", "the click was consumed; the question moved to a new card")
                held = [r for r in m.active() if r.guard == f"{did}:held"]
                self.assertEqual(len(held), 1, "a held draft is owner-visible as its own card")
                self.assertTrue(held[0].turn_on_action)
                self.assertEqual([a.id for a in held[0].actions], ["file", "skip"])
                self._run(["--apply"])  # idempotent: the held card is not duplicated
                self.assertEqual(len([r for r in m.active() if r.guard == f"{did}:held"]), 1)
                # the owner clicks Skip on the held card: the in-flight draft is dropped, the card closes
                m.apply_action(ActionReply(hitl_id=held[0].id, expected_revision=held[0].revision, action_id="skip", guard=held[0].guard))
                self._run(["--apply"])
                self.assertFalse(report_feedback.posting_marker(ws, did).exists())
                self.assertEqual(m.get(held[0].id).status, "resolved")
                self.assertEqual(len(posted), 1)
            # a transport error with no answer is the same shape
            did2 = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "two", "body": "b", "auto": True})
            with mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                    mock.patch.object(report_feedback, "post_feedback", side_effect=OSError("connection reset")):
                self.assertEqual(report_feedback.decide(ws, {"sendLogs": False}, did2, "file"), 1)
            self.assertTrue(report_feedback.posting_marker(ws, did2).exists(), "no answer: held, not a draft")
            # a client error proves no write: the draft is a draft again, a retry may post
            did3 = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "three", "body": "b", "auto": True})
            bad_req = urllib.error.HTTPError("https://x/api/feedback", 400, "bad", {}, io.BytesIO(b"invalid_payload"))
            with mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                    mock.patch.object(report_feedback, "post_feedback", side_effect=bad_req):
                self.assertEqual(report_feedback.decide(ws, {"sendLogs": False}, did3, "file"), 1)
            self.assertIsNotNone(report_feedback.load_draft(ws, did3), "a 4xx is an answer that proves no write")
            self.assertFalse(report_feedback.posting_marker(ws, did3).exists())
            # a 5xx can follow a committed write: it proves nothing, so it is held like no answer at all
            did4 = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "four", "body": "b", "auto": True})
            srv_err = urllib.error.HTTPError("https://x/api/feedback", 500, "boom", {}, io.BytesIO(b"no"))
            with mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                    mock.patch.object(report_feedback, "post_feedback", side_effect=srv_err):
                self.assertEqual(report_feedback.decide(ws, {"sendLogs": False}, did4, "file"), 1)
            self.assertTrue(report_feedback.posting_marker(ws, did4).exists(), "a 5xx is held, never a free retry")
            self.assertIsNone(report_feedback.load_draft(ws, did4))
            # and an explicit --decide file on an in-flight draft is the owner re-posting on purpose
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                    mock.patch.object(report_feedback.urllib.request, "urlopen", side_effect=_capture):
                self._run(["--decide", did2, "file"])
            self.assertEqual(len(posted), 2)
            self.assertFalse(report_feedback.posting_marker(ws, did2).exists())

    def test_held_card_edge_cases_settled_by_hand_failing_repost_and_decide_closes_it(self):
        from hitl.schema import ActionReply
        with tempfile.TemporaryDirectory() as td:
            ws = self._ws(td, {"sendLogs": False})
            m = self._hitl(ws)
            # 1. a held card whose draft was settled by hand meanwhile is cancelled, not run
            d1 = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "one", "body": "b"})
            h1 = report_feedback.register_held(ws, m, d1, "one", "host")
            report_feedback.drop_draft(ws, d1)
            m.apply_action(ActionReply(hitl_id=h1, expected_revision=1, action_id="file", guard=f"{d1}:held"))
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws):
                self._run(["--apply"])
            self.assertEqual(m.get(h1).status, "cancelled")
            # 2. a held click whose re-post fails keeps the card and the in-flight draft
            d2 = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "two", "body": "b"})
            report_feedback.mark_posting(ws, d2)
            h2 = report_feedback.register_held(ws, m, d2, "two", "host")
            m.apply_action(ActionReply(hitl_id=h2, expected_revision=1, action_id="file", guard=f"{d2}:held"))
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.object(report_feedback, "read_cloud_auth", return_value=(None, None)):
                self._run(["--apply"])
            self.assertEqual(m.get(h2).status, "in_progress")
            # 3. a by-hand --decide on a draft with a held card closes that card too
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws):
                self._run(["--decide", d2, "skip"])
            self.assertEqual(m.get(h2).status, "resolved")
            self.assertFalse(report_feedback.posting_marker(ws, d2).exists())

    def test_reply_labels_map_to_decisions(self):
        f = report_feedback.decision_for_reply
        self.assertEqual(f("File this bug report"), "file")
        self.assertEqual(f("File without logs — the log has a client name"), "file_no_logs")
        self.assertEqual(f("skip"), "skip")
        self.assertIsNone(f("thanks"))


class TestAutoGate(unittest.TestCase):
    def test_first_report_passes_and_duplicate_is_deduped(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            now = 1_000_000.0
            ok, _ = report_feedback.check_auto_gate(ws, "Bridge crash", now)
            self.assertTrue(ok)
            report_feedback.record_auto_report(ws, "Bridge crash", now)
            ok, reason = report_feedback.check_auto_gate(ws, "bridge  CRASH", now + 60)
            self.assertFalse(ok, "same title (case/whitespace-insensitive) must dedupe")
            self.assertIn("identical", reason)
            ok, _ = report_feedback.check_auto_gate(ws, "Different bug", now + 60)
            self.assertTrue(ok)

    def test_dedupe_window_expires(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            now = 1_000_000.0
            report_feedback.record_auto_report(ws, "Bridge crash", now)
            ok, _ = report_feedback.check_auto_gate(
                ws, "Bridge crash", now + report_feedback.AUTO_DEDUPE_WINDOW_S + 1
            )
            self.assertTrue(ok)

    def test_daily_cap(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            now = 1_000_000.0
            for i in range(report_feedback.AUTO_DAILY_CAP):
                report_feedback.record_auto_report(ws, f"bug {i}", now + i)
            ok, reason = report_feedback.check_auto_gate(ws, "one more", now + 100)
            self.assertFalse(ok)
            self.assertIn("cap", reason)

    def test_record_failure_is_swallowed(self):
        # Throttle state is best-effort: an unwritable state dir must not
        # turn a filed report into a crash.
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "state").write_text("a file where the dir belongs")
            report_feedback.record_auto_report(ws, "Bridge crash", 1.0)
            ok, _ = report_feedback.check_auto_gate(ws, "Bridge crash", 2.0)
            self.assertTrue(ok, "unreadable state reads as empty")

    def test_corrupt_state_file_reads_as_empty(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "state").mkdir()
            (ws / "state" / report_feedback.AUTO_STATE_FILE).write_text("{bad")
            ok, _ = report_feedback.check_auto_gate(ws, "Bridge crash", 1.0)
            self.assertTrue(ok)


class TestResolveWorkspace(unittest.TestCase):
    def test_returns_path(self):
        self.assertIsInstance(report_feedback.resolve_workspace(), Path)

    def test_falls_back_when_import_fails(self):
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "workspace_default":
                raise ImportError("forced for test")
            return real_import(name, *args, **kwargs)

        sys.modules.pop("workspace_default", None)
        with mock.patch("builtins.__import__", side_effect=fake_import):
            ws = report_feedback.resolve_workspace()
        # Fallback is <repo>/workspace.
        self.assertEqual(ws.name, "workspace")


class TestLogsExcerpt(unittest.TestCase):
    def test_no_logs_dir_returns_none(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(report_feedback.logs_excerpt(Path(td)), (None, []))

    def test_reads_and_redacts_recent_logs(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            logs = ws / "logs"
            logs.mkdir()
            (logs / "a.log").write_text("token=supersecretvalue\nline2\n")
            excerpt, names = report_feedback.logs_excerpt(ws)
            self.assertIn("a.log", names)
            self.assertIn("<redacted>", excerpt)
            self.assertNotIn("supersecretvalue", excerpt)

    def test_conversation_files_are_never_attached(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            logs = ws / "logs"
            logs.mkdir()
            for i, name in enumerate(["a.log", "b.log", "c.log", "d.log", "e.log"]):
                (logs / name).write_text(f"diag {name}\n")
                os.utime(logs / name, (1000 + i, 1000 + i))
            for name in ["conversation.log", "voice-transcript.log", "core-agent.pane.log"]:
                (logs / name).write_text("the owner said zqprivate\n")
                os.utime(logs / name, (5000, 5000))
            excerpt, names = report_feedback.logs_excerpt(ws)
        self.assertEqual(sorted(names), ["b.log", "c.log", "d.log", "e.log"])
        self.assertNotIn("zqprivate", excerpt)

    def test_only_conversation_files_means_no_excerpt(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "logs").mkdir()
            (ws / "logs" / "conversation.log").write_text("zqprivate\n")
            self.assertEqual(report_feedback.logs_excerpt(ws), ("", []))

    def test_unreadable_log_is_swallowed(self):
        # A ".log" that is actually a directory: it passes the suffix + stat
        # filter but read_text() raises → the except branch returns (None, []).
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            logs = ws / "logs"
            logs.mkdir()
            (logs / "bad.log").mkdir()
            self.assertEqual(report_feedback.logs_excerpt(ws), (None, []))


class TestWhyNoLogs(unittest.TestCase):
    """Logs are on by default, so their absence must be explained, not silent."""

    def test_names_the_missing_directory(self):
        """The reproduced case: a fresh checkout / worktree / CI runner.

        `workspace/*` is gitignored, so `<workspace>/logs` does not exist there
        and logs_excerpt() returns (None, []) — indistinguishable, before this,
        from a report that never asked for logs.
        """
        with tempfile.TemporaryDirectory() as td:
            why = report_feedback.why_no_logs(Path(td))
        self.assertIn("no logs directory", why)
        self.assertIn(str(Path(td) / "logs"), why,
                      "the reader needs the path that was looked at")

    def test_an_empty_directory_is_not_a_missing_one(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "logs").mkdir()
            why = report_feedback.why_no_logs(Path(td))
        self.assertIn("no .log files", why)
        self.assertNotIn("no logs directory", why)

    def test_an_unlistable_directory_does_not_raise(self):
        """It runs on the failure path, so it must degrade, never raise.

        The sibling test below uses a directory named `bad.log`, which lets
        `iterdir()` succeed — so it exercises branch 3 and cannot catch this.
        An unreadable `logs/` would otherwise turn "filed without logs" into
        "not filed at all", for exactly the users whose logs are unreachable.
        """
        with tempfile.TemporaryDirectory() as td:
            logs = Path(td) / "logs"
            logs.mkdir()
            (logs / "a.log").write_text("x\n")
            with mock.patch.object(Path, "iterdir", side_effect=OSError("denied")):
                self.assertEqual(report_feedback.logs_excerpt(Path(td)), (None, []))
                why = report_feedback.why_no_logs(Path(td))
        self.assertIn("could not be listed", why)

    def test_a_non_oserror_also_degrades(self):
        """The bare fallback is load-bearing, so it is covered rather than cut.

        `iterdir()` raising OSError was the obvious case, not the only one — and
        this function runs on the failure path, where raising would cost the
        report entirely. Covering the branch is the point; deleting it to satisfy
        a coverage gate would remove the guarantee.
        """
        class _Exploding:
            def __truediv__(self, other):
                return self

            def is_dir(self):
                raise RuntimeError("not an OSError")

            def __str__(self):
                return "<exploding>"

        why = report_feedback.why_no_logs(_Exploding())
        self.assertIn("could not be inspected", why)

    def test_present_but_unreadable_is_its_own_reason(self):
        """Pairs with test_unreadable_log_is_swallowed above: that one proves
        the excerpt is dropped, this one proves the drop is now explained."""
        with tempfile.TemporaryDirectory() as td:
            logs = Path(td) / "logs"
            logs.mkdir()
            (logs / "bad.log").mkdir()
            why = report_feedback.why_no_logs(Path(td))
        self.assertIn("could not be read", why)


class _FakeResp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeRespWithId(_FakeResp):
    status = 201

    def read(self):
        return b'{"ok":true,"id":"0b9c7e1a-feedback"}'


class TestMain(unittest.TestCase):
    def _run(self, argv):
        with mock.patch.object(sys, "argv", ["report-feedback.py", *argv]):
            report_feedback.main()

    def test_a_filed_report_prints_the_reference_the_api_returned(self):
        """The agent replies with this id; before, the answer's body was never read."""
        out = io.StringIO()
        with mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                mock.patch.object(report_feedback.urllib.request, "urlopen", return_value=_FakeRespWithId()), \
                contextlib.redirect_stdout(out):
            self._run(["--title", "hello", "--no-logs"])
        self.assertIn("OK: filed bug report (201). Reference: 0b9c7e1a-feedback.", out.getvalue())

    def test_a_parked_draft_filed_later_prints_its_reference_too(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "state").mkdir()
            did = report_feedback.write_draft(ws, {"kind": "bug", "severity": "low", "title": "t", "body": "b"})
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                    mock.patch.object(report_feedback.urllib.request, "urlopen", return_value=_FakeRespWithId()), \
                    contextlib.redirect_stdout(out):
                self._run(["--decide", did, "file"])
        self.assertIn(f"from draft {did}. Reference: 0b9c7e1a-feedback.", out.getvalue())

    def test_blank_title_exits_1(self):
        with self.assertRaises(SystemExit) as cm:
            self._run(["--title", "   "])
        self.assertEqual(cm.exception.code, 1)

    def test_a_refused_account_exits_2_with_its_reason(self):
        refused = type("Refused", (tuple,), {"refused": "account_unverified", "stamp_user_id": "u-A",
                                              "credential_user_ids": ()})((None, None))
        out = io.StringIO()
        with mock.patch.object(report_feedback, "read_cloud_auth", return_value=refused), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            self._run(["--title", "hello"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("ACCOUNT_REFUSED: Verifying", out.getvalue())
        self.assertNotIn("NOT_SIGNED_IN", out.getvalue())

    def test_not_signed_in_exits_2(self):
        with mock.patch.object(report_feedback, "read_cloud_auth", return_value=(None, None)):
            with self.assertRaises(SystemExit) as cm:
                self._run(["--title", "hello"])
        self.assertEqual(cm.exception.code, 2)

    def test_successful_post_no_logs(self):
        with mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                mock.patch.object(report_feedback.urllib.request, "urlopen", return_value=_FakeResp()) as uo:
            self._run(["--title", "hello", "--no-logs"])
        self.assertEqual(uo.call_count, 1)
        payload = json.loads(uo.call_args.args[0].data)
        self.assertIn("### Build versions", payload["body"])
        self.assertIn("- Sutando:", payload["body"])
        self.assertIn("- AG2Space:", payload["body"])
        ctx = payload["context"]
        self.assertIn("sutando", ctx["versions"])
        self.assertIn("ag2space", ctx["versions"])

    def _posted_context(self, argv, ws):
        seen = {}

        def _capture(req, *a, **k):
            seen["ctx"] = json.loads(req.data.decode())["context"]
            return _FakeResp()

        with mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                mock.patch.object(report_feedback.urllib.request, "urlopen", side_effect=_capture):
            self._run(argv)
        return seen["ctx"]

    @staticmethod
    def _opt_in_to_logs(ws: Path) -> None:
        """sendLogs is opt-in, so a test ABOUT the excerpt must ask for it.

        These two cover the excerpt/omission-note logic, not the default. They
        used to rely on sendLogs defaulting ON, which made them silently depend
        on a policy they were not testing.
        """
        (ws / "state").mkdir(parents=True, exist_ok=True)
        (ws / "state" / "feedback-prefs.json").write_text(json.dumps({"sendLogs": True}))

    def test_absent_logs_are_explained_in_the_posted_context(self):
        """THE BUG: Odoo tickets carried exactly {source, platform, python}."""
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            self._opt_in_to_logs(ws)
            ctx = self._posted_context(["--title", "hello"], ws)
        self.assertNotIn("last_logs_excerpt", ctx)
        self.assertIn("logs_omitted", ctx)
        self.assertIn("no logs directory", ctx["logs_omitted"])

    def test_present_logs_carry_no_omission_note(self):
        """Mutation guard: the note must not fire when logs actually shipped."""
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            self._opt_in_to_logs(ws)
            (ws / "logs").mkdir()
            (ws / "logs" / "a.log").write_text("hello\n")
            ctx = self._posted_context(["--title", "hello"], ws)
        self.assertIn("last_logs_excerpt", ctx)
        self.assertNotIn("logs_omitted", ctx)

    def test_default_prefs_ship_no_logs_even_when_logs_exist(self):
        """The point of the change: no prefs file -> no excerpt, logs present."""
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "logs").mkdir()
            (ws / "logs" / "a.log").write_text("hello\n")
            ctx = self._posted_context(["--title", "hello"], ws)
        self.assertNotIn("last_logs_excerpt", ctx)
        self.assertNotIn("log_files", ctx)

    def test_opt_out_is_stated_so_triage_can_tell_it_from_missing_logs(self):
        # Silence is ambiguous: withheld consent and absent logs look identical.
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "logs").mkdir()
            (ws / "logs" / "a.log").write_text("hello\n")
            ctx = self._posted_context(["--title", "hello"], ws)
        self.assertIs(ctx.get("logs_opted_out"), True)
        self.assertNotIn("logs_omitted", ctx)

    def test_opt_in_never_claims_an_opt_out(self):
        """Mutation guard: the marker must not fire when logs were requested."""
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            self._opt_in_to_logs(ws)
            (ws / "logs").mkdir()
            (ws / "logs" / "a.log").write_text("hello\n")
            ctx = self._posted_context(["--title", "hello"], ws)
        self.assertNotIn("logs_opted_out", ctx)
        self.assertIn("last_logs_excerpt", ctx)

    def test_no_logs_flag_is_not_an_omission_to_explain(self):
        """--no-logs is the user's choice, not a failure to report."""
        with tempfile.TemporaryDirectory() as td:
            ctx = self._posted_context(["--title", "hello", "--no-logs"], Path(td))
        self.assertNotIn("logs_omitted", ctx)
        self.assertNotIn("last_logs_excerpt", ctx)

    def test_successful_post_sets_explicit_user_agent(self):
        with mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                mock.patch.object(report_feedback.urllib.request, "urlopen", return_value=_FakeResp()) as uo:
            self._run(["--title", "hello", "--no-logs"])

        request = uo.call_args.args[0]
        self.assertEqual(request.get_header("User-agent"), "Sutando-Feedback/1.0")

    def test_successful_post_attaches_logs(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "logs").mkdir()
            (ws / "logs" / "x.log").write_text("hello world\n")
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                    mock.patch.object(report_feedback.urllib.request, "urlopen", return_value=_FakeResp()):
                self._run(["--title", "hi", "--body", "detail", "--kind", "feature"])

    def test_http_error_exits_1(self):
        err = urllib.error.HTTPError("u", 400, "bad", {}, io.BytesIO(b"invalid_payload"))  # type: ignore[arg-type]
        with mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                mock.patch.object(report_feedback.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(SystemExit) as cm:
                self._run(["--title", "hello", "--no-logs"])
        self.assertEqual(cm.exception.code, 1)

    def test_auto_disabled_exits_3_without_posting(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "state").mkdir()
            (ws / "state" / "feedback-prefs.json").write_text(json.dumps({"autoReport": False}))
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.object(report_feedback.urllib.request, "urlopen") as uo:
                with self.assertRaises(SystemExit) as cm:
                    self._run(["--title", "engine crash", "--auto"])
        self.assertEqual(cm.exception.code, 3)
        self.assertEqual(uo.call_count, 0)

    def test_auto_duplicate_exits_3_after_one_post(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "state").mkdir()
            (ws / "state" / "feedback-prefs.json").write_text(json.dumps({"autoReport": True}))
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                    mock.patch.object(report_feedback.urllib.request, "urlopen", return_value=_FakeResp()) as uo:
                self._run(["--title", "engine crash", "--auto", "--no-logs"])
                self._run(["--recovery", report_feedback.list_drafts(ws)[0]["id"], "failed"])
                with self.assertRaises(SystemExit) as cm:
                    self._run(["--title", "engine crash", "--auto", "--no-logs"])
        self.assertEqual(cm.exception.code, 3)
        self.assertEqual(uo.call_count, 1, "the duplicate must not reach the API")

    def test_send_logs_pref_off_omits_logs_even_without_no_logs_flag(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "logs").mkdir()
            (ws / "logs" / "x.log").write_text("hello world\n")
            (ws / "state").mkdir()
            (ws / "state" / "feedback-prefs.json").write_text(json.dumps({"sendLogs": False}))
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                    mock.patch.object(report_feedback.urllib.request, "urlopen", return_value=_FakeResp()) as uo:
                self._run(["--title", "hi"])
        payload = json.loads(uo.call_args.args[0].data.decode())
        self.assertNotIn("last_logs_excerpt", payload["context"])

    def test_auto_report_is_flagged_in_context(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "state").mkdir()
            (ws / "state" / "feedback-prefs.json").write_text(json.dumps({"autoReport": True}))
            with mock.patch.object(report_feedback, "resolve_workspace", return_value=ws), \
                    mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                    mock.patch.object(report_feedback.urllib.request, "urlopen", return_value=_FakeResp()) as uo:
                self._run(["--title", "engine crash", "--auto", "--no-logs"])
                self._run(["--recovery", report_feedback.list_drafts(ws)[0]["id"], "failed"])
        payload = json.loads(uo.call_args.args[0].data.decode())
        self.assertIs(payload["context"]["auto"], True)

    def test_generic_error_exits_1(self):
        with mock.patch.object(report_feedback, "read_cloud_auth", return_value=("https://x", "tok")), \
                mock.patch.object(report_feedback.urllib.request, "urlopen", side_effect=OSError("boom")):
            with self.assertRaises(SystemExit) as cm:
                self._run(["--title", "hello", "--no-logs"])
        self.assertEqual(cm.exception.code, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
