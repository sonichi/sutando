#!/usr/bin/env python3
"""Tests for skills/audio-transcribe/scripts/transcribe.py and bridge integration.

Covers:
  1. Skill script: supported / unsupported MIME, missing key, API error, subprocess exit codes.
  2. Bridge helper: skill absent → None, skill success → transcript, skill failure → None.
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO = Path(__file__).parent.parent
SKILL_SCRIPT = REPO / "skills" / "audio-transcribe" / "scripts" / "transcribe.py"
WORKER_SCRIPT = REPO / "skills" / "audio-transcribe" / "scripts" / "local_whisper.py"
sys.path.insert(0, str(REPO / "src"))
from optional_script import run_optional_script  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _load_skill() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("transcribe", SKILL_SCRIPT)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _load_bridge_helper(bridge_name: str) -> types.ModuleType:
    """Load only the _transcribe_via_skill function from a bridge file without
    executing the bridge's top-level connection setup."""
    bridge_path = REPO / "src" / f"{bridge_name}-bridge.py"
    src = bridge_path.read_text()
    # Extract just the helper function so we don't need the bridge's heavy deps.
    lines = src.splitlines()
    start = next(i for i, l in enumerate(lines) if "_transcribe_via_skill" in l and "def " in l)
    end = start + 1
    while end < len(lines) and (lines[end].startswith("    ") or lines[end] == ""):
        end += 1
    func_src = "\n".join(lines[start:end])
    # Inject __file__ so Path(__file__).parent.parent resolves correctly.
    ns: dict = {
        "Path": Path,
        "os": os,
        "sys": sys,
        "__file__": str(bridge_path),
        "_run_optional_script_shared": run_optional_script,
    }
    exec(func_src, ns)  # noqa: S102
    mod = types.SimpleNamespace(_transcribe_via_skill=ns["_transcribe_via_skill"])
    return mod


# ---------------------------------------------------------------------------
# Skill script unit tests
# ---------------------------------------------------------------------------

class TestSkillMimeFilter(unittest.TestCase):
    """The Gemini path, reached only when AUDIO_TRANSCRIBE_BACKEND=gemini."""

    def setUp(self):
        self.mod = _load_skill()
        env = patch.dict(os.environ, {"AUDIO_TRANSCRIBE_BACKEND": "gemini"})
        env.start()
        self.addCleanup(env.stop)

    def test_supported_extension_reaches_api(self):
        """An .m4a file with a valid key should attempt an API call when Gemini is configured."""
        with tempfile.NamedTemporaryFile(suffix=".m4a", delete=False) as f:
            f.write(b"\x00" * 16)
            path = f.name
        try:
            with patch.object(self.mod, "_api_key", return_value="fake-key"), \
                 patch("urllib.request.urlopen") as mock_url:
                mock_resp = MagicMock()
                mock_resp.__enter__ = lambda s: s
                mock_resp.__exit__ = MagicMock(return_value=False)
                mock_resp.read.return_value = b'{"candidates":[{"content":{"parts":[{"text":"hello"}]}}]}'
                mock_url.return_value = mock_resp
                result = self.mod.transcribe(path)
            self.assertEqual(result, "hello")
        finally:
            os.unlink(path)

    def test_unsupported_extension_returns_none(self):
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(b"data")
            path = f.name
        try:
            result = self.mod.transcribe(path)
            self.assertIsNone(result)
        finally:
            os.unlink(path)

    def test_missing_api_key_returns_none(self):
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
            f.write(b"data")
            path = f.name
        try:
            with patch.object(self.mod, "_api_key", return_value=""):
                result = self.mod.transcribe(path)
            self.assertIsNone(result)
        finally:
            os.unlink(path)

    def test_api_error_returns_none(self):
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as f:
            f.write(b"data")
            path = f.name
        try:
            with patch.object(self.mod, "_api_key", return_value="fake-key"), \
                 patch("urllib.request.urlopen", side_effect=Exception("timeout")):
                result = self.mod.transcribe(path)
            self.assertIsNone(result)
        finally:
            os.unlink(path)


def _audio_file(test: unittest.TestCase, suffix: str = ".ogg") -> str:
    fd, path = tempfile.mkstemp(suffix=suffix)
    os.write(fd, b"\x00" * 16)
    os.close(fd)
    test.addCleanup(os.unlink, path)
    return path


class _FakeVenv:
    """A ready venv in a temp workspace whose "python" is replaced by a fake worker run."""

    def __init__(self, test: unittest.TestCase, mod, ready: bool = True):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name)
        self.venv = self.workspace / "venvs" / "stt"
        patcher = patch.object(mod, "resolve_workspace", return_value=self.workspace)
        patcher.start()
        test.addCleanup(patcher.stop)
        if ready:
            py = mod._venv_python(self.venv)
            py.parent.mkdir(parents=True)
            py.write_text("")
            engine = mod.local_engine()
            (self.venv / mod.READY_MARKER).write_text(mod._ready_tag(engine, mod.local_model(engine)))


