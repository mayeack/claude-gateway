"""A stand-in for the Splunk Agent Observability Controls server.

It answers the same paths with the same shapes the gateway's client uses, and
evaluates the Controls bound to a stream with the gateway's own local engine.
Tests plug it into ``httpx.MockTransport``; ``scripts/fake_ao_server.py``
serves it over HTTP for a full run on this machine without the real account.

It proves the gateway's side of the contract, as that contract is read from
the PseudoCo Assistant app. It is not the real service.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx

from claude_gateway.inspectors.agent_observability import engine

CONTROLS = "/ao/agent-control/api/v1"
API = "/ao/api"


class FakeAO:
    def __init__(self, *, project: str = "Claude Gateway", streams: Tuple[str, ...] = ("Claude Code",),
                 token: str = "test-api-token", runtime_tokens: bool = True) -> None:
        self.token = token
        self.project = {"id": "proj-1", "name": project}
        self.other_projects: List[Dict[str, str]] = []  # other projects in the organisation
        self.streams: Dict[str, str] = {name: f"stream-{i + 1}" for i, name in enumerate(streams)}
        self.runtime_tokens = runtime_tokens
        self.controls: Dict[int, Dict[str, Any]] = {}
        self.bindings: Dict[int, Dict[str, Any]] = {}
        self.agents: Dict[str, Dict[str, Any]] = {}
        self.calls: List[str] = []
        self.evaluations: List[Dict[str, Any]] = []
        self.status_override: Optional[int] = None      # answer every evaluation with this status
        self.broken_controls: List[str] = []            # names whose evaluator "fails" on the server
        self.control_by_id = True                       # False: a server with no GET /controls/{id}
        self._next_id = 100

    # ------------------------------------------------------------ fixtures
    def add_control(self, definition: Dict[str, Any], *, stream: str = "Claude Code",
                    enabled: bool = True) -> int:
        control_id = self._new_id()
        self.controls[control_id] = {"id": control_id, "name": definition["name"],
                                     "data": json.loads(json.dumps(definition["data"]))}
        binding_id = self._new_id()
        self.bindings[binding_id] = {"id": binding_id, "control_id": control_id, "target_type": "log_stream",
                                     "target_id": self.streams[stream], "enabled": enabled}
        return control_id

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    # --------------------------------------------------------------- server
    def handle(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.calls.append(f"{method} {path}")
        if request.headers.get("X-SF-Token") != self.token:
            return self._json(401, {"detail": "invalid token"})
        try:
            body = json.loads(request.content) if request.content else None
        except ValueError:
            return self._json(400, {"detail": "bad JSON"})
        params = dict(request.url.params)
        if path.startswith(API):
            return self._api(method, path[len(API):], body, params)
        if path.startswith(CONTROLS):
            return self._controls(method, path[len(CONTROLS):], body, params, request)
        return self._json(404, {"detail": "no such path"})

    @staticmethod
    def _json(status: int, body: Any) -> httpx.Response:
        return httpx.Response(status, json=body)

    def _api(self, method: str, path: str, body: Any, params: Dict[str, str]) -> httpx.Response:
        if method == "GET" and path == "/projects":
            # Like a loose server-side filter: every project whose name contains the text asked for.
            wanted = params.get("project_name") or ""
            return self._json(200, [p for p in self.other_projects + [self.project] if wanted in p["name"]])
        found = re.fullmatch(r"/projects/([^/]+)/log_streams/paginated", path)
        if method == "GET" and found:
            streams = [{"id": sid, "name": name} for name, sid in self.streams.items()]
            return self._json(200, {"log_streams": streams, "paginated": False, "next_starting_token": None})
        found = re.fullmatch(r"/projects/([^/]+)/log_streams", path)
        if method == "POST" and found:
            name = str((body or {}).get("name") or "")
            self.streams[name] = f"stream-{len(self.streams) + 1}"
            return self._json(200, {"id": self.streams[name], "name": name})
        return self._json(404, {"detail": "no such path"})

    def _controls(self, method: str, path: str, body: Any, params: Dict[str, str],
                  request: httpx.Request) -> httpx.Response:
        if method == "POST" and path == "/agents/initAgent":
            agent = (body or {}).get("agent") or {}
            self.agents[str(agent.get("agent_name"))] = {"steps": (body or {}).get("steps") or [],
                                                         "target_id": (body or {}).get("target_id")}
            return self._json(200, {"created": True})
        if method == "POST" and path == "/auth/runtime-token-exchange":
            if not self.runtime_tokens:
                return self._json(404, {"detail": "not available"})
            return self._json(200, {"token": f"runtime-for-{(body or {}).get('target_id')}"})
        if method == "POST" and path == "/evaluation":
            return self._evaluate(body or {}, request)
        if path == "/controls" and method == "GET":
            prefix = params.get("name", "")
            found = [{"id": c["id"], "name": c["name"]} for c in self.controls.values() if prefix in c["name"]]
            return self._json(200, {"controls": found, "pagination": {"next_cursor": None}})
        if path == "/controls" and method == "PUT":
            control_id = self._new_id()
            self.controls[control_id] = {"id": control_id, "name": body["name"], "data": body["data"]}
            return self._json(200, {"control_id": control_id})
        found = re.fullmatch(r"/controls/(\d+)/data", path)
        if found:
            control = self.controls.get(int(found.group(1)))
            if control is None:
                return self._json(404, {"detail": "no such control"})
            if method == "GET":
                return self._json(200, {"data": control["data"]})
            if method == "PUT":
                control["data"] = body["data"]
                return self._json(200, {"ok": True})
        found = re.fullmatch(r"/controls/(\d+)", path)
        if found and method == "DELETE":
            self.controls.pop(int(found.group(1)), None)
            return httpx.Response(204)
        if found and method == "GET" and self.control_by_id:
            control = self.controls.get(int(found.group(1)))
            if control is None:
                return self._json(404, {"detail": "no such control"})
            return self._json(200, {"id": control["id"], "name": control["name"], "data": control["data"]})
        if path == "/control-bindings" and method == "GET":
            found_bindings = [b for b in self.bindings.values() if b["target_id"] == params.get("target_id")]
            return self._json(200, {"bindings": found_bindings})
        if path == "/control-bindings" and method == "PUT":
            binding_id = self._new_id()
            self.bindings[binding_id] = {"id": binding_id, **body}
            return self._json(200, {"binding_id": binding_id})
        found = re.fullmatch(r"/control-bindings/(\d+)", path)
        if found:
            binding_id = int(found.group(1))
            if method == "PATCH" and binding_id in self.bindings:
                self.bindings[binding_id]["enabled"] = bool(body.get("enabled"))
                return self._json(200, {"ok": True})
            if method == "DELETE":
                self.bindings.pop(binding_id, None)
                return httpx.Response(204)
        return self._json(404, {"detail": "no such path"})

    def _evaluate(self, body: Dict[str, Any], request: httpx.Request) -> httpx.Response:
        self.evaluations.append({"body": body, "runtime_token": request.headers.get("X-Agent-Control-Runtime-Token")})
        if self.status_override:
            return self._json(self.status_override, {"error_code": "TEST", "detail": "forced by the test"})
        if body.get("agent_name") not in self.agents:
            return self._json(404, {"detail": "agent not found"})
        if body.get("target_type") != "log_stream":
            return httpx.Response(502, text="AUTH_UPSTREAM_REJECTED")
        bound = [self.controls[b["control_id"]] for b in self.bindings.values()
                 if b["enabled"] and b["target_id"] == body.get("target_id") and b["control_id"] in self.controls]
        healthy = [c for c in bound if c["name"] not in self.broken_controls]
        matches, _ = engine.evaluate(healthy, body.get("step") or {}, str(body.get("stage") or ""))
        errors = [{"control_name": c["name"], "action": c["data"]["action"]["decision"]}
                  for c in bound if c["name"] in self.broken_controls]
        denied = any(m.action == "deny" for m in matches) or any(e["action"] == "deny" for e in errors)
        return self._json(200, {
            "is_safe": not denied,
            "confidence": 1.0,
            "reason": "Condition tree matched" if matches else None,
            "matches": [{"control_name": m.name, "action": m.action,
                         "result": {"matched": True, "confidence": 1.0, "message": "Condition tree matched"},
                         "steering_context": {"message": m.message}} for m in matches],
            "errors": errors,
        })

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)
