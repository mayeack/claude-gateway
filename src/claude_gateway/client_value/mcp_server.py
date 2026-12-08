"""The ``client-files`` tool server: ``claude-gateway client-value mcp``.

Claude Code starts it from the Client Value Assistant folder's ``.mcp.json``
and talks to it on stdin/stdout (MCP, newline-delimited JSON-RPC). It holds
no files and no rules: it lists the five tools and passes each call to the
gateway (``POST /cv/tool``), which runs it under the turn's rules and answers
with the text Claude gets. When the gateway does not answer, the call fails.
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, IO, Optional

from .. import __version__, paths, state
from .tools import TOOL_SPECS

SERVER_NAME = "client-files"
#: Protocol revisions this server speaks; a newer one asked for gets the latest of these.
SUPPORTED = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
INSTRUCTIONS = ("The consultant's client SharePoint files. Search first, then read the files that answer the "
                "question; only the clients the consultant is assigned to are searched, and Claude Gateway applies "
                "the Client Value rules to every call.")


def _endpoint() -> str:
    try:
        value = paths.endpoint_file().read_text(encoding="utf-8").strip()
    except OSError:
        value = ""
    return value or "http://127.0.0.1:8787"


def call_gateway(tool: str, arguments: Dict[str, Any], tool_use_id: str = "", *, timeout: float = 30.0) -> Dict[str, Any]:
    body = json.dumps({"tool": tool, "arguments": arguments, "tool_use_id": tool_use_id}).encode("utf-8")
    request = urllib.request.Request(f"{_endpoint()}/cv/tool", data=body, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "X-Claude-Gateway-Token": state.token()})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"text": f"Claude Gateway did not answer ({type(exc).__name__}), so the client files are closed. "
                        "Start it with: claude-gateway start", "is_error": True}
    if not isinstance(data, dict):
        return {"text": "Claude Gateway gave no answer.", "is_error": True}
    return {"text": str(data.get("text") or ""), "is_error": bool(data.get("is_error"))}


def handle(message: Dict[str, Any], caller=call_gateway) -> Optional[Dict[str, Any]]:
    """One JSON-RPC message in, its response out (None for a notification)."""
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if msg_id is None:
        return None
    if method == "initialize":
        asked = str(params.get("protocolVersion") or "")
        version = asked if asked in SUPPORTED else SUPPORTED[-1]
        result: Any = {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                       "serverInfo": {"name": SERVER_NAME, "version": __version__}, "instructions": INSTRUCTIONS}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOL_SPECS}
    elif method == "tools/call":
        name = str(params.get("name") or "")
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        tool_use_id = str(meta.get("claudecode/toolUseId") or "")
        if name not in {t["name"] for t in TOOL_SPECS}:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": f"unknown tool {name}"}}
        answer = caller(name, arguments, tool_use_id)
        result = {"content": [{"type": "text", "text": answer["text"]}], "isError": answer["is_error"]}
    elif method in ("resources/list", "prompts/list"):
        result = {"resources": []} if method == "resources/list" else {"prompts": []}
    else:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def serve(stdin: IO[str] = sys.stdin, stdout: IO[str] = sys.stdout) -> int:
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            stdout.write(json.dumps({"jsonrpc": "2.0", "id": None,
                                     "error": {"code": -32700, "message": "parse error"}}) + "\n")
            stdout.flush()
            continue
        batch = message if isinstance(message, list) else [message]
        for item in batch:
            if not isinstance(item, dict):
                continue
            response = handle(item)
            if response is not None:
                stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                stdout.flush()
    return 0
