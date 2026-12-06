#!/usr/bin/env python3
"""Measure the local voice pipeline stage by stage on this machine.

Plays each WAV (16 kHz mono s16le) into the STT worker at real-time pace, followed by trailing
silence, then sends the transcript to the LLM and the first sentence of its answer to the TTS
worker. Times are taken from the moment the last voiced sample of the WAV was sent (the user
stopped speaking) to:
  vad    - the endpointer declares the utterance over (includes the configured hangover)
  stt    - the transcript is back
  llm    - the LLM's first text token
  sent   - the LLM's first complete sentence
  tts    - the first audio chunk of that sentence is synthesized (= first audio out)

Usage: bench.py --stt-python P --tts-python P [--llm claude|openai] [--runs N] WAV...
Runs with the system python (stdlib only); workers run in their own venvs.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import wave
from pathlib import Path
from queue import Empty, Queue

HERE = Path(__file__).resolve().parent
SYSTEM = ("You are a voice assistant. Answer in one or two short spoken sentences. "
          "No markdown, no lists. If you do not have access to the user's data, say so briefly.")
SENTENCE_END = re.compile(r"[.!?](\s|$)")
CLAUSE_END = re.compile(r"[.!?,;:](\s|$)")


class Worker:
    def __init__(self, argv: list[str], name: str):
        self.name = name
        self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self.q: Queue = Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.p.stdout:
            try:
                self.q.put((time.time(), json.loads(line)))
            except ValueError:
                pass

    def send(self, obj: dict) -> None:
        self.p.stdin.write(json.dumps(obj) + "\n")
        self.p.stdin.flush()

    def wait(self, ev: str, timeout: float = 600, **match):
        end = time.time() + timeout
        while time.time() < end:
            try:
                t, m = self.q.get(timeout=max(0.01, end - time.time()))
            except Empty:
                break
            if m.get("ev") == ev and all(m.get(k) == v for k, v in match.items()):
                return t, m
            if m.get("ev") == "error":
                raise RuntimeError(f"{self.name}: {m.get('message')}")
        raise TimeoutError(f"{self.name}: no {ev} within {timeout}s")

    def close(self) -> None:
        try:
            self.send({"op": "quit"})
            self.p.wait(timeout=10)
        except Exception:  # noqa: BLE001
            self.p.kill()


def footprint_mb(pid: int) -> float | None:
    """Physical footprint (includes Metal/unified-memory allocations RSS can miss)."""
    try:
        out = subprocess.run(["footprint", str(pid)], capture_output=True, text=True, timeout=30).stdout
    except Exception:  # noqa: BLE001
        return None
    m = re.search(r"Footprint:\s*([\d.]+)\s*(KB|MB|GB)", out)
    if not m:
        return None
    return float(m.group(1)) * {"KB": 1 / 1024, "MB": 1, "GB": 1024}[m.group(2)]


def rss_mb(pid: int) -> float:
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True).stdout
    return int(out.strip() or 0) / 1024


class ClaudeLLM:
    """The core's own Claude Code CLI, kept alive in stream-json mode so a turn pays no process start."""

    def __init__(self, model: str):
        self.cwd = tempfile.mkdtemp(prefix="voice-llm-")
        argv = ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose", "--include-partial-messages", "--model", model, "--tools", "",
                "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands",
                "--no-session-persistence", "--system-prompt", SYSTEM]
        self.w = Worker(argv, "claude")

    def stream(self, text: str):
        self.w.send({"type": "user", "message": {"role": "user", "content": text}})
        while True:
            t, m = self.w.q.get(timeout=120)
            if m.get("type") == "stream_event":
                d = (m.get("event") or {}).get("delta") or {}
                if d.get("type") == "text_delta" and d.get("text"):
                    yield t, d["text"]
            elif m.get("type") == "result":
                return

    def close(self) -> None:
        self.w.p.stdin.close()
        try:
            self.w.p.wait(timeout=10)
        except Exception:  # noqa: BLE001
            self.w.p.kill()


