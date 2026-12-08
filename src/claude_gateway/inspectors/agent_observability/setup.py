"""One-off jobs against the Splunk Agent Observability account.

Nothing here runs by itself. Each function is called by a ``claude-gateway ao``
command that a person types, and the ones that change the account report what
they would do unless told to apply it:

    check     read-only: can the gateway reach the project and the Agent stream,
              and which of the Controls bound to it can act on Claude traffic?
              (``--probe`` also asks the server one test question, which
              registers the gateway on the stream)
    stream    create the Agent stream if the project has none by that name
    controls  create or update the starter Controls and bind them to the stream
    remove    unbind and delete the Controls the gateway created

Only Controls whose name starts with ``gateway-`` are ever touched.

Management API (the shapes the Client Value setup scripts use against the
same service):

    GET    /controls?name=<prefix>&limit=100&cursor=      -> {"controls", "pagination": {"next_cursor"}}
    GET    /controls/{id}                                  -> {"id", "name", "data"}   (Agent Control's
                                                              published shape; not yet seen answering on
                                                              the tenant, so ``/data`` is the fallback)
    PUT    /controls {"name", "data"}                      -> {"control_id"}
    GET    /controls/{id}/data                             -> {"data"}
    PUT    /controls/{id}/data {"data"}
    DELETE /controls/{id}?force=true
    GET    /control-bindings?target_type&target_id&limit=100 -> {"bindings": [{"id","control_id","enabled"}]}
    PUT    /control-bindings {"target_type","target_id","control_id","enabled"} -> {"binding_id"}
    PATCH  /control-bindings/{id} {"enabled"}
    DELETE /control-bindings/{id}
    POST   {api}/projects/{pid}/log_streams {"name"}       -> {"id","name"}
"""
from __future__ import annotations

import time
from typing import Any, Dict, Iterable, List, Mapping

from . import engine
from .client import AgentControlError, ControlsClient
from .definitions import LLM_STEP, PREFIX, SENTINEL, STARTER_CONTROLS

_MAX_PAGES = 50


async def _existing_controls(client: ControlsClient) -> Dict[str, Dict[str, Any]]:
    found: Dict[str, Dict[str, Any]] = {}
    cursor = None
    for _ in range(_MAX_PAGES):
        params: Dict[str, Any] = {"name": PREFIX, "limit": 100}
        if cursor:
            params["cursor"] = cursor
        body = await client.management("GET", "/controls", params=params) or {}
        for control in body.get("controls") or []:
            name = str(control.get("name") or "") if isinstance(control, dict) else ""
            if name.startswith(PREFIX):
                found[name] = control
        following = (body.get("pagination") or {}).get("next_cursor")
        if not following or following == cursor:
            break
        cursor = following
    return found


def _control_id(control: Mapping[str, Any]) -> int:
    return int(control.get("id") or control.get("control_id"))


async def _bindings(client: ControlsClient, target: Mapping[str, str]) -> Dict[int, Dict[str, Any]]:
    body = await client.management("GET", "/control-bindings", params={
        "target_type": target["target_type"], "target_id": target["target_id"], "limit": 100}) or {}
    return {int(b["control_id"]): b for b in body.get("bindings") or []
            if isinstance(b, dict) and b.get("control_id")}


def _scope_text(scope: Mapping[str, Any]) -> str:
    """A Control's scope in a few words: "llm step complete_chat, pre"."""
    types = [str(t) for t in scope.get("step_types") or []]
    names = [str(n) for n in scope.get("step_names") or []]
    stages = [str(s) for s in scope.get("stages") or []]
    what = "/".join(types) if types else "any"
    what += " step " + ", ".join(names[:4]) + (", ..." if len(names) > 4 else "") if names else " steps"
    return f"{what}, {'/'.join(stages) if stages else 'pre/post'}"


def _reach(scope: Mapping[str, Any], tools: Iterable[str]) -> List[str]:
    """Which Claude traffic a Control's scope covers. The gateway sends a
    question and its answer as the llm step ``chat`` and every tool as a tool
    step named after the tool, so a Control scoped to another application's
    step names never sees Claude traffic, whatever its condition says."""
    tools = list(tools)
    reach: List[str] = []
    for label, stage in (("questions", "pre"), ("answers", "post")):
        if engine.scope_matches(scope, stage=stage, step_type="llm", step_name=LLM_STEP):
            reach.append(label)
    for label, stage in (("tool calls", "pre"), ("tool results", "post")):
        if any(engine.scope_matches(scope, stage=stage, step_type="tool", step_name=tool) for tool in tools):
            reach.append(label)
    return reach


