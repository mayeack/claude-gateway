"""The trace code against the real ``splunk-ao`` SDK.

Skipped unless the SDK is installed (``pip install -e ".[ao]"``). Nothing
leaves this machine. The SDK sends its spans with ``requests`` and makes its
API calls with ``httpx``; both are answered or refused here, one level above
the socket, and sockets are refused as well. (Refusing sockets alone is not
enough: the SDK runs its API calls on its own event loop, uvloop when that is
installed, which connects below Python's socket module.)

The SDK swallows most of its own errors and logs a warning instead, so the
tests also fail on a warning from the SDK: a call it quietly refused would
otherwise look like a pass.

Not covered here, because it needs the real service: that Agent Observability
accepts these spans and scores them, and creating a session.
"""
from __future__ import annotations

import logging
import socket
import uuid
from typing import Any, Dict, List

import pytest

pytest.importorskip("splunk_ao", reason='the Agent Observability SDK is not installed: pip install -e ".[ao]"')
pytest.importorskip("opentelemetry.sdk.trace.export.in_memory_span_exporter")

import httpx  # noqa: E402
import requests  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402
from splunk_ao import SplunkAOLogger  # noqa: E402
from splunk_ao.exporter.sink import BatchConfig, build_span_sink  # noqa: E402

from claude_gateway.inspectors.agent_observability import traces  # noqa: E402
from helpers import finished_turn  # noqa: E402

NOTICE = "[Claude Gateway withheld this answer."


TOKEN = "not-a-real-ingest-token"
INGEST = "https://ingest.us1.observability.splunkcloud.com/v2/trace/otlp"


class Network:
    """Everything the SDK tries to send. Span exports are answered from here
    (``status``, ``body``, or ``unreachable``); API calls and raw sockets are refused."""

    def __init__(self) -> None:
        self.exports: List[Any] = []
        self.api_calls: List[str] = []
        self.sockets: List[tuple] = []
        self.status = 200
        self.body = b""
        self.content_type = "application/json"
        self.unreachable = False

    @property
    def untouched(self) -> bool:
        return not (self.exports or self.api_calls or self.sockets)


@pytest.fixture(autouse=True)
def network(monkeypatch) -> Network:
    net = Network()

    def no_connect(self, address, *args, **kwargs):  # noqa: ANN001, ARG001
        net.sockets.append(("connect", address))
        raise OSError("offline test: no network")

    def no_lookup(host, *args, **kwargs):  # noqa: ANN001, ARG001
        net.sockets.append(("lookup", host))
        raise socket.gaierror("offline test: no network")

    def no_api(self, request, *args, **kwargs):  # noqa: ANN001, ARG001
        net.api_calls.append(f"{request.method} {request.url.host}{request.url.path}")
        raise httpx.ConnectError("offline test: no network", request=request)

    async def no_api_async(self, request, *args, **kwargs):  # noqa: ANN001, ARG001
        return no_api(self, request)

    def export(self, request, **kwargs):  # noqa: ANN001, ARG001
        net.exports.append(request)
        if net.unreachable:
            raise requests.exceptions.ConnectionError("offline test: no route to the service")
        response = requests.Response()
        response.status_code, response._content = net.status, net.body
        response.headers["Content-Type"] = net.content_type
        response.url, response.request = request.url, request
        response.reason = "OK" if net.status < 300 else "Unauthorized" if net.status == 401 else "Error"
        return response

    monkeypatch.setattr(socket.socket, "connect", no_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", no_connect)
    monkeypatch.setattr(socket, "getaddrinfo", no_lookup)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_api)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_api_async)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", export)
    return net


@pytest.fixture(autouse=True)
def sdk_settings(monkeypatch) -> None:
    """What the SDK reads from the environment. Set through monkeypatch so the
    values the gateway writes there itself are also undone after each test."""
    for name in ("SPLUNK_AO_API_KEY", "SPLUNK_AO_CONSOLE_URL", "SPLUNK_AO_API_URL", "SPLUNK_AO_O11Y_API_URL",
                 "SPLUNK_AO_O11Y_API_TOKEN", "SPLUNK_AO_AGENT_STREAM", "SPLUNK_AO_MODE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SPLUNK_AO_REALM", "us1")
    monkeypatch.setenv("SPLUNK_AO_O11Y_TOKEN", TOKEN)
    monkeypatch.setenv("SPLUNK_AO_PROJECT", "Claude Gateway")
    monkeypatch.setenv("SPLUNK_AO_LOG_LEVEL", "WARNING")


