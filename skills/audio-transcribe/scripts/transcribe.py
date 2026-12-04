#!/usr/bin/env python3
"""Transcribe an audio file: a local Whisper model by default, Gemini only when configured.

Usage:
    python3 transcribe.py <audio_file_path>
    python3 transcribe.py --setup      # install the local engine and download its model now

Exits 0 and prints the transcript to stdout on success.
Exits 1 (no stdout) on any failure, with the reason on stderr.
Fail-open by design: callers must treat a non-zero exit as "no transcript available"
and fall back to passing the file path through unchanged.

Config (CLI > env > manifest.json `config`, skills/MANIFEST.md):
    AUDIO_TRANSCRIBE_BACKEND          local (default) | gemini
    AUDIO_TRANSCRIBE_GEMINI_FALLBACK  on to try Gemini when local fails (default off)
    AUDIO_TRANSCRIBE_MLX_MODEL        Hugging Face repo used on Apple Silicon
    AUDIO_TRANSCRIBE_FASTER_WHISPER_MODEL  model name used elsewhere

The local engine lives in a venv under the workspace (<workspace>/venvs/stt), installed on
first use in the background; the voice note that triggers the install gets no transcript.
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import platform
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Optional

# Canonical workspace resolution. workspace_default lives in <repo>/src; this
# script is at <repo>/skills/audio-transcribe/scripts/, so parents[3] is <repo>.
# (parents[3] is used instead of a .parent.parent chain so the workspace lint
# does not conflate this import bootstrap with workspace-path resolution.)
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
import skill_config  # noqa: E402
from workspace_default import resolve_workspace  # noqa: E402

SCRIPT_DIR = Path(__file__).resolve().parent
MANIFEST = SCRIPT_DIR.parent / "manifest.json"
WORKER = SCRIPT_DIR / "local_whisper.py"
ENGINE_PACKAGES = {"mlx": ["mlx-whisper", "av"], "faster-whisper": ["faster-whisper"]}
DEFAULT_MODELS = {"mlx": "mlx-community/whisper-large-v3-turbo", "faster-whisper": "small"}
READY_MARKER = ".sutando-stt-ready"
# Under the bridges' 25 s subprocess cap, so this process reports the failure itself.
LOCAL_TIMEOUT_S = 20
SETUP_LOCK_STALE_S = 3600
SETUP_RETRY_BACKOFF_S = 3600


class LocalUnavailable(Exception):
    """Local transcription could not produce a transcript; the message says why."""


_AUDIO_MIME: dict[str, str] = {
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".wav": "audio/wav",
    ".webm": "audio/webm",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
}


def _claude_config() -> Path:
    """CCD-resolved config dir (PR #1525 pattern) — never hardcode ~/.claude."""
    # Mirrors util_paths.claude_home_path resolution ($CLAUDE_CONFIG_DIR ->
    # $CLAUDE_HOME -> ~/.claude); standalone skill script, can't import src/.
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.environ.get("CLAUDE_HOME")
    return Path(base) if base else Path.home() / ".claude"

def _api_key() -> str:
    """Resolve GEMINI_API_KEY from env, then workspace .env, then bridge .envs."""
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = os.environ.get(var, "").strip()
        if val:
            return val
    # Walk candidate .env files: workspace root, then common bridge credential dirs.
    candidates = [
        resolve_workspace() / ".env",
        _claude_config() / "channels" / "slack" / ".env",
        _claude_config() / "channels" / "discord" / ".env",
        _claude_config() / "channels" / "telegram" / ".env",
    ]
    for env_path in candidates:
        try:
            for line in env_path.read_text().splitlines():
                if line.startswith(("GEMINI_API_KEY=", "GOOGLE_API_KEY=")):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            continue
    return ""


def transcribe_gemini(file_path: str, mime: str) -> str | None:
    """Gemini transcript or None on any failure. Reached only when configured."""
    key = _api_key()
    if not key:
        print(f"[audio-transcribe] no GEMINI_API_KEY found; skipping {file_path}", file=sys.stderr)
        return None

    try:
        audio_b64 = base64.b64encode(Path(file_path).read_bytes()).decode()
    except OSError as e:
        print(f"[audio-transcribe] cannot read {file_path}: {e}", file=sys.stderr)
        return None

    body = {
        "contents": [{"parts": [
            {"text": "Transcribe this voice note verbatim. "
                     "Output only the transcription text, with no preamble or commentary."},
            {"inline_data": {"mime_type": mime, "data": audio_b64}},
        ]}]
    }
    # gemini-2.5-flash was retired for generateContent on current keys (returns
    # HTTP 404), which silently broke voice-note transcription. gemini-3.1-flash-lite
    # is the current cheap multimodal model (verified working 2026-07-10).
    url = (  # pragma: no cover — network-call region; unit test skips before here (no live key)
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-3.1-flash-lite:generateContent?key={key}"
    )
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        # 20s cap: a short voice note transcribes in ~2-5s; 20s is ample while
        # bounding worst-case latency. On timeout we return None so the caller
        # falls back to the plain file-path attachment.
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read())
        text = payload["candidates"][0]["content"]["parts"][0]["text"].strip()
        return text or None
    except Exception as e:
        print(f"[audio-transcribe] API error for {Path(file_path).name}: {e}", file=sys.stderr)
        return None


