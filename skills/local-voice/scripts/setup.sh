#!/usr/bin/env bash
# Create the local-voice STT venv (webrtcvad + mlx-whisper) under the durable workspace.
# Kokoro TTS reuses the local-tts skill's venv (<workspace>/venvs/tts).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
ws="$(bash "$here/../../../scripts/sutando-config.sh" workspace)"
venv="$ws/venvs/voice-local"
if command -v uv >/dev/null 2>&1; then
  uv venv -q -p 3.12 "$venv"
  VIRTUAL_ENV="$venv" uv pip install -q mlx-whisper webrtcvad-wheels numpy
else
  python3 -m venv "$venv"
  "$venv/bin/pip" install -q mlx-whisper webrtcvad-wheels numpy
fi
"$venv/bin/python" -c "import mlx_whisper, webrtcvad; print('local-voice STT venv ready:', '$venv')"
