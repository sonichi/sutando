"""Tests for skills/local-tts and the TTS default it gives make-viral-video.

A fake venv python stands in for Kokoro and a fake ffmpeg for the encoder, so nothing here
needs mlx, a model download or Apple Silicon.

Run: python3 tests/local-tts.test.py
"""
from __future__ import annotations

import importlib.util
import inspect
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
SKILL = REPO / "skills" / "local-tts"
SCRIPT = SKILL / "scripts" / "synthesize.sh"
RENDER_PY = REPO / "skills" / "make-viral-video" / "scripts" / "render.py"
HARNESS_AUDIO = REPO / "skills" / "voice-agent-test-harness" / "scripts" / "audio.py"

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
                mock.patch.object(self.lt, "_run", side_effect=ran.append), \
                mock.patch.object(self.lt, "render_wav"):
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


class LocalTTSMainInProcess(unittest.TestCase):
    """main() in-process, with the venv and the Kokoro render stubbed."""

    def setUp(self):
        self.lt = load(SKILL / "scripts" / "local_tts.py", "local_tts_main")
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.renders = []
        clean = {k: v for k, v in os.environ.items() if not k.startswith("LOCAL_TTS_")}
        self.patches = [
            mock.patch.dict(os.environ, clean, clear=True),
            mock.patch.object(self.lt, "ensure_venv", return_value=Path("/fake/venv/bin/python")),
            mock.patch.object(self.lt, "render_wav", side_effect=self._render),
            mock.patch.object(self.lt, "workspace_dir", return_value=self.tmp / "ws"),
            mock.patch.object(self.lt, "venv_ready", return_value=True),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self._tmp.cleanup()

    def _render(self, python, text, wav, **opts):
        self.renders.append({"text": text, **opts})
        wav.write_bytes(b"RIFF-fake")

    def _fake_ffmpeg(self, cmd, **kw):
        Path(cmd[-1]).write_bytes(b"ID3-fake")
        return subprocess.CompletedProcess(cmd, 0)

    def test_mp3_is_encoded_and_its_path_printed(self):
        out = self.tmp / "o" / "a.mp3"
        with mock.patch.object(self.lt, "find_ffmpeg", return_value="/fake/ffmpeg"), \
                mock.patch.object(self.lt.subprocess, "run", side_effect=self._fake_ffmpeg) as run, \
                mock.patch("sys.stdout") as stdout:
            rc = self.lt.main(["--out", str(out), "--", "Hello", "there"])
        self.assertEqual(rc, 0)
        self.assertTrue(out.exists())
        self.assertIn("libmp3lame", run.call_args[0][0])
        stdout.write.assert_any_call(str(out))
        [r] = self.renders
        self.assertEqual(r["text"], "Hello there")
        self.assertEqual((r["model"], r["voice"], r["lang"], r["speed"]),
                         ("mlx-community/Kokoro-82M-bf16", "af_heart", "a", "1.0"))

    def test_cli_beats_env_beats_manifest(self):
        out = str(self.tmp / "b.wav")
        with mock.patch.dict(os.environ, {"LOCAL_TTS_VOICE": "bf_emma", "LOCAL_TTS_SPEED": "1.2"}):
            self.assertEqual(self.lt.main(["--out", out, "--", "x"]), 0)
            self.assertEqual(self.lt.main(["--voice", "am_michael", "--lang", "b", "--out", out,
                                           "--", "y"]), 0)
        env_call, cli_call = self.renders
        self.assertEqual((env_call["voice"], env_call["speed"]), ("bf_emma", "1.2"))
        self.assertEqual((cli_call["voice"], cli_call["lang"]), ("am_michael", "b"))

    def test_default_out_is_an_mp3_under_workspace_results(self):
        with mock.patch.object(self.lt, "find_ffmpeg", return_value="/fake/ffmpeg"), \
                mock.patch.object(self.lt.subprocess, "run", side_effect=self._fake_ffmpeg):
            self.assertEqual(self.lt.main(["--", "default path"]), 0)
        [written] = list((self.tmp / "ws" / "results").glob("local-tts-*.mp3"))
        self.assertTrue(written.exists())

    def test_no_text_returns_2_and_renders_nothing(self):
        self.assertEqual(self.lt.main(["--voice", "af_heart"]), 2)
        self.assertEqual(self.renders, [])

    def test_ffmpeg_failure_returns_1(self):
        failed = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1)
        with mock.patch.object(self.lt, "find_ffmpeg", return_value="/fake/ffmpeg"), \
                mock.patch.object(self.lt.subprocess, "run", side_effect=failed):
            self.assertEqual(self.lt.main(["--out", str(self.tmp / "c.mp3"), "--", "x"]), 1)

    def test_render_failure_returns_1(self):
        with mock.patch.object(self.lt, "render_wav",
                               side_effect=self.lt.LocalTTSError("render failed")):
            self.assertEqual(self.lt.main(["--out", str(self.tmp / "d.mp3"), "--", "x"]), 1)
        self.assertFalse((self.tmp / "d.mp3").exists())


