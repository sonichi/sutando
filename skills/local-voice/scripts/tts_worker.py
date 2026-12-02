#!/usr/bin/env python3
"""Local Kokoro TTS worker for the local voice pipeline. JSON lines on stdin/stdout.

Runs in the local-tts venv (mlx-audio), never under the core's python. Keeps the model warm,
so each sentence costs only synthesis.

In:  {"op":"say","id":<int>,"text":".."}   {"op":"cancel"}   {"op":"quit"}
Out: {"ev":"ready","load_ms":..,"rate":24000}
     {"ev":"audio","id":..,"pcm":"<b64 s16le mono>","ms":..,"first_ms":<only on the first chunk>}
     {"ev":"done","id":..}   {"ev":"error","id":..,"message":".."}
"""
from __future__ import annotations

import argparse
import base64
import json
import queue
import sys
import threading
import time

_out_lock = threading.Lock()


def emit(obj: dict) -> None:
    with _out_lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--model", default="mlx-community/Kokoro-82M-bf16")
    p.add_argument("--voice", default="af_heart")
    p.add_argument("--lang", default="a")
    p.add_argument("--speed", type=float, default=1.0)
    args = p.parse_args()

    t0 = time.time()
    import numpy as np  # noqa: PLC0415
    from mlx_audio.tts.utils import load_model  # noqa: PLC0415

    model = load_model(args.model)
    rate = 24000
    for seg in model.generate(text="Ready.", voice=args.voice, speed=args.speed, lang_code=args.lang):
        rate = int(seg.sample_rate)
    emit({"ev": "ready", "load_ms": round((time.time() - t0) * 1000), "rate": rate})

    jobs: "queue.Queue[dict | None]" = queue.Queue()
    epoch = [0]  # bumped by cancel; a job started under an older epoch stops at its next segment

    def synth_loop() -> None:
        while (job := jobs.get()) is not None:
            my_epoch, rid, text = job["epoch"], job["id"], job["text"]
            if my_epoch != epoch[0]:
                continue
            s, first = time.time(), True
            try:
                for seg in model.generate(text=text, voice=args.voice, speed=args.speed, lang_code=args.lang):
                    if my_epoch != epoch[0]:
                        break
                    pcm = (np.clip(np.asarray(seg.audio, dtype=np.float32).reshape(-1), -1, 1) * 32767).astype("<i2")
                    out = {"ev": "audio", "id": rid, "pcm": base64.b64encode(pcm.tobytes()).decode(),
                           "ms": round(len(pcm) * 1000 / rate)}
                    if first:
                        out["first_ms"], first = round((time.time() - s) * 1000), False
                    emit(out)
            except Exception as e:  # noqa: BLE001 - report and keep serving
                emit({"ev": "error", "id": rid, "message": f"{type(e).__name__}: {e}"})
            emit({"ev": "done", "id": rid})

    threading.Thread(target=synth_loop, daemon=True).start()
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        op = msg.get("op")
        if op == "quit":
            break
        if op == "cancel":
            epoch[0] += 1
        elif op == "say" and str(msg.get("text") or "").strip():
            jobs.put({"epoch": epoch[0], "id": msg.get("id", 0), "text": str(msg["text"])})
    jobs.put(None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
