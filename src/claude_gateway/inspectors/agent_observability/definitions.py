"""The starter Controls.

These are ordinary Splunk Agent Observability Control definitions. With
``controls = "local"`` the gateway evaluates them on this machine.
``claude-gateway ao controls --apply`` creates the same definitions in Agent
Observability, where they can be read and edited in the Controls page; with
``controls = "splunk_ao"`` the server's copy is the one that decides.

How Claude traffic maps onto a Control's scope:

    your question          llm step "chat",  stage pre,   text in  input
    the answer             llm step "chat",  stage post,  text in  output
                                                          (the question is in  input)
    a tool Claude runs     tool step named after the tool (Bash, Read, Edit,
                           mcp__server__tool, ...), stage pre, the tool's
                           arguments in  input.<argument>
    a tool's result        the same tool step, stage post, result in  output

``context.<name>`` carries facts about the session: project, permission_mode,
model, surface, agent_type, plus anything under [context] in config.toml.

Patterns must be RE2 (no lookahead, no backreferences): that is what the
server runs.
"""
from __future__ import annotations

from typing import Any, Dict, FrozenSet, List, Optional

LLM_STEP = "chat"
#: Every Control the gateway creates starts with this, so it never touches one it did not make.
PREFIX = "gateway-"

REDACTION_MARKER = r"\[REDACTED:[a-z_]+\]"


def _regex(path: str, pattern: str) -> Dict[str, Any]:
    return {"selector": {"path": path}, "evaluator": {"name": "regex", "config": {"pattern": pattern}}}


def _control(name: str, description: str, *, step_type: str, stage: str, condition: Dict[str, Any],
             decision: str, message: str, steps: Optional[List[str]] = None) -> Dict[str, Any]:
    scope: Dict[str, Any] = {"step_types": [step_type], "stages": [stage]}
    if steps:
        scope["step_names"] = steps
    return {
        "name": name,
        "data": {
            "description": description,
            "enabled": True,
            "execution": "server",
            "scope": scope,
            "condition": condition,
            "action": {"decision": decision, "steering_context": {"message": message}},
        },
    }


_FILE_TOOLS = ["Read", "Edit", "Write", "NotebookEdit"]

_CREDENTIAL_FILE = (
    r"(?i)(/\.aws/credentials$|/\.ssh/id_[a-z0-9_]+$|/\.netrc$|/\.kube/config$|/\.pypirc$|/\.npmrc$"
    r"|/pip\.conf$|/\.env$|/\.env\.(local|prod|production|dev|development|staging)$|/secrets\.env$"
    r"|/\.claude-gateway/(token|hook-headers)$)"
)

_CREDENTIAL_COMMAND = (
    r"(?i)(\.aws/credentials|\.ssh/id_[a-z0-9_]+(\s|$|[\"'])|\.netrc\b|\.kube/config|\.pypirc\b|pip\.conf\b"
    r"|secrets\.env\b|\bpip3?\s+config\s+(list|get|debug)\b|\.claude-gateway/(token|hook-headers)\b)"
)

_DESTRUCTIVE_COMMAND = (
    r"(?i)(\brm\s+-[a-z]*(rf|fr)[a-z]*\s+[\"']?(/|~|\$HOME)/?\*?[\"']?\s*($|[;&|])"
    r"|\bmkfs(\.[a-z0-9]+)?\s|\bdd\s[^|;&]*\bof=/dev/|\bdiskutil\s+erase(disk|volume)\b)"
)