class TestLocalDefault(unittest.TestCase):
    """Local Whisper is the default; Gemini is never reached unless configured."""

    def setUp(self):
        self.mod = _load_skill()
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for key in ("AUDIO_TRANSCRIBE_BACKEND", "AUDIO_TRANSCRIBE_GEMINI_FALLBACK"):
            os.environ.pop(key, None)
        no_gemini = patch.object(self.mod, "transcribe_gemini",
                                 side_effect=AssertionError("Gemini must not be called"))
        self.gemini = no_gemini.start()
        self.addCleanup(no_gemini.stop)

    def test_manifest_declares_local_default_and_fallback_off(self):
        cfg = json.loads((SKILL_SCRIPT.parent.parent / "manifest.json").read_text())["config"]
        self.assertEqual(cfg["AUDIO_TRANSCRIBE_BACKEND"], "local")
        self.assertNotIn(cfg["AUDIO_TRANSCRIBE_GEMINI_FALLBACK"].lower(), ("1", "true", "yes", "on"))
        self.assertEqual(cfg["AUDIO_TRANSCRIBE_MLX_MODEL"], "mlx-community/whisper-large-v3-turbo")

    def test_ready_venv_runs_worker_and_returns_its_text(self):
        fake = _FakeVenv(self, self.mod)
        path = _audio_file(self)
        done = MagicMock(returncode=0, stdout="  fake whisper text\n", stderr="")
        with patch.object(self.mod.subprocess, "run", return_value=done) as run:
            self.assertEqual(self.mod.transcribe(path), "fake whisper text")
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], str(self.mod._venv_python(fake.venv)))
        self.assertEqual(argv[1:4], [str(self.mod.WORKER), "transcribe", self.mod.local_engine()])
        self.assertEqual(argv[-1], path)
        self.assertLess(run.call_args.kwargs["timeout"], 25)

    def test_worker_failure_returns_none_with_reason_and_no_gemini(self):
        _FakeVenv(self, self.mod)
        failed = MagicMock(returncode=1, stdout="", stderr="[local-whisper] ValueError: bad audio\n")
        err = io.StringIO()
        with patch.object(self.mod.subprocess, "run", return_value=failed), redirect_stderr(err):
            self.assertIsNone(self.mod.transcribe(_audio_file(self)))
        self.assertIn("bad audio", err.getvalue())
        self.gemini.assert_not_called()

    def test_worker_timeout_returns_none(self):
        _FakeVenv(self, self.mod)
        with patch.object(self.mod.subprocess, "run",
                          side_effect=subprocess.TimeoutExpired("python", 20)), \
             redirect_stderr(io.StringIO()):
            self.assertIsNone(self.mod.transcribe(_audio_file(self)))

    def test_missing_venv_starts_background_setup_and_returns_none(self):
        fake = _FakeVenv(self, self.mod, ready=False)
        err = io.StringIO()
        with patch.object(self.mod.subprocess, "Popen") as popen, \
             patch.object(self.mod.subprocess, "run") as run, redirect_stderr(err):
            self.assertIsNone(self.mod.transcribe(_audio_file(self)))
        run.assert_not_called()
        popen.assert_called_once()
        self.assertEqual(popen.call_args.args[0][-1], "--setup")
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertIn("not installed yet", err.getvalue())
        self.assertTrue((fake.workspace / "logs").is_dir())

    def _hold_lock_in_child(self, venv):
        """A separate process that takes the setup lock and keeps it until killed."""
        code = ("import sys,time,importlib.util as u; s=u.spec_from_file_location('t', sys.argv[1]); "
                "m=u.module_from_spec(s); s.loader.exec_module(m); from pathlib import Path; "
                "c=m._held_setup_lock(Path(sys.argv[2])); print(c.__enter__(), flush=True); time.sleep(60)")
        proc = subprocess.Popen([sys.executable, "-c", code, str(SKILL_SCRIPT), str(venv)],
                                stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait(), proc.stdout.close()))
        self.assertEqual(proc.stdout.readline().strip(), "True")
        return proc

    def test_setup_in_progress_does_not_start_a_second(self):
        fake = _FakeVenv(self, self.mod, ready=False)
        self._hold_lock_in_child(fake.venv)
        self.assertTrue(self.mod.setup_running(fake.venv))
        with patch.object(self.mod.subprocess, "Popen") as popen, redirect_stderr(io.StringIO()):
            self.assertIsNone(self.mod.transcribe(_audio_file(self)))
        popen.assert_not_called()

    def test_the_lock_is_free_again_once_its_holder_exits(self):
        fake = _FakeVenv(self, self.mod, ready=False)
        holder = self._hold_lock_in_child(fake.venv)
        self.assertTrue(self.mod.setup_running(fake.venv))
        holder.kill()
        holder.wait()
        self.assertTrue(self.mod._setup_lock(fake.venv).exists())  # the file stays; the OS lock went
        self.assertFalse(self.mod.setup_running(fake.venv))
        with patch.object(self.mod.subprocess, "Popen") as popen, redirect_stderr(io.StringIO()):
            self.mod.transcribe(_audio_file(self))
        popen.assert_called_once()

    def test_an_old_lock_file_with_no_holder_is_free(self):
        fake = _FakeVenv(self, self.mod, ready=False)
        lock = self.mod._setup_lock(fake.venv)
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("4242")
        os.utime(lock, (0, 0))
        self.assertFalse(self.mod.setup_running(fake.venv))
        self.assertFalse(self.mod.setup_running(fake.venv.with_name("never")))

    def test_setup_refuses_while_another_holds_the_lock(self):
        fake = _FakeVenv(self, self.mod, ready=False)
        engine = self.mod.local_engine()
        self._hold_lock_in_child(fake.venv)
        err = io.StringIO()
        with patch.object(self.mod.subprocess, "run") as run, redirect_stderr(err):
            self.assertFalse(self.mod.setup_local(engine, self.mod.local_model(engine), fake.venv))
        run.assert_not_called()
        self.assertIn("setup already running", err.getvalue())

    def _fake_msvcrt(self):
        """msvcrt.locking semantics: one holder per file; a handle closed by exit releases it."""
        held = {}
        mod = types.ModuleType("msvcrt")
        mod.LK_NBLCK, mod.LK_UNLCK = 2, 0

        def locking(fd, mode, nbytes):
            key = os.fstat(fd).st_ino
            if mode == mod.LK_NBLCK:
                if key in held:
                    raise OSError(36, "Resource deadlock avoided")
                held[key] = fd
            elif held.get(key) == fd:
                del held[key]

        mod.locking = MagicMock(side_effect=locking)
        return mod, held

    def test_windows_uses_msvcrt_and_a_second_call_waits_for_the_live_installer(self):
        fake = _FakeVenv(self, self.mod, ready=False)
        msvcrt, held = self._fake_msvcrt()
        with patch.object(self.mod.sys, "platform", "win32"), \
             patch.dict(sys.modules, {"msvcrt": msvcrt}), \
             patch.object(self.mod.os, "kill", side_effect=AssertionError("os.kill on Windows")):
            with self.mod._held_setup_lock(fake.venv) as first:
                self.assertTrue(first)
                self.assertTrue(self.mod.setup_running(fake.venv))
                with patch.object(self.mod.subprocess, "Popen") as popen, \
                     redirect_stderr(io.StringIO()):
                    self.assertIsNone(self.mod.transcribe(_audio_file(self)))
                popen.assert_not_called()
            self.assertEqual(held, {})  # released with the holder
            self.assertFalse(self.mod.setup_running(fake.venv))
            with patch.object(self.mod.subprocess, "Popen") as popen, redirect_stderr(io.StringIO()):
                self.mod.transcribe(_audio_file(self))
            popen.assert_called_once()
        modes = [c.args[1] for c in msvcrt.locking.call_args_list]
        self.assertIn(msvcrt.LK_UNLCK, modes)

    def test_a_hung_install_step_times_out_and_records_the_failure(self):
        fake = _FakeVenv(self, self.mod, ready=False)
        engine = self.mod.local_engine()
        fake.venv.mkdir(parents=True, exist_ok=True)
        err = io.StringIO()
        with patch.object(self.mod.subprocess, "run",
                          side_effect=subprocess.TimeoutExpired("pip", 1)) as run, redirect_stderr(err):
            self.assertFalse(self.mod.setup_local(engine, self.mod.local_model(engine), fake.venv))
        self.assertEqual(run.call_args.kwargs["timeout"], self.mod.SETUP_STEP_TIMEOUT_S)
        self.assertIn("(timeout)", err.getvalue())
        self.assertTrue(self.mod._setup_failed_stamp(fake.venv).exists())
        self.assertFalse(self.mod.setup_running(fake.venv))

    def test_setup_that_cannot_start_says_so(self):
        _FakeVenv(self, self.mod, ready=False)
        err = io.StringIO()
        with patch.object(self.mod.subprocess, "Popen", side_effect=OSError("no exec")), \
             redirect_stderr(err):
            self.assertIsNone(self.mod.transcribe(_audio_file(self)))
        self.assertIn("setup could not start: no exec", err.getvalue())

    def test_failed_setup_backs_off_background_retries_for_an_hour(self):
        fake = _FakeVenv(self, self.mod, ready=False)
        engine = self.mod.local_engine()
        failed = MagicMock(returncode=1)
        with patch.object(self.mod.subprocess, "run", return_value=failed), redirect_stderr(io.StringIO()):
            self.assertFalse(self.mod.setup_local(engine, self.mod.local_model(engine), fake.venv))
        stamp = self.mod._setup_failed_stamp(fake.venv)
        self.assertTrue(stamp.exists())
        self.assertFalse(self.mod.setup_running(fake.venv))
        err = io.StringIO()
        with patch.object(self.mod.subprocess, "Popen") as popen, redirect_stderr(err):
            self.assertIsNone(self.mod.transcribe(_audio_file(self)))
        popen.assert_not_called()
        self.assertIn("failed within the last hour", err.getvalue())
        old = time.time() - self.mod.SETUP_RETRY_BACKOFF_S - 60
        os.utime(stamp, (old, old))
        with patch.object(self.mod.subprocess, "Popen") as popen, redirect_stderr(io.StringIO()):
            self.mod.transcribe(_audio_file(self))
        popen.assert_called_once()

    def test_successful_setup_clears_the_failure_stamp(self):
        fake = _FakeVenv(self, self.mod, ready=False)
        engine = self.mod.local_engine()
        stamp = self.mod._setup_failed_stamp(fake.venv)
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text("1\n")
        fake.venv.mkdir(parents=True, exist_ok=True)
        ok = MagicMock(returncode=0)
        with patch.object(self.mod.subprocess, "run", return_value=ok), redirect_stderr(io.StringIO()):
            self.assertTrue(self.mod.setup_local(engine, self.mod.local_model(engine), fake.venv))
        self.assertFalse(stamp.exists())
        self.assertTrue((fake.venv / self.mod.READY_MARKER).exists())

    def test_ready_marker_for_another_model_is_not_ready(self):
        fake = _FakeVenv(self, self.mod)
        engine = self.mod.local_engine()
        self.assertTrue(self.mod.local_ready(engine, self.mod.local_model(engine), fake.venv))
        self.assertFalse(self.mod.local_ready(engine, "some/other-model", fake.venv))

    def test_a_new_interpreter_version_makes_the_venv_stale_and_rebuilds_it_clear(self):
        fake = _FakeVenv(self, self.mod)
        engine = self.mod.local_engine()
        model = self.mod.local_model(engine)
        self.assertTrue(self.mod.local_ready(engine, model, fake.venv))
        newer = self.mod._interpreter_id().rsplit(" ", 1)[0] + " 9.99"
        with patch.object(self.mod, "_interpreter_id", return_value=newer):
            self.assertFalse(self.mod.local_ready(engine, model, fake.venv))
            ok = MagicMock(returncode=0)
            with patch.object(self.mod.subprocess, "run", return_value=ok) as run, \
                 redirect_stderr(io.StringIO()):
                self.assertTrue(self.mod.setup_local(engine, model, fake.venv))
            self.assertEqual(run.call_args_list[0].args[0][1:4], ["-m", "venv", "--clear"])
            self.assertTrue(self.mod.local_ready(engine, model, fake.venv))

    def test_a_dangling_venv_python_fails_setup_with_a_stamp_instead_of_raising(self):
        fake = _FakeVenv(self, self.mod)
        engine = self.mod.local_engine()
        model = self.mod.local_model(engine)
        py = self.mod._venv_python(fake.venv)
        py.unlink()
        py.symlink_to(fake.workspace / "gone" / "python3")
        self.assertFalse(self.mod.local_ready(engine, model, fake.venv))
        calls = []

        def run(argv, timeout):
            calls.append(argv)
            if argv[0] == str(py):
                raise FileNotFoundError(2, "No such file or directory", str(py))
            return MagicMock(returncode=0)

        err = io.StringIO()
        with patch.object(self.mod.subprocess, "run", side_effect=run), redirect_stderr(err):
            self.assertFalse(self.mod.setup_local(engine, model, fake.venv))
        self.assertIn("--clear", calls[0])
        self.assertIn("FileNotFoundError", err.getvalue())
        self.assertTrue(self.mod._setup_failed_stamp(fake.venv).exists())

    def test_a_model_change_on_the_same_interpreter_keeps_the_venv(self):
        fake = _FakeVenv(self, self.mod)
        engine = self.mod.local_engine()
        ok = MagicMock(returncode=0)
        with patch.object(self.mod.subprocess, "run", return_value=ok) as run, \
             redirect_stderr(io.StringIO()):
            self.assertTrue(self.mod.setup_local(engine, "some/other-model", fake.venv))
        self.assertNotIn("venv", [a for c in run.call_args_list for a in c.args[0][1:3]])

    def test_unknown_backend_returns_none(self):
        os.environ["AUDIO_TRANSCRIBE_BACKEND"] = "cloud-magic"
        with redirect_stderr(io.StringIO()):
            self.assertIsNone(self.mod.transcribe(_audio_file(self)))

    def test_gemini_fallback_only_when_opted_in(self):
        _FakeVenv(self, self.mod, ready=False)
        os.environ["AUDIO_TRANSCRIBE_GEMINI_FALLBACK"] = "on"
        self.gemini.side_effect = None
        self.gemini.return_value = "from gemini"
        with patch.object(self.mod.subprocess, "Popen"), redirect_stderr(io.StringIO()):
            self.assertEqual(self.mod.transcribe(_audio_file(self)), "from gemini")
        self.gemini.assert_called_once()

    def test_venv_lives_under_the_workspace(self):
        fake = _FakeVenv(self, self.mod, ready=False)
        self.assertEqual(self.mod.stt_venv(), fake.workspace / "venvs" / "stt")

    def test_engine_choice_by_platform(self):
        with patch.object(self.mod.sys, "platform", "darwin"), \
             patch.object(self.mod.platform, "machine", return_value="arm64"):
            self.assertEqual(self.mod.local_engine(), "mlx")
        with patch.object(self.mod.sys, "platform", "darwin"), \
             patch.object(self.mod.platform, "machine", return_value="x86_64"):
            self.assertEqual(self.mod.local_engine(), "faster-whisper")
        with patch.object(self.mod.sys, "platform", "linux"), \
             patch.object(self.mod.platform, "machine", return_value="aarch64"):
            self.assertEqual(self.mod.local_engine(), "faster-whisper")


