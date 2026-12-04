---
name: image-generation
description: "Generate an image from a prompt by asking the owner's image-capable chat agent in a configured room (then an ordered list of fallback agents, one at a time, if it does not answer in time) and attach the file to the reply; with the Gemini opt-in, also edit an image or make a short Veo video. Use when the owner asks for a picture, logo, hero image, mockup, illustration, edited photo, or a short video clip."
---

# Image and video generation

`scripts/generate.py` makes an image (or a video) from a prompt and prints **one JSON line** on
stdout. Never run `pip` for this skill. It has two backends:

- **room (default).** The ask is posted in `IMAGE_WRITER_ROOM` with `IMAGE_WRITER_AGENT`'s mxid in
  the body (that is what triggers it), asking it to answer as a reply to that message. The script
  polls the room for that agent's image event. An image that replies to or is threaded on this
  request's own ask (any of its asks once fallbacks are asked) always counts. Agents often upload
  the image standalone and then reply to the ask in text; such an untied image counts only when it
  is unambiguous: no other message mentioning that agent (from anyone) sits between this ask and
  the image, or the agent's next message replies to this ask and no other ask to it is still
  open. An ask to that agent posted up to `IMAGE_DEADLINE_S` before this one that is still open
  also blocks an untied image (it may be that request's answer); an older mention cannot block.
  An ask stays open until the agent ties an image to it or it is older than `IMAGE_DEADLINE_S`; a
  text reply never closes it, since wording like "error, retrying now" or "sorry, on it" cannot be
  read reliably. The cost: after an agent refuses another request in text, a standalone image for
  this one is not taken until that request ages out of the window (a tied image still works, and
  the run may end in `no_image` meanwhile). An image tied to another request's ask never counts. While a concurrent ask to the
  same agent is open, an untied image is not taken; if no tied one arrives by the deadline the
  result is `no_image`, saying so. It downloads the image
  through `agent-room-ops` (`room_ops.py fetch`, as this agent) and saves it under `results/media`.
  If no image arrives within `IMAGE_PRIMARY_WAIT_S`, the next agent in `IMAGE_FALLBACK_AGENT` (a
  comma-separated, ordered list) is asked, once each, each with the same wait. A late image from any
  agent already asked still counts. `IMAGE_DEADLINE_S` bounds the whole run, so it can end before
  the later fallbacks are reached. Text to image only.
- **gemini (opt-in only).** `IMAGE_BACKEND=gemini` or `--backend gemini`: the Gemini REST API with
  the standard library, the key from the credential resolver (`gemini-image`: the managed key of a
  desktop install, else `GEMINI_API_KEY` / `GEMINI_VOICE_API_KEY`). Editing an image (`--input`)
  and video (`--video`, needs `google-genai`) exist only here. `Pillow` is optional (input
  resizing, jpg/webp conversion).

## Configure

Config is read CLI > env > this skill's `manifest.json` `config` block. Nothing account-specific is
shipped: the room and agents are empty until the owner sets them.

| key | default | meaning |
|---|---|---|
| `IMAGE_BACKEND` | `room` | `room` or `gemini` |
| `IMAGE_WRITER_ROOM` | empty | room id where the image agent takes asks; this agent must be able to post and read there |
| `IMAGE_WRITER_AGENT` | empty | mxid of the image-capable agent asked first |
| `IMAGE_FALLBACK_AGENT` | empty | comma-separated mxids, asked one at a time in this order, each once, when no image has arrived in time; empty for none |
| `IMAGE_PRIMARY_WAIT_S` | `300` | seconds each agent gets before the next fallback is asked |
| `IMAGE_DEADLINE_S` | `600` | total seconds for the whole run |
| `IMAGE_ROOM_OPS` | empty | path to `room_ops.py` when it is not in the `agent-room-ops` skill beside this one |
| `IMAGE_MODEL` / `VIDEO_MODEL` | see manifest | Gemini models (opt-in backend) |

The room path can take minutes: run it in the background (not a long foreground wait) and deliver
when it returns.

### Which identity posts the ask

The ask and the reads go through `room_ops.py`, which takes its server and credential from
`GATEWAY_URL` / `GATEWAY_TOKEN` (then `RELAY_*`, `REMOTE_TASK_TOKEN`). It does not read
`AG2_REMOTE_TOKEN` from the environment. So a script that must post as a specific identity (an agent
that is a member of `IMAGE_WRITER_ROOM`) passes that identity's connection explicitly:

```bash
GATEWAY_URL='<relay URL of that identity>' GATEWAY_TOKEN='<secret of that identity>' \
  python3 "$G" --prompt "..."
```

Without them `room_ops` falls back to whatever credential it finds, which may point at a different
or retired server. A retired server answers HTTP 410 ("realm closed"); the script then returns
`room_error` whose remedy names `GATEWAY_URL` / `GATEWAY_TOKEN`.

## Run it

```bash
G="<this skill's directory>/scripts/generate.py"
python3 "$G" --prompt "A flat-design mascot for a note-taking app, teal and cream"     # text-to-image
python3 "$G" --prompt "A cute robot" --output "<workspace>/results/media/robot.png"     # explicit path
python3 "$G" --backend gemini --input photo.jpg --prompt "Replace the background"       # edit (Gemini opt-in)
python3 "$G" --backend gemini --video --prompt "A city timelapse" [--aspect 9:16]       # video (Gemini + SDK)
```

Output lands at `<workspace>/results/media/generated-<ts>.png` (the posted format's own extension
when the agent sends a jpg/webp/gif; `.mp4` for video). With `--output`, a file whose extension differs
from the received format is converted (Pillow if installed, else `sips` on macOS); if neither can,
it is saved under the received format's extension and the JSON `path` says so., which is inside
the attachment allowlist, so the file can be sent as-is. `--model` overrides `IMAGE_MODEL` /
`VIDEO_MODEL` (env, then this skill's `manifest.json` `config`).

## Read the result

stdout is exactly one JSON line; progress goes to stderr.

| line | exit | what to do |
|---|---|---|
| `{"ok": true, "path": "...", "model": "...", "note"?: "..."}` | 0 | deliver the file (below); `model` is `room-agent:<mxid>` on the room path |
| `{"ok": false, "error": "not_configured", ...}` | 2 | say the not-configured message, verbatim, and stop |
| `{"ok": false, "error": "unsupported", ...}` | 2 | say editing and video need the Gemini opt-in; offer a new image from a prompt |
| `{"ok": false, "error": "no_reply", ...}` | 1 | say no image agent answered in time; offer to try later |
| `{"ok": false, "error": "room_error", "message": ...}` | 1 | say the room could not be used: <message>; stop |
| `{"ok": false, "error": "no_key", ...}` | 2 | say the no-key message, verbatim, and stop |
| `{"ok": false, "error": "refused", "message": ...}` | 1 | say it was declined; offer a reworded prompt |
| `{"ok": false, "error": "no_image", "message": ...}` | 1 | say what the model answered instead; offer a more concrete prompt |
| `{"ok": false, "error": "api_error", "message": ...}` | 1 | say it failed on Google's side; one retry at most, then stop |
| `{"ok": false, "error": "sdk_missing", ...}` (video) | 2 | say the SDK is missing; offer an image instead |
| `{"ok": false, "error": "bad_input", ...}` | 2 | fix the input path; ask for the image again |

Every failure line carries a `remedy`; say it. Never imply an image exists when `ok` is false.

## Deliver the image

The reply that carries the picture has the `[file: <path>]` marker **on its own line**, with the
`path` from the JSON, and one short line of text:

```
Here's the mascot.
[file: /Users/…/workspace/results/media/generated-1789000000000.png]
```

In a task result this goes in the result file; in a direct reply, in the message. A generated
image goes where it was asked (it is your own work, not private data): the room the request came
from, or the DM when that is where it was asked.

## Send it to a different AG2 Space room or DM

A picture for the room or DM the request came from goes with `[file:]` (above). Only a picture for
another room ("send the boba tea picture to our AG2 Space DM") uses the upload script with `--post`,
because the bridge uploads `[file:]` only to the task's own room. A voice task carries every room's
id in its "known to the voice assistant" block: take the id from there, never `room_list`. The DM
with a person is the two-member room named after the two of you ("Maddy-susan"); only when the block
is missing, `room_list` then `room_inspect`. `posted: true` with an `event_id` means the chat message
exists; a read of that event is the check. The script lives in the ag2space-voice skill, so this
needs that skill installed.

```bash
U="<repo>/skills/ag2space-voice/scripts/upload-media.ts"
npx tsx "$U" --room '<room id>' --file "<path>" --name boba-tea.jpg --post
```

## Put it into a project

When the picture belongs in a LaTeX/Typst project ("add figure 3, a pineapple"), upload it from disk
with the upload script, without `--post` (it is filed on the Media page, not sent into the chat). **Never pass the image's base64 through a tool call
yourself** (`room.media.upload` by hand): writing tens of thousands of characters takes minutes
and corrupts the bytes.

```bash
U="<repo>/skills/ag2space-voice/scripts/upload-media.ts"
npx tsx "$U" --room '<room id>' --file "<path from generate.py>" --name pineapple.jpg --folder <project folder id>
```

It prints one JSON line: `{"ok": true, "name", "file_id", "mxc", "sha256", ...}`. The type comes from
the bytes, so the extension in `name` may change (a JPEG is filed as `.jpg`). With `--folder`, the
image is filed in that project folder, where Typst's `#image("<name>")` and LaTeX's
`\includegraphics{<name>}` find it. Then change the file with `room.commons.changes.apply` to
reference that `name`, and compile once (`room.commons.typst.compile` or `latex.compile`, passing
the folder's media) to check the build. `{"ok": false, "error": "needs_approval"}` means the room
requires an approval first: say so. `not_allowed` means the file is outside the attachment allowlist
(generated images in `results/media` are inside it); any other error carries `detail`, say it. An
error that still has `posted: true` means the picture is already in the chat: do not post it again.

## What to say when it fails (verbatim)

- `not_configured`: "I can't generate images on this install yet: no image agent is set up. Set
  IMAGE_WRITER_ROOM and IMAGE_WRITER_AGENT for the image-generation skill (a room your image-capable
  agent is in, and its id), or opt in to Gemini with IMAGE_BACKEND=gemini."
- `unsupported`: "Editing an image and making a video need the Gemini opt-in (IMAGE_BACKEND=gemini).
  I can make a new image from a description instead."
- `no_reply`: "The image agent didn't post an image in time: <message>. I can try again later."
- `room_error`: "I couldn't use the image room: <message>." When the remedy says the room tool is
  pointed at a closed server, say that and the remedy; do not retry.
- `no_key` (Gemini opt-in): "I can't generate images on this install yet: there is no Gemini key for image
  generation. Add one in Agent settings → Agent → Gemini API, or ask again once your plan
  includes the managed key."
- `refused`: "Gemini declined to generate that image: <message>. I can try a reworded prompt
  (no real people's faces, no copyrighted characters)."
- `no_image`: "<Gemini or the image agent> answered with text instead of an image: <message>. Want me to try a more
  concrete description?"
- `quota`: "I can't generate images with the current Gemini key: Google says it has no image quota
  (a free-tier key has 0 image requests per day). Enable billing on that key's Google Cloud project,
  or switch to the managed key in Agent settings → Agent → Gemini API." Say which key it was when
  the message names it; never retry a quota error.
- `api_error`: "Image generation failed on Google's side: <message>. I can try once more in a moment."
- `sdk_missing` (video only): "I can't generate videos on this install: the google-genai package
  is not installed. Run `pip3 install google-genai` on this machine, or I can make an image instead."

State the blocker in one line, name what unblocks it, and stop; no silent retries.

## Notes

- Video generation takes 1-3 minutes (polled every 10 s); Google keeps generated videos for 2 days.
- For image editing, be explicit: "keep the subject unchanged, only modify the background".
- Output format follows the `--output` extension when Pillow can convert; otherwise the returned
  format is kept under its own extension, never mislabelled. Maximum input image size ~20 MB.
- Options: `--prompt` (required), `--input` (repeatable), `--output`, `--model`, `--video`,
  `--aspect` (16:9 default, 9:16), `--quality` (jpg/webp, default 90).