@pytest.fixture
def exported() -> InMemorySpanExporter:
    return InMemorySpanExporter()


@pytest.fixture
def lg(exported):
    """The SDK's real logger, sending to memory instead of to Splunk."""
    logger = SplunkAOLogger(project="Claude Gateway", agent_stream="Claude Code",
                            _sink=build_span_sink(exported, BatchConfig(schedule_delay_millis=60_000)))
    yield logger
    logger.terminate()


def sdk_complaints(caplog) -> List[str]:
    return [f"{r.name}: {r.getMessage()}" for r in caplog.records
            if r.levelno >= logging.WARNING and r.name.split(".")[0] in ("splunk_ao", "galileo_core", "galileo")]


def flushed(lg, exported) -> List[Any]:
    errors: List[BaseException] = []
    lg.flush(on_error=errors.append)
    assert errors == []
    return list(exported.get_finished_spans())


def by_kind(spans: List[Any]) -> Dict[str, List[Any]]:
    kinds: Dict[str, List[Any]] = {}
    for span in spans:
        kinds.setdefault(str(span.attributes.get("gen_ai.operation.name")), []).append(span)
    return kinds


def test_the_real_sdk_takes_every_call_a_turn_makes(lg, exported, caplog, network):
    with caplog.at_level(logging.WARNING):
        traces.build_trace(lg, finished_turn(), agent_name="claude-gateway", version="0.1.0")
        spans = flushed(lg, exported)
    assert sdk_complaints(caplog) == []
    assert network.untouched                                     # building and flushing to memory sent nothing
    kinds = by_kind(spans)
    assert {kind: len(found) for kind, found in kinds.items()} == {
        "invoke_workflow": 1, "control": 4, "execute_tool": 2, "chat": 1}
    assert len({span.context.trace_id for span in spans}) == 1   # one turn, one trace

    root = kinds["invoke_workflow"][0]
    assert root.parent is None and all(span.parent is not None for span in spans if span is not root)
    assert root.attributes["gen_ai.workflow.name"] == traces.ROOT_SPAN
    assert "list the files" in root.attributes["gen_ai.input.messages"]
    assert NOTICE in root.attributes["gen_ai.output.messages"]   # the turn's output is what the person was shown

    chat = kinds["chat"][0].attributes
    assert chat["gen_ai.request.model"] == "claude-fable-5-2"
    assert (str(chat["gen_ai.usage.input_tokens"]), str(chat["gen_ai.usage.output_tokens"])) == ("615", "60")
    assert "gateway test: withhold this answer" in chat["gen_ai.output.messages"]   # evaluators score what the model wrote
    assert NOTICE not in chat["gen_ai.output.messages"]

    controls = {span.attributes["agent_control.control_name"]: span.attributes for span in kinds["control"]}
    assert set(controls) == {"gateway-observe-prompts", "agent_observability-pre",
                             "gateway-block-destructive-command", "gateway-test-withhold-answer"}
    denied = controls["gateway-block-destructive-command"]
    assert (denied["agent_control.action"], denied["agent_control.check_stage"], denied["agent_control.applies_to"],
            str(denied["agent_control.matched"])) == ("deny", "pre", "tool_call", "True")
    withheld = controls["gateway-test-withhold-answer"]
    assert (withheld["agent_control.action"], withheld["agent_control.check_stage"],
            withheld["agent_control.applies_to"]) == ("deny", "post", "llm_call")
    assert str(controls["agent_observability-pre"]["agent_control.matched"]) == "False"   # checked, nothing matched
    assert all(attrs["agent_control.agent_name"] == "claude-gateway" for attrs in controls.values())

    ran, refused = sorted(kinds["execute_tool"], key=lambda span: str(span.attributes["splunk_ao.step_number"]))
    assert (ran.attributes["gen_ai.tool.name"], str(ran.attributes["splunk_ao.status_code"])) == ("Bash", "200")
    assert "a.py" in ran.attributes["gen_ai.tool.call.result"]
    assert str(refused.attributes["splunk_ao.status_code"]) == "403"
    assert "rm -rf" in refused.attributes["gen_ai.tool.call.arguments"]
    assert all('"gateway_version":"0.1.0"' in span.attributes["splunk_ao.metadata"] for span in spans)


