#!/usr/bin/env python3
"""A worker's own agent through s.space's device-connect flow (`pool_device_connect.py`, `pool_identity.py
add|rotate --device-flow`), against an in-process fake of `/api/connect/start` and `/api/connect/poll` in
front of the provisioning fake's gateway.

- The owner gets the approval link in their DM; the device code and the bearer are never printed,
  returned, written to a file or raised.
- The token is saved only when the gateway confirms the agent the poll named, owned by the core's owner,
  and never when the server answers with the core's own agent.
- A link that expires is reported with its expiry and saves nothing; `rotate` keeps the same agent.

Run: python3 tests/skills/worker-pool/pool-device-connect.test.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import contextlib
import importlib.util
import io
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("pool_provision_suite", Path(__file__).with_name("pool-provision.test.py"))
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)  # its hermetic environment, connection fakes and provisioning backend
C, H = S.C, S.H
import pool_device_connect as dc
import pool_identity
import pool_manage

W, CORE = S.W, S.CORE
NEW_AGENT = "@owner-desk-reviewer.agent:alpha-fixture.net"


class ConnectFake:
    """`/api/connect/*` on the backend's origin: start hands out a code, poll answers 202 until `approve`."""

    def __init__(self, backend, *, agent=NEW_AGENT, owner=None, expires_in=900, link_with_code=False,
                 link_host="https://alpha-fixture.net"):
        self.backend, self.agent, self.owner = backend, agent, owner
        self.expires_in, self.link_with_code, self.link_host = expires_in, link_with_code, link_host
        self.codes, self.approved, self.started = {}, False, []
        self.bearer = None
        self.start_status, self.interval, self.poll_script = 200, 3, []
        self.relay_url, self.agent_id_answer = backend.origin + "/relay", None

    def approve(self):
        self.approved = True

    def request(self, method, url, *, bearer="", payload=None, headers=None, timeout=None):
        origin, _, path = url.partition("://")[2].partition("/")
        if "/" + path == dc.START_PATH and method == "POST":
            self.started.append(dict(payload or {}))
            if self.start_status != 200:
                return self.start_status, {}, {"error": "rate_limited"}
            code = "dc-" + secrets.token_hex(16)
            self.codes[code] = self.backend.now + self.expires_in
            link = f"{self.link_host}/api/connect-page?code={code if self.link_with_code else 'U-' + code[-6:]}"
            return 200, {}, {"device_code": code, "verify_url": link, "interval": self.interval, "expires_in": self.expires_in}
        if "/" + path == dc.POLL_PATH and method == "POST":
            code = (payload or {}).get("device_code")
            if self.poll_script:
                step = self.poll_script.pop(0)
                if isinstance(step, Exception):
                    raise step
                return step if isinstance(step, tuple) else (step, {}, {"error": "forbidden"})
            if code not in self.codes or self.backend.now > self.codes[code] + 30:
                return 404, {}, {"error": "unknown_code"}
            if not self.approved:
                return 202, {}, {"status": "pending"}
            if self.bearer is None:
                self.bearer = "bearer-" + secrets.token_hex(16)
                self.backend.add_agent(self.agent, self.bearer, owner=self.owner)
            del self.codes[code]
            return 200, {}, {"relay_url": self.relay_url, "bearer": self.bearer,
                             "agent_id": self.agent_id_answer or self.agent}
        return self.backend.request(method, url, bearer=bearer, payload=payload, headers=headers, timeout=timeout)


_LINK = re.compile(r"\[((?:\\.|[^\]\\])*)\]\(([^)\s]*)\)")


def links(markdown: str) -> list:
    """The (label, target) of every markdown link, a backslash-escaped bracket staying inside its label."""
    return _LINK.findall(markdown)


def visible(markdown: str) -> str:
    """What a reader sees of `markdown`: each link shows its label, never its target; escapes unescaped."""
    return re.sub(r"\\(.)", r"\1", _LINK.sub(lambda m: m.group(1), markdown))


class Base(S.Base):
    def setUp(self):
        super().setUp()
        self.sent = []

    def connect(self, fake, *, approve_after=2, **kw):
        polls = {"n": 0}

        def sleep(seconds):
            self.backend.sleep(seconds)
            polls["n"] += 1
            if approve_after is not None and polls["n"] >= approve_after:
                fake.approve()
        kw.setdefault("label", "reviewer")
        return dc.connect(W, workspace=self.ws, vault=self.vault, request=fake.request, preview=self.preview,
                          deliver=self.sent.append, sleep=sleep, clock=self.backend.clock, **kw)

    def assertNoSecret(self, fake, *texts):
        for text in texts:
            for value in list(fake.codes) + [fake.bearer]:
                if value:
                    self.assertNotIn(value, text)


class Add(Base):
    def test_the_owner_approves_and_the_token_is_saved_for_the_new_agent(self):
        fake = ConnectFake(self.backend)
        out = self.connect(fake, display_name="Reviewer")
        self.assertEqual((out["agent_id"], out["status"]), (NEW_AGENT, "ok"))
        core = dc.pp.core_lane(self.ws, None)["agent_mxid"]
        self.assertEqual(fake.started, [{"label": "reviewer", "display_name": "Reviewer",
                                         "welcome": "worker", "welcome_core": core}])
        row = C.worker_identity(W, self.ws)
        self.assertEqual(row["agent_mxid"], NEW_AGENT)
        self.assertEqual(C.secret_of(self.vault.store[row["token_ref"]]), fake.bearer)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("](https://alpha-fixture.net/api/connect-page?code=U-", self.sent[0])
        self.assertIn("**[Approve Reviewer on alpha-fixture.net \u2192](", self.sent[0])
        self.assertIn("Works for 15 minutes, until ", self.sent[0])
        self.assertNotIn("code=", visible(self.sent[0]), "the code-bearing URL is only ever a link target")
        self.assertTrue(all(t.startswith("[dm-only]") for t in self.sent))
        self.assertNoSecret(fake, json.dumps({k: v for k, v in out.items() if k != "row"}), *self.sent)

    def test_once_saved_the_owner_is_told_which_agent_it_is_and_where_to_find_it(self):
        fake = ConnectFake(self.backend)
        self.connect(fake, worker_label="pool worker 1")
        done = self.sent[-1]
        self.assertIn(NEW_AGENT, done)
        self.assertIn("**Done: pool worker 1 has its own agent**", done)
        self.assertIn("agents list", done)
        self.assertNoSecret(fake, done)

    def test_a_refused_save_sends_no_done_note(self):
        fake = ConnectFake(self.backend, agent=CORE)
        fake.bearer = self.backend.bearer_of(CORE)
        with self.assertRaises(dc.DeviceConnectError):
            self.connect(fake)
        self.assertEqual(len(self.sent), 1)

    def test_the_core_s_own_agent_is_refused(self):
        fake = ConnectFake(self.backend, agent=CORE)
        fake.bearer = self.backend.bearer_of(CORE)
        with self.assertRaises(dc.DeviceConnectError) as e:
            self.connect(fake)
        self.assertIn("the core's own agent", str(e.exception))
        self.assertIsNone(C.worker_identity(W, self.ws))
        self.assertNoSecret(fake, str(e.exception))

    def test_an_agent_of_another_owner_is_refused(self):
        fake = ConnectFake(self.backend, owner="@stranger:alpha-fixture.net")
        with self.assertRaises(dc.DeviceConnectError) as e:
            self.connect(fake)
        self.assertIsNone(C.worker_identity(W, self.ws))
        self.assertNoSecret(fake, str(e.exception))

    def test_a_link_that_expires_saves_nothing_and_says_when(self):
        fake = ConnectFake(self.backend, expires_in=60)
        with self.assertRaises(dc.DeviceConnectError) as e:
            self.connect(fake, approve_after=None)
        self.assertIn("expired at", str(e.exception))
        self.assertEqual(e.exception.status, "expired")
        self.assertEqual(len(self.sent), 2, "the link, then the note that it lapsed")
        self.assertTrue(self.sent[1].startswith("[dm-only]"))
        self.assertIn("expired at", self.sent[1])
        self.assertIn("Ask me for a new link", self.sent[1])
        self.assertIsNone(C.worker_identity(W, self.ws))
        self.assertNoSecret(fake, str(e.exception))

    def test_a_link_carrying_the_device_code_is_never_sent(self):
        fake = ConnectFake(self.backend, link_with_code=True)
        with self.assertRaises(dc.DeviceConnectError):
            self.connect(fake)
        self.assertEqual(self.sent, [])

    def test_a_link_on_another_host_is_never_sent(self):
        for host in ("https://alpha-fixture.net.evil.example", "http://alpha-fixture.net"):
            with self.assertRaises(dc.DeviceConnectError):
                self.connect(ConnectFake(self.backend, link_host=host))
        self.assertEqual(self.sent, [])
        self.connect(ConnectFake(self.backend, link_host=""))
        self.assertIn("https://chat.alpha-fixture.net/api/connect-page?code=U-", self.sent[0])

    def test_no_label_is_refused_before_anything_is_asked(self):
        fake = ConnectFake(self.backend)
        for label in ("", "Has Space", "x" * 40):
            with self.assertRaises(dc.DeviceConnectError):
                self.connect(fake, label=label)
        self.assertEqual(fake.started, [])

    def test_a_worker_with_an_agent_is_told_to_rotate(self):
        self.connect(ConnectFake(self.backend))
        with self.assertRaises(dc.DeviceConnectError) as e:
            self.connect(ConnectFake(self.backend))
        self.assertIn("already has an agent of its own on alpha-fixture.net", str(e.exception))
        self.assertIn("rotate or retire it instead", str(e.exception))