def _cfg(key: str) -> str:
    return skill_config.config_value(key, MANIFEST)


def local_engine() -> str:
    """mlx-whisper on Apple Silicon macOS, faster-whisper everywhere else."""
    if sys.platform == "darwin" and platform.machine() == "arm64":
        return "mlx"
    return "faster-whisper"


def local_model(engine: str) -> str:
    key = "AUDIO_TRANSCRIBE_MLX_MODEL" if engine == "mlx" else "AUDIO_TRANSCRIBE_FASTER_WHISPER_MODEL"
    return _cfg(key) or DEFAULT_MODELS[engine]


def stt_venv() -> Path:
    """The local engine's venv: durable workspace, never the engine tree (replaced on update)."""
    return resolve_workspace() / "venvs" / "stt"


def _venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _ready_tag(engine: str, model: str) -> str:
    return f"{engine} {model}"


def local_ready(engine: str, model: str, venv: Optional[Path] = None) -> bool:
    venv = venv or stt_venv()
    try:
        tag = (venv / READY_MARKER).read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return tag == _ready_tag(engine, model) and _venv_python(venv).exists()


def _setup_lock(venv: Path) -> Path:
    return venv.parent / "stt-setup.lock"


def _setup_failed_stamp(venv: Path) -> Path:
    return venv.parent / "stt-setup.failed"


def _pid_alive(pid: int) -> Optional[bool]:
    """Whether `pid` runs; None where that cannot be checked safely (on Windows os.kill terminates)."""
    if pid <= 0 or sys.platform == "win32":
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _lock_is_stale(lock: Path) -> bool:
    """A lock whose installer is gone; by age only where its process cannot be checked.

    A lock naming a process that is still running is never stale, however old it is."""
    try:
        age = time.time() - lock.stat().st_mtime
        text = lock.read_text().strip()
    except OSError:
        return False
    alive = _pid_alive(int(text) if text.isdigit() else 0)
    if alive is not None:
        return not alive
    return age > SETUP_LOCK_STALE_S


def _clear_stale_lock(lock: Path) -> None:
    try:
        before = lock.read_text()
    except OSError:
        return
    if not _lock_is_stale(lock):
        return
    aside = lock.with_name(f"{lock.name}.stale-{os.getpid()}")
    with contextlib.suppress(OSError):
        os.rename(lock, aside)
        if aside.read_text() != before:
            # A live installer took the lock between the check and the move: put its lock back.
            with contextlib.suppress(OSError):
                os.link(aside, lock)
        aside.unlink()


