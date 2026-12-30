"""A loopback stand-in for the Responses API: plays scripted tool calls to a real codex and keeps each request."""
import http.server
import json
import threading


def _sse(items, rid):
    events = [{"type": "response.created", "response": {"id": rid}}]
    events += [{"type": "response.output_item.done", "output_index": i, "item": it} for i, it in enumerate(items)]
    events.append({"type": "response.completed", "response": {"id": rid, "usage": {
        "input_tokens": 1, "input_tokens_details": None, "output_tokens": 1, "output_tokens_details": None,
        "total_tokens": 2}}})
    return "".join("event: %s\ndata: %s\n\n" % (e["type"], json.dumps(e)) for e in events).encode()


def shell(command, call_id):
    return [{"type": "function_call", "name": "exec_command", "call_id": call_id, "id": call_id,
             "arguments": json.dumps({"cmd": command, "yield_time_ms": 8000})}]


def patch(text, call_id):
    return [{"type": "custom_tool_call", "name": "apply_patch", "call_id": call_id, "id": call_id, "input": text}]


def serve(script, log):
    """Start the server; response i is script[i], then a final message."""
    count = [0]

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            if not self.path.endswith("/responses"):
                return self.do_GET()
            log.append(json.loads(body))
            i, count[0] = count[0], count[0] + 1
            done = [{"type": "message", "role": "assistant", "id": "m%d" % i,
                     "content": [{"type": "output_text", "text": "DONE"}]}]
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            self.wfile.write(_sse(script[i] if i < len(script) else done, "r%d" % i))

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
