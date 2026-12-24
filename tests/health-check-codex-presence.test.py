#!/usr/bin/env python3
"""Regression test: `check_codex_presence` must key on PATH resolution, not on
an engine-tree location, must distinguish a wiped binary from one that was
never installed, and must only warn WHERE CODEX WOULD BE USED.

That last rule is the one this file previously got backwards. Every case here
asserted `warn` whenever the binary was absent, with no host-configuration
input at all — so an owner-only install, which never takes the sandboxed
delegation path, got a permanent warn it could not clear, and these tests
encoded that rather than preventing it.

Cases:
  a) codex on PATH                          -> ok, detail names the resolved path
  b) absent, consumer, ~/.codex present     -> warn, "wiped binary", remedy given
  c) absent, consumer, ~/.codex absent      -> warn, "never installed"
  d) resolved OUTSIDE the engine tree       -> still ok (the second known
                                               topology; a tree-keyed probe
                                               would be wrong on both hosts)
  e) absent, NO consumer                    -> ok — absent and unused is not a
                                               fault (the false positive above)
  f) the probe is registered in run_checks  -> a probe nobody calls reports
                                               nothing

`_codex_delegation_consumer` gets its own cases. Both of its signals are
required and neither is sufficient: config is predictive but under-detects,
and received traffic is exact but lags. The under-detection is not
hypothetical — it was measured on a live host whose only access.json holds
`tofuOwner` and no `tierMap`, and which had nonetheless already received
guest-tier tasks (`test_received_non_owner_task_without_any_tiermap`).

Run: python3 tests/health-check-codex-presence.test.py
Exit 0 on pass, 1 on fail.
"""

from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent

def CONSUMER():
    """Any reason string works; the probe only asks whether there IS one."""
    return "core runtime is codex"


def NO_CONSUMER():
    return None