class Edges(Base):
    def refused(self, fake, text, **kw):
        with self.assertRaises(dc.DeviceConnectError) as e:
            self.connect(fake, **kw)
        self.assertIn(text, str(e.exception))
        self.assertIsNone(C.worker_identity(W, self.ws))
        self.assertNoSecret(fake, str(e.exception))
        return e.exception

    def test_a_start_the_server_refuses_names_its_status_and_reason(self):
        fake = ConnectFake(self.backend)
        fake.start_status = 429
        self.refused(fake, "did not start a device connect (HTTP 429, rate_limited)")
        self.assertEqual(self.sent, [])

    def test_a_dropped_poll_is_asked_again_and_a_refused_one_ends_the_wait(self):
        fake = ConnectFake(self.backend)
        fake.poll_script = [dc.pp.TransportError("URLError")]
        self.assertEqual(self.connect(fake)["status"], "ok")
        fake = ConnectFake(self.backend, agent="@owner-desk-two.agent:alpha-fixture.net")
        fake.poll_script = [403]
        C.retire_worker_identity(W, workspace=self.ws, vault=self.vault)
        self.refused(fake, "refused the device connect (HTTP 403, forbidden)")

    def test_an_unreadable_interval_falls_back_to_the_floor(self):
        fake = ConnectFake(self.backend)
        fake.interval = "soon"
        before = self.backend.now
        self.connect(fake, approve_after=1)
        self.assertEqual(self.backend.now - before, dc.MIN_INTERVAL_S)

    def test_a_base_that_is_not_an_origin_is_refused(self):
        for base in ("https://chat.alpha-fixture.net/x", "https://evil.example", "https://alpha-fixture.net"):
            self.refused(ConnectFake(self.backend), "the core's own gateway origin", base=base)
        self.assertEqual(self.sent, [], "no link is ever asked for on another origin")
        self.assertEqual(self.connect(ConnectFake(self.backend), base="https://chat.alpha-fixture.net")["status"], "ok")

    def test_pending_and_slow_down_answers_keep_polling_and_429_honours_retry_after(self):
        fake = ConnectFake(self.backend)
        fake.poll_script = [(400, {}, {"error": "authorization_pending"}),
                            (400, {}, {"error": "slow_down"}),
                            (429, {"retry-after": "20"}, {}),
                            (429, {"retry-after": "soon"}, {})]
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            self.backend.sleep(seconds)
            if not fake.poll_script:
                fake.approve()
        out = dc.connect(W, label="reviewer", workspace=self.ws, vault=self.vault, request=fake.request,
                         preview=self.preview, deliver=self.sent.append, sleep=sleep, clock=self.backend.clock)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(waits[:5], [3, 3, 8, 20, 8])

    def test_a_poll_answer_without_a_valid_agent_id_or_on_another_gateway_is_not_saved(self):
        fake = ConnectFake(self.backend)
        fake.agent_id_answer = "not-an-mxid"
        self.refused(fake, "names no agent id")
        fake = ConnectFake(self.backend)
        fake.relay_url = "https://other-fixture.net/relay"
        self.refused(fake, "a gateway that is not the core's")

    def test_a_token_the_gateway_does_not_confirm_is_not_saved(self):
        self.preview = lambda token: {"verified": False, "authenticated": None, "error": "no listing"}
        self.refused(ConnectFake(self.backend), "does not confirm the token is agent")

    def test_a_save_the_connection_rules_refuse_is_named_without_a_secret(self):
        def refuse(*a, **k):
            raise C.ConnectionsError("vault unavailable")
        with unittest.mock.patch.object(C, "add_worker_identity", refuse):
            self.refused(ConnectFake(self.backend), "vault unavailable; the approved agent")

    def test_a_pasted_identity_added_while_the_token_is_checked_is_not_overwritten_or_reported(self):
        # The pasted-token add takes no roster lock, so it can land after the fence's own check.
        other, real = "@owner-desk-pasted.agent:alpha-fixture.net", self.preview
        pasted = self.backend.add_agent(other, "bearer-pasted")

        def preview(token):
            if C.worker_identity(W, self.ws) is None:
                C.add_worker_identity(W, pasted, expected_server="alpha-fixture.net", preview=real(pasted),
                                      workspace=self.ws, vault=self.vault)
            return real(token)
        self.preview = preview
        starts = []
        fake = ConnectFake(self.backend)
        with self.assertRaises(dc.DeviceConnectError) as e:
            self.connect(fake, start_lane=lambda row: starts.append(row))
        self.assertIn("already had a connection", str(e.exception))
        self.assertEqual(starts, [])
        self.assertEqual(C.worker_identity(W, self.ws)["agent_mxid"], other)
        self.assertNoSecret(fake, str(e.exception))

    def test_an_identity_that_changes_during_the_wait_is_refused(self):
        self.connect(ConnectFake(self.backend))
        fake = ConnectFake(self.backend)

        def sleep(seconds):
            self.backend.sleep(seconds)
            C.retire_worker_identity(W, workspace=self.ws, vault=self.vault)
            fake.approve()
        with self.assertRaises(dc.DeviceConnectError) as e:
            dc.connect(W, label="reviewer", rotate=True, workspace=self.ws, vault=self.vault, request=fake.request,
                       preview=self.preview, deliver=self.sent.append, sleep=sleep, clock=self.backend.clock)
        self.assertEqual(e.exception.status, "identity_changed")

    def test_by_default_the_link_is_queued_to_the_owner_s_dm(self):
        fake = ConnectFake(self.backend)
        fake.approve()
        dc.connect(W, label="reviewer", workspace=self.ws, vault=self.vault, request=fake.request,
                   preview=self.preview, sleep=self.backend.sleep, clock=self.backend.clock)
        queued = sorted((self.ws / "results").glob("proactive-*worker-connect*.txt"))
        self.assertEqual(len(queued), 2)
        texts = [q.read_text() for q in queued]
        self.assertTrue(all(t.startswith("[dm-only]") for t in texts))
        self.assertTrue(any("/api/connect-page?code=U-" in t for t in texts))
        self.assertTrue(any(t.startswith("[dm-only]\n**Done:") for t in texts))
        self.assertNoSecret(fake, *texts)


class Notes(unittest.TestCase):
    """The owner's DM text, pinned: a labelled link, the server it is on, and a local, relative expiry."""
    LINK = "https://dev.s.space/api/connect-page?code=vfy.Hxegupwi8-9qeuUqm44chU_Zq"

    def at(self, hour, minute, day=12):
        return time.mktime((2026, 11, day, hour, minute, 0, 0, 0, -1))

    def test_the_link_is_a_labelled_markdown_link_naming_the_worker_agent_and_server(self):
        note = dc.approval_note("Pylon-the-ops", "pylon", self.LINK, self.at(15, 52), now=self.at(15, 37))
        self.assertEqual(note, "[dm-only]\n**Approve an agent for your worker Pylon-the-ops**\n\n"
                               "It will work on dev.s.space as its own agent, \"pylon\".\n\n"
                               f"**[Approve pylon on dev.s.space \u2192]({self.LINK})**\n\n"
                               "Works for 15 minutes, until 3:52 PM today. Nothing is saved until you approve, "
                               "and I check that the agent is yours before the worker uses it.")
        self.assertNotIn("https://", visible(note))
        self.assertNotIn("vfy.", visible(note))

    def test_an_expiry_past_midnight_says_tomorrow_and_a_display_name_labels_the_link(self):
        note = dc.approval_note("Pylon-the-ops", "pylon", self.LINK, self.at(0, 10, 13), now=self.at(23, 55),
                                display_name="Pylon")
        self.assertIn("Works for 15 minutes, until 12:10 AM tomorrow.", note)
        self.assertIn("[Approve Pylon on dev.s.space \u2192](", note)

    def test_a_rotate_asks_for_a_new_token_and_says_the_old_one_stops(self):
        note = dc.approval_note("Pylon-the-ops", "pylon", self.LINK, self.at(16, 0), now=self.at(15, 59),
                                rotated=True)
        self.assertIn("**Approve a new token for Pylon-the-ops's agent**", note)
        self.assertIn("the old one stops working once you approve", note)
        self.assertIn("Works for 1 minute, until 4:00 PM today.", note)

    def test_a_hostile_name_cannot_break_the_link_or_show_its_target(self):
        evil = "x](http://evil) [y*_`\\"
        for note in (dc.approval_note(evil, evil, self.LINK, self.at(15, 52), now=self.at(15, 37)),
                     dc.approval_note(evil, "a", self.LINK, self.at(15, 52), now=self.at(15, 37), display_name=evil,
                                      rotated=True)):
            self.assertEqual([t for _, t in links(note)], [self.LINK])
            for secret in ("code=", "https://", "vfy."):
                self.assertNotIn(secret, visible(note))
            self.assertIn(f"Approve {evil}", visible(note))
        for note in (dc.expiry_note(evil, evil, self.at(15, 52), now=self.at(15, 53)),
                     dc.done_note(evil, evil, "@a:s.space"), dc.done_note(evil, evil, "@a:s.space", rotated=True)):
            self.assertEqual(links(note), [])
            self.assertIn(evil, visible(note))

    def test_a_link_target_cannot_end_early_on_a_space_or_paren(self):
        note = dc.approval_note("w", "a", "https://s.space/p?x=(1) 2", self.at(16, 0), now=self.at(15, 45))
        self.assertIn("](https://s.space/p?x=%281%29%202)**", note)

    def test_the_expiry_and_done_notes_share_the_format(self):
        lapsed = dc.expiry_note("Pylon-the-ops", "pylon", self.at(15, 52), now=self.at(15, 53))
        self.assertTrue(lapsed.startswith("[dm-only]\n**The approval link for Pylon-the-ops expired**\n\n"))
        self.assertIn("It expired at 3:52 PM today", lapsed)
        done = dc.done_note("Pylon-the-ops", "pylon", NEW_AGENT)
        self.assertTrue(done.startswith("[dm-only]\n**Done: Pylon-the-ops has its own agent**\n\n"))
        rotated = dc.done_note("Pylon-the-ops", "pylon", NEW_AGENT, rotated=True)
        self.assertTrue(rotated.startswith("[dm-only]\n**Done: Pylon-the-ops's agent has a new token**\n\n"))


class Rotate(Base):
    def test_rotate_replaces_the_secret_for_the_same_agent_only(self):
        first = ConnectFake(self.backend)
        self.connect(first)
        old = self.vault.store[C.worker_identity(W, self.ws)["token_ref"]]
        other = ConnectFake(self.backend, agent="@owner-desk-other.agent:alpha-fixture.net")
        with self.assertRaises(dc.DeviceConnectError) as e:
            self.connect(other, rotate=True)
        self.assertIn("must answer for", str(e.exception))
        self.assertEqual(self.vault.store[C.worker_identity(W, self.ws)["token_ref"]], old)

        again = ConnectFake(self.backend)
        self.backend.agents[NEW_AGENT]["bearer"] = again.bearer = "bearer-" + secrets.token_hex(16)
        updated = {}
        with unittest.mock.patch.object(C, "update_token", lambda instance, token, **kw: updated.update(
                instance=instance, secret=C.secret_of(token)) or {"instance": instance}):
            out = self.connect(again, rotate=True)
        self.assertEqual((out["agent_id"], out["status"]), (NEW_AGENT, "rotated"))
        self.assertNotIn("welcome", again.started[-1])
        self.assertEqual(updated, {"instance": C.worker_identity(W, self.ws)["instance"], "secret": again.bearer})

    def test_rotate_needs_an_agent(self):
        with self.assertRaises(dc.DeviceConnectError):
            self.connect(ConnectFake(self.backend), rotate=True)




