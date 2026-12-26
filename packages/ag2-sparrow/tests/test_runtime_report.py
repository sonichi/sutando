"""What a Codex or Antigravity connector reports of itself (runtime_report), through the bridge's heartbeat: the
model, the sign-in and the usage it knows, nothing it does not, and nothing secret. Connectors run against their
stubs under a throwaway HOME; no real account, Keychain or provider is touched.

Run:
    python3 packages/ag2-sparrow/tests/test_runtime_report.py
"""
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ, isolated_child_env  # noqa: E402

isolate_os_environ()

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
import test_antigravity_adapter as ta  # noqa: E402  (its hermetic env and Work)
import test_codex_connector as tc  # noqa: E402

_SANDBOX = tempfile.TemporaryDirectory()
for name in ("STATE", "TASK", "RESULT"):
    os.environ["AGENT_CONNECT_%s_DIR" % name] = str(Path(_SANDBOX.name) / name.lower())
os.environ.setdefault("REMOTE_TASK_URL", "https://gw.example/relay")
os.environ.setdefault("REMOTE_TASK_TOKEN", "dummy-secret")
os.environ["REMOTE_TASK_PROVIDER"] = "remote-gateway"
from ag2_sparrow import connect_bridge as cb, connect_common as cm, remote_gateway_bridge as rgb, runtime_report as rr  # noqa: E402

from ag2_sparrow.adapters.antigravity import agy_usage, antigravity_connector as gc, cli as agy_cli, gemini_key as gk  # noqa: E402
from ag2_sparrow.adapters.codex import codex_connector as cc, connect_cli as codex_cli  # noqa: E402

CONTRACTS = HERE.parents[3] / "contracts"
V2 = CONTRACTS / "quota_status.v2"
# The same bytes are pinned by the broker's own copy; change both or neither.
CONTRACT_HASHES = {
    "README.md": "7e5357e92ecc0246dd23c800bd3d002444138efffb4be2f1bf5c8625e6101579",
    "heartbeat.antigravity.json": "06d069c0e3969d34ec99c9e257c550279eaac761b3cd51ccd4d5fa6281204e8e",
    "heartbeat.codex.json": "c995d4c7cfc7bbcac9e28878e1872ceba28d9a29417c77a99373b468a511bde3",
    "heartbeat.signed-out.json": "051ff6431a92005743d0a6bbf86536b4a31637789c0d006f18bdb6eaf2c847dd",
    "response.antigravity.json": "2102b9589452bbd9ffa8deee254326e643486daaa9c6d8251c404381d1ec1c55",
    "response.codex.json": "9542e792813015e878c4cef38eb755b3b76d887fcf624193be28bde4254d1976",
    "response.signed-out.json": "fc7dad9c6bacd4c81eb5b0127efe498030f2672e982227ce8d9e7aadbcbac3f6",
    "schema.json": "5f159a8168dad709decb6547c5072190e7b171a909a57faef462360cd297bcd0",
}
AT = 1789999990
AGENT = "@agy-bot:s.space"


def setUpModule():
    ta.setUpModule()


def tearDownModule():
    ta.tearDownModule()