def _load_module():
    spec = importlib.util.spec_from_file_location("hc", REPO / "src" / "health-check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hc = _load_module()


class CodexPresence(unittest.TestCase):
    def test_present_is_ok_and_names_the_path(self):
        r = hc.check_codex_presence(which=lambda _: "/Users/x/.local/bin/codex")
        self.assertEqual(r["status"], "ok")
        self.assertIn("/Users/x/.local/bin/codex", r["detail"])

    def test_outside_the_engine_tree_is_still_ok(self):
        # Both known hosts resolve codex outside the engine tree; a probe keyed
        # to the tree would warn on a perfectly working install.
        r = hc.check_codex_presence(which=lambda _: "/opt/homebrew/bin/codex")
        self.assertEqual(r["status"], "ok")

    def test_absent_with_config_reads_as_wiped_and_gives_the_remedy(self):
        with patch.object(Path, "is_dir", return_value=True):
            r = hc.check_codex_presence(which=lambda _: None, consumer=CONSUMER)
        self.assertEqual(r["status"], "warn")
        self.assertIn("wiped binary", r["detail"])
        self.assertIn("--prefix ~/.local", r["detail"])
        self.assertIn("non-owner", r["detail"])

    def test_absent_without_config_reads_as_never_installed(self):
        with patch.object(Path, "is_dir", return_value=False):
            r = hc.check_codex_presence(which=lambda _: None, consumer=CONSUMER)
        self.assertEqual(r["status"], "warn")
        self.assertIn("never installed", r["detail"])
        self.assertNotIn("wiped binary", r["detail"])

    def test_warn_names_why_this_host_needs_codex(self):
        """A warn the owner cannot act on is the fault this probe used to be."""
        with patch.object(Path, "is_dir", return_value=False):
            r = hc.check_codex_presence(which=lambda _: None,
                                        consumer=lambda: "cardinal/access.json maps sender(s) to tier team")
        self.assertIn("cardinal/access.json maps sender(s) to tier team", r["detail"])

    # ── the false positive this change exists to prevent ────────────────────
    def test_owner_only_host_without_codex_is_ok_not_warn(self):
        for config_present in (True, False):
            with self.subTest(codex_config_dir=config_present):
                with patch.object(Path, "is_dir", return_value=config_present):
                    r = hc.check_codex_presence(which=lambda _: None, consumer=NO_CONSUMER)
                self.assertEqual(r["status"], "ok",
                                 "an owner-only install never takes the sandboxed path, so a "
                                 "missing optional binary is not a health fault")
                self.assertIn("not a fault", r["detail"])

    def test_probe_is_registered(self):
        src = (REPO / "src" / "health-check.py").read_text()
        self.assertIn("checks.append(check_codex_presence())", src,
                      "probe exists but nothing calls it")


class CodexDelegationConsumer(unittest.TestCase):
    def _tmpdir(self) -> Path:
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        return d

    def _dirs(self) -> tuple[Path, Path]:
        root = self._tmpdir()
        tasks, channels = root / "tasks", root / "channels"
        tasks.mkdir()
        channels.mkdir()
        return tasks, channels

    def _access(self, channels: Path, name: str, data: dict) -> None:
        (channels / name).mkdir(parents=True, exist_ok=True)
        (channels / name / "access.json").write_text(json.dumps(data))

    def _task(self, tasks: Path, tid: str, tier: str) -> None:
        (tasks / f"task-{tid}.txt").write_text(
            f"id: task-{tid}\ntask: do a thing\nsource: discord\naccess_tier: {tier}\n")

    def test_bare_owner_only_host_has_no_consumer(self):
        tasks, channels = self._dirs()
        self._access(channels, "ag2space", {"tofuOwner": "@john:example"})
        self._task(tasks, "1", "owner")
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            self.assertIsNone(hc._codex_delegation_consumer(tasks_dir=tasks,
                                                            channels_dir=channels))

    def test_codex_runtime_alone_is_a_consumer(self):
        tasks, channels = self._dirs()
        with patch.object(hc, "_codex_runtime_selected", return_value=True):
            self.assertEqual(hc._codex_delegation_consumer(tasks_dir=tasks,
                                                           channels_dir=channels),
                             "core runtime is codex")

    def test_configured_non_owner_tier_is_a_consumer(self):
        tasks, channels = self._dirs()
        self._access(channels, "discord", {"tierMap": {"u1": "team"}})
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            why = hc._codex_delegation_consumer(tasks_dir=tasks, channels_dir=channels)
        self.assertIsNotNone(why)
        self.assertIn("team", why)

    def test_owner_only_tiermap_is_not_a_consumer(self):
        """Positive control: a tierMap that names ONLY owner must not trip it."""
        tasks, channels = self._dirs()
        self._access(channels, "discord", {"tierMap": {"u1": "owner"}})
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            self.assertIsNone(hc._codex_delegation_consumer(tasks_dir=tasks,
                                                            channels_dir=channels))

    def test_received_non_owner_task_without_any_tiermap(self):
        """The measured live case config alone misses entirely."""
        tasks, channels = self._dirs()
        self._access(channels, "ag2space", {"tofuOwner": "@john:example"})
        self._task(tasks, "2", "guest")
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            why = hc._codex_delegation_consumer(tasks_dir=tasks, channels_dir=channels)
        self.assertIsNotNone(why)
        self.assertIn("guest", why)

    def test_unreadable_access_record_is_not_a_consumer(self):
        tasks, channels = self._dirs()
        (channels / "broken").mkdir()
        (channels / "broken" / "access.json").write_text("{not json")
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            self.assertIsNone(hc._codex_delegation_consumer(tasks_dir=tasks,
                                                            channels_dir=channels))

    def test_missing_dirs_do_not_raise(self):
        root = self._tmpdir()
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            self.assertIsNone(hc._codex_delegation_consumer(tasks_dir=root / "nope",
                                                            channels_dir=root / "nope2"))

    def test_scan_is_bounded_and_truncation_is_unknown_not_absence(self):
        """The cap must hold, and hitting it must NOT read as "no consumer" —
        that is the false negative that disables delegation silently."""
        tasks, channels = self._dirs()
        for i in range(20):
            self._task(tasks, str(i), "owner")
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            why = hc._codex_delegation_consumer(
                tasks_dir=tasks, channels_dir=channels, scan_cap=5)
        self.assertIsNotNone(why)
        self.assertIn("scan bound", why)

    def test_owner_only_host_within_the_bound_is_still_not_a_consumer(self):
        """Control for the case above: under the cap, owner-only stays None."""
        tasks, channels = self._dirs()
        for i in range(3):
            self._task(tasks, str(i), "owner")
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            self.assertIsNone(hc._codex_delegation_consumer(
                tasks_dir=tasks, channels_dir=channels, scan_cap=50))

    def test_recent_non_owner_task_survives_an_archive_full_of_owner_tasks(self):
        """The reviewer's exact case: the default archive order is oldest-first,
        so a cap over it discarded the recent task carrying the evidence."""
        tasks, channels = self._dirs()
        old_month = tasks / "archive" / "2026-06"
        new_month = tasks / "archive" / "2026-08"
        old_month.mkdir(parents=True)
        new_month.mkdir(parents=True)
        for i in range(60):
            (old_month / f"task-old{i:03d}.txt").write_text(
                f"id: task-old{i:03d}\ntask: old\nsource: discord\naccess_tier: owner\n")
        # The evidence sits in the RECENT month, behind the older one.
        (new_month / "task-recent.txt").write_text(
            "id: task-recent\ntask: recent\nsource: discord\naccess_tier: guest\n")
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            why = hc._codex_delegation_consumer(
                tasks_dir=tasks, channels_dir=channels, scan_cap=10)
        self.assertIsNotNone(why)
        self.assertIn("guest", why)

    def test_allowlisted_sender_absent_from_tiermap_is_a_consumer(self):
        """The reviewer's exact case: every adapter resolves an allowlisted
        sender missing from a present tierMap as non-owner (slack fails closed
        to "other"), so it is configured delegation, not an unconfigured host."""
        tasks, channels = self._dirs()
        self._access(channels, "slack", {"allowFrom": ["new-user"], "tierMap": {}})
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            why = hc._codex_delegation_consumer(tasks_dir=tasks, channels_dir=channels)
        self.assertIsNotNone(why)
        self.assertIn("allowlists", why)

    def test_telegram_owner_only_record_is_not_a_consumer(self):
        """Telegram is owner-only (`telegram-bridge` assigns "owner" outright and
        never reads a tierMap), and its normal record carries no tierMap key. The
        allowlist rule must not turn that into a permanent unclearable warning."""
        tasks, channels = self._dirs()
        self._access(channels, "telegram",
                     {"allowFrom": ["owner-id"], "tofuOwner": "owner-id"})
        self._task(tasks, "1", "owner")
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            self.assertIsNone(hc._codex_delegation_consumer(tasks_dir=tasks,
                                                            channels_dir=channels))

    def test_telegram_present_tiermap_is_not_inbound_authorization(self):
        """The reviewer's exact record. Telegram may carry a tierMap for
        proactive-owner selection (`_resolve_proactive_owner_id`), but inbound
        telegram tasks are assigned "owner" outright and never resolve through
        it — so a second allowlisted sender absent from that map is NOT a
        non-owner ingress signal."""
        tasks, channels = self._dirs()
        self._access(channels, "telegram",
                     {"allowFrom": ["owner-id", "second-owner"],
                      "tofuOwner": "owner-id",
                      "tierMap": {"owner-id": "owner"}})
        self._task(tasks, "1", "owner")
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            self.assertIsNone(hc._codex_delegation_consumer(tasks_dir=tasks,
                                                            channels_dir=channels))

    def test_telegram_team_tier_value_is_not_inbound_authorization(self):
        """Same rule for an explicit non-owner value: telegram consults that
        map only while choosing a proactive recipient."""
        tasks, channels = self._dirs()
        self._access(channels, "telegram",
                     {"allowFrom": ["a", "b"], "tierMap": {"a": "owner", "b": "team"}})
        self._task(tasks, "1", "owner")
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            self.assertIsNone(hc._codex_delegation_consumer(tasks_dir=tasks,
                                                            channels_dir=channels))

    def test_slack_and_discord_still_authorize_by_tiermap(self):
        """Control for the exclusion: the adapters that DO resolve inbound tier
        through tierMap must be unaffected, or the fix hides real ingress."""
        for name in ("slack", "discord"):
            tasks, channels = self._dirs()
            self._access(channels, name,
                         {"allowFrom": ["u1", "u2"], "tierMap": {"u1": "owner"}})
            with patch.object(hc, "_codex_runtime_selected", return_value=False):
                why = hc._codex_delegation_consumer(tasks_dir=tasks, channels_dir=channels)
            self.assertIsNotNone(why, f"{name} must still infer from tierMap")
            self.assertIn("allowlists", why)

    def test_unknown_channel_still_fails_toward_cannot_be_ruled_out(self):
        """The exclusion is a DENYLIST, not an allowlist: a future channel that
        does authorize by tierMap must keep tripping the rule, because a false
        'no consumer' silently disables delegation while a false positive only
        sends someone to look."""
        tasks, channels = self._dirs()
        self._access(channels, "some-future-bridge",
                     {"allowFrom": ["u1", "u2"], "tierMap": {"u1": "owner"}})
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            self.assertIsNotNone(hc._codex_delegation_consumer(tasks_dir=tasks,
                                                               channels_dir=channels))

    def test_absent_tiermap_key_differs_from_a_present_map_missing_a_user(self):
        """Key ABSENT is grandfathered to owner by `_ensure_tier_map_seeded`;
        key PRESENT but missing the sender fails closed to "other". The two must
        not collapse — one is a consumer and one is not."""
        tasks, channels = self._dirs()
        self._access(channels, "slack", {"allowFrom": ["u1"], "tofuOwner": "u1"})
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            self.assertIsNone(hc._codex_delegation_consumer(tasks_dir=tasks,
                                                            channels_dir=channels))
        self._access(channels, "slack", {"allowFrom": ["u1"], "tierMap": {}})
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            self.assertIsNotNone(hc._codex_delegation_consumer(tasks_dir=tasks,
                                                               channels_dir=channels))

    def test_malformed_tiermap_degrades_instead_of_aborting_the_run(self):
        """`check_codex_presence` is appended with no per-probe exception
        boundary, so a raise here costs every later probe its result."""
        tasks, channels = self._dirs()
        self._access(channels, "slack",
                     {"allowFrom": ["owner-id"], "tierMap": "not-a-map"})
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            why = hc._codex_delegation_consumer(tasks_dir=tasks, channels_dir=channels)
        self.assertIsNotNone(why)
        self.assertIn("cannot be ruled out", why)

    def test_malformed_allowfrom_does_not_count_characters_as_senders(self):
        """A string allowFrom iterates per character, inventing senders."""
        tasks, channels = self._dirs()
        self._access(channels, "slack", {"allowFrom": "U123", "tierMap": {}})
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            why = hc._codex_delegation_consumer(tasks_dir=tasks, channels_dir=channels)
        self.assertIsNotNone(why)
        self.assertIn("cannot be ruled out", why)
        self.assertNotIn("4 sender", why)

    def test_non_object_access_document_is_not_a_consumer(self):
        """Valid JSON that is not an object must not reach `.get`."""
        tasks, channels = self._dirs()
        (channels / "slack").mkdir(parents=True, exist_ok=True)
        (channels / "slack" / "access.json").write_text(json.dumps(["not", "a", "record"]))
        self._task(tasks, "1", "owner")
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            self.assertIsNone(hc._codex_delegation_consumer(tasks_dir=tasks,
                                                            channels_dir=channels))

    def test_allowlist_of_only_the_mapped_owner_is_not_a_consumer(self):
        """Positive control: the allowlist rule must not fire on an owner-only
        host, which is the false positive the whole PR exists to remove."""
        tasks, channels = self._dirs()
        self._access(channels, "slack",
                     {"allowFrom": ["u1"], "tierMap": {"u1": "owner"}})
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            self.assertIsNone(hc._codex_delegation_consumer(tasks_dir=tasks,
                                                            channels_dir=channels))

    def test_unreadable_task_is_skipped_not_counted_as_evidence(self):
        """A task the probe cannot read is not evidence either way — the
        non-owner sibling beside it must still be found."""
        tasks, channels = self._dirs()
        (tasks / "task-unreadable.txt").mkdir()
        self._task(tasks, "3", "team")
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            why = hc._codex_delegation_consumer(tasks_dir=tasks, channels_dir=channels)
        self.assertIsNotNone(why)
        self.assertIn("team", why)

    def test_unreadable_task_alone_yields_no_consumer(self):
        tasks, channels = self._dirs()
        (tasks / "task-unreadable.txt").mkdir()
        with patch.object(hc, "_codex_runtime_selected", return_value=False):
            self.assertIsNone(hc._codex_delegation_consumer(tasks_dir=tasks,
                                                            channels_dir=channels))

    def test_unimportable_protocol_yields_no_consumer(self):
        """The probe must not break the health run when its delegate is absent —
        and must not invent a tier vocabulary of its own to carry on with."""
        tasks, channels = self._dirs()
        self._access(channels, "discord", {"tierMap": {"u1": "team"}})
        self._task(tasks, "4", "guest")
        with patch.object(hc, "_codex_runtime_selected", return_value=False), \
                patch.dict(sys.modules, {"local_task_protocol": None}):
            self.assertIsNone(hc._codex_delegation_consumer(tasks_dir=tasks,
                                                            channels_dir=channels))


class ConfinedCodex(unittest.TestCase):
    """`check_confined_codex` tells the owner before a sender is refused."""

    def check(self, run, codex="/x/codex", consumer=lambda: "a guest wrote"):
        return hc.check_confined_codex(which=lambda _: codex, consumer=consumer, run=run)

    def test_it_asks_the_runner_and_warns_with_its_reason(self):
        asked = []

        def run(argv, **kw):
            asked.append(argv)
            return subprocess.CompletedProcess(argv, 3, "", "WARNING\nnon-owner codex refused: update it\n")
        r = self.check(run)
        self.assertEqual(r["status"], "warn")
        self.assertIn("non-owner codex refused: update it", r["detail"])
        self.assertEqual(asked, [[*hc.CONFINED_CODEX_ARGV, "--check"]])

    def test_the_other_answers(self):
        done = lambda code: lambda argv, **kw: subprocess.CompletedProcess(argv, code, "", "")  # noqa: E731

        def slow(argv, **kw):
            raise subprocess.TimeoutExpired(argv, 60)

        def never(*a, **kw):
            self.fail("nothing to check here")
        self.assertEqual(self.check(done(0))["status"], "ok")
        self.assertIn("exit 9", self.check(done(9))["detail"])
        self.assertIn("TimeoutExpired", self.check(slow)["detail"])
        self.assertEqual(self.check(never, codex=None)["status"], "ok")
        self.assertEqual(self.check(never, consumer=lambda: None)["status"], "ok")


if __name__ == "__main__":
    unittest.main(verbosity=2)