class TestLocalWorker(unittest.TestCase):
    """local_whisper.py against fake engine modules (the real ones live only in the venv)."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("local_whisper", WORKER_SCRIPT)
        self.worker = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
        spec.loader.exec_module(self.worker)  # type: ignore[union-attr]
        load = patch.object(self.worker, "load_audio", return_value="SAMPLES")
        load.start()
        self.addCleanup(load.stop)

    def test_mlx_engine_passes_decoded_audio_and_model(self):
        fake = types.ModuleType("mlx_whisper")
        fake.transcribe = MagicMock(return_value={"text": " hello from mlx "})
        with patch.dict(sys.modules, {"mlx_whisper": fake}):
            self.assertEqual(self.worker.transcribe("mlx", "repo/model", "x.ogg"), "hello from mlx")
        fake.transcribe.assert_called_once_with("SAMPLES", path_or_hf_repo="repo/model", verbose=None)

    def test_faster_whisper_engine_joins_segments(self):
        fake = types.ModuleType("faster_whisper")
        model = MagicMock()
        model.transcribe.return_value = (iter([types.SimpleNamespace(text=" one"),
                                               types.SimpleNamespace(text=" two ")]), None)
        fake.WhisperModel = MagicMock(return_value=model)
        with patch.dict(sys.modules, {"faster_whisper": fake}):
            self.assertEqual(self.worker.transcribe("faster-whisper", "small", "x.ogg"), "one two")
        fake.WhisperModel.assert_called_once_with("small", device="auto", compute_type="int8")

    def test_main_exit_codes(self):
        fake = types.ModuleType("mlx_whisper")
        fake.transcribe = MagicMock(return_value={"text": ""})
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(sys.modules, {"mlx_whisper": fake}), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(self.worker.main(["w", "transcribe", "mlx", "m", "x.ogg"]), 1)
            self.assertEqual(self.worker.main(["w", "transcribe", "nope", "m", "x.ogg"]), 1)
            self.assertEqual(self.worker.main(["w"]), 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("unknown engine", err.getvalue())


class TestLocalWorkerDecodeAndWarm(unittest.TestCase):
    """load_audio() and warm() against fake PyAV / numpy / engine modules."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("local_whisper_decode", WORKER_SCRIPT)
        self.worker = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
        spec.loader.exec_module(self.worker)  # type: ignore[union-attr]
        self.np = types.ModuleType("numpy")
        self.np.float32 = "float32"
        self.np.zeros = MagicMock(return_value="SILENCE")
        joined = MagicMock()
        joined.astype.return_value = "JOINED"
        self.np.concatenate = MagicMock(return_value=joined)

    def _fake_av(self, frames):
        av = types.ModuleType("av")
        chunk = MagicMock()
        chunk.to_ndarray.return_value.reshape.return_value = "CHUNK"
        resampler = MagicMock()
        resampler.resample.side_effect = lambda f: [chunk] if f is not None or frames else []
        av.AudioResampler = MagicMock(return_value=resampler)
        container = MagicMock()
        container.__enter__.return_value.decode.return_value = frames
        av.open = MagicMock(return_value=container)
        return av

    def test_load_audio_resamples_every_frame_to_16k_mono(self):
        av = self._fake_av(["f1", "f2"])
        with patch.dict(sys.modules, {"av": av, "numpy": self.np}):
            self.assertEqual(self.worker.load_audio("x.ogg"), "JOINED")
        av.AudioResampler.assert_called_once_with(format="flt", layout="mono", rate=16000)
        self.np.concatenate.assert_called_once_with(["CHUNK", "CHUNK", "CHUNK"])  # 2 frames + flush

    def test_load_audio_with_no_frames_raises(self):
        with patch.dict(sys.modules, {"av": self._fake_av([]), "numpy": self.np}):
            with self.assertRaisesRegex(ValueError, "no audio samples"):
                self.worker.load_audio("x.ogg")

    def test_warm_runs_each_engine_once_on_silence(self):
        mlx = types.ModuleType("mlx_whisper")
        mlx.transcribe = MagicMock()
        fw = types.ModuleType("faster_whisper")
        model = MagicMock()
        model.transcribe.return_value = (iter([]), None)
        fw.WhisperModel = MagicMock(return_value=model)
        with patch.dict(sys.modules, {"numpy": self.np, "mlx_whisper": mlx, "faster_whisper": fw}):
            self.assertEqual(self.worker.main(["w", "warm", "mlx", "repo/m"]), 0)
            self.worker.warm("faster-whisper", "small")
            with self.assertRaisesRegex(ValueError, "unknown engine"):
                self.worker.warm("nope", "m")
        mlx.transcribe.assert_called_once_with("SILENCE", path_or_hf_repo="repo/m", verbose=None)
        model.transcribe.assert_called_once_with("SILENCE")

    def test_main_prints_a_transcript(self):
        out = io.StringIO()
        with patch.object(self.worker, "transcribe", return_value="hello"), redirect_stdout(out):
            self.assertEqual(self.worker.main(["w", "transcribe", "mlx", "m", "x.ogg"]), 0)
        self.assertEqual(out.getvalue(), "hello\n")