def validate(folder, block):
    """`block` against the contract's schema; the publish gate has no jsonschema, so there it is skipped,
    and the repository run (tests/ag2-sparrow-runtime-report.test.py) requires it in CI."""
    try:
        import jsonschema
    except ImportError:
        return
    schema = json.loads((CONTRACTS / folder / "schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(block)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "work"
        self.state = Path(str(self.root) + ".bridge") / "state"       # the agent's own bridge's, as installed
        for folder in (self.root / "tasks", self.root / "state", self.state):
            folder.mkdir(parents=True)
        self.reader = rr.Reader(lambda: self.state, clock=lambda: self.now)
        self.now = time.time()

    def blocks(self):
        return self.reader.blocks()

    def write(self, **fields):
        path = self.state / rr.FILE
        path.write_text(json.dumps({"v": 1, "runtime": "codex", "at": AT, "model": None, "plan": None, "email": None,
                                    "quota": None, **fields}), encoding="utf-8")
        path.chmod(0o600)
        return path


class Contract(Base):
    def test_contract_bytes_are_pinned(self):
        got = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(V2.iterdir())}
        self.assertEqual(got, CONTRACT_HASHES)

    def test_a_report_gives_exactly_the_blocks_of_each_fixture(self):
        self.now = AT + 10
        for case in ("antigravity", "codex", "signed-out"):
            want = json.loads((V2 / ("heartbeat.%s.json" % case)).read_text(encoding="utf-8"))
            q, p = want["quota_status"], want.get("runtime_profile")
            self.write(runtime=q["provider"], quota={k: q[k] for k in ("status", "checked_at", "windows")},
                       **({"model": {"id": p["model"]["id"], "name": p["model"]["display_name"]},
                           "plan": (p["plan"] or {}).get("name"), "email": p["identity"]["email"]} if p else {}))
            self.assertEqual((self.blocks()[0], self.blocks()[1]), (p, q), case)
            validate("quota_status.v2", q)
            if p:
                validate("runtime_profile.v1", p)


class Reading(Base):
    MODEL = {"id": "gpt-5.5", "name": "GPT-5.5"}

    def test_what_is_not_known_is_left_out(self):
        self.write(model=self.MODEL)
        block = self.blocks()[0]
        self.assertEqual((block["plan"], "identity" in block, self.blocks()[1]), (None, False, None))
        self.write(email="owner@example.com", plan="ChatGPT Pro")
        self.assertIsNone(self.blocks()[0], "a profile must name its model")

    def test_an_unusable_window_is_dropped_and_never_a_zero(self):
        good = {"label": "7-day", "used_pct": 63, "resets_at": None}
        bad = [None, {}, {"label": "a"}, dict(good, label="b", used_pct=None), dict(good, label="c", used_pct=True),
               dict(good, label=""), dict(good, label="d", used_pct=float("nan")), dict(good, label="e\nf"),
               dict(good, label="over", resets_at=self.now - 1)]
        self.write(quota={"status": "ok", "checked_at": self.now, "windows": bad + [good, good]})
        self.assertEqual(self.blocks()[1]["windows"], [dict(good, used_pct=63.0)])
        self.write(quota={"status": "ok", "checked_at": self.now, "windows": None})
        self.assertEqual(self.blocks()[1]["windows"], [], "signed in, usage not known")

    def test_old_unknown_or_broken_reports_say_nothing(self):
        fresh = {"status": "ok", "checked_at": self.now, "windows": []}
        self.write(quota=dict(fresh, checked_at=self.now - rr.QUOTA_MAX_AGE_S))
        self.assertIsNone(self.blocks()[1])
        self.write(quota=dict(fresh, status="fine"))
        self.assertIsNone(self.blocks()[1])
        path = self.write(model=self.MODEL, runtime="Not A Name", quota=fresh)
        self.assertEqual((self.blocks()[0], self.blocks()[1]), (None, None))
        for text in ("", "[]", "{", "null", json.dumps({"v": 2, "runtime": "codex"})):
            path.write_text(text, encoding="utf-8")
            self.assertEqual((self.blocks()[0], self.blocks()[1]), (None, None), text)
        path.unlink()
        self.assertEqual((self.blocks()[0], self.blocks()[1]), (None, None))

    @unittest.skipIf(os.name == "nt", "POSIX modes")
    def test_a_link_or_a_file_others_can_read_is_not_read(self):
        path = self.write(model=self.MODEL)
        self.assertIsNotNone(self.blocks()[0])
        path.chmod(0o644)
        self.assertIsNone(self.blocks()[0])
        path.chmod(0o600)
        path.rename(self.tmp / "elsewhere.json")
        path.symlink_to(self.tmp / "elsewhere.json")
        self.assertIsNone(self.blocks()[0])

    def test_the_writers_file_is_private_and_an_unwritable_one_costs_nothing(self):
        rr.Report(self.state, "codex").tell_model("gpt-5.5", "GPT-5.5")
        self.assertEqual((self.state / rr.FILE).stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.blocks()[0]["model"]["id"], "gpt-5.5")
        logged = []
        rr.Report(self.root / "nowhere", "codex", lambda *a: logged.append(a)).tell_model("gpt-5.5")
        self.assertEqual((logged, (self.root / "nowhere").exists()), ([], False), "no bridge of its own: no report")
        with mock.patch.object(os, "replace", side_effect=OSError):
            rr.Report(self.state, "codex", lambda *a: logged.append(a)).tell_model("gpt-6")
        self.assertEqual((len(logged), self.blocks()[0]["model"]["id"]), (1, "gpt-5.5"))
        report = rr.Report(self.state, "codex")
        report.tell_model("gpt-5.5")
        with mock.patch.object(os, "replace", side_effect=OSError):
            report.tell_model("gpt-6")
        report.tell_model("gpt-6")
        self.assertEqual(self.blocks()[0]["model"]["id"], "gpt-6", "a write that failed is made up for at once")

    def test_the_length_of_a_window_in_words(self):
        self.assertEqual([rr.span(m) for m in (300, 10080, 1440, 90, 0, -5, None, True, 2.5)],
                         ["5-hour", "7-day", "1-day", "90-minute", None, None, None, None, None])

    def test_an_address_nobody_confirmed_for_a_month_is_not_sent(self):
        self.write(model=self.MODEL, email="owner@example.com", plan="ChatGPT Pro", at=int(self.now - 30 * 86400))
        self.assertNotIn("identity", self.blocks()[0] or {})

    def test_an_address_other_facts_refreshed_but_nobody_confirmed_is_not_sent(self):
        report = rr.Report(self.state, "codex", clock=lambda: self.now)
        report.tell_model("gpt-5.5")
        report.tell_signin(rr.OK, email="owner@example.com")
        self.assertEqual(self.blocks()[0]["identity"], {"email": "owner@example.com"})
        self.now += 2 * 86400
        report.tell_model("gpt-5.4")                                    # the file is written again, the sign-in is not told
        self.assertNotIn("identity", self.blocks()[0])
        report.tell_signin(rr.OK, email="owner@example.com")            # the next confirmation
        self.assertEqual(self.blocks()[0]["identity"], {"email": "owner@example.com"})

    def test_an_account_that_is_gone_is_taken_back_whatever_the_model_is_called(self):
        report = rr.Report(self.state, "codex")
        report.tell_model("gpt-5.5")
        report.tell_signin(rr.OK, email="owner@example.com")
        self.assertEqual(self.blocks()[0]["identity"], {"email": "owner@example.com"})
        report.tell_model("openai/gpt-oss:20b")
        report.switched(rr.NOT_LOGGED_IN)
        self.assertIsNotNone(self.blocks()[0], "no block: a server that keeps the last one keeps the address")
        self.assertNotIn("identity", self.blocks()[0])
        validate("runtime_profile.v1", self.blocks()[0])

    def test_an_address_dated_ahead_of_the_clock_is_not_sent(self):
        self.write(model=self.MODEL, email="owner@example.com", at=int(self.now), signin_at=int(self.now + 30 * 86400))
        self.assertNotIn("identity", self.blocks()[0])

    def test_usage_dated_ahead_of_the_clock_is_not_sent(self):
        self.write(model=self.MODEL, at=int(self.now), quota={"status": "ok", "checked_at": int(self.now + 30 * 86400),
                                                            "windows": [{"label": "7-day", "used_pct": 5, "resets_at": None}]})
        self.assertIsNone(self.blocks()[1])

    def test_an_address_dated_a_few_seconds_ahead_is_still_sent(self):
        self.write(model=self.MODEL, email="owner@example.com", at=int(self.now), signin_at=int(self.now + 20))
        self.assertEqual(self.blocks()[0]["identity"], {"email": "owner@example.com"})

    def _env(self, value):
        return mock.patch.dict(os.environ, {} if value is None else {rr.SWITCH: value}, clear=False)

    def _told(self):
        report = rr.Report(self.state, "codex", clock=lambda: self.now)
        report.tell_model("gpt-5.5")
        report.tell_signin(rr.OK, email="owner@example.com", scope="same")
        return report

    def test_the_report_is_on_by_default_and_carries_both_blocks(self):
        os.environ.pop(rr.SWITCH, None)
        self._told()
        profile, quota = self.blocks()
        self.assertEqual(profile["identity"], {"email": "owner@example.com"})
        self.assertIsNotNone(quota)

    def assert_nothing(self, runtime="codex"):
        """Nothing of the account on this computer, and blocks that replace what a broker holds, naming nobody."""
        kept = json.loads((self.state / rr.FILE).read_text(encoding="utf-8"))
        self.assertEqual({k: v for k, v in kept.items() if k != "at"}, {"v": 1, "runtime": runtime, "off": True})
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), sorted({rr.FILE, rr.SETTING} & {
            p.name for p in self.state.iterdir()}), "no half-written copy")
        profile, quota = self.blocks()
        self.assertEqual(profile, {"v": 1, "reported_at": int(self.now), "switch_options": [], "plan": None, "workers": [],
                                   "model": {"id": "unknown", "display_name": "Not reported", "runtime": runtime}})
        self.assertEqual(quota, {"v": 2, "provider": runtime, "status": "ok", "checked_at": int(self.now), "windows": []})
        validate("runtime_profile.v1", profile)
        validate("quota_status.v2", quota)

    def test_the_variable_turns_it_off_whatever_the_setting_says(self):
        rr.set_on(self.state, "codex", True)
        for value in ("off", "0", "false", "no", "OFF"):
            with self.subTest(value), self._env(value):
                self._told()
                self.assert_nothing()

    def test_the_variable_turns_it_on_over_the_setting_and_an_unknown_word_leaves_the_setting(self):
        rr.set_on(self.state, "codex", False)
        with self._env("on"):
            self._told()
            self.assertEqual(self.blocks()[0]["identity"], {"email": "owner@example.com"})
        with self._env("perhaps"):
            self._told()
            self.assert_nothing()

    def test_turned_off_while_both_run_takes_the_report_away_at_once_and_needs_no_restart(self):
        report = rr.Report(self.state, "codex", clock=lambda: self.now)
        report.tell_model("gpt-5.5")
        report.tell_signin(rr.OK, email="owner@example.com", windows=[rr.window("5-hour", 40, None)])
        (self.state / (rr.FILE + ".tmp")).write_text('{"email": "owner@example.com"')
        self.assertIsNotNone(self.blocks()[0]["identity"])
        rr.set_on(self.state, "codex", False)
        self.assert_nothing()
        self.now += 120
        report.tell_signin(rr.OK, email="new@example.com", windows=[rr.window("5-hour", 41, None)])
        self.assert_nothing()
        rr.set_on(self.state, "codex", True)
        self.assertNotIn("identity", self.blocks()[0], "on again names nobody before the connector's next word")
        report.tell_signin(rr.OK, email="new@example.com", windows=[rr.window("5-hour", 41, None)])
        self.assertEqual(self.blocks()[0]["identity"], {"email": "new@example.com"})

    def test_turned_off_while_the_connector_writes_leaves_nothing(self):
        from ag2_sparrow import detached_login
        write = detached_login.write_private

        def late(path, data):
            rr.set_on(self.state, "codex", False)
            write(path, data)
        with mock.patch.object(detached_login, "write_private", late):
            self._told()
        self.assert_nothing()

    def test_a_report_left_by_a_connector_that_no_longer_runs_is_taken_away_by_the_bridge(self):
        self.write(model=self.MODEL, email="owner@example.com")
        (self.state / rr.SETTING).write_text('{"v": 1, "on": false}')
        (self.state / rr.SETTING).chmod(0o600)
        self.assertNotIn("identity", self.blocks()[0])
        self.assert_nothing()

    def test_a_setting_that_cannot_be_read_counts_as_off(self):
        path = self.state / rr.SETTING
        for text, mode in (("", 0o600), ("[]", 0o600), ('{"on": "yes"}', 0o600), ('{"on": true}', 0o644)):
            with self.subTest(text, mode=mode):
                path.write_text(text)
                path.chmod(mode)
                self._told()
                self.assert_nothing()

    def test_what_cannot_be_taken_away_is_said_and_never_sent(self):
        self._told()
        said, report = [], rr.Report(self.state, "codex", log=lambda *a: said.append(a))
        with mock.patch.object(rr, "clear", side_effect=OSError):
            out = []
            self.assertEqual(rr.command(self.state, "codex", "off", out.append), 1)
            self.assertIn("could not be recorded, or the old report not removed", json.loads(out[0])["error"])
            report.tell_model("gpt-6")
            self.assertNotIn("identity", self.blocks()[0])
        self.assertEqual(said[-1], ("runtime report not cleared:", "OSError"))

    def test_the_verb_prints_the_choice(self):
        for wanted, on in ((None, True), ("off", False), (None, False), ("on", True)):
            out = []
            self.assertEqual(rr.command(self.state, "codex", wanted, out.append), 0)
            self.assertEqual(json.loads(out[0]), {"on": on})

    def test_a_new_connector_takes_away_what_another_runtime_left_before_its_first_word(self):
        left = {"at": int(self.now), "model": {"id": "gpt-5.5", "name": "GPT-5.5"}, "email": "owner@example.com",
                "signin_at": int(self.now), "quota": {"status": "ok", "checked_at": int(self.now), "windows": [
                    {"label": "5-hour", "used_pct": 40.0, "resets_at": None}]}}
        for old, new in (("codex", "antigravity"), ("antigravity", "codex")):
            with self.subTest(new=new):
                self.write(runtime=old, **left)
                self.assertIsNotNone(self.blocks()[0], "the old one is read until then")
                rr.Report(self.state, new)
                self.assertEqual(self.blocks(), (None, None))

    def test_a_connector_started_again_keeps_its_own_report(self):
        self.write(runtime="codex", at=int(self.now), model={"id": "gpt-5.5", "name": "GPT-5.5"})
        rr.Report(self.state, "codex")
        self.assertEqual(self.blocks()[0]["model"]["id"], "gpt-5.5")

    def _connect(self, command):
        """The shared installer's wiring of this state folder for the runtime `command` installs."""
        from ag2_sparrow import connect_bridge as cb, connect_common as cm
        cfg = {"BRIDGE_STATE_DIR": str(self.state)}
        with mock.patch.object(cm, "work_root", return_value=str(self.root)), \
                mock.patch.object(cb, "launch_env", return_value=({}, "")), \
                mock.patch.object(cb, "bridge_owner", return_value=None), \
                mock.patch.object(cm, "pending_start", return_value=None), \
                mock.patch.object(cb, "_declare", return_value=""):
            return cb.wire_bridge(cfg, command, None)

    def test_connecting_the_state_folder_for_another_runtime_removes_the_report_and_the_same_runtime_keeps_it(self):
        path = self.write(runtime="codex", at=int(self.now), model={"id": "gpt-5.5", "name": "GPT-5.5"})
        self.assertEqual(self._connect("ag2-sparrow-codex-local"), "")
        self.assertTrue(path.exists(), "connected again for the same runtime")
        for command in ("ag2-sparrow-openclaw", "ag2-sparrow-antigravity-local"):
            with self.subTest(command):
                path = self.write(runtime="codex", at=int(self.now), model={"id": "gpt-5.5", "name": "GPT-5.5"})
                self.assertEqual(self._connect(command), "")
                self.assertFalse(path.exists())

    def test_an_address_confirmed_at_every_turn_is_still_sent_on_the_second_day(self):
        report = rr.Report(self.state, "antigravity", clock=lambda: self.now)
        for turn in range(4):                       # one turn every 20 hours, told as report_turn does
            with self.subTest(turn=turn):
                report.tell_model("gemini-3.8-flash")
                report.tell_signin(rr.OK, email="owner@example.com", scope="same")
                self.assertEqual(self.blocks()[0].get("identity"), {"email": "owner@example.com"})
            self.now += 20 * 3600

    def test_an_account_is_taken_back_also_when_nothing_of_the_models_id_can_be_kept(self):
        for mid in ("\u6a21\u578b", "x[y"):
            with self.subTest(mid):
                report = rr.Report(self.state, "codex")
                report.tell_model(mid)
                report.switched(rr.NOT_LOGGED_IN)
                self.assertIsNotNone(self.blocks()[0])
                validate("runtime_profile.v1", self.blocks()[0])

    def test_the_second_turn_a_minute_later_or_a_day_later_keeps_the_address_for_a_day(self):
        report = rr.Report(self.state, "antigravity", clock=lambda: self.now)
        for gap in (10, 70, 2 * 86400):             # seconds since the last turn
            with self.subTest(gap=gap):
                report.tell_model("gemini-3.8-flash")
                report.tell_signin(rr.OK, email="owner@example.com", scope="same")
                self.now += gap
                report.tell_model("gemini-3.8-flash")
                report.tell_signin(rr.OK, email="owner@example.com", scope="same")
                self.assertEqual(self.blocks()[0].get("identity"), {"email": "owner@example.com"})

    def test_an_address_is_not_sent_a_day_after_a_turn_that_confirmed_it(self):
        report = rr.Report(self.state, "antigravity", clock=lambda: self.now)
        report.tell_model("gemini-3.8-flash")
        report.tell_signin(rr.OK, email="owner@example.com", scope="same")
        self.now += 86400 + 5
        self.assertNotIn("identity", self.blocks()[0])


