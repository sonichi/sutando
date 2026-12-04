# Local voice pipeline (prototype)

Status: draft, opt-in. Default behaviour is unchanged: the voice agent runs on Gemini Live unless
`<workspace>/config/voice-agent.json` sets `"localPipeline": { "enabled": true }`.

The question this answers: can a cascade that runs on the Mac (voice activity detection, Whisper,
a text model, Kokoro) take over from Gemini Live for the voice notch and, later, phone calls, and
what does it cost in latency, memory and features?

## Design

The voice agent does not talk to Gemini directly. It runs a bodhi `VoiceSession`, which owns the
client WebSocket, turn state, tool routing, barge-in and the conversation log, and talks to the
model through three seams:

| Seam | Gemini Live today | Local prototype |
|---|---|---|
| `transport: LLMTransport` | `GeminiLiveTransport` (audio in, audio out, server VAD, tools) | `LocalCascadeTransport`: audio in, **text** out, local VAD + STT, tools via the text model |
| `sttProvider` | Gemini's own input transcription | not used: the transport transcribes, so its transcript is the one the model answered |
| `ttsProvider` | none (native audio) | `LocalKokoroTTS` |

Because the session already supports a text-mode transport plus an external TTS provider (the
same path its OpenAI/Qwen transports and Cartesia/ElevenLabs TTS use), nothing above the seam
changes: tools, the relay agent, the task bridge, transcripts and the client protocol stay as they
are. The change to `src/voice-agent.ts` is eight lines that pass `transport` and `ttsProvider` when
the config block is on.

```
client mic (PCM16, 16 kHz, 20 ms frames)
  └─ LocalCascadeTransport.sendAudio
       └─ stt_worker.py  (Python, own venv, model kept warm)
            webrtcvad, 30 ms frames, aggressiveness 2
              start of speech: 3 voiced frames (90 ms) → onSpeechStarted (barge-in)
              end of turn: hangMs of silence (default 300 ms) → onUserSpeechStopped
            mlx-whisper large-v3-turbo on the whole utterance → transcript
  └─ TextLLM.stream(system, history, tools)            ← pluggable
       ClaudeCliLLM       the core's Claude Code CLI, one long-lived process via the Agent SDK (default);
                          the session's voice tools are its only tools, as an in-process MCP server
       OpenAICompatLLM    any /chat/completions endpoint (mlx_lm.server, Ollama, LM Studio), tools
  └─ onTextOutput deltas → VoiceSession → LocalKokoroTTS.synthesize
       SpeechChunker: first clause as soon as it is 24+ characters, then whole sentences
       tts_worker.py  (local-tts venv, Kokoro-82M via mlx-audio, model kept warm) → PCM16 24 kHz
```

Barge-in: the STT worker keeps running VAD while the assistant speaks. A start of speech fires
`onSpeechStarted` (the session cancels TTS and drops queued audio); if the model is still
generating, the transport also aborts it and fires `onInterrupted`. The Claude path sends the
CLI's `interrupt` control request.

Both workers are long-lived JSON-lines processes so a turn never pays a model load. Files:
`skills/local-voice/` (transport, workers, `bench.py`, `tool-roundtrip.ts`, `setup.sh`),
`tests/local-voice-transport.test.ts`.

### Tool calls on the Claude path

