"""The guarantees the gateway gives every check: order, deadline, what a
failed check means, and monitor mode."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from claude_gateway import config
from claude_gateway.events import Decision, GatewayEvent, Stage
from claude_gateway.pipeline import Pipeline
from conftest import make_config
from helpers import Scripted, pipeline_of

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def event(stage: Stage = Stage.PROMPT, text: str = "hello", **kw) -> GatewayEvent:
    return GatewayEvent(stage=stage, surface="test", session_id="s", turn_id="t", text=text, **kw)


def run(pipeline: Pipeline, ev: GatewayEvent, mode: str = "enforce"):
    return asyncio.run(pipeline.run(ev, mode))


def test_no_checks_means_allow():
    outcome = run(Pipeline([]), event())
    assert outcome.decision is Decision.ALLOW and not outcome.blocks and outcome.verdicts == []


def test_checks_run_in_the_configured_order():
    first, second = Scripted("first"), Scripted("second")
    outcome = run(pipeline_of(first, second), event())
    assert [v.inspector for v in outcome.verdicts] == ["first", "second"]
    assert outcome.decision is Decision.ALLOW


def test_a_block_stops_the_list_so_later_services_never_see_refused_traffic():
    first, second = Scripted("first", lambda e: Decision.DENY), Scripted("second")
    outcome = run(pipeline_of(first, second), event())
    assert outcome.blocks and outcome.message == "first says deny"
    assert second.seen == []
    assert outcome.matched == ["first-rule"]


def test_the_strongest_decision_wins_and_carries_its_own_message():
    steer, observe = Scripted("a", lambda e: Decision.STEER), Scripted("b", lambda e: Decision.OBSERVE)
    outcome = run(pipeline_of(observe, steer), event())
    assert outcome.decision is Decision.STEER and outcome.steers and outcome.message == "a says steer"


def test_monitor_mode_runs_every_check_and_blocks_nothing():
    first, second = Scripted("first", lambda e: Decision.DENY), Scripted("second")
    outcome = run(pipeline_of(first, second), event(), mode="monitor")
    assert outcome.decision is Decision.DENY          # reached and logged
    assert not outcome.blocks and not outcome.enforced
    assert len(second.seen) == 1                      # the list did not stop


@pytest.mark.parametrize("fail_mode, decision, blocks", [("closed", Decision.DENY, True),
                                                         ("open", Decision.ERROR, False)])
def test_a_check_that_raises_follows_its_fail_mode(fail_mode, decision, blocks):
    broken = Scripted("broken", lambda e: RuntimeError("service down"))
    outcome = run(pipeline_of(broken, fail_mode=fail_mode), event())
    verdict = outcome.verdicts[0]
    assert outcome.decision is decision and outcome.blocks is blocks
    assert verdict.error == "RuntimeError: service down" and verdict.fail_closed is blocks
    assert outcome.errors == ["broken: RuntimeError: service down"]
    if blocks:
        assert "could not answer" in outcome.message


@pytest.mark.parametrize("fail_mode, blocks", [("closed", True), ("open", False)])
def test_a_check_that_is_too_slow_follows_its_fail_mode(fail_mode, blocks):
    slow = Scripted("slow", lambda e: 5)
    outcome = run(pipeline_of(slow, fail_mode=fail_mode, timeout=0.05), event())
    assert outcome.blocks is blocks
    assert outcome.verdicts[0].error == "no answer within 0.05s"
    assert outcome.duration_ms < 2000


def test_a_check_that_returns_the_wrong_thing_is_a_failed_check():
    odd = Scripted("odd")
    odd.inspect = lambda e: _async("yes")           # type: ignore[assignment]
    outcome = run(pipeline_of(odd), event())
    assert outcome.blocks and "not a Verdict" in outcome.verdicts[0].error


async def _async(value):
    return value


def test_an_open_failure_does_not_hide_a_later_block():
    broken, strict = Scripted("broken", lambda e: RuntimeError("x")), Scripted("strict", lambda e: Decision.DENY)
    pipeline = Pipeline([(config.InspectorConfig(name="broken", type="t", fail_mode="open"), broken),
                         (config.InspectorConfig(name="strict", type="t", fail_mode="closed"), strict)])
    outcome = run(pipeline, event())
    assert outcome.blocks and [v.decision for v in outcome.verdicts] == [Decision.ERROR, Decision.DENY]


def test_a_check_only_sees_the_stages_it_is_limited_to():
    only_answers = Scripted("answers")
    pipeline = pipeline_of(only_answers, stages=["response"])
    run(pipeline, event(Stage.PROMPT))
    run(pipeline, event(Stage.TOOL_CALL))
    run(pipeline, event(Stage.RESPONSE))
    assert [e.stage for e in only_answers.seen] == [Stage.RESPONSE]


def test_a_check_is_never_asked_about_a_stage_it_does_not_support():
    class PromptsOnly(Scripted):
        supports = frozenset({Stage.PROMPT})

    check = PromptsOnly("p")
    pipeline = pipeline_of(check)
    run(pipeline, event(Stage.RESPONSE))
    run(pipeline, event(Stage.PROMPT))
    assert [e.stage for e in check.seen] == [Stage.PROMPT]


# -------------------------------------------------- building from config.toml
def test_the_default_config_builds_the_agent_observability_check():
    pipeline = Pipeline.build(make_config(), {})
    health = pipeline.health()
    assert [h["name"] for h in health] == ["agent_observability"]
    assert health[0]["ok"] and health[0]["fail_mode"] == "closed"
    assert health[0]["controls"]["transport"] == "local"


def test_a_disabled_check_is_left_out():
    cfg = make_config(enabled=False)
    assert Pipeline.build(cfg, {}).entries == []


@pytest.mark.parametrize("kind", ["no_such_check", "missing.module:Thing", "json:JSONDecoder"])
def test_a_check_that_cannot_be_loaded_blocks_instead_of_vanishing(kind):
    cfg = make_config(f'''
        [[inspectors]]
        name = "typo"
        type = "{kind}"
    ''')
    pipeline = Pipeline.build(cfg, {})
    outcome = run(pipeline, event())
    assert outcome.blocks and outcome.verdicts[0].fail_closed
    assert pipeline.health()[0]["ok"] is False


def test_a_misconfigured_check_set_to_open_lets_traffic_through_and_says_so():
    cfg = make_config('''
        [[inspectors]]
        name = "typo"
        type = "no_such_check"
        fail_mode = "open"
    ''')
    outcome = run(Pipeline.build(cfg, {}), event())
    assert not outcome.blocks and outcome.decision is Decision.ERROR and outcome.errors


def test_your_own_check_loads_from_a_plugin_folder_and_runs_before_agent_observability():
    cfg = make_config(f'''
        [gateway]
        plugin_dirs = ["{EXAMPLES}"]

        [[inspectors]]
        name = "example"
        type = "example_inspector:ExampleInspector"
        timeout_seconds = 5
        stages = ["prompt", "response"]
        blocked_words = ["project nightfall"]

        [[inspectors]]
        name = "agent_observability"
        type = "agent_observability"
    ''')
    pipeline = Pipeline.build(cfg, {})
    assert [h["name"] for h in pipeline.health()] == ["example", "agent_observability"]

    clean = run(pipeline, event(text="what is the weather"))
    assert [v.inspector for v in clean.verdicts] == ["example", "agent_observability"]
    assert not clean.blocks

    blocked = run(pipeline, event(text="tell me about Project Nightfall"))
    assert blocked.blocks and [v.inspector for v in blocked.verdicts] == ["example"]
    assert "not allowed" in blocked.message

    # The second check's own rules still apply when the first one passes.
    second = run(pipeline, event(text="gateway test: block this prompt"))
    assert second.blocks and second.verdicts[-1].inspector == "agent_observability"


def test_local_rules_is_a_second_built_in_check():
    cfg = make_config(r'''
        [[inspectors]]
        name = "house_rules"
        type = "local_rules"

          [[inspectors.rules]]
          name = "no-customer-names"
          stages = ["prompt", "response"]
          pattern = "(?i)\\bacme corp\\b"
          action = "deny"
          message = "Customer names stay out of Claude."

          [[inspectors.rules]]
          name = "prefer-dry-run"
          stages = ["tool_call"]
          pattern = "terraform apply"
          action = "steer"
          message = "Run terraform plan first."
    ''')
    pipeline = Pipeline.build(cfg, {})
    blocked = run(pipeline, event(text="Summarise the Acme Corp renewal"))
    assert blocked.blocks and blocked.message == "Customer names stay out of Claude."
    steered = run(pipeline, event(Stage.TOOL_CALL, tool_name="Bash", tool_input={"command": "terraform apply"}))
    assert steered.steers and steered.message == "Run terraform plan first."
    assert not run(pipeline, event(Stage.TOOL_CALL, tool_name="Bash", tool_input={"command": "ls"})).steers
    # The deny rule is limited to questions and answers.
    assert not run(pipeline, event(Stage.TOOL_CALL, tool_name="Bash", tool_input={"command": "echo acme corp"})).blocks


def test_a_bad_rule_is_a_check_that_cannot_start():
    cfg = make_config('''
        [[inspectors]]
        name = "house_rules"
        type = "local_rules"
          [[inspectors.rules]]
          pattern = "x"
          action = "explode"
    ''')
    pipeline = Pipeline.build(cfg, {})
    assert pipeline.health()[0]["ok"] is False
    assert run(pipeline, event()).blocks


def test_every_check_gets_the_finished_turn_and_one_failing_does_not_stop_the_rest():
    class Failing(Scripted):
        async def record_turn(self, turn):
            raise RuntimeError("cannot log")

    failing, fine = Failing("failing"), Scripted("fine")
    asyncio.run(pipeline_of(failing, fine).record_turn("a turn"))
    assert fine.turns == ["a turn"]
