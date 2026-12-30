#!/usr/bin/env python3
"""Put what you found on a card the owner answered with words.

Usage: printf '%s' "<one or two plain sentences>" | python3 scripts/card-finding.py <hitl id> <code>

A Yes that came with words was not pressed (src/hitl/held.py). This shows the finding on that card,
with its buttons open again; the owner decides. It presses nothing. Secrets are redacted.
<code> stands at the end of the message with the owner's words. It shows that the message was read to its
end, and it belongs to those words: newer words begin a new check, and the older code is refused.
Exit: 0 shown on the card at its next update; 1 the card does not wait for this one (say it in chat); 2 usage."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))  # lint-workspace-resolution: allow-repo-root

from chat_redaction import redact_chat_body  # noqa: E402

from hitl import held  # noqa: E402
from hitl.manager import HitlManager, HitlStore, store_roots  # noqa: E402


def main(argv, text, roots=None) -> int:
    finding = " ".join(redact_chat_body(text).split())
    if len(argv) != 2 or not HitlStore.valid_id(argv[0]) or not argv[1].strip() or not finding:
        print("usage: printf '%s' \"<finding>\" | card-finding.py <hitl id> <code>", file=sys.stderr)
        return 2
    if held.units(finding) > held.FINDING_MAX:
        print(f"too long: {held.units(finding)} characters, at most {held.FINDING_MAX}", file=sys.stderr)
        return 2
    for root in roots if roots is not None else store_roots():
        if root.is_dir() and HitlManager(HitlStore(root)).note_held(argv[0], finding, argv[1]):
            print("on the card")
            return 0
    print("not on the card: it is closed or answered, newer words were typed on it, or the code is wrong. "
          "Say what you found in chat", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.stdin.read()))
