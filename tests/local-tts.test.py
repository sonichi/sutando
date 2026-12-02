"""Tests for skills/local-tts and the TTS default it gives make-viral-video.

A fake venv python stands in for Kokoro and a fake ffmpeg for the encoder, so nothing here
needs mlx, a model download or Apple Silicon.

Run: python3 tests/local-tts.test.py
"""
from __future__ import annotations

import importlib.util
import inspect
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
SKILL = REPO / "skills" / "local-tts"
SCRIPT = SKILL / "scripts" / "synthesize.sh"
RENDER_PY = REPO / "skills" / "make-viral-video" / "scripts" / "render.py"

FAKE_RENDER = r'''
import json, sys, wave
argv = sys.argv[1:]
opts = {argv[i][2:]: argv[i + 1] for i in range(len(argv) - 1) if argv[i].startswith("--")}
text = sys.stdin.read()
with open(sys.argv[0] + ".calls", "a") as fh:
    fh.write(json.dumps({"opts": opts, "text": text}) + "\n")
if "FAIL" in text:
    sys.exit(1)
with wave.open(opts["wav"], "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
    w.writeframes(b"\x00\x00" * 2400)
'''

FAKE_FFMPEG = r'''#!/bin/bash
echo "$@" >> "$(dirname "$0")/ffmpeg.calls"
IN=""; prev=""
for a in "$@"; do [[ "$prev" == "-i" ]] && IN="$a"; prev="$a"; done
OUT="${@: -1}"
cp "$IN" "$OUT"
'''


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Fixture:
    """A ready fake venv (marker matches the pinned requirements) plus a fake ffmpeg on PATH."""

    def __init__(self, root: Path):
        self.root = root
        lt = load(SKILL / "scripts" / "local_tts.py", "local_tts_fixture")
        self.venv = root / "venv"
        (self.venv / "bin").mkdir(parents=True)
        self.render = root / "fake_render.py"
        self.render.write_text(FAKE_RENDER)
        py = self.venv / "bin" / "python"
        # The real call is `<venv python> -I kokoro_render.py ...`; the fake drops those two.
        py.write_text(f'#!/bin/bash\nshift 2\nexec "{sys.executable}" "{self.render}" "$@"\n')
        py.chmod(0o755)
        (self.venv / lt.READY_MARKER).write_text(json.dumps({"requirements": lt.REQUIREMENTS}))
        self.bin = root / "bin"
        self.bin.mkdir()
        ff = self.bin / "ffmpeg"
        ff.write_text(FAKE_FFMPEG)
        ff.chmod(0o755)

    def env(self, **extra) -> dict:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("LOCAL_TTS_", "SUTANDO_WORKSPACE"))}
        env["PATH"] = f"{self.bin}:{env['PATH']}"
        env["LOCAL_TTS_VENV"] = str(self.venv)
        env.update(extra)
        return env

    def calls(self) -> list[dict]:
        p = Path(str(self.render) + ".calls")
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    def ffmpeg_calls(self) -> list[str]:
        p = self.bin / "ffmpeg.calls"
        return p.read_text().splitlines() if p.exists() else []


def run(fx: Fixture, *args: str, **env) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(SCRIPT), *args], env=fx.env(**env),
                          capture_output=True, text=True, timeout=60)


class SynthesizeScript(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.fx = Fixture(self.tmp)

    def tearDown(self):
        self._tmp.cleanup()

    def test_defaults_come_from_manifest_and_mp3_path_is_printed(self):
        out = self.tmp / "nested" / "a.mp3"
        proc = run(self.fx, "--out", str(out), "--", "Hello", "world")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip().splitlines()[-1], str(out))
        self.assertTrue(out.exists())
        [call] = self.fx.calls()
        self.assertEqual(call["text"], "Hello world")
        self.assertEqual(call["opts"]["model"], "mlx-community/Kokoro-82M-bf16")
        self.assertEqual(call["opts"]["voice"], "af_heart")
        self.assertEqual(call["opts"]["lang"], "a")
        self.assertEqual(call["opts"]["speed"], "1.0")
        [ff] = self.fx.ffmpeg_calls()
        self.assertIn("libmp3lame", ff)

    def test_cli_beats_env_beats_manifest(self):
        out = self.tmp / "b.mp3"
        proc = run(self.fx, "--out", str(out), "--", "x", LOCAL_TTS_VOICE="bf_emma")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = run(self.fx, "--voice", "am_michael", "--model", "m/k", "--out", str(out), "--",
                   "y", LOCAL_TTS_VOICE="bf_emma")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        env_call, cli_call = self.fx.calls()
        self.assertEqual(env_call["opts"]["voice"], "bf_emma")
        self.assertEqual(cli_call["opts"]["voice"], "am_michael")
        self.assertEqual(cli_call["opts"]["model"], "m/k")

    def test_missing_text_exits_2_without_rendering(self):
        proc = run(self.fx, "--voice", "af_heart")
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(self.fx.calls(), [])

    def test_render_failure_exits_1_and_prints_no_path(self):
        out = self.tmp / "c.mp3"
        proc = run(self.fx, "--out", str(out), "--", "FAIL please")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout.strip(), "")
        self.assertIn("Kokoro render failed", proc.stderr)
        self.assertFalse(out.exists())

    def test_wav_out_skips_ffmpeg(self):
        out = self.tmp / "d.wav"
        proc = run(self.fx, "--out", str(out), "--", "plain wav")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(out.exists())
        self.assertEqual(self.fx.ffmpeg_calls(), [])


