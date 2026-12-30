#!/usr/bin/env python3
"""Requests to the gateway stay on the gateway's host: a redirect is followed there, over https, and nowhere else.
Real servers on this computer, with an invented token and a certificate made for the run."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_gateway import isolate_then_import  # noqa: E402

gw, _READS = isolate_then_import(env={"REMOTE_PROACTIVE_ROOM": ""})
import ssl  # noqa: E402

from ag2_sparrow import connect_common, event_channel, gateway_instance, human_action  # noqa: E402
from ag2_sparrow.delivery_core import provider_ag2space as provider  # noqa: E402

TOKEN = "invented-for-this-test"
CODES = (301, 302, 303, 307, 308)
FOLLOWED = {"GET": CODES[:4] + ((308,) if sys.version_info >= (3, 11) else ()), "POST": ()}


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, cert=None):
        super().__init__(("127.0.0.1", 0), Handler)
        self.asked, self.sent, self.answer, self.only = [], [], None, ""
        if cert:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert)
            self.socket = tls.wrap_socket(self.socket, server_side=True)
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        sent = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.asked.append((self.command, self.path))
        self.server.sent.append(sent)
        away = self.server.answer if self.path != "/there" and self.path.endswith(self.server.only) else None
        body = b'{"ok": true}'
        self.send_response(away[0] if away else 200)
        if away and away[1]:
            self.send_header("Location", away[1])
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET

    def log_message(self, *_a):
        pass


@unittest.skipUnless(shutil.which("openssl"), "needs openssl for a certificate")
class RedirectsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        pem, conf = Path(folder.name, "cert.pem"), Path(folder.name, "conf")
        conf.write_text("[req]\ndistinguished_name=n\nx509_extensions=v\nprompt=no\n[n]\nCN=localhost\n"
                        "[v]\nsubjectAltName=DNS:localhost,IP:127.0.0.1\nbasicConstraints=critical,CA:TRUE\n")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-config", str(conf),
                        "-keyout", str(pem), "-out", str(pem) + ".crt"], check=True, capture_output=True)
        pem.write_text(pem.read_text() + Path(str(pem) + ".crt").read_text())
        # No proxy: each request must reach the server it names.
        env = mock.patch.dict(os.environ, {"SSL_CERT_FILE": str(pem), "no_proxy": "*"})
        env.start()
        cls.addClassCleanup(env.stop)
        cls.gate, cls.other, cls.plain = Server(pem), Server(pem), Server()
        for server in (cls.gate, cls.other, cls.plain):
            cls.addClassCleanup(server.server_close)
            cls.addClassCleanup(server.shutdown)
        cls.port = cls.gate.server_port
        cls.url = f"https://localhost:{cls.port}"

    def setUp(self):
        self.gate.only = ""
        for name, value in (("URL", self.url), ("TOKEN", TOKEN)):
            patch = mock.patch.object(gw, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def ask(self, method, deadline, code, to):
        """(what came of it, the paths the gateway was asked for, what the other servers were asked)."""
        for server in (self.gate, self.other, self.plain):
            server.asked.clear()
        self.gate.answer = (code, to)
        try:
            gw._req(method, "/v1/here", {"n": 1} if method == "POST" else None, timeout=5,
                    deadline=time.monotonic() + 5 if deadline else None)
            came = "answered"
        except urllib.error.HTTPError as e:
            came = e.code
        return came, [path for _m, path in self.gate.asked], self.other.asked + self.plain.asked

    def each(self):
        for method in ("GET", "POST"):
            for deadline in (False, True):
                for code in CODES:
                    yield method, deadline, code

    def test_a_redirect_on_the_same_host_over_https_is_followed(self):
        for to in ("/there", f"{self.url}/there", f"https://LOCALHOST:{self.port}/there"):
            for method, deadline, code in self.each():
                with self.subTest(to=to, method=method, deadline=deadline, code=code):
                    want = (("answered", ["/v1/here", "/there"], []) if code in FOLLOWED[method]
                            else (code, ["/v1/here"], []))
                    self.assertEqual(self.ask(method, deadline, code, to), want)

    def test_a_redirect_to_anywhere_else_is_a_failed_answer_and_nobody_is_asked(self):
        for to in (f"https://localhost:{self.other.server_port}/there", f"https://127.0.0.1:{self.port}/there",
                   f"//127.0.0.1:{self.other.server_port}/there", f"http://localhost:{self.plain.server_port}/there",
                   f"http://localhost:{self.port}/there", f"https://localhost@127.0.0.1:{self.other.server_port}/there",
                   f"https://name@localhost:{self.port}/there"):
            for method, deadline, code in self.each():
                with self.subTest(to=to, method=method, deadline=deadline, code=code):
                    self.assertEqual(self.ask(method, deadline, code, to), (code, ["/v1/here"], []))

    def test_a_loop_ends_as_a_failed_answer(self):
        for method, deadline, _code in self.each():
            with self.subTest(method=method, deadline=deadline):
                came, asked, others = self.ask(method, deadline, 302, "/v1/here")
                self.assertEqual((came, others), (302, []))
                self.assertLess(len(asked), 12)

    def everywhere(self):
        """Each way a redirect of a post can lead, with each code. The target would say that all went well."""
        for name, to in {"the same host": "/there", "another host": f"https://localhost:{self.other.server_port}/there",
                         "plain http": f"http://localhost:{self.plain.server_port}/there", "itself": "/v1/results",
                         "nowhere": ""}.items():
            for code in CODES:
                yield name, code, to

    def result(self, tid, body):
        """A task of this bridge with its written result, and a function that runs one pass of the result lane."""
        gw._write_task({"id": tid, "task": "hello", "source": "ag2space", "channel_id": "!room:example.org",
                        "access_tier": "owner", "signal": {"v": 1, "cid": "c", "route_attempt": 1,
                                                           "source_root": "$r", "source_room": "!room:example.org"}})
        (gw.RESULTS_DIR / f"{tid}.txt").write_text(body)
        late, inflight = [0.0], {tid}

        def one_pass():
            late[0] += 1000         # past every pause between two tries
            self.gate.asked.clear()
            self.gate.sent.clear()
            with mock.patch.object(gw._delivery_core().backend, "clock", lambda: time.time() + late[0]):
                gw._post_ready_results(inflight)
            return [json.loads(s) for (method, _path), s in zip(self.gate.asked, self.gate.sent) if method == "POST"]
        return one_pass

    def test_a_redirected_result_is_sent_again_under_its_id_until_it_is_taken(self):
        for n, (name, code, to) in enumerate(self.everywhere()):
            with self.subTest(to=name, code=code):
                tid = f"task-redirected-{n}"
                one_pass = self.result(tid, "the answer")
                self.gate.answer = (code, to)
                redirected = one_pass() + one_pass()
                self.assertTrue((gw.RESULTS_DIR / f"{tid}.txt").exists(), "given up, or counted as sent")
                self.gate.answer = None
                self.assertEqual([p["id"] for p in redirected + one_pass()], [tid] * 3)
                self.assertFalse((gw.RESULTS_DIR / f"{tid}.txt").exists(), "taken")
                self.assertEqual(one_pass(), [], "sent after it was taken")
        self.assertEqual(self.other.asked + self.plain.asked, [])

    def test_a_result_goes_out_with_a_note_when_only_its_file_is_redirected(self):
        file = gw.RESULTS_DIR / "a.txt"
        file.write_text("a file")
        with mock.patch.object(gw, "is_path_sendable", lambda *_a, **_k: True):
            for n, (name, code, to) in enumerate(self.everywhere()):
                with self.subTest(to=name, code=code):
                    tid = f"task-with-file-{n}"
                    one_pass = self.result(tid, f"see [file: {file}]")
                    self.gate.answer, self.gate.only = (code, to), "/media"
                    file_sent, answer = one_pass()
                    self.assertEqual((file_sent["ordinal"], answer["id"]), (0, tid))
                    self.assertIn("I couldn't confirm that the file for this message arrived", answer["body"])
                    self.assertFalse((gw.RESULTS_DIR / f"{tid}.txt").exists(), "taken")
                    self.assertEqual(one_pass(), [], "sent again")

    def test_a_redirected_message_is_unclear_and_repeated_only_where_its_key_is_known(self):
        message = json.dumps({"room_id": "!room:example.org", "body": "hello"}).encode()
        for name, code, to in self.everywhere():
            for known in (True, False):
                with self.subTest(to=name, code=code, key_known=known):
                    self.gate.answer = (code, to)
                    lane = provider.AG2SpaceRoomMessageProvider(gw._post_room_message, mock.Mock(), lambda _item: known)
                    with self.assertRaises(provider.ProviderRepeatSoon if known else provider.ProviderIndeterminate):
                        lane.deliver("item", message, "key")

    def test_a_file_into_a_room_that_is_redirected_may_have_been_sent(self):
        with mock.patch.object(gw, "_read_attachment", lambda *_a, **_kw: ("a.txt", "eA==", "")):
            for name, code, to in self.everywhere():
                with self.subTest(to=name, code=code):
                    self.gate.answer = (code, to)
                    self.assertEqual(gw._upload_attachment("!room:example.org", "a.txt"), (False, gw._MAYBE_SENT))

    def test_the_first_sign_in_keeps_to_the_same_rule(self):
        for method, body in (("POST", {"device_code": "invented"}), ("GET", None)):
            for bearer in ("", TOKEN):
                with self.subTest(method=method, signed_in=bool(bearer)):
                    self.gate.asked.clear()
                    self.other.asked.clear()
                    self.gate.answer = (302, f"https://localhost:{self.other.server_port}/there")
                    status, _raw = connect_common._request_json(self.url + "/connect/poll", body, None, bearer=bearer)
                    self.assertEqual((status, len(self.gate.asked), self.other.asked), (302, 1, []))

    def test_a_redirected_claim_to_sign_in_again_is_no_refusal(self):
        lane = {"_provision_base": lambda: self.url, "_reenroll_identity": lambda: "@agent:example.org",
                "REENROLL_ENABLED": True, "_log": lambda _text: None}
        for name, code, to in (*self.everywhere(), ("a real refusal", 403, "")):
            with self.subTest(to=name, code=code):
                state = {"code": None, "last_attempt_at": None}
                self.gate.answer = (code, to)
                with mock.patch.multiple(gw, _reenroll_state=state, **lane):
                    gw._reenroll_claim()
                self.assertEqual((state.get("refused") or {}).get("status"), code if code == 403 else None)
                self.assertIsNotNone(state["last_attempt_at"], "the claim waits before it is made again")

    def test_a_redirected_first_sign_in_says_that_it_is_not_certain(self):
        for name, code, to in (*self.everywhere(), ("a real refusal", 403, "")):
            self.gate.answer = (code, to)
            for call in (lambda: connect_common.redeem_code(self.url, "invented-code"),
                         lambda: connect_common.device_start(self.url, "@agent:example.org")):
                with self.subTest(to=name, code=code):
                    got, why = call()
                    self.assertIsNone(got)
                    (self.assertNotRegex if code == 403 else self.assertRegex)(why, "not certain whether")
                    (self.assertRegex if code == 403 else self.assertNotRegex)(why, "refused|did not start")

    def test_the_clients_other_calls_keep_to_the_same_rule(self):
        base, sign_in, log = self.url, {"Authorization": f"Bearer {TOKEN}"}, []
        inbox, store = mock.Mock(), mock.Mock()
        inbox.durable_cursor.return_value = None
        store.pending.return_value = [{"action_id": "a", "questions": [{"question": "?"}]}]
        stream = event_channel.EventChannel(inbox, base, sign_in, log=log.append)
        cards = human_action.CardPoster(store, gw._post_room_op, "!room:example.org", log=log.append)
        lane = {"_lane_mcp_url": lambda: f"{base}/v1/here", "_agent_access_token": lambda refresh=False: TOKEN,
                "_provision_base": lambda: base, "_reenroll_identity": lambda: "@agent:example.org",
                "REENROLL_ENABLED": True, "_log": log.append,
                "_reenroll_state": {"code": None, "last_attempt_at": None}}

        def tool():
            with self.assertRaises(urllib.error.HTTPError):
                gw._mcp_tool("a.tool", {})

        self.gate.answer = (302, f"https://localhost:{self.other.server_port}/there")
        with mock.patch.multiple(gw, **lane):
            for name, call in (("stream", stream._consume_once), ("cards", cards.sweep), ("tool", tool),
                               ("sign-in", gw._reenroll_claim)):
                with self.subTest(name):
                    self.gate.asked.clear()
                    self.other.asked.clear()
                    call()
                    self.assertEqual((len(self.gate.asked), self.other.asked), (1, []))

    def test_the_host_is_the_one_asked_for_also_behind_a_proxy(self):
        def follow(asked, to):
            req = urllib.request.Request(asked)
            req.set_proxy("proxy.example.org:8080", "https")
            got = gateway_instance.SameHostRedirects().redirect_request(req, None, 302, "", {}, to)
            return got and got.full_url

        here = "https://gateway.example.org"
        self.assertEqual(follow(here + "/a", here + ":443/b"), here + ":443/b")
        self.assertEqual(follow("http://gateway.example.org/a", here + "/b"), here + "/b")
        self.assertEqual(follow("http://gateway.example.org:80/a", here + "/b"), here + "/b")
        self.assertIsNone(follow("http://gateway.example.org:443/a", here + ":80/b"))
        self.assertIsNone(follow(here + "/a", "https://proxy.example.org:8080/b"))


if __name__ == "__main__":
    unittest.main()
