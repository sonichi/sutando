#!/usr/bin/env python3
"""`connect --device`: the owner approves a new token in a browser and it goes straight to the agent's seat.
Only the approval link is shown; the bearer, the device code and the poll never reach stdout, stderr, a return
value or a log. A local fake provision server drives start -> pending -> approved, declined and expired."""
from __future__ import annotations

import contextlib
import functools
import http.server
import io
import json
import os
import select
import stat
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ, isolated_child_env  # noqa: E402

isolate_os_environ()

sys.path.insert(0, str(Path(__file__).resolve().parent))
from claude_code_fixtures import _Resp, AGENT, AgentRootBase, BASE, cli, cm, LA, PKG, RELAY, sm  # noqa: E402

DEVICE_CODE = "rot.device-secret-QQQQ7777"
NEW_BEARER = "rotated-bearer-RRRR8888"
VERIFY = "/api/connect-page?code=v.verify-SSSS9999"


class Provision:
    """The provision-api's rotate-start and poll: `polls` answered in order (status, body), then the bearer."""

    def __init__(self, base: str, relay: str, *polls, start=None):
        self.base, self.relay, self.polls, self.calls, self.down = base, relay, list(polls), [], False
        host = base.split("/api")[0]
        self.start = start if start is not None else (200, {
            "device_code": DEVICE_CODE, "verify_url": host + VERIFY, "interval": 3, "expires_in": 900,
            "intent": "rotate", "agent_id": AGENT})

    def answer(self, path: str, body: dict) -> "tuple[int, dict]":
        self.calls.append((path, body))
        if path.endswith("/connect/rotate-start"):
            return self.start
        if path.endswith("/connect/poll") and body.get("device_code") == DEVICE_CODE:
            if self.down:
                return 503, {"error": "unavailable"}
            if self.polls:
                return self.polls.pop(0)
            return 200, {"relay_url": self.relay, "bearer": NEW_BEARER, "agent_id": AGENT, "intent": "rotate",
                         "env_line": f"AG2_REMOTE_TOKEN='{self.relay}|{NEW_BEARER}'"}
        return 404, {"error": "unknown or expired device_code", "state": "gone"}

    def urlopen(self, req, timeout=None):
        status, body = self.answer(urllib.request.urlparse(req.full_url).path, json.loads(req.data.decode()))
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "x", {}, io.BytesIO(json.dumps(body).encode()))
        return _Resp(status, json.dumps(body).encode())


PENDING = (202, {"status": "pending"})


