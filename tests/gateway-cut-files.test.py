#!/usr/bin/env python3
"""Files on a connection that cuts long answers: a cut download is never saved as the whole file, and an upload whose
answer did not arrive is not sent again on every pass."""
from __future__ import annotations

import http.client
import json
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from _helpers.hermetic_gateway import isolate_then_import  # noqa: E402
gw, _READS = isolate_then_import()

FILE = b"0123456789" * 10


class Media(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    case = "whole"

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.close_connection = True
        body = b"" if self.case == "empty" else FILE if self.case in ("whole", "chunked", "whole, no length") else FILE[:40]
        self.send_response(200)
        if self.case.startswith("chunked"):
            self.send_header("Transfer-Encoding", "chunked")
            body = b"%x\r\n%s\r\n" % (len(FILE), body) + (b"0\r\n\r\n" if self.case == "chunked" else b"")
        elif "no length" not in self.case:
            self.send_header("Content-Length", str(len(FILE) if self.case == "cut" else len(body)))
        self.end_headers()
        self.wfile.write(body)


class CutFiles(unittest.TestCase):
    def serve(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Media)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def test_a_download_is_kept_only_when_it_is_known_to_be_whole(self):
        url = self.serve() + "/f"
        n = len(FILE)
        for within in (None, 5):        # the long-running bridge, and the hook's one bounded pass
            for case, size, kept in (
                    ("whole", 0, True), ("chunked", 0, True), ("cut", 0, False), ("chunked cut", 0, False),
                    ("whole, no length", 0, False), ("no length", 0, False), ("empty", 0, False),
                    # With the size from the message: it lets a whole file in and shows each cut.
                    ("whole, no length", n, True), ("no length", n, False), ("length corrected", n, False),
                    ("whole", n, True), ("chunked", n, True), ("empty", n, False),
                    # A size the sender's app got wrong: too small does no harm to an answer that names its own end,
                    # too large cannot be told from a cut.
                    ("whole", n - 1, True), ("whole", n + 1, False), ("whole, no length", n - 1, False)):
                with self.subTest(case, size=size, within=within):
                    Media.case = case
                    end = None if within is None else time.monotonic() + within
                    with mock.patch.dict(gw._PASS, {"media_deadline": end}):
                        if kept:
                            self.assertEqual(gw._download_bytes(url, {}, 1000, size), FILE)
                        else:
                            with self.assertRaises(Exception):
                                gw._download_bytes(url, {}, 1000, size)

    def test_a_file_that_was_not_loaded_is_named_in_the_task_and_the_reason_in_the_log(self):
        base = self.serve()
        lines: list = []
        out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, value in (("URL", base), ("TOKEN", "t"), ("_log", lines.append), ("MEDIA_DIR", out)):
            self.enterContext(mock.patch.object(gw, name, value))

        def fetch(case, name="My report size=5.pdf", size=len(FILE), caption=" what is in it?"):
            Media.case = case
            lines.clear()
            marker = f"[{gw.MEDIA_MARKER_TAG}: {base}/v1/media/hs/id mime=application/pdf name={name} size={size} kind=m.file]"
            return marker + caption, gw._maybe_fetch_media(marker + caption)
        sent, got = fetch("whole, no length")
        self.assertRegex(got, r"^\[File attached: .*\] what is in it\?$")
        for case, reason in (("no length", "40 bytes arrived, the message says the file has 100"),
                             ("length corrected", "40 bytes arrived, the message says the file has 100"), ("empty", "0 bytes arrived"),
                             ("cut", "40 of 100 announced bytes arrived"), ("chunked cut", "IncompleteRead")):
            with self.subTest(case):
                sent, got = fetch(case)
                self.assertEqual(got, sent + "\n\nNote: an attachment named \"My report size=5.pdf\" couldn't be downloaded "
                                 "completely; ask the sender to resend it if you need it.")
                self.assertTrue(any(reason in line for line in lines), lines)
        with mock.patch.object(gw, "_download_bytes", side_effect=urllib.error.URLError("refused")):
            self.assertIn("couldn't be downloaded; ask the sender", fetch("whole")[1])
        with mock.patch.object(gw.tempfile, "mkstemp", side_effect=OSError("disk full")):
            self.assertIn("couldn't be downloaded; ask the sender", fetch("whole")[1])

    def test_an_upload_whose_answer_did_not_arrive_is_named_and_not_repeated(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "a.txt"
        path.write_text("x")
        self.enterContext(mock.patch.object(gw, "_read_attachment", return_value=("a.txt", "eA==", "")))
        for broken in (http.client.IncompleteRead(b"{"), json.JSONDecodeError("cut", "{", 1),
                       http.client.RemoteDisconnected("closed")):
            with self.subTest(type(broken).__name__), mock.patch.object(gw, "_req", side_effect=broken):
                ok, why = gw._upload_attachment("!r:x", str(path))
                self.assertEqual((ok, "may have been sent" in why), (False, True))
                kind, why = gw._upload_task_attachment("task-1", 0, str(path))
                self.assertEqual((kind, "may have been sent" in why), ("note", True))
        with mock.patch.object(gw, "_req", side_effect=urllib.error.URLError("refused")):
            self.assertEqual(gw._upload_task_attachment("task-1", 0, str(path))[0], "defer")


if __name__ == "__main__":
    unittest.main()
