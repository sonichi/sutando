#!/usr/bin/env python3
"""Render text to an mp3 with the local Kokoro-82M model; print the output path.

Runs under any python3 (stdlib only). The model itself runs in a dedicated venv under the
workspace (`<workspace>/venvs/tts` unless LOCAL_TTS_VENV names another), created on first use,
so the engine tree never holds it and an app update does not delete it.

Usage: local_tts.py [--voice V] [--out PATH] [--model ID] [--speed X] [--lang L] -- "text"
Config (CLI > env > manifest.json `config`): LOCAL_TTS_MODEL, LOCAL_TTS_VOICE, LOCAL_TTS_LANG,
LOCAL_TTS_SPEED, LOCAL_TTS_VENV.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
REPO = SKILL.parents[1]
MANIFEST = SKILL / "manifest.json"
RENDERER = SKILL / "scripts" / "kokoro_render.py"
sys.path.insert(0, str(REPO / "src"))

from skill_config import config_value  # noqa: E402

REQUIREMENTS = [
    "mlx-audio==0.6.9",
    "misaki[en]==0.9.4",
    "en_core_web_sm @ https://github.com/explosion/spacy-models/releases/download/"
    "en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl",
]
READY_MARKER = ".sutando-local-tts.json"
VENV_PYTHONS = ("python3.12", "python3.13", "python3.11", "python3.10")


class LocalTTSError(RuntimeError):
    pass


def cfg(key: str, cli=None) -> str:
    return config_value(key, MANIFEST, cli=cli)


def workspace_dir() -> Path:
    from sutando_config import resolve_workspace
    return resolve_workspace(REPO)


def venv_dir() -> Path:
    explicit = cfg("LOCAL_TTS_VENV")
    return Path(explicit).expanduser() if explicit else workspace_dir() / "venvs" / "tts"


def venv_python(venv: Path) -> Path:
    return venv / "bin" / "python"


def venv_ready(venv: Path) -> bool:
    try:
        marker = json.loads((venv / READY_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return marker.get("requirements") == REQUIREMENTS and venv_python(venv).exists()


def supported_platform() -> bool:
    return sys.platform == "darwin" and platform.machine() == "arm64"


def _run(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, stdout=sys.stderr, stderr=sys.stderr)
    if proc.returncode != 0:
        raise LocalTTSError(f"install step failed (exit {proc.returncode}): {' '.join(cmd[:4])} ...")


def install_venv(venv: Path) -> None:
    """Create the venv and install the pinned packages, then write the ready marker."""
    if not supported_platform():
        raise LocalTTSError(
            "local-tts needs an Apple Silicon Mac (mlx-audio); on this host choose a cloud "
            "provider explicitly, e.g. skills/openai-tts or skills/gemini-tts")
    venv.parent.mkdir(parents=True, exist_ok=True)
    print(f"[local-tts] first run: installing Kokoro runtime into {venv} (a few minutes)",
          file=sys.stderr)
    uv = shutil.which("uv")
    if uv:
        _run([uv, "venv", "-q", "--allow-existing", "-p", "3.12", str(venv)])
        _run([uv, "pip", "install", "-q", "--python", str(venv_python(venv)), *REQUIREMENTS])
    else:
        own = sys.executable if (3, 10) <= sys.version_info[:2] <= (3, 13) else None
        base = own or next((p for p in map(shutil.which, VENV_PYTHONS) if p), None)
        if not base:
            raise LocalTTSError("no python 3.10-3.13 found to build the TTS venv; install uv "
                                "or one of " + ", ".join(VENV_PYTHONS))
        _run([base, "-m", "venv", str(venv)])
        _run([str(venv_python(venv)), "-m", "pip", "install", "-q", *REQUIREMENTS])
    (venv / READY_MARKER).write_text(json.dumps({"requirements": REQUIREMENTS}), encoding="utf-8")


@contextlib.contextmanager
def install_lock(venv: Path):
    import fcntl
    venv.parent.mkdir(parents=True, exist_ok=True)
    with open(str(venv) + ".lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def ensure_venv(venv: Path) -> Path:
    if not venv_ready(venv):
        with install_lock(venv):
            if not venv_ready(venv):
                install_venv(venv)
    return venv_python(venv)


def render_wav(python: Path, text: str, wav: Path, *, model: str, voice: str, lang: str,
               speed: str) -> None:
    cmd = [str(python), "-I", str(RENDERER), "--model", model, "--voice", voice,
           "--lang", lang, "--speed", speed, "--wav", str(wav)]
    proc = subprocess.run(cmd, input=text, text=True, stdout=sys.stderr, stderr=sys.stderr)
    if proc.returncode != 0 or not wav.exists() or wav.stat().st_size == 0:
        raise LocalTTSError(f"Kokoro render failed (exit {proc.returncode})")


def find_ffmpeg() -> str | None:
    found = shutil.which("ffmpeg")
    if found:
        return found
    user_bin = Path.home() / ".local" / "bin" / "ffmpeg"
    return str(user_bin) if os.access(user_bin, os.X_OK) else None


def encode(wav: Path, out: Path) -> Path:
    """Write `out` from `wav`; returns the path actually written."""
    if out.suffix.lower() == ".wav":
        shutil.move(str(wav), out)
        return out
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        fallback = out.with_suffix(".wav")
        shutil.move(str(wav), fallback)
        print(f"WARN: ffmpeg missing; wrote WAV to {fallback} instead of {out.suffix}",
              file=sys.stderr)
        return fallback
    proc = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(wav),
                           "-codec:a", "libmp3lame", "-q:a", "4", str(out)])
    if proc.returncode != 0 or not out.exists():
        raise LocalTTSError(f"ffmpeg encode failed (exit {proc.returncode})")
    return out


def default_out() -> Path:
    return workspace_dir() / "results" / f"local-tts-{int(time.time())}.mp3"


def parse(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Local Kokoro-82M text-to-speech")
    p.add_argument("--voice")
    p.add_argument("--out")
    p.add_argument("--model")
    p.add_argument("--lang")
    p.add_argument("--speed")
    p.add_argument("text", nargs="*")
    return p.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse(argv)
    text = " ".join(args.text).strip()
    if not text:
        print('Usage: synthesize.sh [--voice <name>] [--out <path>] [--model <id>] -- "text"',
              file=sys.stderr)
        return 2
    out = Path(args.out).expanduser() if args.out else default_out()
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        python = ensure_venv(venv_dir())
        with tempfile.TemporaryDirectory(prefix="local-tts-") as tmp:
            wav = Path(tmp) / "speech.wav"
            render_wav(python, text, wav, model=cfg("LOCAL_TTS_MODEL", args.model),
                       voice=cfg("LOCAL_TTS_VOICE", args.voice),
                       lang=cfg("LOCAL_TTS_LANG", args.lang),
                       speed=cfg("LOCAL_TTS_SPEED", args.speed) or "1.0")
            written = encode(wav, out)
    except LocalTTSError as e:
        print(f"local-tts: {e}", file=sys.stderr)
        return 1
    print(written)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