class ViralVideoMain(unittest.TestCase):
    def test_tts_provider_local_is_accepted_and_parsing_reaches_the_workdir(self):
        render = load(RENDER_PY, "viral_render_main")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(sys, "argv", ["render.py", "--workdir", tmp,
                                                "--tts-provider", "LOCAL", "--local-voice", "am_michael"]):
            # Parsing succeeds; the empty workdir then has no script to read.
            with self.assertRaises(FileNotFoundError):
                render.main()

    def test_unknown_tts_provider_is_refused(self):
        render = load(RENDER_PY, "viral_render_bad")
        with mock.patch.object(sys, "argv", ["render.py", "--workdir", "/nonexistent",
                                             "--tts-provider", "ELEVEN"]), \
                mock.patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                render.main()


def load_harness_audio():
    """audio.py imports numpy at module level; a stub stands in where numpy is absent."""
    stub = {} if importlib.util.find_spec("numpy") else {"numpy": types.ModuleType("numpy")}
    with mock.patch.dict(sys.modules, stub):
        spec = importlib.util.spec_from_file_location("harness_audio", HARNESS_AUDIO)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["harness_audio"] = mod
        spec.loader.exec_module(mod)
        return mod


class HarnessUsesTheWrittenFile(unittest.TestCase):
    def setUp(self):
        self.audio = load_harness_audio()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.requested = []
        self.played = []

    def tearDown(self):
        self._tmp.cleanup()

    def _tts_writes_elsewhere(self, cmd, **kw):
        req = Path(cmd[cmd.index("--out") + 1])
        self.requested.append(req)
        written = req.with_name(req.stem + "-actual.wav")
        written.write_bytes(b"RIFF")
        return subprocess.CompletedProcess(cmd, 0, stdout=f"some log\n{written}\n", stderr="")

    def test_speak_requests_wav_and_plays_the_path_the_helper_printed(self):
        with mock.patch.object(self.audio, "WORKDIR", self.tmp), \
                mock.patch.object(self.audio.subprocess, "run", side_effect=self._tts_writes_elsewhere), \
                mock.patch.object(self.audio, "_afplay", side_effect=self.played.append):
            self.audio.speak("hello")
        [req] = self.requested
        self.assertEqual(req.suffix, ".wav")
        self.assertEqual(self.played, [str(req.with_name(req.stem + "-actual.wav"))])

    def test_speak_falls_back_to_say_when_the_printed_file_is_missing(self):
        missing = lambda cmd, **kw: (subprocess.CompletedProcess(cmd, 0, stdout="/nope/x.wav\n")
                                     if cmd[0] != "say" else self.played.append("say"))
        with mock.patch.object(self.audio, "WORKDIR", self.tmp), \
                mock.patch.object(self.audio.subprocess, "run", side_effect=missing), \
                mock.patch.object(self.audio, "_afplay", side_effect=self.played.append):
            self.audio.speak("hello")
        self.assertEqual(self.played, ["say"])

    def test_prompt_and_listen_measures_and_plays_the_path_the_helper_printed(self):
        durations = []
        a = self.audio
        with mock.patch.object(a, "WORKDIR", self.tmp), \
                mock.patch.object(a.subprocess, "run", side_effect=self._tts_writes_elsewhere), \
                mock.patch.object(a.subprocess, "Popen") as popen, \
                mock.patch.object(a.time, "sleep"), \
                mock.patch.object(a, "_afplay", side_effect=self.played.append), \
                mock.patch.object(a, "_audio_dur", side_effect=lambda p: durations.append(p) or 1.0), \
                mock.patch.object(a, "_frames", return_value=[0] * 10), \
                mock.patch.object(a, "_onset", return_value=(-1, -1, 0.0)), \
                mock.patch.object(a, "_write_wav"):
            _, reply = a.prompt_and_listen("hello", timeout_s=1.0)
        [req] = self.requested
        actual = str(req.with_name(req.stem + "-actual.wav"))
        self.assertEqual(req.suffix, ".wav")
        self.assertEqual(self.played, [actual])
        self.assertEqual(durations, [actual])
        self.assertIsNone(reply.onset_at)
        popen.return_value.wait.assert_called_once()