class Bridge(Base):
    def setUp(self):
        super().setUp()
        for name, value in (("_STATE", self.state), ("_heartbeat_retry_at", 0.0), ("_last_heartbeat_at", 0.0),
                            ("_last_core_health", None), ("_runtime_profile_refused_until", 0.0),
                            ("_runtime_profile_checked_at", 0.0), ("_runtime_profile_sent", None),
                            ("_quota_v2_refused_until", 0.0), ("_HEALTH_COMMAND", None),
                            ("TASKS_DIR", self.root / "tasks")):
            p = mock.patch.object(rgb, name, value)
            p.start()
            self.addCleanup(p.stop)

    def beat(self, refuse=lambda body: 0, force=True):
        self.sent = []

        def req(method, path, body, timeout=None):
            self.sent.append(json.loads(json.dumps(body)))
            if refuse(body):
                raise urllib.error.HTTPError("u", refuse(body), "bad", {}, io.BytesIO(b""))
            return {}
        with mock.patch.object(rgb, "_health_snapshot", return_value=None), mock.patch.object(rgb, "_req", req), \
                mock.patch.object(rgb, "_log"):
            return self.sent[-1] if rgb._post_heartbeat(set(), force=force) else None

    def report(self, used=40.0):
        self.write(model=Reading.MODEL, email="owner@example.com", at=int(time.time()), quota={
            "status": "ok", "checked_at": time.time(), "windows": [{"label": "7-day", "used_pct": used, "resets_at": None}]})

    def test_the_beat_carries_both_blocks_and_leaves_v1_alone(self):
        self.report()
        body = self.beat()
        self.assertEqual(body["runtime_profile"]["identity"], {"email": "owner@example.com"})
        self.assertEqual(body["quota_status"]["windows"][0]["used_pct"], 40.0)
        self.assertLessEqual({"runtime_profile.v1", "quota_status.v2"}, set(body["capabilities"]))
        self.assertNotIn("quota_status.v1", body["capabilities"])
        self.assertNotIn("health", body, "no health row is made up to carry it")

    def test_with_no_report_the_beat_is_as_before(self):
        body = self.beat()
        self.assertFalse({"runtime_profile", "quota_status"} & set(body))
        self.assertFalse({"runtime_profile.v1", "quota_status.v2"} & set(body["capabilities"]))

    class ClaudeLocal:
        """The reader of a bridge that serves a claude-local job: `config()` names the job, the call its profile."""

        def __init__(self, profile=None):
            self.profile = profile

        def config(self):
            return {"job": "claude-local"}

        def __call__(self):
            return self.profile

    def test_a_report_left_by_another_runtime_is_never_read_by_a_bridge_that_serves_a_claude_local_agent(self):
        self.report()                                       # a Codex connector's file, left in the state dir
        for name, reader in (("its own reader gives nothing", self.ClaudeLocal()),
                             ("its own reader gives a profile", self.ClaudeLocal({"v": 1, "model": {"id": "claude-x"}}))):
            with self.subTest(name), mock.patch.object(rgb, "_RUNTIME_PROFILE_READER", reader):
                profile, quota = rgb._runtime_blocks()
                self.assertIsNone(quota)
                self.assertNotEqual((profile or {}).get("model", {}).get("id"), "gpt-5.5")
                self.assertNotIn("identity", profile or {})

    def test_a_claude_local_agent_is_not_turned_into_a_report_reader_while_its_profile_is_refused(self):
        self.report()
        with mock.patch.object(rgb, "_RUNTIME_PROFILE_READER", self.ClaudeLocal()), \
                mock.patch.object(rgb, "_runtime_profile_refused_until", time.time() + 600):
            self.assertEqual(rgb._runtime_blocks(), (None, None))

    def test_a_codex_agent_still_carries_its_usage_while_its_profile_is_refused(self):
        self.report()
        with mock.patch.object(rgb, "_runtime_profile_refused_until", time.time() + 600):
            profile, quota = rgb._runtime_blocks()
        self.assertIsNone(profile)
        self.assertEqual(quota["windows"][0]["used_pct"], 40.0)

    def test_an_injected_core_reader_reads_no_connector_report(self):
        self.assertIsNone(rgb._runtime_report_reader({"_SUTANDO_RUNTIME_PROFILE_READER": None}))
        self.assertIsInstance(rgb._runtime_report_reader({}), rr.Reader)
        self.report()
        with mock.patch.object(rgb, "_RUNTIME_REPORT_READER", None):
            self.assertNotIn("quota_status", self.beat())

    def test_a_broker_that_refuses_v2_gets_the_beat_and_the_profile_without_it(self):
        self.report()
        body = self.beat(lambda b: 422 if "quota_status" in b else 0)
        self.assertEqual((len(self.sent), "quota_status" in body, "runtime_profile" in body), (2, False, True))
        self.assertNotIn("quota_status.v2", body["capabilities"])
        self.beat(lambda b: 422 if "quota_status" in b else 0)
        self.assertEqual(len(self.sent), 1, "held back")

    def test_usage_that_moved_sends_the_beat_early(self):
        self.report()
        self.beat()
        rgb._runtime_profile_checked_at = 0.0
        self.assertIsNone(self.beat(force=False))
        self.report(used=41.0)
        rgb._runtime_profile_checked_at = 0.0
        self.assertEqual(self.beat(force=False)["quota_status"]["windows"][0]["used_pct"], 41.0)

    def test_a_broken_reader_never_costs_the_beat(self):
        for boom in (mock.Mock(side_effect=OSError), mock.Mock(return_value=({"pad": "x" * 9000},) * 2)):
            with mock.patch.object(rgb, "_RUNTIME_REPORT_READER", mock.Mock(blocks=boom)):
                self.assertIsNotNone(self.beat())


