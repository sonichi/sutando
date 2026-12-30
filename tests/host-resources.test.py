#!/usr/bin/env python3
"""Jobs that share one computer: budgets, leases, stops, and what is left when a wrapper is killed."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))
import host_resources as hr  # noqa: E402
from host_pressure import Reading  # noqa: E402

CALM = Reading(total_mb=16000, available_mb=12000, level=1, swap_mb=7600.0, load=2.0)


def until(what, seconds=25.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        found = what()
        if found:
            return found
        time.sleep(0.05)
    raise AssertionError("waited for nothing")


class Decisions(unittest.TestCase):
    """Who may start, without any process."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.time, self.reading = 1000.0, CALM
        self.host = hr.Host(Path(self.tmp.name) / "h", read=lambda: self.reading, now=lambda: self.time)
        self.budget = hr.Budget(cores=10, memory_mb=12000, min_disk_mb=1)

    def job(self, name, cores=1.0, memory=500.0, leases=(), state="waiting", first=False, disks=(), at=None):
        job = {"id": name, "name": name, "by": None, "need": {"cores": cores, "memory_mb": memory}, "leases": list(leases),
               "disks": list(disks), "first": first, "state": state, "asked_at": self.time if at is None else at, "waits_for": None}
        if state != "waiting":
            job.update(started_at=0.0, pid=1, seen={})
        self.host.save(job)
        return job

    def why(self, job):
        return self.host.blocked(job, self.budget, self.reading)

    def test_a_lease_has_one_holder_and_different_leases_run_side_by_side(self):
        self.job("a", leases=["d1"], state="running")
        self.assertIn("lease d1, held by a", self.why(self.job("b", leases=["d1"])))
        self.assertIsNone(self.why(self.job("c", leases=["d2"])))

    def test_all_or_nothing(self):
        self.job("a", cores=8, state="running")
        both = self.job("b", cores=4, leases=["d1"], at=990)
        self.assertIn("cores: 2 of 10 left", self.why(both))
        # It holds nothing while it waits, and yet nobody passes it for its lease.
        self.assertIn("first in line", self.why(self.job("c", leases=["d1"], at=991)))
        self.assertIsNone(self.why(self.job("d", leases=["d2"], at=992)))

    def test_a_large_job_is_passed_for_ten_minutes_and_no_longer(self):
        self.job("a", cores=6, state="running")
        self.job("large", cores=8, at=1000.0)
        small = self.job("small", cores=2, at=1001.0)
        self.assertIsNone(self.why(small))
        self.time += hr.AGED_S
        self.assertIn("kept for large", self.why(small))

    def test_an_orphan_keeps_its_lease_and_budget(self):
        self.job("a", cores=8, leases=["d1"], state="orphaned")
        self.assertIn("held by a", self.why(self.job("b", leases=["d1"])))
        self.assertIn("cores", self.why(self.job("c", cores=3)))

    def test_first_goes_to_the_front(self):
        self.job("a", at=1)
        self.job("b", at=2, first=True)
        self.assertEqual([j["id"] for j in self.host.jobs()], ["b", "a"])

    def test_under_pressure_heavy_jobs_wait_light_ones_run_and_it_goes_on_after(self):
        heavy, light = self.job("heavy", cores=4, memory=4000), self.job("light")
        for reading, words in ((Reading(level=2), "level 2"), (Reading(level=4), "level 4"),
                               (Reading(available_mb=3000), "3000 MB available"), (Reading(load=1e6), "load")):
            self.reading = reading
            self.assertIn(words, self.why(heavy))
            self.assertIsNone(self.why(light))
        self.reading = CALM
        self.assertIsNone(self.why(heavy))

    def test_old_swap_is_no_pressure_and_growing_swap_is(self):
        heavy = self.job("heavy", cores=4)
        self.assertIsNone(self.why(heavy))
        self.time += 10
        self.reading = Reading(level=1, swap_mb=8000.0)
        self.assertIn("swap is growing", self.why(heavy))
        self.time += 2 * hr.SWAP_WINDOW_S
        self.assertIsNone(self.why(heavy))

    def test_memory_a_young_job_has_not_taken_yet_is_counted(self):
        young = self.job("young", cores=4, memory=7000, state="running")
        self.host.save({**young, "started_at": self.time})
        heavy = self.job("heavy", cores=4, memory=5000.0)
        self.budget = hr.Budget(cores=10, memory_mb=16000)
        self.reading = Reading(available_mb=11000)
        self.assertIn("4000 MB available", self.why(heavy))
        self.time += hr.SETTLE_S
        self.assertIsNone(self.why(heavy))

    def test_a_full_disk_holds_a_heavy_job(self):
        self.budget = hr.Budget(cores=10, memory_mb=12000, min_disk_mb=10**9)
        self.assertIn("disk:", self.why(self.job("heavy", cores=4, disks=[self.tmp.name])))
        self.assertIsNone(self.why(self.job("other", cores=4)))

    def disk(self, name, wants, state="waiting", at=("one",), when=None):
        job = {**self.job(name, state=state, disks=at, at=when), "volumes": None}
        job["need"]["disk_mb"] = wants
        if state == "waiting":
            del job["volumes"]
        self.host.save(job)
        return job

    def test_space_promised_to_a_running_job_is_promised_once(self):
        free = {"one": 20480, "beside": 20480, "other": 20480}
        volumes = {"one": [1, 500], "beside": [2, 500], "other": [3, 900]}
        self.budget = hr.Budget(cores=10, memory_mb=12000, min_disk_mb=10240)
        with mock.patch.object(hr, "volume_of", lambda path: (volumes[path], free[path])):
            first = self.disk("a", 6144, when=1)
            self.assertIsNone(self.why(first))
            second = self.disk("b", 6144, when=2)
            self.assertIsNone(self.why(second), "neither runs yet: only one of them can be asked at a time")
            self.host.save({**first, "state": "running", "started_at": 0.0, "pid": 1, "seen": {}})
            second = self.disk("b", 6144, when=2)
            self.assertIn("6144 of it promised", self.why(second))
            self.assertIn("promised", self.why(self.disk("c", 6144, at=("beside",), when=3)), "the same free space under another name")
            self.assertIsNone(self.why(self.disk("d", 6144, at=("other",), when=4)))
            # Written: the space is gone from what is free, and stays promised until the job is over.
            free.update(one=14336, beside=14336)
            self.assertIn("promised", self.why(second))
            self.host.save({**first, "state": "orphaned", "started_at": 0.0, "pid": 1, "seen": {}})
            self.assertIn("promised", self.why(second), "an orphan may still write")
            # Over, with its files left there: the promise ends, and the space is still missing.
            self.host.close(self.host.find("a"), "finished", 0, outcome="finished")
            self.assertEqual(self.why(second), "disk: 14336 MB free at one, needs 16384")
            free.update(one=20480)
            self.assertIsNone(self.why(second))

    def test_a_promise_on_an_unknown_volume_counts_everywhere(self):
        self.budget = hr.Budget(cores=10, memory_mb=12000, min_disk_mb=10240)
        with mock.patch.object(hr, "volume_of", lambda path: ([1, 500], 20480)):
            self.disk("a", 6144, state="running")
            self.assertIn("promised", self.why(self.disk("b", 6144)))

    def test_a_group_number_with_nobody_known_in_it_is_not_certain(self):
        job = {"pid": 77, "seen": {"77": "gone"}}
        self.assertEqual(hr.left(job, {}), ({}, True))
        self.assertEqual(hr.left(job, {90: (1, 77)}), ({}, False))
        # The number belongs to a new process: nothing of it is this job's.
        self.assertEqual(hr.left(job, {77: (1, 77), 90: (77, 77)}), ({}, True))


