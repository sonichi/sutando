#!/usr/bin/env python3
"""Tests for src/cloud_auth.py — the shared Sutando Cloud session + request path."""

import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
import _helpers  # noqa: E402,F401 - no test reaches the real Keychain
import cloud_auth  # noqa: E402


class TestResolveCloudOrigin(unittest.TestCase):
    """A retired production origin, from any source, reads as the current one.

    A skill manifest's `config` block is surfaced to process.env for the whole
    engine, so one manifest can name the origin every consumer resolves. The
    session lives under the current origin's key; resolving the retired one
    made read_keychain_auth look for a key that never exists."""

    def test_default_when_unset(self):
        with mock.patch.dict("os.environ", {}, clear=False):
            os_env = __import__("os").environ
            os_env.pop("AG2_CLOUD_ORIGIN", None)
            self.assertEqual(cloud_auth.resolve_cloud_origin(), cloud_auth.DEFAULT_CLOUD_ORIGIN)

    def test_retired_origin_reads_as_current(self):
        for retired in cloud_auth.RETIRED_CLOUD_ORIGINS:
            with mock.patch.dict("os.environ", {"AG2_CLOUD_ORIGIN": retired + "/"}):
                self.assertEqual(cloud_auth.resolve_cloud_origin(), cloud_auth.DEFAULT_CLOUD_ORIGIN)

    def test_other_origin_is_kept(self):
        with mock.patch.dict("os.environ", {"AG2_CLOUD_ORIGIN": "http://127.0.0.1:3000/"}):
            self.assertEqual(cloud_auth.resolve_cloud_origin(), "http://127.0.0.1:3000")

    def test_session_found_under_current_key_when_env_names_retired_origin(self):
        current_key = cloud_auth.origin_vault_key(cloud_auth.DEFAULT_CLOUD_ORIGIN)
        store = {current_key: "tok-current"}
        with mock.patch.dict("os.environ", {"AG2_CLOUD_ORIGIN": cloud_auth.RETIRED_CLOUD_ORIGINS[0]}):
            origin, tok = cloud_auth.read_keychain_auth(get=store.get)[:2]
        self.assertEqual((origin, tok), (cloud_auth.DEFAULT_CLOUD_ORIGIN, "tok-current"))

    def test_no_skill_manifest_names_a_retired_origin(self):
        offenders = []
        for m in (ROOT / "skills").glob("*/manifest.json"):
            cfg = json.loads(m.read_text()).get("config") or {}
            if cfg.get("AG2_CLOUD_ORIGIN") in cloud_auth.RETIRED_CLOUD_ORIGINS:
                offenders.append(str(m.relative_to(ROOT)))
        self.assertEqual(offenders, [])


class TestBaselessStoredCredentialIsProductions(unittest.TestCase):
    """A stored credential that names no origin (a pre-scoping cloud-auth.json, a metering env
    without endpoint) is a production credential: on a dev.ag2.space install it binds to the
    production Cloud, never to dev-sutando. An empty base for a NEW session stays the default."""

    def test_on_a_dev_instance_a_baseless_credential_never_reaches_dev_sutando(self):
        import importlib
        import tempfile
        dev, prod = "https://dev-sutando.ag2.space", "https://sutando.s.space"
        env = {"AGENT_MXID": "@a:dev.ag2.space", "SUTANDO_METERING_HEADERS": json.dumps({"Authorization": "Bearer sutk_m"})}
        try:
            with mock.patch.dict("os.environ", env, clear=True):
                ca = importlib.reload(cloud_auth)
                self.assertEqual((ca.DEFAULT_CLOUD_ORIGIN, ca.PRODUCTION_CLOUD_ORIGIN), (dev, prod))
                self.assertEqual(ca.normalize_base(""), dev, "a new session's default is this install's Cloud")
                self.assertEqual(ca.credential_base(""), prod)
                self.assertEqual(ca.credential_base(None), prod)
                self.assertEqual(ca.credential_base("https://sutando.ag2.ai/"), prod)
                self.assertEqual(ca.credential_base(dev + "/"), dev, "a credential that names dev stays dev's")
                self.assertEqual(ca._metering_env_auth(), (prod, "sutk_m"))
                with tempfile.TemporaryDirectory() as tmp:
                    ws = Path(tmp) / "ws"
                    (ws / "state" / "auth").mkdir(parents=True)
                    (ws / "state" / "auth" / "cloud-auth.json").write_text(json.dumps({"token": "sutk_f"}))
                    with mock.patch.object(ca.Path, "home", return_value=Path(tmp) / "home"):
                        found = list(ca._file_candidates(ws))
                self.assertEqual(found, [(prod, "sutk_f")])
                self.assertNotIn(dev, [o for o, _ in found])
        finally:
            importlib.reload(cloud_auth)