class TestSkillCLI(unittest.TestCase):
    def test_exit_1_on_unsupported_file(self):
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(b"data")
            path = f.name
        try:
            r = subprocess.run(
                [sys.executable, str(SKILL_SCRIPT), path],
                capture_output=True, text=True,
            )
            self.assertEqual(r.returncode, 1)
            self.assertEqual(r.stdout.strip(), "")
        finally:
            os.unlink(path)

    def test_exit_1_no_args(self):
        r = subprocess.run(
            [sys.executable, str(SKILL_SCRIPT)],
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 1)


# ---------------------------------------------------------------------------
# Bridge helper tests
# ---------------------------------------------------------------------------

class TestOptionalScriptRunner(unittest.TestCase):
    def test_success_preserves_interpreter_args_and_timeout(self):
        script = Path("/tmp/optional-script.py")
        result = MagicMock(returncode=0, stdout="  transcript text\n")
        with patch.object(Path, "exists", return_value=True), \
             patch("optional_script.subprocess.run", return_value=result) as run:
            output = run_optional_script(
                script, ["/tmp/voice.m4a"], timeout=25
            )
        self.assertEqual(output, "transcript text")
        run.assert_called_once_with(
            [sys.executable, str(script), "/tmp/voice.m4a"],
            capture_output=True,
            text=True,
            timeout=25,
        )

    def test_exception_is_fail_open_and_reported(self):
        errors = []
        with patch.object(Path, "exists", return_value=True), \
             patch("optional_script.subprocess.run", side_effect=TimeoutError("slow")):
            output = run_optional_script(
                Path("/tmp/optional-script.py"),
                ["input"],
                timeout=25,
                on_error=errors.append,
            )
        self.assertIsNone(output)
        self.assertEqual(str(errors[0]), "slow")

    def test_bridges_delegate_but_keep_capability_discovery_at_the_edge(self):
        shared_source = (REPO / "src" / "optional_script.py").read_text()
        self.assertNotIn("audio-transcribe", shared_source)
        self.assertNotIn(' / "skills"', shared_source)

        for bridge_name in ("discord", "slack", "telegram"):
            bridge_source = (
                REPO / "src" / f"{bridge_name}-bridge.py"
            ).read_text()
            lines = bridge_source.splitlines()
            start = next(
                i
                for i, line in enumerate(lines)
                if "def _transcribe_via_skill" in line
            )
            end = start + 1
            while end < len(lines) and (
                lines[end].startswith("    ") or lines[end] == ""
            ):
                end += 1
            helper_source = "\n".join(lines[start:end])
            self.assertIn("_run_optional_script_shared(", helper_source)
            self.assertNotIn("subprocess.run", helper_source)

