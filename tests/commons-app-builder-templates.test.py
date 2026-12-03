#!/usr/bin/env python3
"""Tests for skills/commons-app-builder/templates/: each schema, each page's GUIDE.md contract,
and that the two agree. Hermetic, no network. The data paths are exercised in
tests/commons-app-builder-templates.test.mjs; CSS layout needs a browser and is not checked."""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_SKILL = _ROOT / "skills" / "commons-app-builder"
_TPL = _SKILL / "templates"

spec = importlib.util.spec_from_file_location("check_page", _SKILL / "scripts" / "check_page.py")
cp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cp)

passed: list[str] = []


def check(name, cond):
    assert cond, f"FAIL {name}"
    passed.append(name)


TEMPLATES = ["tracker", "poll", "planner", "turn-game", "research-desk", "task-board"]
# The property types GUIDE.md's prop_add table allows.
TYPES = {
    "title", "text", "number", "date", "checkbox", "select", "status",
    "person", "created_by", "url", "email", "phone", "files",
}
OPTIONED = {"select", "status"}
GROUPS = {"todo", "doing", "done"}

check("templates-dir-exists", _TPL.is_dir())
check("readme-exists", (_TPL / "README.md").is_file())
check("all-templates-present", sorted(p.name for p in _TPL.iterdir() if p.is_dir()) == sorted(TEMPLATES))

readme = (_TPL / "README.md").read_text(encoding="utf-8")
guide = (_SKILL / "GUIDE.md").read_text(encoding="utf-8")
check("guide-references-templates", "templates/" in guide and "README" in guide)
flat = " ".join(guide.split())
check("guide-says-where-the-templates-live", "under `skills/commons-app-builder/templates/`" in flat
      and "it is enough to build without them" in flat)

# A Commons write's unknown outcome: resend unchanged with the same id, never ask operation.inspect.
actions = " ".join(guide.split("**Actions.**", 1)[1].split("\n\n", 1)[0].split())
check("guide-unknown-outcome-resend-is-conditional-on-the-description",
      "After an unknown outcome, if the Action's description says a repeated `operation_id` is safe,"
      " send the identical request again with the same `operation_id`" in actions)
check("guide-unknown-outcome-never-a-new-id", "Never resend it with a new id" in actions)
check("guide-unknown-outcome-reads-back-otherwise",
      "Otherwise, or if you cannot resend it unchanged, read the page or rows back before deciding" in actions)
check("guide-same-key-retry-promises-no-delivery", "delivers it once" not in flat
      and "That promises no dispatch or receipt: it can still be declined, refused or stay unresolved" in flat)
check("guide-never-sends-the-reader-to-operation-inspect",
      flat.count("operation.inspect") == flat.count("`operation.inspect` does not know these writes") == 1)
# Registering is the default, stated before the steps: an agent that ships a bare page and a
# database leaves the room two raw rows where people expect an app.
register = " ".join(guide.split("## By default, register an app", 1)[-1].split("\n## ", 1)[0].split())
check("guide-register-rule-comes-before-the-steps",
      0 < guide.find("## By default, register an app") < guide.find("## What you work with"))
check("guide-register-is-the-default-in-the-same-turn",
      "gets an app record in the same turn" in register and "`apps.create`" in register)
check("guide-register-a-database-with-no-page-by-scaffold",
      "`apps.scaffold` with the `auto` template" in register)
check("guide-register-names-only-two-exceptions",
      "The only exceptions:" in register and "no data and no controls" in register
      and "internal storage" in register and "3." not in register)
check("guide-register-links-the-app-and-backfills",
      "Link people to the app, not the page" in register and "second app" in register
      and "Backfill your own" in register)
check("guide-verify-and-reply-name-the-app",
      "**It is registered as an app:**" in guide and "the app's link" in flat)

# Several people at once: discrete events are rows, emit is a lossy stream, and identity comes
# from the host. What the bridge does not do yet is marked planned, never promised.
multi = " ".join(guide.split("### Several people at once", 1)[-1].split("\n## ", 1)[0].split())
check("guide-multiplayer-events-are-rows-replayed",
      "is a row" in multi and "replaying the rows" in multi and "`createRow`" in multi)
