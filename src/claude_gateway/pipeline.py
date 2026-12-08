"""Run every configured check over one event, in order.

The pipeline is where the gateway's own guarantees live, so no inspector has
to get them right:

- order is the order in config.toml;
- each check has a deadline;
- a check that cannot answer is "open" (traffic passes, the failure is
  recorded) or "closed" (traffic is blocked), per its block;
- in enforce mode a block stops the list, so a later service never receives
  traffic an earlier one refused;
- in monitor mode every check runs and nothing is blocked.
"""
from __future__ import annotations

import asyncio
import logging
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Tuple

from .config import Config, InspectorConfig
from .events import Decision, GatewayEvent, Outcome, Stage, Verdict, strongest
from .inspectors import Inspector, InspectorLoadError, load_class

logger = logging.getLogger("claude_gateway.pipeline")

_RECORD_TURN_TIMEOUT_S = 20.0


class _Broken(Inspector):
    """Stands in for a check that could not be loaded or built, so its
    ``fail_mode`` still applies. A fail-closed check that is misconfigured
    must block, not vanish from the list."""

    def __init__(self, name: str, problem: str) -> None:
        super().__init__(name, {}, {})
        self.problem = problem

    async def inspect(self, event: GatewayEvent) -> Verdict:
        return Verdict(error=self.problem)

    def health(self) -> Dict[str, Any]:
        return {"ok": False, "error": self.problem}


class Pipeline:
    def __init__(self, entries: List[Tuple[InspectorConfig, Inspector]]) -> None:
        self.entries = entries

    @classmethod
    def build(cls, cfg: Config, secrets: Mapping[str, str]) -> "Pipeline":
        for folder in cfg.plugin_dirs:
            resolved = str(Path(folder).expanduser())
            if resolved not in sys.path:
                sys.path.append(resolved)
        entries: List[Tuple[InspectorConfig, Inspector]] = []
        for icfg in cfg.inspectors:
            if not icfg.enabled:
                continue
            try:
                inspector: Inspector = load_class(icfg.type)(icfg.name, icfg.settings, secrets)
            except InspectorLoadError as exc:
                logger.error("inspector %r: %s", icfg.name, exc)
                inspector = _Broken(icfg.name, str(exc))
            except Exception as exc:  # noqa: BLE001 - a constructor may raise anything
                logger.error("inspector %r could not start: %s: %s", icfg.name, type(exc).__name__, exc)
                inspector = _Broken(icfg.name, f"could not start: {type(exc).__name__}: {exc}")
            entries.append((icfg, inspector))
        return cls(entries)

    async def startup(self) -> None:
        for i, (icfg, inspector) in enumerate(self.entries):
            try:
                await inspector.startup()
            except Exception as exc:  # noqa: BLE001
                logger.error("inspector %r failed to start: %s: %s", icfg.name, type(exc).__name__, exc)
                self.entries[i] = (icfg, _Broken(icfg.name, f"failed to start: {type(exc).__name__}: {exc}"))

    async def shutdown(self) -> None:
        for icfg, inspector in self.entries:
            try:
                await asyncio.wait_for(inspector.shutdown(), timeout=10.0)
            except Exception as exc:  # noqa: BLE001
                logger.warning("inspector %r did not shut down cleanly: %s", icfg.name, exc)

    @staticmethod
    def _wants(icfg: InspectorConfig, inspector: Inspector, stage: Stage) -> bool:
        if stage not in inspector.supports:
            return False
        return not icfg.stages or stage.value in icfg.stages

    async def _ask(self, icfg: InspectorConfig, inspector: Inspector, event: GatewayEvent) -> Verdict:
        started = time.perf_counter()
        try:
            verdict = await asyncio.wait_for(inspector.inspect(event), timeout=icfg.timeout_seconds)
            if not isinstance(verdict, Verdict):
                raise TypeError(f"inspect() returned {type(verdict).__name__}, not a Verdict")
        except asyncio.TimeoutError:
            verdict = Verdict(error=f"no answer within {icfg.timeout_seconds:g}s")
        except Exception as exc:  # noqa: BLE001 - an inspector may raise anything
            logger.warning("inspector %r raised on a %s event", icfg.name, event.stage.value, exc_info=True)
            verdict = Verdict(error=f"{type(exc).__name__}: {exc}"[:300])
        verdict.inspector = icfg.name
        verdict.duration_ms = round((time.perf_counter() - started) * 1000, 1)
        if verdict.error:
            if icfg.fail_mode == "closed":
                verdict.decision = Decision.DENY
                verdict.fail_closed = True
                verdict.message = (f"The {icfg.name} check could not answer, and it is set to block "
                                   f"when that happens ({verdict.error}).")
            else:
                verdict.decision = Decision.ERROR
        return verdict

    async def run(self, event: GatewayEvent, mode: str = "enforce") -> Outcome:
        started = time.perf_counter()
        enforce = mode == "enforce"
        verdicts: List[Verdict] = []
        for icfg, inspector in self.entries:
            if not self._wants(icfg, inspector, event.stage):
                continue
            verdict = await self._ask(icfg, inspector, event)
            verdicts.append(verdict)
            if enforce and verdict.decision is Decision.DENY:
                break
        decision = strongest([v.decision for v in verdicts])
        message = next((v.message for v in verdicts if v.decision is decision and v.message), "")
        return Outcome(event=event, decision=decision, message=message, verdicts=verdicts, mode=mode,
                       enforced=enforce, duration_ms=round((time.perf_counter() - started) * 1000, 1))

    async def record_turn(self, turn: Any) -> None:
        for icfg, inspector in self.entries:
            try:
                await asyncio.wait_for(inspector.record_turn(turn), timeout=_RECORD_TURN_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001 - logging a turn never breaks the gateway
                logger.warning("inspector %r could not record the turn: %s: %s",
                               icfg.name, type(exc).__name__, exc)

    def health(self) -> List[Dict[str, Any]]:
        report = []
        for icfg, inspector in self.entries:
            try:
                detail = dict(inspector.health() or {})
            except Exception as exc:  # noqa: BLE001
                detail = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            report.append({"name": icfg.name, "type": icfg.type, "fail_mode": icfg.fail_mode,
                           "timeout_seconds": icfg.timeout_seconds,
                           "stages": icfg.stages or sorted(s.value for s in inspector.supports),
                           **detail})
        return report
