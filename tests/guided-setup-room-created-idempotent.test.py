#!/usr/bin/env python3
"""guided-setup Step 5 makes one doc and one intro even when two copies of room_created run at once.

"If the doc already exists, don't make it again" is check-then-create: two concurrent copies both
see no doc and both create one. The playbook therefore gives each write a fixed operation id made
from the run id, which room.commons.pages.create and room.message.send answer at most once. The
playbook is prose, so this pins its wording: each write names its Action and its fixed id, the
ids are distinct from every other id the playbook uses, and the manifest's local_changes (the
delta over the backend's copy) is still present in SKILL.md, so a re-vendor that drops it fails.

Run: python3 tests/guided-setup-room-created-idempotent.test.py   (exit 0 pass / 1 fail)
"""
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SKILL = REPO / "skills" / "guided-setup" / "SKILL.md"
MANIFEST = REPO / "skills" / "guided-setup" / "manifest.json"

failures = []


def check(name, cond, detail=""):
    print(("  ok  " if cond else "  FAIL ") + name + ((" — " + detail) if detail and not cond else ""))
    if not cond:
        failures.append(name)


text = " ".join(SKILL.read_text(encoding="utf-8").split())
section = re.search(r"## Step 5: when the room is created(.*?)## Rooms and docs", text)
step5 = section.group(1) if section else ""
check("SKILL.md has a Step 5", bool(step5))

doc = re.search(r"1\. Create the doc(.*?)2\. Post the intro", step5)
intro = re.search(r"2\. Post the intro(.*?)3\. Call update", step5)
doc, intro = (doc.group(1) if doc else ""), (intro.group(1) if intro else "")

check("the doc is created with room.commons.pages.create as a Doc page",
      "`room.commons.pages.create` with `kind` `markdown`" in doc, doc[:160])
check("the doc create carries the fixed operation id guided-<run_id>-doc",
      "operation id `guided-<run_id>-doc`" in doc, doc[:200])
check("the doc's outline goes in the same create call, not a second write",
      "as the page's first body in that same call" in doc)
check("the intro is sent with room.message.send", "`room.message.send`" in intro, intro[:160])
check("the intro send carries the fixed operation id guided-<run_id>-intro",
      "operation id `guided-<run_id>-intro`" in intro, intro[:200])
check("the intro still mentions every invited agent", "@-mention every invited agent" in intro)
check("the ids are fixed per run, never new per attempt",
      "Use exactly these ids, never a new one per attempt." in step5)
check("the existence check is kept for a later redelivery",
      "if the doc already exists in this room, or your intro is already posted, don't make it again." in step5)
check("the doc is created before the intro, and the run is done last",
      bool(doc) and bool(intro) and step5.index("1. Create the doc") < step5.index("2. Post the intro")
      < step5.index('3. Call update `{"state": "done"}`'))

ids = re.findall(r"`(guided-<run_id>-[\w<>-]+)`", text)
check("each Step 5 id is used once in the playbook",
      ids.count("guided-<run_id>-doc") == 1 and ids.count("guided-<run_id>-intro") == 1, str(ids))
others = {i for i in ids if i not in ("guided-<run_id>-doc", "guided-<run_id>-intro")}
check("no other write shares a Step 5 id",
      not others & {"guided-<run_id>-doc", "guided-<run_id>-intro"} and bool(others), str(sorted(others)))

manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
prov = manifest.get("provenance", {})
local = prov.get("local_changes", "")
check("the manifest declares the Step 5 delta over the backend's copy",
      "guided-<run_id>-doc" in local and "guided-<run_id>-intro" in local, local)
check("the manifest still names the backend copy and the commit it was taken from",
      prov.get("source_path", "").endswith("skills/guided-setup/SKILL.md")
      and re.fullmatch(r"[0-9a-f]{40}", prov.get("source_commit", "")) is not None, str(prov))

if failures:
    print(f"{len(failures)} FAILED: {failures}")
    sys.exit(1)
print("all passed")
