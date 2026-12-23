"""The portable SKILL.md package accepted from a room. No hooks or execution on install."""
from __future__ import annotations

import base64
import hashlib
import os
import re
import shutil
import stat
import sys
import unicodedata
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
import skill_install  # noqa: E402

from file_lock import locked_file  # noqa: E402
from skill_roots import skill_roots  # noqa: E402

MAX_FILE, MAX_TOTAL = 1 << 20, 5 << 20
CHUNK_BYTES = 48 * 1024
EXTENSIONS = {".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".csv", ".py", ".sh",
              ".js", ".mjs", ".ts", ".html", ".css"}
SOURCE = "room.skills.install"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def slug(name):
    require(isinstance(name, str) and len(name) <= 64 and re.fullmatch("[a-z0-9]+(-[a-z0-9]+)*", name),
            "expected a skill name of lowercase words joined by hyphens")
    return name


def version(value):
    require(isinstance(value, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}", value),
            "expected MAJOR.MINOR.PATCH")
    return tuple(map(int, value.split(".")))


def _safe(path):
    require(isinstance(path, str) and 0 < len(path) <= 200 and unicodedata.normalize("NFC", path) == path
            and not any(unicodedata.category(c) in {"Cc", "Cf", "Zl", "Zp"} for c in path)
            and "\\" not in path and ":" not in path, "unsafe package path")
    parts = path.split("/")
    require(len(parts) <= 8 and all(p and not p.startswith(".") and not p.endswith((".", " "))
            and not re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", p) for p in parts),
            "unsafe package path component")
    require(Path(path).suffix.lower() in EXTENSIONS, "unsupported file type")
    # A second skill or a manifest can register capabilities the card did not describe.
    require(path.casefold() not in {"manifest.json", "agents/openai.yaml", "agents/openai.yml"}
            and (parts[-1].casefold() != "skill.md" or path == "SKILL.md"), "only portable skills are supported")


def _validate(files):
    require(isinstance(files, list) and 1 <= len(files) <= 100, "expected 1–100 files")
    paths, folders, total = set(), set(), 0
    for item in files:
        path, size, sha = item["path"], item["size"], item["sha256"]
        _safe(path)
        name = path.casefold()
        require(name not in paths and type(size) is int and 0 <= size <= MAX_FILE
                and isinstance(sha, str) and re.fullmatch("[0-9a-f]{64}", sha), "invalid file manifest")
        paths.add(name)
        folders.update(str(p) for p in Path(name).parents)
        total += size
    require(total <= MAX_TOTAL and "skill.md" in paths and paths.isdisjoint(folders), "invalid skill package")
    return total


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def digest(files):
    ordered = sorted(files, key=lambda f: f["path"].encode())
    return "sha256:" + _sha(b"".join(
        f"{f['sha256']}  {f['size']}  {f['path']}\n".encode() for f in ordered))


def _check_skill(name, data):
    text = data.decode("utf-8-sig")
    match = re.match(r"---[ \t]*\r?\n(.*?)^---[ \t]*\r?$", text, re.MULTILINE | re.DOTALL)
    require(match and len(match[1].encode()) <= 65536, "missing or oversized SKILL.md header")
    header = match[1]
    names = re.findall(r"^name:[ \t]*(.*?)[ \t]*\r?$", header, re.MULTILINE)
    require(len(names) == 1 and names[0] in {name, f"'{name}'", f'"{name}"'}
            and re.search(r"^description:[ \t]*\S", header, re.MULTILINE),
            "SKILL.md must declare the matching name and a description")


def _read(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= MAX_FILE,
                "expected a regular file up to 1 MiB without links")
        data = stream.read(MAX_FILE + 1)
    require(len(data) <= MAX_FILE and b"\0" not in data, "unsupported file contents")
    data.decode("utf-8")
    return data


def snapshot(folder, name, *, installed=False):
    require(folder.is_dir() and not folder.is_symlink(), "expected a real skill directory")
    files, contents = [], {}

    def visit(directory):
        for path in directory.iterdir():
            rel = path.relative_to(folder).as_posix()
            require(not path.is_symlink(), "links in a skill directory are not supported")
            if installed and rel == skill_install.PROVENANCE_FILE:
                continue
            if not installed and path.name in {"__pycache__", ".DS_Store", ".git", "node_modules"}:
                continue
            if path.is_dir():
                require(len(path.relative_to(folder).parts) < 8 and not path.name.startswith("."),
                        "unsupported skill directory")
                visit(path)
                continue
            _safe(rel)
            require(len(files) < 100, "at most 100 files")
            data = _read(path)
            files.append({"path": rel, "sha256": _sha(data), "size": len(data)})
            require(sum(f["size"] for f in files) <= MAX_TOTAL, "package exceeds 5 MiB")
            contents[rel] = data

    visit(folder)
    _validate(files)
    _check_skill(slug(name), contents["SKILL.md"])
    return digest(files), contents


def _download(pin, item, fetch):
    data = bytearray()
    # Even an empty file has one response at offset zero.
    for offset in range(0, max(1, item["size"]), CHUNK_BYTES):
        chunk = fetch({"skill": pin["key"], "version": pin["version"], "digest": pin["digest"],
                       "path": item["path"], "offset": offset})
        expected = {**pin, **item, "offset": offset}
        require(all(chunk.get(k) == v and type(chunk[k]) is type(v) for k, v in expected.items()),
                "file response does not match the approved manifest")
        require(isinstance(chunk["data_b64"], str) and len(chunk["data_b64"]) <= 65536,
                "invalid file chunk")
        data.extend(base64.b64decode(chunk["data_b64"], validate=True))
        nxt = chunk["next_offset"]
        require(len(data) <= item["size"] and (len(data) > offset or item["size"] == 0),
                "file response exceeds its size or made no progress")
        if nxt is None:
            break
        require(type(nxt) is int and nxt == offset + CHUNK_BYTES == len(data) < item["size"], "invalid file offset")
    require(len(data) == item["size"] and _sha(data) == item["sha256"], "file size or hash mismatch")
    return bytes(data)


def checked_pin(target, identity):
    skill_install.refuse_symlink(target)
    if not target.exists():
        return None
    path = target / skill_install.PROVENANCE_FILE
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= MAX_FILE, "refusing to replace an existing skill")
    pin = skill_install.read_provenance(target)
    require(all(pin.get(k) == v for k, v in identity.items()), "another source owns this skill")
    actual, _ = snapshot(target, identity["skill_id"].rsplit("/", 1)[1], installed=True)
    require(actual == pin["digest"], "local edits detected, leaving the skill untouched")
    require(skill_install.local_version(target) == pin["version"], "runtime did not find the installed version")
    return pin


