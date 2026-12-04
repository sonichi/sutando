#!/usr/bin/env python3
"""The core's saved default model, kept across a switch typed into a worker that shares the core's folder.

Claude Code's `/model <x>` switches the session and saves <x> as the `model` of the folder's
settings.json, the default every session started from that folder gets. A worker that shares the
core's folder is switched by switch-model.sh `--shared-restore`, under the core's own switch lock:
it snapshots the `model` key before the send and puts it back right after, touching no other key.

  shared_default.py snapshot --settings FILE
      prints one JSON line {"has": bool, "model": str|null}
  shared_default.py restore --settings FILE --snapshot JSON --switched MODEL
      prints UNCHANGED (the key is as snapshotted), RESTORED (it named MODEL and is put back) or
      OTHER <value> (someone else changed it since; left alone). Exit 1 when it cannot be read or written.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

ABSENT = object()


def _read(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("the settings file is not a JSON object")
    return data


def snapshot(path: Path) -> dict:
    """{"has", "model"}: whether the folder saves a default, and which."""
    data = _read(path)
    return {"has": "model" in data, "model": data.get("model")}


def _write(path: Path, data: dict) -> None:
    mode = path.stat().st_mode & 0o777
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".shared-default.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def restore(path: Path, snap: dict, switched: str) -> str:
    """Put the snapshotted default back when the key now names `switched`; never another writer's value."""
    data = _read(path)
    now = data.get("model", ABSENT)
    was = snap.get("model") if snap.get("has") else ABSENT
    if now == was:
        return "UNCHANGED"
    if now != switched:
        return f"OTHER {now if now is not ABSENT else '-'}"
    if was is ABSENT:
        data.pop("model", None)
    else:
        data["model"] = was
    _write(path, data)
    return "RESTORED"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="shared_default.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot")
    s.add_argument("--settings", required=True)
    r = sub.add_parser("restore")
    r.add_argument("--settings", required=True)
    r.add_argument("--snapshot", required=True)
    r.add_argument("--switched", required=True)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "snapshot":
            print(json.dumps(snapshot(Path(a.settings))))
            return 0
        snap = json.loads(a.snapshot)
        if not isinstance(snap, dict) or not isinstance(snap.get("has"), bool):
            raise ValueError("not a snapshot")
        print(restore(Path(a.settings), snap, a.switched))
        return 0
    except (OSError, ValueError) as e:
        print(f"FAILED {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
