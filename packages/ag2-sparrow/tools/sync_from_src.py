#!/usr/bin/env python3
"""Regenerate the package modules from the canonical sutando src/ (single source).

Everything in MAP below is bundled verbatim from sonichi/sutando `src/`, which is
canonical for those modules — currently 68 of them, including outbox.py and its
transport seam outbox_adapter.py. Only the modules NOT in MAP are package-canonical
and intentionally diverge from src (remote_gateway_bridge, _dirs, send_allowlist:
dir-interface, no workspace-resolution).

MAP is the authority on which is which. This docstring named three modules for a
long time after MAP grew past them, so it read as "outbox is not covered" — the
opposite of what --check does. When you add an entry, the count above is the only
thing here that needs updating; better still, read MAP.

MAP keys are repo-relative source paths, not bare filenames under a fixed
directory — every current entry happens to live under src/, but the key can
name any path in this repo (e.g. a skill script) that a package module needs
to stay in sync with.

The relay client lives canonically in sonichi/sutando `src/` (the core
runs it directly). This package is a *distribution* of those exact files — never
a hand-edited fork. Run this to refresh the copies; `--check` (used in CI/tests)
fails if the package has drifted from src/.

    python tools/sync_from_src.py          # regenerate
    python tools/sync_from_src.py --check   # verify in sync (exit 1 on drift)
"""
import sys
from pathlib import Path

