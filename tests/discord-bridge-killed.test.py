#!/usr/bin/env python3
"""A Discord bridge that is killed at any step of one message: never two copies, never a message nobody hears of.

The real bridge and the real discord.py, against a stand-in for Discord on this computer, with a made-up login. One
process loads the bridge behind a fence and forks a child for each run. The child is killed before or after every step
that changes a file, or by the stand-in while its request is open. Then the bridge starts twice more.

The fence ends the process (exit 97) at a connection to anything but the stand-in, at a lock or a written file outside
the test's own folder, and at the entry that would log in to the gateway. The loops run alone; that entry is never called.
No other program can be started from it.

Run: python3 tests/discord-bridge-killed.test.py     (skipped without discord.py, or where a process cannot fork)
"""
from _helpers.hermetic_env import isolated_child_env, isolate_os_environ

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import atexit
import importlib.util
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BREACH, OWNER, CHANNEL = 97, "4242", "123456789012345678"
WORDS = "The brief"
os.environ["CLAUDE_CONFIG_DIR"] = tempfile.mkdtemp(prefix="discord-killed-")
atexit.register(shutil.rmtree, os.environ["CLAUDE_CONFIG_DIR"], ignore_errors=True)
_cfg = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "channels" / "discord"
_cfg.mkdir(parents=True, exist_ok=True)
(_cfg / "access.json").write_text(json.dumps({"allowFrom": [OWNER]}))


class StandIn:
    """What the bridge asks of Discord. `kill`: (pid, "asked" | "taken"), ends that process when a message is posted,
    before or after it is in the chat, and before any answer. `reply`: a status, or "cut", for the first message that is
    posted: it is taken, and answered so; 429 is a no, so then it is not taken."""

    def __init__(self):
        self.chat, self.kill, self.reply = [], None, None
        me = self
        user = lambda uid, bot: {"id": uid, "username": "u" + uid, "discriminator": "0", "avatar": None, "bot": bot}  # noqa: E731
        dm = {"id": CHANNEL, "type": 1, "last_message_id": None, "recipients": [user(OWNER, False)]}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self, body, status=200):
                raw = json.dumps(body).encode()
                self.send_response(status)
                if status == 429:
                    self.send_header("Via", "1.1 google")
                    self.send_header("X-Ratelimit-Remaining", "0")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                sent = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                path = self.path.removeprefix("/api/v10")
                if path == "/control":
                    if "kill" in sent:
                        me.kill = sent["kill"]
                    if "reply" in sent:
                        me.reply = sent["reply"]
                    if sent.get("reset"):
                        me.chat, me.kill, me.reply = [], None, None
                    return self.answer(me.chat)
                if path.endswith("/messages"):
                    kill = me.kill
                    if kill and kill[1] == "asked":
                        return os.kill(kill[0], signal.SIGKILL)
                    how, me.reply = me.reply, None
                    if how == 429:
                        return self.answer({"message": "slow down", "retry_after": 0.05, "global": False}, 429)
                    me.chat.append(sent["content"])
                    if how == "cut":
                        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                        self.close_connection = True
                        return self.connection.close()
                    if how:
                        return self.answer({"message": "x"}, how)
                    if kill:
                        return os.kill(kill[0], signal.SIGKILL)
                    return self.answer({"id": str(9000 + len(me.chat)), "type": 0, "content": sent["content"], "channel_id": CHANNEL,
                                        "author": user("1", True), "attachments": [], "embeds": [], "mentions": [], "mention_roles": [],
                                        "pinned": False, "mention_everyone": False, "tts": False, "edited_timestamp": None,
                                        "timestamp": "2026-12-25T00:00:00.000000+00:00"})
                return self.answer(dm)

            def do_GET(self):
                path = self.path.removeprefix("/api/v10").split("?")[0]
                if path.startswith("/oauth2/applications"):
                    return self.answer({"id": "1", "name": "stand-in", "description": "", "icon": None, "bot_public": False,
                                        "bot_require_code_grant": False, "owner": user(OWNER, False), "verify_key": "0", "flags": 0})
                if path.startswith("/channels/"):
                    return self.answer(dm)
                uid = path.rsplit("/", 1)[-1]
                return self.answer(user("1", True) if uid == "@me" else user(uid, False))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def fence(root: Path, port: int) -> None:
    """Nothing leaves this computer, and nothing outside `root` is written or locked."""
    import builtins
    import fcntl
    import io
    import socket

    def breach(what):
        os.write(2, f"BREACH: {what}\n".encode())
        os._exit(BREACH)

    def no_child(*a, **k):
        raise FileNotFoundError("the test starts no other program")

    def inside(path):
        return isinstance(path, int) or str(os.path.realpath(os.fsdecode(path))).startswith(f"{root}/") or str(path) == os.devnull
    connect, os_open, io_open, flock = socket.socket.connect, os.open, io.open, fcntl.flock

    def connects(self, address):
        if self.family != socket.AF_UNIX and tuple(address[:2]) != ("127.0.0.1", port):
            breach(f"connect {address}")
        return connect(self, address)

    def opens(path, flags, *a, **k):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT) and k.get("dir_fd") is None and not inside(path):
            breach(f"write {path}")
        return os_open(path, flags, *a, **k)

    def file_opens(path, mode="r", *a, **k):
        if set(mode) & set("wax+") and not inside(path):
            breach(f"write {path}")
        return io_open(path, mode, *a, **k)

    def locks(fd, how):
        number = fd if isinstance(fd, int) else fd.fileno()
        where = fcntl.fcntl(number, 50, b"\0" * 1024).rstrip(b"\0") if sys.platform == "darwin" else os.readlink(f"/proc/self/fd/{number}")
        if not inside(where):
            breach(f"lock {where}")
        return flock(fd, how)
    socket.socket.connect = socket.socket.connect_ex = connects
    os.open, io.open, builtins.open, fcntl.flock = opens, file_opens, file_opens, locks
    subprocess.Popen = no_child


