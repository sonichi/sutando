"""The Services payload from synthetic process records and a temporary gateway sidecar."""
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import bridge_engine
import sutando_platform as platform
import workspace_default

with tempfile.TemporaryDirectory() as workspace, patch.object(workspace_default, "resolve_workspace", return_value=Path(workspace)):
    import services_status as status


class BridgeStatus(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sidecar = Path(tmp.name) / "gateway.json"
        self.parts = {}
        for change in (patch.object(status, "os", SimpleNamespace(name="nt")),
                       patch.object(status, "gateway_status_path", return_value=self.sidecar),
                       patch.object(status, "_host_label", return_value="test"),
                       patch.object(platform, "is_windows", return_value=True)):
            change.start()
            self.addCleanup(change.stop)
        self.registry = [s for s in status.service_registry() if s["probe"][0] in ("process", "gateway")]

    def process(self, pid, *argv, parent=1):
        line = subprocess.list2cmdline(argv)
        self.parts[line] = list(argv)
        return {"ProcessId": pid, "ParentProcessId": parent, "CommandLine": line}

    def report(self, rows, scans=1):
        result = subprocess.CompletedProcess([], 0, stdout=json.dumps(rows))
        with patch.object(subprocess, "run", return_value=result) as run, \
                patch.object(platform, "split_windows_command", side_effect=self.parts.get):
            payload = status.build_payload(self.registry, 1000)
        self.assertEqual(run.call_count, scans)
        if scans:
            self.assertEqual(run.call_args.args[0][0], "powershell.exe")
            self.assertEqual(run.call_args.kwargs["timeout"], platform.WINDOWS_CIM_TIMEOUT)
        return {s["id"]: s for s in payload["services"]}

    def test_one_scan_finds_daemons_excluding_sends_editors_and_module_arguments(self):
        rows = [
            self.process(9, r"X:\bin\PYTHON.EXE", "-X", "utf8", r"X:\My tools\SLACK-bridge.py"),
            self.process(10, "pythonw.exe", "--", "telegram-bridge.py"),
            self.process(11, "python3.exe", "discord-bridge.py", "send", "text"),
            self.process(12, "editor.exe", "discord-bridge.py"),
            self.process(13, "python.exe", "-c", "discord-bridge.py"),
            self.process(14, "python.exe", "prefix-discord-bridge.py"),
            self.process(15, "python.exe", "unrelated.py", "discord-bridge.py"),
            self.process(16, "python.exe", "-m", "discord-bridge.py"),
            self.process(17, "python.exe", "-W", "discord-bridge.py"),
        ]
        report = self.report(rows)
        self.assertEqual(report["slack-bridge"]["detail"], "pid 9")
        self.assertEqual(report["telegram-bridge"]["status"], "running")
        self.assertEqual(report["discord-bridge"]["status"], "offline")
        self.assertEqual(report["gateway"]["status"], "offline")
        self.assertNotIn("My tools", json.dumps(report))
        self.assertEqual(self.report([])["slack-bridge"]["status"], "offline")

    def test_failed_and_partial_observations_stay_unknown(self):
        for bad in (None, [{}], [{"ProcessId": "bad", "CommandLine": "invalid"}]):
            self.assertEqual(self.report(bad)["discord-bridge"]["status"], "unknown")
        row = self.process(10, "python.exe", "script.py")
        for missing in ({}, None, self.process(0, "python.exe", "slack-bridge.py"),
                        self.process(True, "python.exe", "slack-bridge.py"), row):
            self.assertEqual(self.report([row, missing])["slack-bridge"]["status"], "unknown")
        unreadable = self.process(11, "python.exe", "slack-bridge.py")
        self.parts.clear()
        report = self.report([unreadable])
        self.assertEqual(report["slack-bridge"]["status"], "unknown")
        self.assertEqual(report["telegram-bridge"]["status"], "offline")
        known = self.process(12, "python3.exe", "slack-bridge.py")
        self.assertEqual(self.report([known, unreadable])["slack-bridge"]["detail"], "pid 12")
        damaged = self.process(13, "python.exe", "lost-\ufffd/discord-bridge.py")
        self.assertEqual(self.report([damaged])["discord-bridge"]["status"], "unknown")

    def test_an_elevated_python_could_be_any_bridge_that_was_not_found(self):
        hidden = {"ProcessId": 30, "ParentProcessId": 1, "CommandLine": None}
        report = self.report([hidden, self.process(31, "python.exe", "slack-bridge.py")])
        self.assertEqual(report["slack-bridge"]["detail"], "pid 31")
        self.assertEqual(report["discord-bridge"]["status"], "unknown")

    def test_the_query_keeps_a_python_without_a_command_line(self):
        with patch.object(subprocess, "run", side_effect=OSError) as run:
            platform.windows_process_rows()
        self.assertIn("$_.CommandLine -or $_.Name -like 'python*'", run.call_args.args[0][-1])

    def test_a_venv_launcher_and_its_child_are_one_bridge(self):
        rows = [self.process(40, r"X:\venv\python.exe", "slack-bridge.py"),
                self.process(41, r"X:\venv\python.exe", "slack-bridge.py", parent=40)]
        self.assertEqual(self.report(rows)["slack-bridge"]["detail"], "pid 41")
        with patch.object(platform, "windows_process_rows", return_value=[(r["ProcessId"], r["ParentProcessId"], r["CommandLine"]) for r in rows]), \
                patch.object(platform, "split_windows_command", side_effect=self.parts.get):
            self.assertEqual(bridge_engine.WindowsBridges().operands("slack-bridge.py"), {"41": "slack-bridge.py"})

    def test_a_bridge_started_by_another_installs_bridge_hides_neither(self):
        rows = [self.process(40, "python.exe", r"X:\old\slack-bridge.py"),
                self.process(41, "python.exe", r"X:\new\slack-bridge.py", parent=40)]
        with patch.object(platform, "windows_process_rows", return_value=[(r["ProcessId"], r["ParentProcessId"], r["CommandLine"]) for r in rows]), \
                patch.object(platform, "split_windows_command", side_effect=self.parts.get):
            self.assertEqual(sorted(bridge_engine.WindowsBridges().operands("slack-bridge.py")), ["40", "41"])

    def test_a_quoted_part_of_the_script_name_is_still_that_script(self):
        line = 'python.exe X:\\app\\sl"ack"-bridge.py'
        self.parts[line] = ["python.exe", r"X:\app\slack-bridge.py"]
        report = self.report([{"ProcessId": 50, "ParentProcessId": 1, "CommandLine": line}])
        self.assertEqual(report["slack-bridge"]["detail"], "pid 50")

    def test_fresh_gateway_poll_takes_precedence_and_avoids_the_scan(self):
        self.registry = [row for row in self.registry if row["id"] == "gateway"]
        live = self.process(22, "python.exe", "remote-gateway-bridge.py")
        for connected, last, expected in ((False, 990, "offline"), (True, None, "offline"), (True, 990, "running")):
            record = dict(ts=999, connected=connected, last_ok_ts=last)
            self.sidecar.write_text(json.dumps(record), encoding="utf-8")
            self.assertEqual(self.report([live], scans=0)["gateway"]["status"], expected)
        self.sidecar.write_text(json.dumps(dict(ts=1, connected=False)), encoding="utf-8")
        self.assertEqual(self.report([live])["gateway"]["detail"], "pid 22")
        self.assertEqual(self.report(None)["gateway"]["status"], "unknown")

    def test_explicit_probe_and_unix_probe_remain_in_control(self):
        with patch.object(platform, "windows_process_rows", return_value=[]) as scan:
            status.build_payload(self.registry, 1000)
            scan.assert_called_once_with()
            scan.reset_mock()
            payload = status.build_payload(self.registry, 1000, pgrep=lambda _: ["18"])
            self.assertTrue(all(s["detail"] == "pid 18" for s in payload["services"]))
            with patch.object(status.os, "name", "posix"), patch.object(subprocess, "run") as run:
                run.return_value.stdout = "19\n"
                payload = status.build_payload(self.registry, 1000)
                self.assertTrue(all(s["detail"] == "pid 19" for s in payload["services"]))
                self.assertEqual(run.call_args.args[0][:2], ["/usr/bin/pgrep", "-f"])
            scan.assert_not_called()

    def test_unrecognized_service_pattern_does_not_report_absence(self):
        with patch.object(platform, "windows_process_rows", return_value=[]):
            self.assertIsNone(bridge_engine.WindowsBridges().running("other"))

    def test_timeout_is_shared_across_rows_but_next_refresh_tries_again(self):
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("probe", 30)) as run:
            payload = status.build_payload(self.registry, 1000)
            self.assertEqual(run.call_count, 1)
            self.assertTrue(all(s["status"] == "unknown" for s in payload["services"]))
        row = self.process(16, "python.exe", "slack-bridge.py")
        self.assertEqual(self.report([row])["slack-bridge"]["status"], "running")

    def test_snapshot_uses_the_original_windows_arguments_before_flattening(self):
        row = self.process(16, "python.exe", "script.py", "two\nlines")
        result = subprocess.CompletedProcess([], 0, stdout=json.dumps(row))
        with patch.object(subprocess, "run", return_value=result), patch.object(platform, "is_linux", return_value=False), \
                patch.object(platform, "is_macos", return_value=False):
            with patch.object(platform, "is_windows", return_value=False):
                self.assertIsNone(platform.windows_process_rows())
            self.assertEqual(platform.windows_process_rows(), [(16, 1, row["CommandLine"])])
            result.stdout = json.dumps([{"ProcessId": 17, "CommandLine": None}, row])
            self.assertEqual([line for _, _, line in platform.windows_process_rows()], [row["CommandLine"], ""])
            self.assertNotIn("17", platform.process_snapshot())
            result.stdout = json.dumps([{}, row])
            self.assertIsNone(platform.windows_process_rows())
            snapshot = platform.process_snapshot()
            self.assertEqual(snapshot, "PID PPID ARGS\n16 1 python.exe script.py two lines\n")
            result.stdout = ""
            self.assertIsNone(platform.process_snapshot())
            with patch.object(platform, "windows_process_rows", side_effect=OSError):
                self.assertIsNone(platform.process_snapshot())