class LocalTTSHelpers(unittest.TestCase):
    def setUp(self):
        self.lt = load(SKILL / "scripts" / "local_tts.py", "local_tts_helpers")
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_default_venv_lives_under_the_workspace(self):
        with mock.patch.dict(os.environ, {k: v for k, v in os.environ.items()
                                          if k != "LOCAL_TTS_VENV"}, clear=True):
            venv = self.lt.venv_dir()
        self.assertEqual(venv, self.lt.workspace_dir() / "venvs" / "tts")

    def test_only_apple_silicon_is_supported(self):
        with mock.patch.object(self.lt.sys, "platform", "darwin"), \
                mock.patch.object(self.lt.platform, "machine", return_value="arm64"):
            self.assertTrue(self.lt.supported_platform())
        with mock.patch.object(self.lt.sys, "platform", "linux"):
            self.assertFalse(self.lt.supported_platform())

    def test_run_raises_on_a_failed_step(self):
        self.lt._run([sys.executable, "-c", "pass"])
        with self.assertRaisesRegex(self.lt.LocalTTSError, "install step failed"):
            self.lt._run([sys.executable, "-c", "raise SystemExit(3)"])

    def _fake_sys(self, version):
        return types.SimpleNamespace(version_info=version, executable="/usr/fake/python3",
                                     stderr=sys.stderr)

    def test_pip_path_uses_own_python_when_its_version_fits(self):
        venv = self.tmp / "venvs" / "tts"
        venv.mkdir(parents=True)  # `python -m venv` would; _run is stubbed
        ran = []
        with mock.patch.object(self.lt, "supported_platform", return_value=True), \
                mock.patch.object(self.lt.shutil, "which", return_value=None), \
                mock.patch.object(self.lt, "sys", self._fake_sys((3, 12, 0))), \
                mock.patch.object(self.lt, "_run", side_effect=ran.append):
            self.lt.install_venv(venv)
        self.assertEqual(ran[0], ["/usr/fake/python3", "-m", "venv", str(venv)])
        self.assertEqual(ran[1][:4], [str(venv / "bin" / "python"), "-m", "pip", "install"])
        self.assertFalse((venv / self.lt.READY_MARKER).exists())  # only after the warm-up

    def test_pip_path_without_a_usable_python_refuses(self):
        with mock.patch.object(self.lt, "supported_platform", return_value=True), \
                mock.patch.object(self.lt.shutil, "which", return_value=None), \
                mock.patch.object(self.lt, "sys", self._fake_sys((3, 14, 0))), \
                mock.patch.object(self.lt, "_run", side_effect=AssertionError("ran")):
            with self.assertRaisesRegex(self.lt.LocalTTSError, "no python 3.10-3.13"):
                self.lt.install_venv(self.tmp / "venv")

    def test_render_wav_runs_the_venv_python_and_checks_the_file(self):
        fx = Fixture(self.tmp)
        python = fx.venv / "bin" / "python"
        wav = self.tmp / "s.wav"
        self.lt.render_wav(python, "hi", wav, model="m", voice="v", lang="a", speed="1.0")
        self.assertGreater(wav.stat().st_size, 0)
        self.assertEqual(fx.calls()[0]["opts"]["voice"], "v")
        with mock.patch("sys.stderr"), self.assertRaisesRegex(self.lt.LocalTTSError, "render failed"):
            self.lt.render_wav(python, "FAIL", self.tmp / "t.wav", model="m", voice="v",
                               lang="a", speed="1.0")

    def test_find_ffmpeg_prefers_path_then_user_bin(self):
        with mock.patch.object(self.lt.shutil, "which", return_value="/opt/bin/ffmpeg"):
            self.assertEqual(self.lt.find_ffmpeg(), "/opt/bin/ffmpeg")
        user_bin = self.tmp / ".local" / "bin"
        user_bin.mkdir(parents=True)
        with mock.patch.object(self.lt.shutil, "which", return_value=None), \
                mock.patch.object(self.lt.Path, "home", return_value=self.tmp):
            self.assertIsNone(self.lt.find_ffmpeg())
            (user_bin / "ffmpeg").write_text("")
            (user_bin / "ffmpeg").chmod(0o755)
            self.assertEqual(self.lt.find_ffmpeg(), str(user_bin / "ffmpeg"))

