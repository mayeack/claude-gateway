"""Log each finished turn to Splunk Agent Observability as one trace.

    trace "claude turn"
      workflow  claude_code_turn        the question, and what the person was shown
        control <Control name>          one per check of the question (pre)
        control <Control name>          one per check of a tool call, before its tool
        tool    <tool name>             403 when a Control refused it
        llm     chat                    the question and the model's answer
        control <Control name>          one per check of the answer (post)

The Agent stream's evaluators score the ``llm`` span; the control spans feed
the stream's Control view. Checks made by other inspectors (Cisco AI Defense,
Cisco Duo, ...) are logged as control spans too, named ``<inspector>:<rule>``,
so one trace shows every decision made about a turn.

Sinks: ``file`` writes the same record to ``turns.jsonl`` on this machine;
``splunk_ao`` sends it with the ``splunk-ao`` SDK. The SDK can block on the
network without a deadline, so every SDK call here runs on a worker thread
under one, and nothing on the path of a Claude request ever waits for it.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ... import paths
from ...journal import append_jsonl
from ...redact import redact_text

logger = logging.getLogger("claude_gateway.agent_observability")

ROOT_SPAN = "claude_code_turn"
LLM_SPAN = "chat"
_NOT_SHOWN = {
    "blocked": "(the gateway blocked this question)",
    "interrupted": "(the turn was interrupted before an answer)",
    "error": "(the turn ended with an error)",
}

_CALL_TIMEOUT_S = 30.0
_EXPORT_TIMEOUT_S = 8.0
_EXPORT_QUEUE_SIZE = 1024
_EXPORT_BATCH_SIZE = 512
_QUEUE_SIZE = 200
_BUILD_BACKOFF_S = 60.0
_SESSION_BACKOFF_S = 300.0
_SESSION_CACHE = 256
_MAX_CONSECUTIVE_FAILURES = 5
_STOP = object()


class TurnEmitError(RuntimeError):
    pass


class SdkCallTimeout(RuntimeError):
    pass


# ------------------------------------------------------------------ helpers
def _utc(ts: Any) -> Optional[datetime]:
    """Epoch seconds -> naive UTC datetime, which is what the SDK expects."""
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError, OSError):
        return None


def _ns(ms: Any) -> Optional[int]:
    try:
        return int(float(ms) * 1_000_000) if ms is not None else None
    except (TypeError, ValueError):
        return None


def _scalar(value: Any) -> Any:
    """Span metadata accepts str | bool | int | float | None."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return str(value)


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def metadata(rec: Dict[str, Any], version: str = "") -> Dict[str, Any]:
    """Flat facts that ride on every span, so a stream can be filtered on them."""
    tools = rec.get("tools") or []
    meta: Dict[str, Any] = {k: _scalar(v) for k, v in (rec.get("context") or {}).items()}
    meta.update({
        "surface": str(rec.get("surface") or ""),
        "session_id": str(rec.get("session_id") or ""),
        "turn_id": str(rec.get("turn_id") or ""),
        "gateway_mode": str(rec.get("mode") or ""),
        "turn_outcome": str(rec.get("status") or ""),
        "control_decision_pre": str(rec.get("decision_prompt") or "not_run"),
        "control_decision_tools": str(rec.get("decision_tools") or "not_run"),
        "control_decision_post": str(rec.get("decision_answer") or "not_run"),
        "controls_matched": ",".join(rec.get("matched") or []),
        "tool_calls": len(tools),
        "tools_denied": sum(1 for t in tools if t.get("status") == "denied"),
        "redactions": sum(int(o.get("redactions") or 0) for o in rec.get("outcomes") or []),
        "steer_attempts": int(rec.get("steer_attempts") or 0),
        "question_seen": not rec.get("implicit"),
    })
    if rec.get("model"):
        meta["model"] = str(rec["model"])
    usage = rec.get("usage") or {}
    for key in ("cache_read_input_tokens", "cache_creation_input_tokens", "api_calls"):
        if usage.get(key) is not None:
            meta[key] = int(usage[key])
    if version:
        meta["gateway_version"] = version
    return meta


