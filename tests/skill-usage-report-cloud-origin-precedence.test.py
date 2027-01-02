#!/usr/bin/env python3
"""Precedence regression for report-usage.py's cloud-origin resolution
(sonichi#2180 review, john-the-dev blocker).

The blocker: the script read an invented `AG2_CLOUD_ORIGIN` straight out of
os.environ with a hardcoded default, so the setting was undeclared and
undiscoverable. `skills/MANIFEST.md` requires a config-only manifest to declare
it, with `CLI > env > manifest > config-file > state` precedence. This asserts
the two rungs this script actually implements — **env > manifest > fallback** —
and that the shipped manifest really declares the key.

Runs on the stock macOS interpreter (3.9) as well as 3.12: no `X | Y` runtime
annotations, no walrus-in-comprehension, no tomllib.
"""

import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from unittest import mock
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SKILL = REPO / "skills" / "skill-usage-report"
sys.path.insert(0, str(SKILL / "scripts"))

import importlib.util
import _helpers  # noqa: E402,F401 - no test reaches the real Keychain

_spec = importlib.util.spec_from_file_location(
    "report_usage", SKILL / "scripts" / "report-usage.py"
)
report_usage = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(report_usage)


def _write_manifest(tmpdir, config):
    """Write a manifest.json carrying `config` and return its path."""
    p = Path(tmpdir) / "manifest.json"
    body = {"name": "skill-usage-report", "version": "1.0.0"}
    if config is not None:
        body["config"] = config
    p.write_text(json.dumps(body), encoding="utf-8")
    return p


class CloudOriginPrecedence(unittest.TestCase):
    def test_env_overrides_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            mp = _write_manifest(td, {"AG2_CLOUD_ORIGIN": "https://from-manifest"})
            got = report_usage.resolve_cloud_origin(
                {"AG2_CLOUD_ORIGIN": "https://from-env"}, mp
            )
        self.assertEqual(got, "https://from-env")

    def test_manifest_used_when_env_absent(self):
        """The rung the blocker was about: with no env var, the DECLARED
        manifest default must win — not a constant buried in the script."""
        with tempfile.TemporaryDirectory() as td:
            mp = _write_manifest(td, {"AG2_CLOUD_ORIGIN": "https://from-manifest"})
            got = report_usage.resolve_cloud_origin({}, mp)
        self.assertEqual(got, "https://from-manifest")

    def test_empty_env_is_not_an_override(self):
        """`AG2_CLOUD_ORIGIN= cmd` means "leave it alone", not "use an empty
        origin" — an empty value would build a garbage URL."""
        with tempfile.TemporaryDirectory() as td:
            mp = _write_manifest(td, {"AG2_CLOUD_ORIGIN": "https://from-manifest"})
            got = report_usage.resolve_cloud_origin({"AG2_CLOUD_ORIGIN": ""}, mp)
        self.assertEqual(got, "https://from-manifest")

    def test_falls_back_when_manifest_missing(self):
        """Cron-invoked: an unreadable manifest must degrade, not raise."""
        missing = Path(tempfile.gettempdir()) / "no-such-manifest-2180.json"
        if missing.exists():
            missing.unlink()
        got = report_usage.resolve_cloud_origin({}, missing)
        self.assertEqual(got, report_usage.CLOUD_FALLBACK)

    def test_falls_back_when_manifest_corrupt(self):
        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "manifest.json"
            mp.write_text("{not json", encoding="utf-8")
            got = report_usage.resolve_cloud_origin({}, mp)
        self.assertEqual(got, report_usage.CLOUD_FALLBACK)

    def test_falls_back_when_config_is_not_an_object(self):
        with tempfile.TemporaryDirectory() as td:
            mp = _write_manifest(td, "not-an-object")
            got = report_usage.resolve_cloud_origin({}, mp)
        self.assertEqual(got, report_usage.CLOUD_FALLBACK)

    def test_shipped_manifest_declares_the_key(self):
        """Guards the actual regression: the shipped skill must DECLARE the
        setting, so this fails if manifest.json is deleted or the key is
        renamed back into env-only territory."""
        shipped = SKILL / "manifest.json"
        self.assertTrue(shipped.is_file(), "skill-usage-report ships no manifest.json")
        m = json.loads(shipped.read_text(encoding="utf-8"))
        self.assertIn("config", m, "manifest declares no config block")
        self.assertIn(
            "AG2_CLOUD_ORIGIN", m["config"], "manifest does not declare AG2_CLOUD_ORIGIN"
        )
        # Declared empty: a value here would outrank the install's own DotSpace cloud.
        self.assertEqual(m["config"]["AG2_CLOUD_ORIGIN"], "")
        sys.path.insert(0, str(SKILL.parents[1] / "src"))
        import dotspace  # noqa: E402

        self.assertEqual(report_usage.resolve_cloud_origin({}, shipped), dotspace.default_cloud_origin())

    def test_retired_origin_reads_as_current_from_env_and_manifest(self):
        """The shared list in src/cloud_auth.py decides what is retired; a
        retired origin from the env or the manifest is sent nowhere."""
        sys.path.insert(0, str(SKILL.parents[1] / "src"))
        import cloud_auth  # noqa: E402

        retired = cloud_auth.RETIRED_CLOUD_ORIGINS[0]
        with tempfile.TemporaryDirectory() as td:
            mp = _write_manifest(td, {"AG2_CLOUD_ORIGIN": retired})
            from_manifest = report_usage.resolve_cloud_origin({}, mp)
            from_env = report_usage.resolve_cloud_origin({"AG2_CLOUD_ORIGIN": retired}, mp)
        self.assertEqual(from_manifest, cloud_auth.DEFAULT_CLOUD_ORIGIN)
        self.assertEqual(from_env, cloud_auth.DEFAULT_CLOUD_ORIGIN)

    def test_normalizer_is_fail_open_without_cloud_auth(self):
        """A checkout without src/cloud_auth.py (a cron-invoked reporter on a
        stripped tree) keeps the value it was given rather than crashing."""
        import builtins
        real_import = builtins.__import__

        def no_cloud_auth(name, *a, **k):
            if name == "cloud_auth":
                raise ImportError("stripped tree")
            return real_import(name, *a, **k)

        with mock.patch.object(builtins, "__import__", side_effect=no_cloud_auth):
            self.assertEqual(report_usage._normalize_origin("https://kept.example"), "https://kept.example")

    def test_script_has_no_ad_hoc_environ_read(self):
        """The specific shape that was flagged: a bare
        `os.environ.get("AG2_CLOUD_ORIGIN", ...)` at import time. Resolution
        must go through resolve_cloud_origin so the manifest is consulted."""
        src = (SKILL / "scripts" / "report-usage.py").read_text(encoding="utf-8")
        self.assertNotIn(
            'os.environ.get("AG2_CLOUD_ORIGIN"',
            src,
            "report-usage.py still reads AG2_CLOUD_ORIGIN ad-hoc from os.environ",
        )
        self.assertIn("def resolve_cloud_origin(", src)


