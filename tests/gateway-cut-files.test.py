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
        body = b"" if self.case == "empty" else FILE if self.case in ("whole", "chunked") else FILE[:40]
        self.send_response(200)
        if self.case.startswith("chunked"):
            self.send_header("Transfer-Encoding", "chunked")
            body = b"%x\r\n%s\r\n" % (len(FILE), body) + (b"0\r\n\r\n" if self.case == "chunked" else b"")
        elif self.case != "no length":
            self.send_header("Content-Length", str(len(FILE) if self.case == "cut" else len(body)))
        self.end_headers()
        self.wfile.write(body)


class CutFiles(unittest.TestCase):
    def test_a_download_is_kept_only_when_it_is_known_to_be_whole(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Media)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/f"
        for within in (None, 5):        # the long-running bridge, and the hook's one bounded pass
            for case, kept in (("whole", True), ("chunked", True), ("cut", False), ("chunked cut", False),
                               ("no length", False), ("empty", False)):
                with self.subTest(case, within=within):
                    Media.case = case
                    end = None if within is None else time.monotonic() + within
                    with mock.patch.dict(gw._PASS, {"media_deadline": end}):
                        if kept:
                            self.assertEqual(gw._download_bytes(url, {}, 1000), FILE)
                        else:
                            with self.assertRaises(Exception):
                                gw._download_bytes(url, {}, 1000)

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