The Claude Code CLI only calls tools it knows, so the session's voice tools are handed to it as an
MCP server. `ClaudeCliLLM` runs the CLI through the Agent SDK (`@anthropic-ai/claude-agent-sdk`,
already a dependency) with `createSdkMcpServer`: the server lives in the voice agent's own process
and the SDK carries the MCP traffic over the CLI's control channel, so there is no extra process,
socket or port, and no new key (the CLI's own sign-in is used). The SDK was chosen over a stdio MCP
shim for that reason: a shim would be a second process plus an IPC channel back to the transport.

The CLI gets `tools: []` (no Bash, Read, Edit or any other built-in), `allowedTools` set to exactly
`mcp__voice__<name>` for each voice tool, `permissionMode: 'dontAsk'` (anything not pre-approved is
denied, never prompted), `strictMcpConfig` and no setting sources, so neither the user's MCP servers
nor any CLAUDE.md reach it. Each tool's input schema is its own zod object.

A tool call does not end the CLI's turn: the MCP handler waits. `stream()` yields the call and
returns, `LocalCascadeTransport` hands it to `VoiceSession` as usual, and the follow-up `stream()`,
whose history carries the result, resolves the handler and streams the rest of the same CLI turn.
So the transport's turn logic is unchanged, and the model sees a real tool result. If the user speaks while a
call is still pending (a result sent silently, late, or never), the pending call is answered
"not run: the user interrupted", the CLI turn is interrupted and drained unheard, and the new
utterance starts a fresh turn; a result that arrives after that reaches the model as a note in the
next user message. Barge-in mid-generation interrupts the CLI as before.

## Measurements

Machine: Apple M5, 16 GB. Test audio: six English utterances (1.8–3.9 s) made with macOS `say`,
16 kHz mono, played into the STT worker at real-time pace with 0.5 s lead-in and 2 s of trailing
silence, 3 runs each (n = 18). LLM: Claude Haiku through the Claude Code CLI, short voice system
prompt, no tools. All times are from the moment the last voiced sample was sent (the user stopped
talking). Harness: `skills/local-voice/scripts/bench.py`.

### Per stage, tuned (300 ms end-of-turn silence, first clause spoken early)

| Stage | median ms | p90 ms | min | max |
|---|---|---|---|---|
| VAD: end of speech → end of turn declared | 405 | 429 | 393 | 430 |
| STT: Whisper turbo on the utterance | 405 | 453 | 372 | 484 |
| LLM: first token (Claude Haiku via CLI) | 668 | 1627 | 586 | 2389 |
| LLM: first speakable chunk complete | 757 | 1930 | 600 | 2547 |
| TTS: first audio chunk synthesized (Kokoro) | 177 | 201 | 114 | 250 |
| **Total: end of speech → first audio out** | **1757** | **2929** | 1601 | 3527 |

### Same, untuned (500 ms silence, whole first sentence)

| Stage | median ms | p90 ms |
|---|---|---|
| VAD | 585 | 607 |
| STT | 451 | 498 |
| LLM first token | 681 | 762 |
| LLM first sentence | 879 | 954 |
| TTS first chunk | 560 | 814 |
| **Total** | **2500** | **2933** |

The two levers that mattered: a shorter end-of-turn silence (−180 ms, at the risk of cutting off a
slow speaker) and speaking the first clause instead of the first sentence (Kokoro's time to first
audio grows with the chunk: 177 ms for a clause, 560 ms for a sentence). The tail is the LLM: the
Claude API's first token ranged 0.6–2.4 s across runs.

STT accuracy on this set: 18/18 transcripts correct (one rendered "three" as "3"). `say` audio is
clean; real microphones, rooms and accents will be worse.

### Through the transport (the code the voice agent would run)

`LocalCascadeTransport` + `LocalKokoroTTS` driven the way `VoiceSession` drives them (two turns,
live Claude, the transport's own chunker):

| | Turn 1 ("How long … San Francisco to Los Angeles?") | Turn 2 (barge-in, "Okay, stop …") |
|---|---|---|
| STT | 541 ms | 509 ms |
| LLM first token | 1260 ms | 1532 ms |
| End of turn → first audio | 3160 ms | 2389 ms |
| Barge-in detected after speech onset | — | 85 ms |
| Audio from the interrupted reply after cancel | — | 0 chunks |

Turn 1 was slow because its first sentence had no clause break before 24 characters and ran to
10 s of audio, and because the CLI's first request on a new process pays prompt-cache creation.

### A tool call through the transport

`skills/local-voice/scripts/tool-roundtrip.ts`: a spoken request ("Please echo the word pineapple.",
macOS `say`, 16 kHz) played into `LocalCascadeTransport` + `LocalKokoroTTS` at real-time pace, live
Claude Haiku through the CLI, one stub tool `test_echo` that returns `Echo: <text>. Ticket <random
4 digits>.` (it touches nothing). The control is a question that needs no tool ("How far is the
moon from the earth?"). n = 5 each, times from end of speech.

| | tool request, median (range) | control, median (range) |
|---|---|---|
| Transcript back | 859 (759–922) | 756 (736–806) |
| Claude's tool call reaches the session | 1741 (1672–1915) | — |
| Follow-up first token after the tool result | 625 (579–686) | — |
| First token of the spoken answer | 2422 (2297–2494) | 1528 (1458–1922) |
| **First audio of the spoken answer** | **2650 (2575–2747)** | **2064 (1889–2300)** |

In every tool run Claude called `test_echo` with `{"text":"pineapple"}` and spoke the result,
e.g. "The echo came back as: Echo: pineapple. Ticket 8181." In a sixth run, transcribing the
synthesized reply audio with Whisper gave back that run's random ticket number, so what was spoken
carried the real tool result.
Claude never spoke before calling the tool.

The tool round trip adds about 0.6 s to first audio (2650 vs 2064 ms median): the follow-up is a
second model request (about 0.6 s to first token), and the model takes about 0.9 s from the
transcript to emit the call. With a real tool, its own run time comes on top; `work` only writes a
task file and returns.

### Memory (physical footprint, after warm-up)

| Process | Footprint |
|---|---|
| STT worker (webrtcvad + whisper-large-v3-turbo, MLX) | 2.3–2.4 GB |
| TTS worker (Kokoro-82M, MLX) | 0.7 GB |
| Claude Code CLI (stream-json) | 0.17 GB |
| **Total added** | **≈ 3.3 GB** |

Cold start: STT 2–5 s, TTS ~9 s (first load, then warm). A smaller Whisper (small/distil) would
cut the STT footprint by more than half; not measured here.

### Against Gemini Live

Not measured side by side: there is no Gemini key in this prototype's path, and the same synthetic
audio was not played into a Gemini session. What can be compared is the voice agent's own latency
log on this Mac: bodhi's per-turn `e2e` (end of user turn → first model audio), where the end of
turn is the client VAD firing after 512 ms of silence.

| | n | p10 | p50 | p90 |
|---|---|---|---|---|
| Gemini Live, turns without tools, from client-VAD end | 148 | 879 | 1475 | 4716 |
| Gemini Live, turns with tool calls | 128 | 593 | 2272 | 5443 |
| Local, tuned, from end-of-turn declared (total − VAD) | 18 | — | ~1350 | ~2500 |
| Local, tuned, from end of speech | 18 | — | 1757 | 2929 |
| Gemini Live, from end of speech (≈ e2e + 512 ms) | 148 | ~1390 | ~1990 | ~5230 |

Read with care: the Gemini numbers are real sessions (real mics, a long Sutando system prompt,
long conversations, the network as it was), the local numbers are clean synthetic audio, a short
prompt and (in these runs) no tools. The honest summary is that the local median is in the same range as Gemini
Live (not clearly worse), its tail is set by the text LLM's API, and Gemini's long tail (p90
≈ 4.7 s) is not something the cascade inherits.

## Gaps

- **Tool calls are proven with a stub, not `work`.** The MCP bridge carries the session's tools
  (see Design), and a spoken request led to a tool call and a spoken result, but only with a stub.
  `work`'s long description and background-result flow (a `still_in_progress` reply, then the
  result as a later user message) have not been run through it, nor has a long Sutando system
  prompt with every voice tool. Claude also sees the tools as `mcp__voice__<name>`; prompts that
  name a tool by its bare name worked here but were not tested at scale.
- **Agent SDK client.** The CLI now runs under the Agent SDK (it sets `CLAUDE_CODE_ENTRYPOINT=sdk-ts`)
  instead of a plain `claude -p`; whether that draws on a different usage allowance was not checked.
- **Barge-in quality.** Detection is fast (~85 ms) but it is plain VAD: any voiced sound interrupts,
  including a cough, a "mm-hm" backchannel, or the assistant's own voice if the client's echo
  cancellation lets it through. Gemini Live decides interruptions with the model. Silero VAD or a
  minimum-duration rule plus the client's AEC would be the next step.
- **No incremental STT.** Whisper runs once per utterance after end of turn (~0.4 s for a short
  sentence, growing with length). Streaming partials would let the LLM start earlier but compete
  for the GPU.
- **Endpointing is silence only.** A 300 ms gap ends the turn; a thinking pause mid-sentence will
  too. Gemini's endpointing is semantic.
- **Phone (8 kHz μ-law) is not wired.** `conversation-server.ts` has its own Gemini session. The
  transport would need μ-law decode and 8→16 kHz resampling in front of Whisper, which loses
  accuracy on narrowband audio, and Kokoro's 24 kHz output resampled down to 8 kHz.
- **No vision, no grounding.** `sendFile` is dropped (screen/camera frames), and there is no Google
  Search grounding.
- **Prosody.** Kokoro is one fixed voice reading text; Gemini's native audio carries tone and
  pacing. Sentence-by-sentence synthesis can also sound choppy at chunk joins.
- **Gemini is still elsewhere in the voice agent.** Startup asserts a Gemini key; the relay agent's
  request checks (being replaced by local rules in a sibling PR), the conversation summarizer and
  meeting transcription use Gemini. Sunsetting Gemini means replacing those too.
- **Not run inside the live voice agent.** The transport was exercised through a harness that
  drives it like `VoiceSession` does, not in a restarted voice agent with a real client.

## Recommendation

Keep this as an opt-in backend and do not make it the default yet. The latency case is better
than expected: a median of about 1.8 s from end of speech to first audio, in the same range as
Gemini Live on this Mac, with no audio leaving the machine except the text sent to the LLM. What
blocks a switch is function, not speed:

1. Tool calls on the Claude path are in (MCP bridge through the Agent SDK, no new key). Next:
   run it in the live voice agent with a real mic and the real `work` tool, and record a session
   as PR evidence.
2. Harden barge-in (Silero VAD, minimum speech duration, echo check) before anyone uses it
   hands-free.
3. Only then the phone path, with an accuracy check on 8 kHz audio.

Until step 1 is done in a live session, the local pipeline is a working prototype, not a replacement.