# repo-relative source path (resolved against REPO_ROOT) -> package module
# (hyphen→underscore for the bridge); not inferred against one fixed directory.
MAP = {
    "src/task_archive.py": "task_archive.py",
    "src/local_task_protocol.py": "local_task_protocol.py",
    # AgentTrigger event vocabulary + playbook ids; the bridge sanitizes trigger headers through it
    "src/agent_triggers.py": "agent_triggers.py",
    # which served task is another copy of a message already taken; the bridge's own intake gate asks it
    "src/lane_dedupe.py": "lane_dedupe.py",
    "src/result_markers.py": "result_markers.py",
    "src/delivery/readiness.py": "result_ready.py",
    # the one results/ publisher: the bridge stages and renames through it
    "src/result_publish.py": "result_publish.py",
    "src/result_commit.py": "result_commit.py",
    # a result's Activity labels side file; the hatch and result_publish write it, the bridge reads it
    "src/result_labels.py": "result_labels.py",
    # terminal disposal of a result file (claim / verify / quarantine / recover);
    # the gateway delegates, tests/gateway-disposal-delegation.test.py pins it
    "src/delivery/disposal.py": "result_disposal.py",
    "src/dedup_recovery.py": "dedup_recovery.py",
    "src/file_lock.py": "file_lock.py",
    "src/at_fd.py": "at_fd.py",
    # what Windows records about a process; outbox asks it
    "src/windows_process.py": "windows_process.py",
    # one-process exclusion per work root (flock + holder record); builds on file_lock
    "src/holder_lock.py": "holder_lock.py",
    # where the gateway credentials come from and which source wins; parsing and masking are
    # the generated gateway_credentials contract it imports
    "src/gateway_credential_sources.py": "gateway_credential_sources.py",
    # the one temp-and-replace writer for a private file; gateway_credential_sources writes through it
    "src/private_file.py": "private_file.py",
    # the non-blocking, bounded reader every adapter uses for a credential file
    "src/bounded_file_read.py": "bounded_file_read.py",
    # which homeservers are DotSpaces; the bridge's IPv4 preference asks it per gateway host
    "src/dotspace.py": "dotspace.py",
    # the one builder of a link to a room or message; the notice about lost replies links the question
    "src/ag2space_links.py": "ag2space_links.py",
    "src/workspace_lock.py": "workspace_lock.py",
    "src/chat_secret_filter.py": "chat_secret_filter.py",
    "src/policy/egress/result.py": "team_result_guard.py",
    # whether an outgoing text tells a non-owner this install's account; the guard calls it
    "src/policy/egress/account_identity.py": "account_identity.py",
    # which digests a Team result may carry; the guard and the chat filter share it
    "src/policy/egress/public_digest.py": "public_digest.py",
    # its config declaration; the helper reads it from beside itself
    "src/policy/egress/public_digest.manifest.json": "public_digest.manifest.json",
    "src/policy/guardrail.py": "team_guardrail.py",
    # the runner the guardrail's delegation line names, by its path beside the guardrail
    "src/policy/confined_codex.py": "confined_codex.py",
    "src/vault_set_grammar.py": "vault_set_grammar.py",
    "src/send_failure_policy.py": "send_failure_policy.py",
    # send_failure_policy.resolve_failed_send imports it; vendoring one without
    # the other ships a copy that dies on first call (ModuleNotFoundError).
    "src/proactive_recovery.py": "proactive_recovery.py",
    # what a bridge does with its command line; the bridge asks it when a launcher starts it
    "src/bridge_args.py": "bridge_args.py",
    # outbox core + its transport seam: src-canonical like send_failure_policy,
    # so the coverage gate (source = src) can see them.
    "src/outbox.py": "outbox.py",
    # how long a message has been tried, asleep not counted: outbox imports it
    "src/tried_time.py": "tried_time.py",
    "src/outbox_adapter.py": "outbox_adapter.py",
    # operator recovery surface; src-canonical for the same reason as outbox.py
    "src/outbox_cli.py": "outbox_cli.py",
    # quarantine naming: the bridge moves results in, requeue moves them back
    "src/undelivered_quarantine.py": "undelivered_quarantine.py",
    # the destined-proactive filename grammar every bridge and the voice drain read
    "src/proactive_routing.py": "proactive_routing.py",
    # which tasks were only read; every sender that knows its task asks it, and proactive_routing before any claim
    "src/watched_tasks.py": "watched_tasks.py",
    # task ordering (urgent > normal > low, FIFO within a tier) for every inbox consumer
    # The notes for the owner about rooms an agent only reads, and the one way such a note is sent.
    "src/owner_notice.py": "owner_notice.py",
    "src/room_observe.py": "room_observe.py",
    "src/task_priority.py": "task_priority.py",
    "src/agent_turn.py": "agent_turn.py",
    # the one reader of a number from untrusted JSON
    "src/safe_number.py": "safe_number.py",
    # one adapter's task execution lifecycle: work-dir lock, classifier, claims, publication
    "src/task_lifecycle.py": "task_lifecycle.py",
    # worker-pool completion-record contract: the pool skill writes through it
    # and the bridge reads through it, so neither keeps a private predicate.
    "skills/worker-pool/scripts/pool_record.py": "pool_record.py",
    # the CLI's abnormal-banner grammar (login prompt, provider limit, compaction, parked error), as data
    "src/cli_wedge_patterns.py": "cli_wedge_patterns.py",
    # the tmux tri-state probe and the guarded pane-key send with its two shell scripts
    "src/tmux_probe.py": "tmux_probe.py",
    "src/tmux_pane_keys.py": "tmux_pane_keys.py",
    # the shell tmux_pane_keys spawns: Git for Windows bash by path, `bash` elsewhere
    "src/host_bash.py": "host_bash.py",
    "src/pane_key_policy.py": "pane_key_policy.py",
    # what typing /model into Claude Code relies on, shared with the core's model-switch skill
    "src/claude_model_switch.py": "claude_model_switch.py",
    # the one reader of a CLI's input box (the core's pane gate re-exports it); claude_model_switch imports it
    "src/pane_composer.py": "pane_composer.py",
    "src/tmux-pane-keys.sh": "tmux-pane-keys.sh",
    "src/bounded-wait.sh": "bounded-wait.sh",
    # the HITL decision domain and store (the claude-local card's CAS), imports relative-first
    "src/hitl/__init__.py": "hitl/__init__.py",
    "src/hitl/schema.py": "hitl/schema.py",
    "src/hitl/held.py": "hitl/held.py",
    "src/hitl/host.py": "hitl/host.py",
    "src/hitl/manager.py": "hitl/manager.py",
    "src/hitl/projector.py": "hitl/projector.py",
    "src/hitl/renotify.py": "hitl/renotify.py",
    "src/hitl/replies.py": "hitl/replies.py",
    "src/hitl/recovery.py": "hitl/recovery.py",
    # agent panel cards: connector_cards builds, records and judges clicks with the core's own code
    "src/agent_card.py": "agent_card.py",
    "src/issued_cards.py": "issued_cards.py",
    "src/local_record.py": "local_record.py",
    # what anyone but the owner is told about the account and model, and the words that ask
    "src/card_words.py": "card_words.py",
    # a CLI sign-in run by a detached supervisor, and Claude Code's code handoff built on it, shared with the
    # core's account card
    "src/detached_login.py": "detached_login.py",
    "src/claude_signin_handoff.py": "claude_signin_handoff.py",
    # what a Claude sign-in may show on a runtime profile; the claude-local reader builds its block with it
    "src/claude_signin_rules.py": "claude_signin_rules.py",
}
PKG_DIR = Path(__file__).resolve().parent.parent / "ag2_sparrow"
REPO_ROOT = Path(__file__).resolve().parents[3]


def main() -> int:
    if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):  # the check mark is not in a Windows code page
        sys.stdout.reconfigure(encoding="utf-8")
    check = "--check" in sys.argv
    drift = []
    for src_rel, pkg_name in MAP.items():
        src = REPO_ROOT / src_rel
        pkg = PKG_DIR / pkg_name
        if not src.exists():
            print(f"MISSING canonical source: {src}", file=sys.stderr)
            return 1
        # Bytes: on Windows text mode hides CRLF drift on read and adds it on write.
        want = src.read_bytes()
        want.decode("utf-8")
        have = pkg.read_bytes() if pkg.exists() else None
        if check:
            if have != want:
                drift.append(pkg_name)
        else:
            pkg.parent.mkdir(parents=True, exist_ok=True)
            pkg.write_bytes(want)
    if check:
        if drift:
            print("DRIFT — package out of sync with src/: " + ", ".join(drift), file=sys.stderr)
            print("Run: python tools/sync_from_src.py", file=sys.stderr)
            return 1
        print("in sync with src/")
    else:
        print(f"synced {len(MAP)} modules")
    return 0


if __name__ == "__main__":
    sys.exit(main())
