#!/usr/bin/env python3
"""port_pressure (src/port_pressure.py): count LOCAL ephemeral-port sockets, warn only when sustained."""

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import ast
import importlib.util
import json
import signal
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
DAY = 86400
NOW = 2_000_000_000.0
FIRST, LAST = 49152, 65535  # 16384 ports inclusive; half = 8192
RANGE = {"net.inet.ip.portrange.first": FIRST, "net.inet.ip.portrange.last": LAST}
HIGH = 40000


def sc(pcb=HIGH):
    return {**RANGE, "net.inet.tcp.pcbcount": pcb}.get


HEADER = ("Active Internet connections (including servers)\n"
          "Proto Recv-Q Send-Q  Local Address          Foreign Address        (state)\n")


def _load():
    spec = importlib.util.spec_from_file_location("pp", REPO / "src" / "port_pressure.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def line(local, state="ESTABLISHED", foreign="1.2.3.4.443", proto="tcp4"):
    return f"{proto}       0      0  {local:<22} {foreign:<22} {state}\n"


def ephemeral(n, state="ESTABLISHED"):
    return HEADER + "".join(line(f"10.0.0.1.{FIRST + i}", state) for i in range(n))


def fixed_port(n):
    return HEADER + "".join(line("10.0.0.1.443", foreign=f"9.9.{i // 250}.{i % 250}.5000") for i in range(n))


class TestPortPressure(unittest.TestCase):
    def setUp(self):
        self.hc = _load()

    def _run(self, outputs, platform="darwin", up_days=59):
        outs = list(outputs)
        sleeps = []
        r = self.hc.check_ephemeral_port_pressure(
            platform=platform, sysctl=sc(), netstat=lambda t=None: outs.pop(0), sleep=sleeps.append,
            boottime=lambda: NOW - up_days * DAY, now=NOW)
        return r, sleeps

    def test_many_connections_to_one_fixed_server_port_do_not_warn(self):
        r, sleeps = self._run([fixed_port(40000)])
        self.assertEqual(r["status"], "ok", r)
        self.assertEqual(sleeps, [])

    def test_many_sockets_sharing_few_local_ports_do_not_warn(self):
        shared = HEADER + "".join(line(f"10.0.0.1.{FIRST + i % 5}", "TIME_WAIT", f"8.8.{i // 250}.{i % 250}.443")
                                  for i in range(30000))
        r, sleeps = self._run([shared])
        self.assertEqual(r["status"], "ok", r)
        self.assertEqual(self.hc.ephemeral_socket_counts(shared, FIRST, LAST), (5, 30000))
        self.assertEqual(sleeps, [])

    def test_high_time_wait_over_few_ports_reports_context_but_never_triggers(self):
        few = HEADER + "".join(line(f"10.0.0.1.{FIRST + i % 3}", "TIME_WAIT") for i in range(20000))
        self.assertEqual(self._run([few])[0]["status"], "ok")
        flat = ephemeral(9000, "ESTABLISHED")
        r, _ = self._run([flat, flat])
        self.assertEqual(r["status"], "warn")
        self.assertIn("0 sockets in TIME_WAIT", r["detail"])

    def test_long_uptime_with_healthy_count_does_not_warn(self):
        r, _ = self._run([ephemeral(500)], up_days=59)
        self.assertEqual(r["status"], "ok", r)

    def test_high_ephemeral_count_that_drains_gives_no_warning(self):
        r, _ = self._run([ephemeral(10000), ephemeral(6000)])
        self.assertEqual(r["status"], "ok", r)

    def test_high_ephemeral_count_that_stays_flat_warns(self):
        r, _ = self._run([ephemeral(10000, "TIME_WAIT")] * 2, up_days=59)
        self.assertEqual(r["status"], "warn", r)
        for word in ("estimated sustained local ephemeral-port pressure", "10000 distinct local ports in use",
                     "of 16384 (61%)", "10000 sockets in TIME_WAIT",
                     "leaking", "EADDRNOTAVAIL", "reboot", "59 days", "some macOS builds"):
            self.assertIn(word, r["detail"])

    def test_exactly_at_threshold_is_ok_and_range_is_inclusive(self):
        self.assertEqual(self._run([ephemeral(8192)])[0]["status"], "ok")
        self.assertEqual(self._run([ephemeral(8193)] * 2)[0]["status"], "warn")
        self.assertEqual(self.hc.ephemeral_socket_counts(
            HEADER + line(f"10.0.0.1.{FIRST}") + line(f"10.0.0.1.{LAST}") + line(f"10.0.0.1.{FIRST - 1}"),
            FIRST, LAST), (2, 0))


    def test_sleep_only_when_over_threshold(self):
        self.assertEqual(self._run([ephemeral(100)])[1], [])
        self.assertEqual(self._run([ephemeral(9000)] * 2)[1], [self.hc.PORT_RECHECK_S])

    def test_real_sleep_not_called_on_a_healthy_host(self):
        with mock.patch.object(self.hc.time, "sleep") as sl:
            self.hc.check_ephemeral_port_pressure(platform="darwin", sysctl=sc(),
                                                  netstat=lambda t=None: ephemeral(5))
        sl.assert_not_called()

    def test_parses_ipv6_wildcard_and_header_lines(self):
        text = (HEADER
                + line("::1.50123", proto="tcp6")
                + line("fe80::1%lo0.50124", proto="tcp6")
                + line("2601:600:8582:4a.52887", proto="tcp6", state="TIME_WAIT")
                + line("*.443", state="LISTEN", foreign="*.*")
                + line("*.*", state="CLOSED", foreign="*.*")
                + "garbage line\n")
        self.assertEqual(self.hc.ephemeral_socket_counts(text, FIRST, LAST), (3, 1))

    def test_pcbcount_under_threshold_skips_netstat(self):
        def boom(t=None):
            raise AssertionError("netstat must not run")
        r = self.hc.check_ephemeral_port_pressure(platform="darwin", sysctl=sc(8192), netstat=boom)
        self.assertEqual(r["status"], "ok", r)
        r = self.hc.check_ephemeral_port_pressure(platform="darwin", sysctl=sc(8193),
                                                  netstat=lambda t=None: ephemeral(10))
        self.assertIn("distinct local ports", r["detail"])

    def test_missing_pcbcount_is_did_not_run(self):
        r = self.hc.check_ephemeral_port_pressure(platform="darwin", sysctl=RANGE.get,
                                                  netstat=lambda t=None: ephemeral(10))
        self.assertEqual(r["status"], "warn")
        self.assertIn("did not run", r["detail"])

    def _timeout_reader(self, results):
        calls = iter(results)

        def get(budget):
            self.budgets.append(budget)
            v = next(calls)
            if v == "T":
                raise subprocess.TimeoutExpired("netstat", budget)
            return v
        return get

    def test_first_netstat_timeout_warns_naming_pcbcount(self):
        self.budgets = []
        r = self.hc.check_ephemeral_port_pressure(platform="darwin", sysctl=sc(33000),
                                                  netstat=self._timeout_reader(["T"]), sleep=lambda s: None)
        self.assertEqual(r["status"], "warn", r)
        for word in ("measurement unavailable", "did not finish within 10 s", "pcbcount is 33000",
                     "threshold of 8192", "counts all TCP sockets", "check connections manually"):
            self.assertIn(word, r["detail"])
        for word in ("reboot", "sustained", "TIME_WAIT", "leaking"):
            self.assertNotIn(word, r["detail"])
        self.assertEqual(self.budgets, [10.0])

    def test_busy_fixed_port_server_with_first_read_timeout_gets_no_pressure_claim(self):
        self.budgets = []
        r = self.hc.check_ephemeral_port_pressure(platform="darwin", sysctl=sc(41000),
                                                  netstat=self._timeout_reader(["T"]))
        self.assertIn("measurement unavailable", r["detail"])
        self.assertIn("does not show ephemeral-port pressure", r["detail"])
        self.assertNotIn("reboot", r["detail"])
        self.assertNotIn("sustained", r["detail"])

    def test_second_netstat_timeout_warns_and_budget_is_shared(self):
        self.budgets = []
        clock = iter([0.0, 1.0, 4.0])  # start, after first read, after the sleep
        r = self.hc.check_ephemeral_port_pressure(
            platform="darwin", sysctl=sc(33000), monotonic=lambda: next(clock), sleep=lambda s: None,
            netstat=self._timeout_reader([ephemeral(9000), "T"]))
        self.assertEqual(r["status"], "warn", r)
        self.assertIn("high but not confirmed sustained", r["detail"])
        for word in ("9000 distinct local ports in use of 16384 (54%)", "0 sockets in TIME_WAIT",
                     "second read did not complete", "re-check"):
            self.assertIn(word, r["detail"])
        self.assertNotIn("reboot", r["detail"])
        self.assertEqual(self.budgets, [10.0, 6.0])

    def test_slow_first_read_skips_second_and_says_so(self):
        self.budgets = []
        clock = iter([0.0, 6.0])
        r = self.hc.check_ephemeral_port_pressure(
            platform="darwin", sysctl=sc(33000), monotonic=lambda: next(clock), sleep=lambda s: self.fail("slept"),
            netstat=self._timeout_reader([ephemeral(9000)]))
        self.assertEqual(r["status"], "warn", r)
        self.assertIn("high but not confirmed sustained", r["detail"])
        self.assertIn("second read was skipped", r["detail"])
        self.assertNotIn("reboot", r["detail"])
        self.assertEqual(self.budgets, [10.0])

    def test_real_timeout_kills_the_probes_own_child(self):
        procs = []
        real_popen = subprocess.Popen

        class Recording(real_popen):
            def __init__(self, argv, *a, **kw):
                super().__init__(["sleep", "977"], *a, **kw)
                procs.append(self)

        try:
            with mock.patch.object(self.hc.subprocess, "Popen", Recording):
                r = self.hc.check_ephemeral_port_pressure(platform="darwin", sysctl=sc(33000), timeout=0.5,
                                                          sleep=lambda s: None)
            self.assertEqual(r["status"], "warn", r)
            self.assertIn("measurement unavailable: netstat did not finish within 0.5 s", r["detail"])
            self.assertEqual(len(procs), 1)
            self.assertEqual(procs[0].poll(), -signal.SIGKILL)
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def test_no_parsable_data_lines_is_none(self):
        self.assertIsNone(self.hc.ephemeral_socket_counts(HEADER, FIRST, LAST))
        self.assertIsNone(self.hc.ephemeral_socket_counts("tcp4 x y z", FIRST, LAST))

    def test_non_darwin_skipped(self):
        r, _ = self._run([], platform="linux")
        self.assertEqual((r["status"], r["detail"]), ("ok", "not macOS — skipped"))

    def test_failed_sysctl_or_netstat_is_warn_did_not_run(self):
        r = self.hc.check_ephemeral_port_pressure(platform="darwin", sysctl=lambda k: None,
                                                  netstat=lambda t=None: ephemeral(5))
        self.assertEqual(r["status"], "warn")
        self.assertIn("did not run", r["detail"])

    def test_failed_first_netstat_is_unavailable_without_advice(self):
        for out in (None, HEADER):
            r = self.hc.check_ephemeral_port_pressure(platform="darwin", sysctl=sc(33000),
                                                      netstat=lambda t=None, o=out: o)
            self.assertEqual(r["status"], "warn")
            self.assertIn("measurement unavailable", r["detail"])
            self.assertNotIn("reboot", r["detail"])

    def test_failed_second_read_is_unconfirmed_without_reboot_advice(self):
        outs = iter([ephemeral(9000), None])
        r = self.hc.check_ephemeral_port_pressure(platform="darwin", sysctl=sc(),
                                                  netstat=lambda t=None: next(outs), sleep=lambda s: None)
        self.assertEqual(r["status"], "warn")
        self.assertIn("high but not confirmed sustained", r["detail"])
        self.assertNotIn("reboot", r["detail"])

    def test_readers_parse_and_fail_closed(self):
        with mock.patch.object(self.hc.subprocess, "run", return_value=mock.Mock(stdout="123\n")):
            self.assertEqual(self.hc._sysctl_int("x"), 123)
        with mock.patch.object(self.hc.subprocess, "run", return_value=mock.Mock(stdout="junk")):
            self.assertIsNone(self.hc._sysctl_int("x"))
        with mock.patch.object(self.hc.subprocess, "run", return_value=mock.Mock(stdout="t", returncode=0)):
            self.assertEqual(self.hc._netstat_tcp(5), "t")
        with mock.patch.object(self.hc.subprocess, "run", return_value=mock.Mock(stdout="t", returncode=1)):
            self.assertIsNone(self.hc._netstat_tcp(5))
        with mock.patch.object(self.hc.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(self.hc._netstat_tcp(5))

    def test_boottime_parser(self):
        out = "{ sec = 1700000000, usec = 123 } Tue Nov 14 22:13:20 2023\n"
        with mock.patch.object(self.hc.subprocess, "run", return_value=mock.Mock(stdout=out)):
            self.assertEqual(self.hc._boottime_epoch(), 1700000000)
        with mock.patch.object(self.hc.subprocess, "run", return_value=mock.Mock(stdout="garbage")):
            self.assertIsNone(self.hc._boottime_epoch())

    def test_registered_in_run_all_checks(self):
        tree = ast.parse((REPO / "src" / "health-check.py").read_text())
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_all_checks")
        called = {c.func.id for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
        self.assertIn("check_ephemeral_port_pressure", called)

    def test_name_listed_in_health_causes(self):
        sys.path.insert(0, str(REPO / "src"))
        import recovery_issues
        self.assertIn("ephemeral-port-pressure", recovery_issues.HEALTH_CAUSES)


class TestStandaloneModule(unittest.TestCase):
    def setUp(self):
        self.pp = _load()

    def _result(self, outputs, pcb=HIGH):
        outs = list(outputs)
        return self.pp.check_ephemeral_port_pressure(
            platform="darwin", sysctl=sc(pcb), netstat=lambda t=None: outs.pop(0), sleep=lambda s: None,
            boottime=lambda: None)

    def test_stops_precheck_only_for_the_full_sustained_warning(self):
        sustained = self._result([ephemeral(9000)] * 2)
        self.assertTrue(sustained["sustained"])
        self.assertTrue(self.pp.stops_precheck(sustained))
        clock = iter([0.0, 1.0, 4.0])
        unconfirmed = self.pp.check_ephemeral_port_pressure(
            platform="darwin", sysctl=sc(33000), monotonic=lambda: next(clock), sleep=lambda s: None,
            boottime=lambda: None, netstat=_raising_second(ephemeral(9000)))
        unavailable = self.pp.check_ephemeral_port_pressure(
            platform="darwin", sysctl=sc(33000), netstat=_raising_second())
        did_not_run = self.pp.check_ephemeral_port_pressure(platform="darwin", sysctl=lambda k: None)
        drained = self._result([ephemeral(9000), ephemeral(100)])
        healthy = self._result([], pcb=10)
        for name, r in (("unconfirmed", unconfirmed), ("unavailable", unavailable),
                        ("did not run", did_not_run), ("drained", drained), ("healthy", healthy)):
            self.assertFalse(self.pp.stops_precheck(r), name)
        self.assertIn("high but not confirmed sustained", unconfirmed["detail"])
        self.assertIn("measurement unavailable", unavailable["detail"])

    def test_stops_precheck_needs_the_field_not_the_wording(self):
        self.assertFalse(self.pp.stops_precheck({"status": "warn", "detail": "estimated sustained local"}))
        self.assertFalse(self.pp.stops_precheck({"status": "ok", "sustained": True}))

    def test_running_the_file_prints_one_json_line_and_exits_zero(self):
        r = subprocess.run([sys.executable, str(REPO / "src" / "port_pressure.py")],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        row = json.loads(r.stdout)
        self.assertEqual(r.stdout.count("\n"), 1)
        self.assertEqual(set(row), {"name", "status", "detail", "sustained"})
        self.assertEqual(row["name"], "ephemeral-port-pressure")
        self.assertIsInstance(row["sustained"], bool)

    def test_stdin_invocation_without_a_checkout_works(self):
        src = (REPO / "src" / "port_pressure.py").read_text()
        r = subprocess.run([sys.executable, "-"], input=src, capture_output=True, text=True, timeout=60, cwd="/")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["name"], "ephemeral-port-pressure")

    def test_module_imports_only_the_standard_library(self):
        tree = ast.parse((REPO / "src" / "port_pressure.py").read_text())
        mods = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                mods |= {a.name.split(".")[0] for a in n.names}
            elif isinstance(n, ast.ImportFrom):
                mods.add((n.module or "").split(".")[0])
        self.assertLessEqual(mods, {"json", "re", "subprocess", "sys", "time", "typing", "os"})


class TestHealthCheckUsesTheModule(unittest.TestCase):
    def test_health_check_imports_the_same_function_and_keeps_the_row(self):
        sys.path.insert(0, str(REPO / "src"))
        import port_pressure
        spec = importlib.util.spec_from_file_location("hc", REPO / "src" / "health-check.py")
        hc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hc)
        self.assertIs(hc.check_ephemeral_port_pressure, port_pressure.check_ephemeral_port_pressure)
        for gone in ("_sysctl_int", "_netstat_tcp", "ephemeral_socket_counts", "PORT_RECHECK_S"):
            self.assertFalse(hasattr(hc, gone), gone)


def _raising_second(first=None):
    calls = iter([first, "T"] if first else ["T"])

    def get(budget):
        v = next(calls)
        if v == "T":
            raise subprocess.TimeoutExpired("netstat", budget)
        return v
    return get


if __name__ == "__main__":
    unittest.main()