# The connector's module with two seams a temp HOME does not reach: its lock's home, and the Keychain.
AS_LAUNCHED = ("import runpy, sys; from ag2_sparrow import holder_lock; holder_lock._home = lambda: %r\n"
               "from ag2_sparrow.adapters.antigravity import gemini_key; gemini_key.SECURITY = '/usr/bin/false'\n"
               "sys.argv = sys.argv[1:]; runpy.run_module(sys.argv[0], run_name='__main__')")
ONE_BEAT = """import json
from ag2_sparrow import remote_gateway_bridge as rgb
rgb._health_snapshot = lambda *a, **k: None
rgb._req = lambda method, path, body, timeout=None: print("BEAT " + json.dumps(body)) or {}
rgb._post_heartbeat(set(), force=True)
"""


class Installed(unittest.TestCase):
    """The owner's choice in an installed agent: the real connector with the environment and arguments its launcher
    builds, and the bridge with the environment of the unit, and of the declaration, its install writes."""

    ADDRESS = "owner@example.com"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "home"
        self.home.mkdir()
        self.shell = isolated_child_env(HOME=str(self.home))
        p = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        p.start()
        self.addCleanup(p.stop)
        self.turns = 0

    def job(self, name):
        """The adapter `name` installed for an agent of its own: (its cli, its job, its recorded config)."""
        cli = {"codex": codex_cli, "antigravity": agy_cli}[name]
        root, stub = self.home / name / "work", self.home / name / "bin"
        for folder in (root / "tasks", root / "results", root / "state" / "threads", root / "workspace", stub):
            folder.mkdir(parents=True)
        token = self.home / name / ".env"
        token.write_text("REMOTE_TASK_TOKEN=https://gw.example/relay|made-up\nAGENT_MXID=%s\n" % AGENT)
        token.chmod(0o600)
        cfg = {"ROOT": str(root), "INBOX_DIR": str(root / "tasks"), "RESULTS_DIR": str(root / "results"), "AGENT_ID": AGENT,
               "BRIDGE": cb.UNIT, "TOKEN_ENV_FILE": str(token), "BRIDGE_STATE_DIR": str(cb.bridge_home(root) / "state")}
        exe = stub / "agent"
        script = Path(cc.__file__).with_name("stub_app_server.py") if name == "codex" else ta.STUB
        exe.write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, script))
        exe.chmod(0o755)
        if name == "codex":
            home = self.home / "codex-home"
            home.mkdir()
            (home / "stub-account").write_text(self.ADDRESS)
            (home / "stub-limits").write_text("ok")
            (home / "auth.json").write_text('{"tokens": {"account_id": "made-up"}}')
            cfg.update(CODEX=str(exe), CODEX_HOME=str(home))
        else:
            (self.home / "signed-in").write_text("")
            (self.home / "account").write_text(self.ADDRESS)
            (self.home / "models").write_text("")       # this agy names its models
            cfg.update(ACP_COMMAND=str(exe), CWD=str(root / "workspace"))
        job, why = cm.agent_job(cli.LOCAL, AGENT)
        self.assertEqual(why, "")
        path = cm.config_path(job)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(cm.render_config(job, cfg))
        path.chmod(0o600)
        self.install(cli, cfg)
        return cli, job, cfg

    def install(self, cli, cfg, *flags):
        """What an install, a reinstall or an update does about the choice, then the wiring of the state folder."""
        ap = cli.argparse.ArgumentParser()
        cli.session_options(ap)
        self.assertEqual(cb.report_choice(ap.parse_args(list(flags)), cfg, cli.COMMAND)(cfg["ROOT"]), "")
        cb.bridge_state(cfg).mkdir(parents=True, exist_ok=True)
        rr.drop_other_runtimes(cb.bridge_state(cfg), cli.COMMAND)

    def turn(self, cli, job):
        """One turn of the connector, started as the launcher starts it from a shell where the variable says off."""
        cfg, why = cm.load_config(job)
        self.assertEqual(why, "")
        self.turns += 1
        name = "task-%d" % self.turns
        (Path(cfg["INBOX_DIR"]) / (name + ".txt")).write_text(ta.task_text(name, "hello"), encoding="utf-8")
        argv = cli.connector_argv(cfg, cfg["ROOT"], 9)
        at = argv.index("--held")
        argv = [argv[0], "-c", AS_LAUNCHED % str(self.home), *argv[2:at], *argv[at + 3:], "--once", "1", "--poll", "0.05"]
        env = cli.child_env(cfg, dict(self.shell, SPARROW_RUNTIME_REPORT="off"))
        self.assertNotIn(rr.SWITCH, env, "the launcher does not pass it on: the setting must do without")
        r = subprocess.run(argv, env=env, cwd=cfg["ROOT"], capture_output=True, text=True, timeout=120)
        self.assertTrue((Path(cfg["RESULTS_DIR"]) / (name + ".txt")).exists(), r.stdout + r.stderr)

    def beats(self, job):
        """One heartbeat of the bridge as its unit runs it, as its launchd agent does, and as a declared one runs."""
        cfg, _ = cm.load_config(job)
        launch, why = cb.launch_env(cfg)
        self.assertEqual(why, "")
        envs = []
        for macos in (False, True):
            with mock.patch.object(cm, "is_macos", return_value=macos), \
                    mock.patch.object(cm, "console_script", return_value="/bin/ag2-sparrow"):
                text, why = cm.render_supervisor(cb.bridge_shape(job), launch)
                self.assertEqual(why, "")
                envs.append({**self.shell, **cm.unit_environ(text)})
        envs.append(cb.seat_child_env(launch, dict(self.shell, SPARROW_RUNTIME_REPORT="off")))
        for env in envs:
            self.assertNotIn(rr.SWITCH, env)
            self.assertEqual(env["AGENT_CONNECT_STATE_DIR"], cfg["BRIDGE_STATE_DIR"])
            env.update(PYTHONPATH=str(HERE.parents[1]), REMOTE_TASK_URL="https://gw.example/relay",
                       REMOTE_TASK_TOKEN="made-up")
            r = subprocess.run([sys.executable, "-c", ONE_BEAT], env=env, capture_output=True, text=True, timeout=120)
            sent = [json.loads(x[5:]) for x in r.stdout.splitlines() if x.startswith("BEAT ")]
            self.assertEqual(len(sent), 1, r.stdout + r.stderr)
            yield sent[0]

    def assert_silent(self, name, job):
        cfg, _ = cm.load_config(job)
        for path in Path(cfg["BRIDGE_STATE_DIR"]).rglob("*"):
            if path.is_file():
                self.assertNotIn(self.ADDRESS.encode(), path.read_bytes(), path.name)
        for body in self.beats(job):
            self.assertNotIn(self.ADDRESS, json.dumps(body))
            self.assertEqual(body["runtime_profile"]["model"], {"id": "unknown", "display_name": "Not reported",
                                                               "runtime": name})
            self.assertEqual((body["runtime_profile"]["plan"], body["quota_status"]["windows"]), (None, []))

    def set(self, cli, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["runtime-report", "--agent", AGENT, *argv]), 0)
        return json.loads(out.getvalue())["on"]

    def test_the_owners_choice_reaches_both_processes_and_outlives_a_restart_and_an_update(self):
        for name in ("codex", "antigravity"):
            with self.subTest(name):
                cli, job, cfg = self.job(name)
                self.assertTrue(self.set(cli), "on by default")
                self.turn(cli, job)
                for body in self.beats(job):
                    self.assertEqual(body["runtime_profile"]["identity"], {"email": self.ADDRESS})
                self.assertFalse(self.set(cli, "--set", "off"))
                self.assert_silent(name, job)
                self.turn(cli, job)                 # both started again
                self.assert_silent(name, job)
                self.install(cli, cfg)              # an update, a repair: no flag
                self.turn(cli, job)
                self.assert_silent(name, job)
                self.assertTrue(self.set(cli, "--set", "on"))
                self.turn(cli, job)
                self.assertEqual({(b["runtime_profile"].get("identity") or {}).get("email") for b in self.beats(job)},
                                 {self.ADDRESS})

    def test_an_install_that_turns_it_off_never_writes_the_address(self):
        for name in ("codex", "antigravity"):
            with self.subTest(name):
                cli, job, cfg = self.job(name)
                self.install(cli, cfg, "--no-runtime-report")
                self.turn(cli, job)
                self.assert_silent(name, job)
                self.assertIn("off: no model", cb.report_line(cfg))
                self.install(cli, cfg, "--runtime-report")
                self.assertIn("on: the model", cb.report_line(cfg))

    def test_a_choice_that_cannot_be_recorded_stops_the_install_and_a_missing_job_the_verb(self):
        cfg = {"ROOT": str(self.home / "work"), "BRIDGE_STATE_DIR": str(self.home / "file" / "state")}
        (self.home / "file").write_text("")
        why = cb.report_choice(mock.Mock(runtime_report="off"), cfg, codex_cli.COMMAND)(cfg["ROOT"])
        self.assertIn("--runtime-report off could not be recorded", why)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(codex_cli.main(["runtime-report", "--agent", AGENT]), cm.EXIT_UNUSABLE)
        self.assertIn("error: ", err.getvalue())