class VenvAndEncode(unittest.TestCase):
    def setUp(self):
        self.lt = load(SKILL / "scripts" / "local_tts.py", "local_tts_unit")
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_unsupported_host_refuses_before_any_install(self):
        venv = self.tmp / "venvs" / "tts"
        with mock.patch.object(self.lt, "supported_platform", return_value=False), \
                mock.patch.object(self.lt.subprocess, "run", side_effect=AssertionError("ran")):
            with self.assertRaisesRegex(self.lt.LocalTTSError, "Apple Silicon"):
                self.lt.ensure_venv(venv)
        self.assertFalse((venv / self.lt.READY_MARKER).exists())

    def test_stale_marker_reinstalls_pinned_requirements(self):
        venv = self.tmp / "venvs" / "tts"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").write_text("")
        (venv / self.lt.READY_MARKER).write_text(json.dumps({"requirements": ["old==1"]}))
        ran = []
        with mock.patch.object(self.lt, "supported_platform", return_value=True), \
                mock.patch.object(self.lt.shutil, "which", return_value="/usr/fake/uv"), \
                mock.patch.object(self.lt, "_run", side_effect=ran.append):
            self.lt.ensure_venv(venv)
        self.assertEqual(ran[0][:2], ["/usr/fake/uv", "venv"])
        self.assertEqual(ran[1][-len(self.lt.REQUIREMENTS):], self.lt.REQUIREMENTS)
        self.assertTrue(self.lt.venv_ready(venv))

    def test_ready_venv_installs_nothing(self):
        venv = self.tmp / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").write_text("")
        (venv / self.lt.READY_MARKER).write_text(json.dumps({"requirements": self.lt.REQUIREMENTS}))
        with mock.patch.object(self.lt, "install_venv", side_effect=AssertionError("installed")):
            self.assertEqual(self.lt.ensure_venv(venv), venv / "bin" / "python")

    def test_missing_ffmpeg_writes_wav_beside_requested_path(self):
        wav = self.tmp / "speech.wav"
        wav.write_bytes(b"RIFF")
        with mock.patch.object(self.lt, "find_ffmpeg", return_value=None):
            written = self.lt.encode(wav, self.tmp / "out.mp3")
        self.assertEqual(written, self.tmp / "out.wav")
        self.assertTrue(written.exists())


class ViralVideoDefault(unittest.TestCase):
    def setUp(self):
        self.render = load(RENDER_PY, "viral_render")

    def _scripts(self, calls):
        return [Path(c[1]).parent.parent.name for c in calls]

    def test_default_provider_is_local_and_never_touches_gemini(self):
        self.assertEqual(
            inspect.signature(self.render.synthesize_tts).parameters["provider"].default, "LOCAL")
        calls = []
        with mock.patch.object(self.render.subprocess, "run",
                               side_effect=lambda cmd, **kw: calls.append(cmd)):
            used = self.render.synthesize_tts("hi", Path("/nonexistent/n.mp3"), local_voice="am_michael")
        self.assertEqual(self._scripts(calls), ["local-tts"])
        self.assertIn("am_michael", calls[0])
        self.assertEqual(used, "LOCAL:am_michael")

    def test_local_failure_raises_instead_of_falling_back_to_cloud(self):
        calls = []

        def fail(cmd, **kw):
            calls.append(cmd)
            raise subprocess.CalledProcessError(1, cmd)

        with mock.patch.object(self.render.subprocess, "run", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "--tts-provider"):
                self.render.synthesize_tts("hi", Path("/nonexistent/n.mp3"))
        self.assertEqual(self._scripts(calls), ["local-tts"])

    def test_gemini_runs_only_when_chosen(self):
        calls = []
        with mock.patch.object(self.render.subprocess, "run",
                               side_effect=lambda cmd, **kw: calls.append(cmd)):
            used = self.render.synthesize_tts("hi", Path("/nonexistent/n.mp3"), provider="GEMINI")
        self.assertEqual(self._scripts(calls), ["gemini-tts"])
        self.assertEqual(used, "GEMINI:Aoede")


if __name__ == "__main__":
    unittest.main(verbosity=2)