def test_a_blocked_question_reaches_the_sdk_without_a_model_span(lg, exported, caplog):
    with caplog.at_level(logging.WARNING):
        traces.build_trace(lg, finished_turn(blocked=True), agent_name="claude-gateway")
        kinds = by_kind(flushed(lg, exported))
    assert sdk_complaints(caplog) == []
    assert "chat" not in kinds and len(kinds["invoke_workflow"]) == 1
    names = {span.attributes["agent_control.control_name"] for span in kinds["control"]}
    assert "gateway-test-block-prompt" in names


def test_turns_logged_one_after_another_are_separate_traces_under_the_session_that_was_set(lg, exported, caplog):
    session = str(uuid.uuid4())
    with caplog.at_level(logging.WARNING):
        lg.set_session(session)
        traces.build_trace(lg, finished_turn(), agent_name="claude-gateway")
        assert lg.has_active_trace() is False and lg.current_parent() is None   # nothing left open for the next turn
        traces.build_trace(lg, finished_turn(blocked=True), agent_name="claude-gateway")
        spans = flushed(lg, exported)
    assert sdk_complaints(caplog) == []
    assert len({span.context.trace_id for span in spans}) == 2
    assert all(span.attributes.get("gen_ai.conversation.id") == session for span in spans)


def test_a_trace_left_half_built_is_closed_before_the_next_turn(lg, exported, caplog):
    with caplog.at_level(logging.WARNING):
        lg.start_trace(input="a turn that failed half-way", name="claude turn")
        assert lg.has_active_trace() is True
        traces.SplunkAOSink._recover_dangling(lg)
        assert lg.has_active_trace() is False and lg.current_parent() is None
        traces.build_trace(lg, finished_turn(blocked=True), agent_name="claude-gateway")
        spans = flushed(lg, exported)
    assert sdk_complaints(caplog) == []
    assert any(span.attributes.get("gen_ai.workflow.name") == traces.ROOT_SPAN for span in spans)


def real_sink(**kw: Any) -> traces.SplunkAOSink:
    """The sink as the gateway builds it: the SDK's own logger and exporter."""
    settings: Dict[str, Any] = dict(realm="us1", project="Claude Gateway", stream="Claude Code",
                                    agent_name="claude-gateway", ingest_token=TOKEN, api_token="", version="0.1.0")
    settings.update(kw)
    return traces.SplunkAOSink(**settings)


def turn_without_session(**kw: Any) -> dict:
    record = finished_turn(**kw)
    record["session_id"] = ""            # creating a session is an API call; see the test for that below
    return record


def test_the_gateway_builds_the_sdk_logger_with_its_own_export_deadline(caplog, network):
    sink = real_sink()
    with caplog.at_level(logging.WARNING):
        logger = sink._build_logger()
    try:
        assert isinstance(logger, SplunkAOLogger)
        assert (logger.project_name, logger.agent_stream_name) == ("Claude Gateway", "Claude Code")
        # No "cannot bound the export timeout" warning: the SDK still has the pieces the gateway reaches into.
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []
        assert isinstance(sink._watch, traces.ExportWatch) and logger._sink._exporter is sink._watch
        sender = getattr(sink._watch._inner, "delegate", None)   # the exporter that talks to the network
        if getattr(sender, "_timeout", None) is not None:
            assert sender._timeout == traces._EXPORT_TIMEOUT_S
        assert network.untouched                                 # building the logger does not call out
    finally:
        sink._lg = logger
        sink._terminate()