class EngineStatus(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.engine = Path(tmp.name) / "Current engine"
        self.other = Path(tmp.name) / "Other engine"
        for root in (self.engine, self.other):
            (root / "src").mkdir(parents=True)

    def check(self, *commands):
        argv = {subprocess.list2cmdline(args): args for args in commands}
        rows = [(pid, 1, line) for pid, line in enumerate(argv, 20)]
        with patch.object(platform, "windows_process_rows", return_value=rows) as scan, \
                patch.object(platform, "split_windows_command", side_effect=argv.get), \
                patch.object(bridge_engine, "read_cwd", side_effect=AssertionError):
            report = bridge_engine.check_bridge_engine_match(
                self.engine, Mock(side_effect=AssertionError), platform="win32")
        scan.assert_called_once_with()
        return report

    def test_python_options_keep_the_script_path(self):
        path = str(self.engine / "src" / "Slack-Bridge.py")
        report = self.check([r"X:\Test Folder\PYTHON.EXE", "-X", "utf8", "--check-hash-based-pycs", "always", path])
        self.assertEqual(report["status"], "ok")
        self.assertIn("1 bridge(s) run from this engine", report["detail"])

    def test_mismatch_is_visible_alongside_an_unresolved_relative_script(self):
        other = str(self.other / "src" / "telegram-bridge.py")
        report = self.check(["pythonw.exe", other], ["python.exe", "src/discord-bridge.py"])
        self.assertEqual(report["status"], "warn")
        self.assertIn("telegram-bridge pid 20", report["detail"])
        self.assertIn(str(self.other.resolve()), report["detail"])
        self.assertIn("relative script path and cwd unreadable", report["detail"])

    def test_unreadable_candidates_never_count_as_a_clean_scan(self):
        report = self.check(["python.exe", "a\ufffd/slack-bridge.py"])
        self.assertEqual(report["status"], "unknown")
        self.assertIn("command line unreadable", report["detail"])
        report = self.check(["python.exe", "telegram-bridge.py"])
        self.assertEqual(report["status"], "unknown")

    def test_unrelated_arguments_and_editors_do_not_report_another_install(self):
        other = str(self.other / "src" / "slack-bridge.py")
        report = self.check(["python.exe", "-m", "example", other], ["editor.exe", other],
                            ["python.exe", "other.py", other], ["python.exe", other + ".log"],
                            ["python.exe", str(self.other / "src" / "discord-bridge.py"), "send", "1", "text"])
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["detail"], "no bridge running")


