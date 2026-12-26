#!/usr/bin/env python3
"""Every client that signs in at the gateway or at our API keeps its requests on the host they were made for, and a
post that was redirected is a failure, never the answer of the read that Python would make of it.
CALLERS are asked with real servers on this computer; DIRECT makes a new client that opens its own connection fail."""
from __future__ import annotations

import ast
import contextlib
import importlib.util
import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()
os.environ["CLAUDE_CONFIG_DIR"] = tempfile.mkdtemp()
from _helpers.redirecting_servers import needs_openssl, start_servers  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
TOKEN = "invented-for-this-test"
ROOM = "!room:example.org"
AGENT = "@agent:example.org"
GATE = {AGENT: {"all_member_rooms": True}}
REFUSES = "follows no redirect"
ELSEWHERE = "signs in at a fixed service that is not ours"
WITHOUT = "carries no sign-in"
# Python files that send a sign-in or name a gateway path, and open a connection themselves: how often, and why they may.
# Add a line only for one of these reasons. Everything else opens with src/same_host_open.py.
DIRECT = {
    "packages/ag2-sparrow/ag2_sparrow/adapters/claude_routine/routine_adapter": (3, ELSEWHERE),
    "packages/ag2-sparrow/ag2_sparrow/agent_actions": (1, REFUSES),
    "packages/ag2-sparrow/ag2_sparrow/connect_common": (1, REFUSES),
    "packages/ag2-sparrow/ag2_sparrow/mcp_auth": (1, REFUSES),
    "packages/ag2-sparrow/ag2_sparrow/remote_gateway_bridge": (3, "adds a deadline to the rule, or " + REFUSES),
    "scripts/posthog-usage-report": (1, ELSEWHERE),
    "skills/account-switch/scripts/claude_signins": (2, ELSEWHERE),
    "skills/agent-activity/scripts/phase_line": (1, ELSEWHERE),
    "skills/report-feedback/report-feedback": (1, REFUSES),
    "skills/skill-usage-report/scripts/report-usage": (1, REFUSES),
    "skills/worker-pool/scripts/pool_provision": (1, REFUSES),
    "skills/x-twitter/x-post": (1, ELSEWHERE),
    "src/agent-api": (1, WITHOUT),
    "src/agent_display_name": (2, REFUSES + ", or " + WITHOUT),
    "src/cloud_auth": (1, REFUSES),
    "src/discord-bridge": (1, "asks this computer"),
    "src/health-check": (3, ELSEWHERE + ", or " + WITHOUT),
    "src/morning-briefing": (1, WITHOUT),
    "src/slack-bridge": (1, ELSEWHERE),
}


def opens(source):
    """How often `source` names urllib's own openers, under any name it imported the module or them by."""
    tree, modules, count = ast.parse(source), {"urllib.request"}, 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {a.asname for a in node.names if a.name == "urllib.request" and a.asname}
        elif isinstance(node, ast.ImportFrom) and node.module == "urllib":
            modules |= {a.asname or a.name for a in node.names if a.name == "request"}
        elif isinstance(node, ast.ImportFrom) and node.module == "urllib.request":
            count += sum(a.name in ("urlopen", "build_opener") for a in node.names)
    return count + sum(isinstance(n, ast.Attribute) and n.attr in ("urlopen", "build_opener")
                       and ast.unparse(n.value) in modules for n in ast.walk(tree))


def clients():
    """{file: how often} for each tracked Python file that signs in or names a gateway path, tests left out."""
    names = subprocess.run(["git", "ls-files", "*.py"], cwd=REPO, capture_output=True, text=True, check=True).stdout
    found = {}
    for name in names.splitlines():
        if name.startswith("tests/") or "/tests/" in name or ".test." in name or Path(name).name.startswith("test_"):
            continue
        source = (REPO / name).read_text(encoding="utf-8")
        if "Bearer " in source or "/v1/" in source:
            if n := opens(source):
                found[name.removesuffix(".py")] = n
    return found