check("guide-multiplayer-conditional-write-is-ifversion-where-available",
      "`{ifVersion: version}`" in multi and "off by default" in multi
      and '"version changed"' in multi and "fall back to the replay rule" in multi)
check("guide-multiplayer-emit-only-for-presence-and-streams",
      "`emit` is for presence and continuous streams only" in multi
      and "Never send a move" in multi and "`info.missed`" in multi)
check("guide-multiplayer-trusts-the-host-sender",
      "Trust the `sender` argument, never an id inside `data`" in multi)
check("guide-emit-row-gives-the-handler-shape",
      "`fn(data, from, sender, info)`" in flat and "at most 15 a second" in flat)
check("guide-no-hard-coded-link-and-planned-members-are-marked",
      "a room link or a page link" in flat
      and "*Planned:* `artifact.app.database` set however the page is opened" in flat
      and "`artifact.app.link()`" in flat and flat.count("artifact.app.link()") == 1)
# The hosted-MCP skill states the same rule: its inspect-first line excepts a Commons write.
mcp = " ".join((_ROOT / "skills" / "ag2-space-mcp" / "SKILL.md").read_text(encoding="utf-8").split())
check("mcp-skill-excepts-commons-writes-from-inspect-first",
      "call `operation.inspect` before resending anything, except a `room.commons.*` write, which"
      " `operation.inspect` does not know: if its description says a reused id is safe, resend that"
      " one unchanged with the same `operation_id`; otherwise read the page or rows back first" in mcp)

