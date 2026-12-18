#!/usr/bin/env python3
"""Every reader of a skill manifest's `config` goes through src/skill_config.py (or, on the voice side,
src/skill-host-config.ts), so a declared key reads the same CLI > env > .env > host skill-config.json >
manifest value in every process. A raw `config` read is allowed only where listed below, with its reason."""
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
RAW_READ = re.compile(r"""\.get\(\s*["']config["']|\[\s*["']config["']\s*\]|\b(?:manifest|parsed|data)\.config\b""")
SOURCE_SUFFIXES = (".py", ".sh", ".ts", ".mjs", ".js", ".swift")
SKIP_DIRS = {"node_modules", "__pycache__", ".build", "tests"}

# Files that read a manifest's raw `config` block, and why that is not a second precedence.
RAW_ALLOWED = {
    "src/skill_config.py": "the owner of the precedence",
    "src/skill-manifest-config.sh": "the launcher lister; substitutes the host value through skill_config",
    "src/connections.py": "locates the declaring manifest; the value comes from skill_config.config_value",
    "src/sparrowd.py": "reads the interpreter key's name; the value comes from skill_config.config_value",
    "src/Sutando/main.swift": "desktop app model menu (Swift): reads the manifest choices directly",
    "src/policy/egress/public_digest.py": "a core module's own manifest, not a skill's; vendored without src/",
    "scripts/lint-skill.py": "lints the declaration, reads no value",
    "skills/image-generation/scripts/generate.py": "fallback for a copied install without the core tree",
    "skills/pr-watch/scripts/pr_watch.py": "the state-dir copy runs without a checkout",
    "skills/proactive-loop/scripts/codex-auto-reset.py": "manifest-only when a caller injects an environ",
    "skills/proactive-loop/scripts/self-development-enabled.py": "manifest-only when a caller injects an environ",
    "skills/process-hygiene/scripts/reap_orphans.py": "manifest-only when a caller injects an env",
    "skills/quota-tracker/scripts/statusline_config.py": "manifest_config kept for callers; config() routes",
    "skills/owner-agent-consult/scripts/consult_policy.py": "feeds manifest_cfg into skill_config.config_value",
    "skills/trusted-capabilities/scripts/catalog.py": "a trust allowlist: the shipped manifest only, by design",
    "skills/learning-window/scripts/dispatch_collection.py": "structured (non-string) config given by --config",
    "src/inline-tools.ts": "the voice loader; applies the block through src/skill-host-config.ts",
    "skills/x-twitter/manifest-config.mjs": "readManifestConfig, the fallback when skill_config.py cannot run",
    "skills/skill-usage-report/scripts/report-usage.py": "AG2_CLOUD_ORIGIN is local-only and, like cloud_auth, "
                                                         "reads env then the shipped manifest",
}

# Readers of declared keys that resolve them through skill_config (or its CLI) or the TS helper.
ROUTED = (
    "src/connections.py", "src/sparrowd.py", "src/claude_routing.sh", "src/remote-gateway-bridge.py",
    "src/inline-tools.ts", "src/skill-manifest-config.sh",
    "scripts/witness-reap.sh",
    "skills/account-switch/scripts/limit_switch.py",
    "skills/agent-activity/hooks/activity-hook.py", "skills/agent-activity/scripts/phase_line.py",
    "skills/agent-activity/scripts/stop_interrupt.py", "skills/agent-mentions/scripts/agent_mentions_gate.py",
    "skills/bee-actions/scripts/bee_actions.py",
    "skills/collaboration-intelligence/scripts/collab_map.py", "skills/commitments/scripts/commitments_shared.py",
    "skills/commons-app-builder/scripts/build_request.py",
    "skills/engine-conflict-resolve/scripts/_common.py", "skills/flaky-to-author/scripts/flaky-to-author.py",
    "skills/image-generation/scripts/generate.py", "skills/local-tts/scripts/local_tts.py",
    "skills/model-switch/scripts/model_card.py", "skills/model-switch/scripts/switch-model.sh",
    "skills/own-pr-shepherd/scripts/own_prs.py", "skills/owner-agent-consult/scripts/consult_policy.py",
    "skills/pending-questions/scripts/pending_questions_room_db.py", "skills/pr-watch/scripts/pr_watch.py",
    "skills/proactive-loop/scripts/codex-auto-reset.py",
    "skills/proactive-loop/scripts/self-development-enabled.py",
    "skills/process-hygiene/scripts/reap_orphans.py", "skills/quota-tracker/scripts/statusline_config.py",
    "skills/quota-tracker/scripts/usage_report.py", "skills/schedule-crons/scripts/crons_table.py",
    "skills/status-ack/scripts/status_ack.py",
    "skills/task-progress/scripts/notify.py", "skills/worker-pool/scripts/pool_ask.py",
    "skills/worker-pool/scripts/pool_delivery.py", "skills/worker-pool/scripts/pool_handoff.py",
    "skills/worker-pool/scripts/pool_identity_request.py", "skills/worker-pool/scripts/worker-mcp-credential.sh",
    "skills/x-twitter/manifest-config.mjs",
)


def sources():
    for top in ("src", "skills", "scripts"):
        for path in sorted((REPO / top).rglob("*")):
            rel = path.relative_to(REPO)
            if path.is_file() and path.suffix in SOURCE_SUFFIXES and not SKIP_DIRS & set(rel.parts) \
                    and ".test." not in path.name:
                yield rel.as_posix(), path


class SkillConfigReaders(unittest.TestCase):
    def test_no_raw_manifest_config_read_outside_the_allowed_list(self):
        found = {rel for rel, path in sources() if RAW_READ.search(path.read_text(errors="ignore"))}
        self.assertEqual(sorted(found - set(RAW_ALLOWED)), [],
                         "route these through src/skill_config.py, or add them to RAW_ALLOWED with a reason")
        self.assertEqual(sorted(set(RAW_ALLOWED) - found), [], "stale RAW_ALLOWED entries")

    def test_each_routed_reader_goes_through_the_shared_owner(self):
        owners = ("skill_config", "skill-host-config", "readHostResolvedConfig", "skill_manifest_config_pending")
        missing = [rel for rel in ROUTED if not any(o in (REPO / rel).read_text(errors="ignore") for o in owners)]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
