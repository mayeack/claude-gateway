"""Evaluate Control definitions on this machine.

The same definitions the gateway can create in Splunk Agent Observability
(``definitions.py``) are evaluated here when ``controls = "local"``: no
network, no account. It follows the server's rules as the PseudoCo Assistant
app proved them:

- a Control applies when its scope covers the step (an absent scope key
  covers everything);
- a condition is a leaf, or ``and`` / ``or`` / ``not`` over conditions;
- a leaf selects one value by dotted path (``input``, ``input.command``,
  ``output``, ``context.project``; ``*`` is the whole step) and tests it with
  a ``regex`` or ``list`` evaluator;
- a path that selects nothing does not match.

One difference to know about: the server runs RE2 regular expressions and this
runs Python's. Keep patterns to what both accept (``re2_problem`` checks).
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ...events import ControlMatch

# Constructs Python accepts and RE2 refuses: lookaround, backreferences,
# conditionals, atomic groups, possessive quantifiers.
_RE2_UNSUPPORTED = re.compile(r"\(\?<?[=!]|\\[1-9]|\(\?P=|\(\?\(|\(\?>|[*+?]\+")


def re2_problem(pattern: str) -> str:
    """Why the server would refuse this pattern, or an empty string."""
    found = _RE2_UNSUPPORTED.search(pattern)
    if found:
        return f"{found.group(0)!r} is not supported by the server's RE2 regular expressions"
    try:
        re.compile(pattern)
    except re.error as exc:
        return f"not a valid regular expression: {exc}"
    return ""


def resolve(path: str, step: Mapping[str, Any]) -> Any:
    if path == "*":
        return step
    current: Any = step
    for part in path.split("."):
        if isinstance(current, Mapping):
            current = current.get(part)
        else:
            return None
    return current


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list, tuple)):
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _leaf(node: Mapping[str, Any], step: Mapping[str, Any]) -> bool:
    value = resolve((node.get("selector") or {}).get("path") or "*", step)
    evaluator = node.get("evaluator") or {}
    config = evaluator.get("config") or {}
    name = evaluator.get("name")
    if name == "regex":
        return value is not None and re.search(config.get("pattern") or "", _as_text(value)) is not None
    if name == "list":
        values = [str(v) for v in config.get("values") or []]
        target = _as_text(value) if value is not None else ""
        if config.get("match_mode") == "contains":
            # Any value as a whole word or phrase inside the text, as the
            # server's list evaluator matches it.
            flags = 0 if config.get("case_sensitive") else re.IGNORECASE
            hit = value is not None and any(re.search(rf"\b{re.escape(v)}\b", target, flags) for v in values)
            return hit if (config.get("match_on") or "match") == "match" else not hit
        if not config.get("case_sensitive"):
            values = [v.lower() for v in values]
            target = target.lower()
        hit = target in values
        return hit if (config.get("match_on") or "match") == "match" else not hit
    raise ValueError(f"evaluator {name!r} only runs on the Agent Observability server")


def matches(node: Mapping[str, Any], step: Mapping[str, Any]) -> bool:
    if "and" in node:
        return all(matches(child, step) for child in node["and"])
    if "or" in node:
        return any(matches(child, step) for child in node["or"])
    if "not" in node:
        return not matches(node["not"], step)
    return _leaf(node, step)


def scope_matches(scope: Mapping[str, Any], *, stage: str, step_type: str, step_name: str) -> bool:
    stages = scope.get("stages")
    if stages and stage not in stages:
        return False
    step_types = scope.get("step_types")
    if step_types and step_type not in step_types:
        return False
    step_names = scope.get("step_names")
    if step_names and step_name not in step_names:
        return False
    return True


def evaluate(definitions: List[Mapping[str, Any]], step: Mapping[str, Any],
             stage: str) -> Tuple[List[ControlMatch], List[str]]:
    """``(Controls that matched, names of Controls that could not be evaluated)``."""
    found: List[ControlMatch] = []
    errors: List[str] = []
    for control in definitions:
        data = control.get("data") or {}
        if not data.get("enabled", True):
            continue
        if not scope_matches(data.get("scope") or {}, stage=stage, step_type=str(step.get("type") or ""),
                             step_name=str(step.get("name") or "")):
            continue
        try:
            hit = matches(data.get("condition") or {}, step)
        except (ValueError, re.error, TypeError):
            errors.append(str(control.get("name") or "unnamed"))
            continue
        if hit:
            action = data.get("action") or {}
            found.append(ControlMatch(
                name=str(control.get("name") or "unnamed"),
                action=str(action.get("decision") or "observe").lower(),
                message=str((action.get("steering_context") or {}).get("message") or "").strip(),
            ))
    return found, errors


def validate(definitions: List[Mapping[str, Any]]) -> List[str]:
    """Problems that would stop these definitions working on the server."""
    problems: List[str] = []
    names = set()

    def walk(name: str, node: Mapping[str, Any]) -> None:
        for key in ("and", "or"):
            if key in node:
                for child in node[key]:
                    walk(name, child)
                return
        if "not" in node:
            walk(name, node["not"])
            return
        evaluator = node.get("evaluator") or {}
        if evaluator.get("name") == "regex":
            problem = re2_problem(str((evaluator.get("config") or {}).get("pattern") or ""))
            if problem:
                problems.append(f"{name}: {problem}")
        elif evaluator.get("name") != "list":
            problems.append(f"{name}: evaluator {evaluator.get('name')!r} cannot be checked locally")

    for control in definitions:
        name = str(control.get("name") or "")
        if not name:
            problems.append("a Control has no name")
            continue
        if name in names:
            problems.append(f"{name}: defined twice")
        names.add(name)
        data = control.get("data") or {}
        decision = str((data.get("action") or {}).get("decision") or "")
        if decision not in ("deny", "steer", "observe"):
            problems.append(f"{name}: action must be deny, steer or observe (got {decision!r})")
        if not data.get("condition"):
            problems.append(f"{name}: no condition")
        else:
            walk(name, data["condition"])
    return problems


def find(definitions: List[Mapping[str, Any]], name: str) -> Optional[Mapping[str, Any]]:
    return next((c for c in definitions if c.get("name") == name), None)


def step(step_type: str, name: str, *, input: Any, output: Any = None,  # noqa: A002 - the wire name
         context: Optional[Mapping[str, str]] = None, with_output: bool = False) -> Dict[str, Any]:
    """The step object, as the Controls server receives it."""
    built: Dict[str, Any] = {"type": step_type, "name": name, "input": input,
                             "context": dict(context or {})}
    if with_output:
        built["output"] = output
    return built
