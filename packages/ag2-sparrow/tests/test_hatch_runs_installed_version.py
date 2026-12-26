#!/usr/bin/env python3
"""A Hatch Sparrow ends up RUNNING the installed version, not only having it on disk.

Installed: real wheels in a real environment, a real listener process and a stand-in gateway, offline. The old
wheel is this tree with what older releases lacked taken out. Current: the restart's conditions, one by one."""
import base64
import contextlib
import hashlib
import importlib.metadata
import io
import itertools
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402
from _helpers.passwd_home import own_passwd_home  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hatch_adapter as base  # noqa: E402

from ag2_sparrow import __version__, setup_fetch  # noqa: E402
from ag2_sparrow.adapters.hatch import cli as hatch_cli, keepalive, self_upgrade  # noqa: E402

PKG = Path(__file__).resolve().parents[1] / "ag2_sparrow"
AGENT, OWNER, DM, ROOM = "@m.agent:example.org", "@o:example.org", "!dm:example.org", "!room:example.org"
OLD, NEW, NEWER = "0.12.18", "9.1.0", "9.2.0"
CAN_STOP = hasattr(os, "pidfd_open") or sys.platform == "darwin"
# macOS has no pidfd; its process-exit event is the same kind of handle.
PIDFD = '''import os, select, signal
if not hasattr(os, "pidfd_open"):
    held, close = {}, os.close
    def pidfd_open(pid, flags=0):
        q = select.kqueue()
        q.control([select.kevent(pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD, select.KQ_NOTE_EXIT)], 0)
        held[q.fileno()] = (q, pid)
        return q.fileno()
    os.pidfd_open = pidfd_open
    signal.pidfd_send_signal = lambda fd, sig, *a: os.kill(held[fd][1], sig)
    os.close = lambda fd: held.pop(fd)[0].close() if fd in held else close(fd)
'''