class _ControlSpans:
    """Adds control spans when the logger and the SDK support them."""

    def __init__(self, lg: Any, agent_name: str) -> None:
        self._lg = lg
        self._agent_name = agent_name
        self._result = self._stage = self._applies = None
        if not hasattr(lg, "add_control_span"):
            return
        try:
            from splunk_ao.logger.control import ControlAppliesTo, ControlCheckStage, ControlResult
            self._result, self._stage, self._applies = ControlResult, ControlCheckStage, ControlAppliesTo
        except Exception:  # noqa: BLE001 - an SDK without control spans, or a test double
            control = getattr(lg, "control_types", None)
            if control:
                self._result, self._stage, self._applies = control

    def add(self, outcome: Dict[str, Any], *, judged: str, meta: Dict[str, Any], stage: str,
            applies_to: str) -> None:
        if self._result is None:
            return
        created = _utc(outcome.get("at"))
        for verdict in outcome.get("verdicts") or []:
            inspector = str(verdict.get("inspector") or "check")
            errored = bool(verdict.get("error"))
            span_meta = dict(meta)
            span_meta.update({
                "inspector": inspector,
                "control_stage": stage,
                "control_decision": str(verdict.get("decision") or ""),
                "control_enforced": bool(outcome.get("enforced")),
                "control_errored": errored,
                "control_fail_closed": bool(verdict.get("fail_closed")),
            })
            detail = verdict.get("detail") or {}
            for key in ("transport", "target"):
                if detail.get(key):
                    span_meta[f"control_{key}"] = str(detail[key])
            matches = verdict.get("matches") or []
            native = inspector == "agent_observability"
            names = [(m.get("name") if native else f"{inspector}:{m.get('name')}", m.get("action"),
                      m.get("confidence")) for m in matches] or [(f"{inspector}-{stage}", "observe", None)]
            for name, action, confidence in names:
                self._lg.add_control_span(
                    input=judged,
                    output=self._result(
                        action=action if action in ("deny", "steer", "observe") else "observe",
                        matched=bool(matches), confidence=confidence,
                        error_message=str(verdict.get("error"))[:500] if errored else None),
                    name=str(name), created_at=created, duration_ns=_ns(verdict.get("duration_ms")),
                    metadata=span_meta, status_code=500 if errored else 200,
                    agent_name=self._agent_name or None,
                    check_stage=self._stage(stage), applies_to=self._applies(applies_to))


def build_trace(lg: Any, rec: Dict[str, Any], *, agent_name: str = "claude-gateway",
                version: str = "") -> None:
    """Emit one turn through ``lg`` (anything with the SplunkAOLogger span
    methods). No network, no state: tests drive it with a stand-in logger."""
    meta = metadata(rec, version)
    start = _utc(rec.get("started_at"))
    total_ns = _ns(rec.get("duration_ms"))
    status = str(rec.get("status") or "")
    question = str(rec.get("prompt") or "") or "(the gateway did not see this turn's question)"
    answer = str(rec.get("answer") or "")
    shown = str(rec.get("shown") or "") or answer or _NOT_SHOWN.get(status, "(no answer)")
    outcomes: List[Dict[str, Any]] = list(rec.get("outcomes") or [])

    try:
        trace = lg.start_trace(input=question, name="claude turn", metadata=meta, created_at=start,
                               external_id=str(rec.get("turn_id") or "") or None)
    except Exception as exc:  # noqa: BLE001 - a dangling parent raises ValueError in the SDK
        raise TurnEmitError(f"start_trace raised {type(exc).__name__}: {exc}") from exc
    if trace is None:
        raise TurnEmitError("start_trace returned None")

    lg.add_workflow_span(input=question, output=shown, name=ROOT_SPAN, metadata=meta,
                         created_at=start, duration_ns=total_ns)
    controls = _ControlSpans(lg, agent_name)

    for outcome in outcomes:
        if outcome.get("stage") == "prompt":
            controls.add(outcome, judged=question, meta=meta, stage="pre", applies_to="llm_call")

    step = 0
    for call in sorted(rec.get("tools") or [], key=lambda c: float(c.get("started_at") or 0.0)):
        step += 1
        arguments = _text(call.get("input"))
        tool_meta = dict(meta)
        tool_meta.update({"tool_status": str(call.get("status") or ""),
                          "mcp_server": str(call.get("mcp_server") or ""),
                          "agent_type": str(call.get("agent_type") or meta.get("agent_type") or "")})
        mine = [o for o in outcomes if o.get("tool_use_id") and o.get("tool_use_id") == call.get("tool_use_id")]
        for outcome in mine:
            if outcome.get("stage") == "tool_call":
                controls.add(outcome, judged=arguments, meta=tool_meta, stage="pre", applies_to="tool_call")
        status_code = {"ok": 200, "pending": 200, "denied": 403}.get(str(call.get("status")), 500)
        lg.add_tool_span(input=arguments, output=str(call.get("output") or ""),
                         name=str(call.get("name") or "tool"),
                         tool_call_id=str(call.get("tool_use_id") or "") or None, step_number=step,
                         status_code=status_code, created_at=_utc(call.get("started_at")),
                         duration_ns=_ns(call.get("duration_ms")), metadata=tool_meta)
        for outcome in mine:
            if outcome.get("stage") == "tool_result":
                controls.add(outcome, judged=str(call.get("output") or ""), meta=tool_meta, stage="post",
                             applies_to="tool_call")

    # The model was called unless the question itself was blocked.
    if status != "blocked":
        usage = rec.get("usage") or {}
        lg.add_llm_span(input=question, output=answer or _NOT_SHOWN.get(status, "(no answer)"),
                        model=str(rec.get("model") or "claude"), name=LLM_SPAN,
                        num_input_tokens=usage.get("input_tokens"),
                        num_output_tokens=usage.get("output_tokens"),
                        created_at=start, duration_ns=total_ns, metadata=meta)

    for outcome in outcomes:
        if outcome.get("stage") == "response":
            controls.add(outcome, judged=str(outcome.get("text") or answer), meta=meta, stage="post",
                         applies_to="llm_call")

    lg.conclude(output=shown, duration_ns=total_ns)   # the workflow span
    lg.conclude(output=shown, duration_ns=total_ns)   # the trace envelope