def activate(root, identity, receipt, fetch, check_current):
    name = slug(identity["skill_id"].rsplit("/", 1)[1])
    pin = {k: receipt[k] for k in ("key", "skill_id", "version", "digest")}
    files = receipt["files"]
    require(receipt["authorized"] in ("owner_approval", "owner_request")
            and _validate(files) == receipt["size"] and digest(files) == pin["digest"],
            "invalid approval or package digest")
    metadata = {"schema_version": 1, **identity, **pin, "needs": receipt["needs"]}
    target = root / name
    for other in [*skill_roots(), root / ".system"]:
        require(other.resolve() == root.resolve() or not (other / name / "SKILL.md").is_file(),
                "the skill name is already in use")
    lock = root / f".{name}.lock"
    require(not lock.is_symlink(), "unsafe lock path")
    with locked_file(lock, create_mode=0o600):
        backup = root / f".{name}.previous"
        previous = checked_pin(backup, identity)
        if previous:
            skill_install.refuse_symlink(target)
            if target.exists():
                # The swap may have finished just before a crash. Only retire the
                # older copy after rechecking both directories across the hub read.
                require(checked_pin(target, identity) == metadata
                        and version(previous["version"]) < version(pin["version"]),
                        "unresolved previous installation")
                check_current()
                require(checked_pin(target, identity) == metadata
                        and checked_pin(backup, identity) == previous,
                        "installation changed during recovery")
                shutil.rmtree(backup)
                return False
            os.replace(backup, target)
        old = checked_pin(target, identity)
        if old:
            require(version(pin["version"]) >= version(old["version"]), "refusing a downgrade")
            if old["version"] == pin["version"]:
                require(old["digest"] == pin["digest"], "same version has a different digest")
                check_current()
                return False
        contents = {f["path"]: _download(pin, f, fetch) for f in files}
        _check_skill(name, contents["SKILL.md"])
        check_current()

        def populate(temp):
            for rel, data in contents.items():
                path = temp / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as stream:
                    stream.write(data)
            require(snapshot(temp, name)[0] == pin["digest"], "staged skill failed verification")
            require(checked_pin(target, identity) == old, "installation changed during download")

        def verify(installed):
            require(checked_pin(installed, identity) == metadata, "installed skill failed verification")

        skill_install.atomic_install(name, root, populate, metadata, verify=verify)
        return True
