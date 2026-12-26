"""Servers on this computer that answer with a redirect, over https with a certificate made for the run, or plain."""
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

needs_openssl = unittest.skipUnless(shutil.which("openssl"), "needs openssl for a certificate")


def start_servers(cls):
    """`cls.gate` and `cls.other` over https (any name of this computer), `cls.plain` over http, until the class ends."""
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
        body = b'{"ok": true, "event_id": "$event"}'
        self.send_response(away[0] if away else 200)
        if away and away[1]:
            self.send_header("Location", away[1])
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_PUT = do_GET

    def log_message(self, *_a):
        pass