class TestBridgeHelperSlack(unittest.TestCase):
    def test_skill_absent_returns_none(self):
        mod = _load_bridge_helper("slack")
        with patch("pathlib.Path.exists", return_value=False):
            result = mod._transcribe_via_skill("/tmp/voice.m4a")
        self.assertIsNone(result)

    def test_skill_present_success(self):
        mod = _load_bridge_helper("slack")
        mock_result = MagicMock(returncode=0, stdout="hello world\n")
        with patch("pathlib.Path.exists", return_value=True), \
             patch("subprocess.run", return_value=mock_result):
            result = mod._transcribe_via_skill("/tmp/voice.m4a")
        self.assertEqual(result, "hello world")

    def test_skill_nonzero_exit_returns_none(self):
        mod = _load_bridge_helper("slack")
        mock_result = MagicMock(returncode=1, stdout="")
        with patch("pathlib.Path.exists", return_value=True), \
             patch("subprocess.run", return_value=mock_result):
            result = mod._transcribe_via_skill("/tmp/voice.m4a")
        self.assertIsNone(result)

    def test_skill_subprocess_exception_returns_none(self):
        mod = _load_bridge_helper("slack")
        with patch("pathlib.Path.exists", return_value=True), \
             patch("subprocess.run", side_effect=Exception("timeout")):
            result = mod._transcribe_via_skill("/tmp/voice.m4a")
        self.assertIsNone(result)


