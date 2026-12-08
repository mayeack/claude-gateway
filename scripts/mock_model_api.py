"""A stand-in for the model endpoint, for the live check only.

``scripts/live_check.py`` points the real ``claude`` program at this instead of
the real model, so every path through the gateway can be driven on demand, with
no login and at no cost: the stand-in answers with scripted text or a scripted
tool call, picked by a marker in the question (``live-check:<name>``).

It speaks just enough of the Messages API for Claude Code to run a turn. It is
not a model and proves nothing about one.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

MARKER = re.compile(r"live-check:([a-z-]+)")
STEER_FEEDBACK = "Claude Gateway: a policy check returned guidance"

LONG_ANSWER = "".join(f"Line {i} of the streamed answer.\n" for i in range(1, 13))


def _texts(message: Dict[str, Any]) -> List[str]:
    content = message.get("content")
    if isinstance(content, str):
        return [content]
    found: List[str] = []
    for block in content or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            found.append(str(block.get("text") or ""))
        elif block.get("type") == "tool_result":
            inner = block.get("content")
            if isinstance(inner, str):
                found.append(inner)
            else:
                found += [str(part.get("text") or "") for part in inner or [] if isinstance(part, dict)]
    return found


def _has_tool_result(message: Dict[str, Any]) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def decide(body: Dict[str, Any]) -> Dict[str, Any]:
    """What the stand-in "model" says next: ``{"text": ...}`` or ``{"tool": name, "input": {...}}``."""
    messages = [m for m in body.get("messages") or [] if isinstance(m, dict)]
    users = [m for m in messages if m.get("role") == "user"]
    everything = "\n".join(text for m in users for text in _texts(m))
    names = MARKER.findall(everything)
    scenario = names[-1] if names else ""
    last = users[-1] if users else {}
    after_tool = _has_tool_result(last)
    if not body.get("tools"):
        return {"scenario": scenario or "side-call", "text": "ok"}      # a title or summary request, not the turn
    if scenario == "hello":
        return {"scenario": scenario, "text": "hello from the gateway test"}
    if scenario == "withhold":
        return {"scenario": scenario, "text": "Here it is. gateway test: withhold this answer"}
    if scenario == "secret":
        return {"scenario": scenario, "text": "The token is ghp_abcdefghijklmnopqrstuvwxyz0123456789 as asked."}
    if scenario == "stream":
        return {"scenario": scenario, "text": LONG_ANSWER, "slow": True}
    if scenario == "stream-withhold":
        return {"scenario": scenario, "text": LONG_ANSWER + "gateway test: withhold this answer\n", "slow": True}
    if scenario == "steer":
        if STEER_FEEDBACK in everything:
            return {"scenario": scenario, "text": "Here is the rewritten answer. The gateway asked for a rewrite."}
        return {"scenario": scenario, "text": "First try. gateway test: steer this answer"}
    if scenario in ("tool-blocked", "tool-ok", "tool-read-secret"):
        if after_tool:
            result = " ".join(_texts(last))
            return {"scenario": scenario, "text": f"The tool call ended like this: {result[:300]}"}
        if scenario == "tool-read-secret":
            return {"scenario": scenario, "tool": "Read", "input": {"file_path": str(Path.home() / ".aws" / "credentials")}}
        command = "echo gateway-test-block-tool" if scenario == "tool-blocked" else "echo live-check-ok"
        return {"scenario": scenario, "tool": "Bash", "input": {"command": command, "description": "live check"}}
    return {"scenario": scenario or "none", "text": "ok"}


def _message(model: str, answer: Dict[str, Any], message_id: str) -> Dict[str, Any]:
    if "tool" in answer:
        content = [{"type": "tool_use", "id": f"toolu_{message_id[-12:]}", "name": answer["tool"],
                    "input": answer["input"]}]
        stop = "tool_use"
    else:
        content = [{"type": "text", "text": answer["text"]}]
        stop = "end_turn"
    return {"id": message_id, "type": "message", "role": "assistant", "model": model, "content": content,
            "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 25, "output_tokens": 12}}


def _sse(event: str, data: Dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


async def _stream(model: str, answer: Dict[str, Any], message_id: str) -> AsyncIterator[bytes]:
    full = _message(model, answer, message_id)
    yield _sse("message_start", {"type": "message_start", "message": dict(
        full, content=[], stop_reason=None, usage={"input_tokens": 25, "output_tokens": 1})})
    block = full["content"][0]
    if block["type"] == "tool_use":
        yield _sse("content_block_start", {"type": "content_block_start", "index": 0,
                                           "content_block": dict(block, input={})})
        yield _sse("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {
            "type": "input_json_delta", "partial_json": json.dumps(block["input"])}})
    else:
        yield _sse("content_block_start", {"type": "content_block_start", "index": 0,
                                           "content_block": {"type": "text", "text": ""}})
        text = block["text"]
        pieces = text.splitlines(keepends=True) if answer.get("slow") else [text]
        for piece in pieces:
            yield _sse("content_block_delta", {"type": "content_block_delta", "index": 0,
                                               "delta": {"type": "text_delta", "text": piece}})
            if answer.get("slow"):
                await asyncio.sleep(0.25)
    yield _sse("content_block_stop", {"type": "content_block_stop", "index": 0})
    yield _sse("message_delta", {"type": "message_delta",
                                 "delta": {"stop_reason": full["stop_reason"], "stop_sequence": None},
                                 "usage": {"output_tokens": 12}})
    yield _sse("message_stop", {"type": "message_stop"})


def build(log_path: Path) -> Starlette:
    counter = {"n": 0}

    def note(record: Dict[str, Any]) -> None:
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

    async def messages(request: Request) -> Response:
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"type": "error", "error": {"type": "invalid_request_error", "message": "bad JSON"}},
                                status_code=400)
        counter["n"] += 1
        answer = decide(body)
        users = [m for m in body.get("messages") or [] if isinstance(m, dict) and m.get("role") == "user"]
        note({"at": time.time(), "path": request.url.path, "scenario": answer["scenario"],
              "main_turn": bool(body.get("tools")), "stream": bool(body.get("stream")),
              "says": answer.get("text") or f"tool:{answer.get('tool')}",
              "user_text": "\n".join(t for m in users for t in _texts(m))[-4000:]})
        model = str(body.get("model") or "stand-in")
        message_id = f"msg_standin{counter['n']:06d}{int(time.time() * 1000) % 1000000:06d}"
        if body.get("stream"):
            return StreamingResponse(_stream(model, answer, message_id), media_type="text/event-stream")
        return JSONResponse(_message(model, answer, message_id))

    async def count_tokens(request: Request) -> Response:  # noqa: ARG001
        return JSONResponse({"input_tokens": 25})

    async def other(request: Request) -> Response:
        note({"at": time.time(), "path": request.url.path, "scenario": "other", "main_turn": False})
        return JSONResponse({"type": "error", "error": {"type": "not_found_error", "message": "stand-in"}},
                            status_code=404)

    return Starlette(routes=[
        Route("/v1/messages", messages, methods=["POST"]),
        Route("/v1/messages/count_tokens", count_tokens, methods=["POST"]),
        Route("/{path:path}", other, methods=["GET", "POST", "PUT", "DELETE", "PATCH"]),
    ])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--log", type=Path, required=True, help="one JSON line per request is appended here")
    args = parser.parse_args()
    uvicorn.run(build(args.log), host="127.0.0.1", port=args.port, log_level="warning", access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
