"""The model a connector runs on, as the app's settings page reads and sets it: the same
`state/model.json` the model card keeps (antigravity_connector, model_switch), so a pick made on the
page is a pick made on the card. Only the owner's own machine runs this (the `model` verb of an
adapter's CLI); the card's rules about who may pick are the DM's, not this file's.

    {"current": id | null, "available": [{"id", "name"}], "pending": id | null, "refused": id | null}

`current` is what the connector last saw its runtime run on (it alone writes it: from the runtime's
own report, or once a turn ran on a pick), never the page's pick. `pending` is a pick no turn has
applied yet: the connector runs every next turn on it, whoever sent it, then settles it (`current` on a
switch; dropped, and named in `refused`, when the runtime would not take it). A page pick names no
room (`asked_in` is ''), so its outcome is not posted as a card in any DM: the page reads it here.
`expected` is there only while no turn has shown a model in use: the one a turn with no pick should run on.
`picked` is there only while the last turn ran on another model than the owner's pick: that pick, asked for next.
`unavailable` is there only while the owner's last pick cannot be used: that pick, kept for when it can.
"""
from __future__ import annotations

import json
import os

from .model_switch import FILE


def _read(state_dir, trusted=None) -> dict:
    """The state; without the list and the pick when the adapter's `trusted` says its connector ignores them."""
    state = _load(state_dir)
    if trusted is None or trusted(state):
        return state
    return {k: v for k, v in state.items() if k not in ("available", "wanted", "told", "confirmed", "stay")}


def _load(state_dir) -> dict:
    try:
        with open(os.path.join(str(state_dir), FILE), encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _offered(state: dict, allowed=None) -> list:
    """What may be picked: what the runtime last listed (within `allowed`, when the connector has an
    allowlist); before it has listed any, the allowlist itself, each id named as itself."""
    listed = [{"id": str(m["id"]), "name": str(m.get("name") or m["id"])}
              for m in state.get("available") or [] if isinstance(m, dict) and m.get("id")
              and (allowed is None or m["id"] in allowed)]
    return listed or [{"id": str(m), "name": str(m)} for m in allowed or () if m]


def pending(state: dict) -> str:
    wanted = str(state.get("wanted") or "")
    return wanted if wanted and state.get("told") != wanted else ""


def status(state_dir, allowed=None, trusted=None, in_force=None) -> dict:
    """`in_force`, from an adapter whose last pick outlives a later one that failed: the model the next turn asks for."""
    state = _read(state_dir, trusted)
    current, told = str(state.get("current") or ""), str(state.get("told") or "")
    refused = told if told and told != current and not state.get("wanted") else ""
    gone, expected = _unavailable(state_dir), str(state.get("expected") or "")
    picked = str(state.get("wanted") or state.get("confirmed") or "") if in_force and not gone else ""
    return {"current": current or None, "available": _offered(state, allowed), "pending": pending(state) or None,
            "refused": refused or None, **({"unavailable": gone} if gone else {}),
            **({"expected": expected} if expected else {}),
            **({"picked": picked} if picked not in ("", current, pending(state)) else {})}


def _unavailable(state_dir) -> str:
    state = _load(state_dir)
    gone = state.get("gone")
    kept = str(gone.get("id") or "") if isinstance(gone, dict) else ""
    return kept if kept and kept in (state.get("wanted"), state.get("confirmed")) else ""


def pick(state_dir, model_id: str, allowed=None, trusted=None, in_force=None) -> "tuple[dict, str]":
    """(status, '') once `model_id` is the pick the next turn runs on, else (status, why not). Picking the
    model in use, or the one already pending, changes nothing: as on the card."""
    state = _read(state_dir, trusted)
    model_id = (model_id or "").strip()
    if model_id not in [m["id"] for m in _offered(state, allowed)]:
        return status(state_dir, allowed, trusted, in_force), "%r is not one of this agent's models" % model_id
    if model_id != (in_force(state) if in_force else str(state.get("wanted") or state.get("current") or "")):
        state.update(wanted=model_id, asked_in="", told="", checked="")
        path = os.path.join(str(state_dir), FILE)
        os.makedirs(str(state_dir), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(state, f, sort_keys=True)
        os.replace(path + ".tmp", path)
    return status(state_dir, allowed, trusted, in_force), ""


def command(state_dir, model_id: "str | None", allowed=None, out=print, trusted=None, in_force=None) -> int:
    """The adapter CLI's `model [--set <id>]`: one JSON line, exit 0, or 1 with `error` when refused."""
    if not model_id:
        out(json.dumps(status(state_dir, allowed, trusted, in_force)))
        return 0
    shown, problem = pick(state_dir, model_id, allowed, trusted, in_force)
    out(json.dumps(dict(shown, **({"error": problem} if problem else {}))))
    return 1 if problem else 0