class OwnDirs(Base):
    """A worker's first agent puts it on that agent's own folders before its lane starts; a rotate never does."""

    def setUp(self):
        super().setUp()
        import worker_lane
        lookup = unittest.mock.patch.object(worker_lane, "handler_lookup", lambda ws: ("", ""))
        lookup.start()
        self.addCleanup(lookup.stop)

    def own(self):
        root = C.worker_root(NEW_AGENT, self.ws)
        return root / "tasks", root / "results"

    def test_a_first_agent_starts_the_worker_on_its_agent_s_folders(self):
        import spawn_worker
        seen = []
        out = self.connect(ConnectFake(self.backend),
                           start_lane=lambda row: seen.append(C.worker_dirs(W, self.ws)) or {"ok": True})
        tasks, results = self.own()
        self.assertEqual(out["dirs"], {"state": "own", "own": True})
        self.assertEqual(C.worker_dirs(W, self.ws), (tasks, results))
        self.assertEqual(seen, [(tasks, results)], "the lane first starts on its own folders")
        self.assertTrue((tasks / "archive").is_dir() and (results / "archive").is_dir())
        env = spawn_worker.inbox_env(self.ws, W)
        self.assertEqual((env["SUTANDO_TASKS_DIR"], env["SUTANDO_RESULTS_DIR"], env["SUTANDO_INBOX_KIND"]),
                         (str(tasks), str(results), ""))

    def test_opted_out_the_worker_stays_on_the_shared_folders(self):
        import spawn_worker
        out = self.connect(ConnectFake(self.backend), own_dirs=False)
        self.assertNotIn("dirs", out)
        self.assertIsNone(C.worker_dirs(W, self.ws))
        self.assertEqual(spawn_worker.inbox_env(self.ws, W)["SUTANDO_INBOX_KIND"], "deliveries")

    def test_a_rotate_of_an_existing_shared_worker_keeps_its_folders(self):
        self.connect(ConnectFake(self.backend), own_dirs=False)
        again = ConnectFake(self.backend)
        self.backend.agents[NEW_AGENT]["bearer"] = again.bearer = "bearer-" + secrets.token_hex(16)
        with unittest.mock.patch.object(C, "update_token", lambda instance, token, **kw: {"instance": instance}):
            out = self.connect(again, rotate=True)
        self.assertEqual((out["status"], "dirs" in out), ("rotated", False))
        self.assertIsNone(C.worker_dirs(W, self.ws))
        self.assertNotIn("own_dirs", dc.read_record(self.ws, W))

    def deliver(self, *pairs):
        import pool_attribution as pat
        import pool_delivery as pd
        box = pd.deliveries_dir(self.ws, W)
        box.mkdir(parents=True, exist_ok=True)
        (self.ws / "tasks").mkdir(parents=True, exist_ok=True)
        for task_id, suffix in pairs:
            (self.ws / "tasks" / f"{task_id}.txt").write_text(f"id: {task_id}\ntask: x\n")
            (box / f"{task_id}{suffix}").write_text("")
            pat.record(self.ws, task_id, W)
        return box

    def handler(self, path):
        import worker_lane
        return unittest.mock.patch.object(worker_lane, "handler_lookup", lambda ws: (str(path), ""))

    def test_an_existing_worker_s_delivered_work_is_handed_back_and_nothing_is_lost(self):
        import pool_attribution as pat
        pending = "task-1700000000001"
        box = self.deliver((pending, ".txt"))
        with self.handler(ROOT / "skills" / "worker-pool" / "scripts" / "pool_route_handler.py"):
            out = self.connect(ConnectFake(self.backend))
        self.assertEqual(out["dirs"], {"state": "own", "own": True})
        # Never accepted: handed back to the core, its payload still where the core's watcher reads it.
        self.assertFalse((box / f"{pending}.txt").exists())
        self.assertTrue((self.ws / "tasks" / f"{pending}.txt").is_file())
        self.assertNotEqual(pat.worker_for_task(self.ws, pending), W)

    def test_a_handler_that_fails_after_the_switch_began_leaves_the_worker_on_its_old_inbox(self):
        import spawn_worker
        pending = "task-1700000000001"
        box = self.deliver((pending, ".txt"))
        failing = self.ws / "failing-handler"
        failing.write_text("#!/bin/sh\necho handler broke >&2\nexit 3\n")
        failing.chmod(0o755)
        seen = []
        with self.handler(failing):
            out = self.connect(ConnectFake(self.backend),
                               start_lane=lambda row: seen.append(C.worker_dirs(W, self.ws)) or {"ok": True})
        self.assertIsNone(C.worker_dirs(W, self.ws), "not on its own folders while its work is still delivered")
        self.assertEqual(seen, [None], "its lane starts on the shared folders")
        self.assertEqual(spawn_worker.inbox_env(self.ws, W)["SUTANDO_INBOX_KIND"], "deliveries")
        self.assertTrue((box / f"{pending}.txt").is_file(), "the delivered work stays where its seat reads it")
        self.assertEqual(list((C.worker_root(NEW_AGENT, self.ws) / "tasks").glob("*.txt")), [])
        self.assertEqual((out["status"], out["dirs"]["own"], out["dirs"]["state"]), ("ok", False, "migrating"))
        self.assertIn("handler broke", out["dirs"]["why"])

    def test_a_switch_that_cannot_be_made_is_reported_and_the_identity_and_lane_stay(self):
        import worker_lane
        starts = []
        with unittest.mock.patch.object(worker_lane, "handler_lookup", lambda ws: ("", "lookup failed")):
            out = self.connect(ConnectFake(self.backend), start_lane=lambda row: starts.append(row) or {"ok": True})
        self.assertEqual(out["status"], "ok")
        self.assertEqual((out["dirs"]["own"], out["dirs"]["state"]), (False, "shared"))
        self.assertIn("lookup failed", out["dirs"]["why"])
        self.assertIsNone(C.worker_dirs(W, self.ws))
        self.assertEqual(len(starts), 1)

    def test_the_folder_switch_runs_without_holding_the_roster_fence(self):
        import fcntl
        import pool_roster as pr
        import worker_lane
        real, free = worker_lane.migrate_dirs, []

        def switch(worker, ws, **kw):
            with open(pr._lock_path(ws), "a+") as fh:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    free.append(True)
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except BlockingIOError:
                    free.append(False)
            return real(worker, ws, **kw)
        with unittest.mock.patch.object(worker_lane, "migrate_dirs", switch):
            out = self.connect(ConnectFake(self.backend), start_lane=lambda row: {"ok": True})
        self.assertEqual((free, out["dirs"]["state"]), ([True], "own"))

    def test_a_worker_retired_during_the_folder_switch_gets_no_lane(self):
        import pool_roster as pr
        import worker_lane
        real, starts = worker_lane.migrate_dirs, []

        def switch_then_retire(worker, ws, **kw):
            got = real(worker, ws, **kw)
            # A retire waits on the fence: a thread, so a fence still held here cannot hang the test.
            retire = threading.Thread(target=pr.set_worker_state, args=(ws, W, "retired"),
                                      kwargs={"keep_bindings": True}, daemon=True)
            retire.start()
            retire.join(5)
            return got
        with unittest.mock.patch.object(worker_lane, "migrate_dirs", switch_then_retire), \
                self.assertRaises(dc.DeviceConnectError) as e:
            self.connect(ConnectFake(self.backend), start_lane=lambda row: starts.append(row) or {"ok": True})
        self.assertEqual((e.exception.status, starts), ("worker_retired", []))

    def test_a_switch_that_raises_is_reported_and_never_raised(self):
        import worker_lane
        with unittest.mock.patch.object(worker_lane, "migrate_dirs", side_effect=RuntimeError("boom")):
            out = self.connect(ConnectFake(self.backend))
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["dirs"], {"state": "shared", "own": False, "why": "RuntimeError: boom"})

    def test_the_cli_names_the_command_that_finishes_a_switch_that_stopped(self):
        import worker_lane
        with unittest.mock.patch.object(worker_lane, "handler_lookup", lambda ws: ("", "lookup failed")):
            rc, out = self.run_flow(["--workspace", str(self.ws), "add", "Reviewer", "--device-flow", "--label",
                                     "reviewer"], ConnectFake(self.backend), [True])
        self.assertEqual((rc, json.loads(out[-1])["dirs"]), (0, "shared"), out)
        self.assertTrue(any("lookup failed" in line and f"migrate-dirs --worker {W} --apply" in line
                            for line in out), out)

    def run_flow(self, argv, fake, approve):
        real, out = dc.connect, []

        def sleep(seconds):
            self.backend.sleep(seconds)
            if approve:
                fake.approve()

        def wired(worker, **kw):
            kw.update(request=fake.request, preview=self.preview, deliver=self.sent.append, vault=self.vault,
                      sleep=sleep, clock=self.backend.clock)
            return real(worker, **kw)
        with unittest.mock.patch.object(dc, "connect", wired), \
                unittest.mock.patch.object(C, "start_added", lambda row, **kw: {"ok": True}), \
                unittest.mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            rc = pool_identity.main(argv)
        return rc, out

    def test_the_manual_device_flow_add_switches_by_default(self):
        rc, out = self.run_flow(["--workspace", str(self.ws), "add", "Reviewer", "--device-flow", "--label",
                                 "reviewer"], ConnectFake(self.backend), [True])
        self.assertEqual((rc, json.loads(out[-1])["dirs"]), (0, "own"), out)
        self.assertEqual(C.worker_dirs(W, self.ws), self.own())

    def test_shared_dirs_opts_out_and_a_resend_keeps_the_opt_out(self):
        fake, approve = ConnectFake(self.backend, expires_in=60), []
        argv = ["--workspace", str(self.ws), "add", "Reviewer", "--device-flow", "--label", "reviewer", "--shared-dirs"]
        self.assertEqual(self.run_flow(argv, fake, approve)[0], 1)
        self.assertIs(dc.read_record(self.ws, W)["own_dirs"], False)
        spawned = []
        self.assertEqual(dc.resend(W, workspace=self.ws, spawn=lambda a: spawned.append(a) or 1)["status"], "started")
        self.assertIn("--shared-dirs", spawned[0])
        approve.append(True)
        rc, out = self.run_flow(spawned[0][2:], fake, approve)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("dirs", json.loads(out[-1]))
        self.assertIsNone(C.worker_dirs(W, self.ws))

    def paste(self, *extra):
        token = self.backend.add_agent(NEW_AGENT, "bearer-" + secrets.token_hex(16))
        server = str(self.preview(token).get("server") or "")
        real, out = C.add_worker_identity, []
        with unittest.mock.patch.object(C, "preview_connection", self.preview), \
                unittest.mock.patch.object(C, "add_worker_identity",
                                           lambda *a, **kw: real(*a, vault=self.vault, **kw)), \
                unittest.mock.patch.object(C, "start_added", lambda row, **kw: {"ok": True}), \
                unittest.mock.patch.object(pool_manage, "reseat", lambda *a, **kw: {"result": "skipped"}), \
                unittest.mock.patch("sys.stdin", io.StringIO(token + "\n")), \
                unittest.mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            rc = pool_identity.main(["--workspace", str(self.ws), "add", "Reviewer", "-", "--repo", str(ROOT),
                                     "--logs-dir", str(self.ws / "logs"), "--yes", "--expected-server", server,
                                     *extra])
        return rc, out

    def test_a_pasted_token_first_agent_switches_too(self):
        rc, out = self.paste()
        self.assertEqual(rc, 0, out)
        self.assertIn("dirs: own", out)
        self.assertEqual(C.worker_dirs(W, self.ws), self.own())

    def test_a_pasted_token_add_for_a_worker_retired_meanwhile_saves_nothing(self):
        import pool_roster as pr
        token = self.backend.add_agent(NEW_AGENT, "bearer-" + secrets.token_hex(16))
        server = str(self.preview(token).get("server") or "")
        starts, out, real = [], [], C.add_worker_identity

        def preview_then_retire(tok, **kw):
            seen = self.preview(tok, **kw)
            pr.set_worker_state(self.ws, W, "retired", keep_bindings=True)
            return seen
        with unittest.mock.patch.object(C, "preview_connection", preview_then_retire), \
                unittest.mock.patch.object(C, "add_worker_identity",
                                           lambda *a, **kw: real(*a, vault=self.vault, **kw)), \
                unittest.mock.patch.object(C, "start_added", lambda row, **kw: starts.append(row) or {"ok": True}), \
                unittest.mock.patch.object(pool_manage, "reseat", lambda *a, **kw: {"result": "skipped"}), \
                unittest.mock.patch("sys.stdin", io.StringIO(token + "\n")), \
                unittest.mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            rc = pool_identity.main(["--workspace", str(self.ws), "add", "Reviewer", "-", "--repo", str(ROOT),
                                     "--logs-dir", str(self.ws / "logs"), "--yes", "--expected-server", server])
        self.assertEqual(rc, 1, out)
        self.assertIsNone(C.worker_identity(W, self.ws))
        self.assertEqual((C.worker_dirs(W, self.ws), starts), (None, []))
        self.assertFalse((self.ws / "agents").exists())

    def test_a_resend_of_a_record_from_before_the_folder_switch_keeps_the_shared_folders(self):
        dc.write_record(self.ws, W, {"label": "reviewer", "state": "expired", "rotate": False,
                                     "expires_at": self.backend.clock() - 1})
        spawned = []
        self.assertEqual(dc.resend(W, workspace=self.ws, spawn=lambda a: spawned.append(a) or 1)["status"], "started")
        self.assertIn("--shared-dirs", spawned[0])
        dc.write_record(self.ws, W, {"label": "reviewer", "state": "expired", "rotate": False, "own_dirs": True,
                                     "expires_at": self.backend.clock() - 1})
        spawned.clear()
        dc.resend(W, workspace=self.ws, spawn=lambda a: spawned.append(a) or 1)
        self.assertNotIn("--shared-dirs", spawned[0])

    def test_a_pasted_token_with_shared_dirs_stays_shared(self):
        rc, out = self.paste("--shared-dirs")
        self.assertEqual(rc, 0, out)
        self.assertFalse(any(line.startswith("dirs:") for line in out), out)
        self.assertIsNone(C.worker_dirs(W, self.ws))