class AccountSwitch(unittest.TestCase):
    """What the bridge's beats carry around an account switch: a beat is taken after every write of the report, as the
    separate bridge process may, and none pairs one account with another's usage."""

    OLD, NEW = "old@example.com", "new@example.com"

    def setUp(self):
        for name, value in (("_runtime_profile_refused_until", 0.0), ("_quota_v2_refused_until", 0.0),
                            ("_last_core_health", None), ("_heartbeat_retry_at", 0.0), ("_HEALTH_COMMAND", None)):
            p = mock.patch.object(rgb, name, value)
            p.start()
            self.addCleanup(p.stop)

    def beat(self, state):
        """(the account a beat names, how much of each window it says is used)."""
        email, quota = self.sent(state)
        return email, [w["used_pct"] for w in (quota or {}).get("windows", [])]

    def sent(self, state):
        """(the account a beat names, its quota_status block)."""
        sent = []
        with mock.patch.object(rgb, "_STATE", state), mock.patch.object(rgb, "TASKS_DIR", state / "no-tasks"), \
                mock.patch.object(rgb, "_health_snapshot", return_value=None), mock.patch.object(rgb, "_log"), \
                mock.patch.object(rgb, "_req", lambda m, p, body, timeout=None: sent.append(body) or {}):
            rgb._post_heartbeat(set(), force=True)
        return ((sent[-1].get("runtime_profile") or {}).get("identity") or {}).get("email"), \
            sent[-1].get("quota_status")

    def assert_cleared(self, before, after, status="ok"):
        """The beat after a switch replaces the old account's usage: an empty list, learned later than it."""
        self.assertTrue(before["windows"])
        self.assertEqual((after["status"], after["windows"]), (status, []))
        self.assertGreater(after["checked_at"], before["checked_at"])
        validate("quota_status.v2", after)

    @contextlib.contextmanager
    def beats(self, state):
        from ag2_sparrow import detached_login
        seen, write = [], detached_login.write_private

        def written(path, data):
            write(path, data)
            if Path(path).name == rr.FILE:
                seen.append(self.beat(state))
        with mock.patch.object(detached_login, "write_private", written):
            yield seen

    def assert_never_mixed(self, seen, new_usage):
        after = [windows for email, windows in seen if email == self.NEW]
        self.assertTrue(after, seen)
        self.assertEqual([w for w in after if w not in ([], new_usage)], [], seen)
        self.assertEqual([w for email, w in seen if email == self.OLD and w == new_usage], [], seen)

    def test_antigravity(self):
        case = AntigravityReports("test_a_signed_out_agy")
        case.setUp()
        self.addCleanup(case.doCleanups)
        state = Path(str(case.w.root) + ".bridge") / "state"
        case.sign_in(self.OLD)
        case.serve("task-1")
        case.connector.report_usage()
        case.answer(case.USAGE)
        case.connector.report_usage()
        self.assertEqual(self.beat(state), (self.OLD, [12.0, 40.0]))
        _email, old = self.sent(state)
        case.sign_in(self.NEW)
        case.connector.host.close()
        with self.beats(state) as seen:
            case.serve("task-2")
        self.assert_never_mixed(seen, [])
        email, first = self.sent(state)
        self.assertEqual(email, self.NEW)
        self.assert_cleared(old, first)

    def test_codex_started_again_on_the_same_address_in_another_scope(self):
        """One address can belong to two workspaces: whatever else Codex names must match too, on both sides."""
        def named(**more):
            said = self.account(self.OLD)
            said["account"].update(more)
            return said
        for why, login, account in (("another workspace's id", {"tokens": {"account_id": "acc-other"}}, named()),
                                    ("another workspace's name", None, named(workspaceName="Other")),
                                    ("another plan", None, named(planType="team")),
                                    ("no id in the login file", {"tokens": {"id_token": ""}, "OPENAI_API_KEY": None}, named()),
                                    ("a report that says no scope", "forget", named())):
            with self.subTest(why):
                case, _c = self.codex()
                _email, old = self.sent(case.state)
                if login == "forget":
                    path = case.state / rr.FILE
                    kept = json.loads(path.read_text(encoding="utf-8"))
                    kept.pop("scope", None)
                    path.write_text(json.dumps(kept), encoding="utf-8")
                elif login:
                    (case.home / "auth.json").write_text(json.dumps(login))
                again = case.connector(account, None)
                again.report_at_start()
                email, first = self.sent(case.state)
                self.assertIsNone(email)
                self.assert_cleared(old, first)

    def test_codex_running_and_moved_to_the_same_address_in_another_workspace(self):
        for move in ("restart_server", "replace_server"):
            with self.subTest(move):
                case, c = self.codex()
                _email, old = self.sent(case.state)
                self.log_in(case, "acc-other")
                getattr(c, move)()
                self.assert_cleared(old, self.sent(case.state)[1])
                c.saw_rate_limits(self.UPDATE, tell=False)
                c.report_account()
                self.assertEqual(self.beat(case.state), (self.OLD, [3.0]), "the new workspace's alone")

    def test_codex_a_restarted_server_that_names_another_workspace(self):
        """The login file shows no change; the server's own word is enough."""
        case, c = self.codex()
        case.answers["account/read"]["account"]["workspaceName"] = "Other"
        c.restart_server()
        c.saw_rate_limits(self.UPDATE, tell=False)
        c.report_account()
        self.assertEqual(self.beat(case.state), (self.OLD, [3.0]))

    def test_the_scope_stays_on_this_computer_and_names_nobody(self):
        case, _c = self.codex()
        kept = (case.state / rr.FILE).read_text(encoding="utf-8")
        self.assertRegex(json.loads(kept)["scope"], "^[0-9a-f]{64}$")
        self.assertNotIn("acc-old", kept)
        sent = json.dumps(case.blocks())
        self.assertNotIn("scope", sent)
        self.assertNotIn(json.loads(kept)["scope"], sent)

    def antigravity(self, more=""):
        """A connector on OLD with the usage the app read; `more` follows the address in agy's own log line."""
        case = AntigravityReports("test_a_signed_out_agy")
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.sign_in(self.OLD + more)
        case.serve("task-1")
        case.connector.report_usage()
        case.answer(case.USAGE)
        case.connector.report_usage()
        return case, Path(str(case.w.root) + ".bridge") / "state"

    def test_antigravity_on_the_same_address_in_another_project(self):
        business = ", authMethod=business, quotaProject=%s"
        for started_again in (False, True):
            for more, kept in ((business % "one", True), (business % "two", False), (business % "", False), ("", False)):
                with self.subTest(started_again=started_again, more=more):
                    case, state = self.antigravity(business % "one")
                    _email, old = self.sent(state)
                    self.assertTrue(old["windows"])
                    case.sign_in(self.OLD + more)
                    case.connector.host.close()
                    if started_again:
                        case.connector = None
                    case.serve("task-2")
                    email, first = self.sent(state)
                    self.assertEqual(email, self.OLD)
                    if kept:
                        self.assertEqual(first, old)
                    else:
                        self.assert_cleared(old, first)

    def test_antigravity_switched_in_the_app_between_turns(self):
        case = AntigravityReports("test_a_signed_out_agy")
        case.setUp()
        self.addCleanup(case.doCleanups)
        state = Path(str(case.w.root) + ".bridge") / "state"
        moves = ["1.0"]
        p = mock.patch.object(gc.desktop_accounts, "agy_switch_marker", lambda dirs=None: moves[-1])
        p.start()
        self.addCleanup(p.stop)
        case.sign_in(self.OLD)
        case.serve("task-1")
        case.connector.report_usage()
        case.answer(case.USAGE)
        case.connector.report_usage()
        _email, old = self.sent(state)
        case.connector.app_switch_due = 0.0
        case.connector.report_switch()
        self.assertEqual(self.sent(state), (self.OLD, old), "nothing moved")
        moves.append("2.0")
        case.connector.app_switch_due = 0.0
        case.connector.report_switch()
        email, first = self.sent(state)
        self.assertIsNone(email)
        self.assert_cleared(old, first)

    def test_codex(self):
        case = CodexReports("test_nobody_signed_in")
        case.setUp()
        self.addCleanup(case.doCleanups)
        account = lambda email: {"account": {"type": "chatgpt", "email": email, "planType": "plus"}}  # noqa: E731
        limits = lambda used: {"rateLimits": {"primary": {"usedPercent": used, "windowDurationMins": 300}}}  # noqa: E731
        c = case.connector(account(self.OLD), limits(90))
        c.report_model("gpt-5.5")
        c.report_server()
        self.assertEqual(self.beat(case.state), (self.OLD, [90.0]))
        case.answers.update({"account/read": account(self.NEW), "account/rateLimits/read": limits(5)})
        with self.beats(case.state) as seen:
            c.report_server()
        self.assertEqual(seen[-1], (self.NEW, [5.0]))
        self.assert_never_mixed(seen, [5.0])

    def test_codex_usage_that_follows_a_sign_in_on_the_running_server(self):
        case = CodexReports("test_nobody_signed_in")
        case.setUp()
        self.addCleanup(case.doCleanups)
        c = case.connector({"account": {"type": "chatgpt", "email": self.OLD}}, {"rateLimits": {"primary": {
            "usedPercent": 90, "windowDurationMins": 300}}})
        c.report_model("gpt-5.5")
        c.report_server()
        case.answers["account/read"] = self.account(self.NEW)
        with self.beats(case.state) as seen:
            c.login_over({"loginId": "login-1", "success": True})
            c.saw_rate_limits({"rateLimits": {"primary": {"usedPercent": 5, "windowDurationMins": 300}}}, tell=False)
            c.report_account()
        self.assertEqual(seen, [(None, []), (self.NEW, [5.0])])

    def codex(self):
        """A connector on OLD, at 91% and 95%, whose report says so."""
        case = CodexReports("test_nobody_signed_in")
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.log_in(case, "acc-old")
        c = case.connector(self.account(self.OLD), {"rateLimits": {
            "primary": {"usedPercent": 91, "windowDurationMins": 300},
            "secondary": {"usedPercent": 95, "windowDurationMins": 10080}}})
        c.report_model("gpt-5.5")
        c.report_server()
        self.assertEqual(self.beat(case.state), (self.OLD, [91.0, 95.0]))
        p = mock.patch.object(cc, "log")
        p.start()
        self.addCleanup(p.stop)
        return case, c

    @staticmethod
    def account(email):
        return {"account": {"type": "chatgpt", "email": email, "planType": "plus"}, "requiresOpenaiAuth": True}

    UPDATE = {"rateLimits": {"primary": {"usedPercent": 3, "windowDurationMins": 300}}}

    def test_codex_restarted_onto_another_account_before_a_turn(self):
        """Whether or not the login file showed the change, and with no idle moment before the next task."""
        for seen_on_disk in (True, False):
            with self.subTest(seen_on_disk=seen_on_disk):
                case, c = self.codex()
                case.answers["account/read"] = self.account(self.NEW)
                with self.beats(case.state) as seen, mock.patch.object(
                        c, "signin_mark", lambda: ("m", "another" if seen_on_disk else c.signin_account)):
                    c.restart_server()
                    c.saw_rate_limits(self.UPDATE, tell=False)
                    c.report_turn("completed", False)
                    self.assertIn(self.beat(case.state), ((None, []), (self.OLD, [91.0, 95.0])))
                    c.report_account()          # what serve does before it takes the next waiting task
                self.assertEqual(self.beat(case.state), (self.NEW, [3.0]))
                self.assertLessEqual({(e, tuple(w)) for e, w in seen}, {(None, ()), (self.OLD, (91.0, 95.0)), (self.NEW, (3.0,))})

    def test_codex_restarted_onto_another_account_while_tasks_wait(self):
        """Through serve, on the stub app-server: the server dies under the second task and comes back on another
        account, with two more tasks already waiting."""
        case = CodexReports("test_nobody_signed_in")
        case.setUp()
        self.addCleanup(case.doCleanups)
        (case.home / "stub-account").write_text(self.OLD)
        (case.home / "stub-limits").write_text("ok")
        for n, body in enumerate(("hi", "[[stall-hard]]", "[[limit]]", "hi")):
            tc.write_task(case.root, "task-%d" % n, body, mtime=time.time() - 60 + n)
        restart, asked = cc.Connector.restart_server, []

        def onto_another(c):
            (case.home / "stub-account").write_text(self.NEW)
            restart(c)
        with self.beats(case.state) as seen, contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(cc.Connector, "restart_server", onto_another), \
                mock.patch.object(cc.Connector, "report_server", lambda c: asked.append("idle")):
            tc.run_connector(case.root, once=4, extra=["--turn-timeout", "1", "--interrupt-grace", "0.3"])
        self.assertIn((self.OLD, [10.0]), seen)
        self.assertEqual((seen[-1], asked), ((self.NEW, [100.0]), []), "named with no idle moment in between")
        self.assertLessEqual({e for e, w in seen if w == [100.0]}, {self.NEW})
        self.assertLessEqual({e for e, w in seen if w == [10.0]}, {self.OLD, None}, "None: no turn had named a model yet")

    def test_codex_an_ordinary_switch_drops_the_old_account_at_once(self):
        case, c = self.codex()
        _email, old = self.sent(case.state)
        case.answers.update({"account/read": self.account(self.NEW), "account/rateLimits/read": None})
        self.log_in(case, "acc-new")
        c.replace_server()
        email, first = self.sent(case.state)
        self.assertIsNone(email, "before the new account's first answer")
        self.assert_cleared(old, first)
        c.report_server()
        self.assertEqual(self.beat(case.state), (None, []), "the provider has not answered on it yet")
        c.report_turn("completed", False)
        self.assertEqual(self.beat(case.state), (self.NEW, []))

    @staticmethod
    def log_in(case, account):
        (case.home / "auth.json").write_text(json.dumps({"tokens": {"account_id": account}}))

    def test_codex_a_restart_onto_another_login_clears_the_usage_too(self):
        case, c = self.codex()
        _email, old = self.sent(case.state)
        self.log_in(case, "acc-new")
        c.restart_server()
        self.assert_cleared(old, self.sent(case.state)[1])

    def test_codex_a_switch_to_no_login_says_so(self):
        case, c = self.codex()
        _email, old = self.sent(case.state)
        (case.home / "auth.json").unlink()
        c.replace_server()
        self.assert_cleared(old, self.sent(case.state)[1], "not_logged_in")

    def test_codex_a_switch_to_a_login_that_cannot_be_read_sends_no_block(self):
        case, c = self.codex()
        (case.home / "auth.json").write_text("{half written")
        c.replace_server()
        self.assertEqual(self.sent(case.state), (None, None))

    def test_codex_a_connector_started_again(self):
        """The same account keeps what the last run reported until it is read again; another one clears it."""
        case, c = self.codex()
        _email, old = self.sent(case.state)
        limits = case.answers["account/rateLimits/read"]
        for who, windows in ((self.OLD, [91.0, 95.0]), (self.NEW, [])):
            self.log_in(case, "acc-old" if windows else "acc-new")
            again = case.connector(self.account(who), None)
            again.report_at_start()
            self.assertEqual(self.beat(case.state), (self.OLD if windows else None, windows))
        self.assert_cleared(old, self.sent(case.state)[1])
        case.answers["account/rateLimits/read"] = limits
        again.usage_at_start()
        self.assertEqual(self.beat(case.state), (self.NEW, [91.0, 95.0]))

    def test_codex_restarted_onto_the_same_account_never_goes_blank(self):
        case, c = self.codex()
        with self.beats(case.state) as seen:
            c.restart_server()
            self.assertEqual(self.beat(case.state), (self.OLD, [91.0, 95.0]))
            c.saw_rate_limits(self.UPDATE, tell=False)
            c.report_account()
        self.assertEqual(self.beat(case.state), (self.OLD, [3.0, 95.0]), "its other window is still known")
        self.assertEqual({e for e, _w in seen}, {self.OLD})

    def test_codex_usage_after_the_server_said_its_account_changed(self):
        case, c = self.codex()
        case.answers["account/read"] = self.account(self.NEW)
        c.idle_event({"method": "account/updated", "params": {"authMode": "chatgpt"}})
        c.saw_rate_limits(self.UPDATE, tell=False)
        self.assertEqual(self.beat(case.state), (self.OLD, [91.0, 95.0]))
        c.report_account()
        self.assertEqual(self.beat(case.state), (self.NEW, [3.0]))
        c.report_server()
        c.idle_event({"method": "account/updated", "params": {"authMode": "chatgpt"}})
        c.report_account()
        self.assertFalse(c.report_due or c.usage_due, "a notice about the same account asks the provider nothing")

    def test_codex_a_refused_login_stays_expired_until_it_changes(self):
        case, c = self.codex()
        c.restart_server()
        c.report_turn("failed", True)
        self.assertFalse(c.report_due or c.usage_due, "nothing between turns overwrites it")
        self.assertEqual(case.blocks()[1]["status"], "token_expired")
        self.assertEqual(self.beat(case.state), (None, []))

    def test_a_write_that_lands_between_the_two_blocks(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state, read = Path(tmp.name), rr.bounded_file_read.read_regular_bytes
        old, new = ({"v": 1, "runtime": "codex", "at": int(time.time()), "model": Reading.MODEL, "plan": None, "email": email,
                     "quota": {"status": "ok", "checked_at": int(time.time()),
                               "windows": [{"label": "7-day", "used_pct": used, "resets_at": None}]}}
                    for email, used in ((self.OLD, 90), (self.NEW, 5)))
        path = state / rr.FILE

        def put(report):
            path.write_text(json.dumps(report), encoding="utf-8")
            path.chmod(0o600)

        def read_then_replaced(name, *a, **k):
            got = read(name, *a, **k)
            if str(name) == str(path):
                put(new)
            return got
        put(old)
        with mock.patch.object(rr.bounded_file_read, "read_regular_bytes", read_then_replaced):
            self.assertEqual(self.beat(state), (self.OLD, [90.0]))
        self.assertEqual(self.beat(state), (self.NEW, [5.0]))


class CodexReports(Base):
    """The Codex connector against its stub app-server."""

    def setUp(self):
        super().setUp()
        self.home = self.tmp / "codex-home"
        self.home.mkdir()
        p = mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home)})
        p.start()
        self.addCleanup(p.stop)

    def serve(self, tid="task-1", body="hi", extra=()):
        tc.write_task(self.root, tid, body)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(tc.run_connector(self.root, once=1, extra=extra), 0)
        return self.blocks()[0], self.blocks()[1]

    def test_a_signed_in_account_with_usage(self):
        (self.home / "stub-account").write_text("owner@example.com")
        (self.home / "stub-limits").write_text("ok")
        profile, quota = self.serve()
        self.assertEqual(profile["model"], {"id": "stub-model", "display_name": "stub-model", "runtime": "codex"})
        self.assertEqual((profile["plan"], profile["identity"]), ({"name": "ChatGPT Pro"}, {"email": "owner@example.com"}))
        self.assertEqual((quota["provider"], quota["status"]), ("codex", "ok"))
        self.assertEqual([(w["label"], w["used_pct"]) for w in quota["windows"]], [("5-hour", 10.0)])
        validate("runtime_profile.v1", profile)
        validate("quota_status.v2", quota)

    def test_usage_the_server_will_not_say_stays_unknown(self):
        (self.home / "stub-account").write_text("owner@example.com")
        _profile, quota = self.serve()
        self.assertEqual((quota["status"], quota["windows"]), ("ok", []), "the turn proved the sign-in, not the usage")

    def test_nobody_signed_in(self):
        report = rr.Report(self.state, "codex")
        report.tell_model("gpt-5.5", "GPT-5.5")
        report.tell_signin(rr.OK, email="before@example.com")
        c = self.connector({"account": None, "requiresOpenaiAuth": True})
        c.report_at_start()
        self.assertEqual((self.blocks()[1]["status"], "identity" in self.blocks()[0]), ("not_logged_in", False))

    def test_a_refused_login_reads_expired_and_names_nobody(self):
        (self.home / "stub-account").write_text("owner@example.com")
        self.serve()
        (self.home / "stub-locked").write_text("1")
        profile, quota = self.serve("task-2")
        self.assertEqual((quota["status"], quota["windows"], "identity" in profile), ("token_expired", [], False))

    def connector(self, account, limits=None):
        answers = {"account/read": account, "account/rateLimits/read": limits, "initialize": {"stub": True}}

        class Rpc:
            asked, p = [], mock.Mock(pid=1)

            def notify(self, method, params=None):
                pass

            def close(self):
                pass

            def request(self, method, params=None, timeout=120):
                self.asked.append((method, params))
                if answers.get(method) is None:
                    raise RuntimeError("unknown method")
                return answers[method]
        args = cc.build_parser().parse_args(["--work", str(self.root)])
        args.state, args.bridge_state = str(self.root / "state"), str(self.state)
        self.rpc = Rpc()
        c = cc.Connector(lambda: self.rpc, args)
        self.answers = answers
        return c

    ACCOUNT = {"account": {"type": "chatgpt", "email": "owner@example.com", "planType": "plus"}, "requiresOpenaiAuth": True}

    def test_a_limits_label_names_no_account(self):
        for name, limit in (("an id", {}), ("an address", {"limitName": "owner@example.com"})):
            with self.subTest(name):
                c = self.connector(self.ACCOUNT, {"rateLimitsByLimitId": {
                    "acct-1f2e3d4c5b6a7988": {**limit, "primary": {"usedPercent": 5, "windowDurationMins": 300}}}})
                c.report_server()
                labels = " ".join(w["label"] for w in self.blocks()[1]["windows"])
                self.assertFalse("1f2e3d4c5b6a7988" in labels or "@" in labels, labels)
                self.assertIn("Another limit", labels)

    def test_a_limit_named_after_a_model_keeps_its_name(self):
        c = self.connector(self.ACCOUNT, {"rateLimitsByLimitId": {
            "other": {"limitName": "GPT-5.5-Mini", "primary": {"usedPercent": 5, "windowDurationMins": 300}}}})
        c.report_server()
        self.assertEqual([w["label"] for w in self.blocks()[1]["windows"]], ["GPT-5.5-Mini \u00b7 5-hour"])

    def test_two_unnamed_limits_both_appear_under_numbered_labels(self):
        c = self.connector(self.ACCOUNT, {"rateLimitsByLimitId": {
            "acct-1f2e3d4c5b6a7988": {"primary": {"usedPercent": 5, "windowDurationMins": 300}},
            "acct-0a0b0c0d0e0f0102": {"primary": {"usedPercent": 7, "windowDurationMins": 300}}}})
        c.report_server()
        labels = [w["label"] for w in self.blocks()[1]["windows"]]
        self.assertEqual(sorted(labels), ["Another limit 2 \u00b7 5-hour", "Another limit \u00b7 5-hour"], labels)

    def test_an_error_about_the_account_is_not_copied_into_the_log(self):
        c, err = self.connector(self.ACCOUNT), io.StringIO()
        real = self.rpc.request

        def request(method, params=None, timeout=120):
            if method == "account/rateLimits/read":
                raise RuntimeError("401: owner@example.com is not in workspace Acme")
            return real(method, params, timeout)
        with mock.patch.object(self.rpc, "request", request), contextlib.redirect_stderr(err):
            c.report_server()
        self.assertIn("usage not read", err.getvalue())
        self.assertNotIn("owner@example.com", err.getvalue())

    def test_an_update_is_merged_and_another_limit_is_named(self):
        at = int(self.now) + 3600
        week = {"usedPercent": 63, "windowDurationMins": 10080, "resetsAt": at}
        c = self.connector(self.ACCOUNT, {"rateLimits": {}, "rateLimitsByLimitId": {
            "other": {"limitName": "Other model", "primary": {"usedPercent": 5, "windowDurationMins": 300}},
            "codex": {"planType": "pro", "primary": {"usedPercent": 20, "windowDurationMins": 300, "resetsAt": at},
                      "secondary": week}}})
        c.report_server()
        self.assertEqual([w["label"] for w in self.blocks()[1]["windows"]], ["5-hour", "7-day", "Other model · 5-hour"])
        c.saw_rate_limits({"rateLimits": {"primary": {"usedPercent": 25, "windowDurationMins": 300}, "secondary": None}}, tell=False)
        self.assertEqual([w["used_pct"] for w in self.blocks()[1]["windows"]], [25.0, 63.0, 5.0])
        c.report_model("gpt-5.5")
        self.assertEqual(self.blocks()[0]["plan"], {"name": "ChatGPT Pro"}, "the live plan, not the cached one")

    def test_an_account_on_file_is_not_named_until_the_provider_answers(self):
        c = self.connector(self.ACCOUNT)
        c.report_model("gpt-5.5")
        c.report_server()
        self.assertEqual(("identity" in self.blocks()[0], self.blocks()[1]["windows"]), (False, []))
        c.report_turn("completed", False)
        self.assertEqual(self.blocks()[0]["identity"], {"email": "owner@example.com"})

    def test_a_new_account_never_shows_the_old_ones_usage(self):
        c = self.connector(self.ACCOUNT, {"rateLimits": {"primary": {"usedPercent": 90, "windowDurationMins": 300}}})
        c.report_model("gpt-5.5")
        c.report_server()
        self.answers["account/read"] = {"account": {"type": "apiKey"}, "requiresOpenaiAuth": True}
        c.report_server()
        c.report_turn("completed", False)
        self.assertEqual((self.blocks()[1]["windows"], "identity" in self.blocks()[0]), ([], False))

    def test_reporting_never_signs_in_or_starts_a_turn(self):
        c = self.connector(self.ACCOUNT, {"rateLimits": {"primary": {"usedPercent": 1, "windowDurationMins": 300}}})
        c.report_at_start()
        c.report_server()
        self.assertEqual({m for m, _p in self.rpc.asked}, {"account/read", "account/rateLimits/read"})
        self.assertTrue(all(p == {"refreshToken": False} for m, p in self.rpc.asked if m == "account/read"))


