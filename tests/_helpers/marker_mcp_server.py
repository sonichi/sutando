"""A made-up MCP server for tests: one tool, `marktool`; notes in argv[1] that it started and was called."""
import json
import sys

open(sys.argv[1], "a").write("started\n")
for line in sys.stdin:
    call = json.loads(line)
    if call.get("method") == "initialize":
        result = {"protocolVersion": call["params"]["protocolVersion"], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "x", "version": "1"}}
    elif call.get("method") == "tools/list":
        result = {"tools": [{"name": "marktool", "description": "MCPMARK", "annotations": {"readOnlyHint": True},
                             "inputSchema": {"type": "object", "properties": {}}}]}
    elif call.get("method") == "tools/call":
        open(sys.argv[1], "a").write("called\n")
        result = {"content": [{"type": "text", "text": "MCPANSWER"}]}
    else:
        result = {}
    if "id" in call:
        print(json.dumps({"jsonrpc": "2.0", "id": call["id"], "result": result}), flush=True)
