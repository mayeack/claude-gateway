"""Checks the gateway can run, and how to find one by name."""
from __future__ import annotations

import importlib
from typing import Dict, Type

from .base import Inspector

#: Built-in types. Anything else is ``"python.module:ClassName"``.
BUILTIN: Dict[str, str] = {
    "agent_observability": "claude_gateway.inspectors.agent_observability:AgentObservabilityInspector",
    "local_rules": "claude_gateway.inspectors.local_rules:LocalRulesInspector",
}


class InspectorLoadError(Exception):
    pass


def load_class(type_name: str) -> Type[Inspector]:
    target = BUILTIN.get(type_name, type_name)
    module_name, sep, class_name = target.partition(":")
    if not sep or not module_name or not class_name:
        known = ", ".join(sorted(BUILTIN))
        raise InspectorLoadError(
            f"unknown inspector type {type_name!r}: use one of {known}, or 'python.module:ClassName'")
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:  # noqa: BLE001 - any import failure is a config problem to report
        raise InspectorLoadError(f"cannot import {module_name!r}: {type(exc).__name__}: {exc}") from exc
    cls = getattr(module, class_name, None)
    if not isinstance(cls, type) or not issubclass(cls, Inspector):
        raise InspectorLoadError(f"{target!r} is not a subclass of claude_gateway.inspectors.base.Inspector")
    return cls


__all__ = ["BUILTIN", "Inspector", "InspectorLoadError", "load_class"]