def wheel(folder: Path, version: str, older=False) -> Path:
    """This tree as pip's own build lays it out, under `version`. `older`: without the running version in the
    status, and refusing to update a copy installed from a wheel file, as released versions to 0.12.21 do."""
    files = {}
    for path in sorted(PKG.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            files[f"ag2_sparrow/{path.relative_to(PKG).as_posix()}"] = path.read_bytes()
    init = "ag2_sparrow/__init__.py"
    files[init] = re.sub(rb'(?m)^__version__ = .*$', f'__version__ = "{version}"'.encode(), files[init])
    if older:
        for name, line, was in (
                ("ag2_sparrow/remote_gateway_bridge.py", b'            "package_version": _PACKAGE_VERSION,\n'
                 b'            # Re-read', b"            # Re-read"),
                ("ag2_sparrow/remote_gateway_bridge.py", b'            "launched_via": _LAUNCHED_VIA,\n            # The '
                 b'version this process loaded; an adapter compares it with the installed one.\n'
                 b'            "package_version": _PACKAGE_VERSION,\n', b'            "launched_via": _LAUNCHED_VIA,\n'),
                ("ag2_sparrow/adapters/hatch/self_upgrade.py", b" and not _from_wheel_file(direct_url, dist.version)", b"")):
            files[name] = files[name].replace(line, was)
    info = f"ag2_sparrow-{version}.dist-info"
    files[f"{info}/METADATA"] = f"Metadata-Version: 2.1\nName: ag2-sparrow\nVersion: {version}\nProvides-Extra: hatch\n".encode()
    files[f"{info}/WHEEL"] = b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    files[f"{info}/entry_points.txt"] = (b"[console_scripts]\nag2-sparrow = ag2_sparrow.command:main\n"
                                         b"ag2-sparrow-hatch = ag2_sparrow.adapters.hatch.cli:main\n")
    rows = [f"{name},sha256={base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode()},{len(data)}"
            for name, data in files.items()]
    files[f"{info}/RECORD"] = ("\n".join([*rows, f"{info}/RECORD,,"]) + "\n").encode()
    out = folder / f"ag2_sparrow-{version}-py3-none-any.whl"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return out


class Gateway:
    """The relay as this listener uses it: a task is served until it is acknowledged."""

    def __init__(self, target: "Path | None"):
        self.target, self.versions, self.installed, self.sent = target, [], [], []
        self.waiting, self.answers = {}, []
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                size = int(self.headers.get("Content-Length") or 0)
                sent = json.loads(self.rfile.read(size) or b"{}")
                body = json.dumps(gateway.answer(self.path.split("?")[0], sent)).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                with contextlib.suppress(OSError):
                    self.wfile.write(body)
            do_GET = do_PUT = do_POST
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def setup(self):
        package = {} if self.target is None else {
            "min_version": "0.6.3", "target_version": self.target.name.split("-")[1],
            "target_sha256": {self.target.name: hashlib.sha256(self.target.read_bytes()).hexdigest()}}
        text = json.loads((PKG / "adapters/hatch/builtin-runtime-text.json").read_text())
        return {"schema_version": 1, "revision": f"acp.muse.{package.get('target_version', 'none')}", "agent_mxid": AGENT,
                "kind": "acp", "vendor": "muse", "text_schema_version": 1, "tunables": {}, "package": package,
                "runtime_text": {k: text[k] for k in ("prompt", "worker_note", "restart_hint")}}

    def answer(self, path, sent):
        if path.endswith("/v1/heartbeat"):
            self.versions += [v for v in [sent.get("package_version")] if self.versions[-1:] != [v]]
            self.installed.append(sent.get("installed_version"))
            return {"ok": True, "setup_revision": self.setup()["revision"]}
        if path.endswith("/v1/setup"):
            return self.setup()
        if path.endswith("/v1/agents"):
            return {"agents": [{"id": AGENT, "owner": OWNER, "owner_dm_room": DM}]}
        if path.endswith("/v1/room") and sent.get("op") == "members":
            return {"ok": True, "members": [{"user_id": AGENT}, {"user_id": OWNER}]}
        if path.endswith("/v1/room"):
            self.sent.append(sent.get("body"))
            return {"ok": True, "event_id": f"$e{len(self.sent)}"}
        if path.endswith("/ack"):
            self.waiting.pop(sent.get("id"), None)
        if path.endswith("/v1/results"):
            self.answers.append((sent.get("id"), sent.get("body")))
        time.sleep(0.3)
        return {"ok": True, "tasks": list(self.waiting.values())}

    def ask(self, tid):
        self.waiting[tid] = {"id": tid, "source": "ag2space", "channel_id": ROOM, "user_id": OWNER, "task": "hello",
                             "access_tier": "owner", "timestamp": "2026-01-01T00:00:00Z"}


@unittest.skipUnless(CAN_STOP, "no handle on a process here")
class Installed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp())
        cls.addClassCleanup(base.shutil.rmtree, cls.root, ignore_errors=True)
        cls.dist = cls.root / "wheels"
        cls.dist.mkdir()
        cls.old, cls.new, cls.newer = wheel(cls.dist, OLD, older=True), wheel(cls.dist, NEW), wheel(cls.dist, NEWER)

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=self.root))
        self.venv, self.home = self.dir / "venv", self.dir / "home"
        subprocess.run([sys.executable, "-m", "venv", str(self.venv)], check=True)
        site = next(self.venv.glob("lib/python3*/site-packages"))
        (site / "pidfd_stand_in.py").write_text(PIDFD)
        (site / "pidfd_stand_in.pth").write_text("import pidfd_stand_in\n")
        for name in ("state", "result_dir", "task_dir"):
            (self.home / ".ag2-sparrow" / name).mkdir(parents=True)
        self.state, self.results = self.home / ".ag2-sparrow/state", self.home / ".ag2-sparrow/result_dir"
        self.addCleanup(self.end_all)

    def gateway(self, target=None):
        gw = Gateway(target)
        self.addCleanup(gw.server.shutdown)
        env = self.home / ".config/ag2-sparrow/relay.env"
        env.parent.mkdir(parents=True)
        env.write_text(f"REMOTE_TASK_TOKEN={gw.url}|stand-in\n")
        env.chmod(0o600)
        return gw

    def run_(self, name, *args):
        env = {"HOME": str(self.home), "PATH": f"{self.venv}/bin:/usr/bin:/bin", "PIP_NO_INDEX": "1",
               "PIP_FIND_LINKS": str(self.dist), "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_CACHE_DIR": "1",
               **{k: os.environ[k] for k in (own_passwd_home.ENV, "PYTHONPATH")}}
        r = subprocess.run([str(self.venv / "bin" / name), *map(str, args)], env=env, capture_output=True, text=True, timeout=180)
        self.log = r.stdout + r.stderr
        return r

    def put(self, what):
        """pip install from the wheel file, as the setup steps do."""
        r = self.run_("python", "-m", "pip", "install", "-q", f"{what}[hatch]")
        self.assertEqual(r.returncode, 0, self.log)

    def install(self):
        return self.run_("ag2-sparrow-hatch", "install", "--mxid", AGENT, "--no-service")

    def keepawake(self):
        self.run_("ag2-sparrow-hatch", "keepalive", "keepawake")
        return (self.home / "keepalive-probe.log").read_text().splitlines()[-1]

    def until(self, what, seconds=60):
        end = time.monotonic() + seconds
        while not what() and time.monotonic() < end:
            time.sleep(0.2)
        return bool(what())

    def holder(self):
        with contextlib.suppress(OSError, ValueError):
            return json.loads((self.state / "locks/gateway-bridge.lock").read_text())["pid"]

    def end_all(self):
        for line in subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout.splitlines():
            if str(self.venv) in line and "/ag2-sparrow" in line:
                with contextlib.suppress(OSError):
                    os.kill(int(line.split()[0]), signal.SIGKILL)

    def say(self, name):
        (self.results / f"proactive-{name}.txt").write_text(f"[channel: {ROOM}]\n{name}\n")

    def old_running(self, target=None):
        gw = self.gateway(target)
        self.put(self.old)
        self.assertEqual(self.install().returncode, 0, self.log)
        self.assertTrue(self.until(lambda: gw.versions == [OLD]), gw.versions)
        return gw, self.holder()

    def test_a_task_and_its_answer_cross_the_restart_once(self):
        gw, old = self.old_running()
        tasks = self.home / ".ag2-sparrow/task_dir"
        for tid in ("task-1", "task-2"):
            gw.ask(tid)
            self.assertTrue(self.until(lambda: (tasks / f"{tid}.txt").exists()), list(tasks.iterdir()))
            if tid == "task-1":  # it arrived at the old one; the new one sends its answer and takes the next
                self.put(self.new)
                self.assertIn("restarted=1", self.keepawake(), self.log)
                self.assertNotEqual(self.holder(), old)
            (self.results / f"{tid}.txt").write_text(f"answer to {tid}")
            self.assertTrue(self.until(lambda: len(gw.answers) >= int(tid[-1])), gw.answers)
        time.sleep(3)
        self.assertEqual([(t, b.strip()) for t, b in gw.answers], [(t, f"answer to {t}") for t in ("task-1", "task-2")])
        self.assertEqual(gw.versions, [OLD, NEW])

    def test_the_setup_steps_over_an_old_copy_end_with_the_new_version_running(self):
        gw, old = self.old_running()
        self.say("before")
        self.assertTrue(self.until(lambda: gw.sent == ["before"]), gw.sent)
        self.put(self.new)
        self.say("around")
        for _ in range(3):  # the setup steps may repeat, and an answer in progress may hold the first one back
            self.assertEqual(self.install().returncode, 0, self.log)
            if self.until(lambda: gw.versions[-1:] == [NEW], 5):
                break
        self.assertEqual(gw.versions, [OLD, NEW], self.log)
        self.assertNotEqual(self.holder(), old)
        with self.assertRaises(ProcessLookupError):
            os.kill(old, 0)
        self.say("after")
        self.assertTrue(self.until(lambda: len(gw.sent) >= 3), gw.sent)
        time.sleep(3)
        self.assertEqual(sorted(gw.sent), ["after", "around", "before"], "each message once")
        self.assertEqual(gw.installed[-1], NEW)
        now = self.holder()
        self.assertEqual(self.install().returncode, 0, self.log)
        self.assertEqual(self.holder(), now, "a repeated setup restarts nothing")
        status = self.run_("ag2-sparrow-hatch", "keepalive", "status").stdout
        self.assertIn(f"running={NEW} installed={NEW}", status)

    def test_new_files_alone_are_running_after_the_next_scheduled_check(self):
        gw, old = self.old_running()
        self.put(self.new)
        health = json.loads(self.run_("ag2-sparrow-hatch", "keepalive", "health").stdout)
        self.assertEqual((health["condition"], health["reason"]), ("abnormal", "restart-pending"), health)
        self.assertIn("restarted=1 reason=restart-pending", self.keepawake(), self.log)
        self.assertTrue(self.until(lambda: gw.versions == [OLD, NEW]), gw.versions)
        now = self.holder()
        self.assertNotEqual(now, old)
        self.assertIn("restarted=0", self.keepawake())
        self.assertEqual(self.holder(), now)
        health = json.loads(self.run_("ag2-sparrow-hatch", "keepalive", "health").stdout)
        self.assertEqual(health["condition"], "healthy", health)

    def test_a_copy_from_a_wheel_file_updates_itself_to_the_next_release(self):
        gw = self.gateway(self.newer)
        self.put(self.new)
        self.assertEqual(self.install().returncode, 0, self.log)
        self.assertTrue(self.until(lambda: (self.state / "served-setup.json").exists()))
        self.assertIn(f"upgrade={NEWER}:started", self.keepawake(), self.log)
        self.assertTrue(self.until(lambda: gw.versions == [NEW, NEWER], 90), (gw.versions, self.log))

    def test_an_old_copy_from_a_wheel_file_stays_old_and_the_next_one_put_in_by_hand_does_not(self):
        gw, old = self.old_running(self.newer)
        self.assertTrue(self.until(lambda: (self.state / "served-setup.json").exists()))
        self.assertIn("upgrade=unsupported-install install=", self.keepawake())
        self.assertEqual((gw.versions, self.holder()), ([OLD], old))
        health = json.loads(self.run_("ag2-sparrow-hatch", "keepalive", "health").stdout)
        self.assertEqual(health["reason"], "unsupported-install", "this install's own decision counts")
        self.put(self.newer)
        self.assertEqual(self.install().returncode, 0, self.log)
        self.assertTrue(self.until(lambda: gw.versions == [OLD, NEWER]), gw.versions)
        health = json.loads(self.run_("ag2-sparrow-hatch", "keepalive", "health").stdout)
        self.assertEqual(health["reason"], None, "healthy at once, not after the next scheduled check")


    def test_a_reinstall_of_the_same_file_is_another_install(self):
        def decided():
            code = "import sys; from pathlib import Path; from ag2_sparrow.adapters.hatch import keepalive as k; " \
                   "print(k.last_upgrade_decision(Path(sys.argv[1])))"
            return self.run_("python", "-I", "-c", code, log).stdout.strip()
        self.put(self.new)
        name = self.run_("python", "-I", "-c", "from ag2_sparrow import installed_package as p; print(p.identity())").stdout.strip()
        self.assertRegex(name, r"^[0-9a-f]{16}$")
        log = self.home / "keepalive-probe.log"
        log.write_text(f"{keepalive._utc(time.time() + 3600)} keepawake listener=up restarted=0 upgrade=unsupported-install install={name}\n")
        self.assertEqual(decided(), "unsupported-install")
        r = self.run_("python", "-m", "pip", "install", "-q", "--force-reinstall", "--no-deps", self.new)
        self.assertEqual(r.returncode, 0, self.log)
        self.assertEqual(decided(), "None", "even one whose time is after the reinstall")