# ------------------------------------------------------------ export watch
class _LastErrorLine(logging.Handler):
    """Keeps the last error line a library logged while one export ran."""

    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.line = ""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.line = record.getMessage()
        except Exception:  # noqa: BLE001 - a log line must never break an export
            pass


class ExportWatch:
    """Sits around the SDK's exporter and remembers how each export ended.

    The SDK's own health only tells a batch the service accepted from one it
    rejected. A batch that never arrived, or one sent with a token the service
    refused, leaves that health "unknown", and the flush still returns
    normally. Without this watch such a turn would be counted as logged.
    """

    _EXPORTER_LOG = "opentelemetry.exporter.otlp.proto.http.trace_exporter"

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._lock = threading.Lock()
        self.sent = 0               # batches the service accepted
        self.failed = 0             # batches it never got, refused or rejected
        self.last_failure = ""

    @property
    def export_health(self) -> Any:      # the SDK reads this from its exporter
        return getattr(self._inner, "export_health", None)

    def export(self, spans: Any) -> Any:
        from opentelemetry.sdk.trace.export import SpanExportResult

        catcher = _LastErrorLine()
        exporter_log = logging.getLogger(self._EXPORTER_LOG)
        exporter_log.addHandler(catcher)
        try:
            result = self._inner.export(spans)
        except Exception as exc:  # noqa: BLE001 - no route, name not found, TLS, ...
            # Returned as a failure rather than raised: the batch processor
            # would log a full traceback for every turn while the machine is offline.
            self._note(False, f"{type(exc).__name__}: {exc}")
            return SpanExportResult.FAILURE
        finally:
            exporter_log.removeHandler(catcher)
        if result == SpanExportResult.SUCCESS:
            self._note(True, "")
            return result
        health = self.export_health
        rejected = getattr(getattr(health, "last_failure", None), "message", "") \
            if getattr(health, "healthy", None) is False else ""
        self._note(False, rejected or catcher.line or "the export failed")
        return result

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return bool(self._inner.force_flush(timeout_millis))

    def _note(self, ok: bool, reason: str) -> None:
        with self._lock:
            if ok:
                self.sent += 1
            else:
                self.failed += 1
                self.last_failure = " ".join(redact_text(reason)[0].split())[:240]


# -------------------------------------------------------------------- sinks
class FileSink:
    kind = "file"

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path
        self.written = 0
        self.last_error = ""

    def submit(self, rec: Dict[str, Any]) -> bool:
        try:
            append_jsonl(self._path or paths.turns_file(), rec)
            self.written += 1
            return True
        except OSError as exc:
            self.last_error = str(exc)
            return False

    def status(self) -> Dict[str, Any]:
        return {"sink": "file", "path": str(self._path or paths.turns_file()),
                "turns_logged": self.written, "last_error": self.last_error}

    def shutdown(self, timeout: float = 5.0) -> None:  # noqa: ARG002
        return None