def load(path):
    name = "client_" + Path(path).stem.replace("-", "_")
    spec = importlib.util.spec_from_file_location(name, REPO / path)
    module = sys.modules[name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def task_progress(url):
    return load("skills/task-progress/scripts/notify.py")._post(url + "/v1/room", {}, {"Authorization": f"Bearer {TOKEN}"})


def cron_notify(url):
    client = load("skills/schedule-crons/cron-notify.py")
    with mock.patch.object(client, "_load_gateway", lambda *_a: (url, TOKEN)):
        got = client._post_to_room(ROOM, "hello")
    print(got.words())
    return got.done


def cron_room(url):
    entry = {"name": "digest", "room": "auto"}
    status, detail = load("skills/schedule-crons/ensure-cron-room.py").ensure_one(url, TOKEN, "@o:example.org", entry, False)
    print(status, detail)
    return status == "created"


def bee(url):
    client = load("skills/bee-actions/scripts/bee_actions.py")
    with mock.patch.object(client, "_gateway_creds", lambda *_a: (url, {"Authorization": f"Bearer {TOKEN}"})), \
            mock.patch.object(sys, "argv", ["bee_actions.py", "post-room", "--room", ROOM, "hello"]):
        return client.main() == 0


def health_alert(url):
    client = load("src/health-check.py")
    with mock.patch.object(client, "_gateway_owner_room", lambda: ROOM), \
            mock.patch.object(client, "_gateway_creds", lambda room=None: (url, TOKEN)):
        return client._default_gateway_sender("hello")


def runtime_api(url):
    client = load("src/runtime-api/dispatcher.py")
    with mock.patch.dict(os.environ, {"REMOTE_TASK_URL": url, "REMOTE_TASK_TOKEN": TOKEN}):
        return client._exec_message_send({"resource": {"roomId": ROOM}, "input": {"body": "hello"}})


def feedback(url):
    client = load("skills/report-feedback/report-feedback.py")
    # The rule here is a list of hosts, not the same host: only the first server is on it.
    with mock.patch.object(client, "TRUSTED_API_HOSTS", {"localhost"}):
        return client.post_feedback(url + "/v1/feedback", {}, TOKEN)


def a_read(url):
    import same_host_open
    request = urllib.request.Request(url + "/v1/room", headers={"Authorization": f"Bearer {TOKEN}"})
    with same_host_open.urlopen(request, timeout=5) as answer:
        return answer.status == 200


def load_room_ops(name):
    """The skill's own files, which open with its own copy: it also runs without `src/`."""
    folder = REPO / "skills" / "agent-room-ops"
    with mock.patch.dict(sys.modules), mock.patch.object(sys, "path", [str(folder), *sys.path]):
        for module in ("same_host_open", "_gateway", "write_outcome", "say", "resolve"):
            sys.modules.pop(module, None)
        load("skills/agent-room-ops/_gateway.py")
        opener = Path(sys.modules["same_host_open"].__file__)
        client = load(f"skills/agent-room-ops/{name}.py")
    if opener.parent != folder:
        raise AssertionError(f"{name} opens with {opener}")
    return client


def room_ops(url):
    client = load_room_ops("_gateway")
    return client.http_json("POST", url + "/v1/room", {"Authorization": f"Bearer {TOKEN}"}, {})[0] == 200


def room_verb(name, url, call):
    """`call` of the skill's file `name`, whose gateway is `url`: whether it is surely done. Its result is printed as
    room_ops prints it."""
    client = load_room_ops(name)
    with mock.patch("time.sleep"), mock.patch.object(client, "gateway", lambda *_a: (url, {"Authorization": f"Bearer {TOKEN}"})):
        result = call(client)
    print(result)
    return result["ok"]


def room_react(url):
    return room_verb("react", url, lambda react: react.react(ROOM, "$event", "+", AGENT, gate=GATE))


def room_grant(url):
    return room_verb("grant", url, lambda grant: grant.grant_room(ROOM, tiers={"@one:example.org": "team"}))


def room_say(url):
    return room_verb("say", url, lambda say: say.say("hello", ROOM, AGENT, gate=GATE))


def room_mention(url):
    return room_verb("mention", url, lambda mention: mention.mention(AGENT, "hello", ROOM, AGENT, gate=GATE))


def room_emit(url):
    return room_verb("events", url, lambda events: events.emit(ROOM, "space.ag2.note", {}, AGENT, gate=GATE))


def room_subscribe(url):
    return room_verb("events", url, lambda events: events.subscribe(ROOM, ["message.created"], None, AGENT, gate=GATE))


def room_file(url):
    def call(media):
        with tempfile.NamedTemporaryFile(suffix=".txt") as file, \
                mock.patch.object(media, "_path_allowed", lambda _path: True), \
                mock.patch.object(media, "ACTION_BODY_MAX", 0):
            file.write(b"x")
            file.flush()
            return media.send_media(ROOM, file.name, AGENT, gate=GATE)
    return room_verb("media", url, call)


def room_grant_write(url):
    """The policy was read; only its change is redirected."""
    def call(grant):
        ask, answers = grant.http_json, [(200, {"events": []})]
        with mock.patch.object(grant, "http_json", lambda *a: answers.pop() if answers else ask(*a)):
            return grant.grant_room(ROOM, tiers={"@one:example.org": "team"})
    return room_verb("grant", url, call)


def room_display_change(url):
    with mock.patch("time.sleep"):
        return load_room_ops("display")._write(url + "/v1/room", TOKEN, {}) == 0


def room_events(url):
    return load_room_ops("events")._http_get_json(url + "/v1/events", {"Authorization": f"Bearer {TOKEN}"}, 5)


def room_stream(url):
    client = load_room_ops("events")
    with client._open_stream(url + "/v1/events/stream", {"Authorization": f"Bearer {TOKEN}"}) as answer:
        return answer.status == 200


def room_display(url):
    return load_room_ops("display")._req(url + "/v1/room", TOKEN)[0] == 200


# Something of theirs may have arrived: not done, not failed either, or an agent sends it a second time. The same
# subscription, reaction or setting again changes nothing, so those are made twice.
TWICE = (room_subscribe, room_react, room_grant_write, room_display_change)
UNCLEAR = (room_say, room_mention, room_emit, room_file, *TWICE)
POSTS = (task_progress, cron_notify, cron_room, bee, health_alert, runtime_api,
         room_ops, room_grant, *UNCLEAR)
READS = (a_read, room_events, room_stream, room_display)
CALLERS = (*POSTS, *READS, feedback)


@needs_openssl
class CallersTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        start_servers(cls)
        cls.url = f"https://localhost:{cls.gate.server_port}"

    def ask(self, caller, code, to):
        """(whether it counts as done, how many requests the gateway got, what the other servers were asked); what it
        said is in `self.said`."""
        for server in (self.gate, self.other, self.plain):
            server.asked.clear()
        self.gate.answer = (code, to)
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                done = bool(caller(self.url))
        except (urllib.error.URLError, RuntimeError) as e:
            done = False
            out.write(str(e))
        self.said = out.getvalue()
        return done, len(self.gate.asked), self.other.asked + self.plain.asked

    def test_a_redirect_to_another_host_or_to_http_is_a_failure_and_nobody_is_asked(self):
        for caller in CALLERS:
            for to in (f"https://127.0.0.1:{self.other.server_port}/there", f"http://localhost:{self.plain.server_port}/there"):
                for code in (301, 302, 303, 307, 308):
                    with self.subTest(caller=caller.__name__, to=to, code=code):
                        self.assertEqual(self.ask(caller, code, to), (False, 1 + (caller in TWICE), []))

    def test_a_post_redirected_on_its_own_host_is_a_failure_and_said_to_be_one(self):
        for caller in POSTS:
            for code in (301, 302, 303, 307, 308):
                with self.subTest(caller=caller.__name__, code=code):
                    self.assertEqual(self.ask(caller, code, "/there"), (False, 1 + (caller in TWICE), []))
                    self.assertIn("it was not repeated; it is not certain whether it arrived", self.said)
                    self.assertNotIn("https://", self.said)

    def test_what_a_room_verb_sent_is_neither_done_nor_failed_and_it_says_how_to_look(self):
        for caller in UNCLEAR:
            for to in ("/there", f"https://127.0.0.1:{self.other.server_port}/there", ""):
                with self.subTest(caller=caller.__name__, to=to):
                    self.ask(caller, 302, to)
                    self.assertRegex(self.said, """['"]ok['"]: [Ff]alse""")
                    self.assertRegex(self.said, """['"]state['"]: ['"]unknown""")
                    self.assertRegex(self.said, "it is not certain whether it arrived. Look ")
        self.ask(room_grant, 302, "/there")
        self.assertIn("'ok': False", self.said, "nothing was written")

    def test_a_read_redirected_on_its_own_host_still_works(self):
        for caller in READS:
            with self.subTest(caller=caller.__name__):
                self.assertEqual(self.ask(caller, 302, "/there"), (True, 2, []))

    def test_a_stream_sent_to_another_host_ends_with_the_reason(self):
        """Not one more reconnect after another, without a word."""
        def follow(url):
            client = load_room_ops("events")
            with mock.patch.object(client, "gateway", lambda *_a: (url, {"Authorization": f"Bearer {TOKEN}"})), \
                    tempfile.TemporaryDirectory() as folder:
                client.stream_with_resume(Path(folder, "cursor"), lambda *_a: None, max_events=1)
        self.assertEqual(self.ask(follow, 302, f"https://127.0.0.1:{self.other.server_port}/there"), (False, 1, []))
        self.assertIn("another address (HTTP 302)", self.said)

    def test_an_address_with_http_is_told_to_use_https(self):
        self.addCleanup(setattr, self, "url", self.url)
        self.gate, self.plain = self.plain, self.gate
        self.addCleanup(lambda: setattr(self, "gate", type(self).gate) or setattr(self, "plain", type(self).plain))
        self.url = f"http://localhost:{self.gate.server_port}"
        for caller in POSTS:
            with self.subTest(caller=caller.__name__):
                self.assertEqual(self.ask(caller, 301, "https://localhost/v1/room"), (False, 1 + (caller in TWICE), []))
                self.assertIn("starts with http://, set it to https://", self.said)

    def test_a_health_alert_that_was_redirected_is_sent_once_more_and_then_not_again(self):
        client = load("src/health-check.py")
        checks = [{"name": "core", "status": "down", "detail": "not running"}]
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(client, "_gateway_owner_room", lambda: ROOM), \
                mock.patch.object(client, "_gateway_creds", lambda room=None: (self.url, TOKEN)):
            def run(_url):
                return client.notify_gateway_for_failures(checks, state_file=Path(folder, "last.json"))
            self.assertEqual(self.ask(run, 302, "/there"), (False, 1, []))
            self.assertIn("not certain whether it arrived", self.said)
            self.assertEqual(self.ask(run, 302, "/there")[:2], (True, 1))
            self.assertEqual(self.ask(run, 302, "/there")[:2], (True, 0), "a redirect that stays never makes it endless")

    def test_a_redirected_report_is_posted_again_never_read(self):
        for code, asked in ((301, 2), (302, 2), (303, 1), (307, 2), (308, 2)):
            with self.subTest(code=code):
                self.assertEqual(self.ask(feedback, code, "/there"), (code != 303, asked, []))
                self.assertEqual({method for method, _path in self.gate.asked}, {"POST"})


# Programs that post with room_ops and act on its answer: what they go by. `ok` alone never says that nothing arrived.
READERS = {
    "skills/collaboration-intelligence/scripts/notify_reviewers": "state",
    "skills/collaboration-intelligence/scripts/pr_opener": "state",
    "skills/commitments/scripts/commitments": "state",
    "skills/engine-conflict-resolve/scripts/deliver": "state",
    "skills/image-generation/scripts/room_agent": "state",
    "skills/owner-agent-consult/scripts/consult": "posted, in consult_policy",
    "skills/worker-pool/scripts/pool_handoff": "posted",
}


class ListTest(unittest.TestCase):
    def test_every_program_that_posts_with_room_ops_is_known_by_what_it_reads(self):
        names = subprocess.run(["git", "ls-files", "skills/*.py", "src/*.py", "scripts/*.py"], cwd=REPO, capture_output=True,
                               text=True, check=True).stdout.splitlines()
        found = set()
        for name in names:
            source = (REPO / name).read_text(encoding="utf-8")
            if "test" not in Path(name).name and "agent-room-ops/" not in name and re.search(r"room.ops|room CLI", source, re.I) \
                    and re.search(r"""["'](say|mention)["'],|mod\.say\(""", source):
                found.add(name.removesuffix(".py"))
        self.assertEqual(found, set(READERS))

    def test_no_client_opens_its_own_connection_unless_listed_with_a_reason(self):
        self.assertEqual(clients(), {name: count for name, (count, _why) in DIRECT.items()},
                         "open it with same_host_open.urlopen, or give the reason in DIRECT")

    def test_the_list_sees_every_way_to_name_the_openers(self):
        for source in ("import urllib.request\nurllib.request.urlopen(u)", "import urllib.request as r\nr.urlopen(u)",
                       "from urllib import request\nrequest.build_opener()", "from urllib.request import urlopen as get"):
            self.assertEqual(opens(source), 1, source)
        self.assertEqual(opens("import same_host_open\nsame_host_open.urlopen(r, 5)"), 0)


if __name__ == "__main__":
    unittest.main()
