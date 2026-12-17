"""Local app-server fixture that loses the first turn after MCP discovery."""

import json
import os
import select
import subprocess
import sys
from pathlib import Path


def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def mcp_request(child, request_id, method, params):
    request = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    child.stdin.write(json.dumps(request) + "\n")
    child.stdin.flush()
    if not select.select([child.stdout], [], [], 5)[0]:
        raise TimeoutError(f"no response to {method}")
    reply = json.loads(child.stdout.readline())
    if reply.get("id") != request_id or "error" in reply:
        raise ValueError(f"{method} failed: {reply}")
    return reply["result"]


def probe_mcp(server, discover_only):
    with subprocess.Popen(
        [server["command"], *server["args"]],
        env=server["env"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            listed = mcp_request(child, 1, "tools/list", {})
            names = [tool["name"] for tool in listed["tools"]]
            if names != ["room_list"]:
                raise ValueError(f"expected the room-list alias, got {names}")
            if discover_only:
                return None
            reply = mcp_request(child, 2, "tools/call", {"name": names[0], "arguments": {}})
            return reply["content"][0]["text"]
        finally:
            child.stdin.close()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                raise


def serve(trace, launch_key):
    thread = None
    server = None
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        request_id = request["id"]
        method, params = request["method"], request.get("params", {})
        if method == "initialize":
            response = {"userAgent": "mcp-recovery-fixture"}
        elif method == "config/read":
            response = {"config": {"mcp_servers": {}}}
        elif method == "model/list":
            response = {"data": [{"id": "fixture-model", "isDefault": True}]}
        elif method == "thread/resume":
            thread = params["threadId"]
            server = params["config"]["mcp_servers"]["ag2-space"]
            response = {"thread": {"id": thread}}
        elif method == "turn/start" and thread == params["threadId"]:
            turn_id = str(os.getpid())
            turn = {"id": turn_id, "status": "inProgress", "items": []}
            send({"id": request_id, "result": {"turn": turn}})
            send({"method": "turn/started", "params": {"threadId": thread, "turn": turn}})
            first = not trace.exists()
            reply = probe_mcp(server, discover_only=first)
            with trace.open("a", encoding="utf-8") as log:
                log.write(json.dumps([os.getpid(), thread, server["env"][launch_key]]) + "\n")
            if first:
                return
            item = {"id": "reply", "type": "agentMessage", "text": f"MCP returned {reply}"}
            send({"method": "item/completed", "params": {"threadId": thread, "turnId": turn_id, "item": item}})
            turn["status"] = "completed"
            send({"method": "turn/completed", "params": {"threadId": thread, "turn": turn}})
            continue
        else:
            send({"id": request_id, "error": {"code": -32601, "message": f"fixture does not implement {method}"}})
            continue
        send({"id": request_id, "result": response})


if __name__ == "__main__":
    serve(Path(sys.argv[1]), sys.argv[2])