def _bounded_call(what: str, fn: Callable[..., Any], *args: Any, timeout: float = _CALL_TIMEOUT_S,
                  **kwargs: Any) -> Any:
    """Run one SDK call under a hard deadline, on a throwaway daemon thread.
    A Python thread cannot be interrupted, so an overrun call is abandoned
    where it is and ``SdkCallTimeout`` is raised; the caller rebuilds the
    logger rather than reuse one whose I/O is wedged."""
    box: Dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            box["error"] = exc

    thread = threading.Thread(target=run, name=f"claude-gateway-ao:{what}", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise SdkCallTimeout(f"{what} exceeded {timeout:.0f}s")
    if "error" in box:
        raise box["error"]
    return box.get("value")


class SplunkAOSink:
    """Send turns with the ``splunk-ao`` SDK, from one worker thread."""

    kind = "splunk_ao"

    def __init__(self, *, realm: str, project: str, stream: str, agent_name: str,
                 ingest_token: str, api_token: str, version: str = "",
                 logger_factory: Optional[Callable[[], Any]] = None,
                 builder: Optional[Callable[[Any, Dict[str, Any]], None]] = None,
                 session_name: str = "Claude session") -> None:
        self.realm, self.project, self.stream = realm, project, stream
        #: Builds one turn's spans; the gateway's own ``build_trace`` unless
        #: another surface (Client Value) brings its own.
        self._builder = builder
        self._session_name = session_name
        self.agent_name, self.version = agent_name, version
        self._ingest_token, self._api_token = ingest_token, api_token
        self._logger_factory = logger_factory
        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=_QUEUE_SIZE)
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._lg: Any = None
        self._watch: Optional[ExportWatch] = None
        self._sessions: "OrderedDict[str, str]" = OrderedDict()
        self._build_backoff_until = 0.0
        self._sessions_backoff_until = 0.0
        self._consecutive_failures = 0
        self.turns_logged = 0
        self.dropped = 0
        self.last_error = ""
        self.last_logged_at = 0.0
        self.last_export = ""

    @property
    def configured(self) -> bool:
        return bool(self.realm and self._ingest_token)

    # ------------------------------------------------------------ interface
    def submit(self, rec: Dict[str, Any]) -> bool:
        if not self.configured and self._logger_factory is None:
            self.dropped += 1
            self.last_error = "not configured: set realm in config.toml and SPLUNK_AO_O11Y_TOKEN in secrets.env"
            return False
        self._ensure_worker()
        try:
            self._queue.put_nowait(rec)
            return True
        except queue.Full:
            self.dropped += 1
            self.last_error = "the trace queue is full; turns are being dropped"
            return False

    def status(self) -> Dict[str, Any]:
        return {"sink": "splunk_ao", "realm": self.realm, "project": self.project, "stream": self.stream,
                "configured": self.configured, "turns_logged": self.turns_logged, "dropped": self.dropped,
                "delivery_watched": self._watch is not None,
                "queued": self._queue.qsize(), "last_logged_at": self.last_logged_at or None,
                "last_export": self.last_export, "last_error": self.last_error}

    def shutdown(self, timeout: float = 8.0) -> None:
        thread = self._thread
        if thread is None or not thread.is_alive():
            return
        try:
            self._queue.put_nowait(_STOP)
        except queue.Full:
            pass
        thread.join(timeout)

    def drain(self, timeout: float = 5.0) -> bool:
        """Wait until everything queued so far has been handled (tests)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._queue.unfinished_tasks == 0:
                return True
            time.sleep(0.01)
        return False

    # --------------------------------------------------------------- worker
    def _ensure_worker(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._loop, name="claude-gateway-ao", daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is _STOP:
                    break
                self._emit(item)
            except BaseException:  # noqa: BLE001 - the loop must survive anything
                logger.warning("Agent Observability: unexpected error while logging a turn", exc_info=True)
            finally:
                self._queue.task_done()
        self._terminate()

    def _emit(self, rec: Dict[str, Any]) -> None:
        lg = self._ensure_logger()
        if lg is None:
            self.dropped += 1
            return
        try:
            self._recover_dangling(lg)
            ao_session = self._session_for(lg, rec.get("session_id"))
            if ao_session:
                lg.set_session(ao_session)
            else:
                lg.clear_session()        # never let the previous turn's session leak onto this one
            watch = self._watch
            failed_before = watch.failed if watch is not None else 0
            if self._builder is not None:
                self._builder(lg, rec)
            else:
                build_trace(lg, rec, agent_name=self.agent_name, version=self.version)
            flush_errors: List[BaseException] = []
            _bounded_call("flush", lg.flush, on_error=flush_errors.append)
            self.last_export, problem = self._delivery(lg, flush_errors, watch, failed_before)
            if problem:
                raise TurnEmitError(problem)
            self._consecutive_failures = 0
            self.turns_logged += 1
            self.last_logged_at = time.time()
            self.last_error = ""
            logger.info("Agent Observability: logged turn %s to %s / %s (export=%s)",
                        str(rec.get("turn_id"))[:8], self.project, self.stream, self.last_export)
        except Exception as exc:  # noqa: BLE001 - logging a turn never escapes the worker
            self._consecutive_failures += 1
            self.dropped += 1
            self.last_error = (str(exc) if isinstance(exc, TurnEmitError) else f"{type(exc).__name__}: {exc}")[:300]
            logger.warning("Agent Observability: could not log a turn (%s)", self.last_error)
            try:
                lg.reset_parent_tracking()
            except Exception:  # noqa: BLE001
                pass
            if isinstance(exc, SdkCallTimeout) or self._consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
                # Wedged I/O or a run of failures: rebuild on fresh sockets later.
                self._terminate()
                self._consecutive_failures = 0
                self._build_backoff_until = time.monotonic() + _BUILD_BACKOFF_S

    @staticmethod
    def _delivery(lg: Any, flush_errors: List[BaseException], watch: Optional[ExportWatch],
                  failed_before: int) -> "tuple[str, str]":
        """How this turn's export ended: a short label for the status, and the
        problem to report when the service did not take the turn."""
        if flush_errors:
            return "flush-error", f"the export did not finish: {flush_errors[-1]}"
        if watch is not None and watch.failed > failed_before:
            return "failed", f"Agent Observability did not take the turn: {watch.last_failure}"
        health = getattr(lg, "export_health", None)
        healthy = getattr(health, "healthy", None)
        if healthy is False:
            detail = getattr(getattr(health, "last_failure", None), "message", "") or "no reason given"
            return "rejected", f"Agent Observability rejected the turn: {detail}"
        return ("healthy" if healthy is True else "unknown"), ""

    @staticmethod
    def _recover_dangling(lg: Any) -> None:
        """A build that died half-way leaves a parent on the logger, and the
        next ``start_trace`` then raises."""
        try:
            dangling = bool(lg.has_active_trace()) or lg.current_parent() is not None
        except Exception:  # noqa: BLE001
            dangling = True
        if dangling:
            lg.conclude(conclude_all=True)
            lg.reset_parent_tracking()

    def _session_for(self, lg: Any, session_id: Any) -> Optional[str]:
        """Claude session id -> Agent Observability session id, once per
        session. Best effort: on failure, log turns without a session and try
        again in five minutes."""
        if not session_id:
            return None
        sid = str(session_id)
        cached = self._sessions.get(sid)
        if cached:
            self._sessions.move_to_end(sid)
            return cached
        if time.monotonic() < self._sessions_backoff_until:
            return None
        try:
            ao_session = _bounded_call("start_session", lg.start_session,
                                       name=f"{self._session_name} {sid[:8]}", external_id=sid)
            if not ao_session:
                raise RuntimeError("start_session returned nothing")
        except Exception as exc:  # noqa: BLE001 - 401/403, project lookup, timeout, ...
            detail = f"{type(exc).__name__}: {exc}"[:200]
            if not self._api_token:
                detail = ("SPLUNK_AO_O11Y_API_TOKEN is not set, so sessions cannot be created "
                          f"({detail})")
            logger.warning("Agent Observability: sessions unavailable (%s); logging turns without one", detail)
            self._sessions_backoff_until = time.monotonic() + _SESSION_BACKOFF_S
            return None
        self._sessions[sid] = str(ao_session)
        while len(self._sessions) > _SESSION_CACHE:
            self._sessions.popitem(last=False)
        return str(ao_session)

    # --------------------------------------------------------------- logger
    def _ensure_logger(self) -> Any:
        if self._lg is not None:
            return self._lg
        if time.monotonic() < self._build_backoff_until:
            return None
        try:
            self._lg = self._logger_factory() if self._logger_factory else self._build_logger()
        except Exception as exc:  # noqa: BLE001 - missing package, missing or ambiguous configuration, ...
            self.last_error = f"cannot start the Agent Observability logger: {type(exc).__name__}: {exc}"[:300]
            logger.warning("%s; retrying in %.0fs", self.last_error, _BUILD_BACKOFF_S)
            self._build_backoff_until = time.monotonic() + _BUILD_BACKOFF_S
            return None
        return self._lg

    def _build_logger(self) -> Any:
        """Build the SDK logger. No network call happens here; the project and
        the Agent stream are created by the server on first ingest."""
        # The SDK reads its settings from the environment of this process.
        os.environ["SPLUNK_AO_REALM"] = self.realm
        os.environ["SPLUNK_AO_O11Y_TOKEN"] = self._ingest_token
        if self._api_token:
            os.environ["SPLUNK_AO_O11Y_API_TOKEN"] = self._api_token
        os.environ["SPLUNK_AO_PROJECT"] = self.project
        # Set alongside the realm, the standalone key makes the SDK refuse to start.
        os.environ.pop("SPLUNK_AO_API_KEY", None)
        os.environ.setdefault("SPLUNK_AO_LOG_LEVEL", "WARNING")
        sdk_log = logging.getLogger("splunk_ao")
        if sdk_log.level == logging.NOTSET or sdk_log.level > logging.WARNING:
            sdk_log.setLevel(logging.WARNING)
        from splunk_ao import SplunkAOLogger  # lazy: the gateway runs without the package
        _tolerate_unknown_user_roles()
        sink, self._watch = _bounded_sink(self.project, self.stream)
        if sink is None:
            return SplunkAOLogger(project=self.project, agent_stream=self.stream)
        return SplunkAOLogger(project=self.project, agent_stream=self.stream, _sink=sink)

    def _terminate(self) -> None:
        lg, self._lg = self._lg, None
        self._watch = None
        if lg is None:
            return
        try:
            _bounded_call("terminate", lg.terminate)
        except Exception:  # noqa: BLE001 - the reference is dropped either way
            logger.debug("Agent Observability: terminate failed", exc_info=True)


def _tolerate_unknown_user_roles() -> None:
    """Let the SDK parse a user role it has never heard of instead of raising.
    Creating a session looks the project up, and a role added to the service
    after this SDK version was released otherwise fails that lookup."""
    try:
        from splunk_ao.resources.models.user_role import UserRole
    except Exception:  # noqa: BLE001 - layout moved; sessions keep their old behaviour
        return
    if getattr(UserRole, "_gateway_tolerant", False):
        return

    def _missing_(cls, value):  # type: ignore[no-untyped-def]
        if not isinstance(value, str):
            return None
        member = str.__new__(cls, value)
        member._name_ = value.upper()
        member._value_ = value
        return member

    try:
        UserRole._missing_ = classmethod(_missing_)  # type: ignore[assignment]
        UserRole._gateway_tolerant = True  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass


def _bounded_sink(project: str, stream: str) -> "tuple[Any, Optional[ExportWatch]]":
    """The SDK's own span sink, built with an explicit export timeout and queue
    size, around an exporter the gateway can watch. The SDK's flush ignores its
    time budget, so bounding these two is the only way to bound how long a
    flush can take against a dead connection. Returns ``(None, None)`` if the
    SDK's layout differs; the logger then uses its default, unwatched."""
    try:
        from splunk_ao.deployment import DeploymentMode, O11yConfig, resolve_deployment
        from splunk_ao.exporter.config import resolve_routing
        from splunk_ao.exporter.o11y import build_o11y_exporter
        from splunk_ao.exporter.sink import BatchConfig, build_span_sink

        if resolve_deployment() != DeploymentMode.O11Y:
            return None, None
        routing = resolve_routing(DeploymentMode.O11Y, project=project, agent_stream=stream)
        watch = ExportWatch(build_o11y_exporter(O11yConfig.from_env(), routing, timeout=_EXPORT_TIMEOUT_S))
        return build_span_sink(watch, BatchConfig(max_queue_size=_EXPORT_QUEUE_SIZE,
                                                  max_export_batch_size=_EXPORT_BATCH_SIZE)), watch
    except Exception as exc:  # noqa: BLE001 - never block the build over the bound
        logger.warning("Agent Observability: cannot bound the export timeout (%s: %s); using the SDK default",
                       type(exc).__name__, exc)
        return None, None


class NullSink:
    kind = "off"

    def submit(self, rec: Dict[str, Any]) -> bool:  # noqa: ARG002
        return False

    def status(self) -> Dict[str, Any]:
        return {"sink": "off"}

    def shutdown(self, timeout: float = 0.0) -> None:  # noqa: ARG002
        return None
