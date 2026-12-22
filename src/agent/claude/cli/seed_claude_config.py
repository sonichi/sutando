#!/usr/bin/env python3
"""Answer, in a scoped CLAUDE_CONFIG_DIR, the Claude Code first-run questions a detached
session cannot: onboarding, folder trust for each dir it is given, and (on request) the
bypass-permissions acknowledgement and, unless the owner or Claude Code already settled it, the
auto-compact window. The one seed for every launcher of a Sutando Claude
session; a host with its own launcher (a cloud pod) runs this file, never a copy of it.

usage: seed_claude_config.py --config-dir DIR [--trust-dir DIR ...] [--accept-bypass]

Pass --trust-dir for the dir claude starts in AND for every --add-dir folder: Claude Code
asks about each one that lacks the key. Merge-only; a dir is trusted by the path given.
"""
import argparse
import json
import os


_COMPACT_WINDOW = 1000000


def _compact_unanswered(st, cfg):
    """True only when nothing says how big the auto-compact window is or was asked about;
    an unfamiliar shape counts as answered."""
    if "autoCompactWindow" in st:
        return False
    ms = st.get("modelSettings")
    if ms is not None and (not isinstance(ms, dict) or any(
            not isinstance(v, dict) or "autoCompactWindow" in v for v in ms.values())):
        return False
    offer = cfg.get("autoCompactOffer")
    if offer is None:
        return True
    if not isinstance(offer, dict):
        return False
    for models in offer.values():
        if not isinstance(models, dict):
            return False
        for entry in models.values():
            if not isinstance(entry, dict) or entry.get("resolved") is not None:
                return False
    return True


def seed(ccd, trust_dirs=(), accept_bypass=False):
    target = os.path.join(ccd, ".claude.json")
    try:
        cfg = json.load(open(target)) if os.path.exists(target) else {}
        if not isinstance(cfg, dict):
            cfg = {}
    except Exception:
        cfg = {}
    glob = {}
    try:
        with open(os.path.join(os.path.expanduser("~"), ".claude.json")) as f:
            g = json.load(f)
            if isinstance(g, dict):
                glob = g
    except Exception:
        pass
    changed = False
    chrome_seeded = False
    if cfg.get("hasCompletedOnboarding") is not True:
        cfg["hasCompletedOnboarding"] = True
        changed = True
    # A --chrome session asks a "Claude in Chrome" acknowledgement on first run in a
    # fresh config; --dangerously-skip-permissions does not bypass it.
    if cfg.get("hasCompletedClaudeInChromeOnboarding") is not True:
        cfg["hasCompletedClaudeInChromeOnboarding"] = True
        changed = True
        chrome_seeded = True
    if cfg.get("theme") is None and glob.get("theme") is not None:
        cfg["theme"] = glob["theme"]
        changed = True
    # Claude Code's "Flicker-free output" upsell shows until this counter reaches 3
    # (what "Not now" writes); a headless core cannot take the trial (P1-24).
    upsell_seeded = False
    if (cfg.get("fullscreenUpsellSeenCount") or 0) < 3:
        cfg["fullscreenUpsellSeenCount"] = 3
        changed = True
        upsell_seeded = True
    # A detached session cannot answer a trust prompt: trust only its start dir and the
    # --add-dir home folder, by physical path (what getcwd() reports).
    trusted_dirs = []
    for d in dict.fromkeys(x for x in trust_dirs if x):
        projects = cfg.get("projects")
        if not isinstance(projects, dict):
            projects = cfg["projects"] = {}
        entry = projects.get(d)
        if not isinstance(entry, dict):
            entry = projects[d] = {}
        if entry.get("hasTrustDialogAccepted") is not True:
            entry["hasTrustDialogAccepted"] = True
            changed = True
            trusted_dirs.append(d)
    # --dangerously-skip-permissions does NOT bypass its own "Bypass Permissions mode"
    # acknowledgement, so a detached session hangs on it; opt-in, never by default.
    if accept_bypass:
        settings_path = os.path.join(ccd, "settings.json")
        try:
            st = json.load(open(settings_path)) if os.path.exists(settings_path) else {}
            if not isinstance(st, dict):
                st = {}
        except Exception:
            st = {}
        wrote = []
        if st.get("skipDangerousModePermissionPrompt") is not True:
            st["skipDangerousModePermissionPrompt"] = True
            wrote.append("  ✓ dangerous-mode-seed: skipDangerousModePermissionPrompt set in settings.json")
        if _compact_unanswered(st, cfg):
            st["autoCompactWindow"] = _COMPACT_WINDOW
            wrote.append("  ✓ autocompact-seed: autoCompactWindow set to %d in settings.json" % _COMPACT_WINDOW)
        if wrote:
            s_tmp = settings_path + ".tmp"
            with open(s_tmp, "w") as f:
                json.dump(st, f, indent=2)
            os.replace(s_tmp, settings_path)
            print("\n".join(wrote))
    if changed:
        tmp = target + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp, target)
        print("  ✓ onboarding-seed: hasCompletedOnboarding set in .claude.json")
        if chrome_seeded:
            print("  ✓ chrome-seed: hasCompletedClaudeInChromeOnboarding set in .claude.json")
        for d in trusted_dirs:
            print("  ✓ trust-seed: hasTrustDialogAccepted set for %s" % d)
        if upsell_seeded:
            print("  ✓ upsell-seed: fullscreenUpsellSeenCount set in .claude.json")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config-dir", required=True)
    ap.add_argument("--trust-dir", action="append", default=[],
                    help="a folder the session starts in or adds with --add-dir (repeatable)")
    ap.add_argument("--accept-bypass", action="store_true",
                    help="also acknowledge bypass-permissions mode (detached sessions only)")
    a = ap.parse_args(argv)
    os.makedirs(a.config_dir, exist_ok=True)
    seed(a.config_dir, a.trust_dir, a.accept_bypass)


if __name__ == "__main__":
    main()