class Cli(Base):
    def test_add_device_flow_prints_one_json_line_without_a_secret(self):
        fake = ConnectFake(self.backend)
        real = dc.connect

        def wired(worker, **kw):
            kw.update(request=fake.request, preview=self.preview, deliver=self.sent.append, vault=self.vault,
                      sleep=lambda s: (self.backend.sleep(s), fake.approve()), clock=self.backend.clock)
            return real(worker, **kw)
        out = []
        with unittest.mock.patch.object(dc, "connect", wired), \
                unittest.mock.patch.object(C, "start_added", lambda row, **kw: {"ok": True}), \
                unittest.mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            rc = pool_identity.main(["--workspace", str(self.ws), "add", "Reviewer", "--device-flow",
                                     "--label", "reviewer"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out[-1]), {"agent_id": NEW_AGENT, "status": "ok", "seat": "skipped", "dirs": "own"})
        self.assertNoSecret(fake, *out)

    def test_a_new_identity_restarts_the_running_seat_and_a_rotate_does_not(self):
        calls = []
        with unittest.mock.patch.object(pool_manage, "reseat",
                                        lambda ws, repo, wid, **kw: calls.append(wid) or {"result": "reseated"}):
            rc, out, _ = self.run_cli(ConnectFake(self.backend))
            self.assertEqual((rc, json.loads(out[-1])["seat"]), (0, "reseated"))
            self.assertEqual(calls, [W])
            with unittest.mock.patch.object(C, "update_token", lambda instance, token, **kw: {"instance": instance}):
                rc, out, _ = self.run_cli(ConnectFake(self.backend), verb="rotate")
        self.assertNotIn("seat", json.loads(out[-1]))
        self.assertEqual(calls, [W])

    def test_a_seat_that_owes_work_is_left_and_the_owner_is_told_how_to_restart_it(self):
        with unittest.mock.patch.object(pool_manage, "reseat", lambda *a, **kw: {
                "result": "deferred", "why": "it owes 1 task(s)"}):
            rc, out, _ = self.run_cli(ConnectFake(self.backend))
        self.assertEqual((rc, json.loads(out[-1])["seat"]), (0, "deferred"))
        self.assertTrue(any(f"restart it with: pool_manage.py reseat {W}" in line for line in out), out)

    def run_cli(self, fake, during_wait=None, *, patch_start=True, extra=(), verb="add", approve=True):
        real, out, starts = dc.connect, [], []

        def wired(worker, **kw):
            def sleep(s):
                self.backend.sleep(s)
                if during_wait is not None and not fake.approved:
                    during_wait()
                if approve:
                    fake.approve()
            kw.update(request=fake.request, preview=self.preview, deliver=self.sent.append, vault=self.vault,
                      sleep=sleep, clock=self.backend.clock)
            return real(worker, **kw)
        recorder = (lambda row, **kw: starts.append(row) or {"ok": True}) if patch_start else C.start_added
        with unittest.mock.patch.object(dc, "connect", wired), \
                unittest.mock.patch.object(C, "start_added", recorder), \
                unittest.mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            rc = pool_identity.main(["--workspace", str(self.ws), verb, "Reviewer", "--device-flow",
                                     "--label", "reviewer", *extra])
        return rc, out, starts

    def test_a_worker_retired_during_the_approval_wait_gets_no_identity_and_no_lane(self):
        import pool_roster as pr

        def retire():
            pr.set_worker_state(self.ws, W, "retired", keep_bindings=True)
            C.retire_worker_identity(W, workspace=self.ws, vault=self.vault)
        fake = ConnectFake(self.backend)
        rc, out, starts = self.run_cli(fake, during_wait=retire)
        self.assertEqual(rc, 1, out)
        self.assertEqual(json.loads(out[-1]), {"status": "worker_retired"})
        self.assertIsNone(C.worker_identity(W, self.ws))
        self.assertEqual(starts, [])
        self.assertEqual(pr.load_roster(self.ws)["workers"][W]["state"], "retired")
        self.assertNoSecret(fake, *out)

    def test_control_a_live_worker_saves_and_starts_its_lane_once(self):
        rc, out, starts = self.run_cli(ConnectFake(self.backend))
        self.assertEqual((rc, json.loads(out[-1])["status"]), (0, "ok"))
        self.assertEqual([r["instance"] for r in starts], [C.worker_identity(W, self.ws)["instance"]])

    def test_a_lane_that_does_not_start_is_reported_and_no_start_skips_it(self):
        fake = ConnectFake(self.backend)
        out = []

        def broken(row, **kw):
            raise C.ConnectionsError("bridge refused")
        with unittest.mock.patch.object(C, "start_added", broken):
            rc, out, _ = self.run_cli(fake, patch_start=False)
        self.assertEqual((rc, json.loads(out[-1])["status"]), (1, "stored_lane_not_started"))
        self.assertTrue(any("bridge refused" in line for line in out))
        C.retire_worker_identity(W, workspace=self.ws, vault=self.vault)
        rc, out, starts = self.run_cli(ConnectFake(self.backend, agent="@owner-desk-two.agent:alpha-fixture.net"),
                                       extra=["--no-start"])
        self.assertEqual((rc, json.loads(out[-1])["status"], starts), (0, "ok", []), out)

    def test_rotate_through_the_cli_and_a_missing_label(self):
        self.run_cli(ConnectFake(self.backend))
        again = ConnectFake(self.backend)
        self.backend.agents[NEW_AGENT]["bearer"] = again.bearer = "bearer-" + secrets.token_hex(16)
        with unittest.mock.patch.object(C, "update_token", lambda instance, token, **kw: {"instance": instance}):
            rc, out, starts = self.run_cli(again, verb="rotate")
        self.assertEqual((rc, json.loads(out[-1]), starts), (0, {"agent_id": NEW_AGENT, "status": "rotated"}, []))
        err = []
        with unittest.mock.patch("builtins.print", lambda *a, **k: err.append(" ".join(map(str, a)))):
            rc = pool_identity.main(["--workspace", str(self.ws), "add", "Reviewer", "--device-flow"])
        self.assertEqual(rc, 2)
        self.assertIn("needs --label", err[-1])

    def test_an_expired_link_prints_its_own_status(self):
        rc, out, starts = self.run_cli(ConnectFake(self.backend, expires_in=60), during_wait=lambda: None,
                                       approve=False)
        self.assertEqual((rc, json.loads(out[-1]), starts), (1, {"status": "expired"}, []))
        self.assertIn("Ask me for a new link", self.sent[-1])

    def test_a_pasted_token_still_needs_repo_and_logs_dir(self):
        with self.assertRaises(SystemExit):
            with unittest.mock.patch("sys.stderr"):
                pool_identity.main(["--workspace", str(self.ws), "add", "Reviewer", "-"])


