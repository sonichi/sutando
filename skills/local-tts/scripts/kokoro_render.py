"""Synthesize stdin text to a 16-bit mono WAV with Kokoro via mlx-audio.

Runs inside the local-tts venv (see local_tts.py), never under the core's python.
"""
from __future__ import annotations

import argparse
import sys
import wave


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--model", required=True)
    p.add_argument("--voice", required=True)
    p.add_argument("--lang", required=True)
    p.add_argument("--speed", type=float, default=1.0)
    p.add_argument("--wav", required=True)
    args = p.parse_args()
    text = sys.stdin.read().strip()
    if not text:
        print("no text on stdin", file=sys.stderr)
        return 2

    import numpy as np
    from mlx_audio.tts.utils import load_model

    model = load_model(args.model)
    chunks, rate = [], None
    for seg in model.generate(text=text, voice=args.voice, speed=args.speed,
                              lang_code=args.lang):
        chunks.append(np.asarray(seg.audio, dtype=np.float32).reshape(-1))
        rate = seg.sample_rate
    if not chunks or rate is None:
        print("model produced no audio", file=sys.stderr)
        return 1
    pcm = (np.clip(np.concatenate(chunks), -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(args.wav, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(rate))
        w.writeframes(pcm.tobytes())
    return 0


if __name__ == "__main__":
    sys.exit(main())
