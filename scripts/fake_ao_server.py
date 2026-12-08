"""Serve the stand-in Agent Observability Controls server on this machine.

For trying the gateway's ``controls = "splunk_ao"`` path end to end without
the real account. It is the same stand-in the tests use (tests/fake_ao.py),
with the starter Controls bound and switched on. It is not the real service
and proves nothing about it.

    .venv/bin/python scripts/fake_ao_server.py --port 8899

Then, in ~/.claude-gateway/config.toml, inside the agent_observability block:

    controls    = "splunk_ao"
    control_url = "http://127.0.0.1:8899/ao/agent-control"
    ao_api_url  = "http://127.0.0.1:8899/ao/api"

and in ~/.claude-gateway/secrets.env:

    SPLUNK_AO_O11Y_API_TOKEN=test-api-token
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from fake_ao import FakeAO  # noqa: E402

from claude_gateway.inspectors.agent_observability.definitions import STARTER_CONTROLS  # noqa: E402


def build(fake: FakeAO) -> Starlette:
    async def everything(request: Request) -> Response:
        answer = fake.handle(httpx.Request(request.method, str(request.url), headers=dict(request.headers),
                                           content=await request.body()))
        if request.url.path.endswith("/evaluation") and fake.evaluations:
            body = fake.evaluations[-1]["body"]
            step = body.get("step") or {}
            print(f"evaluation  stage={body.get('stage')}  step={step.get('type')}:{step.get('name')}  "
                  f"-> HTTP {answer.status_code}", flush=True)
        return Response(answer.content, status_code=answer.status_code,
                        media_type=answer.headers.get("content-type"))

    return Starlette(routes=[Route("/{path:path}", everything,
                                   methods=["GET", "POST", "PUT", "PATCH", "DELETE"])])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8899)
    parser.add_argument("--token", default="test-api-token")
    parser.add_argument("--project", default="Claude Gateway")
    parser.add_argument("--stream", default="Claude Code")
    parser.add_argument("--unbound", action="store_true", help="start with no Controls bound to the stream")
    args = parser.parse_args()
    fake = FakeAO(project=args.project, streams=(args.stream,), token=args.token)
    if not args.unbound:
        for definition in STARTER_CONTROLS:
            fake.add_control(definition, stream=args.stream)
    print(f"stand-in Controls server on http://127.0.0.1:{args.port} "
          f"({len(fake.controls)} Controls bound to {args.stream!r})", flush=True)
    uvicorn.run(build(fake), host="127.0.0.1", port=args.port, log_level="warning", access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