@unittest.skipUnless(os.name == "nt", "the live Windows process list")
class LiveScan(unittest.TestCase):
    def test_a_running_script_is_found_once_and_gone_after_it_ends(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "slack-bridge.py"
            script.write_text("print('up', flush=True)\ninput()\n", encoding="utf-8")
            child = subprocess.Popen([sys.executable, str(script)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True)
            try:
                child.stdout.readline()
                ours = [p for p in bridge_engine.WindowsBridges().operands("slack-bridge.py").values() if p == str(script)]
                self.assertEqual(ours, [str(script)])
            finally:
                child.communicate("\n", timeout=30)
            self.assertNotIn(str(script), bridge_engine.WindowsBridges().operands("slack-bridge.py").values())


class ArgumentReader(unittest.TestCase):
    def test_borrowed_strings_are_copied_before_freeing_the_vector(self):
        parts = ["python.exe", "a b.py"]
        split, free = Mock(), Mock(side_effect=lambda _: parts.clear())

        def parse(line, count):
            ctypes.cast(count, ctypes.POINTER(ctypes.c_int))[0] = len(parts)
            return parts

        split.side_effect = parse
        dll = SimpleNamespace(CommandLineToArgvW=split, LocalFree=free)
        with patch.object(ctypes, "WinDLL", return_value=dll, create=True):
            result = platform.split_windows_command('python.exe "a b.py"')
        free.assert_called_once_with(parts)
        self.assertEqual(parts, [])
        self.assertEqual(result, ["python.exe", "a b.py"])

    def test_missing_parser_and_failed_split_supply_no_argv(self):
        with patch.object(ctypes, "WinDLL", side_effect=OSError, create=True):
            self.assertIsNone(platform.split_windows_command("invalid"))
        dll = SimpleNamespace(CommandLineToArgvW=Mock(return_value=None), LocalFree=Mock())
        with patch.object(ctypes, "WinDLL", return_value=dll, create=True):
            self.assertIsNone(platform.split_windows_command("invalid"))
        dll.LocalFree.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows argument parser")
    def test_native_parser_on_quoted_script_and_arguments(self):
        argv = [r"X:\Test Folder\python.exe", r"X:\Test Folder\discord-bridge.py", "send", 'a "quote"', ""]
        self.assertEqual(platform.split_windows_command(subprocess.list2cmdline(argv)), argv)


if __name__ == "__main__":
    unittest.main()