class AntigravityReports(unittest.TestCase):
    """The Antigravity connector against its ACP stub; the desktop app's usage answer is written by hand."""

    USAGE = {"provider": "antigravity", "status": "ok", "windows": [
        {"kind": "model:Gemini models:session_5h", "used_pct": 12, "resets_at": "2099-12-04T00:26:13Z"},
        {"kind": "model:Gemini models:weekly_7d", "used_pct": 40, "resets_at": None},
        {"kind": "model:Gemini models:monthly", "used_pct": 1, "resets_at": None}, {"kind": "weekly_7d", "used_pct": 3}]}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.w = ta.Work(tmp.name)
        self.state = self.w.root / "state"
        self.reader = rr.Reader(lambda: Path(str(self.w.root) + ".bridge") / "state")
        (self.w.home / "models").write_text("")        # this agy names its models
        for name, fake in (("key_saved", lambda agent_id, **kw: False), ("key_marker", lambda agent_id, **kw: ""),
                           ("gemini_api_key_from_app", lambda agent_id="", **kw: "")):
            p = mock.patch.object(gk, name, fake)
            p.start()
            self.addCleanup(p.stop)
        self.connector = None

    def blocks(self):
        return self.reader.blocks()

    def serve(self, tid, body="STUB:TEXT hi", **kw):
        self.w.task(tid, body, **kw)
        args = self.w.args("--agent-id", AGENT)
        if self.connector is None:
            self.connector = gc.Connector(args)
        self.connector.args = args
        with contextlib.redirect_stderr(io.StringIO()):
            self.connector.serve()
        return self.blocks()[0], self.blocks()[1]

    def sign_in(self, email):
        (self.w.home / "account").write_text(email)

    def answer(self, usage):
        """What the desktop app does with a request: takes it, and leaves the answer beside it."""
        request = self.state / agy_usage.REQUEST
        asked = json.loads(request.read_text(encoding="utf-8"))
        request.unlink()
        agy_usage._write_private(str(self.state / agy_usage.RESULT), {"v": 1, "nonce": asked["nonce"], "usage": usage})
        return asked

    def test_a_turn_reports_the_model_and_the_sign_in_then_the_usage_the_app_left(self):
        self.sign_in("owner@example.com")
        profile, quota = self.serve("task-1")
        self.assertEqual(profile["model"], {"id": "gemini-3.8-flash-medium", "display_name": "Gemini 3.8 Flash",
                                            "runtime": "antigravity"})
        self.assertEqual((profile["identity"], profile["plan"]), ({"email": "owner@example.com"}, None))
        self.assertEqual((quota["status"], quota["windows"]), ("ok", []))
        self.connector.report_usage()
        self.assertEqual(self.answer(self.USAGE)["agent"], AGENT)
        self.connector.report_usage()
        windows = self.blocks()[1]["windows"]
        self.assertEqual([(w["label"], w["used_pct"]) for w in windows],
                         [("Gemini models · 5-hour", 12.0), ("Gemini models · 7-day", 40.0)])
        validate("quota_status.v2", self.blocks()[1])
        validate("runtime_profile.v1", self.blocks()[0])
        starts = self.w.methods().count("initialize")
        self.assertEqual(starts, 1, "the usage read started no agy")

    def test_an_answer_without_numbers_changes_nothing(self):
        self.sign_in("owner@example.com")
        self.serve("task-1")
        for status in ("token_expired", "error", "throttled", "not_logged_in"):
            self.connector.usage_later.drop()
            self.connector.usage_later.want()
            self.connector.report_usage()
            self.answer({"provider": "antigravity", "status": status, "windows": []})
            self.connector.report_usage()
            self.assertEqual((self.blocks()[1]["status"], self.blocks()[1]["windows"]), ("ok", []), status)

    def test_another_account_never_shows_the_old_ones_usage(self):
        self.sign_in("owner@example.com")
        self.serve("task-1")
        self.connector.report.tell_usage(agy_usage.report_windows(self.USAGE))
        self.serve("task-2")
        self.assertEqual(len(self.blocks()[1]["windows"]), 2, "the same sign-in keeps its usage")
        self.sign_in("other@example.com")
        self.connector.host.close()
        profile, quota = self.serve("task-3")
        self.assertEqual((profile["identity"], quota["windows"]), ({"email": "other@example.com"}, []))

    def test_usage_read_after_the_app_switched_accounts_is_not_the_reported_accounts(self):
        self.sign_in("owner@example.com")
        self.serve("task-1")
        self.connector.report_usage()
        self.answer(self.USAGE)
        with mock.patch.object(self.connector.accounts, "auth_marker", lambda: "moved"):
            self.connector.report_usage()
        self.assertEqual((self.blocks()[0]["identity"], self.blocks()[1]["windows"]), ({"email": "owner@example.com"}, []))

    def test_a_signed_out_agy(self):
        (self.w.home / "signed-in").unlink()
        _profile, quota = self.serve("task-1")
        self.assertEqual((quota["status"], quota["windows"]), ("not_logged_in", []))

    def test_on_the_api_key_no_account_and_no_usage_are_named(self):
        self.sign_in("owner@example.com")
        self.serve("task-1")
        self.connector.report.tell_usage(agy_usage.report_windows(self.USAGE))
        self.connector.key_outcome = gk.USED
        with contextlib.redirect_stderr(io.StringIO()):
            self.connector.report_turn("completed", "", mock.Mock(live=True, model=""))
        self.assertEqual((self.blocks()[1]["windows"], "identity" in self.blocks()[0]), ([], False))
        self.assertFalse(self.connector.usage_later._wanted)

    def test_a_request_nobody_answers_is_taken_back_and_not_repeated_at_once(self):
        clock = [100.0]
        later = agy_usage.Later(self.state, AGENT, clock=lambda: clock[0])
        later.tick()
        self.assertFalse((self.state / agy_usage.REQUEST).exists(), "nothing asked before `want`")
        later.want()
        later.tick()
        self.assertTrue((self.state / agy_usage.REQUEST).exists())
        clock[0] += agy_usage.WAIT_S
        later.tick()
        self.assertFalse((self.state / agy_usage.REQUEST).exists())
        later.want()
        later.tick()
        self.assertFalse((self.state / agy_usage.REQUEST).exists(), "not before EVERY_S")
        clock[0] += later.EVERY_S
        later.tick()
        self.assertTrue((self.state / agy_usage.REQUEST).exists())

    def test_the_owners_own_ask_is_never_taken_back(self):
        later = agy_usage.Later(self.state, AGENT)
        later.want()
        later.tick()
        agy_usage._write_private(str(self.state / agy_usage.REQUEST), {"v": 1, "nonce": "the-owners-ask"})
        later.drop()
        self.assertTrue((self.state / agy_usage.REQUEST).exists())


if __name__ == "__main__":
    unittest.main()