def test_the_sink_logs_a_turn_through_the_real_sdk(lg, exported, caplog, network):
    sink = real_sink(logger_factory=lambda: lg)
    with caplog.at_level(logging.WARNING):
        assert sink.submit(turn_without_session()) is True
        assert sink.drain(15) is True
    assert sdk_complaints(caplog) == []
    assert (sink.turns_logged, sink.dropped, sink.last_error) == (1, 0, "")
    assert sink.last_export == "unknown"                         # sent to memory: nothing acknowledged it
    assert len(exported.get_finished_spans()) == 8
    assert network.untouched


def test_a_delivered_turn_goes_to_the_realm_with_the_ingest_token(caplog, network):
    sink = real_sink()
    try:
        with caplog.at_level(logging.WARNING):
            assert sink.submit(turn_without_session()) and sink.drain(30)
        assert sdk_complaints(caplog) == []
        assert (sink.turns_logged, sink.dropped, sink.last_error, sink.last_export) == (1, 0, "", "healthy")
        assert sink.status()["delivery_watched"] is True
        [request] = network.exports
        assert (request.method, request.url) == ("POST", INGEST)
        assert request.headers["X-SF-Token"] == TOKEN
        body = bytes(request.body)
        for expected in (b"Claude Gateway", b"Claude Code", b"claude_code_turn", b"gateway-test-withhold-answer"):
            assert expected in body
        assert network.api_calls == [] and network.sockets == []
        assert TOKEN not in str(sink.status()) and TOKEN not in caplog.text
    finally:
        sink.shutdown()


def test_a_token_the_service_refuses_is_reported_and_the_turn_is_not_counted_as_logged(caplog, network):
    network.status, network.body = 401, b'{"message": "Unauthorized"}'
    sink = real_sink()
    try:
        with caplog.at_level(logging.WARNING):
            assert sink.submit(turn_without_session()) and sink.drain(30)
        assert (sink.turns_logged, sink.dropped, sink.last_export) == (0, 1, "failed")
        assert "did not take the turn" in sink.last_error and "401" in sink.last_error
        assert TOKEN not in sink.last_error and TOKEN not in caplog.text
    finally:
        sink.shutdown()


def test_spans_the_service_rejects_are_reported(network):
    network.body = b'{"partialSuccess": {"rejectedSpans": 3}}'      # HTTP 200, but it kept none of them
    sink = real_sink()
    try:
        assert sink.submit(turn_without_session()) and sink.drain(30)
        assert (sink.turns_logged, sink.dropped, sink.last_export) == (0, 1, "failed")
        assert "rejected" in sink.last_error and "Rejected spans: 3" in sink.last_error
    finally:
        sink.shutdown()


def test_an_unreachable_service_is_reported_once_per_turn_and_logging_resumes_when_it_is_back(caplog, network):
    network.unreachable = True
    sink = real_sink()
    try:
        with caplog.at_level(logging.WARNING):
            assert sink.submit(turn_without_session()) and sink.drain(30)
        assert (sink.turns_logged, sink.dropped, sink.last_export) == (0, 1, "failed")
        assert "ConnectionError" in sink.last_error
        # One line from the gateway, and no traceback from the libraries underneath.
        assert [r for r in caplog.records if r.exc_info] == []
        assert sum("could not log a turn" in r.getMessage() for r in caplog.records) == 1

        network.unreachable = False
        assert sink.submit(turn_without_session(blocked=True)) and sink.drain(30)
        assert (sink.turns_logged, sink.dropped, sink.last_error, sink.last_export) == (1, 1, "", "healthy")
    finally:
        sink.shutdown()


def test_when_a_session_cannot_be_created_the_turn_is_still_delivered(caplog, network):
    sink = real_sink()
    try:
        with caplog.at_level(logging.WARNING):
            assert sink.submit(finished_turn()) and sink.drain(60)     # this record carries Claude's session id
        assert network.api_calls != []                                  # the SDK did try, and was refused here
        assert any("sessions unavailable" in r.getMessage() for r in caplog.records)
        assert (sink.turns_logged, sink.dropped, sink.last_export) == (1, 0, "healthy")
        assert b"gen_ai.conversation.id" not in bytes(network.exports[-1].body)
    finally:
        sink.shutdown()
