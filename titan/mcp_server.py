"""Minimal MCP (stdio) server that exposes Titan's tools to the Claude CLI brain.
It holds no secrets and no logic: every call is forwarded to the running Titan server (/api/tool), which owns
the tool registry, the approval gate and the audit log. Start: python -m titan.mcp_server (launched by the brain)."""

import json
import os
import sys
import urllib.request
from pathlib import Path

from titan import config

HERE = Path(__file__).resolve().parent.parent
BASE = os.environ.get("TITAN_URL", f"http://127.0.0.1:{config.PORT}")
SOURCE = os.environ.get("TITAN_TOOL_SOURCE", "brain")


def _key():
    return (config.DATA_DIR / "tool.key").read_text().strip()


def _titan(path, body=None):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"X-Titan-Key": _key(), "Content-Type": "application/json", "Host": "127.0.0.1"},
    )
    return json.load(urllib.request.urlopen(req, timeout=170))


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        try:
            m = json.loads(line)
        except ValueError:
            continue
        mid, method = m.get("id"), m.get("method")
        if method == "initialize":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {
                        "protocolVersion": m.get("params", {}).get("protocolVersion", "2024-11-05"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "titan", "version": "1"},
                    },
                }
            )
        elif method == "tools/list":
            try:
                tools = _titan("/api/tool/list")["tools"]
            except Exception:
                tools = []
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": tools}})
        elif method == "tools/call":
            p = m.get("params", {})
            try:
                r = _titan(
                    "/api/tool/call", {"name": p.get("name"), "args": p.get("arguments") or {}, "source": SOURCE}
                )
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(r)}],
                            "isError": not r.get("ok", False),
                        },
                    }
                )
            except Exception as exc:
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {
                            "content": [{"type": "text", "text": f"Titan tool server error: {exc}"}],
                            "isError": True,
                        },
                    }
                )
        elif mid is not None:
            send({"jsonrpc": "2.0", "id": mid, "result": {}})


if __name__ == "__main__":
    main()