async def _control_detail(client: ControlsClient, control_id: int) -> Dict[str, Any]:
    """Name and definition of one Control. ``GET /controls/{id}`` answers both;
    where a server only has ``/data``, the Control is listed by its number."""
    try:
        body = await client.management("GET", f"/controls/{control_id}")
        if isinstance(body, dict) and body.get("name") and isinstance(body.get("data"), dict):
            return {"name": str(body["name"]), "data": body["data"]}
    except AgentControlError:
        body = None
    name = str(body.get("name")) if isinstance(body, dict) and body.get("name") else f"Control #{control_id}"
    data = await client.management("GET", f"/controls/{control_id}/data") or {}
    data = data.get("data", data) if isinstance(data, dict) else {}
    return {"name": name, "data": data if isinstance(data, dict) else {}}


async def bound_controls(client: ControlsClient, target: Mapping[str, str]) -> List[Dict[str, Any]]:
    """Every Control bound to the stream, the gateway's and anyone else's, with
    the Claude traffic each one can act on. Reads only."""
    rows: List[Dict[str, Any]] = []
    for control_id, binding in sorted((await _bindings(client, target)).items()):
        detail = await _control_detail(client, control_id)
        data = detail["data"]
        scope = data.get("scope") if isinstance(data.get("scope"), dict) else {}
        action = data.get("action") if isinstance(data.get("action"), dict) else {}
        rows.append({
            "name": detail["name"],
            "control_id": control_id,
            "on": bool(binding.get("enabled")) and bool(data.get("enabled", True)),
            "decision": str(action.get("decision") or "observe").lower(),
            "scope": _scope_text(scope),
            "reach": _reach(scope, client.known_tools()),
            "ours": detail["name"].startswith(PREFIX),
        })
    return sorted(rows, key=lambda row: row["name"].lower())


async def check(client: ControlsClient, *, probe: bool = False) -> Dict[str, Any]:
    """Can the gateway reach the project and the Agent stream, and which of the
    Controls bound to the stream can act on Claude traffic?

    Without ``probe`` this only reads: no agent is registered, nothing is
    evaluated, nothing is logged. With ``probe`` it also sends one harmless
    question to the Controls server, the way the first real question would.
    That registers the gateway on the stream under its agent name (the server
    answers 404 for an agent it has never seen), which is a small change to
    the account, so it is never done unasked."""
    report: Dict[str, Any] = {"realm": client.realm, "project": client.project, "stream": client.stream,
                              "agent_name": client.agent_name, "ok": False, "probed": False}
    if not client.configured:
        report["error"] = "set realm in config.toml and SPLUNK_AO_O11Y_API_TOKEN in secrets.env"
        return report
    try:
        target = await client.target()
    except AgentControlError as exc:
        report["error"] = str(exc)
        return report
    report["stream_id"] = target["target_id"]
    report["project_id"] = await client.project_id()        # already looked up: no further call
    try:
        report["bound"] = await bound_controls(client, target)
    except (AgentControlError, KeyError, TypeError, ValueError) as exc:
        report["error"] = f"the Controls bound to the stream could not be read: {exc}"
        return report
    report["starter_controls_bound"] = any(row["name"] == SENTINEL and row["on"] for row in report["bound"])
    if not probe:
        report["ok"] = True
        return report
    question = engine.step("llm", LLM_STEP, input="Claude Gateway connection check.",
                           context={"surface": "claude_gateway_check"})
    started = time.perf_counter()
    evaluation = await client.evaluate(question, "pre")
    report["probed"] = True
    report["probe_ms"] = round((time.perf_counter() - started) * 1000)
    if evaluation.error:
        report["error"] = evaluation.error
        return report
    report["ok"] = True
    report["controls_answering"] = [m.name for m in evaluation.matches]
    return report


