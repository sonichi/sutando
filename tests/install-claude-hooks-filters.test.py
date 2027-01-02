#!/usr/bin/env python3
"""src/install_claude_hooks_filters.py stands in for jq where the hook installer has none
(Git Bash). Pins that it carries every filter the installer runs, what each does to a
settings document, and, where jq is installed, that the two agree."""
import contextlib
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INSTALLER = REPO / "src" / "install-claude-hooks.sh"
MODULE = REPO / "src" / "install_claude_hooks_filters.py"
spec = importlib.util.spec_from_file_location("install_claude_hooks_filters", MODULE)
filters = importlib.util.module_from_spec(spec)
spec.loader.exec_module(filters)

# Every jq program in the installer is one single-quoted word that reads `.hooks`.
INSTALLER_FILTERS = re.findall(r"'([^']*\.hooks[^']*)'", INSTALLER.read_text(encoding="utf-8"))

OURS = "bash '/repo/src/session-handoff.sh' \"$TRANSCRIPT_PATH\""
STALE = "bash $HOME/Desktop/sutando/src/session-handoff.sh \"$TRANSCRIPT_PATH\""
OPERATOR = "bash -x /repo/src/session-handoff.sh \"$TRANSCRIPT_PATH\""
SHAPE = r"^bash [\"']?[^ -].*src/session-handoff\.sh[\"']? \"\$TRANSCRIPT_PATH\"$"
STALE_ARGS = {"event": "PreCompact", "marker": "src/session-handoff.sh", "cmd": OURS,
              "shape": SHAPE, "legacy": "", "guard": ""}


def doc(*commands, event="PreCompact"):
    return {"model": "x", "hooks": {event: [{"matcher": "", "hooks": [
        {"type": "command", "command": c} for c in commands]}]}}


def run_module(args, document):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "settings.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return run_main([*args, str(path)])


def run_main(args):
    """The module's main() in this process, answered like a finished command."""
    out, err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8"), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = filters.main(args)
    return subprocess.CompletedProcess(args, code, out.buffer.getvalue(), err.getvalue().encode("utf-8"))


def named(a):
    out = []
    for key, value in a.items():
        out += ["--arg", key, value]
    return out


def event(value):
    return {"hooks": {"PreCompact": value}}


# Settings no Claude Code version writes; the filters must fail on them as jq does.
ODD = ([], "text", {"hooks": []}, {"hooks": "x"}, event({"a": 1}), event("x"), event(["x"]), event([{"hooks": "x"}]),
       event([{"hooks": ["x"]}]), event([{"hooks": [{"command": 7}]}]), event([{}]), event([{"matcher": "a"}]))


class Coverage(unittest.TestCase):
    def test_every_installer_filter_is_carried(self):
        self.assertEqual(len(INSTALLER_FILTERS), 7, INSTALLER_FILTERS)
        for text in INSTALLER_FILTERS:
            self.assertIn(filters._norm(text), filters.FILTERS, text)

    def test_unknown_filter_is_refused(self):
        result = run_module([".hooks | keys"], doc(OURS))
        self.assertEqual(result.returncode, 3)
        self.assertEqual(result.stdout, b"")