class Current(base.StandInSparrow):
    """The conditions of the one restart, with a stand-in Sparrow."""

    def setUp(self):
        super().setUp()
        from ag2_sparrow.adapters.hatch import running_version
        self.rv = running_version
        self.on_disk(NEW)
        want = keepalive.health_command(str(self.reply_stub))
        p = mock.patch.object(keepalive, "sparrow_env", return_value={"REMOTE_HEALTH_COMMAND": want})
        p.start()
        self.addCleanup(p.stop)
        self.old = self.old_sparrow()
        lock = self.state / "locks" / "gateway-bridge.lock"
        self.gen = keepalive.process_start(self.old.pid)
        lock.write_text(json.dumps({**json.loads(lock.read_text()), "proc_start": self.gen,
                                    "send_lock": keepalive.delivery_destination.SEND_LOCK_PROTOCOL}))
        self.status(OLD)
        self.cli("install", "--mxid", base.AGENT, "--no-service")

    def setUp_again(self):
        """A second old Sparrow for the next case, with nothing journalled."""
        (self.state / self.rv.JOURNAL).unlink(missing_ok=True)
        self.successor(OLD)
        self.old = self.next

    def on_disk(self, version, changed=None, identity=None):
        for attr, value in (("version", version), ("changed_at", changed), ("identity", identity)):
            p = mock.patch.object(self.rv.installed_package, attr, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def call(self, fn, *args):
        """Run `fn` as the installed command would: with this test's HOME, PATH and dirs."""
        env = {"HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}",
               "AGENT_CONNECT_STATE_DIR": str(self.state)}
        with mock.patch.dict(os.environ, env, clear=True):
            return fn(self.full(), *args)

    def status(self, version, **extra):
        body = {"connected": True, "ts": int(time.time()), "error": None, "pid": self.old.pid, "proc_start": self.gen}
        if version is not None:
            body["package_version"] = version
        (self.state / "gateway-status.json").write_text(json.dumps({**body, **extra}))

    def full(self):
        return {**self.cfg(), "RESULT_DIR": str(self.results), "TASK_DIR": str(self.tasks),
                "ACTIVITY_FILE": str(self.home / "active"), "AGENT_MXID": base.AGENT}

    def bring(self, now=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            return self.call(self.rv.bring_current, time.time() if now is None else now)

    def journal(self):
        return json.loads((self.state / self.rv.JOURNAL).read_text())

    def left_alone(self, done, why):
        self.assertIsNone(done[0], done)
        self.assertIn(why, done[1])
        self.assertIsNone(self.old.poll(), "nothing was signalled")

    def test_another_version_is_restarted_once_and_the_new_one_is_not(self):
        with mock.patch.object(self.rv, "_await_current", return_value=(True, "up")):
            done = self.bring()
        self.assertIs(done[0], True, done)
        self.assertEqual(self.old.wait(5), -signal.SIGTERM)
        self.assertEqual(self.journal()["restarted"], [NEW])

    def test_a_host_without_ps_or_a_readable_environment_restarts_too(self):
        """Neither is needed: the command line, the exact start and a process handle are."""
        self.status(None)
        self.on_disk(NEW, time.time() + 2)
        with mock.patch.object(keepalive.agent_identity, "start_time", return_value=None), \
                mock.patch.object(keepalive, "sparrow_env", return_value=None), \
                mock.patch.object(self.rv, "_await_current", return_value=(True, "it is up")):
            r = self.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.old.wait(5), -signal.SIGTERM)
        self.assertIn("started: ", r.stdout)
        self.assertNotIn("left running", r.stdout, "it was replaced")

    def test_an_unreadable_environment_is_noted_when_the_listener_is_really_left(self):
        self.status(NEW)
        with mock.patch.object(keepalive, "sparrow_env", return_value=None):
            r = self.install()
        self.assertIn("so it was left running as it is", r.stdout)
        self.assertIsNone(self.old.poll())

    def test_install_makes_the_folder_the_hook_reads_from_its_first_poll(self):
        self.tasks.rmdir()
        self.install("--no-start")
        self.assertTrue(self.tasks.is_dir())

    def test_a_second_restart_for_the_same_version_never_happens(self):
        (self.state / self.rv.JOURNAL).write_text(json.dumps({"restarted": [NEW], "version": NEW, "since": 1}))
        self.left_alone(self.bring(), "already restarted once")

    def test_an_unreadable_journal_restarts_nothing(self):
        (self.state / self.rv.JOURNAL).write_text("[1")
        self.left_alone(self.bring(), "cannot be read")

    def test_the_installed_version_is_left_running(self):
        self.status(NEW)
        self.assertIsNone(self.bring())
        self.assertIsNone(self.old.poll())

    def test_a_sparrow_that_states_no_version_is_judged_by_when_it_started(self):
        for changed, late in ((time.time() - 60, False), (time.time() + 2, True), (None, False)):
            with self.subTest(changed=changed):
                self.status(None)
                self.on_disk(NEW, changed)
                self.assertEqual(self.rv.behind(self.full()) is not None, late)

    def test_a_version_another_process_wrote_is_not_its_own(self):
        self.status(NEW, pid=self.old.pid + 1)
        self.on_disk(NEW, time.time() + 2)
        self.assertEqual(self.rv.behind(self.full())["running"], None)

    def test_a_source_tree_is_never_behind(self):
        self.on_disk(None)
        self.assertIsNone(self.bring())

    def test_a_pid_now_running_something_else_is_never_signalled(self):
        with mock.patch.object(keepalive, "process_start", return_value="linux:other"):
            self.assertIsNone(self.bring())
        real, reads = keepalive.process_start, []

        def start(pid):  # another process has the pid by the time the handle is held
            reads.append(pid)
            return real(pid) if len(reads) < 2 else "linux:other"
        with mock.patch.object(keepalive, "process_start", side_effect=start):
            self.left_alone(self.bring(), "not proven")
        self.assertEqual(self.journal()["restarted"], [], "nothing was signalled, so nothing is counted")

    def test_no_process_handle_restarts_nothing_and_says_how(self):
        with mock.patch.object(keepalive, "_pidfd_open", return_value=None):
            self.left_alone(self.bring(), f"kill -TERM {self.old.pid}")

    def test_an_answer_in_progress_holds_it_back_up_to_the_limit(self):
        queued = self.results / "task-1.txt"
        claim = self.results / ".outbox" / ".claims" / "x.claim"
        for name, make, undo in (
                ("queued", lambda: queued.write_text("hi"), queued.unlink),
                ("being sent", lambda: (claim.parent.mkdir(parents=True), claim.write_text("{}")), claim.unlink)):
            with self.subTest(name):
                make()
                self.left_alone(self.bring(), "so the restart waits")
                undo()
        self.add_task("task-2", "$q")
        (self.home / "active").touch()
        self.left_alone(self.bring(), "a worker is on an open task")
        queued.write_text("hi")
        since = self.journal()["since"]
        self.left_alone(self.bring(since + self.rv.DEFER_S - 1), "so the restart waits")
        with mock.patch.object(self.rv, "_await_current", return_value=(True, "up")):
            self.assertIs(self.bring(since + self.rv.DEFER_S)[0], True)

    def test_nothing_is_stopped_when_nothing_could_be_started(self):
        with mock.patch.object(hatch_cli, "_find_console_script", return_value=""):
            self.left_alone(self.bring(), "is not found")

    def test_a_results_folder_that_cannot_be_read_holds_it_back_and_a_missing_one_does_not(self):
        with mock.patch.object(Path, "iterdir", side_effect=PermissionError):
            self.left_alone(self.bring(), "cannot be read, so whether an answer waits is unknown")
        with mock.patch.object(Path, "iterdir", side_effect=FileNotFoundError):
            self.assertIsNone(self.rv.answer_in_progress(self.full(), time.time()))

    def test_an_idle_open_task_does_not_hold_it_back(self):
        self.add_task("task-2", "$q")
        self.assertIsNone(self.rv.answer_in_progress(self.full(), time.time()))

    def test_an_unsettled_upgrade_restarts_nothing(self):
        with mock.patch.object(self_upgrade, "recovery_blocked", return_value="held"):
            self.left_alone(self.bring(), "held")

    def test_a_service_that_is_not_ours_is_left_to_its_owner(self):
        for owner in ("other", keepalive.UNIT_UNREACHABLE):
            with self.subTest(owner), mock.patch.object(keepalive, "_unit_owner", return_value=owner):
                self.left_alone(self.bring(), "restart that service")

    def unit(self, *states):
        """Our service, reading `states` ((ActiveState, MainPID)) in turn, the last one from then on."""
        left, calls = list(states), []

        def props():
            state, pid = left.pop(0) if len(left) > 1 else left[0]
            return {"ActiveState": state, "MainPID": pid, "ExecMainStartTimestampMonotonic": 1}

        def systemctl(args, unit=None, locate=False):
            calls.append(" ".join(args))
            return subprocess.CompletedProcess(args, 0, "", "")
        for obj, attr, fn in ((keepalive, "_unit_owner", lambda: "ours"), (hatch_cli, "_unit_props", props),
                              (hatch_cli, "_systemctl", systemctl)):
            p = mock.patch.object(obj, attr, fn)
            p.start()
            self.addCleanup(p.stop)
        return calls

    def successor(self, version, inside=True):
        """Another Sparrow takes the lock, stating `version`; its pid."""
        first, self.old = self.old, self.old_sparrow()
        lock, gen = self.state / "locks" / "gateway-bridge.lock", keepalive.process_start(self.old.pid)
        lock.write_text(json.dumps({**json.loads(lock.read_text()), "proc_start": gen,
                                    "send_lock": keepalive.delivery_destination.SEND_LOCK_PROTOCOL}))
        self.gen = gen
        self.status(version, start=keepalive.agent_identity.start_time(self.old.pid), written_at=time.time() + 1)
        self.next, self.old = self.old, first
        return self.next.pid

    def test_our_service_ends_its_old_sparrow_and_is_only_started_never_restarted(self):
        calls = self.unit(("active", self.old.pid), ("inactive", 0))
        with mock.patch.object(self.rv, "_await_current", return_value=(True, "up")):
            self.assertIs(self.bring()[0], True)
        self.assertEqual(self.old.wait(5), -signal.SIGTERM)
        self.assertEqual(calls, ["--user start"])

    def test_a_listener_that_took_over_between_the_checks_is_never_stopped(self):
        """The holder changes after it was judged and before the signal, inside our service and outside it."""
        for name, inside in (("with no service", None), ("inside the service", True), ("outside the service", False)):
            with self.subTest(name):
                self.setUp_again()
                calls = [] if inside is None else self.unit(("active", self.old.pid if inside else 4321))
                real = keepalive._pidfd_open

                def opened(pid):
                    handle = real(pid)
                    self.successor(NEW)  # it takes the lock while the handle on the old one is opened
                    return handle
                with mock.patch.object(keepalive, "_pidfd_open", side_effect=opened):
                    done = self.bring()
                self.assertIsNone(done[0], done)
                self.assertIn("no longer the outdated Sparrow", done[1])
                self.assertEqual((self.old.poll(), self.next.poll()), (None, None), "neither was signalled")
                self.assertEqual(self.journal()["restarted"], [], "nothing was stopped, so nothing is counted")
                self.assertFalse([c for c in calls if "restart" in c or "start" in c], calls)

    def test_one_that_comes_up_while_the_old_one_stops_is_left_running(self):
        """The service, or a hand, starts the new one before our start: it is judged, never restarted."""
        for name, states in (("inside the service", lambda new: ("active", new)), ("outside the service", lambda new: ("inactive", 0))):
            with self.subTest(name):
                self.setUp_again()
                real, seen = keepalive._stop, []

                def stop(pid, handle=None):
                    ok = real(pid, handle)
                    seen.append(self.successor(NEW))
                    state["now"] = states(seen[0])
                    return ok
                state, calls = {"now": ("active", self.old.pid)}, self.unit(("active", self.old.pid))
                with mock.patch.object(hatch_cli, "_unit_props", side_effect=lambda: {
                        "ActiveState": state["now"][0], "MainPID": state["now"][1], "ExecMainStartTimestampMonotonic": 1}), \
                        mock.patch.object(keepalive, "_stop", side_effect=stop):
                    done = self.bring()
                self.assertIs(done[0], True, done)
                self.assertIsNone(self.next.poll(), "the new one was not stopped")
                self.assertEqual(calls, [], "nothing was started or restarted beside it")

    MANAGERS = {"no unit": (None, None), "ours, down": ("ours", ("inactive", 0)), "ours, running": ("ours", ("active", 222)),
                "a hand-made unit": ("other", ("active", 333)), "unreachable": (keepalive.UNIT_UNREACHABLE, None)}

    @contextlib.contextmanager
    def managed(self, before, after, at):
        """The manager is `before`, and `after` once keepalive's `at` ran; everything done to it, or started."""
        now, done, real = [before], [], getattr(keepalive, at)

        def props():
            state = self.MANAGERS[now[0]][1]
            return state and {"ActiveState": state[0], "MainPID": state[1], "ExecMainStartTimestampMonotonic": 1}

        def systemctl(args, unit=None, locate=False):
            done.append(" ".join(args))
            return subprocess.CompletedProcess(args, 0, "", "")

        def spawn(_cfg):
            done.append("spawn")
            return True, "spawned"

        def then(*args):
            result = real(*args)
            now[0] = after
            return result
        with mock.patch.object(keepalive, "_unit_owner", lambda: self.MANAGERS[now[0]][0]), \
                mock.patch.object(hatch_cli, "_unit_props", props), mock.patch.object(hatch_cli, "_systemctl", systemctl), \
                mock.patch.object(keepalive, "_spawn_sparrow", spawn), mock.patch.object(keepalive, at, then), \
                mock.patch.object(self.rv, "_await_current", return_value=(True, "judged")):
            yield done

    def test_nothing_running_is_ever_restarted_whoever_manages_it_before_and_after_the_stop(self):
        """Every manager before the stop by every manager after it. A start is all that may follow."""
        started = {("no unit", "no unit"): ["spawn"], ("ours, down", "ours, down"): ["--user start"],
                   ("ours, running", "ours, down"): ["--user start"]}
        for before, after in itertools.product(self.MANAGERS, self.MANAGERS):
            with self.subTest(before=before, after=after):
                self.setUp_again()
                with self.managed(before, after, "_stop") as done:
                    result = self.bring()
                if self.MANAGERS[before][0] in ("other", keepalive.UNIT_UNREACHABLE):
                    self.left_alone(result, "restart that service")
                    self.assertEqual(done, [])
                    continue
                self.assertEqual(self.old.wait(5), -signal.SIGTERM)
                self.assertEqual(done, started.get((before, after), []))
                self.assertIs(result[0], True, "whichever one came up is judged")

    def test_a_manager_that_changes_before_the_signal_leaves_the_old_one_running(self):
        for before, after in itertools.product(("no unit", "ours, down", "ours, running"), self.MANAGERS):
            if self.MANAGERS[after][0] == self.MANAGERS[before][0]:
                continue
            with self.subTest(before=before, after=after):
                self.setUp_again()
                with self.managed(before, after, "_pidfd_open") as done:
                    self.left_alone(self.bring(), "who manages Sparrow changed")
                self.assertEqual((done, self.journal()["restarted"]), ([], []), "no try is used up")

    def test_an_answer_that_begins_between_the_checks_holds_the_restart_back(self):
        real = keepalive._pidfd_open

        def opened(pid):
            (self.results / "task-1.txt").write_text("hi")
            return real(pid)
        with mock.patch.object(keepalive, "_pidfd_open", side_effect=opened):
            self.left_alone(self.bring(), "so the restart waits")
        self.assertEqual(self.journal()["restarted"], [])

    def test_a_successor_that_runs_another_copy_is_no_success(self):
        real = keepalive._stop

        def stop(pid, handle=None):
            ok = real(pid, handle)
            self.successor(OLD)
            return ok
        self.unit(("active", self.old.pid), ("inactive", 0))
        with mock.patch.object(keepalive, "_stop", side_effect=stop), mock.patch.object(keepalive, "START_WAIT_S", 0.5), \
                mock.patch.object(self.rv, "UNIT_RESTART_S", 0, create=True):
            done = self.bring()
        self.assertIs(done[0], False, done)
        self.assertIn(f"runs {OLD}, not {NEW}", done[1])

    def test_a_restart_that_fails_is_reported_and_not_repeated(self):
        with mock.patch.object(keepalive, "_spawn_sparrow", return_value=(False, "no console script")), mock.patch.object(keepalive, "START_WAIT_S", 0.2):
            done = self.bring()
        self.assertIs(done[0], False)
        self.assertIn("was stopped", done[1])
        self.assertEqual(self.journal()["restarted"], [NEW])

    def test_install_says_a_restart_that_waits_and_leaves_the_old_one_connected(self):
        (self.results / "task-1.txt").write_text("hi")
        r = self.install("--result-dir", str(self.results))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("NOTE sparrow: restart pending: ", r.stdout)
        self.assertIsNone(self.old.poll())

    def test_install_and_the_scheduled_check_each_report_the_restart(self):
        with mock.patch.object(self.rv, "bring_current", return_value=(True, "it is up")):
            r = self.install()
            self.assertEqual((r.returncode, "started: it is up" in r.stdout), (0, True), r.stdout + r.stderr)
            r = self.cli("keepalive", "keepawake")
            self.assertIn("restarted: it is up", r.stdout)
            self.assertIn("restarted=1 reason=restart-pending", r.stdout)
        with mock.patch.object(self.rv, "bring_current", return_value=(False, "it did not start")):
            r = self.install()
            self.assertEqual((r.returncode, "error: Sparrow was not replaced: it did not start" in r.stderr), (1, True))
            self.assertEqual(self.cli("keepalive", "keepawake").returncode, 1)

    def test_a_service_whose_state_cannot_be_read_is_left_alone(self):
        with mock.patch.object(keepalive, "_unit_owner", return_value="ours"), \
                mock.patch.object(hatch_cli, "_unit_props", return_value=None):
            self.left_alone(self.bring(), "well-formed state")

    def test_one_that_does_not_exit_is_reported(self):
        with mock.patch.object(keepalive, "stop_proven", return_value=(False, None)):
            self.assertIn("did not stop", self.bring()[1])

    def row(self):
        log = self.home / "keepalive-probe.log"
        with mock.patch.object(keepalive, "hook_last_run", return_value=None):
            return self.call(keepalive.health_row, log)

    def line(self, decision, at=None, install=None):
        (self.home / "keepalive-probe.log").write_text(
            f"{keepalive._utc(at or time.time())} keepawake listener=up restarted=0 upgrade={decision}"
            + (f" install={install}" if install else "") + "\n")

    def test_health_names_each_way_the_version_is_not_right(self):
        self.status(NEW)
        self.line("current")
        self.assertEqual(self.row()["condition"], "healthy")
        self.line("unsupported-install")
        self.assertEqual((self.row()["condition"], self.row()["reason"]), ("abnormal", "unsupported-install"))
        for outcome, reason in (("stop-failed", "upgrade-failed"), ("no-download", "upgrade-failed"), ("started", None)):
            with self.subTest(outcome):
                self.line(f"{NEWER}:attempted")
                tried = {"at": time.time(), "from": NEW, "outcome": outcome, **({"phase": outcome} if reason else {})}
                self_upgrade.save_state(self.state, {"attempted": {NEWER: tried}})
                self.assertEqual(self.row()["reason"], reason)
        self.line("current")
        self.status(OLD)
        self.assertEqual((self.row()["condition"], self.row()["reason"]), ("abnormal", "restart-pending"))
        self.assertEqual(self.row(), self.row(), "a waiting restart does not change the row at every read")
        for reason in ("restart-pending", "unsupported-install"):
            self.assertIn(reason, keepalive.REASON_HINTS)

    def test_a_decision_the_version_before_wrote_about_itself_is_not_this_ones(self):
        self.status(NEW)
        for decision, reason in (("unsupported-install", "unsupported-install"), (f"{NEWER}:attempted", "upgrade-failed")):
            tried = {"at": time.time(), "from": NEW, "outcome": "stop-failed", "phase": "stop-failed"}
            self_upgrade.save_state(self.state, {"attempted": {NEWER: tried}})
            self.line(decision)
            for changed, want in ((time.time() - 60, reason), (time.time() + 60, None)):
                with self.subTest(decision, changed=changed):
                    self.on_disk(NEW, changed)
                    self.assertEqual(self.row()["reason"], want)

    def test_a_named_decision_counts_for_exactly_the_install_it_looked_at(self):
        self.status(NEW)
        now = time.time()
        # Whatever the times say, the same second included.
        for changed in (None, now - 60, now, now + 60):
            for here, want in (("aaaa", "unsupported-install"), ("bbbb", None), (None, None)):
                with self.subTest(changed=changed, here=here):
                    self.on_disk(NEW, changed, here)
                    self.line("unsupported-install", now, "aaaa")
                    self.assertEqual(self.row()["reason"], want)
                    self.assertEqual(self.row()["condition"], "abnormal" if want else "healthy")

    def test_an_unnamed_decision_counts_only_from_a_later_second(self):
        """A line 0.12.23 wrote: no false alarm about the version it replaced, and no real one hidden."""
        self.status(NEW)
        at = int(time.time()) - 100
        for changed, want in ((at - 60, "unsupported-install"), (at - 0.01, "unsupported-install"),
                              (at, None), (at + 0.9, None), (at + 60, None), (None, "unsupported-install")):
            with self.subTest(changed=changed and changed - at):
                self.on_disk(NEW, changed, "aaaa")
                self.line("unsupported-install", at)
                self.assertEqual(self.row()["reason"], want)
        # Its successor's first own line settles it either way.
        self.on_disk(NEW, at + 0.9, "aaaa")
        self.line("unsupported-install", at, "aaaa")
        self.assertEqual(self.row()["reason"], "unsupported-install")

    def awake(self, **settled):
        """A keepawake run while an installer puts other files in place: the line it leaves."""
        names = iter(("before", "after", "later"))
        with mock.patch.object(self.rv.installed_package, "identity", side_effect=lambda: next(names)), \
                mock.patch.object(keepalive, "_settle_upgrade", return_value=(settled.get("by"), None)), \
                mock.patch.object(keepalive, "_keep_listener", return_value=("up", 0, 0, None)), \
                mock.patch.object(keepalive, "_served_setup", return_value=settled.get("said", "unsupported-install")):
            self.call(lambda cfg: keepalive.keepawake(cfg, self.home / "log"))
        return (self.home / "log").read_text().splitlines()[-1]

    def test_a_run_names_the_install_it_found_unless_it_put_one_back_itself(self):
        self.assertTrue(self.awake().endswith(" upgrade=unsupported-install install=before"))
        self.assertTrue(self.awake(by="1.0:rolled-back").endswith(" install=after"))
        self.assertTrue(self.awake(said=None).endswith(" restarted=0"), "no decision, no name")

    def test_an_older_version_still_reads_the_new_line(self):
        """After a rollback 0.12.23 reads these lines: it takes the words it knows from anywhere after `keepawake`."""
        with mock.patch.object(keepalive, "_utc", return_value="2026-12-24T21:00:00Z"):
            line = self.awake()
        self.assertEqual(line, "2026-12-24T21:00:00Z keepawake listener=up restarted=0 upgrade=unsupported-install install=before")
        words = line.split()        # its _last_line, then its last_upgrade_decision
        self.assertEqual(words[1], "keepawake")
        self.assertIsNotNone(keepalive._parse_utc(words[0]))
        self.assertEqual([w[len("upgrade="):] for w in words[2:] if w.startswith("upgrade=")], ["unsupported-install"])

    def test_the_status_line_names_both_versions(self):
        self.assertIn(f"running={OLD} installed={NEW}", self.call(keepalive.status_line)[0])


class OnDisk(unittest.TestCase):
    """installed_package reads the install these files belong to, and nothing else's."""

    def setUp(self):
        from ag2_sparrow import installed_package
        self.mod, self.site = installed_package, Path(tempfile.mkdtemp())
        self.addCleanup(base.shutil.rmtree, self.site)
        with zipfile.ZipFile(wheel(self.site, NEW)) as z:
            z.extractall(self.site)
        self.info = self.site / f"ag2_sparrow-{NEW}.dist-info"

    def read(self, own=True):
        here = self.site if own else PKG.parent
        dist = importlib.metadata.PathDistribution(self.info)
        with mock.patch.object(self.mod.importlib.metadata, "distribution", return_value=dist), \
                mock.patch.object(self.mod, "__file__", str(here / "ag2_sparrow/installed_package.py")):
            self.found = self.mod.identity()
            return self.mod.version(), self.mod.changed_at()

    def test_its_version_and_when_it_was_put_in_place(self):
        for at in (self.info / "RECORD", self.info):
            os.utime(at, (1000, 1000))
        self.assertEqual(self.read(), (NEW, 1000))
        os.utime(self.info, (2000, 2000))
        self.assertEqual(self.read(), (NEW, 2000))

    def test_its_identity_is_kept_while_nothing_is_installed_and_changes_with_any_install(self):
        record, second = self.info / "RECORD", 10**9
        at = 1_800_000_000 * second

        def name(record_ns=at, folder_ns=at):
            os.utime(record, ns=(at, record_ns))
            os.utime(self.info, ns=(at, folder_ns))
            self.read()
            return self.found
        first = name()
        self.assertRegex(first, r"^[0-9a-f]{16}$")
        self.assertEqual(name(), first)
        self.assertNotEqual(name(at + second // 100), first, "the same files again, within the same second")
        self.assertNotEqual(name(at, at + second // 100), first, "or with the record's time kept")
        record.write_text(record.read_text() + "ag2_sparrow-0.dist-info/direct_url.json,,\n")
        self.assertNotEqual(name(), first, "other files at the same times")

    def test_another_copys_install_record_is_not_this_ones(self):
        self.assertEqual(self.read(own=False), (None, None))
        self.assertIsNone(self.found)

    def test_no_record_and_a_record_that_goes_away_are_unknown(self):
        with mock.patch.object(self.mod, "_record", return_value=(NEW, self.site / "gone/RECORD")):
            self.assertIsNone(self.mod.changed_at())
            self.assertIsNone(self.mod.identity())
        with mock.patch.object(self.mod.importlib.metadata, "distribution",
                               side_effect=importlib.metadata.PackageNotFoundError):
            self.assertIsNone(self.mod.version())

    def test_the_heartbeat_names_the_installed_version_only_when_there_is_one(self):
        from ag2_sparrow import remote_gateway_bridge as gw
        for installed in (NEW, None):
            sent = []
            with mock.patch.object(gw.installed_package, "version", return_value=installed), \
                    mock.patch.object(gw, "_send_heartbeat", side_effect=lambda p, b: (sent.append(p), ({}, p))[1]), \
                    mock.patch.object(gw, "_STATE", self.site), mock.patch.object(gw, "_heartbeat_retry_at", 0):
                gw._post_heartbeat(set(), force=True)
            self.assertEqual(sent[0].get("installed_version"), installed)
            self.assertEqual(sent[0]["package_version"], __version__)


class BrokenSetupReply(unittest.TestCase):
    """What a client can tell about a reply that did not arrive whole: it adds no size limit of its own."""

    def fetch(self, raw: bytes):
        import socket
        from ag2_sparrow import remote_gateway_bridge as gw
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def serve():
            conn, _ = server.accept()
            conn.recv(65536)
            conn.sendall(raw)
            conn.close()
        threading.Thread(target=serve, daemon=True).start()
        with mock.patch.object(gw, "URL", f"http://127.0.0.1:{server.getsockname()[1]}"), mock.patch.object(gw, "TOKEN", "t"):
            said = []
            folder = Path(tempfile.mkdtemp())
            self.addCleanup(base.shutil.rmtree, folder)
            with mock.patch.object(gw, "_SETUP_REFRESHER", None), mock.patch.object(gw, "_STATE", folder), \
                    mock.patch.object(gw, "_log", said.append), mock.patch.object(gw, "_reenroll_identity", return_value=""):
                gw._refresh_served_setup({"setup_revision": "rev-1"})
            return (folder / "served-setup.json").exists(), said[-1]

    def test_the_log_tells_a_reply_changed_on_the_way_from_one_that_stopped(self):
        whole = json.dumps({"schema_version": 1, "runtime_text": "x" * 60000}).encode()
        head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        for name, raw, words in (
                ("cut and re-announced", head + b"Content-Length: 4000\r\n\r\n" + whole[:4000],
                 "broken reply: 4000 bytes received, Content-Length 4000, chunked no"),
                ("cut, no length", head + b"Connection: close\r\n\r\n" + whole[:4000],
                 "broken reply: 4000 bytes received, Content-Length none, chunked no"),
                ("the connection dropped", head + f"Content-Length: {len(whole)}\r\n\r\n".encode() + whole[:4000],
                 "IncompleteRead")):
            with self.subTest(name):
                got, said = self.fetch(raw)
                self.assertFalse(got)
                self.assertIn(words, said)
                self.assertNotIn("x" * 9, said, "nine: a temp folder's random name has eight characters")

    def test_a_large_whole_reply_is_read_whole(self):
        body = json.dumps({"schema_version": 1, "revision": "rev-1", "kind": "acp", "vendor": "muse", "steps": "x" * 200000}).encode()
        got, _said = self.fetch(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        self.assertTrue(got, _said)


if __name__ == "__main__":
    self_version = __version__  # the tree's own version is never the stand-in ones
    assert self_version not in (OLD, NEW, NEWER)
    unittest.main()