def driver(root: Path, port: int) -> None:
    import asyncio
    import builtins
    import http.client
    import io
    import time
    sys.path[:0] = [str(REPO / "src"), str(REPO / "packages" / "ag2-sparrow")]
    os.environ.update(HOME=str(root / "home"), SUTANDO_WORKSPACE=str(root / "ws"), SUTANDO_TEST_MODE="1",
                      SUTANDO_DM_OWNER_ID=OWNER, DISCORD_BOT_TOKEN="made-up-login", TMPDIR=str(root), no_proxy="*")
    tempfile.tempdir = str(root)
    fence(root, port)
    import discord
    spec = importlib.util.spec_from_file_location("discord_bridge_killed", REPO / "src" / "discord-bridge.py")
    db = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = db
    spec.loader.exec_module(db)
    import channels.discord.client as rest
    discord.http.Route.BASE = rest.API = f"http://127.0.0.1:{port}/api/v10"
    db._run_bridge = db._run_gateway = db._single_instance_acquire = lambda *a: os._exit(BREACH)
    clock = time.time

    def control(**said):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("POST", "/api/v10/control", json.dumps(said))
        return json.loads(c.getresponse().read())

    def bridge(ws: Path, kind: str, step: int, late: float) -> None:
        """One life of the bridge: its start, then a few passes; ends itself before (even) or after (odd) `step`."""
        os.setsid()
        out = os.open(str(ws / "log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        os.dup2(out, 1), os.dup2(out, 2)
        results, tasks, state = ws / "results", ws / "tasks", ws / "state"
        db.REPO, db.RESULTS_DIR, db.TASKS_DIR, db.STATE_DIR = ws, results, tasks, state
        db.ARCHIVE_RESULTS_DIR, db.ARCHIVE_TASKS_DIR = results / "archive", tasks / "archive"
        db.PENDING_REPLIES_FILE = state / "discord-pending-replies.json"
        db._recovered_replies = db.load_pending_replies_from_disk()
        time.time = lambda: clock() + late
        steps = [0]

        def stepped(real, writes=lambda *a, **k: True):
            def call(*a, **k):
                if not writes(*a, **k):
                    return real(*a, **k)
                steps[0] += 1
                mine = steps[0]
                if step == 2 * mine:
                    os.kill(os.getpid(), signal.SIGKILL)
                got = real(*a, **k)
                if step == 2 * mine + 1:
                    os.kill(os.getpid(), signal.SIGKILL)
                return got
            return call
        written = lambda path, mode="r", *a, **k: bool(set(mode) & set("wax+"))  # noqa: E731
        for name in ("link", "unlink", "rename", "replace"):
            setattr(os, name, stepped(getattr(os, name)))
        io.open = builtins.open = stepped(io.open, written)
        os.open = stepped(os.open, lambda path, flags, *a, **k: bool(flags & os.O_CREAT))

        async def life():
            passes = [0]
            real = asyncio.sleep

            async def sleep(_s):
                passes[0] += 1
                if passes[0] > 4:
                    raise KeyboardInterrupt
                await real(0)
            await db.client.login("made-up-login")
            db._recover_orphan_sending_files()
            db.asyncio.sleep = sleep
            await (db.poll_proactive() if kind == "own" else db.poll_results())
        try:
            asyncio.run(life())
        except KeyboardInterrupt:
            pass
        (ws / "steps").write_text(str(steps[0]))
        os._exit(0)

    def live(ws, kind, step=0, when=None, late=0.0):
        pid = os.fork()
        if pid == 0:
            try:
                if when:
                    control(kill=[os.getpid(), when])
                bridge(ws, kind, step, late)
            finally:
                os._exit(3)
        _, status = os.waitpid(pid, 0)
        code = os.waitstatus_to_exitcode(status)
        if code not in (0, -signal.SIGKILL):
            print(json.dumps({"broken": code, "log": (ws / "log").read_text()[-3000:]}), flush=True)
            os._exit(1)
        return code

    def told(ws):
        return sum("couldn't confirm" in p.read_text() for p in (ws / "results").rglob("*") if p.is_file())

    def one(kind, name, step=0, when=None, reply=None):
        control(reset=True)
        control(reply=reply)
        ws = root / f"{kind}-{name}"
        for d in ("results/archive", "tasks/archive", "state"):
            (ws / d).mkdir(parents=True)
        if kind == "own":
            (ws / "results" / "proactive-brief.to-discord.txt").write_text(WORDS)
        else:
            (ws / "tasks" / "task-1.txt").write_text(f"id: task-1\nsource: discord\nchannel_id: {CHANNEL}\naccess_tier: owner\ntask: hi\n")
            (ws / "results" / "task-1.txt").write_text(WORDS)
        first = live(ws, kind, step, when)
        control(kill=None)
        for late in (0.0, 0.0):
            live(ws, kind, late=late)
        early = control()
        live(ws, kind, late=400.0)      # a claim that was torn by the kill is taken back after five minutes
        if kind == "answer":
            live(ws, "own", late=400.0)     # the line about an answer is one of the bridge's own messages
        chat = control()
        left = sorted(p.name for p in (ws / "results").iterdir() if p.is_file())
        kept = sum(p.read_text() == WORDS for p in (ws / "results").rglob("*") if p.is_file())
        print(json.dumps({"kind": kind, "name": name, "killed": first != 0, "early": early.count(WORDS), "copies": chat.count(WORDS),
                          "lines": sum("couldn't confirm" in w for w in chat), "told": told(ws), "kept": kept, "left": left,
                          "steps": int((ws / "steps").read_text())}), flush=True)
        return first

    for kind in ("own", "answer"):
        one(kind, "whole")
        for when in ("asked", "taken"):
            one(kind, when, when=when)
        for reply in (429, 500, 502, 503, "cut"):
            one(kind, f"reply {reply}", reply=reply)
        step = 2
        while one(kind, f"step{step}", step) != 0:
            step += 1
    os._exit(0)


@unittest.skipUnless(importlib.util.find_spec("discord") and hasattr(os, "fork"), "needs discord.py and fork")
class Killed(unittest.TestCase):
    def test_a_bridge_killed_at_any_step_leaves_one_copy_or_one_line(self):
        discord = StandIn()
        self.addCleanup(discord.server.shutdown)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            (root / "home").mkdir()
            (root / "ws" / "state").mkdir(parents=True)
            env = isolated_child_env(PYTHONDONTWRITEBYTECODE="1", OBJC_DISABLE_INITIALIZE_FORK_SAFETY="YES",
                                     PYTHONPATH=os.pathsep.join(p for p in sys.path if p))
            done = subprocess.run([sys.executable, "-W", "ignore", __file__, "--driver", str(root), str(discord.port)], env=env,
                                  capture_output=True, text=True, timeout=900)
            runs = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
        self.assertEqual((done.returncode, [r for r in runs if "broken" in r]), (0, []), done.stderr[-3000:])
        for kind in ("own", "answer"):
            mine = {r["name"]: r for r in runs if r["kind"] == kind}
            self.assertGreater(len(mine), 12, "each step was a run")
            self.assertFalse(mine["whole"]["killed"])
            for name, r in mine.items():
                with self.subTest(kind=kind, killed_at=name):
                    self.assertLessEqual(r["copies"], 1, r)
                    self.assertEqual(r["lines"] <= 1 and r["left"] == [], True, r)
                    self.assertTrue(r["copies"] == 1 or (r["lines"] == 1 and r["kept"] >= 1), r)
            self.assertEqual([(mine[w]["copies"], mine[w]["lines"], mine[w]["killed"]) for w in ("asked", "taken")], [(0, 1, True), (1, 1, True)])
            for reply in (500, 502, 503, "cut"):        # taken, and answered badly: discord.py alone would post it up to five times
                self.assertEqual((mine[f"reply {reply}"]["copies"], mine[f"reply {reply}"]["lines"]), (1, 1), mine[f"reply {reply}"])
            self.assertEqual((mine["reply 429"]["copies"], mine["reply 429"]["lines"]), (1, 0), "a plain no may be followed by another try")
        print(f"\n  {len(runs)} runs, each killed once and started again")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--driver"]:
        driver(Path(sys.argv[2]), int(sys.argv[3]))
    unittest.main()
