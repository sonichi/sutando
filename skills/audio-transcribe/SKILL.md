---
name: audio-transcribe
description: Transcribes audio files and voice notes to text with a local Whisper model (mlx-whisper on Apple Silicon, faster-whisper elsewhere); Gemini only when explicitly configured. Integrates with Slack, Discord, and Telegram bridges so voice clips surface as readable text in tasks.
---

# audio-transcribe

Transcribes audio files (voice notes, clips) to text on this machine with a
local Whisper model. Used by the Slack, Discord, and Telegram bridges to surface
voice-note content in task bodies so the core agent can act on the words instead
of a bare file path. Audio does not leave the machine unless Gemini is configured.

## How it works

```
skills/audio-transcribe/scripts/transcribe.py <audio_file_path>
skills/audio-transcribe/scripts/transcribe.py --setup
```

Prints the transcript to stdout and exits 0 on success. Exits 1 with no stdout on
any failure (unsupported format, engine not installed yet, decode or model error),
with the reason on stderr.

- **Engine.** Apple Silicon Macs use `mlx-whisper` with
  `mlx-community/whisper-large-v3-turbo`; every other host uses `faster-whisper`
  (CPU, int8) with the `small` model. Audio is decoded with PyAV, so no `ffmpeg`
  binary is needed.
- **Where it lives.** The engine is installed into its own venv at
  `<workspace>/venvs/stt`, never under the engine checkout (which an app update
  replaces). `transcribe.py` itself stays standard-library only and runs the
  worker `scripts/local_whisper.py` with that venv's python.
  The ready marker records the base Python the venv was built from (path and
  version). When an app update moves or upgrades that Python, the venv counts as
  not ready and the next setup rebuilds it with `-m venv --clear`.
- **First run.** The first voice note finds no venv, starts the install in the
  background and gets no transcript (the bridge falls back to
  `[File attached: …]`). The install creates the venv, installs the engine
  (about 1.3 GB on Apple Silicon), downloads the model into the Hugging Face cache
  (`~/.cache/huggingface`, about 1.6 GB for large-v3-turbo) and runs one pass on
  silence. That takes about a minute on a fast connection; later voice notes are
  transcribed locally. Progress goes to `<workspace>/logs/audio-transcribe-setup.log`.
  Run `transcribe.py --setup` to do it in the foreground instead.
  Only one install runs at a time: it holds an OS file lock (flock, or
  msvcrt on Windows) that is released when the installer exits, so an
  installer that died never blocks the next one. Each install step is capped
  at 30 minutes. After a failed install, voice notes
  do not start another one for an hour; `transcribe.py --setup` retries at once.
- **Latency.** On an Apple Silicon Mac a short note takes about 2–3 s end to end
  once warm; the first call after setup is slower (about 10 s). A local call is
  capped at 20 s, under the bridges' 25 s limit.

## Config

Declared in `manifest.json` `config`; an environment variable of the same name
overrides it (`skills/MANIFEST.md`).

| Key | Default | Meaning |
|---|---|---|
| `AUDIO_TRANSCRIBE_BACKEND` | `local` | `local` or `gemini` (the previous behaviour, Gemini only) |
| `AUDIO_TRANSCRIBE_GEMINI_FALLBACK` | `off` | `on` tries Gemini when local transcription fails |
| `AUDIO_TRANSCRIBE_MLX_MODEL` | `mlx-community/whisper-large-v3-turbo` | Hugging Face repo used on Apple Silicon |
| `AUDIO_TRANSCRIBE_FASTER_WHISPER_MODEL` | `small` | faster-whisper model used elsewhere |

Changing a model reruns the setup on the next voice note.

With the default config Gemini is never called: a local failure is reported on
stderr and the call exits 1.

## Gemini (opt-in)

With `AUDIO_TRANSCRIBE_BACKEND=gemini`, or as the fallback, the file is sent
inline to Gemini's generateContent endpoint. Key resolution order:

1. `GEMINI_API_KEY` or `GOOGLE_API_KEY` in the process environment
2. `<workspace>/.env` (resolved via `resolve_workspace()`)
3. `$CLAUDE_CONFIG_DIR/channels/slack/.env`
4. `$CLAUDE_CONFIG_DIR/channels/discord/.env`
5. `$CLAUDE_CONFIG_DIR/channels/telegram/.env`

## Supported formats

`.m4a` (Slack voice clips), `.mp3`, `.ogg`, `.oga`, `.opus`, `.wav`, `.webm`,
`.aac`, `.flac`, `.mp4`

## Bridge integration

Each bridge calls `_transcribe_via_skill(local_path)` after downloading a file.
The helper locates the skill script relative to `src/` (or the app bundle), runs
it, and returns the transcript string or `None`. The bridge then appends either:
- `[Voice transcript: <text>]` — when transcription succeeds
- `[File attached: /path]` — when skill is absent or transcription fails

**Fail-open design.** A failed transcription never blocks the task — the
`[File attached: /path]` line still goes through so the agent can at least see
a file was sent.

## Removing the skill

Delete `skills/audio-transcribe/` — all three bridges fall back to `[File attached:]`
automatically. Core services are unaffected. To reclaim disk space, also delete
`<workspace>/venvs/stt` and the model from the Hugging Face cache.
