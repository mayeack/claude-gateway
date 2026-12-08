"""A second, tiny check that needs no service: regular expressions from config.

It exists for two reasons. It is useful on its own for a quick local rule.
And it shows that the gateway runs more than one check in order: put it before
or after Agent Observability in config.toml and both decide.

    [[inspectors]]
    name = "house_rules"
    type = "local_rules"

      [[inspectors.rules]]
      name = "no-customer-names"
      stages = ["prompt", "response"]      # prompt | tool_call | tool_result | response
      pattern = "(?i)\\\\bacme corp\\\\b"
      action = "deny"                      # deny | steer | observe
      message = "Customer names stay out of Claude."
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Mapping

from ..events import ControlMatch, Decision, GatewayEvent, Stage, Verdict
from .base import Inspector

_ACTIONS = ("deny", "steer", "observe")


class LocalRulesInspector(Inspector):
    def __init__(self, name: str, settings: Mapping[str, Any], secrets: Mapping[str, str]) -> None:
        super().__init__(name, settings, secrets)
        self.rules: List[Dict[str, Any]] = []
        for i, raw in enumerate(settings.get("rules") or []):
            rule_name = str(raw.get("name") or f"rule-{i + 1}")
            action = str(raw.get("action") or "deny").lower()
            if action not in _ACTIONS:
                raise ValueError(f"rule {rule_name!r}: action must be one of {', '.join(_ACTIONS)}")
            stages = {Stage(s) for s in (raw.get("stages") or [s.value for s in Stage])}
            self.rules.append({
                "name": rule_name, "action": action, "stages": stages,
                "pattern": re.compile(str(raw.get("pattern") or "")),
                "message": str(raw.get("message") or ""),
            })
        self.evaluations = 0

    @staticmethod
    def _subject(event: GatewayEvent) -> str:
        if event.stage in (Stage.PROMPT, Stage.RESPONSE):
            return event.text
        parts = [event.tool_name, json.dumps(event.tool_input, ensure_ascii=False, default=str)]
        if event.stage is Stage.TOOL_RESULT:
            parts.append(event.tool_output if isinstance(event.tool_output, str)
                         else json.dumps(event.tool_output, ensure_ascii=False, default=str))
        return "\n".join(parts)

    async def inspect(self, event: GatewayEvent) -> Verdict:
        self.evaluations += 1
        subject = self._subject(event)
        matches = [ControlMatch(name=r["name"], action=r["action"], message=r["message"])
                   for r in self.rules if event.stage in r["stages"] and r["pattern"].search(subject)]
        verdict = Verdict(matches=matches, detail={"transport": "local"})
        for action, decision in (("deny", Decision.DENY), ("steer", Decision.STEER), ("observe", Decision.OBSERVE)):
            hit = next((m for m in matches if m.action == action), None)
            if hit:
                verdict.decision = decision
                verdict.message = hit.message or f"Rule {hit.name} matched."
                break
        return verdict

    def health(self) -> Dict[str, Any]:
        return {"ok": True, "rules": len(self.rules), "evaluations": self.evaluations}
