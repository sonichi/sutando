#!/bin/bash
# Render text to speech with the local Kokoro-82M model; prints the mp3 path.
# Usage: synthesize.sh [--voice <name>] [--out <path>] [--model <id>] -- "text"
# Same flag shape and output contract as skills/gemini-tts and skills/openai-tts.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
PY="$(bash "$HERE/../../../scripts/sutando-config.sh" python-bin)" || exit 1
exec "$PY" "$HERE/local_tts.py" "$@"