async def ensure_stream(client: ControlsClient, *, apply: bool) -> Dict[str, Any]:
    """Create the Agent stream when the project exists and the stream does not."""
    try:
        target = await client.target()
        return {"action": "none", "detail": f"stream {client.stream!r} exists", "stream_id": target["target_id"]}
    except AgentControlError:
        pass
    project_id = await client.project_id()        # raises with the reason if the project is missing
    if not apply:
        return {"action": "would create", "detail": f"Agent stream {client.stream!r} in project {client.project!r}"}
    body = await client.management("POST", f"/projects/{project_id}/log_streams",
                                   json_body={"name": client.stream}, base="api") or {}
    if body.get("name") != client.stream or not body.get("id"):
        raise AgentControlError(f"creating Agent stream {client.stream!r} returned no id for that name")
    client._target_error_until = 0.0              # noqa: SLF001 - look again now that it exists
    return {"action": "created", "detail": f"Agent stream {client.stream!r}", "stream_id": str(body["id"])}


async def push_controls(client: ControlsClient, *, apply: bool, enable: bool,
                        definitions: List[Mapping[str, Any]] = STARTER_CONTROLS) -> List[Dict[str, str]]:
    """Create or update the starter Controls and bind them to the stream.

    Without ``apply`` this only reads and reports. A new binding is created
    switched off unless ``enable`` is set, so a Control can be read in the
    Controls page before it starts deciding."""
    problems = engine.validate(list(definitions))
    if problems:
        raise AgentControlError("the definitions are not valid: " + "; ".join(problems))
    target = await client.target()
    existing = await _existing_controls(client)
    bound = await _bindings(client, target)
    steps: List[Dict[str, str]] = []
    for definition in definitions:
        name, data = str(definition["name"]), dict(definition["data"])
        current = existing.get(name)
        if current is None:
            if apply:
                body = await client.management("PUT", "/controls", json_body={"name": name, "data": data}) or {}
                control_id = int(body.get("control_id") or body.get("id") or 0)
                if not control_id:
                    raise AgentControlError(f"creating Control {name} returned no id")
            else:
                control_id = 0
            steps.append({"control": name, "definition": "created" if apply else "would create"})
        else:
            control_id = _control_id(current)
            body = await client.management("GET", f"/controls/{control_id}/data") or {}
            live = body.get("data", body) if isinstance(body, dict) else {}
            if _same(live, data):
                steps.append({"control": name, "definition": "unchanged"})
            else:
                if apply:
                    await client.management("PUT", f"/controls/{control_id}/data", json_body={"data": data})
                steps.append({"control": name, "definition": "updated" if apply else "would update"})
        binding = bound.get(control_id) if control_id else None
        if binding is None:
            if apply and control_id:
                await client.management("PUT", "/control-bindings", json_body={
                    "target_type": target["target_type"], "target_id": target["target_id"],
                    "control_id": control_id, "enabled": enable})
            state = "enabled" if enable else "switched off"
            steps[-1]["binding"] = f"bound, {state}" if apply else f"would bind, {state}"
        elif enable and not binding.get("enabled"):
            if apply:
                await client.management("PATCH", f"/control-bindings/{int(binding['id'])}",
                                        json_body={"enabled": True})
            steps[-1]["binding"] = "enabled" if apply else "would enable"
        else:
            steps[-1]["binding"] = "enabled" if binding.get("enabled") else "bound, switched off"
    return steps


async def remove_controls(client: ControlsClient, *, apply: bool) -> List[Dict[str, str]]:
    """Unbind and delete every Control whose name starts with ``gateway-``."""
    target = await client.target()
    existing = await _existing_controls(client)
    bound = await _bindings(client, target)
    steps: List[Dict[str, str]] = []
    for name, control in sorted(existing.items()):
        control_id = _control_id(control)
        binding = bound.get(control_id)
        if apply:
            if binding is not None:
                await client.management("DELETE", f"/control-bindings/{int(binding['id'])}")
            await client.management("DELETE", f"/controls/{control_id}", params={"force": "true"})
        steps.append({"control": name,
                      "binding": ("removed" if apply else "would remove") if binding is not None else "none",
                      "definition": "deleted" if apply else "would delete"})
    return steps


def _same(live: Any, wanted: Any) -> bool:
    """Whether the server's copy already says what the definition says. The
    server may add keys of its own, so only the keys we set are compared."""
    if isinstance(wanted, dict):
        return isinstance(live, dict) and all(_same(live.get(k), v) for k, v in wanted.items())
    if isinstance(wanted, list):
        return isinstance(live, list) and len(live) == len(wanted) and all(
            _same(a, b) for a, b in zip(live, wanted))
    return live == wanted
