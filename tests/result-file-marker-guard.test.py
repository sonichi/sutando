#!/usr/bin/env python3
"""PreToolUse result-file-marker-guard: deny a result body that attaches a file
the bridge will refuse to send (hooks/result-file-marker-guard.py).

Drives the real hook via stdin, the way Claude Code invokes it. Self-contained:
a temp workspace is pointed at via CLAUDE_CONFIG_DIR, and every attached file is
a real file created here, so a DENY can only come from the allowlist decision
and never from "the path doesn't exist" — the way this test would otherwise pass
for the wrong reason.

Reproduces the 2026-08-04 incident directly: a real, existing .mp4 under
`skill-repos/` attached from a result body. The bridge posted
`(file not allowed: …)` into the owner's channel and the task archived as
delivered.

Run: python3 tests/result-file-marker-guard.test.py
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HOOK = str(Path(__file__).resolve().parent.parent / "hooks" / "result-file-marker-guard.py")

WS = Path(tempfile.mkdtemp())
(WS / ".claude-sutando").mkdir(parents=True, exist_ok=True)
RESULTS = WS / "results"
RESULTS.mkdir(parents=True, exist_ok=True)
OUTSIDE = WS / "skill-repos" / "video-production"
OUTSIDE.mkdir(parents=True, exist_ok=True)

# Both files EXIST. Only their location differs — that is the whole policy.
SENDABLE = RESULTS / "talk-v10.mp4"
SENDABLE.write_bytes(b"\x00" * 32)
UNSENDABLE = OUTSIDE / "talk-v9-small.mp4"
UNSENDABLE.write_bytes(b"\x00" * 32)

# Redirect BOTH the hook's scope check and send_allowlist's roots at the temp
# workspace via the documented test-only hatch (sutando_config.py:341). They must
# come from the same resolve_workspace() call the delivery path uses — pointing
# only one of them at the fixture would make the positive control below
# meaningless, since every path would then be "outside the allowlist".
ENV = {**os.environ, "CLAUDE_CONFIG_DIR": str(WS / ".claude-sutando"),
       "SUTANDO_TEST_MODE": "1", "SUTANDO_WORKSPACE": str(WS)}
ENV.pop("SUTANDO_SKIP_FILE_MARKER_GUARD", None)


REPO = str(Path(__file__).resolve().parent.parent)
# Under the suite's coverage runner the hook child is measured too.
PYBASE = [sys.executable]
if os.environ.get("SUTANDO_TEST_SUBPROCESS_COVERAGE") == "1":
    PYBASE += ["-m", "coverage", "run", f"--rcfile={Path(REPO) / '.coveragerc'}"]


def run_full(payload, env=None, repo=REPO, argv=True):
    cmd = PYBASE + [HOOK] + (["--repo", repo] if argv and repo else [])
    p = subprocess.run(cmd, input=json.dumps(payload),
                       capture_output=True, text=True, env=env or ENV)
    assert p.returncode == 0, f"hook must always exit 0, got {p.returncode}: {p.stderr}"
    if not p.stdout.strip():
        return None
    return json.loads(p.stdout)["hookSpecificOutput"]


def run(payload, env=None, repo=REPO, argv=True):
    out = run_full(payload, env, repo, argv)
    return out and out["permissionDecision"]


def write_call(path, content, tool="Write"):
    key = {"Write": "content", "Edit": "new_string"}[tool]
    ti = {"file_path": str(path), key: content}
    if tool == "Edit":
        ti["old_string"] = "x"
    return {"tool_name": tool, "tool_input": ti}


RESULT = RESULTS / "task-123.txt"
BAD_BODY = f"Here it is.\n\n[file: {UNSENDABLE}]\n"
GOOD_BODY = f"Here it is.\n\n[file: {SENDABLE}]\n"

# 1. THE INCIDENT — an existing file outside the allowlist must be DENIED.
assert run(write_call(RESULT, BAD_BODY)) == "deny", \
    "an existing-but-unsendable attachment in a result body must be denied"

# 2. Positive control on the SAME body: the identical marker pointing into
#    results/ must pass. Without this, #1 could be denying for any reason.
assert run(write_call(RESULT, GOOD_BODY)) is None, \
    "a marker inside the allowlist must pass untouched"

# 3. Every marker spelling is gated (the bridge honours all three).
for kw in ("file", "send", "attach"):
    assert run(write_call(RESULT, f"x\n[{kw}: {UNSENDABLE}]\n")) == "deny", \
        f"[{kw}:] marker must be gated"

# 4. A missing path is denied too — the bridge cannot send it either.
assert run(write_call(RESULT, f"x\n[file: {OUTSIDE / 'ghost.mp4'}]\n")) == "deny", \
    "a marker naming a non-existent file must be denied"

# 5. SCOPE: the same bad body written OUTSIDE results/ is not this hook's
#    business — notes, drafts and prose quoting a path must pass.
assert run(write_call(WS / "notes" / "draft.md", BAD_BODY)) is None, \
    "only result bodies are gated"

# 6. A result with no marker is never inspected.
assert run(write_call(RESULT, "Just a text answer, no attachment.")) is None, \
    "a result without a marker must pass"

# 7. Edit-shaped calls are gated too — a result body can be produced by Edit.
assert run(write_call(RESULT, BAD_BODY, tool="Edit")) == "deny", \
    "Edit into a result body must be gated the same as Write"

# 8. Non-edit tools are untouched.
assert run({"tool_name": "Bash", "tool_input": {"command": f"echo [file: {UNSENDABLE}]"}}) is None, \
    "non-edit tools must pass"

# 9. Escape hatch works.
assert run(write_call(RESULT, BAD_BODY),
           env={**ENV, "SUTANDO_SKIP_FILE_MARKER_GUARD": "1"}) is None, \
    "SUTANDO_SKIP_FILE_MARKER_GUARD=1 must disable the guard"

# 10. Fail-OPEN: malformed stdin must allow, never wedge the core.
p = subprocess.run([sys.executable, HOOK], input="not json",
                   capture_output=True, text=True, env=ENV)
assert p.returncode == 0 and not p.stdout.strip(), \
    "malformed input must fail open (exit 0, no deny)"

# 11. The denial must be ACTIONABLE — naming the file and the fix. A deny the
#     author can't act on just moves the babysitting one step earlier.
reason = run_full(write_call(RESULT, BAD_BODY))["permissionDecisionReason"]
assert UNSENDABLE.name in reason, "the denial must name the offending file"
assert "results/" in reason, "the denial must point at the fix (stage into an allowed root)"

# ---------------------------------------------------------------- regressions
# 12. THE DEPLOYED-COPY BLOCKER (bassilkhilo-ag2 + qingyun-wu, PR #2596).
#     v1 discovered the repo by walking up from __file__, so once copied to
#     ~/.claude/hooks/ it resolved to the deploy dir, found no src/, and exited
#     0 on EVERY write — inert in its own documented deployment, silently.
#     Run the hook from a copy OUTSIDE any repo layout, with no --repo and no
#     $SUTANDO_REPO_ROOT, and assert it says so on stderr instead of passing mute.
import shutil
fake_home = Path(tempfile.mkdtemp()) / ".claude" / "hooks"
fake_home.mkdir(parents=True)
copied = fake_home / "result-file-marker-guard.py"
shutil.copy(HOOK, copied)
env_nore = {k: v for k, v in ENV.items() if k != "SUTANDO_REPO_ROOT"}
p = subprocess.run([sys.executable, str(copied)], input=json.dumps(write_call(RESULT, BAD_BODY)),
                   capture_output=True, text=True, env=env_nore)
assert p.returncode == 0 and not p.stdout.strip(), "unresolvable repo must fail open"
assert "INERT" in p.stderr, \
    f"an unresolvable repo root must be LOUD, not silent — stderr was {p.stderr!r}"

# 13. The same copied hook, given --repo, must WORK. Without this, #12 could be
#     passing because the copy is broken in some other way.
p = subprocess.run([sys.executable, str(copied), "--repo", REPO],
                   input=json.dumps(write_call(RESULT, BAD_BODY)),
                   capture_output=True, text=True, env=env_nore)
assert json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny", \
    "a copied hook with --repo must enforce"

# 14. $SUTANDO_REPO_ROOT is the other configured route.
p = subprocess.run([sys.executable, str(copied)], input=json.dumps(write_call(RESULT, BAD_BODY)),
                   capture_output=True, text=True, env={**env_nore, "SUTANDO_REPO_ROOT": REPO})
assert json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny", \
    "$SUTANDO_REPO_ROOT must configure the repo root"

# 15. SLACK ADAPTER ROOT (qingyun-wu, PR #2596). Slack extends the canonical
#     allowlist with <workspace>/slack-inbox/ so an uploaded file can be echoed
#     back. Judging a Slack result against the Discord/Telegram policy denies a
#     currently-supported reply path. The destination comes from the task's
#     `source:` field, so this must be allowed for slack and DENIED for discord —
#     the pair is the point: a global slack-inbox root would pass both.
inbox = WS / "slack-inbox"; inbox.mkdir(parents=True, exist_ok=True)
upload = inbox / "echo-me.png"; upload.write_bytes(b"\x00" * 16)
tasks = WS / "tasks"; tasks.mkdir(parents=True, exist_ok=True)
(tasks / "task-slack1.txt").write_text("id: task-slack1\nsource: slack\n")
(tasks / "task-disc1.txt").write_text("id: task-disc1\nsource: discord\n")
slack_body = f"echo\n\n[file: {upload}]\n"
assert run(write_call(RESULTS / "task-slack1.txt", slack_body)) is None, \
    "a slack-inbox upload must be sendable for a SLACK-sourced result"
assert run(write_call(RESULTS / "task-disc1.txt", slack_body)) == "deny", \
    "the same slack-inbox path must NOT be sendable for a DISCORD-sourced result"

# 16. UNRESOLVABLE destination -> CANONICAL roots only, never the union.
#     v2 used the union here; john-the-dev (PR #2596) reproduced why that is
#     wrong. Verified in the delivery code rather than assumed: discord and
#     telegram gate their proactive claim on
#     proactive_routing.should_claim_proactive, but slack-bridge.py:1443 claims
#     proactive files by RACE-RENAME. Three claimants, no deterministic winner,
#     so a provider-local root can never be safely authorized for a body whose
#     destination is unknown.
assert run(write_call(RESULTS / "task-nosuchtask.txt", slack_body)) == "deny", \
    "an unresolvable destination must use CANONICAL roots only, not the union"

# 17. THE PROACTIVE CASE john-the-dev actually reproduced: results/proactive-*.txt
#     has no task to name a source, and the union silently authorized Slack's
#     inbox for a file Discord/Telegram would refuse — the incident shape with a
#     clean guard pass in front of it.
assert run(write_call(RESULTS / "proactive-1785811070.txt", slack_body)) == "deny", \
    "a proactive body must not get Slack's adapter-local root"
#     ...while the canonical roots still pass for the same proactive body, so
#     #17 cannot be passing merely because proactive files are blanket-denied.
assert run(write_call(RESULTS / "proactive-1785811070.txt", GOOD_BODY)) is None, \
    "a proactive body attaching a canonical-root file must still pass"

# 18. QINGYUN-WU's P1: the REGISTERED COMMAND is stored as a shell string and
#     reparsed when the hook fires. An unquoted repo path containing a space is
#     split before _repo_root() sees it, and the hook goes silently INERT — the
#     very failure this PR closes, reintroduced through the deploy snippet.
#     Execute the stored command through a real shell, exactly as Claude Code does.
import shlex
import shutil
spaced = Path(tempfile.mkdtemp()) / "sutando repo with spaces"
shutil.copytree(REPO, spaced, symlinks=True,
                ignore=shutil.ignore_patterns(".git", "node_modules", "workspace"))
stored = f"{shlex.quote(sys.executable)} {shlex.quote(HOOK)} --repo {shlex.quote(str(spaced))}"
p = subprocess.run(["/bin/sh", "-c", stored], input=json.dumps(write_call(RESULT, BAD_BODY)),
                   capture_output=True, text=True, env=ENV)
assert p.returncode == 0, f"stored command must run: {p.stderr[:300]}"
assert "INERT" not in p.stderr, \
    f"a QUOTED spaced repo path must resolve, not go inert — stderr {p.stderr!r}"
assert json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny", \
    "a quoted spaced repo path must still enforce"
#     ...and the UNQUOTED form must visibly fail, so #18 proves quoting is what
#     fixes it rather than passing for some unrelated reason.
unquoted = f"{shlex.quote(sys.executable)} {shlex.quote(HOOK)} --repo {spaced}"
p2 = subprocess.run(["/bin/sh", "-c", unquoted], input=json.dumps(write_call(RESULT, BAD_BODY)),
                    capture_output=True, text=True, env=ENV)
assert "INERT" in p2.stderr, \
    f"the UNQUOTED spaced path must go inert (that is the bug) — stderr {p2.stderr!r}"

# Owner project files pass authoring only for signed, two-member owner DM tasks.
sys.path.insert(0, str(Path(REPO) / "src"))
from task_envelope import stamp_text

project = WS / "projects" / "demo" / "share.txt"
project.parent.mkdir(parents=True)
project.write_text("harmless fixture")
project_body = f"here it is\n[file: {project}]\n"
task = ("id: task-123\nsource: ag2space\nchannel_id: !owner:example.test\n"
        "channel_kind: dm\nroom_member_count: 2\naccess_tier: owner\ntask: share it\n")
task_path = tasks / RESULT.name
task_path.write_text(stamp_text(task, WS))
assert run(write_call(RESULT, project_body)) is None, "the signed owner DM must pass the hook"
for attr, other in (("channel_kind: dm", "channel_kind: room"),
                    ("room_member_count: 2", "room_member_count: 3"),
                    ("access_tier: owner", "access_tier: guest"),
                    ("source: ag2space", "source: slack"),
                    ("id: task-123", "id: task-other")):
    task_path.write_text(stamp_text(task.replace(attr, other), WS))
    assert run(write_call(RESULT, project_body)) == "deny", other
denied = run_full(write_call(RESULT, project_body))["permissionDecisionReason"]
assert "share.txt  (deliverable only in a verified owner DM)" in denied, denied
assert str(project) not in denied, "an owner-DM-only denial names the file, never its path"
# The fix names the owner DM only for a task asked elsewhere, never for one already there.
ELSEWHERE, UNPROVEN = "reply from the owner DM instead", "could not be verified as one"


def fix_text():
    return run_full(write_call(RESULT, project_body))["permissionDecisionReason"]


assert UNPROVEN in denied and ELSEWHERE not in denied, denied
for attr, other, said, unsaid in (
        ("channel_kind: dm", "channel_kind: room", ELSEWHERE, UNPROVEN),
        ("access_tier: owner", "access_tier: guest", ELSEWHERE, UNPROVEN),
        ("source: ag2space", "source: slack", ELSEWHERE, UNPROVEN),
        ("room_member_count: 2", "room_member_count: 3", UNPROVEN, ELSEWHERE)):
    task_path.write_text(stamp_text(task.replace(attr, other), WS))
    text = fix_text()
    assert said in text and unsaid not in text, (other, text)
task_path.write_text(task)
text = fix_text()
assert UNPROVEN in text and ELSEWHERE not in text, ("an unsigned owner DM task", text)
# A room id of room version 12 has no server part: `!` and 43 characters.
BARE_ROOM = "!" + "Qx7_" * 10 + "k-Z"
task_path.write_text(stamp_text(task.replace("!owner:example.test", BARE_ROOM), WS))
assert run(write_call(RESULT, project_body)) is None, "a signed owner DM whose id names no server must pass"
for bad_room in ("!owner", "owner:example.test", "!owner :example.test",
                 BARE_ROOM[:-1], BARE_ROOM + "A", BARE_ROOM[1:], BARE_ROOM.replace("_", "/")):
    task_path.write_text(stamp_text(task.replace("!owner:example.test", bad_room), WS))
    assert run(write_call(RESULT, project_body)) == "deny", f"malformed room id {bad_room!r}"
text = fix_text()
assert UNPROVEN in text and ELSEWHERE not in text, ("a malformed room id", text)
task_path.unlink()
assert run(write_call(RESULT, project_body)) == "deny", "no task file is no proof"
task_path.write_text(task)
assert run(write_call(RESULT, project_body)) == "deny", "unsigned owner claim is not proof"
task_path.write_text(stamp_text(task, WS).replace("share it", "send it"))
assert run(write_call(RESULT, project_body)) == "deny", "tampered task must not grant admission"
proactive = run_full(write_call(RESULTS / "proactive-123.txt", project_body))
assert proactive["permissionDecision"] == "deny"
assert ELSEWHERE in proactive["permissionDecisionReason"], proactive
task_path.write_text(stamp_text(task, WS))
# A task that cannot be read or checked is doubt, and doubt denies (never the fail-open path).
task_path.unlink()
task_path.mkdir()
assert run(write_call(RESULT, project_body)) == "deny", "an unreadable task must not grant admission"
task_path.rmdir()
task_path.write_bytes(b"\xff\xfe not utf-8")
assert run(write_call(RESULT, project_body)) == "deny", "an undecodable task must not grant admission"
task_path.write_text(stamp_text(task, WS))
from task_envelope import key_path
os.chmod(key_path(WS), 0)
try:
    assert run(write_call(RESULT, project_body)) == "deny", "an unreadable signing key must not grant admission"
finally:
    os.chmod(key_path(WS), 0o600)
assert run(write_call(RESULT, project_body)) is None, "the signed owner DM passes again once readable"
# A broken dependency of the owner-DM check denies too, and the general guard goes on working.
# The hook is the real one; only the policy it reads comes from the copied repo.
def run_copied(content):
    return run(write_call(RESULT, content), repo=str(spaced))


assert run_copied(project_body) is None, "control: the copied repo admits the signed owner DM"
envelope = spaced / "src" / "task_envelope.py"
kept = envelope.read_text()
envelope.write_text("raise ImportError('broken dependency')\n")
try:
    assert run_copied(project_body) == "deny", "an attestation module that cannot load must not grant admission"
finally:
    envelope.write_text(kept)
policy = spaced / "src" / "policy" / "egress" / "attachment.py"
kept = policy.read_text()
for broken, what in (
        ("\ndef is_owner_dm_sendable(*a, **k):\n    raise RuntimeError('broken check')\n", "raises"),
        ("\ndel is_owner_dm_sendable\n", "is missing")):
    policy.write_text(kept + broken)
    try:
        assert run_copied(project_body) == "deny", f"an owner-DM check that {what} must not grant admission"
        assert run_copied(GOOD_BODY) is None, f"an owner-DM check that {what} must not deny a sendable file"
        assert run_copied(BAD_BODY) == "deny", f"an owner-DM check that {what} must not switch the guard off"
    finally:
        policy.write_text(kept)
assert run_copied(project_body) is None, "the copied repo admits the signed owner DM again once mended"

escape = project.parent / "escape.txt"
escape.symlink_to(UNSENDABLE)
assert run(write_call(RESULT, f"x\n[file: {escape}]\n")) == "deny", "owner DM still denies escapes"

print("PASS: result-file-marker-guard — denies an EXISTING file outside the allowlist "
      "(the 2026-08-04 incident) with a positive control on the same body, gates all three "
      "marker spellings + Edit, scopes to results/ only, honours the escape hatch, "
      "fails open on bad input, emits an actionable reason, is LOUD (not silent) when the "
      "repo root is unconfigured in a deployed copy, enforces once given --repo or "
      "$SUTANDO_REPO_ROOT, and applies the SLACK adapter's extra root only to "
      "slack-sourced results, uses CANONICAL-ONLY for an unresolvable/proactive destination, "
      "and survives a shell-reparsed registration whose repo path contains a space")