class TestDesktopFindsTheSessionOfItsPrimaryConnection(unittest.TestCase):
    """The desktop gives the core no AGENT_MXID and no AG2_CLOUD_ORIGIN, and stores its session under
    the key of the Cloud of the homeserver it signed in to. Signed in on dev.s.space, that is the dev
    Cloud's key; the engine must look there, through the install's primary connection, and may send
    that bearer to the dev Cloud. An s.space install keeps the production Cloud."""

    DEV = "https://dev-sutando.s.space"
    PROD = "https://sutando.s.space"

    def setUp(self):
        import tempfile
        import connections
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.connections = connections
        drop = ("AGENT_MXID", "AG2SPACE_USER_ID", "AG2_CLOUD_ORIGIN", "SUTANDO_PACKAGED",
                "SUTANDO_METERING_HEADERS", "SUTANDO_METERING_ENDPOINT")
        env = {k: v for k, v in cloud_auth.os.environ.items() if k not in drop}
        env["SUTANDO_APP_SUPPORT"] = str(self.tmp / "app-support")
        for p in (mock.patch.dict(cloud_auth.os.environ, env, clear=True),
                  mock.patch.object(cloud_auth.Path, "home", return_value=self.tmp / "home")):
            p.start()
            self.addCleanup(p.stop)

    def install(self, server):
        ws = self.tmp / server / "workspace"
        row = {"server": server, "instance": "", "gateway_url": f"https://chat.{server}/relay",
               "token_ref": self.connections.token_ref_for(""), "primary": True, "added_by": "env",
               "added_at": "2026-12-01T00:00:00Z", "verified": True, "server_source": "identity"}
        path = self.connections.record_path(ws)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"schema_version": self.connections.SCHEMA_VERSION, "connections": [row]}))
        self.assertEqual(self.connections.primary_server(ws), server)
        return ws

    def keychain(self, **sessions):
        return {cloud_auth.origin_vault_key(origin): tok for origin, tok in sessions.items()}.get

    def test_a_dev_install_reads_the_dev_session(self):
        ws = self.install("dev.s.space")
        get = self.keychain(**{self.DEV: "sutk_dev"})
        self.assertEqual(tuple(cloud_auth.read_cloud_auth(ws, keychain_get=get)), (self.DEV, "sutk_dev"))
        with mock.patch("workspace_default.resolve_workspace", return_value=ws):
            self.assertEqual(cloud_auth.resolve_cloud_origin(), self.DEV, "the no-argument form reads the same record")

    def test_the_dev_cloud_is_a_trusted_host(self):
        try:
            cloud_auth.check_trusted_base(self.DEV)
        except cloud_auth.CloudError as exc:
            self.fail(f"the dev Cloud was refused: {exc.code}")

    def test_an_s_space_install_keeps_the_production_cloud(self):
        ws = self.install("s.space")
        get = self.keychain(**{self.PROD: "sutk_prod", self.DEV: "sutk_dev"})
        self.assertEqual(tuple(cloud_auth.read_cloud_auth(ws, keychain_get=get)), (self.PROD, "sutk_prod"))
        self.assertEqual(tuple(cloud_auth.read_cloud_auth(ws, keychain_get=self.keychain(**{self.DEV: "sutk_dev"}))),
                         (None, None), "a dev session never serves a production install")
        with mock.patch("workspace_default.resolve_workspace", return_value=ws):
            self.assertEqual(cloud_auth.resolve_cloud_origin(), self.PROD)

    def test_an_identity_or_an_override_still_outranks_the_primary_connection(self):
        ws = self.install("dev.s.space")
        get = self.keychain(**{self.PROD: "sutk_prod", self.DEV: "sutk_dev"})
        with mock.patch.dict(cloud_auth.os.environ, {"AGENT_MXID": "@a:s.space"}):
            self.assertEqual(tuple(cloud_auth.read_cloud_auth(ws, keychain_get=get)), (self.PROD, "sutk_prod"))
        with mock.patch.dict(cloud_auth.os.environ, {"AG2_CLOUD_ORIGIN": self.PROD + "/"}):
            self.assertEqual(tuple(cloud_auth.read_cloud_auth(ws, keychain_get=get)), (self.PROD, "sutk_prod"))

    def test_no_connections_record_is_the_production_cloud_as_before(self):
        ws = self.tmp / "empty" / "workspace"
        get = self.keychain(**{self.PROD: "sutk_prod"})
        self.assertEqual(tuple(cloud_auth.read_cloud_auth(ws, keychain_get=get)), (self.PROD, "sutk_prod"))
        ws = self.install("dev.s.space")
        with mock.patch.object(self.connections, "primary_server", side_effect=RuntimeError("unreadable")):
            self.assertEqual(cloud_auth.resolve_cloud_origin(ws), self.PROD, "a failed read is no primary, not a crash")