class TestBridgeHelperDiscord(TestBridgeHelperSlack):
    def _load(self):
        return _load_bridge_helper("discord")

    def test_skill_absent_returns_none(self):
        mod = _load_bridge_helper("discord")
        with patch("pathlib.Path.exists", return_value=False):
            result = mod._transcribe_via_skill("/tmp/voice.ogg")
        self.assertIsNone(result)

    def test_skill_present_success(self):
        mod = _load_bridge_helper("discord")
        mock_result = MagicMock(returncode=0, stdout="discord transcript\n")
        with patch("pathlib.Path.exists", return_value=True), \
             patch("subprocess.run", return_value=mock_result):
            result = mod._transcribe_via_skill("/tmp/voice.ogg")
        self.assertEqual(result, "discord transcript")


class TestBridgeHelperTelegram(unittest.TestCase):
    def test_skill_absent_returns_none(self):
        mod = _load_bridge_helper("telegram")
        with patch("pathlib.Path.exists", return_value=False):
            result = mod._transcribe_via_skill("/tmp/voice.ogg")
        self.assertIsNone(result)

    def test_skill_present_success(self):
        mod = _load_bridge_helper("telegram")
        mock_result = MagicMock(returncode=0, stdout="telegram voice note text\n")
        with patch("pathlib.Path.exists", return_value=True), \
             patch("subprocess.run", return_value=mock_result):
            result = mod._transcribe_via_skill("/tmp/voice.ogg")
        self.assertEqual(result, "telegram voice note text")