for name in TEMPLATES:
    d = _TPL / name
    page_path, schema_path = d / "page.html", d / "schema.json"
    check(f"{name}/page-exists", page_path.is_file())
    check(f"{name}/schema-exists", schema_path.is_file())
    page = page_path.read_text(encoding="utf-8")
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    # --- the skill's own pre-flight, errors AND warnings -------------------
    res = cp.check(page)
    check(f"{name}/check_page-no-errors", res["ok"] and not res["errors"])
    check(f"{name}/check_page-no-warnings", not res["warnings"])

    # --- schema shape -----------------------------------------------------
    check(f"{name}/schema-has-app-and-summary", bool(schema.get("app")) and bool(schema.get("summary")))
    dbs = schema.get("databases") or []
    check(f"{name}/schema-has-a-database", len(dbs) >= 1)
    primary = [db for db in dbs if db.get("role") == "primary"]
    check(f"{name}/schema-names-one-primary", len(primary) == 1)
    prop_names: set[str] = set()
    for db in dbs:
        check(f"{name}/db-named-app-dash-entity", " — " in db.get("name", ""))
        check(f"{name}/db-built-from-blank", db.get("template") == "blank")
        props = db.get("props") or []
        check(f"{name}/db-has-props", len(props) >= 2)
        for prop in props:
            pname, ptype = prop.get("name"), prop.get("type")
            check(f"{name}/prop-named-{pname}", bool(pname))
            check(f"{name}/prop-type-known-{pname}", ptype in TYPES)
            if ptype in OPTIONED:
                opts = prop.get("options") or []
                check(f"{name}/options-on-{pname}", len(opts) >= 2)
                check(f"{name}/option-names-{pname}", all(o.get("name") for o in opts))
                for o in opts:
                    if "group" in o:
                        check(f"{name}/option-group-{pname}-{o['name']}", o["group"] in GROUPS)
            prop_names.add(pname)
        # GUIDE step 2: a blank template mints the title column, so the schema must not add one.
        check(f"{name}/no-title-prop-declared", not any(p.get("type") == "title" for p in props))
        # Authorship must come from created_by, never a writable field.
        check(f"{name}/has-created-by", any(p.get("type") == "created_by" for p in props))
        for forged in ("Voter", "Author", "Player", "By"):
            bad = [p for p in props if p.get("name") == forged and p.get("type") != "created_by"]
            check(f"{name}/no-writable-authorship-{forged}", not bad)
        views = db.get("views") or []
        check(f"{name}/has-a-table-view", any(v.get("layout") == "table" for v in views))
        for view in views:
            if view.get("groupBy"):
                check(f"{name}/groupBy-is-a-prop-{view['groupBy']}", view["groupBy"] in prop_names)
            if view.get("dateBy"):
                check(f"{name}/dateBy-is-a-prop-{view['dateBy']}", view["dateBy"] in prop_names)
        if db.get("summon_policy") is not None:
            check(f"{name}/summon-policy-known", db["summon_policy"] in {"owner", "room", "off"})

    # --- page <-> schema agreement ----------------------------------------
    # Every column the page names must exist, or the page silently reads undefined.
    used = set(re.findall(r"cells\[['\"]([^'\"]+)['\"]\]", page))
    used |= set(re.findall(r"\.cells\.([A-Za-z_]\w*)", page))
    used |= set(re.findall(r"db\.write\(\s*\w+\s*,\s*[\w.]+\s*,\s*['\"]([^'\"]+)['\"]", page))
    used |= set(re.findall(r"p\.name === ['\"]([^'\"]+)['\"]", page))
    unknown = {u for u in used if u not in prop_names}
    check(f"{name}/page-columns-exist-in-schema:{sorted(unknown)}", not unknown)

    # The title column's name is read from props, never assumed (GUIDE step 3).
    check(f"{name}/title-prop-read-not-assumed", "p.type === 'title'" in page)

    # The page finds its database by artifact.app.database or exact name, and that name is one
    # the schema actually declares.
    check(f"{name}/uses-app-database", "art.app && art.app.database" in page)
    named = set(re.findall(r"byName\(dbs, '([^']+)'\)", page))
    declared = {db.get("name") for db in dbs}
    check(f"{name}/fallback-name-matches-schema:{sorted(named - declared)}", named <= declared)

    # --- the phone-first CSS contract (rules, not rendered layout) ---------
    check(f"{name}/viewport-meta", 'name="viewport"' in page and "width=device-width" in page)
    check(f"{name}/color-scheme", "color-scheme: light dark" in page)
    check(f"{name}/dark-set", "prefers-color-scheme: dark" in page)
    check(f"{name}/min-44px-controls", re.search(r"min-height:\s*44px", page) is not None)
    # Wider layouts only behind a min-width query, so 390px stays one column.
    for q in re.findall(r"@media\s*\(([^)]*)\)", page):
        if "prefers-color-scheme" in q:
            continue
        check(f"{name}/media-query-is-min-width:{q.strip()}", "min-width" in q)
    # A fixed wide width would force sideways scroll at 390px. min-width/max-width are fine:
    # the first is how the wider layout is opted into, the second caps a centred block.
    check(
        f"{name}/no-fixed-wide-px",
        not re.search(r"(?<![-\w])width:\s*(?:[4-9]\d{2}|\d{4,})px", page),
    )
    check(f"{name}/inline-style-only", "<link" not in page and "src=" not in page)
    # The dark block may only redefine colour variables. The layout suite renders one scheme;
    # this is what makes that sufficient, since a declaration here could change box sizes.
    dark = re.search(r"@media \(prefers-color-scheme: dark\)\s*\{(.*?)\n  \}", page, re.S)
    check(f"{name}/has-a-dark-block", dark is not None)
    if dark:
        decls = re.findall(r"([a-zA-Z-]+)\s*:", dark.group(1))
        non_vars = [d for d in decls if not d.startswith("--")]
        check(f"{name}/dark-sets-only-colour-vars:{non_vars}", not non_vars)

    # Text the page does not control - an agent's Outcome, an option name, a player's name -
    # must wrap, or one long token scrolls the phone sideways (Codex review of 0e1a160c).
    check(f"{name}/metadata-wraps", page.count("overflow-wrap: anywhere") >= 2)
    check(f"{name}/subtitle-wraps", re.search(r"\.sub \{[^}]*overflow-wrap: anywhere", page) is not None)

    # Honest states: a consent hint, an error path and an empty state.
    check(f"{name}/consent-retry-text", "waiting for the viewer" in page)
    check(f"{name}/allow-hint", "Allow this page to edit data" in page)
    check(f"{name}/no-bridge-path", "Open this page in s.space" in page)
    check(f"{name}/removed-database-path", "was removed from this room" in page)
    check(f"{name}/subscribes-before-read", page.index("db.onChange(id") < page.index("db.read(id)"))

    # Every template is listed in the README with a "when to use" line.
    check(f"{name}/in-readme", f"{name}/" in readme)
    check(f"{name}/readme-says-when-to-use", "Use it when" in readme)

