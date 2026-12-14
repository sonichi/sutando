# image-generation

Generate images from a Sutando task by asking an image-capable chat agent in a room (then an ordered list
of fallback agents); editing images and Veo videos are available with the Gemini opt-in.

## Install

```bash
git clone https://github.com/sonichi/sutando.git
cd sutando
bash skills/install.sh
```

Or manually:
```bash
ln -s /path/to/sutando/skills/image-generation "$CLAUDE_CONFIG_DIR/skills/image-generation"
```

## What's included

- `scripts/generate.py` — prints one JSON line (`{"ok": true, "path": ...}` or
  `{"ok": false, "error": ..., "message": ..., "remedy": ...}`). Default backend: `room`.
- `scripts/room_agent.py` — posts the ask in the room, matches the agent's image reply, downloads
  it through `agent-room-ops`.
- Gemini backend (opt-in, `IMAGE_BACKEND=gemini`): image generation and editing over the Gemini
  REST API (standard library only); video through the `google-genai` SDK when it is installed.

## Usage

- "Generate an image of a sunset over mountains"
- "Edit this photo to replace the background"
- "Create a logo with a dark theme"
- "Make this image look like a watercolor painting"

The file is written under `<workspace>/results/media/` and attached to the reply.

## Requirements

- Default: `IMAGE_WRITER_ROOM` and `IMAGE_WRITER_AGENT` set (env or the manifest `config`), and the
  `agent-room-ops` skill. Without them the script reports `not_configured` (exit 2).
- Gemini opt-in only: a Gemini key: the managed key of a desktop install, or `GEMINI_API_KEY` / `GEMINI_VOICE_API_KEY`
  in the environment or `.env`. Without one the script reports `no_key` (exit 2).
- Optional: `Pillow` (input resizing, jpg/webp conversion); `google-genai` for `--video` only
  (reported as `sdk_missing` when absent).

## License

MIT

---

Built by [Sutando](https://github.com/sonichi/sutando) — a personal AI agent platform.
