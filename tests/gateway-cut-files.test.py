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
    asked, cuts = [], 0     # the Range header of each request; how many cut answers before a whole one

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.close_connection = True
        Media.asked.append(self.headers.get("Range"))
        if self.case == "cut, then whole" and len(Media.asked) > self.cuts:
            self.send_response(200)
            self.send_header("Content-Length", str(len(FILE)))
            self.end_headers()
            self.wfile.write(FILE)
            return
        body = b"" if self.case == "empty" else FILE if self.case in ("whole", "chunked", "whole, no length") else FILE[:40]
        self.send_response(200)
        if self.case.startswith("chunked"):
            self.send_header("Transfer-Encoding", "chunked")
            body = b"%x\r\n%s\r\n" % (len(FILE), body) + (b"0\r\n\r\n" if self.case == "chunked" else b"")
        elif "no length" not in self.case:
            self.send_header("Content-Length", str(len(FILE) if self.case.startswith("cut") else len(body)))
        self.end_headers()
        self.wfile.write(body)


class CutFiles(unittest.TestCase):
    def serve(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Media)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def test_a_file_is_refused_only_when_the_connection_shows_a_cut_and_every_doubt_is_told(self):
        base = self.serve()
        out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, value in (("URL", base), ("TOKEN", "t"), ("MEDIA_DIR", out)):
            self.enterContext(mock.patch.object(gw, name, value))
        n, shown = len(FILE), "My report size=5.pdf"
        self.enterContext(mock.patch.object(gw, "MEDIA_RETRY_WAIT_S", 0.0))
        lost = "couldn't be downloaded completely"
        short, empty = (f"{lost} ({x})" for x in (f"40 of {n} bytes arrived", "empty answer"))
        unsure = "may be incomplete (nothing says how many bytes it has)"

        def differs(said, came):
            return f"may be incomplete (the message says {said:,} bytes, {came:,} arrived)"
        for within in (None, 5):        # the long-running bridge, and the hook's one bounded pass
            for case, said, kept, note in (
                    # The connection shows it: fewer bytes than announced, a broken chunk, no body at all.
                    ("cut", 0, 0, short), ("cut", n, 0, short), ("chunked cut", n, 0, lost), ("empty", 0, 0, empty), ("empty", n, 0, empty),
                    # The answer looks whole: the message's size may only raise a doubt, since the sender's app wrote it.
                    ("whole", 0, n, ""), ("whole", n, n, ""), ("chunked", 0, n, ""), ("chunked", n, n, ""),
                    ("length corrected", n, 40, differs(n, 40)), ("whole", n + 20000, n, differs(n + 20000, n)),
                    ("whole", n - 1, n, differs(n - 1, n)),
                    # No length announced: only a matching size settles it.
                    ("whole, no length", n, n, ""), ("no length", n, 40, differs(n, 40)),
                    ("whole, no length", 0, n, unsure), ("no length", 0, 40, unsure)):
                with self.subTest(case, said=said, within=within):
                    Media.case = case
                    size = f" size={said}" if said else ""
                    sent = f"[{gw.MEDIA_MARKER_TAG}: {base}/v1/media/hs/id mime=application/pdf name={shown}{size} kind=m.file] what is it?"
                    end = None if within is None else time.monotonic() + within
                    refs: list = []
                    with mock.patch.dict(gw._PASS, {"media_deadline": end}), mock.patch.object(gw, "_log"):
                        text, _, tail = gw._maybe_fetch_media(sent, refs).partition("\n\n")
                    self.assertEqual(tail, f'Note: an attachment named "{shown}" {note}; ask the sender to resend it if you need it.'
                                     if note else "")
                    self.assertEqual([len(Path(r.locator).read_bytes()) for r in refs], [kept] if kept else [])
                    self.assertEqual(text == sent, not kept)

    def test_a_cut_file_is_asked_for_again_whole(self):
        base = self.serve()
        self.enterContext(mock.patch.object(gw, "MEDIA_RETRY_WAIT_S", 0.0))
        for within in (None, 5):
            end = None if within is None else time.monotonic() + within
            for cuts, got in ((1, FILE), (gw.MEDIA_TRIES - 1, FILE), (gw.MEDIA_TRIES, None)):
                with self.subTest(cuts=cuts, within=within), mock.patch.object(gw, "_log"), \
                        mock.patch.dict(gw._PASS, {"media_deadline": end}):
                    Media.case, Media.cuts, Media.asked = "cut, then whole", cuts, []
                    if got is None:
                        with self.assertRaises(gw._MediaCut):
                            gw._download_bytes(f"{base}/m", {}, 1000)
                    else:
                        self.assertEqual(gw._download_bytes(f"{base}/m", {}, 1000), got)
                    self.assertEqual(Media.asked, [None] * min(cuts + 1, gw.MEDIA_TRIES))

    def test_no_second_try_starts_past_the_deadline(self):
        base = self.serve()
        Media.case, Media.asked = "cut", []
        with mock.patch.object(gw, "MEDIA_RETRY_WAIT_S", 60.0), mock.patch.object(gw, "_log"), \
                mock.patch.dict(gw._PASS, {"media_deadline": time.monotonic() + 30}), \
                self.assertRaises(gw._MediaCut):
            gw._download_bytes(f"{base}/m", {}, 1000)
        self.assertEqual(len(Media.asked), 1)

    def test_a_file_that_could_not_be_loaded_or_saved_is_named(self):
        sent = f"[{gw.MEDIA_MARKER_TAG}: http://relay/v1/media/hs/id name=a.txt] hi"
        self.enterContext(mock.patch.object(gw, "URL", "http://relay"))
        for target, name, broken in ((gw, "_download_bytes", urllib.error.URLError("refused")), (gw.tempfile, "mkstemp", OSError("full"))):
            with self.subTest(name), mock.patch.object(gw, "_download_bytes", return_value=b"x"), \
                    mock.patch.object(target, name, side_effect=broken):
                self.assertEqual(gw._maybe_fetch_media(sent), sent + "\n\n" + gw._cut_media_note("a.txt", "couldn't be downloaded"))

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