class Behaviour(unittest.TestCase):
    def test_stale_variant_is_found_and_swept_and_the_rest_kept(self):
        document = doc(STALE, OPERATOR, OURS, "echo keep")
        self.assertTrue(filters.stale_any(document, STALE_ARGS))
        swept = filters.stale_sweep(document, STALE_ARGS)
        self.assertEqual([h["command"] for h in swept["hooks"]["PreCompact"][0]["hooks"]],
                         [OPERATOR, OURS, "echo keep"])
        self.assertFalse(filters.stale_any(swept, STALE_ARGS))

    def test_sweep_drops_an_emptied_group(self):
        swept = filters.stale_sweep(doc(STALE), STALE_ARGS)
        self.assertEqual(swept["hooks"]["PreCompact"], [])

    def test_add_creates_the_event_and_is_found_afterwards(self):
        a = {"event": "Stop", "cmd": "bash '/repo/src/check-pending-tasks.sh'"}
        document = {"model": "x"}
        self.assertIsNone(filters.command_index(document, a))
        added = filters.command_add(document, a)
        self.assertEqual(added["hooks"]["Stop"], [{"matcher": "", "hooks": [
            {"type": "command", "command": a["cmd"]}]}])
        self.assertEqual(filters.command_index(added, a), 0)
        self.assertEqual(list(added), ["model", "hooks"])

    def test_add_appends_to_the_first_group(self):
        a = {"event": "PreCompact", "cmd": "new"}
        added = filters.command_add(doc("old"), a)
        self.assertEqual([h["command"] for h in added["hooks"]["PreCompact"][0]["hooks"]], ["old", "new"])

    def test_substring_removal(self):
        a = {"event": "Stop", "sub": "watch-tasks-stream.pid"}
        document = doc("kill $(cat state/watch-tasks-stream.pid)", "echo keep", event="Stop")
        self.assertTrue(filters.substring_any(document, a))
        removed = filters.substring_remove(document, a)
        self.assertEqual([h["command"] for h in removed["hooks"]["Stop"][0]["hooks"]], ["echo keep"])
        self.assertFalse(filters.substring_any(removed, a))

    def test_a_hook_without_a_command_leaves_the_settings_alone_as_jq_does(self):
        document = doc("echo watch-tasks-stream.pid", event="Stop")
        document["hooks"]["Stop"][0]["hooks"].append({"type": "prompt", "prompt": "x"})
        with self.assertRaises(filters.FilterError):
            filters.substring_any(document, {"event": "Stop", "sub": "watch-tasks-stream.pid"})

    def test_a_byte_order_mark_is_no_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_bytes(b"\xef\xbb\xbf{}")
            done = subprocess.run([sys.executable, str(MODULE), INSTALLER_FILTERS[6], str(path)], capture_output=True)
        self.assertEqual((done.returncode, done.stdout), (0, b"false\n"), done.stderr)

    def test_bare_cp_archiver(self):
        self.assertTrue(filters.bare_cp_archiver(doc('cp "$T" "$HOME/Desktop/sutando-conversations/x"'), {}))
        self.assertFalse(filters.bare_cp_archiver(doc(OURS), {}))

    def test_exit_status_and_output_shape(self):
        a = {"event": "PreCompact", "cmd": OURS}
        present = run_module(["-e", *named(a), INSTALLER_FILTERS[2]], doc(OURS))
        absent = run_module(["-e", *named(a), INSTALLER_FILTERS[2]], doc("other"))
        self.assertEqual((present.returncode, absent.returncode), (0, 1))
        edited = run_module([*named(a), INSTALLER_FILTERS[3]], {"note": "中文"})
        self.assertEqual(edited.returncode, 0, edited.stderr)
        self.assertNotIn(b"\r", edited.stdout)
        self.assertIn("中文".encode("utf-8"), edited.stdout)
        self.assertTrue(edited.stdout.startswith(b'{\n  "note"'))

    def test_malformed_settings_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text("{not json", encoding="utf-8")
            result = subprocess.run([sys.executable, str(MODULE), INSTALLER_FILTERS[6], str(path)],
                                    capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")


    def test_wrong_calls_are_refused_with_their_own_status(self):
        for args, code in ((["only-a-filter"], 2), ([INSTALLER_FILTERS[6], "/no/such/settings.json"], 2),
                           ([".hooks", "x"], 3)):
            done = run_main(args)
            self.assertEqual((done.returncode, done.stdout), (code, b""), args)
            self.assertIn(b"install_claude_hooks_filters: ", done.stderr)

    def test_settings_of_another_shape_are_refused_and_never_rewritten(self):
        a = {**STALE_ARGS, "sub": "x"}
        for index in (0, 1, 2, 3, 4, 5):
            for document in ODD:
                with self.subTest(filter=index, document=document):
                    done = run_module([*named(a), INSTALLER_FILTERS[index]], document)
                    self.assertIn(done.returncode, (0, 5))
                    self.assertEqual(done.stdout == b"", done.returncode == 5)


@unittest.skipUnless(shutil.which("jq"), "jq not installed")
class JqParity(unittest.TestCase):
    CASES = (
        (0, STALE_ARGS, True), (1, STALE_ARGS, False),
        (2, {"event": "PreCompact", "cmd": OURS}, True), (3, {"event": "PreCompact", "cmd": "new"}, False),
        (3, {"event": "Stop", "cmd": "new"}, False),
        (4, {"event": "PreCompact", "sub": "Desktop/sutando"}, True),
        (5, {"event": "PreCompact", "sub": "Desktop/sutando"}, False), (6, {}, True),
    )
    DOCS = (doc(STALE, OPERATOR, OURS, "echo keep"), doc(STALE), doc(OURS), {"model": "x"},
            doc('cp "$T" "$HOME/Desktop/sutando-conversations/x"'), {"hooks": {"PreCompact": []}})

    def test_module_accepts_and_refuses_odd_settings_as_jq_does(self):
        for index, a, exit_status in self.CASES:
            for document in ODD:
                args = (["-e"] if exit_status else []) + named(a) + [INSTALLER_FILTERS[index]]
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "settings.json"
                    path.write_text(json.dumps(document), encoding="utf-8")
                    theirs = subprocess.run(["jq", *args, str(path)], capture_output=True)
                ours = run_module(args, document)
                with self.subTest(filter=index, document=document):
                    self.assertEqual((ours.returncode, ours.stdout),
                                     (theirs.returncode, theirs.stdout.replace(b"\r\n", b"\n")), theirs.stderr)

    def test_module_matches_jq(self):
        for index, a, exit_status in self.CASES:
            for document in self.DOCS:
                args = (["-e"] if exit_status else []) + named(a) + [INSTALLER_FILTERS[index]]
                with self.subTest(filter=index, document=document):
                    with tempfile.TemporaryDirectory() as tmp:
                        path = Path(tmp) / "settings.json"
                        path.write_text(json.dumps(document), encoding="utf-8")
                        theirs = subprocess.run(["jq", *args, str(path)], capture_output=True)
                    ours = run_module(args, document)
                    self.assertEqual(ours.returncode, theirs.returncode, ours.stderr + theirs.stderr)
                    if theirs.returncode in (0, 1):
                        # jq ends its lines the native way; the shell reads either.
                        self.assertEqual(ours.stdout, theirs.stdout.replace(b"\r\n", b"\n"))


if __name__ == "__main__":
    unittest.main()
