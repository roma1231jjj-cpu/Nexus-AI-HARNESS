"""Минимальный MCP-сервер для теста клиента (stdio, JSON-RPC)."""

import json
import sys
import time


def send(payload):
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


for line in sys.stdin:
    try:
        request = json.loads(line)
    except json.JSONDecodeError:
        continue
    method = request.get("method")
    request_id = request.get("id")
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05",
                  "serverInfo": {"name": "fake", "version": "1"},
                  "capabilities": {"tools": {}}}
    elif method == "tools/list":
        result = {"tools": [
            {"name": "echo", "description": "echo",
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "sleep", "description": "sleep",
             "inputSchema": {"type": "object", "properties": {}}},
            {"name": "fail", "description": "fail",
             "inputSchema": {"type": "object", "properties": {}}},
        ]}
    elif method == "tools/call":
        params = request.get("params") or {}
        arguments = params.get("arguments") or {}
        if params.get("name") == "sleep":
            time.sleep(float(arguments.get("seconds", 0)))
        result = {"content": [{"type": "text",
                               "text": f"{params.get('name')}:{arguments.get('value', '')}"}]}
        if params.get("name") == "fail":
            result["isError"] = True
    else:
        if request_id is not None:
            send({"jsonrpc": "2.0", "id": request_id, "error": {"message": "unknown"}})
        continue
    if request_id is not None:
        send({"jsonrpc": "2.0", "id": request_id, "result": result})