def _take_setup_lock(lock: Path) -> bool:
    """True when this process now owns the setup lock; a stale lock is cleared first."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    _clear_stale_lock(lock)
    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    os.write(fd, str(os.getpid()).encode())
    os.close(fd)
    return True


def setup_local(engine: str, model: str, venv: Optional[Path] = None) -> bool:
    """Create the venv, install the engine, download the model, then mark it ready."""
    venv = venv or stt_venv()
    lock = _setup_lock(venv)
    if not _take_setup_lock(lock):
        print(f"[audio-transcribe] setup already running ({lock})", file=sys.stderr)
        return False
    try:
        py = _venv_python(venv)
        steps = []
        if not py.exists():
            steps.append([sys.executable, "-m", "venv", str(venv)])
        steps.append([str(py), "-m", "pip", "install", "--disable-pip-version-check", "-q",
                      *ENGINE_PACKAGES[engine]])
        steps.append([str(py), str(WORKER), "warm", engine, model])
        for argv in steps:
            print(f"[audio-transcribe] setup: {' '.join(argv[-3:])}", file=sys.stderr, flush=True)
            if subprocess.run(argv).returncode != 0:
                print(f"[audio-transcribe] setup failed at: {' '.join(argv)}", file=sys.stderr)
                _setup_failed_stamp(venv).write_text(f"{int(time.time())}\n", encoding="utf-8")
                return False
        (venv / READY_MARKER).write_text(_ready_tag(engine, model) + "\n", encoding="utf-8")
        _setup_failed_stamp(venv).unlink(missing_ok=True)
        return True
    finally:
        with contextlib.suppress(OSError):
            lock.unlink()


def _start_background_setup(venv: Path) -> str:
    """Detach `--setup` so the install outlives the bridge's short subprocess cap.

    Returns "running" (a live install holds the lock), "backoff" (setup failed within the
    hour; only `--setup` retries sooner) or "started"."""
    lock = _setup_lock(venv)
    if lock.exists() and not _lock_is_stale(lock):
        return "running"
    try:
        if time.time() - _setup_failed_stamp(venv).stat().st_mtime < SETUP_RETRY_BACKOFF_S:
            return "backoff"
    except OSError:
        pass
    log = resolve_workspace() / "logs" / "audio-transcribe-setup.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as out:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--setup"],
            stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True,
        )
    return "started"


def transcribe_local(file_path: str) -> str:
    """Transcript from the local engine, or LocalUnavailable naming why there is none."""
    engine = local_engine()
    model = local_model(engine)
    venv = stt_venv()
    if not local_ready(engine, model, venv):
        try:
            state = _start_background_setup(venv)
        except OSError as e:
            raise LocalUnavailable(f"local Whisper is not installed and setup could not start: {e}")
        if state == "backoff":
            raise LocalUnavailable(
                "local Whisper setup failed within the last hour (see logs/audio-transcribe-setup.log "
                "in the workspace); not retrying until then. Run `transcribe.py --setup` to retry now"
            )
        raise LocalUnavailable(
            f"local Whisper ({engine}) is not installed yet; installing in the background "
            f"into {venv} (run `transcribe.py --setup` to do it in the foreground)"
        )
    try:
        r = subprocess.run(
            [str(_venv_python(venv)), str(WORKER), "transcribe", engine, model, file_path],
            capture_output=True, text=True, timeout=LOCAL_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise LocalUnavailable(f"local Whisper did not finish: {e}")
    text = (r.stdout or "").strip()
    if r.returncode != 0 or not text:
        detail = (r.stderr or "").strip().splitlines()[-1:] or ["no output"]
        raise LocalUnavailable(f"local Whisper failed (exit {r.returncode}): {detail[0]}")
    return text


def transcribe(file_path: str) -> str | None:
    """Return transcript string or None on any failure. Gemini is reached only by config."""
    mime = _AUDIO_MIME.get(Path(file_path).suffix.lower())
    if not mime:
        return None
    backend = (_cfg("AUDIO_TRANSCRIBE_BACKEND") or "local").lower()
    if backend == "gemini":
        return transcribe_gemini(file_path, mime)
    if backend != "local":
        print(f"[audio-transcribe] unknown AUDIO_TRANSCRIBE_BACKEND {backend!r}", file=sys.stderr)
        return None
    try:
        return transcribe_local(file_path)
    except LocalUnavailable as e:
        print(f"[audio-transcribe] {e}", file=sys.stderr)
    if _cfg("AUDIO_TRANSCRIBE_GEMINI_FALLBACK").lower() in skill_config.TRUE:
        print("[audio-transcribe] falling back to Gemini (AUDIO_TRANSCRIBE_GEMINI_FALLBACK)", file=sys.stderr)
        return transcribe_gemini(file_path, mime)
    return None


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: transcribe.py <audio_file_path> | --setup", file=sys.stderr)
        sys.exit(1)
    if sys.argv[1] == "--setup":
        eng = local_engine()
        sys.exit(0 if setup_local(eng, local_model(eng)) else 1)
    result = transcribe(sys.argv[1])
    if result:
        print(result)
        sys.exit(0)
    sys.exit(1)