class BearerStaysWithItsCloud(unittest.TestCase):
    """The bare AG2_CLOUD_TOKEN is production's (cloud_auth's pairing): an install whose Cloud is
    another one, such as dev.s.space's, must not send it there."""

    PROD = "https://sutando.s.space"
    DEV = "https://dev-sutando.s.space"

    def reporter(self, vault, mxid, network=False, **env_extra):
        sys.path.insert(0, str(SKILL.parents[1] / "src"))
        import cloud_auth  # noqa: E402

        store = {k if k == "AG2_CLOUD_TOKEN" else cloud_auth.origin_vault_key(k): v for k, v in vault.items()}

        def get_vault_key(key):
            if key not in store:
                raise KeyError(key)
            return store[key]

        fake = type(sys)("vault_intercept")
        fake.get_vault_key = get_vault_key
        drop = ("AG2_CLOUD_ORIGIN", "AG2SPACE_USER_ID", "SUTANDO_APP_SUPPORT", "SUTANDO_PACKAGED")
        env = {k: v for k, v in os.environ.items() if k not in drop}
        env.update(env_extra, AGENT_MXID=mxid)
        for p in (mock.patch.dict(sys.modules, {"vault_intercept": fake}), mock.patch.dict(os.environ, env, clear=True)):
            p.start()
            self.addCleanup(p.stop)
        spec = importlib.util.spec_from_file_location("report_usage_bearer", SKILL / "scripts" / "report-usage.py")
        ru = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ru)
        sent = []

        class Resp:
            def read(self):
                return b'{"accepted": 1}'

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def record(req, timeout=None):
            sent.append((req.full_url, req.get_header("Authorization")))
            return Resp()

        if not network:
            ru._open = record
            # A send still on the default opener is recorded here, never put on the network.
            p = mock.patch.object(urllib.request, "urlopen", record)
            p.start()
            self.addCleanup(p.stop)
        return ru, sent

    def report(self, ru):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        log = Path(td.name) / "skill-usage-log.jsonl"
        log.write_text(json.dumps({"slug": "some-skill", "ts": 1785400000}) + "\n", encoding="utf-8")
        self.assertEqual(ru._report(Path(td.name), log, log.with_suffix(".jsonl.reporting")), 0)
        return log

    def test_a_dev_install_never_sends_the_production_token(self):
        ru, sent = self.reporter({"AG2_CLOUD_TOKEN": "sutk_prod"}, "@agent:dev.s.space")
        self.assertEqual(ru.CLOUD, self.DEV)
        log = self.report(ru)
        self.assertEqual(sent, [], "the production bearer was sent to another Cloud")
        self.assertTrue(log.read_text(encoding="utf-8").strip(), "the usage log was not kept")

    def test_a_dev_cloud_chosen_by_env_never_gets_the_production_token(self):
        ru, sent = self.reporter({"AG2_CLOUD_TOKEN": "sutk_prod"}, "@agent:s.space", AG2_CLOUD_ORIGIN=self.DEV)
        self.report(ru)
        self.assertEqual(sent, [], "the production bearer was sent to another Cloud")

    def test_without_core_a_dev_cloud_never_gets_the_production_token(self):
        for name, mxid, env in (("by env", "@agent:s.space", {"AG2_CLOUD_ORIGIN": self.DEV}),
                                ("by identity", "@agent:dev.s.space", {})):
            with self.subTest(name):
                ru, sent = self.reporter({"AG2_CLOUD_TOKEN": "sutk_prod"}, mxid, **env)
                with mock.patch.dict(sys.modules, {"cloud_auth": None}):
                    log = self.report(ru)
                self.assertEqual(sent, [], "the production bearer was sent to another Cloud")
                self.assertTrue(log.read_text(encoding="utf-8").strip(), "the usage log was not kept")

    def test_without_core_or_its_dotspace_nothing_is_sent(self):
        ru, sent = self.reporter({"AG2_CLOUD_TOKEN": "sutk_prod"}, "@agent:s.space")
        with mock.patch.dict(sys.modules, {"cloud_auth": None, "dotspace": None}):
            log = self.report(ru)
        self.assertEqual(sent, [], "a token was sent with no way to tell production apart")
        self.assertTrue(log.read_text(encoding="utf-8").strip(), "the usage log was not kept")

    def test_a_redirect_never_carries_the_bearer_off_its_cloud(self):
        """Real sockets, no replaced opener: the Cloud answers 302 to a second host."""
        reached = []

        class Elsewhere(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                reached.append(self.headers.get("Authorization"))
                body = b'{"accepted": 1}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_POST = do_GET

            def log_message(self, *a):
                pass

        elsewhere = self.serve(Elsewhere)
        asked = []

        class Cloud(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                asked.append(self.headers.get("Authorization"))
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{elsewhere.server_port}/api/skills/usage")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        cloud = f"http://127.0.0.1:{self.serve(Cloud).server_port}"
        drop_proxies = {k: "" for k in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY")}
        ru, _ = self.reporter({cloud: "sutk_local"}, "@agent:s.space", network=True,
                              AG2_CLOUD_ORIGIN=cloud, no_proxy="*", **drop_proxies)
        log = self.report(ru)
        self.assertEqual(asked, ["Bearer sutk_local"], "the report never reached its Cloud")
        self.assertEqual(reached, [], "the bearer followed the redirect to another host")
        self.assertTrue(log.read_text(encoding="utf-8").strip(), "the usage log was not kept")

    def serve(self, handler):
        server = http.server.HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_a_dev_install_sends_its_own_token_to_its_own_cloud(self):
        ru, sent = self.reporter({"AG2_CLOUD_TOKEN": "sutk_prod", self.DEV: "sutk_dev"}, "@agent:dev.s.space")
        self.report(ru)
        self.assertEqual(sent, [(self.DEV + "/api/skills/usage", "Bearer sutk_dev")])

    def test_a_production_install_still_sends_the_bare_token(self):
        ru, sent = self.reporter({"AG2_CLOUD_TOKEN": "sutk_prod"}, "@agent:s.space")
        self.assertEqual(ru.CLOUD, self.PROD)
        self.report(ru)
        self.assertEqual(sent, [(self.PROD + "/api/skills/usage", "Bearer sutk_prod")])

    def test_a_desktop_sign_out_is_not_undone_by_an_older_session(self):
        import cloud_auth  # noqa: E402

        vault = {self.PROD: cloud_auth.SIGNED_OUT_SENTINEL, cloud_auth.RETIRED_CLOUD_ORIGINS[0]: "sutk_retired"}
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        ru, sent = self.reporter(vault, "@agent:s.space", SUTANDO_APP_SUPPORT=td.name)
        log = self.report(ru)
        self.assertEqual(sent, [], "the signed-out desktop's older session was used")
        self.assertTrue(log.read_text(encoding="utf-8").strip(), "the usage log was not kept")

    def test_without_a_vault_nothing_is_sent(self):
        ru, sent = self.reporter({"AG2_CLOUD_TOKEN": "sutk_prod"}, "@agent:s.space")
        with mock.patch.dict(sys.modules, {"vault_intercept": None}):
            log = self.report(ru)
        self.assertEqual(sent, [])
        self.assertTrue(log.read_text(encoding="utf-8").strip(), "the usage log was not kept")

    def test_without_core_the_bare_key_is_sent_as_before(self):
        ru, sent = self.reporter({"AG2_CLOUD_TOKEN": "sutk_prod"}, "@agent:s.space")
        with mock.patch.dict(sys.modules, {"cloud_auth": None}):
            self.report(ru)
        self.assertEqual(sent, [(self.PROD + "/api/skills/usage", "Bearer sutk_prod")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
