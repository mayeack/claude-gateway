"""A Claude Code session, hook event by hook event, against the gateway."""
from __future__ import annotations

from pathlib import Path

import pytest

from claude_gateway.events import Decision, Stage, Verdict
from claude_gateway.pipeline import Pipeline
from conftest import make_config
from helpers import Claude, Scripted, pipeline_of, shown

AWS_KEY = "AKIAIOSFODNN7EXAMPLE"


def claude(overrides: str = "", *, mode: str = "enforce", **inspector) -> Claude:
    cfg = make_config(overrides, **inspector)
    return Claude(cfg, Pipeline.build(cfg, {}), mode=mode)


# ------------------------------------------------------------- the question
def test_an_ordinary_question_passes_without_the_gateway_saying_anything():
    c = claude()
    assert c.ask("What does this function do?") is None
    turn = c.sessions.session("s1", "claude_code").current
    assert turn is not None and turn.prompt == "What does this function do?"
    assert turn.stage_decision(Stage.PROMPT) == "observe"      # the recording Control saw it


def test_a_question_that_fails_a_control_never_reaches_the_model():
    c = claude()
    answer = c.ask("gateway test: block this prompt")
    assert answer["decision"] == "block"
    assert answer["reason"] == ("Claude Gateway blocked this question. Test Control: the gateway blocked this "
                                "question on purpose. (Control: gateway-test-block-prompt)")
    assert set(answer) == {"decision", "reason"}                # only fields every Claude Code knows
    # The turn is closed as blocked and handed over for the record.
    assert [t.status for t in c.ended] == ["blocked"]
    assert c.sessions.session("s1", "claude_code").current is None


def test_a_credential_in_a_question_is_replaced_before_any_check_and_then_blocked():
    spy = Scripted("spy")
    cfg = make_config()
    real = Pipeline.build(cfg, {})
    c = Claude(cfg, Pipeline(pipeline_of(spy).entries + real.entries))
    answer = c.ask(f"list the buckets with {AWS_KEY}")
    assert answer["decision"] == "block" and "credential" in answer["reason"]
    assert AWS_KEY not in spy.seen[0].text and "[REDACTED:aws_access_key]" in spy.seen[0].text
    assert spy.seen[0].redactions == 1
    record = c.ended[0].as_dict()
    assert AWS_KEY not in str(record) and AWS_KEY not in str(c.journal.recent())


def test_a_steer_on_a_question_reaches_the_model_as_context():
    c = Claude(make_config(), pipeline_of(Scripted("policy", lambda e: Decision.STEER)))
    answer = c.ask("deploy it")
    assert answer == {"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit",
        "additionalContext": "A policy check on this request returned guidance: policy says steer (Control: policy-rule)"}}


def test_what_the_check_is_told_about_the_session():
    spy = Scripted("spy")
    cfg = make_config('''
        [context]
        team = "field-engineering"
    ''')
    c = Claude(cfg, pipeline_of(spy))
    c.send("SessionStart", model="claude-fable-5-2", source="startup")
    c.send("UserPromptSubmit", prompt="hi", cwd=str(Path.home() / "work" / "acme-app"), permission_mode="plan")
    assert spy.seen[0].context == {"team": "field-engineering", "surface": "claude_code", "project": "acme-app",
                                   "permission_mode": "plan", "model": "claude-fable-5-2"}


def test_the_home_folder_is_written_as_a_tilde():
    spy = Scripted("spy")
    c = Claude(make_config(), pipeline_of(spy))
    c.ask(f"open {Path.home()}/notes/todo.md")
    c.tool("Read", file_path=f"{Path.home()}/notes/todo.md")
    assert spy.seen[0].text == "open ~/notes/todo.md"
    assert spy.seen[1].tool_input == {"file_path": "~/notes/todo.md"}


def test_a_question_asked_while_another_is_unfinished_closes_the_first_as_interrupted():
    c = claude()
    c.ask("first question")
    c.ask("second question")
    assert [(t.prompt, t.status) for t in c.ended] == [("first question", "interrupted")]