class Running(unittest.TestCase):
    """Real processes, in a folder of their own."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith("HOST_RESOURCES_")},
                    "SUTANDO_HOST_RESOURCES_DIR": str(self.dir / "h")}
        self.host = hr.Host(self.dir / "h")
        (self.dir / "h" / "budget.json").write_text(json.dumps({"cores": 4, "memory_mb": 4096, "min_disk_mb": 1}))
        self.started = []
        self.addCleanup(self.clean)

    def clean(self):
        for one in self.started:
            if one.poll() is None:
                one.kill()
            one.wait()
        for path in self.dir.glob("pid*"):
            with open(path) as text:
                words = text.read().split()
            for word in words:
                try:
                    os.kill(int(word), signal.SIGKILL)
                except (OSError, ValueError):
                    pass

    def argv(self, *words):
        return [sys.executable, str(SRC / "host_resources.py"), *words]

    def start(self, job_id, script, *options):
        one = subprocess.Popen(self.argv("run", "--name", job_id, "--id", job_id, *options, "--", "sh", "-c", script),
                               env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.started.append(one)
        self.addCleanup(one.stdout.close)
        self.addCleanup(one.stderr.close)
        return one

    def ask(self, *words):
        return subprocess.run(self.argv(*words), env=self.env, capture_output=True, text=True, timeout=60)

    def state(self, job_id):
        return (self.host.find(job_id) or {}).get("state")

    def pid_in(self, name):
        path = self.dir / name
        return until(lambda: path.exists() and path.read_text().strip() and int(path.read_text()))

    def gone(self, pid):
        table = hr.processes()
        return table is not None and pid not in table

    def test_the_command_s_exit_code_and_output_come_through(self):
        done = self.ask("run", "--name", "x", "--", "sh", "-c", "echo out; exit 7")
        self.assertEqual((done.returncode, done.stdout), (7, "out\n"))
        self.assertEqual(self.ask("run", "--name", "x", "--", "/no/such").returncode, 127)

    def test_neither_command_nor_environment_is_stored(self):
        self.env["A_KEY"] = "s3cret-env"
        self.start("x", "echo s3cret-word >/dev/null; sleep 1").wait()
        stored = "".join(p.read_text() for p in (self.dir / "h").rglob("*.json"))
        self.assertNotIn("s3cret", stored)
        self.assertEqual(os.stat(self.dir / "h").st_mode & 0o077, 0)

    def test_one_holder_at_a_time(self):
        log = self.dir / "log"
        script = f'echo in >> "{log}"; sleep 0.6; echo out >> "{log}"'
        for one in [self.start(f"j{i}", script, "--lease", "d1") for i in range(3)]:
            self.assertEqual(one.wait(), 0)
        self.assertEqual(log.read_text().split(), ["in", "out"] * 3)

    def test_different_leases_overlap(self):
        self.start("a", "sleep 3", "--lease", "d1")
        self.start("b", "sleep 3", "--lease", "d2")
        until(lambda: self.state("a") == self.state("b") == "running")

    def test_a_stop_ends_the_whole_job_also_what_left_its_group(self):
        away = f'"{sys.executable}" -c "import os,time; os.setsid(); open(\'{self.dir}/pid1\',\'w\').write(str(os.getpid())); time.sleep(300)" &'
        one = self.start("a", f'{away} echo $$ > "{self.dir}/pid2"; wait', "--lease", "d1")
        far, near = self.pid_in("pid1"), self.pid_in("pid2")
        until(lambda: str(far) in (self.host.find("a") or {}).get("seen", {}))
        self.assertEqual(self.ask("cancel", "a", "--wait").stdout.strip(), "interrupted")
        self.assertTrue(self.gone(far) and self.gone(near))
        self.assertEqual(one.wait(), 143)

    def test_a_stop_while_waiting_never_starts_it(self):
        self.start("a", "sleep 300", "--lease", "d1")
        until(lambda: self.state("a") == "running")
        two = self.start("b", f'touch "{self.dir}/ran"', "--lease", "d1")
        until(lambda: self.state("b") == "waiting")
        self.assertEqual(self.ask("cancel", "b").stdout.strip(), "never_started")
        self.assertEqual(two.wait(), 143)
        self.assertFalse((self.dir / "ran").exists())

    def test_stop_answers_for_finished_and_unknown_jobs(self):
        self.start("a", "true").wait()
        self.assertEqual(self.ask("cancel", "a").stdout.strip(), "finished_first")
        self.assertEqual(self.ask("cancel", "never").stdout.strip(), "unknown")

    def test_a_killed_wrapper_s_command_is_ended_before_the_next_holder_starts(self):
        one = self.start("a", f'echo $$ > "{self.dir}/pid1"; sleep 300 & echo $! > "{self.dir}/pid2"; wait', "--lease", "d1")
        first, child = self.pid_in("pid1"), self.pid_in("pid2")
        until(lambda: str(child) in (self.host.find("a") or {}).get("seen", {}))
        one.kill()
        # Asks the process list itself: both must be gone at the moment the second one begins.
        seen = f'ps -p {first} >/dev/null || ps -p {child} >/dev/null && echo there || echo gone'
        done = self.ask("run", "--name", "b", "--lease", "d1", "--", "sh", "-c", seen)
        self.assertEqual(done.stdout.strip(), "gone")
        self.assertEqual(self.host.find("a")["outcome"], "interrupted")

    def test_a_killed_wrapper_s_command_that_ignores_the_polite_signal(self):
        one = self.start("a", f'trap "" TERM; echo $$ > "{self.dir}/pid1"; while :; do sleep 1; done', "--lease", "d1")
        pid = self.pid_in("pid1")
        until(lambda: self.state("a") == "running")
        one.kill()
        began = time.monotonic()
        self.assertEqual(self.ask("run", "--name", "b", "--lease", "d1", "--", "true").returncode, 0)
        self.assertGreaterEqual(time.monotonic() - began, hr.GRACE_S - 1)
        self.assertTrue(self.gone(pid))

    def left_alone(self):
        """A job whose wrapper alone was killed, with nobody waiting: its command, its child, and what is said of it."""
        one = self.start("a", f'echo $$ > "{self.dir}/pid1"; sleep 300 & echo $! > "{self.dir}/pid2"; wait', "--lease", "d1")
        pids = self.pid_in("pid1"), self.pid_in("pid2")
        until(lambda: str(pids[1]) in (self.host.find("a") or {}).get("seen", {}))
        one.kill()
        one.wait()
        return pids

    def test_asking_tells_that_the_wrapper_is_gone_and_ends_nothing(self):
        pids = self.left_alone()
        self.assertEqual(json.loads(self.ask("result", "a").stdout)["state"], "orphaned")
        self.assertEqual(json.loads(self.ask("status", "--json").stdout)["jobs"][0]["state"], "orphaned")
        said = self.ask("status").stdout
        self.assertIn(": orphaned", said)
        self.assertIn("its wrapper ended, and nobody has cleaned up after it; `cancel a` does", said)
        self.assertNotIn("--force", said)
        self.assertFalse(any(self.gone(p) for p in pids))

    def test_a_plain_stop_cleans_up_when_the_wrapper_is_gone(self):
        pids = self.left_alone()
        self.assertEqual(self.ask("cancel", "a").stdout.strip(), "interrupted")
        self.assertTrue(all(self.gone(p) for p in pids))
        self.assertEqual(self.host.find("a")["state"], "stopped")

    def test_a_plain_stop_of_a_job_with_its_wrapper_does_not_wait(self):
        one = self.start("a", 'trap "" TERM; while :; do sleep 1; done', "--lease", "d1")
        until(lambda: self.state("a") == "running")
        began = time.monotonic()
        self.assertEqual(self.ask("cancel", "a").stdout.strip(), "requested")
        self.assertLess(time.monotonic() - began, hr.GRACE_S)
        self.assertEqual(json.loads(self.ask("status", "--json").stdout)["jobs"][0]["state"], "running")
        one.wait()

    def test_wrapper_and_command_killed_together(self):
        one = self.start("a", f'echo $$ > "{self.dir}/pid1"; sleep 300', "--lease", "d1")
        pid = self.pid_in("pid1")
        until(lambda: self.state("a") == "running")
        time.sleep(1.5)
        one.kill()
        os.kill(pid, signal.SIGKILL)
        self.assertEqual(self.ask("run", "--name", "b", "--lease", "d1", "--", "true").returncode, 0)

    def test_what_a_finished_command_left_running_is_ended(self):
        one = self.start("a", f'sleep 300 >/dev/null 2>&1 & echo $! > "{self.dir}/pid1"; sleep 1.5', "--lease", "d1")
        pid = self.pid_in("pid1")
        self.assertEqual(one.wait(), 0)
        self.assertTrue(self.gone(pid))

    def test_an_unrelated_process_is_never_ended(self):
        other = subprocess.Popen(["sleep", "300"], start_new_session=True)
        self.started.append(other)
        one = self.start("a", "sleep 300", "--lease", "d1")
        until(lambda: self.state("a") == "running")
        one.kill()
        one.wait()
        # Its number is in the record, with the start mark of a process that is long gone.
        with self.host.locked():
            job = self.host.find("a")
            job["seen"][str(other.pid)] = "darwin-0:1.000000"
            self.host.save(job)
        self.assertEqual(self.ask("run", "--name", "b", "--lease", "d1", "--", "true").returncode, 0)
        self.assertIsNone(other.poll())

    def test_one_id_runs_once(self):
        words = ("submit", "--name", "x", "--id", "same", "--", "sh", "-c", f'echo ran >> "{self.dir}/log"')
        for _ in range(3):
            self.assertEqual(json.loads(self.ask(*words).stdout)["id"], "same")
        self.assertEqual(json.loads(self.ask("result", "same", "--wait").stdout)["exit_code"], 0)
        self.assertEqual(json.loads(self.ask(*words).stdout)["state"], "finished")
        self.assertEqual((self.dir / "log").read_text(), "ran\n")

    def test_two_workspaces_do_not_get_the_same_free_space(self):
        """Real jobs: with room for one and a half of what each asks for, the second starts when the first is over."""
        ones = [self.dir / "w1", self.dir / "w2"]
        for one in ones:
            one.mkdir()
        free = shutil.disk_usage(self.dir).free // (1 << 20)
        wants = ("--need", f"disk_mb={free * 2 // 3}")
        self.start("a", f'while [ ! -e "{self.dir}/go" ]; do sleep 0.1; done', *wants, "--disk", str(ones[0]))
        until(lambda: self.state("a") == "running")
        two = self.start("b", "true", *wants, "--disk", str(ones[1]))
        until(lambda: "promised" in ((self.host.find("b") or {}).get("waits_for") or ""))
        self.start("light", "true").wait()
        self.assertEqual((self.state("light"), self.state("b")), ("finished", "waiting"))
        (self.dir / "go").touch()
        self.assertEqual(two.wait(), 0)

    def test_what_can_never_run_is_refused_at_once(self):
        for words in (("--need", "cores=5"), ("--need", "memory_mb=9999"), ("--need", "gpus=1"), ("--id", "../x")):
            self.assertEqual(self.ask("run", "--name", "x", *words, "--", "true").returncode, hr.REFUSED, words)

    def test_inside_a_job_its_leases_are_held_already_and_no_other_can_be_added(self):
        inner = f'"{sys.executable}" "{SRC / "host_resources.py"}" run --name in --lease '
        done = self.ask("run", "--name", "out", "--lease", "d1", "--need", "cores=4", "--", "sh", "-c",
                        f'{inner} d1 -- echo in; {inner} d2 -- echo never; echo $?')
        self.assertEqual(done.stdout.split(), ["in", str(hr.REFUSED)])

    def test_the_older_queue_s_lock_keeps_both_apart(self):
        path = self.dir / "old.lock"
        holder = subprocess.Popen([sys.executable, "-c", "import fcntl,os,sys,time\nfd=os.open(sys.argv[1],os.O_CREAT|os.O_RDWR)\n"
                                   "fcntl.flock(fd,fcntl.LOCK_EX)\nprint('held',flush=True)\ntime.sleep(300)", str(path)],
                                  stdout=subprocess.PIPE, text=True)
        self.started.append(holder)
        self.addCleanup(holder.stdout.close)
        holder.stdout.readline()
        self.start("a", "sleep 4", "--also-lock", str(path))
        until(lambda: "older queue" in ((self.host.find("a") or {}).get("waits_for") or ""))
        holder.kill()
        until(lambda: self.state("a") == "running")
        self.start("b", "sleep 4", "--also-lock", str(path))
        until(lambda: self.state("a") == self.state("b") == "running")
        fd = os.open(path, os.O_RDWR)
        self.addCleanup(os.close, fd)
        with self.assertRaises(BlockingIOError):
            hr.fcntl.flock(fd, hr.fcntl.LOCK_EX | hr.fcntl.LOCK_NB)


if __name__ == "__main__":
    unittest.main()
