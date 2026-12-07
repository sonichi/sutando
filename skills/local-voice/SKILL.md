---
name: local-voice
description: Prototype local voice backend for the voice agent (VAD, mlx-whisper, a text LLM, Kokoro) in place of Gemini Live. Opt-in through voice-agent.json; nothing changes unless it is enabled. Use when evaluating or measuring a Gemini-free voice path.
---

# local-voice (prototype)

A cascaded voice backend that plugs into the voice agent's existing session framework:

```
mic PCM16 16 kHz → stt_worker.py (webrtcvad endpointing → mlx-whisper large-v3-turbo)
                 → text LLM (Claude Code CLI by default, voice tools over MCP; or any OpenAI-compatible endpoint)
                 → tts_worker.py (Kokoro-82M, first clause early, then by sentence) → PCM16 24 kHz
```

`local-voice-transport.ts` implements bodhi's `LLMTransport` (text-response mode) and `TTSProvider`.
Design, measured latencies, gaps and the recommendation: `docs/local-voice-pipeline.md`.

## Turn it on

1. `bash skills/local-voice/scripts/setup.sh` — creates `<workspace>/venvs/voice-local`.
   TTS reuses the `local-tts` skill's venv (`<workspace>/venvs/tts`).
2. In `<workspace>/config/voice-agent.json` add:

   ```json
   "localPipeline": { "enabled": true }
   ```

   Optional keys: `llm` (`"claude"` default, or `"openai-compatible"` with `llmBaseUrl` and
   `llmModel`), `llmModel` (Claude alias, default `haiku`), `hangMs` (end-of-turn silence,
   default 300), `sttModel`, `ttsVoice`, `sttPython`, `ttsPython`.
3. Restart the voice agent. Remove the block (or set `enabled: false`) to return to Gemini Live.

## Measure it

```bash
python3 skills/local-voice/scripts/bench.py --runs 3 --hang-ms 300 --first-chunk clause \
  --stt-python <workspace>/venvs/voice-local/bin/python \
  --tts-python <workspace>/venvs/tts/bin/python  u1.wav u2.wav …
```

WAVs are 16 kHz mono 16-bit, e.g. `say -o u1.wav --data-format=LEI16@16000 "…"`.

A tool call end to end (spoken request → Claude calls a stub `test_echo` tool → the result is spoken):

```bash
npx tsx skills/local-voice/scripts/tool-roundtrip.ts --runs 3 --out /tmp/replies \
  --stt-python <workspace>/venvs/voice-local/bin/python \
  --tts-python <workspace>/venvs/tts/bin/python  echo.wav
```

## Not yet

Not yet run inside the live voice agent with a real client, there is no vision, barge-in is plain
VAD, and the phone path (8 kHz μ-law) is not wired. See the doc's Gaps section.