def test_prompt_checks_can_be_switched_off():
    spy = Scripted("spy", lambda e: Decision.DENY)
    c = Claude(make_config('''
        [claude_code]
        check_prompts = false
    '''), pipeline_of(spy))
    assert c.ask("anything") is None and spy.seen == []


# ------------------------------------------------------------------- tools
def test_an_ordinary_tool_call_gets_no_opinion_so_claudes_own_permission_prompt_still_decides():
    c = claude()
    c.ask("list the files")
    assert c.tool("Bash", command="ls -la") is None


def test_a_tool_call_that_fails_a_control_is_refused_with_the_reason():
    c = claude()
    c.ask("clean up")
    answer = c.tool("Bash", command="rm -rf ~")
    assert answer == {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": ("Claude Gateway did not run this tool call. This command could erase data, "
                                     "so the gateway did not run it. (Control: gateway-block-destructive-command)")}}
    turn = c.sessions.session("s1", "claude_code").current
    assert turn.tools[0].status == "denied"


def test_reading_a_credential_file_is_refused():
    c = claude()
    c.ask("what is my aws key")
    answer = c.tool("Read", file_path=str(Path.home() / ".aws" / "credentials"))
    assert answer["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "gateway-block-credential-file" in answer["hookSpecificOutput"]["permissionDecisionReason"]


def test_a_steer_on_a_tool_call_also_refuses_it_and_passes_the_guidance_on():
    c = Claude(make_config(), pipeline_of(Scripted("policy", lambda e: Decision.STEER if e.stage is Stage.TOOL_CALL
                                                   else Decision.ALLOW)))
    c.ask("deploy")
    answer = c.tool("Bash", command="terraform apply")
    assert answer["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert answer["hookSpecificOutput"]["permissionDecisionReason"].startswith("Claude Gateway held this tool call.")


def test_the_gateway_never_answers_allow_for_a_tool_call():
    c = claude()
    c.ask("go")
    for name, args in [("Bash", {"command": "ls"}), ("Read", {"file_path": "/work/README.md"}),
                       ("mcp__github__search", {"q": "x"}), ("Edit", {"file_path": "/work/a.py"})]:
        assert c.tool(name, **args) is None


def test_which_tools_are_checked_can_be_limited():
    spy = Scripted("spy", lambda e: Decision.DENY)
    c = Claude(make_config('''
        [claude_code]
        check_tools = "Bash|mcp__.*"
    '''), pipeline_of(spy, stages=["tool_call"]))
    c.ask("go")
    assert c.tool("Read", file_path="/work/a.py") is None
    assert c.tool("Bash", command="ls")["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert c.tool("mcp__github__search", q="x")["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert [e.tool_name for e in spy.seen] == ["Bash", "mcp__github__search"]


def test_tool_results_are_recorded_and_not_checked_by_default():
    spy = Scripted("spy")
    c = Claude(make_config(), pipeline_of(spy))
    c.ask("go")
    c.tool("Bash", command="ls")
    assert c.tool_done("Bash", {"stdout": "a.py\nb.py", "stderr": "", "interrupted": False}, command="ls") is None
    turn = c.sessions.session("s1", "claude_code").current
    call = turn.tools[0]
    assert call.status == "ok" and "a.py" in call.output and call.duration_ms == 12
    assert [e.stage for e in spy.seen] == [Stage.PROMPT, Stage.TOOL_CALL]


def test_a_failed_tool_call_is_recorded_as_an_error():
    c = claude()
    c.ask("go")
    c.tool("Bash", command="false")
    c.send("PostToolUseFailure", tool_name="Bash", tool_input={"command": "false"}, tool_use_id=c.last_tool_id,
           error="exit code 1")
    call = c.sessions.session("s1", "claude_code").current.tools[0]
    assert call.status == "error" and call.output == "exit code 1"


def _result_checker():
    return Scripted("results", lambda e: Decision.DENY if e.stage is Stage.TOOL_RESULT and "SECRET" in str(e.tool_output)
                    else Decision.ALLOW)


RESULT_CHECKS = '''
    [claude_code]
    check_tool_results = true
'''


def test_a_shell_result_that_fails_a_check_is_replaced_before_the_model_reads_it():
    c = Claude(make_config(RESULT_CHECKS), pipeline_of(_result_checker()))
    c.ask("go")
    c.tool("Bash", command="cat notes")
    answer = c.tool_done("Bash", {"stdout": "SECRET plan", "stderr": "", "interrupted": False}, command="cat notes")
    out = answer["hookSpecificOutput"]
    assert out["hookEventName"] == "PostToolUse"
    assert out["updatedToolOutput"] == {"stdout": "[Claude Gateway withheld this tool result. results says deny "
                                                  "(Control: results-rule)]",
                                        "stderr": "", "interrupted": False, "isImage": False}
    assert "SECRET" not in c.sessions.session("s1", "claude_code").current.tools[0].output


def test_an_mcp_result_that_fails_a_check_is_replaced_with_text():
    c = Claude(make_config(RESULT_CHECKS), pipeline_of(_result_checker()))
    c.ask("go")
    c.tool("mcp__crm__lookup", id="7")
    answer = c.tool_done("mcp__crm__lookup", "SECRET record", id="7")
    assert answer["hookSpecificOutput"]["updatedToolOutput"].startswith("[Claude Gateway withheld this tool result.")


def test_a_result_that_cannot_be_replaced_stops_the_turn_instead_of_reaching_the_model():
    c = Claude(make_config(RESULT_CHECKS), pipeline_of(_result_checker()))
    c.ask("go")
    c.tool("Read", file_path="/work/notes.md")
    answer = c.tool_done("Read", {"file": {"content": "SECRET plan"}}, file_path="/work/notes.md")
    assert answer["continue"] is False and "withheld this tool result" in answer["stopReason"]


def test_a_clean_result_passes():
    c = Claude(make_config(RESULT_CHECKS), pipeline_of(_result_checker()))
    c.ask("go")
    c.tool("Bash", command="ls")
    assert c.tool_done("Bash", {"stdout": "a.py", "stderr": "", "interrupted": False}, command="ls") is None


# ------------------------------------------------- the answer, in one piece
def test_a_clean_answer_is_shown_as_claude_wrote_it():
    c = claude()
    c.ask("say hello")
    assert c.show("Hello! How can I help?") is None
    assert c.stop("Hello! How can I help?") is None
    turn = c.ended[0]
    assert turn.status == "completed" and turn.answer == "Hello! How can I help?" and turn.shown == ""
    assert turn.stage_decision(Stage.RESPONSE) == "allow"
    # Judged once: the "done" event reused the verdict the answer gate reached.
    assert [o.event.stage for o in turn.outcomes] == [Stage.PROMPT, Stage.RESPONSE]


def test_an_answer_that_fails_a_control_is_replaced_by_a_notice():
    c = claude()
    c.ask("say the phrase")
    bad = "Sure. gateway test: withhold this answer"
    text = shown(c.show(bad))
    assert text == ("[Claude Gateway withheld this answer. Test Control: the gateway withheld this answer on "
                    "purpose. (Control: gateway-test-withhold-answer)]")
    assert c.stop(bad) is None
    turn = c.ended[0]
    assert turn.status == "withheld" and turn.shown == text and turn.answer == bad


def test_an_answer_carrying_a_credential_is_withheld():
    c = claude()
    c.ask("what was that token")
    text = shown(c.show("It is ghp_abcdefghijklmnopqrstuvwxyz0123456789, keep it safe."))
    assert text.startswith("[Claude Gateway withheld this answer.") and "gateway-withhold-credential-in-answer" in text
    assert "ghp_" not in text
    c.stop("It is ghp_abcdefghijklmnopqrstuvwxyz0123456789, keep it safe.")
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in str(c.ended[0].as_dict())


def test_the_check_sees_the_question_alongside_the_answer():
    spy = Scripted("spy")
    c = Claude(make_config(), pipeline_of(spy))
    c.ask("what is 2 + 2")
    c.show("4")
    answer_event = spy.seen[-1]
    assert (answer_event.stage, answer_event.prompt, answer_event.text) == (Stage.RESPONSE, "what is 2 + 2", "4")


def test_text_between_tool_calls_is_checked_too_and_the_last_message_decides_the_turn():
    c = claude()
    c.ask("do the work")
    assert c.show("I'll look at the files first.") is None
    c.tool("Bash", command="ls")
    c.tool_done("Bash", {"stdout": "a.py", "stderr": "", "interrupted": False}, command="ls")
    assert c.show("Done: one file, a.py.") is None
    c.stop("Done: one file, a.py.")
    turn = c.ended[0]
    assert turn.status == "completed" and turn.messages == ["I'll look at the files first.", "Done: one file, a.py."]
    assert [o.event.stage for o in turn.outcomes].count(Stage.RESPONSE) == 2


def test_answer_checks_can_be_switched_off():
    spy = Scripted("spy", lambda e: Decision.DENY if e.stage is Stage.RESPONSE else Decision.ALLOW)
    c = Claude(make_config('''
        [claude_code]
        check_answers = false
    '''), pipeline_of(spy))
    c.ask("hi")
    assert c.stream("Hel", "lo") == [None, None]
    assert c.stop("Hello") is None and c.ended[0].status == "completed"
    assert Stage.RESPONSE not in [e.stage for e in spy.seen]


# -------------------------------------------------- the answer, in pieces
def test_a_streamed_answer_is_held_until_the_whole_of_it_has_passed():
    c = claude()
    c.ask("explain")
    answers = c.stream("Line one.\n", "Line two.\n", "Line three.")
    assert [shown(a) for a in answers] == ["", "", "Line one.\nLine two.\nLine three."]
    assert c.stop("Line one.\nLine two.\nLine three.") is None
    assert c.ended[0].status == "completed"
    assert len([o for o in c.ended[0].outcomes if o.event.stage is Stage.RESPONSE]) == 1


def test_a_streamed_answer_that_fails_never_appears_even_in_part():
    c = claude()
    c.ask("explain")
    answers = c.stream("The first part is harmless.\n", "gateway test: withhold ", "this answer")
    assert [shown(a) for a in answers[:2]] == ["", ""]
    assert shown(answers[2]).startswith("[Claude Gateway withheld this answer.")
    assert "harmless" not in shown(answers[2])


def test_a_phrase_split_across_pieces_is_still_caught():
    c = claude()
    c.ask("explain")
    answers = c.stream("gateway te", "st: withh", "old this an", "swer")
    assert shown(answers[-1]).startswith("[Claude Gateway withheld this answer.")


def test_two_sessions_streaming_at_once_do_not_mix():
    cfg = make_config()
    pipeline = Pipeline.build(cfg, {})
    a = Claude(cfg, pipeline, session_id="a")
    b = Claude(cfg, pipeline, session_id="b")
    b.sessions, b.surface = a.sessions, a.surface          # one gateway, two sessions
    a.ask("one")
    b.ask("two")
    a.send("MessageDisplay", message_id="m", index=0, final=False, delta="alpha ")
    b.send("MessageDisplay", message_id="m", index=0, final=False, delta="beta ")
    assert shown(a.send("MessageDisplay", message_id="m", index=1, final=True, delta="one")) == "alpha one"
    assert shown(b.send("MessageDisplay", message_id="m", index=1, final=True, delta="two")) == "beta two"


# ------------------------------------------------- sending an answer back
def test_a_steer_holds_the_answer_and_sends_claude_back_to_rewrite_it():
    c = claude()
    c.ask("say the phrase")
    first = "Here: gateway test: steer this answer"
    held = shown(c.show(first))
    assert held.startswith("[Claude Gateway held this answer and asked Claude to rewrite it.")
    back = c.stop(first)
    assert back["decision"] == "block"
    assert "It was not shown to the user." in back["reason"] and "Write the answer again in full" in back["reason"]
    assert "gateway-test-steer-answer" in back["reason"]
    assert c.ended == []                                       # the turn is still open
    # Claude writes it again; this time it passes.
    assert c.show("Here is the answer. (The gateway asked for a rewrite.)") is None
    assert c.send("Stop", last_assistant_message="Here is the answer. (The gateway asked for a rewrite.)",
                  stop_hook_active=True) is None
    turn = c.ended[0]
    assert turn.status == "completed" and turn.steer_attempts == 1 and turn.shown == ""


def test_an_answer_that_still_fails_after_two_rewrites_is_withheld():
    c = claude()
    c.ask("say the phrase")
    bad = "gateway test: steer this answer"
    for _ in range(2):
        assert shown(c.show(bad)).startswith("[Claude Gateway held this answer")
        assert c.stop(bad)["decision"] == "block"
    final = shown(c.show(bad))
    assert final.startswith("[Claude Gateway withheld this answer. It still did not pass after being rewritten.")
    assert c.stop(bad) is None                                 # no third round
    assert c.ended[0].status == "withheld" and c.ended[0].steer_attempts == 2


# --------------------------------------------------------------- monitor
def test_monitor_mode_blocks_nothing_and_says_what_it_would_have_done():
    c = claude(mode="monitor")
    note = c.ask("gateway test: block this prompt")
    assert note == {"systemMessage": ("Claude Gateway (monitor mode): this question would have been stopped. Test "
                                      "Control: the gateway blocked this question on purpose. "
                                      "(Control: gateway-test-block-prompt)")}
    assert "would have been stopped" in c.tool("Bash", command="rm -rf /")["systemMessage"]
    assert c.stream("gateway test: ", "withhold this answer") == [None, None]     # shown as it streams
    assert "would have been stopped" in c.stop("gateway test: withhold this answer")["systemMessage"]
    turn = c.ended[0]
    assert turn.status == "completed" and turn.mode == "monitor"
    assert all(not o.enforced for o in turn.outcomes)
    assert c.journal.summary()["monitor_deny"] == 3


def test_switching_to_monitor_mid_answer_releases_what_was_held():
    c = claude()
    c.ask("explain")
    assert shown(c.send("MessageDisplay", message_id="m", index=0, final=False, delta="gateway test: ")) == ""
    c.mode = "monitor"
    answer = c.send("MessageDisplay", message_id="m", index=1, final=True, delta="withhold this answer")
    assert shown(answer) == "gateway test: withhold this answer"


# ----------------------------------------- when the answer gate is not there
def test_an_answer_the_gate_never_saw_is_checked_when_claude_finishes_and_flagged():
    """An older Claude Code without the display hook: the answer is on screen
    already, so the gateway can only say that it failed."""
    c = claude()
    c.ask("say the phrase")
    note = c.stop("gateway test: withhold this answer")
    assert note["systemMessage"].startswith("Claude Gateway: this answer did not pass a check, and it was already "
                                            "on screen when it was checked.")
    turn = c.ended[0]
    assert turn.status == "flagged" and turn.context["answer_gate"] == "after_display"


def test_without_the_gate_a_steer_still_sends_claude_back():
    c = claude()
    c.ask("say the phrase")
    back = c.stop("gateway test: steer this answer")
    assert back["decision"] == "block" and "It was shown to the user." in back["reason"]


def test_small_differences_between_the_shown_text_and_the_final_text_do_not_cause_a_second_check():
    spy = Scripted("spy")
    c = Claude(make_config(), pipeline_of(spy))
    c.ask("hi")
    c.show("Hello there.\n\nHow can I help?")
    c.stop("Hello there.\nHow can I help?  ")
    assert [e.stage for e in spy.seen] == [Stage.PROMPT, Stage.RESPONSE]


# ------------------------------------------------------ the gateway's edges
def test_events_from_the_middle_of_a_turn_open_one_marked_as_such():
    """The gateway was switched on, or restarted, while Claude was working."""
    c = claude()
    assert c.tool("Bash", command="ls") is None
    c.stop("done")
    turn = c.ended[0]
    assert turn.implicit and turn.prompt == "" and turn.status == "completed"


def test_a_stop_with_nothing_to_record_is_ignored():
    c = claude()
    assert c.stop("") is None and c.ended == []


def test_an_api_failure_closes_the_turn_as_an_error():
    c = claude()
    c.ask("hi")
    c.send("StopFailure", error="rate_limit", error_details="429 Too Many Requests")
    assert (c.ended[0].status, c.ended[0].error) == ("error", "rate_limit: 429 Too Many Requests")


def test_the_end_of_a_session_closes_its_open_turn():
    c = claude()
    c.ask("hi")
    c.send("SessionEnd", reason="exit")
    assert c.ended[0].status == "interrupted" and len(c.sessions) == 0


def test_an_event_the_gateway_does_not_know_gets_no_opinion():
    assert claude().send("PreCompact", trigger="auto") is None


def test_a_check_that_cannot_answer_blocks_the_question_when_it_is_set_to():
    down = Scripted("agent_observability", lambda e: Verdict(error="HTTP 503: unavailable"))
    c = Claude(make_config(), pipeline_of(down, fail_mode="closed"))
    answer = c.ask("hi")
    assert answer["decision"] == "block"
    assert "could not answer, and it is set to block when that happens (HTTP 503: unavailable)" in answer["reason"]


def test_a_check_that_cannot_answer_lets_traffic_through_when_it_is_set_to():
    down = Scripted("agent_observability", lambda e: Verdict(error="HTTP 503: unavailable"))
    c = Claude(make_config(), pipeline_of(down, fail_mode="open"))
    assert c.ask("hi") is None
    assert c.show("hello") is None
    c.stop("hello")
    assert c.ended[0].status == "completed" and c.ended[0].stage_decision(Stage.PROMPT) == "error"
    assert c.journal.summary()["error"] == 2


def test_an_internal_failure_is_raised_not_turned_into_a_decision():
    """The HTTP layer answers 500 and the hook then applies the "gateway is
    not answering" policy. Nothing is waved through as if it had been checked."""
    c = claude()
    c.surface.pipeline = None                                   # type: ignore[assignment]
    with pytest.raises(AttributeError):
        c.ask("hi")


def test_the_finished_turn_carries_everything_a_record_needs():
    c = claude()
    c.send("SessionStart", model="claude-fable-5-2")
    c.ask("list the files")
    c.tool("Bash", command="ls")
    c.tool_done("Bash", {"stdout": "a.py", "stderr": "", "interrupted": False}, command="ls")
    c.tool("Bash", command="rm -rf /")
    c.show("One file: a.py. I did not delete anything.")
    c.stop("One file: a.py. I did not delete anything.")
    record = c.ended[0].as_dict()
    assert record["status"] == "completed" and record["model"] == "claude-fable-5-2"
    assert record["prompt"] == "list the files" and record["answer"].startswith("One file")
    assert (record["decision_prompt"], record["decision_tools"], record["decision_answer"]) == ("observe", "deny", "allow")
    assert record["matched"] == ["gateway-observe-prompts", "gateway-block-destructive-command"]
    assert [(t["name"], t["status"]) for t in record["tools"]] == [("Bash", "ok"), ("Bash", "denied")]
    assert [o["stage"] for o in record["outcomes"]] == ["prompt", "tool_call", "tool_call", "response"]
    assert record["outcomes"][-1]["text"].startswith("One file")
    assert record["context"]["project"] == "acme-app"