class TestKeyDerivation(unittest.TestCase):
    def test_matches_desktop_host_keys(self):
        # cloud_session.rs origin_key_suffix: a drifted slug or FNV hash orphans every session.
        self.assertEqual(
            cloud_auth.origin_vault_key("https://sutando.ag2.space"),
            "AG2_CLOUD_TOKEN_HTTPS___SUTANDO_AG2_SPACE_F35E6C6AC0ABE4A4",
        )

    def test_injected_reader_and_signed_out_sentinel(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(cloud_auth.read_keychain_auth(get=lambda k: cloud_auth.SIGNED_OUT_SENTINEL), (None, None))
            self.assertEqual(cloud_auth.read_keychain_auth(get=lambda k: "sutk_x"), ("https://sutando.s.space", "sutk_x"))


class TestReadCloudAuthOrder(unittest.TestCase):
    """P1-11: under the desktop host the Keychain session outranks a leftover
    cloud-auth.json; elsewhere the file order is unchanged."""

    def _ws(self, tmp, token="sutk_file"):
        ws = Path(tmp) / "ws"
        (ws / "state" / "auth").mkdir(parents=True)
        (ws / "state" / "auth" / "cloud-auth.json").write_text(
            json.dumps({"apiBase": "https://sutando.ag2.space", "token": token}))
        return ws

    def test_file_wins_outside_the_desktop_host(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(cloud_auth.os.environ, {}, clear=False), \
                mock.patch.object(cloud_auth.Path, "home", return_value=Path(tmp) / "home"):
            cloud_auth.os.environ.pop("SUTANDO_PACKAGED", None)
            cloud_auth.os.environ.pop("SUTANDO_APP_SUPPORT", None)
            ws = self._ws(tmp)
            keychain = lambda: ("https://sutando.ag2.space", "sutk_keychain")  # noqa: E731
            self.assertEqual(cloud_auth.read_cloud_auth(ws, keychain_auth=keychain)[1], "sutk_file")

    def test_the_switch_is_the_marker_the_packaged_core_actually_carries(self):
        """Review of #4867 (Rui): SUTANDO_PACKAGED=1 reaches the sidecar only; the
        core's environment on a packaged install carries SUTANDO_APP_SUPPORT
        (verified with `ps eww` on the live core). The switch keys on that, the
        same variable channel_env_containment already treats as the host marker."""
        clean = {k: v for k, v in cloud_auth.os.environ.items() if k not in ("SUTANDO_PACKAGED", "SUTANDO_APP_SUPPORT")}
        with mock.patch.dict(cloud_auth.os.environ, clean, clear=True):
            self.assertFalse(cloud_auth.keychain_first())
        with mock.patch.dict(cloud_auth.os.environ, {**clean, "SUTANDO_APP_SUPPORT": "/Users/x/Library/Application Support/space.ag2.app"}, clear=True):
            self.assertTrue(cloud_auth.keychain_first())
        with mock.patch.dict(cloud_auth.os.environ, {**clean, "SUTANDO_APP_SUPPORT": "  "}, clear=True):
            self.assertFalse(cloud_auth.keychain_first(), "a blank-but-set value is not the host")
        with mock.patch.dict(cloud_auth.os.environ, {**clean, "SUTANDO_PACKAGED": "1"}, clear=True):
            self.assertTrue(cloud_auth.keychain_first(), "the sidecar's marker is still accepted")
        src = (Path(cloud_auth.__file__).parent / "channel_env_containment.py").read_text()
        self.assertIn('os.environ.get("SUTANDO_APP_SUPPORT")', src, "the two host markers must stay the same variable")

    def test_keychain_wins_under_the_desktop_host(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(cloud_auth.os.environ, {"SUTANDO_APP_SUPPORT": tmp}), \
                mock.patch.object(cloud_auth.Path, "home", return_value=Path(tmp) / "home"):
            ws = self._ws(tmp)
            keychain = lambda: ("https://sutando.ag2.space", "sutk_keychain")  # noqa: E731
            self.assertEqual(cloud_auth.read_cloud_auth(ws, keychain_auth=keychain)[1], "sutk_keychain")
            # Signed out in the Keychain (no session, or the sign-out sentinel): the
            # leftover file is not consulted; under the host it is only ever stale.
            calls = []
            def none():
                calls.append(1)
                return (None, None)
            cloud_auth.os.environ.pop("SUTANDO_METERING_HEADERS", None)
            self.assertEqual(cloud_auth.read_cloud_auth(ws, keychain_auth=none), (None, None))
            self.assertEqual(len(calls), 1)
            signed_out = lambda: cloud_auth.read_keychain_auth(get=lambda k: cloud_auth.SIGNED_OUT_SENTINEL)  # noqa: E731
            self.assertEqual(cloud_auth.read_cloud_auth(ws, keychain_auth=signed_out), (None, None))
            self.assertTrue((ws / "state" / "auth" / "cloud-auth.json").exists(), "the file is left alone, just not read")
            # The supervisor's metering env for a signed-in run is still honoured under the host.
            with mock.patch.dict(cloud_auth.os.environ, {
                "SUTANDO_METERING_HEADERS": json.dumps({"Authorization": "Bearer sutk_metering"}),
                "SUTANDO_METERING_ENDPOINT": "https://sutando.ag2.space/api/usage/v2"}):
                self.assertEqual(cloud_auth.read_cloud_auth(ws, keychain_auth=none),
                                 ("https://sutando.s.space", "sutk_metering"))


class TestSignedOutIsTerminalUnderTheHost(unittest.TestCase):
    """Review of #4871 (Rui): a sign-out marker on the current origin must end the
    lookup under the desktop host; the retired-origin carry-over and the bare
    pre-scoping key are older sessions."""

    def _store(self, **extra):
        cur = cloud_auth.origin_vault_key(cloud_auth.DEFAULT_CLOUD_ORIGIN)
        store = {cur: cloud_auth.SIGNED_OUT_SENTINEL, **extra}
        return store.get

    def test_the_retired_origin_key_does_not_serve_after_sign_out(self):
        retired = cloud_auth.origin_vault_key(cloud_auth.RETIRED_CLOUD_ORIGINS[0])
        get = self._store(**{retired: "sutk_OLD_retired"})
        with mock.patch.dict(cloud_auth.os.environ, {}, clear=False):
            cloud_auth.os.environ.pop("AG2_CLOUD_ORIGIN", None)
            self.assertEqual(cloud_auth.read_keychain_auth(get=get, signed_out_is_terminal=True), (None, None))
            # Outside the host the carry-over is still honoured (unchanged behaviour).
            self.assertEqual(cloud_auth.read_keychain_auth(get=get)[1], "sutk_OLD_retired")

    def test_the_bare_token_does_not_serve_after_sign_out(self):
        get = self._store(AG2_CLOUD_TOKEN="sutk_OLD_bare")
        with mock.patch.dict(cloud_auth.os.environ, {}, clear=False):
            cloud_auth.os.environ.pop("AG2_CLOUD_ORIGIN", None)
            self.assertEqual(cloud_auth.read_keychain_auth(get=get, signed_out_is_terminal=True), (None, None))
            self.assertEqual(cloud_auth.read_keychain_auth(get=get)[1], "sutk_OLD_bare")

    def test_read_cloud_auth_under_the_host_is_terminal_too(self):
        import tempfile
        retired = cloud_auth.origin_vault_key(cloud_auth.RETIRED_CLOUD_ORIGINS[0])
        store = {cloud_auth.origin_vault_key(cloud_auth.DEFAULT_CLOUD_ORIGIN): cloud_auth.SIGNED_OUT_SENTINEL,
                 retired: "sutk_OLD_retired", "AG2_CLOUD_TOKEN": "sutk_OLD_bare"}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(cloud_auth.os.environ, {"SUTANDO_PACKAGED": "1"}), \
                mock.patch.object(cloud_auth.Path, "home", return_value=Path(tmp) / "home"), \
                mock.patch.object(cloud_auth, "keychain_get", store.get):
            cloud_auth.os.environ.pop("AG2_CLOUD_ORIGIN", None)
            cloud_auth.os.environ.pop("SUTANDO_METERING_HEADERS", None)
            ws = Path(tmp) / "ws"
            (ws / "state" / "auth").mkdir(parents=True)
            (ws / "state" / "auth" / "cloud-auth.json").write_text(json.dumps({"token": "sutk_file"}))
            self.assertEqual(cloud_auth.read_cloud_auth(ws), (None, None))
            # A live session on the current origin still serves.
            store[cloud_auth.origin_vault_key(cloud_auth.DEFAULT_CLOUD_ORIGIN)] = "sutk_live"
            self.assertEqual(cloud_auth.read_cloud_auth(ws)[1], "sutk_live")


class TestStampedAccountIsNeverSwapped(unittest.TestCase):
    """#5261: once the desktop stamped the station for a user, a credential for another
    user (an older cloud-auth.json, the metering token) is refused, never returned."""

    BASE = "https://sutando.s.space"
    IDS = {"sutk_A": "u-A", "sutk_A2": "u-A", "sutk_B": "u-B"}

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.ws = self.tmp / "ws"
        (self.ws / "state" / "auth").mkdir(parents=True)
        env = {k: v for k, v in cloud_auth.os.environ.items()
               if k not in ("SUTANDO_PACKAGED", "SUTANDO_APP_SUPPORT", "SUTANDO_METERING_HEADERS", "AG2_CLOUD_ORIGIN")}
        self.store: dict = {}
        self.me_calls: list = []
        for p in (mock.patch.dict(cloud_auth.os.environ, env, clear=True),
                  mock.patch.object(cloud_auth.Path, "home", return_value=self.tmp / "home"),
                  mock.patch.object(cloud_auth, "keychain_get", side_effect=lambda k: self.store.get(k)),
                  mock.patch.object(cloud_auth, "cloud_request", side_effect=self._me),
                  mock.patch.object(cloud_auth, "_USER_IDS", {}, create=True)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._tmp.cleanup)

    def _me(self, base, token, method, path, **_):
        self.me_calls.append(token)
        if token not in self.IDS:
            raise cloud_auth.CloudError(0, "network", "down")
        return {"id": self.IDS[token]}

    def stamp(self, user):
        (self.ws / "state" / "station-core-stamp.json").write_text(json.dumps(
            {"version": 1, "has_station_entry": True, "cloud_user_id": user, "spawned_at": "2026-10-08T00:00:00Z"}))

    def file(self, token):
        (self.ws / "state" / "auth" / "cloud-auth.json").write_text(json.dumps({"apiBase": self.BASE, "token": token}))

    def keychain(self, token, key=None):
        self.store[key or cloud_auth.origin_vault_key(cloud_auth.DEFAULT_CLOUD_ORIGIN)] = token

    def metering(self, token):
        cloud_auth.os.environ["SUTANDO_METERING_HEADERS"] = json.dumps({"Authorization": f"Bearer {token}"})

    def test_a_stale_file_for_another_user_yields_to_the_stamped_users_keychain_key(self):
        self.stamp("u-A")
        self.file("sutk_B")
        self.keychain("sutk_A")
        self.assertEqual(cloud_auth.read_cloud_auth(self.ws), (self.BASE, "sutk_A"))

    def test_only_another_users_credential_is_refused_not_returned(self):
        self.stamp("u-A")
        self.file("sutk_B")
        auth = cloud_auth.read_cloud_auth(self.ws)
        self.assertEqual((tuple(auth), auth.refused, auth.stamp_user_id, auth.credential_user_ids),
                         ((None, None), "account_changed", "u-A", ("u-B",)))

    def test_the_metering_token_for_another_user_is_refused(self):
        self.stamp("u-A")
        cloud_auth.os.environ["SUTANDO_APP_SUPPORT"] = str(self.tmp)
        self.keychain(cloud_auth.SIGNED_OUT_SENTINEL)
        self.metering("sutk_B")
        auth = cloud_auth.read_cloud_auth(self.ws)
        self.assertEqual((tuple(auth), auth.refused), ((None, None), "account_changed"))
        self.metering("sutk_A")
        self.assertEqual(cloud_auth.read_cloud_auth(self.ws)[1], "sutk_A", "the stamped user's metering token serves")

    def test_under_the_host_the_keychain_key_for_the_stamped_user_is_preferred(self):
        self.stamp("u-A")
        cloud_auth.os.environ["SUTANDO_APP_SUPPORT"] = str(self.tmp)
        self.keychain("sutk_B")
        self.keychain("sutk_A", key="AG2_CLOUD_TOKEN")
        self.file("sutk_A2")
        self.assertEqual(cloud_auth.read_cloud_auth(self.ws)[1], "sutk_A", "the file is still never read under the host")

    def test_a_matching_user_is_unchanged(self):
        self.stamp("u-A")
        self.file("sutk_A")
        self.keychain("sutk_A2")
        auth = cloud_auth.read_cloud_auth(self.ws)
        self.assertEqual((tuple(auth), auth.refused), ((self.BASE, "sutk_A"), None))
        cloud_auth.read_cloud_auth(self.ws)
        self.assertEqual(self.me_calls, ["sutk_A"], "one /api/me per credential, then cached")

    def test_no_stamp_is_unchanged_and_makes_no_network_call(self):
        self.file("sutk_B")
        self.keychain("sutk_A")
        self.assertEqual(cloud_auth.read_cloud_auth(self.ws), (self.BASE, "sutk_B"))
        self.stamp(None)
        self.assertEqual(cloud_auth.read_cloud_auth(self.ws), (self.BASE, "sutk_B"))
        (self.ws / "state" / "auth" / "cloud-auth.json").unlink()
        self.store.clear()
        self.assertEqual(cloud_auth.read_cloud_auth(self.ws), (None, None))
        self.assertEqual(self.me_calls, [])

    def test_an_unconfirmable_credential_is_not_used(self):
        self.stamp("u-A")
        self.file("sutk_unknown")
        self.metering("sutk_unknown")
        auth = cloud_auth.read_cloud_auth(self.ws)
        self.assertEqual((tuple(auth), auth.refused, auth.credential_user_ids), ((None, None), "account_unverified", ()))
        self.assertEqual(self.me_calls, ["sutk_unknown"], "one token is checked once")
        self.assertEqual(cloud_auth.read_cloud_auth(self.ws, user_id=lambda b, t: None).refused, "account_unverified")

    def test_an_unreachable_credential_beside_another_users_reads_as_unverified(self):
        # The unchecked one may be the stamped user's, so "sign in again" would be the wrong remedy.
        self.stamp("u-A")
        self.file("sutk_B")
        self.metering("sutk_unreachable")
        auth = cloud_auth.read_cloud_auth(self.ws)
        self.assertEqual((tuple(auth), auth.refused), ((None, None), "account_unverified"))
        self.assertIn("try again", cloud_auth.refusal_message(auth))

    def test_a_dead_credential_beside_another_users_still_reads_as_changed(self):
        self.stamp("u-A")
        self.file("sutk_B")
        self.metering("sutk_dead")

        def me(base, token):
            if token == "sutk_dead":
                raise cloud_auth.CloudError(401, "unauthenticated")
            return "u-B"
        auth = cloud_auth.read_cloud_auth(self.ws, user_id=me)
        self.assertEqual((tuple(auth), auth.refused, auth.credential_user_ids),
                         ((None, None), "account_changed", ("u-B",)))

    def test_a_stamp_with_no_credential_at_all_is_plain_signed_out(self):
        self.stamp("u-A")
        auth = cloud_auth.read_cloud_auth(self.ws)
        self.assertEqual((tuple(auth), auth.refused), ((None, None), None))

    def test_an_injected_keychain_reader_is_one_candidate(self):
        self.stamp("u-A")
        self.file("sutk_B")
        self.assertEqual(cloud_auth.read_cloud_auth(self.ws, keychain_auth=lambda: (self.BASE, "sutk_A"))[1], "sutk_A")

    def test_one_token_on_an_unusable_base_is_still_tried_on_its_real_base(self):
        """Codex on #5263: deduping by token alone dropped the Keychain copy of a token first
        seen in a legacy file with a stale base, refusing a usable credential."""
        bases = []

        def me(base, token, method, path, **_):
            bases.append(base)
            cloud_auth.check_trusted_base(base)
            return {"id": "u-A"}

        cloud_auth.cloud_request.side_effect = me
        self.stamp("u-A")
        (self.ws / "state" / "auth" / "cloud-auth.json").write_text(
            json.dumps({"apiBase": "https://stale.test.invalid", "token": "synthetic-A"}))
        self.keychain("synthetic-A")
        auth = cloud_auth.read_cloud_auth(self.ws)
        self.assertEqual((tuple(auth), auth.refused), ((self.BASE, "synthetic-A"), None))
        self.assertEqual(bases, ["https://stale.test.invalid", self.BASE])

    def test_refusal_message_names_a_mismatch_and_a_temporary_failure_differently(self):
        changed = cloud_auth.CloudAuth(None, None, "account_changed", "u-A", ("u-B",))
        self.assertIn("u-B", cloud_auth.refusal_message(changed))
        self.assertIn("sign in again", cloud_auth.refusal_message(changed))
        unverified = cloud_auth.refusal_message(cloud_auth.CloudAuth(None, None, "account_unverified", "u-A"))
        self.assertIn("temporarily unavailable", unverified)
        self.assertIn("try again", unverified)
        self.assertNotIn("sign in", unverified)
        self.assertIsNone(cloud_auth.refusal_message(cloud_auth.CloudAuth(None, None)))
        self.assertIsNone(cloud_auth.refusal_message((None, None)))

    def test_only_an_unreachable_cloud_reads_as_unverified(self):
        self.stamp("u-A")
        self.file("sutk_dead")
        for exc, refused in ((cloud_auth.CloudError(401, "unauthenticated"), None),
                             (cloud_auth.CloudError(0, "untrusted_host"), None),
                             (cloud_auth.CloudError(429, "rate_limited"), "account_unverified"),
                             (cloud_auth.CloudError(503, "http_503"), "account_unverified"),
                             (OSError("reset"), "account_unverified")):
            def me(*a, exc=exc, **k):
                raise exc
            auth = cloud_auth.read_cloud_auth(self.ws, user_id=me)
            self.assertEqual((tuple(auth), auth.refused), ((None, None), refused), repr(exc))

    def test_credential_user_id_needs_an_id(self):
        cloud_auth.cloud_request.side_effect = lambda *a, **k: {"email": "x"}
        self.assertIsNone(cloud_auth.credential_user_id(self.BASE, "sutk_A"))
        cloud_auth.cloud_request.side_effect = lambda *a, **k: None
        self.assertIsNone(cloud_auth.credential_user_id(self.BASE, "sutk_A"))
        self.assertEqual(cloud_auth._USER_IDS, {})


class TestCloudRequest(unittest.TestCase):
    def test_refuses_untrusted_or_plaintext_hosts(self):
        for base in ("https://evil.example", "http://sutando.ag2.space", "https://u:p@sutando.ag2.space"):
            with self.assertRaises(cloud_auth.CloudError) as ctx:
                cloud_auth.cloud_request(base, "sutk_x", "GET", "/api/me")
            self.assertEqual(ctx.exception.code, "untrusted_host")

    def test_path_must_be_api(self):
        with self.assertRaises(ValueError):
            cloud_auth.cloud_request("https://sutando.ag2.space", "t", "GET", "https://evil/x")

    def _opener(self, response=None, error=None):
        opener = mock.MagicMock()
        if error:
            opener.open.side_effect = error
        else:
            opener.open.return_value.__enter__.return_value.read.return_value = response
        return mock.patch.object(cloud_auth.urllib.request, "build_opener", return_value=opener), opener

    def test_sends_bearer_and_json_body(self):
        patch, opener = self._opener(b'{"ok": true}')
        with patch:
            out = cloud_auth.cloud_request("https://sutando.ag2.ai", "sutk_x", "POST", "/api/skills/a/install", {"agentId": "@b"})
        self.assertEqual(out, {"ok": True})
        req = opener.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://sutando.s.space/api/skills/a/install")  # retired origin normalized
        self.assertEqual(req.get_header("Authorization"), "Bearer sutk_x")
        self.assertEqual(json.loads(req.data), {"agentId": "@b"})

    def test_http_error_carries_server_code(self):
        err = urllib.error.HTTPError("u", 402, "x", {}, io.BytesIO(b'{"error":"insufficient_credits","required":40}'))
        patch, _ = self._opener(error=err)
        with patch, self.assertRaises(cloud_auth.CloudError) as ctx:
            cloud_auth.cloud_request("https://sutando.ag2.space", "t", "POST", "/api/skills/a/install")
        self.assertEqual((ctx.exception.status, ctx.exception.code, ctx.exception.body["required"]), (402, "insufficient_credits", 40))

    def test_network_error(self):
        patch, _ = self._opener(error=urllib.error.URLError("down"))
        with patch, self.assertRaises(cloud_auth.CloudError) as ctx:
            cloud_auth.cloud_request("https://sutando.ag2.space", "t", "GET", "/api/me")
        self.assertEqual(ctx.exception.code, "network")



class TestCloudRequestEdges(unittest.TestCase):
    def test_insecure_test_host_allowed_only_when_opted_in(self):
        cloud_auth.check_trusted_base("http://127.0.0.1:9", frozenset({"127.0.0.1"}))

    def test_unreadable_error_body_timeout_and_decoding(self):
        err = urllib.error.HTTPError("u", 500, "x", {}, None)
        opener = mock.MagicMock()
        opener.open.side_effect = err
        with mock.patch.object(cloud_auth.urllib.request, "build_opener", return_value=opener), \
                mock.patch.object(err, "read", side_effect=OSError("closed")), \
                self.assertRaises(cloud_auth.CloudError) as ctx:
            cloud_auth.cloud_request("https://sutando.ag2.space", "t", "GET", "/api/me")
        self.assertEqual(ctx.exception.code, "http_500")

        opener.open.side_effect = TimeoutError()
        with mock.patch.object(cloud_auth.urllib.request, "build_opener", return_value=opener), \
                self.assertRaises(cloud_auth.CloudError) as ctx:
            cloud_auth.cloud_request("https://sutando.ag2.space", None, "GET", "/api/me")
        self.assertEqual(ctx.exception.detail, "request timed out")

        self.assertIsNone(cloud_auth._decode(b""))
        self.assertEqual(cloud_auth._decode(b"<html>"), {"detail": "<html>"})
        self.assertIsNone(cloud_auth._NoRedirect().redirect_request(None, None, 307, "", {}, "https://evil"))


class TestDesktopSessionKeyIsFound(unittest.TestCase):
    """The desktop stores the session under its own origin's key. With no env override, or an
    empty one, the reader probes that key first and pairs the token with the production origin."""

    KEY = "AG2_CLOUD_TOKEN_HTTPS___SUTANDO_S_SPACE_8755F5E0654F784B"

    def test_s_space_session_key_is_probed_first_and_found(self):
        self.assertEqual(cloud_auth.origin_vault_key("https://sutando.s.space"), self.KEY)
        store = {self.KEY: "sutk_desktop"}
        for env in ({}, {"AG2_CLOUD_ORIGIN": ""}):
            probed = []

            def get(key):
                probed.append(key)
                return store.get(key)

            with mock.patch.dict("os.environ", env, clear=True):
                self.assertEqual(cloud_auth.read_keychain_auth(get=get), ("https://sutando.s.space", "sutk_desktop"), env)
            self.assertEqual(probed[0], self.KEY, env)


if __name__ == "__main__":
    unittest.main()