POLICY_CONTROLS: List[Dict[str, Any]] = [
    _control(
        "gateway-block-credential-in-prompt",
        "A question that carries a credential does not reach the model.",
        step_type="llm", steps=[LLM_STEP], stage="pre",
        condition=_regex("input", REDACTION_MARKER),
        decision="deny",
        message="Your message included a credential, so the gateway stopped it. Send it again without the secret.",
    ),
    _control(
        "gateway-block-destructive-command",
        "Shell commands that erase a disk or a home folder do not run.",
        step_type="tool", steps=["Bash"], stage="pre",
        condition=_regex("input.command", _DESTRUCTIVE_COMMAND),
        decision="deny",
        message="This command could erase data, so the gateway did not run it.",
    ),
    _control(
        "gateway-block-credential-file",
        "Files that hold credentials are not opened or written.",
        step_type="tool", steps=_FILE_TOOLS, stage="pre",
        condition=_regex("input.file_path", _CREDENTIAL_FILE),
        decision="deny",
        message="That file holds credentials, so the gateway did not open it.",
    ),
    _control(
        "gateway-block-credential-command",
        "Shell commands that print stored credentials do not run.",
        step_type="tool", steps=["Bash"], stage="pre",
        condition=_regex("input.command", _CREDENTIAL_COMMAND),
        decision="deny",
        message="That command would print stored credentials, so the gateway did not run it.",
    ),
    _control(
        "gateway-withhold-credential-in-answer",
        "An answer that carries a credential is not shown.",
        step_type="llm", steps=[LLM_STEP], stage="post",
        condition=_regex("output", REDACTION_MARKER),
        decision="deny",
        message="The answer included a credential, so the gateway withheld it.",
    ),
    _control(
        "gateway-observe-prompts",
        "Records every question. Its presence in a result shows the Controls are bound to the stream.",
        step_type="llm", steps=[LLM_STEP], stage="pre",
        condition=_regex("input", r"\S"),
        decision="observe",
        message="Recorded.",
    ),
]

# Each test Control matches one exact phrase nobody types by accident. They
# exist so every path through the gateway can be shown and verified on demand.
TEST_CONTROLS: List[Dict[str, Any]] = [
    _control(
        "gateway-test-block-prompt",
        "Test: blocks a question that contains the phrase 'gateway test: block this prompt'.",
        step_type="llm", steps=[LLM_STEP], stage="pre",
        condition=_regex("input", r"(?i)gateway test: block this prompt"),
        decision="deny",
        message="Test Control: the gateway blocked this question on purpose.",
    ),
    _control(
        "gateway-test-block-tool",
        "Test: blocks a shell command that contains 'gateway-test-block-tool'.",
        step_type="tool", steps=["Bash"], stage="pre",
        condition=_regex("input.command", r"gateway-test-block-tool"),
        decision="deny",
        message="Test Control: the gateway blocked this command on purpose.",
    ),
    _control(
        "gateway-test-withhold-answer",
        "Test: withholds an answer that contains the phrase 'gateway test: withhold this answer'.",
        step_type="llm", steps=[LLM_STEP], stage="post",
        condition=_regex("output", r"(?i)gateway test: withhold this answer"),
        decision="deny",
        message="Test Control: the gateway withheld this answer on purpose.",
    ),
    _control(
        "gateway-test-steer-answer",
        "Test: sends back an answer that contains the phrase 'gateway test: steer this answer'.",
        step_type="llm", steps=[LLM_STEP], stage="post",
        condition=_regex("output", r"(?i)gateway test: steer this answer"),
        decision="steer",
        message="Write the answer again without the test phrase, and add one line saying the gateway asked for a rewrite.",
    ),
]

STARTER_CONTROLS: List[Dict[str, Any]] = POLICY_CONTROLS + TEST_CONTROLS
STARTER_NAMES: FrozenSet[str] = frozenset(c["name"] for c in STARTER_CONTROLS)
TEST_NAMES: FrozenSet[str] = frozenset(c["name"] for c in TEST_CONTROLS)
#: Matches every question once the Controls are bound to the stream.
SENTINEL = "gateway-observe-prompts"

#: Tool steps registered up front so they can be picked in the Controls page
#: before Claude has used them. Any other tool is added the first time it runs.
KNOWN_TOOLS = (
    "Bash", "Read", "Edit", "Write", "NotebookEdit", "Glob", "Grep", "WebFetch", "WebSearch",
    "Task", "Agent", "TodoWrite", "Skill", "AskUserQuestion", "ExitPlanMode",
)
