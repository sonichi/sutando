#!/usr/bin/env python3
"""The core's saved default model, kept across a switch typed into a worker that shares the core's folder.

Claude Code's `/model <x>` switches the session and saves <x> as the `model` of the folder's
settings.json, the default every session started from that folder gets. A worker that shares the
core's folder is switched by switch-model.sh `--shared-restore`, under the core's own switch lock:
it snapshots the `model` key before the send and puts it back right after, touching no other key.
Claude Code does not take that lock: the file is compared again just before the rename and the edit is
redone on fresh content when it changed, so only a write landing in that last instant can still be lost.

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


RETRIES = 5


class Raced(OSError):
    """Another writer kept changing the file while the default was being put back."""


def _read_bytes(path: Path) -> bytes:
    return path.read_bytes()


def _parse(raw: bytes) -> dict:
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("the settings file is not a JSON object")
    return data


def _read(path: Path) -> dict:
    return _parse(_read_bytes(path))


def snapshot(path: Path) -> dict:
    """{"has", "model"}: whether the folder saves a default, and which."""
    data = _read(path)
    return {"has": "model" in data, "model": data.get("model")}


def _stage(path: Path, data: dict) -> str:
    mode = path.stat().st_mode & 0o777
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".shared-default.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.chmod(tmp, mode)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return tmp


def restore(path: Path, snap: dict, switched: str) -> str:
    """Put the snapshotted default back when the key now names `switched`; never another writer's value.
    Only `model` changes. The file is read again right before the rename; if anything changed since the
    read, the edit is redone on the fresh content, so a concurrent edit to another key is kept."""
    was = snap.get("model") if snap.get("has") else ABSENT
    for _ in range(RETRIES):
        raw = _read_bytes(path)
        data = _parse(raw)
        now = data.get("model", ABSENT)
        if now == was:
            return "UNCHANGED"
        if now != switched:
            return f"OTHER {now if now is not ABSENT else '-'}"
        if was is ABSENT:
            data.pop("model", None)
        else:
            data["model"] = was
        tmp = _stage(path, data)
        try:
            if _read_bytes(path) != raw:
                continue        # another writer got in: redo from what it wrote
            os.replace(tmp, path)
            return "RESTORED"
        finally:
            Path(tmp).unlink(missing_ok=True)
    raise Raced(f"the file kept changing; tried {RETRIES} times")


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
