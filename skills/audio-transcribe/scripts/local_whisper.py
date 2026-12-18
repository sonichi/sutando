#!/usr/bin/env python3
"""Local Whisper transcription worker. Runs inside the skill's own venv, never the caller's python.

Usage:
    python local_whisper.py transcribe <engine> <model> <audio_file>
    python local_whisper.py warm <engine> <model>

<engine> is "mlx" (mlx-whisper, Apple Silicon) or "faster-whisper" (CPU/CUDA elsewhere).
Prints the transcript to stdout and exits 0; on any failure exits 1 with the reason on stderr.
Audio is decoded with PyAV, so no ffmpeg binary is needed on PATH.
"""
from __future__ import annotations

import sys
from typing import Any

SAMPLE_RATE = 16000


def load_audio(path: str) -> Any:
    """Decode any container PyAV reads into 16 kHz mono float32 samples."""
    import av  # noqa: PLC0415 - only present inside the skill's venv
    import numpy as np  # noqa: PLC0415

    chunks = []
    with av.open(path) as container:
        resampler = av.AudioResampler(format="flt", layout="mono", rate=SAMPLE_RATE)
        for frame in container.decode(audio=0):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1))
    if not chunks:
        raise ValueError("no audio samples decoded")
    return np.concatenate(chunks).astype(np.float32)


def transcribe(engine: str, model: str, path: str) -> str:
    audio = load_audio(path)
    if engine == "mlx":
        import mlx_whisper  # noqa: PLC0415

        result = mlx_whisper.transcribe(audio, path_or_hf_repo=model, verbose=None)
        return str(result.get("text") or "").strip()
    if engine == "faster-whisper":
        from faster_whisper import WhisperModel  # noqa: PLC0415

        segments, _info = WhisperModel(model, device="auto", compute_type="int8").transcribe(audio)
        return " ".join(seg.text.strip() for seg in segments).strip()
    raise ValueError(f"unknown engine {engine!r}")


def warm(engine: str, model: str) -> None:
    """Download the weights and run one pass on silence, so the first voice note pays neither."""
    import numpy as np  # noqa: PLC0415

    silence = np.zeros(SAMPLE_RATE, dtype=np.float32)
    if engine == "mlx":
        import mlx_whisper  # noqa: PLC0415

        mlx_whisper.transcribe(silence, path_or_hf_repo=model, verbose=None)
    elif engine == "faster-whisper":
        from faster_whisper import WhisperModel  # noqa: PLC0415

        list(WhisperModel(model, device="auto", compute_type="int8").transcribe(silence)[0])
    else:
        raise ValueError(f"unknown engine {engine!r}")


def main(argv: list) -> int:
    try:
        if len(argv) == 5 and argv[1] == "transcribe":
            text = transcribe(argv[2], argv[3], argv[4])
            if not text:
                print("[local-whisper] empty transcript", file=sys.stderr)
                return 1
            print(text)
            return 0
        if len(argv) == 4 and argv[1] == "warm":
            warm(argv[2], argv[3])
            return 0
    except Exception as e:  # noqa: BLE001 - any worker fault is one non-zero exit
        print(f"[local-whisper] {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(__doc__, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
