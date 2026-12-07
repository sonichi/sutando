#!/usr/bin/env python3
"""Local VAD + Whisper worker for the local voice pipeline. JSON lines on stdin/stdout.

Runs in its own venv (webrtcvad-wheels + mlx-whisper), never under the core's python.

In:  {"op":"audio","pcm":"<b64 s16le mono 16 kHz>"}   {"op":"reset"}   {"op":"quit"}
Out: {"ev":"ready","load_ms":..}
     {"ev":"speech_start","t":<epoch s>}
     {"ev":"speech_end","t":<epoch s>,"voiced_end":<epoch s>,"audio_ms":..}
     {"ev":"transcript","text":"..","stt_ms":..,"t":<epoch s>}
     {"ev":"error","message":".."}
"""
from __future__ import annotations

import argparse
import base64
import json
import queue
import sys
import threading
import time

RATE = 16000
FRAME_MS = 30
FRAME_BYTES = RATE * FRAME_MS // 1000 * 2

_out_lock = threading.Lock()


def emit(obj: dict) -> None:
    with _out_lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()


class Endpointer:
    """webrtcvad frames -> utterances. Start after `start_frames` voiced frames, end after `hang_ms` of silence."""

    def __init__(self, aggressiveness: int, hang_ms: int, start_frames: int = 3, preroll_ms: int = 300):
        import webrtcvad  # noqa: PLC0415 - only inside the worker venv

        self.vad = webrtcvad.Vad(aggressiveness)
        self.hang_frames = max(1, hang_ms // FRAME_MS)
        self.start_frames = start_frames
        self.preroll = max(1, preroll_ms // FRAME_MS)
        self.buf = b""
        self.reset()

    def reset(self) -> None:
        self.in_speech = False
        self.voiced_run = 0
        self.silent_run = 0
        self.frames: list[bytes] = []
        self.last_voiced_t = 0.0

    def feed(self, pcm: bytes):
        """Yield ("start", None) / ("end", utterance_bytes) as boundaries are crossed."""
        self.buf += pcm
        while len(self.buf) >= FRAME_BYTES:
            frame, self.buf = self.buf[:FRAME_BYTES], self.buf[FRAME_BYTES:]
            voiced = self.vad.is_speech(frame, RATE)
            now = time.time()
            if not self.in_speech:
                self.frames.append(frame)
                self.frames = self.frames[-(self.preroll + self.start_frames):]
                self.voiced_run = self.voiced_run + 1 if voiced else 0
                if self.voiced_run >= self.start_frames:
                    self.in_speech, self.silent_run, self.last_voiced_t = True, 0, now
                    yield "start", None
                continue
            self.frames.append(frame)
            if voiced:
                self.silent_run, self.last_voiced_t = 0, now
            else:
                self.silent_run += 1
                if self.silent_run >= self.hang_frames:
                    utt = b"".join(self.frames[: len(self.frames) - self.silent_run + 2])
                    voiced_end = self.last_voiced_t
                    self.reset()
                    yield "end", (utt, voiced_end)


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--model", default="mlx-community/whisper-large-v3-turbo")
    p.add_argument("--language", default="en")
    p.add_argument("--vad-aggressiveness", type=int, default=2)
    p.add_argument("--hang-ms", type=int, default=500)
    args = p.parse_args()

    t0 = time.time()
    import mlx_whisper  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415

    def transcribe(pcm: bytes) -> str:
        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        r = mlx_whisper.transcribe(audio, path_or_hf_repo=args.model, language=args.language,
                                   verbose=None, condition_on_previous_text=False)
        return str(r.get("text") or "").strip()

    transcribe(b"\0\0" * RATE)  # load weights + compile kernels before the first turn
    ep = Endpointer(args.vad_aggressiveness, args.hang_ms)
    emit({"ev": "ready", "load_ms": round((time.time() - t0) * 1000)})

    jobs: "queue.Queue[tuple[bytes, float] | None]" = queue.Queue()

    def stt_loop() -> None:
        while (job := jobs.get()) is not None:
            utt, _ = job
            s = time.time()
            try:
                text = transcribe(utt)
            except Exception as e:  # noqa: BLE001 - report and keep serving
                emit({"ev": "error", "message": f"{type(e).__name__}: {e}"})
                continue
            emit({"ev": "transcript", "text": text, "stt_ms": round((time.time() - s) * 1000), "t": time.time()})

    threading.Thread(target=stt_loop, daemon=True).start()
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        op = msg.get("op")
        if op == "quit":
            break
        if op == "reset":
            ep.reset()
            ep.buf = b""
            continue
        if op != "audio":
            continue
        for kind, payload in ep.feed(base64.b64decode(msg.get("pcm") or "")):
            if kind == "start":
                emit({"ev": "speech_start", "t": time.time()})
            else:
                utt, voiced_end = payload
                emit({"ev": "speech_end", "t": time.time(), "voiced_end": voiced_end,
                      "audio_ms": len(utt) * 1000 // (RATE * 2)})
                jobs.put((utt, voiced_end))
    jobs.put(None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