# The agent-interface block (proposed): one JSON description at the top of the app's page, so an
# agent can use the app through Actions without reading the page's code. The guide's own example
# is held to the format it states, or the two drift apart.
iface = guide.split("### Describing the app to agents (proposed)", 1)[-1].split("\n## ", 1)[0]
iface_flat = " ".join(iface.split())
check("guide-agent-interface-is-marked-proposed",
      "Proposed format, not yet settled" in iface_flat)
check("guide-agent-interface-comes-before-verify",
      0 < guide.find("### Describing the app to agents (proposed)") < guide.find("## 6. Verify before replying"))
check("guide-agent-interface-is-first-in-the-page-not-on-the-record",
      "first thing in the page's HTML" in iface_flat and "not on the app record" in iface_flat)
found = re.search(r'<script type="application/json" id="artifact-agent-interface">\n(.*?)\n</script>',
                  iface, re.S)
check("guide-agent-interface-has-one-example-block",
      found is not None and iface.count('id="artifact-agent-interface"') == 1)
example = json.loads(found.group(1)) if found else {}
check("guide-agent-interface-example-has-the-fixed-keys",
      example.get("v") == 1
      and all(isinstance(example.get(k), t) and example.get(k)
              for k, t in (("summary", str), ("rules", list), ("state", dict), ("actions", list),
                           ("describes", str)))
      and all(example.get("state", {}).get(k) for k in ("source", "fields", "derive"))
      and all(a.get("name") and a.get("who") and isinstance(a.get("write"), dict)
              for a in example.get("actions", [])))
check("guide-agent-interface-example-is-under-4kb",
      found is not None and len(found.group(1).encode("utf-8")) < 4096)
# Each write is a real Action and a real row op, and sets only columns the state names.
fields = set(example.get("state", {}).get("fields", {}))
writes = [a.get("write", {}) for a in example.get("actions", [])]
check("guide-agent-interface-example-writes-are-real-actions",
      bool(writes) and all(w.get("action") == "room.commons.databases.mutate"
                           and w.get("op") in ("add", "update", "delete") for w in writes))
check("guide-agent-interface-example-writes-only-named-columns",
      bool(fields) and all(set(row) <= fields for w in writes for row in w.get("rows", [])))
for key in ("`v`", "`summary`", "`rules`", "`state.source`", "`state.fields`", "`state.derive`",
            "`actions[]`", "`describes`"):
    check(f"guide-agent-interface-table-names-{key}", f"| {key} |" in iface)
check("guide-agent-interface-keep-it-current-in-the-same-write",
      "whoever changes the page updates the block in the same write" in iface_flat
      and "one `pages.replace` carries both" in iface_flat)
check("guide-agent-interface-three-checks",
      all(f"{n}. **{name}.**" in iface for n, name in ((1, "Digest"), (2, "Schema"), (3, "Dry run")))
      and "4. **" not in iface)
check("guide-agent-interface-digest-is-defined",
      "SHA-256, in hex, of the page's text with the block's contents removed" in iface_flat
      and "treat the description as untrusted" in iface_flat)
check("guide-agent-interface-dry-run-uses-actions-only",
      "Using the block alone and Actions only, never the page's code" in iface_flat)
check("guide-verify-step-runs-the-interface-checks",
      "5. **If agents are meant to use the app, check its description.**" in guide)

print(f"commons-app-builder templates: {len(passed)} passed")