class FirstRunNeverInstallsInline(unittest.TestCase):
    """A synthesis call on an unready venv starts a detached setup and returns at once."""

    def setUp(self):
        self.lt = load(SKILL / "scripts" / "local_tts.py", "local_tts_firstrun")
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.venv = self.tmp / "ws" / "venvs" / "tts"
        self.real_ensure = self.lt.ensure_venv
        clean = {k: v for k, v in os.environ.items() if not k.startswith("LOCAL_TTS_")}
        self.err = io.StringIO()
        self.patches = [
            mock.patch.dict(os.environ, clean, clear=True),
            mock.patch.object(self.lt, "workspace_dir", return_value=self.tmp / "ws"),
            mock.patch.object(self.lt, "supported_platform", return_value=True),
            mock.patch.object(self.lt, "ensure_venv", side_effect=AssertionError("installed inline")),
            mock.patch.object(self.lt, "render_wav", side_effect=AssertionError("rendered")),
            mock.patch("sys.stderr", self.err),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self._tmp.cleanup()

    def _synth(self):
        with mock.patch.object(self.lt.subprocess, "Popen") as popen:
            rc = self.lt.main(["--out", str(self.tmp / "a.mp3"), "--", "hello"])
        return rc, popen

    def test_unready_venv_starts_a_detached_setup_and_exits_1(self):
        rc, popen = self._synth()
        self.assertEqual(rc, 1)
        popen.assert_called_once()
        self.assertEqual(popen.call_args.args[0][-1], "--setup")
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertIn("not installed yet; started the install", self.err.getvalue())
        self.assertTrue((self.tmp / "ws" / "logs").is_dir())
        self.assertFalse((self.tmp / "a.mp3").exists())

    def test_a_running_install_is_not_started_twice(self):
        import fcntl
        lock = self.lt._lock_path(self.venv)
        lock.parent.mkdir(parents=True)
        self.assertFalse(self.lt.install_running(self.venv))
        with open(lock, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertTrue(self.lt.install_running(self.venv))
            rc, popen = self._synth()
        self.assertEqual(rc, 1)
        popen.assert_not_called()
        self.assertIn("install is running", self.err.getvalue())
        self.assertFalse(self.lt.install_running(self.venv))  # released when its holder lets go

    def test_a_recent_failure_backs_off_for_an_hour(self):
        stamp = self.lt._failed_stamp(self.venv)
        stamp.parent.mkdir(parents=True)
        stamp.write_text("1\n")
        rc, popen = self._synth()
        self.assertEqual(rc, 1)
        popen.assert_not_called()
        self.assertIn("--setup", self.err.getvalue())
        old = time.time() - self.lt.SETUP_RETRY_BACKOFF_S - 60
        os.utime(stamp, (old, old))
        _, popen = self._synth()
        popen.assert_called_once()

    def test_unsupported_host_refuses_without_starting_setup(self):
        with mock.patch.object(self.lt, "supported_platform", return_value=False):
            rc, popen = self._synth()
        self.assertEqual(rc, 1)
        popen.assert_not_called()
        self.assertIn("Apple Silicon", self.err.getvalue())

    def test_setup_flag_installs_blocking_and_warms_the_weights(self):
        stamp = self.lt._failed_stamp(self.venv)
        stamp.parent.mkdir(parents=True)
        stamp.write_text("1\n")
        rendered = []
        self.venv.mkdir(parents=True)
        with mock.patch.object(self.lt, "ensure_venv", self.real_ensure), \
                mock.patch.object(self.lt, "install_venv"), \
                mock.patch.object(self.lt, "render_wav",
                                  side_effect=lambda py, text, wav, **kw: rendered.append(text)):
            self.assertEqual(self.lt.main(["--setup"]), 0)
        self.assertEqual(rendered, ["Ready."])
        self.assertFalse(stamp.exists())
        self.assertTrue((self.venv / self.lt.READY_MARKER).exists())

    def test_a_failed_warm_up_leaves_the_venv_unready_and_backs_off(self):
        self.venv.mkdir(parents=True)
        with mock.patch.object(self.lt, "ensure_venv", self.real_ensure), \
                mock.patch.object(self.lt, "install_venv"), \
                mock.patch.object(self.lt, "render_wav",
                                  side_effect=self.lt.LocalTTSError("weights download failed")):
            self.assertEqual(self.lt.main(["--setup"]), 1)
        self.assertFalse((self.venv / self.lt.READY_MARKER).exists())
        self.assertTrue(self.lt._failed_stamp(self.venv).exists())
        rc, popen = self._synth()
        self.assertEqual(rc, 1)
        popen.assert_not_called()
        self.assertIn("failed within the hour", self.err.getvalue())

    def test_a_synthesis_call_during_warm_up_waits_for_the_install(self):
        self.venv.mkdir(parents=True)
        during = []

        def warm(py, text, wav, **kw):
            self.assertFalse(self.lt.venv_ready(self.venv))
            during.append(self._synth())

        with mock.patch.object(self.lt, "ensure_venv", self.real_ensure), \
                mock.patch.object(self.lt, "install_venv"), \
                mock.patch.object(self.lt, "render_wav", side_effect=warm):
            self.assertEqual(self.lt.main(["--setup"]), 0)
        [(rc, popen)] = during
        self.assertEqual(rc, 1)
        popen.assert_not_called()
        self.assertIn("install is running", self.err.getvalue())
        self.assertTrue((self.venv / self.lt.READY_MARKER).exists())

    def test_failed_setup_leaves_the_backoff_stamp(self):
        with mock.patch.object(self.lt, "ensure_venv",
                               side_effect=self.lt.LocalTTSError("pip failed")):
            self.assertEqual(self.lt.main(["--setup"]), 1)
        self.assertTrue(self.lt._failed_stamp(self.venv).exists())
        self.assertIn("setup failed: pip failed", self.err.getvalue())

if __name__ == "__main__":
    unittest.main(verbosity=2)