class OpenAICompatLLM:
    """Any OpenAI-compatible chat endpoint (mlx_lm.server, Ollama, LM Studio)."""

    def __init__(self, base_url: str, model: str):
        self.url, self.model = base_url.rstrip("/") + "/chat/completions", model

    def stream(self, text: str):
        body = json.dumps({"model": self.model, "stream": True, "max_tokens": 120, "messages": [
            {"role": "system", "content": SYSTEM}, {"role": "user", "content": text}]}).encode()
        req = urllib.request.Request(self.url, body, {"content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            for raw in r:
                line = raw.decode().strip()
                if not line.startswith("data:") or line.endswith("[DONE]"):
                    continue
                d = json.loads(line[5:]).get("choices", [{}])[0].get("delta", {}).get("content")
                if d:
                    yield time.time(), d

    def close(self) -> None:
        pass


def last_voiced_offset(pcm: bytes, rate: int = 16000, thresh: int = 300) -> float:
    """Seconds from the WAV start to its last sample louder than `thresh` (end of speech)."""
    import array

    a = array.array("h", pcm)
    for i in range(len(a) - 1, -1, -1):
        if abs(a[i]) > thresh:
            return i / rate
    return len(a) / rate


def run_one(wav: Path, stt: Worker, tts: Worker, llm, rid: int, clause: bool = False) -> dict:
    with wave.open(str(wav)) as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1 and w.getsampwidth() == 2, wav
        pcm = w.readframes(w.getnframes())
    eos_off = last_voiced_offset(pcm)
    pcm = b"\0\0" * 8000 + pcm + b"\0\0" * 32000  # 0.5 s lead-in, 2 s trailing silence
    eos_off += 0.5
    chunk = 640  # 20 ms
    while not stt.q.empty():
        stt.q.get_nowait()
    stt.send({"op": "reset"})
    start = time.time()

    def feed() -> None:  # real-time pace, on its own thread so the pipeline runs while silence plays
        for i in range(0, len(pcm), chunk):
            if (d := start + i / 32000 - time.time()) > 0:
                time.sleep(d)
            stt.send({"op": "audio", "pcm": base64.b64encode(pcm[i:i + chunk]).decode()})

    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()
    eos = start + eos_off  # paced in real time, so the last voiced sample leaves at this moment
    t_vad, _ = stt.wait("speech_end", timeout=10)
    t_stt, tr = stt.wait("transcript", timeout=60)
    text = tr["text"]
    t_llm0 = time.time()
    first_tok = first_sent = None
    buf, reply = "", ""
    sent_rid = None
    for t, delta in llm.stream(text):
        first_tok = first_tok or t
        reply += delta
        if sent_rid is None:
            buf += delta
            m = (CLAUSE_END if clause and len(buf) >= 24 else SENTENCE_END).search(buf)
            if m:
                first_sent = t
                sent_rid = rid
                tts.send({"op": "say", "id": rid, "text": buf[:m.end()].strip()})
    if sent_rid is None:  # no sentence end: speak the whole reply
        first_sent = time.time()
        sent_rid = rid
        tts.send({"op": "say", "id": rid, "text": reply.strip()})
    t_audio, a = tts.wait("audio", timeout=60, id=rid)
    tts.wait("done", timeout=60, id=rid)
    feeder.join()
    return {"wav": wav.name, "heard": text, "reply": reply.strip(),
            "vad_ms": (t_vad - eos) * 1000, "stt_ms": (t_stt - t_vad) * 1000,
            "llm_first_token_ms": (first_tok - t_llm0) * 1000 if first_tok else None,
            "llm_first_sentence_ms": (first_sent - t_llm0) * 1000,
            "tts_first_chunk_ms": (t_audio - first_sent) * 1000,
            "total_ms": (t_audio - eos) * 1000}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stt-python", required=True)
    ap.add_argument("--tts-python", required=True)
    ap.add_argument("--hang-ms", type=int, default=500)
    ap.add_argument("--llm", choices=["claude", "openai"], default="claude")
    ap.add_argument("--llm-model", default="haiku")
    ap.add_argument("--llm-base-url", default="http://127.0.0.1:8080/v1")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--first-chunk", choices=["sentence", "clause"], default="sentence",
                    help="speak the first sentence, or the first clause once it is 24+ characters")
    ap.add_argument("wavs", nargs="+", type=Path)
    a = ap.parse_args()

    t = time.time()
    stt = Worker([a.stt_python, str(HERE / "stt_worker.py"), "--hang-ms", str(a.hang_ms)], "stt")
    tts = Worker([a.tts_python, str(HERE / "tts_worker.py")], "tts")
    _, r1 = stt.wait("ready")
    _, r2 = tts.wait("ready")
    print(f"# workers ready in {time.time() - t:.1f}s (stt load {r1['load_ms']} ms, tts load {r2['load_ms']} ms)")
    llm = ClaudeLLM(a.llm_model) if a.llm == "claude" else OpenAICompatLLM(a.llm_base_url, a.llm_model)
    if a.llm == "claude":
        list(llm.stream("Say OK."))  # warm the CLI process and the prompt cache
    mem_idle = {"stt": (rss_mb(stt.p.pid), footprint_mb(stt.p.pid)), "tts": (rss_mb(tts.p.pid), footprint_mb(tts.p.pid))}
    rows = []
    rid = 1
    for _ in range(a.runs):
        for wav in a.wavs:
            row = run_one(wav, stt, tts, llm, rid, a.first_chunk == "clause")
            rid += 1
            rows.append(row)
            print(json.dumps({k: (round(v) if isinstance(v, float) else v) for k, v in row.items()}), flush=True)
    mem_after = {"stt": (rss_mb(stt.p.pid), footprint_mb(stt.p.pid)), "tts": (rss_mb(tts.p.pid), footprint_mb(tts.p.pid))}
    if a.llm == "claude":
        mem_after["llm(claude cli)"] = (rss_mb(llm.w.p.pid), footprint_mb(llm.w.p.pid))
    keys = ["vad_ms", "stt_ms", "llm_first_token_ms", "llm_first_sentence_ms", "tts_first_chunk_ms", "total_ms"]
    print("\n| stage | median ms | p90 ms | min | max |\n|---|---|---|---|---|")
    for k in keys:
        v = sorted(r[k] for r in rows if r[k] is not None)
        p90 = v[min(len(v) - 1, int(round(0.9 * (len(v) - 1))))]
        print(f"| {k} | {statistics.median(v):.0f} | {p90:.0f} | {v[0]:.0f} | {v[-1]:.0f} |")
    print("\nmemory MB (rss, phys_footprint): idle", json.dumps(mem_idle), "after", json.dumps(mem_after))
    for w in (stt, tts):
        w.close()
    llm.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
