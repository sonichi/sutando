---
name: local-tts
description: "Render text to mp3 on this Mac with the local Kokoro-82M model (mlx-audio, Apple Silicon). No API key and no per-call cost. The default text-to-speech for Sutando: video narration, demo voiceovers, audio notes, the voice-agent test harness."
user-invocable: true
---

# Local TTS (Kokoro-82M)

Synthesizes speech on-device with [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M) through
`mlx-audio` (`mlx-community/Kokoro-82M-bf16`). This is Sutando's default text-to-speech; the cloud
skills `gemini-tts` and `openai-tts` run only when a caller chooses them explicitly.

**Usage**: `/local-tts [text]`

ARGUMENTS: $ARGUMENTS

## Contract

Same flags and output as `gemini-tts` / `openai-tts`: prints the path of the file it wrote.

```bash
bash "$SKILL_DIR/scripts/synthesize.sh" -- "Hello, this is Sutando."
bash "$SKILL_DIR/scripts/synthesize.sh" --voice am_michael --out /tmp/intro.mp3 -- "Hi."
```

Default output: `<workspace>/results/local-tts-{epoch}.mp3`. An `--out` ending in `.wav` skips
the mp3 encode. Without `ffmpeg` it writes a `.wav` next to the requested path, warns, and prints
that path.

## Config

`manifest.json` `config`, overridable by env, then by CLI flag (`skills/MANIFEST.md`):

| Key | Default | Flag |
|---|---|---|
| `LOCAL_TTS_MODEL` | `mlx-community/Kokoro-82M-bf16` | `--model` |
| `LOCAL_TTS_VOICE` | `af_heart` | `--voice` |
| `LOCAL_TTS_LANG` | `a` (American English; `b` British) | `--lang` |
| `LOCAL_TTS_SPEED` | `1.0` | `--speed` |
| `LOCAL_TTS_VENV` | empty = `<workspace>/venvs/tts` | — |

Voices: `af_heart`, `af_bella`, `am_michael`, `am_fenrir`, `bf_emma`, `bm_george`, … (the
`voices/` folder of the model repo). Kokoro speaks about 175 words a minute at speed 1.0.

## First run

The model runs in its own venv, never under the core's python and never in the engine tree. The
first call creates `<workspace>/venvs/tts` (with `uv` when present, else Python 3.10–3.13 `venv`)
and installs pinned `mlx-audio`, `misaki[en]` and spaCy's `en_core_web_sm`, about 1.3 GB; the
Kokoro weights (about 350 MB) download to the Hugging Face cache on first synthesis. Later calls
take a few seconds. Concurrent first calls wait on one install.

Apple Silicon only. On any other host the skill exits 1 and names the cloud skills to choose
instead; it never falls back to a cloud provider by itself.

## If Invoked As A Slash Command

If ARGUMENTS is empty, ask the user for the text. Otherwise:

```bash
bash "$SKILL_DIR/scripts/synthesize.sh" -- "$ARGUMENTS"
```
