#!/usr/bin/env python3
"""check_memory_sync() warns when backups stop leaving this workspace, or stop arriving
from a peer, while the sync itself keeps running. Real git repos, a local bare vault.

Run: python3 tests/health-check-vault-push-lag.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import hermetic_env, isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import importlib.util
import json
import os
import plistlib
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("health_check", REPO / "src" / "health-check.py")
hc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hc)

OFF = {"enabled": False, "remote_url": "", "_explicit_disable": True, "_opted_out": True}
SHIPPED = {**OFF, "_opted_out": False}
ON = {"enabled": True, "remote_url": "https://vault.example/v.git", "_explicit_disable": False, "_opted_out": False}


def read_plist(path):
    """Stands in for the macOS-only plutil reader, with its None-on-failure contract."""
    try:
        return plistlib.loads(path.read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None


class VaultPushLag(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hc-push-lag-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ws = self.tmp / "ws"
        self.git("init", "-q", "--bare", str(self.tmp / "vault.git"), cwd=self.tmp)
        self.git("init", "-q", str(self.ws), cwd=self.tmp)
        self.git("remote", "add", "origin", str(self.tmp / "vault.git"))
        (self.ws / ".sutando-vault").mkdir()
        (self.ws / ".sutando-vault" / "ws-id").write_text("abc123\n")
        self.commit(hours=24 * 60)
        self.push("me/abc123")
        self.fetched(hours=0.5)
        self.launchd = (113, "")
        self.git_runs = True

    def git(self, *args, cwd=None, **env):
        ids = {f"GIT_{who}_{k}": v for who in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@t"))}
        subprocess.run(["git", *args], cwd=cwd or self.ws, check=True, capture_output=True,
                       env=hermetic_env(**ids, **env))

    def commit(self, hours):
        when = f"{int(time.time() - hours * 3600)} +0000"
        self.git("commit", "-q", "--allow-empty", "-m", "c", GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)

    def push(self, segment):
        self.git("push", "-q", "origin", f"HEAD:refs/heads/host/{segment}")

    def fetched(self, hours):
        head = self.ws / ".git" / "FETCH_HEAD"
        head.write_text("")
        os.utime(head, (time.time() - hours * 3600,) * 2)

    def on_host(self, fn, vault=ON):
        real = subprocess.run

        def run(cmd, *args, **kw):
            if cmd[0] == "git" and not self.git_runs:
                raise FileNotFoundError(cmd[0])
            if cmd[0] != "/bin/launchctl":
                return real(cmd, *args, **kw)
            if self.launchd is None:
                raise subprocess.TimeoutExpired(cmd, 10)
            return subprocess.CompletedProcess(cmd, *self.launchd)

        with patch.object(hc, "WORKSPACE_DIR", self.ws), patch.object(hc, "_host_label", lambda: "me"), \
             patch.object(hc, "_resolved_vault", return_value=vault), \
             patch.object(hc.sys, "platform", "darwin"), patch.object(hc.subprocess, "run", run), \
             patch.object(hc, "_plist_via_plutil", read_plist), \
             patch.object(Path, "home", staticmethod(lambda: self.tmp / "home")):
            return fn()

    def run_check(self, vault=ON):
        return self.on_host(hc.check_memory_sync, vault)

    def install_job(self, checkout=hc.REPO_DIR, loaded=True):
        plist = self.tmp / "home" / "Library" / "LaunchAgents" / "com.sutando.workspace-sync.plist"
        plist.parent.mkdir(parents=True, exist_ok=True)
        argv = ["/bin/bash", str(checkout / "scripts" / "sync-workspace.sh"), "--default"]
        plist.write_bytes(plistlib.dumps({"ProgramArguments": argv}))
        if loaded:
            self.launchd = (0, "job = {\n\targuments = {\n" + "".join(f"\t\t{a}\n" for a in argv) + "\t}\n}\n")
        return plist

    def peer(self, name, days):
        self.git("checkout", "-q", "-b", name)
        self.commit(hours=24 * days)
        self.push(f"{name}/ffffff")
        self.git("checkout", "-q", "-")

    def test_everything_pushed_is_ok_however_old(self):
        self.assertEqual(self.run_check()["status"], "ok")

    def test_old_unpushed_commits_warn_though_the_fetch_is_fresh(self):
        self.commit(hours=24 * 57)
        self.commit(hours=1)
        got = self.run_check()
        self.assertEqual(got["status"], "warn")
        self.assertIn("2 commit(s) unpushed, oldest 57d ago", got["detail"])

    def test_warns_when_the_config_says_off_but_a_job_runs_the_sync(self):
        self.commit(hours=72)
        self.install_job()
        self.assertEqual(self.run_check(OFF)["status"], "warn")

    def test_a_commit_waiting_for_the_next_run_is_ok(self):
        self.commit(hours=2)
        self.assertEqual(self.run_check()["status"], "ok")

    def test_pushing_clears_it(self):
        self.commit(hours=72)
        self.push("me/abc123")
        self.assertEqual(self.run_check()["status"], "ok")

    def test_a_peer_commit_pulled_in_is_not_ours_to_push(self):
        self.commit(hours=72)
        self.push("other/ffffff")
        self.assertEqual(self.run_check()["status"], "ok")

    def test_quiet_as_soon_as_the_job_is_removed(self):
        self.commit(hours=72)
        plist = self.install_job()
        self.assertEqual(self.run_check(OFF)["status"], "warn")
        plist.unlink()
        self.launchd = (113, "")
        self.fetched(hours=0)
        self.assertEqual(self.run_check(OFF), {"name": "memory-sync", "status": "ok",
                                               "detail": "cross-machine sync disabled (config opt-out)"})

    def test_an_installed_job_that_is_switched_off_is_not_a_failed_backup(self):
        self.commit(hours=72)
        self.fetched(hours=72)
        self.install_job(loaded=False)
        got = self.run_check(OFF)
        self.assertEqual(got["status"], "ok")
        self.assertIn("installed but not loaded", got["detail"])

    def test_when_launchd_does_not_answer_the_check_says_so(self):
        self.commit(hours=72)
        self.fetched(hours=72)
        self.install_job(loaded=False)
        for answer in (None, (64, ""), (0, "no arguments block")):
            self.launchd = answer
            got = self.run_check(OFF)
            self.assertEqual(got["status"], "ok")
            self.assertIn("did not say whether a backup job runs", got["detail"])

    def test_switched_on_with_a_stopped_job_warns_at_once(self):
        self.install_job(loaded=False)
        got = self.run_check(ON)
        self.assertEqual((got["status"], "switched on, but its job" in got["detail"]), ("warn", True))

    def test_nobody_chose_off_and_a_past_backup_asks_whether_it_is_intended(self):
        self.install_job(loaded=False)
        got = self.run_check(SHIPPED)
        self.assertEqual(got["status"], "warn")
        self.assertEqual(got["detail"], "backup job is not active on a computer that backed up before. If that is "
                                        "intended, switch it off with the supported uninstall command: "
                                        "bash scripts/install-workspace-sync.sh --uninstall")

    def test_nobody_chose_off_and_it_never_backed_up_is_ok(self):
        self.install_job(loaded=False)
        self.git("update-ref", "-d", "refs/remotes/origin/host/me/abc123")
        self.push("other/ffffff")
        self.assertEqual(self.run_check(SHIPPED)["status"], "ok")

    def test_an_unreadable_history_is_not_read_as_never_backed_up(self):
        self.install_job(loaded=False)
        ref = self.ws / ".git" / "refs" / "remotes" / "origin" / "host" / "me" / "abc123"
        head = self.ws / ".git" / "HEAD"
        good = {ref: ref.read_text(), head: head.read_text()}
        for broken in (ref, head):
            broken.write_text("broken")
            got = self.run_check(SHIPPED)
            self.assertEqual(got["status"], "ok")
            self.assertIn("could not be read whether this computer backed up before", got["detail"])
            broken.write_text(good[broken])
        self.assertEqual(self.run_check(SHIPPED)["status"], "warn")

    def test_the_supported_uninstall_after_a_past_backup_is_ok(self):
        plist = self.install_job(loaded=False)
        self.assertEqual(self.run_check(SHIPPED)["status"], "warn")
        plist.unlink()  # what `install-workspace-sync.sh --uninstall` leaves: no job, no plist
        self.assertEqual(self.run_check(SHIPPED)["status"], "ok")

    def test_only_a_local_config_layer_is_an_opt_out(self):
        import sutando_config
        repo = self.tmp / "repo"
        repo.mkdir()
        write = lambda path, enabled: path.write_text(json.dumps({"vault": {"enabled": enabled}}))
        opted_out = lambda: sutando_config.vault_opted_out(repo)
        with patch.object(sutando_config, "_workspace_layer_path", lambda *a: self.ws / "local.json"):
            write(repo / "sutando.config.json", False)
            self.assertFalse(opted_out())
            write(repo / "sutando.config.local.json", False)
            self.assertTrue(opted_out())
            write(self.ws / "local.json", True)
            self.assertFalse(opted_out())
            (repo / "sutando.config.local.json").unlink()
            write(self.ws / "local.json", False)
            self.assertTrue(opted_out())
        with patch.object(sutando_config, "_find_repo_root", lambda *a: None):
            self.assertFalse(sutando_config.vault_opted_out())
        for choice in (True, False):
            with patch.object(sutando_config, "vault_opted_out", lambda **kw: choice), \
                 patch.object(sutando_config, "load_config", lambda *a, **kw: {}):
                self.assertIs(hc._resolved_vault()["_opted_out"], choice)

    def test_a_job_that_stopped_running_is_stale_though_the_config_says_off(self):
        self.install_job()
        self.fetched(hours=72)
        got = self.run_check(OFF)
        self.assertEqual((got["status"], "stale" in got["detail"]), ("warn", True))

    def test_what_counts_as_a_job_for_this_checkout(self):
        job = lambda: self.on_host(hc._vault_sync_job)
        self.assertEqual(job(), "none")
        plist = self.install_job(checkout=self.tmp / "another-checkout")
        self.assertEqual(job(), "none")
        self.launchd = (113, "")
        self.assertEqual(job(), "none")
        plist.write_bytes(b"not a plist")
        self.assertEqual(job(), "none")
        self.install_job()
        self.assertEqual(job(), "on")
        self.launchd = (113, "")
        self.assertEqual(job(), "not-loaded")

    def declare(self, entry=None):
        crons = self.ws / "hosts" / "me" / "crons.json"
        crons.parent.mkdir(parents=True, exist_ok=True)
        shipped = json.loads((REPO / "skills" / "schedule-crons" / "crons.example.json").read_text())
        entry = entry or next(c for c in shipped if c["name"] == "sync-workspace")
        crons.write_text(json.dumps([entry]))

    def test_what_a_crons_entry_must_say_to_name_the_sync(self):
        declared = lambda: self.on_host(hc._vault_sync_declared)
        self.assertFalse(declared())
        for entry, want in (({"name": "nightly", "prompt": "check that scripts/sync-workspace.sh ran"}, False),
                            ({"name": "sync-workspace", "disabled": True}, False),
                            ({"name": "sync-workspace", "shell_command": "bash scripts/sync-workspace.sh"}, True)):
            self.declare(entry)
            self.assertEqual(declared(), want)
        self.declare()
        self.assertTrue(declared())

    def test_once_downloads_stop_the_shipped_crons_entry_matters_only_with_no_known_job(self):
        def states():
            self.launchd = (113, "")
            none = [self.run_check(OFF), self.run_check(SHIPPED)]
            plist = self.install_job(loaded=False)
            unloaded = [self.run_check(v) for v in (ON, OFF, SHIPPED)]
            self.launchd = (64, "")
            unknown = [self.run_check(v) for v in (OFF, SHIPPED)]
            self.install_job()
            loaded = [self.run_check(v) for v in (ON, OFF, SHIPPED)]
            plist.unlink()
            return none + unloaded + unknown + loaded

        self.commit(hours=72)
        self.fetched(hours=72)
        without = states()
        self.declare()
        declared = states()
        self.assertEqual([s["status"] for s in without],
                         ["ok", "ok", "warn", "ok", "warn", "ok", "ok", "warn", "warn", "warn"])
        for i, (was, now) in enumerate(zip(without, declared)):
            if i in (1, 6):  # nobody chose a setting; no job, or launchd did not say
                self.assertEqual((now["status"], "scheduled in this computer's cron list" in now["detail"]), ("warn", True))
            else:
                self.assertEqual(now, was)

    def test_a_backup_run_only_from_the_cron_list_that_stops_warns(self):
        self.declare()
        self.assertEqual(self.run_check(SHIPPED)["status"], "ok")
        self.fetched(hours=72)
        got = self.run_check(SHIPPED)
        self.assertEqual((got["status"], "no download was seen for 3d" in got["detail"]), ("warn", True))
        self.assertIn(f"remove the sync-workspace entry from {self.ws / 'hosts' / 'me' / 'crons.json'}", got["detail"])
        self.assertEqual(self.run_check(OFF)["status"], "ok")
        self.declare({"name": "sync-workspace", "disabled": True})
        self.assertEqual(self.run_check(SHIPPED)["status"], "ok")

    def test_a_scheduled_backup_with_an_unreadable_history_says_so(self):
        self.declare()
        self.fetched(hours=72)
        (self.ws / ".git" / "refs" / "remotes" / "origin" / "host" / "me" / "abc123").write_text("broken")
        got = self.run_check(SHIPPED)
        self.assertEqual((got["status"], "could not be read" in got["detail"]), ("ok", True))

    def test_when_git_cannot_run_nothing_is_called_fine_or_stopped(self):
        self.git_runs = False
        got = self.run_check()
        self.assertEqual((got["status"], "git failed" in got["detail"]), ("warn", True))
        self.declare()
        self.fetched(hours=72)
        got = self.run_check(SHIPPED)
        self.assertEqual((got["status"], "could not be read" in got["detail"]), ("ok", True))

    def test_a_scheduled_backup_in_a_workspace_that_is_no_git_repo_never_backed_up(self):
        self.declare()
        shutil.rmtree(self.ws / ".git")
        got = self.run_check(SHIPPED)
        self.assertEqual((got["status"], "disabled (shipped default)" in got["detail"]), ("ok", True))
        self.assertNotIn("could not be read", got["detail"])

    def test_a_recent_download_never_silences_a_job_that_is_not_loaded(self):
        self.install_job(loaded=False)
        self.fetched(hours=0)
        without = [self.run_check(v) for v in (ON, SHIPPED)]
        self.declare()
        self.assertEqual([self.run_check(v) for v in (ON, SHIPPED)], without)
        self.assertEqual([s["status"] for s in without], ["warn", "warn"])

    def test_a_crons_entry_counts_while_downloads_are_seen_and_no_job_is_installed(self):
        self.declare()
        self.assertEqual(self.run_check(SHIPPED)["status"], "ok")
        self.commit(hours=72)
        self.assertIn("1 commit(s) unpushed", self.run_check(SHIPPED)["detail"])
        self.assertEqual(self.run_check(OFF)["status"], "ok")

    def test_the_shipped_entry_on_a_host_that_never_synced_is_ok(self):
        self.declare()
        (self.ws / ".git" / "FETCH_HEAD").unlink()
        self.assertIn("no download was seen at all", self.run_check(SHIPPED)["detail"])
        self.git("update-ref", "-d", "refs/remotes/origin/host/me/abc123")
        got = self.run_check(SHIPPED)
        self.assertEqual((got["status"], got["detail"]), ("ok", "cross-machine sync disabled (shipped default)"))

    def test_refused_backups_warn_though_nothing_was_committed_and_the_fetch_is_fresh(self):
        self.install_job()
        count = self.ws / ".git" / "sutando-push-failures"
        for text, status in (("2\n", "ok"), ("3\n", "warn"), ("5700\n", "warn")):
            count.write_text(text)
            self.assertEqual(self.run_check(SHIPPED)["status"], status, text)
        count.write_text("5700\n")
        self.assertIn("the last 5700 workspace backups were refused or failed", self.run_check(SHIPPED)["detail"])

    def test_a_count_that_cannot_be_read_is_not_zero(self):
        self.install_job()
        count = self.ws / ".git" / "sutando-push-failures"
        for corrupt in (b"", b"x\n", b"\xff\xfe"):
            count.write_bytes(corrupt)
            got = self.run_check(SHIPPED)
            self.assertEqual((got["status"], "could not read how many" in got["detail"]), ("warn", True), corrupt)
        count.unlink()
        self.assertEqual(self.run_check(SHIPPED)["status"], "ok")
        count.mkdir()
        self.assertIn("could not read how many", self.run_check(SHIPPED)["detail"])

    def test_both_records_are_read_from_the_files_the_sync_writes(self):
        script = (REPO / "scripts" / "sync-workspace.sh").read_text()
        for name in ("/sutando-push-failures", "/sutando-last-backup"):
            self.assertIn(name, script)

    def ran(self, hours, ended="0", clean=None):
        now = time.time()
        stamps = [int(now - h * 3600) for h in (hours, hours if clean is None else clean)]
        (self.ws / ".git" / "sutando-last-backup").write_text(f"{stamps[0]} {ended} {stamps[1]}\n")

    def test_the_syncs_own_record_outranks_any_download(self):
        self.install_job()
        self.ran(hours=72)
        got = self.run_check(SHIPPED)
        self.assertEqual((got["status"], got["detail"]), ("warn", "last workspace backup run was 72h ago (stale)"))
        self.ran(hours=1)
        self.fetched(hours=72)
        self.assertEqual(self.run_check(SHIPPED)["detail"], "last workspace backup run 1.0h ago")

    def test_a_stopped_backup_in_the_syncs_own_record_is_named_first_and_no_other_computer_is(self):
        self.install_job()
        self.peer("other-host", days=14)
        self.commit(hours=48)
        self.ran(hours=72)
        got = self.run_check(SHIPPED)
        self.assertEqual(got["status"], "warn")
        self.assertRegex(got["detail"], r"^last workspace backup run was 72h ago \(stale\); workspace backup is not reaching ")
        self.assertNotIn("other-host", got["detail"])
        self.ran(hours=1)
        self.assertRegex(self.run_check(SHIPPED)["detail"], r"^workspace backup is not reaching .*; nothing new from other-host ")

    def test_runs_that_never_end_cleanly_warn_and_say_how_the_latest_ended(self):
        self.install_job()
        for ended, words in (("4", "did not fully arrive"), ("running", "never finished"), ("1", "exit code 1")):
            self.ran(hours=0.2, ended=ended, clean=24)
            self.assertEqual(self.run_check(SHIPPED)["status"], "ok", ended)
            self.ran(hours=0.2, ended=ended, clean=72)
            got = self.run_check(SHIPPED)
            self.assertEqual((got["status"], "for 3d" in got["detail"], words in got["detail"]), ("warn", True, True), got)

    def test_a_record_that_makes_no_sense_falls_back_to_the_download(self):
        self.install_job()
        record = self.ws / ".git" / "sutando-last-backup"
        ahead = int(time.time() + 7200)
        for text in (b"", b"x y z\n", b"1 0\n", f"{ahead} 0 {ahead}\n".encode(), b"\xff\xfe"):
            record.write_bytes(text)
            self.assertIn("last fetched 0.5h ago", self.run_check(SHIPPED)["detail"], text)

    def test_a_cron_list_backup_is_judged_by_its_own_runs(self):
        self.declare()
        self.ran(hours=72)
        got = self.run_check(SHIPPED)
        self.assertEqual((got["status"], "no backup run was seen for 3d" in got["detail"]), ("warn", True))
        self.fetched(hours=72)
        self.ran(hours=1)
        self.assertEqual(self.run_check(SHIPPED)["status"], "ok")

    def test_another_workspace_of_this_host_is_not_a_peer(self):
        self.peer("me", days=14)
        self.assertEqual(self.run_check()["status"], "ok")

    def test_a_ref_that_is_no_commit_is_skipped(self):
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.ws, input=b"x",
                              env=hermetic_env(), capture_output=True, check=True).stdout.decode().strip()
        self.git("update-ref", "refs/remotes/origin/host/odd/ffffff", blob)
        self.peer("other-host", days=14)
        self.assertIn("nothing new from other-host", self.run_check()["detail"])

    def test_unreadable_settings_never_give_the_neutral_warning(self):
        self.install_job(loaded=False)
        self.assertEqual(self.run_check({"enabled": False, "remote_url": "", "_explicit_disable": False})["status"], "ok")

    def test_off_macos_a_crontab_line_is_the_job(self):
        line = f"*/15 * * * * bash {hc.REPO_DIR / 'scripts' / 'sync-workspace.sh'}"
        for table, want in ((line, "on"), ("# " + line, "none"), ("", "none")):
            with patch.object(hc.sys, "platform", "linux"), \
                 patch.object(hc.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, table)):
                self.assertEqual(hc._vault_sync_job(), want)

    def test_off_macos_without_a_crontab_command_there_is_no_job(self):
        def run(*a, **k):
            raise FileNotFoundError("crontab")

        with patch.object(hc.sys, "platform", "linux"), patch.object(hc.subprocess, "run", run):
            self.assertEqual(hc._vault_sync_job(), "none")

    def test_a_peer_with_nothing_new_is_named_without_claiming_its_backup_failed(self):
        self.peer("other-host", days=14)
        got = self.run_check()
        self.assertEqual(got, {"name": "memory-sync", "status": "ok",
                               "detail": "workspace vault last fetched 0.5h ago; nothing new from other-host in the "
                                         "vault for 14d (idle, switched off, or its backup stopped)"})

    def test_a_stopped_download_here_is_named_first_and_no_other_computer_is(self):
        self.peer("other-host", days=14)
        self.fetched(hours=72)
        self.assertEqual(self.run_check(), {"name": "memory-sync", "status": "warn",
                                            "detail": "workspace vault last fetched 72h ago (stale)"})
        self.commit(hours=48)
        got = self.run_check()["detail"]
        self.assertTrue(got.startswith("workspace vault last fetched 72h ago (stale); workspace backup is not"), got)
        self.assertNotIn("other-host", got)

    def test_a_quiet_computer_is_still_named_beside_a_problem_here(self):
        self.peer("other-host", days=14)
        self.commit(hours=48)
        got = self.run_check()
        self.assertEqual(got["status"], "warn")
        self.assertRegex(got["detail"], r"^workspace backup is not reaching .*; nothing new from other-host ")

    def test_an_active_or_long_retired_peer_is_not(self):
        self.peer("laptop", days=2)
        self.peer("retired", days=180)
        self.assertEqual(self.run_check()["status"], "ok")

    def test_unreadable_git_state_is_not_ok(self):
        (self.ws / ".git" / "HEAD").write_text("broken")
        self.assertEqual(self.run_check()["status"], "warn")


if __name__ == "__main__":
    unittest.main()