class TestBridgeHelperSymlinkResolve(unittest.TestCase):
    """Regression guard for the symlink-resolve fix (a50d9c05, f6df7eb1).

    When a bridge is invoked via an app-bundle src/ symlink, Path(__file__)
    returns the symlink path, not the real file. Without resolving through the
    symlink, parent.parent points into the temp symlink dir — the skill is
    never found and the helper silently returns None. This test reproduces
    that scenario with a real symlink.

    Uses os.path.realpath(__file__) rather than Path(__file__).resolve() —
    the latter matches scripts/lint-workspace-resolution.sh's banned
    `Path(__file__).resolve().parent.parent` pattern (reserved for the
    workspace-root anti-pattern); this resolves a sibling skills/ *code*
    path, a different concern, so realpath() sidesteps the false-positive
    lint match while being equally symlink-safe.
    """

    def _build_symlink_ns(self, bridge_name: str, symlink_path: str) -> dict:
        """Extract the helper source and exec it with __file__ pointing at a symlink."""
        bridge_path = REPO / "src" / f"{bridge_name}-bridge.py"
        src = bridge_path.read_text()
        lines = src.splitlines()
        start = next(i for i, l in enumerate(lines) if "_transcribe_via_skill" in l and "def " in l)
        end = start + 1
        while end < len(lines) and (lines[end].startswith("    ") or lines[end] == ""):
            end += 1
        func_src = "\n".join(lines[start:end])
        ns: dict = {
            "Path": Path,
            "os": os,
            "sys": sys,
            "__file__": symlink_path,
            "_run_optional_script_shared": run_optional_script,
        }
        exec(func_src, ns)  # noqa: S102
        return ns

    def test_resolve_finds_skill_through_symlink(self):
        """With realpath resolution, the helper finds the skill even when invoked via symlink."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            # Create a symlink to slack-bridge.py inside a temp dir
            symlink = Path(tmpdir) / "slack-bridge.py"
            symlink.symlink_to(REPO / "src" / "slack-bridge.py")

            ns = self._build_symlink_ns("slack", str(symlink))
            helper = ns["_transcribe_via_skill"]

            # The skill script must be discovered at the real repo location.
            mock_result = MagicMock(returncode=0, stdout="resolved\n")
            with patch("subprocess.run", return_value=mock_result) as mock_run:
                result = helper("/tmp/voice.m4a")

            # If realpath resolution works: subprocess.run is called (skill found) → "resolved"
            # If it's absent: Path(symlink).parent.parent != REPO → skill absent → None
            self.assertEqual(result, "resolved",
                "symlink resolution missing — helper returned None when invoked via symlink")
            self.assertTrue(mock_run.called, "subprocess.run never called — skill path not resolved")


class TestRealModuleResolveLineCoverage(unittest.TestCase):
    """Exercises the ACTUAL `_transcribe_via_skill` line in the real modules
    (not the extracted-and-exec'd copy `_load_bridge_helper`/
    `_build_symlink_ns` use above) — those helpers deliberately avoid
    importing the full bridge module (heavy top-level deps), which means
    coverage.py never sees the real file's `Path(os.path.realpath(__file__))`
    line execute. This class imports the real modules directly so that line
    gets real coverage credit, same call as the tests above."""

    def test_telegram_bridge_real_module(self):
        """telegram-bridge.py has no hard import-time dependency on a live
        token (see tests/telegram-writeside-attachments.test.py), so it can
        be imported directly."""
        with tempfile.TemporaryDirectory() as tmp_ws, patch.dict(os.environ, {
            "CLAUDE_CONFIG_DIR": str(Path(tmp_ws) / "claude"),
            "SUTANDO_WORKSPACE": tmp_ws,
            "SUTANDO_TEST_MODE": "1",
            "TELEGRAM_BOT_TOKEN": "test-token-not-real",
        }):
            spec = importlib.util.spec_from_file_location(
                "telegrambridge_realcov", REPO / "src" / "telegram-bridge.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)

            mock_result = MagicMock(returncode=0, stdout="resolved via real module\n")
            with patch("subprocess.run", return_value=mock_result):
                result = mod._transcribe_via_skill("/tmp/voice.ogg")
            self.assertEqual(result, "resolved via real module")

    def test_slack_bridge_real_module(self):
        """slack-bridge.py's module-level `App(token=BOT_TOKEN)` hits the
        real Slack API at import time and raises without a valid token —
        stub slack_bolt the same way tests/slack-bridge-chunking.test.py
        does so the import is hermetic."""

        class _RecordingClient:
            def chat_postMessage(self, **kwargs):
                return {"ok": True}

            def files_upload_v2(self, **kwargs):
                return {"ok": True}

        class _FakeApp:
            def __init__(self, token=None):
                self.client = _RecordingClient()

            def _decorator(self, *a, **k):
                return lambda fn: fn

            event = message = command = action = shortcut = view = _decorator

        _bolt = types.ModuleType("slack_bolt")
        _bolt.App = _FakeApp
        _adapter = types.ModuleType("slack_bolt.adapter")
        _socket = types.ModuleType("slack_bolt.adapter.socket_mode")
        _socket.SocketModeHandler = type(
            "SocketModeHandler", (), {"__init__": lambda self, *a, **k: None})
        with tempfile.TemporaryDirectory() as tmp_ws:
            claude_dir = Path(tmp_ws) / "claude"
            access_file = claude_dir / "channels" / "slack" / "access.json"
            access_file.parent.mkdir(parents=True)
            access_file.write_text('{"allowFrom": []}')
            with patch.dict(sys.modules, {
                "slack_bolt": _bolt,
                "slack_bolt.adapter": _adapter,
                "slack_bolt.adapter.socket_mode": _socket,
            }), patch.dict(os.environ, {
                "CLAUDE_CONFIG_DIR": str(claude_dir),
                "SUTANDO_WORKSPACE": tmp_ws,
                "SUTANDO_TEST_MODE": "1",
                "SLACK_BOT_TOKEN": "xoxb-test-not-real",
                "SLACK_APP_TOKEN": "xapp-test-not-real",
            }):
                spec = importlib.util.spec_from_file_location(
                    "slackbridge_realcov", REPO / "src" / "slack-bridge.py")
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)

                mock_result = MagicMock(returncode=0, stdout="resolved via real module\n")
                with patch("subprocess.run", return_value=mock_result):
                    result = mod._transcribe_via_skill("/tmp/voice.m4a")
                self.assertEqual(result, "resolved via real module")


if __name__ == "__main__":
    unittest.main()