DM = "!owner-dm:alpha-fixture.net"


class FakeActions:
    """room.message.send as the server answers it; `refuse` makes every send an error."""

    def __init__(self, refuse=False):
        self.calls, self.refuse = [], refuse

    def execute(self, action, arguments, *, operation_id="", room_id=""):
        self.calls.append({"action": action, "arguments": arguments, "operation_id": operation_id, "room": room_id})
        if self.refuse:
            return {"is_error": True, "code": "FORBIDDEN"}
        return {"result": {"event_id": f"$card{len(self.calls)}"}}

    def cards(self):
        return [c["arguments"]["extra_content"]["space.ag2.card"] for c in self.calls]


def card_task(said, *, tier="owner", user=None, kind="dm", reply_to="", click=None):
    return "\n".join(["id: task-card-1", "task_layout: mid", f"card_click: {json.dumps(click) if click else ''}",
                      f"task: {said}", "source: ag2space", f"channel_id: {DM}", f"channel_kind: {kind}",
                      f"user_id: {user}", f"access_tier: {tier}", f"reply_to_event: {reply_to}"]) + "\n"


class CardsBase(Base):
    def setUp(self):
        super().setUp()
        self.actions = FakeActions()
        self.sink = dc.CardSink(self.actions.execute, DM, self.ws)
        host = unittest.mock.patch("util_paths._host_label", lambda: "desk-mini")
        host.start()
        self.addCleanup(host.stop)

    def connect(self, fake, **kw):
        kw.setdefault("cards", self.sink)
        return super().connect(fake, **kw)


class Cards(CardsBase):

    def test_the_owner_gets_an_approval_card_then_a_done_card_and_no_text(self):
        fake = ConnectFake(self.backend)
        self.connect(fake, worker_label="Pylon", display_name="Reviewer")
        self.assertEqual(self.sent, [])
        pending, done = self.actions.cards()
        self.assertEqual((pending["state"], done["state"]), ("pending", "done"))
        self.assertEqual((pending["header"].get("status"), done["header"]["status"]), (None, {"label": "Approved"}))
        self.assertEqual(done["header"]["avatar"], {"mxid": NEW_AGENT})
        self.assertNotRegex(json.dumps(self.actions.cards(), ensure_ascii=False) + "".join(
            c["arguments"]["body"] for c in self.actions.calls), "[\u2713\u2714\u2705\u274c\u26a0]")
        self.assertEqual(pending["id"], f"worker-approval:{W}:{C.read_rows(self.ws)[0]['server']}")
        self.assertEqual(pending["header"]["title"], "Pylon")
        self.assertEqual(pending["header"]["avatar"], {"seed": "reviewer"})
        self.assertIn("desk-mini", pending["header"]["subtitle"])
        button = pending["buttons"][0]
        self.assertEqual((button["kind"], button["style"]), ("url", "primary"))
        self.assertIn("/api/connect-page?code=U-", button["url"])
        self.assertNotIn("input", pending)
        self.assertEqual(pending["expires_at"], int(dc.read_record(self.ws, W)["expires_at"] * 1000))
        body = self.actions.calls[0]["arguments"]["body"]
        self.assertNotIn("\n", body)
        self.assertIn("[Approve on alpha-fixture.net](https://", body)
        self.assertEqual(self.actions.calls[1]["arguments"]["reply_to"], "$card1")
        kinds = [(b["kind"], b.get("user_id") or b.get("reply"), b.get("disabled")) for b in done["buttons"]]
        self.assertEqual(kinds, [("open_dm", NEW_AGENT, False), ("reply", "Add reviewer to a room", False)])
        self.assertNotIn("**", json.dumps(self.actions.cards()))
        self.assertTrue(all(c["room"] == DM and c["action"] == "room.message.send" for c in self.actions.calls))
        self.assertEqual(len({c["operation_id"] for c in self.actions.calls}), 2)
        self.assertNoSecret(fake, json.dumps(self.actions.calls))
        rec = dc.read_record(self.ws, W)
        self.assertEqual((rec["state"], rec["event_id"], rec["label"]), ("done", "$card2", "reviewer"))
        self.assertNoSecret(fake, json.dumps(rec))

    def test_an_expired_link_turns_the_card_to_expired_with_a_resend_reply(self):
        fake = ConnectFake(self.backend, expires_in=60)
        with self.assertRaises(dc.DeviceConnectError):
            self.connect(fake, approve_after=None)
        expired = self.actions.cards()[-1]
        self.assertEqual((expired["state"], expired["header"]["status"]), ("expired", {"label": "Link expired"}))
        self.assertEqual(expired["buttons"][0], {"label": f"Get a new link for {W}", "kind": "reply", "style": "primary",
                                                 "reply": f"Get a new link for {W}",
                                                 "command": f"card:worker-approval:{W}:resend", "disabled": False})
        self.assertEqual(self.sent, [])
        self.assertEqual(dc.read_record(self.ws, W)["state"], "expired")

    def test_a_card_the_server_refuses_falls_back_to_the_text_note(self):
        refusing = FakeActions(refuse=True)
        self.connect(ConnectFake(self.backend), cards=dc.CardSink(refusing.execute, DM))
        self.assertEqual(len(self.sent), 2)
        self.assertIn("/api/connect-page?code=U-", self.sent[0])
        self.assertTrue(self.sent[1].startswith("[dm-only]\n**Done:"))

    def test_a_rotate_done_card_offers_only_the_dm(self):
        self.connect(ConnectFake(self.backend))
        with unittest.mock.patch.object(C, "update_token", lambda instance, token, **kw: {"instance": instance}):
            self.connect(ConnectFake(self.backend), rotate=True)
        done = self.actions.cards()[-1]
        self.assertEqual([b["kind"] for b in done["buttons"]], ["open_dm"])

    def test_default_cards_need_the_owner_dm(self):
        core = dc.pp.core_lane(self.ws, None)
        self.assertIsNone(dc.default_cards(self.ws, core))
        with unittest.mock.patch.object(C, "owner_dm", lambda row, ws=None: DM), \
                unittest.mock.patch.object(dc.pp, "core_actions", lambda ws, lane, **kw: (self.actions, core)):
            sink = dc.default_cards(self.ws, core)
        self.assertEqual((sink.room, sink.execute), (DM, self.actions.execute))

    def test_the_owner_dm_comes_from_the_core_s_routing_record_and_a_lane_without_actions_gets_none(self):
        core = dc.pp.core_lane(self.ws, None)
        state = self.ws / "state"
        state.mkdir(parents=True, exist_ok=True)
        (state / f"owner-routing.{core['instance']}.json").write_text(json.dumps(
            {"owner_dm": DM, "private": True, "identity": core.get("agent_mxid")}))
        self.assertEqual(C.owner_dm(core, self.ws), DM)
        actions, row = dc.pp.core_actions(self.ws, None, vault=self.vault)
        self.assertEqual(row["instance"], core["instance"])
        with unittest.mock.patch.object(dc.pp, "core_actions", side_effect=dc.pp.ProvisionError("no lane")):
            self.assertIsNone(dc.default_cards(self.ws, core))

    def test_an_unreadable_record_reads_as_none_and_a_failed_keep_is_ignored(self):
        path = dc.record_path(self.ws, W)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        self.assertEqual(dc.read_record(self.ws, W), {})
        with unittest.mock.patch.object(dc, "write_record", side_effect=OSError("disk full")):
            dc._keep(self.ws, W, {"state": "pending"})
        body, card = dc.expired_card(W, "Pylon", "reviewer", 0, server="", subtitle="Worker")
        with unittest.mock.patch.object(dc.issued_cards, "record", side_effect=OSError("disk full")):
            self.assertEqual(self.sink.show(body, card, "op-x"), "$card1")


