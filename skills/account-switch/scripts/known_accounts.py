"""The names of the sign-ins this skill saved, Claude's and Codex's (`known_accounts` in its manifest).

src/policy/egress/account_identity.py looks for them in a message for anyone but the owner. No Keychain read.
"""
import sys
from pathlib import Path

_HERE = Path(__file__).resolve()
sys.path[:0] = [p for p in (str(_HERE.parent), str(_HERE.parents[3] / "src")) if p not in sys.path]

import claude_signins  # noqa: E402
import codex_signins  # noqa: E402


def labels(workspace) -> list:
    ws = Path(workspace)
    return [s["label"] for s in claude_signins.saved(ws, None, "") + codex_signins.saved(ws)]