class Gated(Provision):
    """Answers every poll pending until `approved` is set."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.approved = threading.Event()

    def answer(self, path, body):
        if path.endswith("/connect/poll") and not self.approved.is_set():
            self.calls.append((path, body))
            return PENDING
        return super().answer(path, body)


class LocalServer:
    """A real HTTP provision server on 127.0.0.1 serving a Provision."""

    def __init__(self, *polls, start=None, kind=None):
        provision = None

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                status, out = provision.answer(self.path, body)
                data = json.dumps(out).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_port}/api"
        provision = self.provision = (kind or Provision)(self.base, f"http://127.0.0.1:{self.httpd.server_port}/relay",
                                               *polls, start=start)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class DeviceFlow(unittest.TestCase):
    """connect_common.device_connect against a real local HTTP server."""

    def run_flow(self, *polls, start=None, clock=None):
        server = LocalServer(*polls, start=start)
        self.addCleanup(server.close)
        out, err, sleeps = io.StringIO(), io.StringIO(), []
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            got = cm.device_connect(server.base, AGENT, sleep=sleeps.append, clock=clock)
        return server, got, out.getvalue(), err.getvalue(), sleeps

    def assert_no_secret(self, *texts):
        for text in texts:
            for secret in (NEW_BEARER, DEVICE_CODE):
                self.assertNotIn(secret, text)

    def test_start_pending_approved_returns_the_bearer_and_shows_only_the_link(self):
        server, (got, why), out, err, sleeps = self.run_flow(PENDING, PENDING)
        self.assertEqual(why, "")
        self.assertEqual(got, {"relay_url": server.provision.relay, "bearer": NEW_BEARER, "agent_id": AGENT})
        self.assertEqual([c[0] for c in server.provision.calls],
                         ["/api/connect/rotate-start", "/api/connect/poll", "/api/connect/poll", "/api/connect/poll"])
        self.assertEqual(server.provision.calls[0][1], {"agent_id": AGENT})
        self.assertEqual(sleeps, [3, 3, 3])
        self.assertIn(server.base.split("/api")[0] + VERIFY, out)
        self.assertEqual(err, "")
        self.assert_no_secret(out, err, why)

    def test_a_declined_approval_and_an_expired_link_say_so_and_return_nothing(self):
        for polls, words in ((((403, {"error": "access_denied"}),), "declined in the browser"),
                             ((PENDING, (404, {"error": "unknown or expired device_code", "state": "gone"})),
                              "expired at")):
            with self.subTest(words=words):
                _server, (got, why), out, err, _ = self.run_flow(*polls)
                self.assertIsNone(got)
                self.assertIn(words, why)
                self.assertIn("nothing was written", why)
                self.assert_no_secret(out, err, why)

    def test_a_link_past_its_expiry_stops_polling(self):
        now = [0.0]

        def clock():
            now[0] += 400
            return now[0]
        server, (got, why), out, err, _ = self.run_flow(*([PENDING] * 10), clock=clock)
        self.assertIsNone(got)
        self.assertIn("expired at", why)
        self.assertEqual(len(server.provision.calls), 1 + 3, "start, then polls until past expiry and its grace")
        self.assert_no_secret(out, err, why)

    def test_a_refusal_that_echoes_the_device_code_is_scrubbed(self):
        _server, (got, why), out, err, _ = self.run_flow((400, {"error": "bad device_code " + DEVICE_CODE}))
        self.assertIsNone(got)
        self.assertIn("refused the approval (HTTP 400", why)
        self.assert_no_secret(out, err, why)

    def test_slow_down_lengthens_the_interval(self):
        _server, (got, _), _out, _err, sleeps = self.run_flow((400, {"error": "slow_down"}), PENDING)
        self.assertIsNotNone(got)
        self.assertEqual(sleeps, [3, 8, 8])

    def test_an_unsafe_start_answer_is_refused_before_any_poll(self):
        bad = {"device_code": DEVICE_CODE, "interval": 3, "expires_in": 900, "intent": "rotate", "agent_id": AGENT}
        for case, start in (("other host", (200, dict(bad, verify_url="https://evil.example/connect-page?code=x"))),
                            ("code in link", (200, dict(bad, verify_url="/api/connect-page?code=" + DEVICE_CODE))),
                            ("not a rotation", (200, dict(bad, verify_url=VERIFY, intent="connect"))),
                            ("another agent", (200, dict(bad, verify_url=VERIFY, agent_id="@x:ag2.space"))),
                            ("old server", (401, {"error": "unauthorized"}))):
            with self.subTest(case=case):
                server, (got, why), out, err, _ = self.run_flow(start=start)
                self.assertIsNone(got)
                self.assertIn("nothing was changed", why)
                self.assertEqual([c[0] for c in server.provision.calls], ["/api/connect/rotate-start"])
                self.assertEqual(out, "")
                self.assert_no_secret(out, err, why)


class DeviceEdges(unittest.TestCase):
    """The answers and seat states a connect --device run meets rarely; each is refused, never a crash."""

    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="dv")).resolve()
        self.addCleanup(__import__("shutil").rmtree, self.tmp, ignore_errors=True)
        self.seat = self.tmp / "agent.bridge"

    def opener(self, *answers):
        answers = list(answers)

        def op(req, timeout=None):
            got = answers.pop(0)
            if isinstance(got, Exception):
                raise got
            return _Resp(got[0], json.dumps(got[1]).encode())
        return op

    def test_every_request_names_the_client_not_urllib(self):
        # The edge answers 403 to urllib's default User-Agent; rotate-start and poll carry no bearer.
        seen = []

        def op(req, timeout=None):
            seen.append({k.lower(): v for k, v in req.header_items()})
            return _Resp(200, b"{}")
        for bearer in ("", "b"):
            cm._request_json("https://s.example/api/connect/poll", {"device_code": "d"}, op, bearer=bearer)
        self.assertEqual([h.get("user-agent") for h in seen], ["sutando-gateway-client/1.0"] * 2)
        self.assertNotIn("authorization", seen[0])
        self.assertEqual(seen[1]["authorization"], "Bearer b")

    def test_bounds_ignore_bools_and_non_numbers(self):
        self.assertEqual(cm._bounded(True, 7, 1, 10), 7)
        self.assertEqual(cm._bounded("x", 7, 1, 10), 7)
        self.assertEqual(cm._bounded(99, 7, 1, 10), 10)

    def test_start_refuses_unreachable_failed_and_unparseable_answers(self):
        ok = {"device_code": DEVICE_CODE, "interval": 3, "expires_in": 900, "intent": "rotate", "agent_id": AGENT}
        for answer, words in ((urllib.error.URLError("down"), "could not reach"),
                              ((500, {"error": "boom"}), "did not start the approval (HTTP 500, boom)"),
                              ((200, dict(ok, verify_url="https://[bad/x")), "not a safe link")):
            with self.subTest(words=words):
                got, why = cm.device_start(BASE, AGENT, opener=self.opener(answer))
                self.assertIsNone(got)
                self.assertIn(words, why)

    def test_collect_survives_a_transport_error_and_refuses_an_incomplete_answer(self):
        pending = {"device_code": DEVICE_CODE, "verify_url": "x", "expires_at": time.time() + 900, "interval": 3}
        got, why = cm.device_collect(BASE, pending, sleep=lambda s: None, opener=self.opener(
            urllib.error.URLError("blip"), (200, {"relay_url": RELAY, "agent_id": AGENT})))
        self.assertIsNone(got)
        self.assertIn("had no relay_url, bearer or agent_id", why)

    def test_a_pending_record_that_is_not_this_runs_is_ignored(self):
        rec = {"device_code": DEVICE_CODE, "verify_url": "u", "expires_at": 1.0, "interval": 3, "base": BASE,
               "agent_id": AGENT}
        self.assertIsNotNone(cm._pending_record(json.dumps(rec).encode(), BASE, AGENT))
        self.assertIsNone(cm._pending_record(b"not json", BASE, AGENT))
        self.assertIsNone(cm._pending_record(json.dumps(rec).encode(), "https://other.example/api", AGENT))
        self.assertIsNone(cm._pending_record(json.dumps(dict(rec, interval=True)).encode(), BASE, AGENT))

    def test_pending_file_io_on_missing_odd_and_unwritable_seats(self):
        self.assertEqual(cm.read_pending(self.seat, BASE, AGENT), (None, False), "no seat yet")
        self.assertEqual(cm.write_pending(self.seat, None), "", "nothing to remove")
        self.seat.mkdir()
        (self.seat / "channels").write_text("a file where a dir belongs")
        self.assertEqual(cm.read_pending(self.seat, BASE, AGENT), (None, False))
        self.assertIn("could not be opened", cm.write_pending(self.seat, {"a": 1}))
        (self.seat / "channels").unlink()
        chan = self.seat / "channels" / "ag2space"
        (chan / cm.DEVICE_PENDING).mkdir(parents=True)
        self.assertEqual(cm.read_pending(self.seat, BASE, AGENT), (None, True), "there, but unreadable")
        (chan / cm.DEVICE_PENDING).rmdir()
        with mock.patch.object(cm, "_put_at", side_effect=OSError(28, "No space left on device")):
            self.assertIn("could not be written (No space left on device)", cm.write_pending(self.seat, {"a": 1}))

    def test_a_seat_that_cannot_be_written_is_named(self):
        self.assertIn("is not a directory this user can write", cm.seat_writable_problem("no-such-relative/seat"))
        chan = self.seat / "channels" / "ag2space"
        chan.mkdir(parents=True)
        (chan / ".env").symlink_to(self.tmp / "elsewhere")
        self.assertIn(".env is not a regular file", cm.seat_writable_problem(self.seat))
        (chan / ".env").unlink()
        self.assertEqual(cm.seat_writable_problem(self.seat), "")
        chan.chmod(0o500)
        self.addCleanup(chan.chmod, 0o700)
        if os.geteuid() != 0:
            self.assertIn("is not a directory this user can write", cm.seat_writable_problem(self.seat))

    def test_a_pending_file_that_cannot_be_written_shows_no_link_and_retires_nothing(self):
        out = io.StringIO()
        with mock.patch.object(cm, "write_pending", return_value="the seat could not be written (full)"), \
                contextlib.redirect_stdout(out):
            got, why = cm.device_connect(BASE, AGENT, seat=self.seat, opener=self.opener((200, {
                "device_code": DEVICE_CODE, "verify_url": VERIFY, "interval": 3, "expires_in": 900,
                "intent": "rotate", "agent_id": AGENT})))
        self.assertIsNone(got)
        self.assertIn("no approval link was shown, so the old token still works", why)
        self.assertEqual(out.getvalue(), "")


class FlushedLink(unittest.TestCase):
    """The link reaches a piped stdout while connect is still waiting (a coding agent's runner reads a pipe)."""

    def test_the_link_is_readable_from_a_pipe_before_the_approval(self):
        server = LocalServer(kind=Gated)
        self.addCleanup(server.close)
        child_code = ("import sys, time; sys.path.insert(0, %r)\n"
                      "from ag2_sparrow import connect_common as cm\n"
                      "got, why = cm.device_connect(%r, %r, sleep=lambda s: time.sleep(0.05))\n"
                      "sys.exit(0 if got else 1)") % (str(PKG), server.base, AGENT)
        child = subprocess.Popen([sys.executable, "-c", child_code], stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=isolated_child_env(PYTHONUNBUFFERED=""))
        self.addCleanup(lambda: (child.kill(), child.wait()) if child.poll() is None else None)
        seen, deadline = b"", time.monotonic() + 20
        while VERIFY.encode() not in seen and time.monotonic() < deadline:
            ready, _, _ = select.select([child.stdout], [], [], 0.5)
            if ready:
                seen += os.read(child.stdout.fileno(), 4096)
        self.assertIn(VERIFY.encode(), seen, "the link must arrive before the approval")
        while not any(c[0].endswith("/connect/poll") for c in server.provision.calls) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(any(c[0].endswith("/connect/poll") for c in server.provision.calls))
        self.assertIsNone(child.poll(), "connect is still polling")
        server.provision.approved.set()
        rest, err = child.communicate(timeout=30)
        self.assertEqual(child.returncode, 0, err)
        for text in (seen + rest, err):
            self.assertNotIn(NEW_BEARER.encode(), text)
            self.assertNotIn(DEVICE_CODE.encode(), text)


class ConnectDevice(AgentRootBase):
    """`ag2-sparrow-claude-local connect --device`: the approved token lands in the agent's seat, mode 600."""

    def connect(self, provision, *extra, agent=True):
        argv = ["connect", "--device", "--base", BASE, *(("--agent", AGENT) if agent else ()),
                "--plugin-dir", str(self.plugin), "--claude-config-dir", str(self.home / ".claude-sutando"),
                "--hmac-key-file", str(self.home / "task-hmac.key"), *extra]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sm, "_run", side_effect=self.bridged()), \
                mock.patch("ag2_sparrow.gateway_instance.urlopen", side_effect=provision.urlopen), \
                mock.patch.object(cm, "device_collect", side_effect=functools.partial(
                    cm.device_collect, sleep=lambda s: None)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def seat(self):
        return cli.bridge_home(self.root) / "channels" / "ag2space"

    def test_the_approved_token_goes_to_the_seat_and_never_to_output(self):
        self.relay.unlink()
        provision = Provision(BASE, RELAY, PENDING)
        rc, out, err = self.connect(provision)
        self.assertEqual(rc, 0, err)
        self.assertIn("https://backend.example" + VERIFY, out)
        seat = self.seat()
        for name in (".env", "token"):
            self.assertEqual(stat.S_IMODE((seat / name).stat().st_mode), 0o600, name)
        self.assertEqual((seat / "token").read_text(), f"{RELAY}|{NEW_BEARER}\n")
        cfg = self.cfg()
        self.assertEqual((cfg["TOKEN_ENV_FILE"], cfg["AGENT_ID"]), (str(seat / ".env"), AGENT))
        for text in (out, err, str(rc), cli.config_path(LA).read_text(), (seat / ".env").read_text(),
                     cm.service_path(cli.cb.bridge_shape(LA)).read_text()):
            self.assertNotIn(NEW_BEARER, text)
            self.assertNotIn(DEVICE_CODE, text)

    def test_declined_and_expired_exit_non_zero_and_write_nothing(self):
        for polls, words in ((((403, {"error": "access_denied"}),), "declined in the browser"),
                             (((404, {"error": "unknown or expired device_code"}),), "expired at")):
            with self.subTest(words=words):
                rc, out, err = self.connect(Provision(BASE, RELAY, *polls))
                self.assertEqual(rc, cli.EXIT_UNUSABLE)
                self.assertIn(words, err)
                self.assertFalse((self.seat() / "token").exists())
                self.assertFalse(cli.config_path(LA).exists())
                for text in (out, err):
                    self.assertNotIn(DEVICE_CODE, text)

    def test_no_agent_and_none_installed_refuses_before_any_request(self):
        provision = Provision(BASE, RELAY)
        rc, _out, err = self.connect(provision, agent=False)
        self.assertEqual(rc, cli.EXIT_UNUSABLE)
        self.assertIn("connect --device needs --agent", err)
        self.assertEqual(provision.calls, [])

    def pending(self):
        return self.seat() / cm.DEVICE_PENDING

    def assert_pending_private(self, *texts):
        self.assertEqual(stat.S_IMODE(self.pending().stat().st_mode), 0o600)
        self.assertIn(DEVICE_CODE, self.pending().read_text())
        for text in texts:
            self.assertNotIn(DEVICE_CODE, text)
            self.assertNotIn(NEW_BEARER, text)

    def assert_resumed_and_installed(self, rerun):
        rc, out, err = self.connect(rerun)
        self.assertEqual(rc, 0, err)
        self.assertNotIn("/api/connect/rotate-start", [urllib.request.urlparse(c[0]).path for c in rerun.calls])
        self.assertEqual({c[0] for c in rerun.calls}, {"/api/connect/poll"}, "the same approval, collected again")
        self.assertEqual((self.seat() / "token").read_text(), f"{RELAY}|{NEW_BEARER}\n")
        self.assertFalse(self.pending().exists(), "removed once the seat is written")
        for text in (out, err):
            self.assertNotIn(DEVICE_CODE, text)
            self.assertNotIn(NEW_BEARER, text)

    def test_a_seat_write_that_fails_after_approval_is_collected_again_by_a_rerun(self):
        with mock.patch.object(cm, "write_seat_held", return_value=("", "disk full")):
            rc, out, err = self.connect(Provision(BASE, RELAY, PENDING))
        self.assertEqual(rc, cli.EXIT_UNUSABLE)
        self.assertIn("within 5 minutes", err)
        self.assertFalse((self.seat() / "token").exists())
        self.assert_pending_private(out, err)
        self.assertIn("collected_at", self.pending().read_text())
        self.assert_resumed_and_installed(Provision(BASE, RELAY, start=(500, {})))

    def test_a_run_killed_after_approval_is_collected_by_a_rerun(self):
        class Killed(Provision):
            def answer(self, path, body):
                if path.endswith("/connect/poll"):
                    raise KeyboardInterrupt
                return super().answer(path, body)
        with self.assertRaises(KeyboardInterrupt):
            self.connect(Killed(BASE, RELAY))
        self.assert_pending_private()
        self.assertNotIn("collected_at", self.pending().read_text())
        self.assert_resumed_and_installed(Provision(BASE, RELAY, start=(500, {})))

    def test_a_pending_approval_past_the_servers_window_says_so_and_starts_a_new_one(self):
        rec = {"device_code": "rot.stale-TTTT0000", "verify_url": "https://backend.example" + VERIFY,
               "expires_at": time.time() - 3 * 3600, "interval": 3, "base": BASE, "agent_id": AGENT}
        self.assertEqual(cm.write_pending(self.seat().parent.parent, rec), "")
        provision = Provision(BASE, RELAY)
        rc, out, err = self.connect(provision)
        self.assertEqual(rc, 0, err)
        self.assertIn("can no longer be collected; if it was approved, the old token was retired", out)
        paths = [c[0] for c in provision.calls]
        self.assertEqual(paths[0], "/api/connect/rotate-start", "a new approval")
        self.assertNotIn({"device_code": "rot.stale-TTTT0000"}, [c[1] for c in provision.calls])
        self.assertNotIn("rot.stale-TTTT0000", out + err)
        self.assertFalse(self.pending().exists())

    def test_a_seat_that_cannot_be_written_refuses_before_any_request(self):
        (self.seat() / ".env").mkdir(parents=True)
        provision = Provision(BASE, RELAY)
        rc, _out, err = self.connect(provision)
        self.assertEqual(rc, cli.EXIT_UNUSABLE)
        self.assertIn("no approval was started", err)
        self.assertEqual(provision.calls, [])

    def seed_pending(self, **times):
        rec = dict({"device_code": DEVICE_CODE, "verify_url": "https://backend.example" + VERIFY, "interval": 3,
                    "base": BASE, "agent_id": AGENT}, **times)
        self.assertEqual(cm.write_pending(self.seat().parent.parent, rec), "")

    def connect_at(self, provision, step):
        """connect with a clock that moves `step` seconds per reading, from now."""
        now = [time.time()]

        def clock():
            now[0] += step
            return now[0]
        with mock.patch.object(cm, "device_connect", side_effect=functools.partial(cm.device_connect, clock=clock)):
            return self.connect(provision)

    def unreachable(self):
        down = Provision(BASE, RELAY, start=(500, {}))
        down.down = True
        return down

    def test_a_transient_failure_on_resume_past_the_link_keeps_the_record_and_a_rerun_installs(self):
        self.seed_pending(expires_at=time.time() - 120)
        down = self.unreachable()
        rc, out, err = self.connect_at(down, 10)
        self.assertEqual(rc, cli.EXIT_UNUSABLE)
        self.assertIn("could not reach", err)
        self.assertRegex(err, r"run connect --device again within \d+ minutes to collect the approved token")
        self.assertNotIn("/api/connect/rotate-start", [c[0] for c in down.calls])
        self.assert_pending_private(out, err)
        self.assert_resumed_and_installed(Provision(BASE, RELAY, start=(500, {})))

    def test_a_confirmed_gone_on_resume_clears_the_record_and_starts_a_new_approval(self):
        self.seed_pending(expires_at=time.time() - 120, device_code="rot.gone-UUUU1111")
        provision = Provision(BASE, RELAY)
        rc, out, err = self.connect(provision)
        self.assertEqual(rc, 0, err)
        self.assertIn("can no longer be collected", out)
        self.assertEqual([c[0] for c in provision.calls][:2], ["/api/connect/poll", "/api/connect/rotate-start"])
        self.assertEqual(provision.calls[0][1], {"device_code": "rot.gone-UUUU1111"})
        self.assertEqual((self.seat() / "token").read_text(), f"{RELAY}|{NEW_BEARER}\n")
        self.assertFalse(self.pending().exists())
        self.assertNotIn("rot.gone-UUUU1111", out + err)

    def test_an_answer_for_another_agent_or_an_untrusted_relay_writes_nothing(self):
        for answer, words in (({"agent_id": "@other:ag2.space"}, "answered a token for @other:ag2.space"),
                              ({"relay_url": "https://evil.example/relay"}, "the seat was not written")):
            with self.subTest(words=words):
                provision = Provision(BASE, RELAY)
                base_answer = provision.answer

                def answer(path, body, extra=answer, real=base_answer):
                    status, out = real(path, body)
                    return (status, dict(out, **extra)) if status == 200 and "bearer" in out else (status, out)
                provision.answer = answer
                rc, out, err = self.connect(provision)
                self.assertEqual(rc, cli.EXIT_UNUSABLE)
                self.assertIn(words, err)
                self.assertFalse((self.seat() / "token").exists())
                self.assertFalse(self.pending().exists())
                self.assertNotIn(NEW_BEARER, out + err)

    def test_a_transient_failure_past_the_recovery_deadline_clears_the_record(self):
        self.seed_pending(expires_at=time.time() - 3600, collected_at=time.time() - 250)
        down = self.unreachable()
        rc, out, err = self.connect_at(down, 30)
        self.assertEqual(rc, cli.EXIT_UNUSABLE)
        self.assertIn("could not reach", err)
        self.assertIn("the window to collect an approved token has closed", err)
        self.assertIn("the old token was retired", err)
        self.assertNotIn("/api/connect/rotate-start", [c[0] for c in down.calls])
        self.assertFalse(self.pending().exists())
        for text in (out, err):
            self.assertNotIn(DEVICE_CODE, text)

    def test_codex_connect_device_with_no_agent_refuses_before_any_request(self):
        from ag2_sparrow.adapters.codex import connect_cli as codex
        provision = Provision(BASE, RELAY)
        with mock.patch("ag2_sparrow.gateway_instance.urlopen", side_effect=provision.urlopen), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            rc = codex.main(["connect", "--experimental-connect", "--device", "--base", BASE])
        self.assertEqual(rc, cm.EXIT_UNUSABLE)
        self.assertIn("connect --device needs --agent", err.getvalue())
        self.assertIn("no approval was started", err.getvalue())
        self.assertEqual(provision.calls, [])

    def test_the_default_agent_is_the_one_install_here_and_several_refuse(self):
        jobs = {"a": "@one:ag2.space", "b": "@two:ag2.space", "c": ""}
        with mock.patch.object(cli.cb.cm, "installed_jobs", return_value=["a", "c"]), \
                mock.patch.object(cli.cb.cm, "recorded_agent", side_effect=jobs.get):
            self.assertEqual(cli.cb.device_agent(LA, ""), ("@one:ag2.space", ""))
            self.assertEqual(cli.cb.device_agent(LA, " @given:ag2.space "), ("@given:ag2.space", ""))
        with mock.patch.object(cli.cb.cm, "installed_jobs", return_value=["a", "b"]), \
                mock.patch.object(cli.cb.cm, "recorded_agent", side_effect=jobs.get):
            agent, why = cli.cb.device_agent(LA, None)
        self.assertEqual(agent, "")
        self.assertIn("2 agents are installed here (@one:ag2.space, @two:ag2.space)", why)

    def test_code_and_device_are_exclusive(self):
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            cli.main(["connect", "--device", "--code", "-", "--base", BASE, "--agent", AGENT])
        self.assertIn("not allowed with argument", err.getvalue())


if __name__ == "__main__":
    unittest.main()