class Resend(CardsBase):
    def expire(self):
        with self.assertRaises(dc.DeviceConnectError):
            self.connect(ConnectFake(self.backend, expires_in=60), approve_after=None, display_name="Reviewer")

    def click(self, said):
        return {"card_id": dc.card_id(W, str(dc.pp.core_lane(self.ws, None).get("server") or "")), "action": said}

    def reply(self, said, **kw):
        path = self.ws / "tasks" / "task-card-1.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        if "user" not in kw:
            kw["user"] = dc.pp.core_lane(self.ws, None)["owner_mxid"]
        kw.setdefault("reply_to", dc.read_record(self.ws, W).get("event_id", ""))
        if "click" not in kw:
            kw["click"] = self.click(said)
        path.write_text(card_task(said, **kw))
        out, spawned = [], []
        with unittest.mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))), \
                unittest.mock.patch.object(dc.subprocess, "Popen", lambda argv, **k: spawned.append(argv)):
            rc = pool_identity.main(["--workspace", str(self.ws), "card-reply", "--task-file", str(path)])
        return rc, json.loads(out[-1]), spawned

    def test_the_owner_s_resend_starts_a_fresh_flow_in_the_background(self):
        self.expire()
        rc, out, spawned = self.reply(dc.resend_text(W))
        self.assertEqual((rc, out), (0, {"status": "started"}))
        argv = spawned[0]
        self.assertEqual(argv[argv.index("add") + 1:argv.index("add") + 5], [W, "--device-flow", "--label", "reviewer"])
        self.assertIn("Reviewer", argv)
        self.assertEqual(dc.read_record(self.ws, W)["state"], "resending")
        rc, out, spawned = self.reply(dc.resend_text(W))
        self.assertEqual((rc, out["status"], spawned), (1, "refused", []))

    def test_anyone_but_the_owner_in_their_dm_is_ordinary_chat(self):
        self.expire()
        for kw in ({"tier": "team"}, {"user": "@someone:alpha-fixture.net"}, {"kind": "room"}, {"tier": ""}):
            rc, out, spawned = self.reply(dc.resend_text(W), **kw)
            self.assertEqual((rc, out["status"], out["say"], spawned),
                             (1, "forged_or_stale_click", dc.ac.UNMATCHED_CLICK, []), kw)
        self.assertEqual(dc.read_record(self.ws, W)["state"], "expired")

    def test_a_reply_to_a_card_this_agent_did_not_post_is_ordinary_chat(self):
        self.expire()
        for reply_to in ("$forged-by-a-member", ""):
            rc, out, spawned = self.reply(dc.resend_text(W), reply_to=reply_to)
            self.assertEqual((rc, out["status"], spawned), (1, "forged_or_stale_click", []), reply_to)
        self.assertEqual(dc.read_record(self.ws, W)["state"], "expired")

    def test_a_payload_the_card_did_not_offer_starts_nothing(self):
        self.connect(ConnectFake(self.backend))
        rc, out, spawned = self.reply(dc.resend_text(W))
        self.assertEqual((rc, out["status"], spawned), (1, "forged_or_stale_click", []))
        rc, out, spawned = self.reply("Add reviewer to a room")
        self.assertEqual((rc, out, spawned), (1, {"status": "owner_words", "words": "Add reviewer to a room"}, []))
        self.expire()
        for said in ("Blow it up", "Get a new link for other"):
            rc, out, spawned = self.reply(said)
            self.assertEqual((rc, out["status"], spawned), (1, "forged_or_stale_click", []), said)
        dc.write_record(self.ws, W, {**dc.read_record(self.ws, W), "state": "done"})
        self.assertIn("already has its own agent", dc.resend(W, workspace=self.ws)["why"])

    def test_resend_without_a_card_or_whose_spawn_fails_starts_nothing(self):
        self.assertEqual(dc.resend(W, workspace=self.ws)["status"], "refused")
        self.expire()
        started = []
        self.assertEqual(dc.resend(W, workspace=self.ws, spawn=started.append), {"status": "started"})
        self.assertEqual(len(started), 1)
        dc.write_record(self.ws, W, {**dc.read_record(self.ws, W), "state": "expired"})

        def boom(argv):
            raise OSError("no exec")
        out = dc.resend(W, workspace=self.ws, spawn=boom)
        self.assertEqual(out["status"], "failed")
        self.assertIn("OSError", out["why"])
        self.assertEqual(dc.read_record(self.ws, W)["state"], "expired")

    def test_an_unreadable_task_a_lane_that_cannot_be_read_or_a_retired_worker_is_refused(self):
        out = []
        with unittest.mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            rc = pool_identity.main(["--workspace", str(self.ws), "card-reply", "--task-file",
                                     str(self.ws / "tasks" / "absent.txt")])
        self.assertEqual((rc, json.loads(out[-1])["status"]), (2, "refused"))
        self.expire()
        owner, click = dc.pp.core_lane(self.ws, None)["owner_mxid"], self.click(dc.resend_text(W))
        with unittest.mock.patch.object(pool_identity.pool_provision, "core_lane",
                                        side_effect=dc.pp.ProvisionError("no core lane")):
            rc, got, spawned = self.reply(dc.resend_text(W), user=owner, click=click)
        self.assertEqual((rc, got["status"], got["why"], spawned),
                         (1, "forged_or_stale_click", "the owner is not known", []))
        with unittest.mock.patch.object(pool_identity.pr, "load_roster",
                                        lambda ws: {"workers": {W: {"state": "retired"}}}):
            rc, got, spawned = self.reply(dc.resend_text(W))
        self.assertEqual((rc, got["status"], spawned), (2, "refused", []))
        self.assertIn("no live pool worker", got["why"])

    def child(self, argv, **patches):
        """Run the detached child's own CLI line in this process, as the spawned process would."""
        out = []
        with contextlib.ExitStack() as stack:
            for target, value in patches.items():
                stack.enter_context(unittest.mock.patch(target, value))
            stack.enter_context(unittest.mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))))
            rc = pool_identity.main(argv[2:])
        return rc, out

    def owner_notes(self):
        return [p.read_text() for p in sorted((self.ws / "results").glob("proactive-*"))]

    def test_a_child_whose_start_fails_frees_the_button_and_tells_the_owner(self):
        self.expire()
        rc, out, spawned = self.reply(dc.resend_text(W))
        self.assertEqual((rc, out["status"]), (0, "started"))
        self.assertEqual(dc.read_record(self.ws, W)["state"], "resending")
        boom = unittest.mock.Mock(side_effect=dc.DeviceConnectError("the server answered 503 (busy)"))
        rc, _ = self.child(spawned[0], **{"pool_device_connect.start": boom})
        self.assertEqual(rc, 1)
        rec = dc.read_record(self.ws, W)
        self.assertEqual((rec["state"], rec["why"]), ("failed", "the server answered 503 (busy)"))
        self.assertFalse(any(k.startswith("resend_") for k in rec))
        notes = self.owner_notes()
        self.assertTrue(any("couldn't make a new approval link" in n and "503" in n for n in notes), notes)
        rc, out, spawned = self.reply(dc.resend_text(W))
        self.assertEqual((rc, out["status"], len(spawned)), (0, "started", 1))

    def test_a_child_refused_by_the_identity_check_frees_the_button(self):
        self.expire()
        _, _, spawned = self.reply(dc.resend_text(W))
        rc, _ = self.child(spawned[0], **{"connections.worker_identity": lambda w, ws=None, server=None: {"instance": "x"}})
        self.assertEqual(rc, 1)
        self.assertIn("already has an agent", dc.read_record(self.ws, W)["why"])
        self.assertEqual(self.reply(dc.resend_text(W))[1]["status"], "started")

    def test_a_child_that_crashes_frees_the_button_and_says_so(self):
        self.expire()
        _, _, spawned = self.reply(dc.resend_text(W))
        with self.assertRaises(RuntimeError):
            self.child(spawned[0], **{"pool_device_connect.connect": unittest.mock.Mock(side_effect=RuntimeError("x"))})
        self.assertEqual(dc.read_record(self.ws, W)["why"], "it stopped (RuntimeError)")

    def test_a_child_that_dies_on_its_arguments_is_stale_at_once(self):
        self.expire()
        dead = subprocess.Popen([sys.executable, "-c", ""])
        dead.wait()
        argv = []
        self.assertEqual(dc.resend(W, workspace=self.ws, spawn=lambda a: argv.append(a) or dead.pid)["status"], "started")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.child(argv[0] + ["--no-such-flag"])
        self.assertEqual((dc.read_record(self.ws, W)["state"], dc.read_record(self.ws, W)["resend_pid"]),
                         ("resending", dead.pid))
        self.assertEqual(dc.resend(W, workspace=self.ws, spawn=lambda a: None)["status"], "started")

    def test_a_live_resend_refuses_a_second_tap_until_it_goes_stale(self):
        self.expire()
        self.assertEqual(dc.resend(W, workspace=self.ws, spawn=lambda a: os.getpid())["status"], "started")
        out = dc.resend(W, workspace=self.ws, spawn=lambda a: None)
        self.assertEqual(out["status"], "refused")
        self.assertIn("already on its way", out["why"])
        later = lambda: time.time() + dc.RESEND_STALE_S + 1
        self.assertEqual(dc.resend(W, workspace=self.ws, spawn=lambda a: None, clock=later)["status"], "started")

    def test_a_child_that_finishes_before_the_parent_records_its_pid_keeps_what_it_wrote(self):
        self.expire()
        ran = []

        def child_runs_first(argv):
            ran.append(self.connect(ConnectFake(self.backend), display_name="Reviewer"))
            return os.getpid()
        self.assertEqual(dc.resend(W, workspace=self.ws, spawn=child_runs_first), {"status": "started"})
        rec = dc.read_record(self.ws, W)
        self.assertEqual((rec["state"], "resend_pid" in rec, "resend_id" in rec), ("done", False, False))
        self.assertEqual(C.worker_identity(W, self.ws)["agent_mxid"], ran[0]["agent_id"])
        self.assertIn("already has its own agent", dc.resend(W, workspace=self.ws, spawn=lambda a: None)["why"])

    def test_a_child_still_pending_when_the_pid_arrives_is_not_put_back_to_resending(self):
        self.expire()
        pending = {"label": "reviewer", "worker_label": W, "state": "pending", "expires_at": time.time() + 600,
                   "event_id": "$new"}
        dc.resend(W, workspace=self.ws, spawn=lambda argv: dc._keep(self.ws, W, pending) or os.getpid())
        self.assertEqual(dc.read_record(self.ws, W), pending)

        def fails_after_the_child_wrote(argv):
            dc._keep(self.ws, W, pending)
            raise OSError("no exec")
        dc.write_record(self.ws, W, {**pending, "state": "expired"})
        self.assertEqual(dc.resend(W, workspace=self.ws, spawn=fails_after_the_child_wrote)["status"], "failed")
        self.assertEqual(dc.read_record(self.ws, W), pending)

    def test_the_pid_is_recorded_while_the_claim_is_still_this_attempt_s(self):
        self.expire()
        dc.resend(W, workspace=self.ws, spawn=lambda argv: os.getpid())
        rec = dc.read_record(self.ws, W)
        self.assertEqual((rec["state"], rec["resend_pid"]), ("resending", os.getpid()))

    def test_two_clicks_at_once_start_one_flow(self):
        self.expire()
        barrier, spawned, results = threading.Barrier(2), [], []

        def spawn(argv):
            spawned.append(argv)
            time.sleep(0.2)

        def click():
            barrier.wait()
            results.append(dc.resend(W, workspace=self.ws, spawn=spawn)["status"])
        threads = [threading.Thread(target=click) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((sorted(results), len(spawned)), (["refused", "started"], 1))

    def failing_resend(self, **kw):
        self.expire()
        ids = []
        dc.resend(W, workspace=self.ws, spawn=lambda argv: ids.append(argv[argv.index("--resend-id") + 1]))
        return dc.resend_failed(self.ws, W, ids[0], "the server answered 503 (busy)", **kw)

    def test_a_failed_resend_shows_an_error_card_whose_button_tries_again(self):
        self.assertTrue(self.failing_resend(cards=self.sink))
        failed = self.actions.cards()[-1]
        self.assertEqual((failed["state"], failed["header"]["status"]), ("error", {"label": "Couldn't make a link"}))
        self.assertEqual(failed["id"], self.actions.cards()[0]["id"])
        self.assertIn("503", failed["text"])
        self.assertEqual(failed["buttons"][0]["command"], f"card:worker-approval:{W}:resend")
        self.assertEqual(self.actions.calls[-1]["arguments"]["reply_to"], "$card2")
        self.assertEqual((self.sent, self.owner_notes()), ([], []))
        rec = dc.read_record(self.ws, W)
        self.assertEqual((rec["state"], rec["event_id"]), ("failed", "$card3"))
        rc, out, spawned = self.reply(dc.resend_text(W))
        self.assertEqual((rc, out["status"], len(spawned)), (0, "started", 1))

    def test_a_failed_resend_card_that_cannot_be_posted_is_said_in_text(self):
        refusing = FakeActions(refuse=True)
        self.assertTrue(self.failing_resend(cards=dc.CardSink(refusing.execute, DM)))
        self.assertTrue(any("couldn't make a new approval link" in n for n in self.owner_notes()))
        self.assertEqual(dc.read_record(self.ws, W)["event_id"], "$card2")

    def test_a_failed_resend_finds_the_core_s_own_cards_and_survives_a_missing_lane(self):
        core = dc.pp.core_lane(self.ws, None)
        with unittest.mock.patch.object(C, "owner_dm", lambda row, ws=None: DM), \
                unittest.mock.patch.object(dc.pp, "core_actions", lambda ws, lane, **kw: (self.actions, core)):
            self.assertTrue(self.failing_resend())
        self.assertEqual(self.actions.cards()[-1]["state"], "error")
        with unittest.mock.patch.object(dc.pp, "core_lane", side_effect=dc.pp.ProvisionError("no lane")):
            ids = []
            dc.resend(W, workspace=self.ws, spawn=lambda argv: ids.append(argv[argv.index("--resend-id") + 1]))
            self.assertTrue(dc.resend_failed(self.ws, W, ids[0], "x"))
        self.assertEqual(len(self.owner_notes()), 1)
        with unittest.mock.patch.object(dc, "failed_card", side_effect=dc.ac.CardError("too long")):
            dc.resend(W, workspace=self.ws, spawn=lambda argv: ids.append(argv[argv.index("--resend-id") + 1]))
            self.assertTrue(dc.resend_failed(self.ws, W, ids[-1], "x", cards=self.sink))
        self.assertEqual(len(self.owner_notes()), 2)

    def test_a_resend_failure_for_another_attempt_changes_nothing(self):
        self.expire()
        dc.resend(W, workspace=self.ws, spawn=lambda a: None)
        self.assertFalse(dc.resend_failed(self.ws, W, "not-this-attempt", "x", deliver=self.sent.append))
        self.assertFalse(dc.resend_failed(self.ws, W, "", "x", deliver=self.sent.append))
        self.assertEqual((dc.read_record(self.ws, W)["state"], self.sent), ("resending", []))

    def test_a_pending_link_that_still_works_is_named(self):
        dc.write_record(self.ws, W, {"label": "reviewer", "worker_label": "Pylon", "state": "pending",
                                     "expires_at": time.time() + 60})
        self.assertIn("still works", dc.resend(W, workspace=self.ws, spawn=lambda a: None)["why"])

    def test_other_words_are_not_a_card_reply(self):
        rc, out, _ = self.reply("send me a new link please", click={})
        self.assertEqual((rc, out), (1, {"status": "not_a_card"}))
        self.expire()
        rc, out, _ = self.reply("send me a new link please", click={})
        self.assertEqual((rc, out), (1, {"status": "owner_words", "words": "send me a new link please"}))
        rc, out, spawned = self.reply(dc.resend_text(W), click={})
        self.assertEqual((rc, out["status"], out["say"], spawned),
                         (1, "forged_or_stale_click", dc.ac.UNTAPPED_ACTION, []))
        rc, out, spawned = self.reply(dc.resend_text(W), click={"card_id": "  ", "action": dc.resend_text(W)})
        self.assertEqual((rc, out["status"], out["say"], spawned),
                         (1, "forged_or_stale_click", dc.ac.UNMATCHED_CLICK, []))
        issued = dc.issued_cards.live(self.ws, dc.read_record(self.ws, W)["event_id"])
        self.assertEqual((issued["room"], issued["handler"]), (DM, dc.CARD_HANDLER))
        with unittest.mock.patch.object(dc.ac, "click_verdict", lambda *a, **k: dc.ac.Click(
                dc.ac.COMMAND, dc.ac.Reply("workers", "w1", "pause", False), "", "skills/agent-cards/scripts/cards.py reply")):
            rc, out, spawned = self.reply("Pause Pylon")
        self.assertEqual((rc, out["status"], out["run"], spawned),
                         (1, "other_card", "skills/agent-cards/scripts/cards.py reply", []))


class Link(Resend):
    """A worker with no agent of its own: the owner is asked once, by a card whose button starts the flow."""

    def invite(self, **kw):
        kw.setdefault("cards", self.sink)
        return dc.invite(W, label="reviewer", display_name="Reviewer", worker_label="Reviewer", workspace=self.ws,
                         vault=self.vault, clock=self.backend.clock, **kw)

    def test_the_link_card_asks_without_starting_a_device_flow(self):
        self.assertEqual(self.invite(), {"status": "invited", "label": "reviewer", "card": True})
        (card,) = self.actions.cards()
        self.assertEqual((card["state"], card["header"]["title"], card["header"]["status"]),
                         ("pending", "Reviewer", {"label": "No agent of its own"}))
        (button,) = card["buttons"]
        self.assertEqual((button["kind"], button["reply"], button["disabled"]),
                         ("reply", "Give Reviewer its own agent", False))
        self.assertEqual(button["command"], dc.ac.reply(dc.CARD_KIND, W, dc.RESEND))
        self.assertNotIn("url", button)
        rec = dc.read_record(self.ws, W)
        self.assertEqual((rec["state"], rec["label"], rec["own_dirs"], rec["event_id"]),
                         ("invited", "reviewer", True, "$card1"))
        self.assertNotIn("expires_at", rec)
        self.assertEqual(self.sent, [])
        self.assertEqual(C.worker_identities(W, self.ws), [], "nothing is saved by asking")

    def test_a_worker_is_asked_once_and_an_open_or_finished_approval_is_left_alone(self):
        self.invite()
        again = self.invite()
        self.assertEqual(again["status"], "skipped")
        self.assertIn("already has a card", again["why"])
        self.assertEqual(len(self.actions.calls), 1)
        for state, said in (("done", "already has its own agent"), ("pending", "still works")):
            dc.write_record(self.ws, W, {**dc.read_record(self.ws, W), "state": state,
                                         "expires_at": self.backend.clock() + 600})
            self.assertIn(said, self.invite()["why"])
        self.assertEqual(len(self.actions.calls), 1)

    def test_the_card_s_button_starts_the_flow_creation_runs_on_the_worker_s_own_folders(self):
        self.invite()
        rc, out, spawned = self.reply(dc.link_text("Reviewer"))
        self.assertEqual((rc, out), (0, {"status": "started"}))
        argv = spawned[0]
        self.assertEqual(argv[argv.index("add") + 1:argv.index("add") + 5], [W, "--device-flow", "--label", "reviewer"])
        self.assertIn("Reviewer", argv)
        self.assertNotIn("--shared-dirs", argv)
        self.assertEqual(dc.read_record(self.ws, W)["state"], "resending")

    def test_only_the_owner_s_click_on_the_link_card_starts_anything(self):
        self.invite()
        for kw in ({"tier": "team"}, {"user": "@someone:alpha-fixture.net"}, {"kind": "room"},
                   {"reply_to": "$forged-by-a-member"}):
            rc, out, spawned = self.reply(dc.link_text("Reviewer"), **kw)
            self.assertEqual((rc, out["status"], spawned), (1, "forged_or_stale_click", []), kw)
        self.assertEqual(dc.read_record(self.ws, W)["state"], "invited")

    def test_with_no_card_the_owner_is_asked_in_text(self):
        refused = dc.CardSink(FakeActions(refuse=True).execute, DM, self.ws)
        out = self.invite(cards=refused, deliver=self.sent.append)
        self.assertEqual(out, {"status": "invited", "label": "reviewer", "card": False})
        (note,) = self.sent
        self.assertIn("has no agent of its own", note)
        self.assertIn("Ask me to link Reviewer", note)
        self.assertNotIn("event_id", dc.read_record(self.ws, W))

    def test_the_core_s_own_card_surface_is_the_default_and_a_card_that_cannot_be_built_is_said_in_text(self):
        with unittest.mock.patch.object(dc, "default_cards", lambda workspace, core, vault=None: self.sink):
            out = dc.invite(W, label="reviewer", worker_label="Reviewer", workspace=self.ws, vault=self.vault)
        self.assertEqual((out["card"], len(self.actions.calls)), (True, 1))
        dc.record_path(self.ws, W).unlink()

        class Broken:
            room = DM

            def show(self, *a, **k):
                raise dc.ac.CardError("no card")
        out = self.invite(cards=Broken(), deliver=self.sent.append)
        self.assertEqual((out["card"], len(self.sent)), (False, 1))

    def test_a_worker_that_cannot_be_asked_is_reported_and_the_others_still_are(self):
        import pool_identity_request as pir

        def invite(worker, **kw):
            raise dc.pp.ProvisionError("no core lane")
        (row,) = pir.invite_unlinked(self.ws, invite=invite)
        self.assertEqual((row["status"], row["why"]), ("skipped", "ProvisionError: no core lane"))
        self.assertEqual(dc.read_record(self.ws, W), {})

    def test_with_every_worker_linked_there_is_nothing_to_ask(self):
        import pool_identity_request as pir
        self.connect(ConnectFake(self.backend))
        self.assertEqual((pir.unlinked(self.ws), pir.link_prompt(self.ws)), ([], ""))
        out = []
        with unittest.mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            self.assertEqual(pool_identity.main(["--workspace", str(self.ws), "link", "--missing"]), 0)
            self.assertEqual(pool_identity.main(["--workspace", str(self.ws), "link"]), 0)
        self.assertEqual(out, ["every live pool worker has an agent of its own"] * 2)

    def test_unlinked_lists_live_workers_with_no_identity_row_and_the_prompt_is_one_line(self):
        import pool_identity_request as pir
        other, gone = "ab" * 16, "cd" * 16
        roster = json.loads((self.ws / "state" / "roster.json").read_text())
        roster["workers"].update({other: {"state": "live", "label": "Builder"}, gone: {"state": "retired"}})
        (self.ws / "state" / "roster.json").write_text(json.dumps(roster))
        self.assertEqual(pir.unlinked(self.ws), [{"worker": W, "label": "Reviewer", "link": ""},
                                                 {"worker": other, "label": "Builder", "link": ""}])
        line = pir.link_prompt(self.ws)
        self.assertNotIn("\n", line)
        self.assertIn("2 pool worker(s) have no agent of their own (Reviewer, Builder)", line)
        self.assertIn("pool_identity.py link --missing", line)
        seen = []

        def invite(worker, **kw):
            seen.append((worker, kw["label"], kw["worker_label"]))
            return dc.invite(worker, cards=self.sink, **kw)
        rows = pir.invite_unlinked(self.ws, invite=invite)
        self.assertEqual([(r["label"], r["status"], r.get("card")) for r in rows],
                         [("Reviewer", "invited", True), ("Builder", "invited", True)])
        self.assertEqual(seen, [(W, "reviewer", "Reviewer"), (other, "builder", "Builder")])
        self.assertEqual([r["link"] for r in pir.unlinked(self.ws)], ["invited", "invited"])
        again = pir.invite_unlinked(self.ws, invite=invite)
        self.assertEqual([r["status"] for r in again], ["skipped", "skipped"])
        self.assertEqual(len(self.actions.calls), 2, "a worker already asked gets no second card")
        self.connect(ConnectFake(self.backend))
        self.assertEqual([r["worker"] for r in pir.unlinked(self.ws)], [other])

    def test_an_expired_approval_reads_as_expired_and_is_not_asked_again(self):
        import pool_identity_request as pir
        self.expire()
        self.assertEqual(pir.unlinked(self.ws)[0]["link"], "expired")
        rows = pir.invite_unlinked(self.ws, invite=lambda *a, **k: self.fail("asked again"))
        self.assertEqual((rows[0]["status"], rows[0]["why"]), ("skipped", "already asked (expired)"))
        # A flow that died while its link was open left "pending": past its expiry it reads as expired too.
        dc.write_record(self.ws, W, {**dc.read_record(self.ws, W), "state": "pending", "expires_at": time.time() - 5})
        self.assertEqual(pir.unlinked(self.ws)[0]["link"], "expired")
        dc.write_record(self.ws, W, {**dc.read_record(self.ws, W), "expires_at": time.time() + 600})
        self.assertEqual(pir.unlinked(self.ws)[0]["link"], "pending")

    def test_two_workers_of_one_name_are_asked_for_two_different_agents(self):
        import pool_identity_request as pir
        twin = "ef" * 16
        roster = json.loads((self.ws / "state" / "roster.json").read_text())
        roster["workers"][twin] = {"state": "live", "label": "Reviewer"}
        (self.ws / "state" / "roster.json").write_text(json.dumps(roster))
        rows = pir.invite_unlinked(self.ws, invite=lambda worker, **kw: dc.invite(worker, cards=self.sink, **kw))
        self.assertEqual([r["agent"] for r in rows], ["reviewer", "reviewer-2"])

    def test_the_link_verb_lists_asks_by_card_and_starts_one_worker_s_flow(self):
        import pool_identity_request as pir
        out = []

        def run(*argv):
            out.clear()
            with unittest.mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
                return pool_identity.main(["--workspace", str(self.ws), "link", *argv])
        self.assertEqual(run(), 0)
        self.assertEqual(out[0], "Reviewer: no agent of its own")
        self.assertIn("link --missing", out[-1])
        with unittest.mock.patch.object(dc, "invite", lambda worker, **kw: {"status": "invited", "label": kw["label"],
                                                                         "card": True}):
            self.assertEqual(run("--missing"), 0)
        self.assertEqual(out, ["Reviewer: card sent"])
        asked = []
        with unittest.mock.patch.object(pir, "request", lambda ws, wid, label, **kw: asked.append((wid, label)) or
                                        {"status": "requested", "label": "reviewer", "until": "10:15"}):
            self.assertEqual(run("Reviewer"), 0)
        self.assertEqual(asked, [(W, "Reviewer")])
        self.assertIn('requested (link expires 10:15; agent "reviewer")', out[0])
        with unittest.mock.patch.object(pir, "request", lambda *a, **kw: {"status": "skipped", "why": "no owner DM"}):
            self.assertEqual(run("Reviewer"), 1)
        with self.assertRaises(SystemExit):
            run("Reviewer", "--missing")


def dead_pid() -> int:
    """The pid of a process that has exited: an interrupted run's."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


class LinkDelivery(CardsBase):
    """An invite counts as sent only once the owner can see it: a registered card or a queued note."""

    invite = Link.invite

    refused = property(lambda self: dc.CardSink(FakeActions(refuse=True).execute, DM, self.ws))

    def no_note(self, text):
        raise OSError("results folder is read-only")

    def test_a_failed_text_note_leaves_the_invite_pending_and_the_next_pass_delivers_it(self):
        import pool_identity_request as pir
        out = self.invite(cards=self.refused, deliver=self.no_note)
        self.assertEqual(out, {"status": "undelivered", "label": "reviewer",
                               "why": "the note was not queued (OSError)"})
        rec = dc.read_record(self.ws, W)
        self.assertEqual((rec["state"], rec["delivery"]), ("invited", "pending"))
        self.assertTrue(dc.undelivered(rec))
        self.assertEqual(pir.unlinked(self.ws)[0]["link"], "undelivered")
        # The next pass delivers the same invite: the same agent label, now a registered card.
        (row,) = pir.invite_unlinked(self.ws, invite=lambda worker, **kw: dc.invite(
            worker, cards=self.sink, **{**kw, "label": "other"}))
        self.assertEqual((row["status"], row["agent"], row["card"]), ("invited", "reviewer", True))
        rec = dc.read_record(self.ws, W)
        self.assertEqual((rec["delivery"], rec["event_id"], rec["label"]), ("card", "$card1", "reviewer"))
        self.assertNotIn("delivery_pid", rec)
        self.assertEqual(pir.unlinked(self.ws)[0]["link"], "invited")
        self.assertEqual(self.invite()["status"], "skipped", "a delivered invite is not sent again")
        self.assertEqual(len(self.actions.calls), 1)

    def test_an_interrupted_run_between_record_and_delivery_is_delivered_by_the_next_pass(self):
        class Interrupted(BaseException):
            pass

        class Dies:
            room = DM

            def show(self, *a, **k):
                raise Interrupted()
        with self.assertRaises(Interrupted):
            self.invite(cards=Dies())
        rec = dc.read_record(self.ws, W)
        self.assertEqual((rec["delivery"], rec["delivery_pid"]), ("pending", os.getpid()))
        # While that attempt may still be running, a second pass leaves it alone.
        again = self.invite()
        self.assertEqual(again["status"], "skipped")
        self.assertIn("already on its way", again["why"])
        self.assertEqual(self.actions.calls, [])
        # Its process gone, the next pass delivers the same invite, with the same card operation id.
        dc.write_record(self.ws, W, {**rec, "delivery_pid": dead_pid()})
        self.assertEqual(self.invite(), {"status": "invited", "label": "reviewer", "card": True})
        (call,) = self.actions.calls
        self.assertEqual(call["operation_id"], f"{dc.CARD_KIND}:{W}:{rec['invite_id']}:invited")
        self.assertEqual(dc.read_record(self.ws, W)["delivery"], "card")

    def test_an_attempt_older_than_the_stale_window_is_retried_even_with_its_process_unknown(self):
        self.invite(cards=self.refused, deliver=self.no_note)
        rec = dc.read_record(self.ws, W)
        dc.write_record(self.ws, W, {**rec, "delivery_at": self.backend.clock(), "delivery_pid": None})
        self.assertEqual(self.invite()["status"], "skipped", "a fresh attempt of unknown process is live")
        dc.write_record(self.ws, W, {**rec, "delivery_at": self.backend.clock() - dc.RESEND_STALE_S - 1,
                                     "delivery_pid": None})
        self.assertEqual(self.invite()["card"], True)

    def test_a_card_whose_button_cannot_be_registered_falls_back_to_the_text_note(self):
        for broken in (lambda *a, **k: False, unittest.mock.Mock(side_effect=OSError("disk full"))):
            dc.record_path(self.ws, W).unlink(missing_ok=True)
            self.sent.clear()
            with unittest.mock.patch.object(dc.issued_cards, "record", broken):
                out = self.invite(deliver=self.sent.append)
            self.assertEqual(out, {"status": "invited", "label": "reviewer", "card": False})
            (note,) = self.sent
            self.assertIn("Ask me to link Reviewer", note)
            rec = dc.read_record(self.ws, W)
            self.assertEqual(rec["delivery"], "note")
            self.assertNotIn("event_id", rec)

    def test_the_ordinary_card_sender_still_counts_a_posted_card_whose_button_was_not_recorded(self):
        with unittest.mock.patch.object(dc.issued_cards, "record", lambda *a, **k: False):
            self.assertEqual(self.sink.show(*dc.link_card(W, "Reviewer", "reviewer", server="", subtitle=""), "op"),
                             "$card1")
            self.assertEqual(self.sink.show(*dc.link_card(W, "Reviewer", "reviewer", server="", subtitle=""), "op2",
                                            registered=True), "")

    def test_the_queued_note_s_name_is_kept_and_a_late_finish_does_not_overwrite_a_newer_attempt(self):
        self.invite(cards=self.refused, deliver=lambda text: "worker-connect-1.txt")
        rec = dc.read_record(self.ws, W)
        self.assertEqual((rec["delivery"], rec["note"]), ("note", "worker-connect-1.txt"))
        dc.record_path(self.ws, W).unlink()

        def overtaken(text):  # another pass took the invite over while this note was being queued
            dc.write_record(self.ws, W, {**dc.read_record(self.ws, W), "delivery_at": 1.0})
            return "worker-connect-2.txt"
        self.invite(cards=self.refused, deliver=overtaken)
        rec = dc.read_record(self.ws, W)
        self.assertEqual((rec["delivery"], rec["delivery_at"]), ("pending", 1.0))

    def test_the_link_verb_says_an_undelivered_invite_and_exits_non_zero(self):
        out = []
        with unittest.mock.patch.object(dc, "invite", lambda worker, **kw: {
                "status": "undelivered", "label": kw["label"], "why": "the note was not queued (OSError)"}), \
                unittest.mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            self.assertEqual(pool_identity.main(["--workspace", str(self.ws), "link", "--missing"]), 1)
        self.assertEqual(out, ["Reviewer: not delivered (the note was not queued (OSError)); run this again to retry"])
        out.clear()
        skipped = {"status": "skipped", "why": "no core lane"}
        with unittest.mock.patch.object(dc, "invite", lambda worker, **kw: skipped), \
                unittest.mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            self.assertEqual(pool_identity.main(["--workspace", str(self.ws), "link", "--missing"]), 0)
        self.assertEqual(out, ["Reviewer: skipped (no core lane)"])


if __name__ == "__main__":
    unittest.main()
