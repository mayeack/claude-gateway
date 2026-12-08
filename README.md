# Claude Gateway

A small program that runs on your Mac and stands between you and Claude Code. While its switch is on, your question, every tool Claude wants to run, and Claude's answer are each checked before they go any further.

The first check is Splunk Agent Observability: its Controls decide what is blocked, and every turn is logged to an Agent stream for its evaluators to score. Other services (Cisco AI Defense, Cisco Duo) are added as one class and one block of settings.

## How a turn flows

```
You ask a question
   |
   v  1. Question check ......... fails: the model never sees it, and you are told why
The model reads it
   |
   v  2. Tool check, per tool ... fails: the tool does not run, and the model is told why
Tools run
   |
   v  3. Answer check ........... fails: you see a "withheld" notice in place of the answer
You see the answer                (a Control can also send it back to be rewritten)
   |
   v  4. The whole turn is logged with every decision, for the evaluators to score
```

At each check the gateway asks every configured service in the order they are listed. The first one that refuses stops the list, so a later service never sees traffic an earlier one refused.

It works through Claude Code's hooks. `claude-gateway install` adds nine hook entries to Claude Code's settings file. Each calls a small script that asks the gateway on `127.0.0.1` and hands its answer back to Claude Code. Your Claude login and the connection to the model are not rerouted.

On this Mac the global hooks are not installed: the gateway is used through one folder, the Client Value Assistant, where Claude stands in for the PseudoCo Assistant (see [Claude as the Client Value Assistant](#claude-as-the-client-value-assistant)). `claude-gateway install` puts the global hooks back.

## What it covers

| Covered | Not covered |
| --- | --- |
| Claude Code in a terminal (`claude`) | The Chat tab of the Claude desktop app |
| The Code tab of the Claude desktop app | claude.ai in a browser, and the mobile apps |
| The IDE extensions (same settings file; not tested yet) | Claude Code sessions that run in the cloud |

The right-hand column has no hook mechanism on your machine, so the gateway never sees that traffic.

## Quick start

Put the command on your PATH once:

```bash
ln -s ~/claude-gateway/.venv/bin/claude-gateway ~/.local/bin/claude-gateway
```

Then:

```bash
claude-gateway setup
```
```bash
claude-gateway start
```
```bash
claude-gateway install
```
```bash
claude-gateway on
```

| Command | What it does |
| --- | --- |
| `setup` | Creates `~/.claude-gateway` with the settings file, a private token and the hook script |
| `start` | Runs the gateway on `127.0.0.1:8787` |
| `install` | Connects Claude Code: adds the hooks to `~/.claude/settings.json` and keeps a copy of the file as it was. `install --dry-run` only shows what it would add |
| `on` | The switch. Until it is on, the hooks do nothing |

Now try it in Claude Code. Each test phrase triggers one starter Control:

| Type this in Claude Code | What you should see |
| --- | --- |
| `gateway test: block this prompt` | The question is blocked. The model is never called |
| `Run this exact command: echo gateway-test-block-tool` | The command is refused, and Claude says why |
| `Reply with exactly: gateway test: withhold this answer` | A "withheld" notice in place of the answer |
| `Reply with exactly: gateway test: steer this answer` | The answer is sent back and Claude writes it again |

See what was decided:

```bash
claude-gateway status
```
```bash
claude-gateway decisions
```
```bash
claude-gateway ui
```

`ui` opens a status page with the switch, the mode, the checks and the latest decisions.

### Without the terminal (macOS)

Two commands, run once, and the gateway needs no terminal from then on:

```bash
claude-gateway autostart on
```
```bash
claude-gateway app install
```

- **`autostart on`** adds a login item, `~/Library/LaunchAgents/com.yeack.claude-gateway.plist`. macOS starts the gateway when you log in, and starts it again if it stops. While the login item is there, `start`, `stop` and `restart` go through it: `stop` keeps the gateway stopped until `start` or your next login. `autostart off` removes the login item and leaves the gateway running until the Mac restarts. macOS says a background item was added, and lists it under Login Items in System Settings.
- **`app install`** builds `~/Applications/Claude Gateway.app` on this Mac with macOS's own tools; nothing is downloaded. Open it from Spotlight or Launchpad, or keep it in the Dock. It starts the gateway if it is not running, then opens the status page with the token in place, as `ui` does. If something is wrong, it says why in a dialog. `app remove` deletes it.

With the Client Value Assistant set up, the status page leads with it: your Duo sign-in, with a **Sign in with Duo** button when you are signed out; the clients your Duo groups give you; the last ten turns with what the Controls decided, the model and the tokens; what reached Splunk and Agent Observability; links to the Client Value app in Splunk and to Agent Observability; and a **Restart gateway** button. The global switch and its panels are in a closed section at the bottom. The Splunk link is the Client Value app's Home on the stack the collector file points at, and the Agent Observability link opens Splunk Observability Cloud for the realm; set `splunk_url` or `ao_url` under `[client_value]` to point either somewhere else, such as the Client Value Agent stream itself.

A restart, from the button, `restart`, a crash or a Mac restart, signs you out of Duo: the sign-in is held in the gateway's memory only. Your next question, or the page's button, gives you a new link.

You can also try a check without Claude:

```
$ claude-gateway simulate tool "rm -rf ~"
BLOCKED   (1 ms, enforce mode)
  This command could erase data, so the gateway did not run it.
  agent_observability: deny (gateway-block-destructive-command [deny]) via local
```

## The switch, the modes, and what happens when something is down

- **Switch.** `claude-gateway on` and `claude-gateway off`. Off means every hook returns at once and Claude behaves as if the gateway were not installed.
- **Mode.** `claude-gateway mode enforce` blocks what fails a check. `claude-gateway mode monitor` runs every check and logs what would have been blocked, and blocks nothing.

Two settings in `~/.claude-gateway/config.toml` decide what happens when something cannot answer:

| Situation | Setting | Default | Effect |
| --- | --- | --- | --- |
| A check cannot answer: service down, token refused, too slow | `fail_mode` on that check | `closed` | `closed` blocks the traffic. `open` lets it through and counts the failure |
| The switch is on but the gateway is not running | `unreachable` under `[gateway]` | `allow` | `allow` lets Claude carry on unchecked. `block` stops Claude with a message that says how to fix it |

For the strict reading, "nothing reaches me unless every check said yes", set `unreachable = "block"` and keep `fail_mode = "closed"`. Know the cost first: with `block`, a gateway that is not running also stops Claude's tools, so Claude cannot restart it for you. You run `claude-gateway start` (or `off`) yourself in a terminal.

The gateway does not start at login unless you add the login item (`claude-gateway autostart on`, see "Without the terminal"). Without it, run `claude-gateway start` after restarting the Mac, or open the Claude Gateway app. `claude-gateway status` warns when the switch is on and the gateway is not running.

## The starter Controls

Out of the box the gateway evaluates ten Controls on this machine. Nothing leaves the Mac.

| Control | What it does |
| --- | --- |
| `gateway-block-credential-in-prompt` | A question that carries a credential does not reach the model |
| `gateway-block-destructive-command` | Shell commands that erase a disk or a home folder do not run |
| `gateway-block-credential-file` | Files that hold credentials are not opened or written |
| `gateway-block-credential-command` | Shell commands that print stored credentials do not run |
| `gateway-withhold-credential-in-answer` | An answer that carries a credential is not shown |
| `gateway-observe-prompts` | Records every question, and blocks nothing |
| `gateway-test-...` (four) | The test phrases above. `test_controls = false` in the check's settings leaves them out |

They are ordinary Agent Observability Control definitions, in `src/claude_gateway/inspectors/agent_observability/definitions.py`.

What a Control's decision does:

| Decision | On a question | On a tool call | On an answer |
| --- | --- | --- | --- |
| `deny` | Blocked | Does not run | Withheld |
| `steer` | Goes through, with the Control's guidance given to the model | Held, and the model gets the guidance | Sent back to be rewritten, up to twice, then withheld |
| `observe` | Recorded | Recorded | Recorded |

## Connect Splunk Agent Observability

There are two halves, and each has its own setting on the `agent_observability` check: who decides (`controls`) and where turns are logged (`traces`).

**1. Tokens.** Put them in `~/.claude-gateway/secrets.env`. The file is private to you and the gateway never prints what is in it.

```
SPLUNK_AO_O11Y_API_TOKEN=...
SPLUNK_AO_O11Y_TOKEN=...
```

| Token | Used for |
| --- | --- |
| `SPLUNK_AO_O11Y_API_TOKEN` | An Observability Cloud API token with the `agent_observability_admin` capability. Evaluates Controls, and reads the project and the Agent stream |
| `SPLUNK_AO_O11Y_TOKEN` | An Observability Cloud ingest token. Logs turns to the Agent stream |

**2. Where.** In `config.toml`, set `realm`, `project` and `stream` on the check. The defaults are `us1`, `Claude Gateway` and `Claude Code`.

**3. Let Agent Observability's Controls decide.** Every setup command reports first and changes nothing until you add `--apply`.

```bash
claude-gateway ao check
```
```bash
claude-gateway ao stream --apply
```
```bash
claude-gateway ao controls --apply --enable
```

| Command | What it does |
| --- | --- |
| `ao check` | Read-only. Tests the connection and lists every Control bound to the stream, with the Claude traffic each one can act on |
| `ao check --probe` | Also asks the Controls server one test question, and says how long the answer took. This registers the gateway on the stream as the agent `claude-gateway` |
| `ao stream` | Says whether the Agent stream exists. With `--apply`, creates it if it is missing |
| `ao controls` | Says what it would create. With `--apply`, creates the starter Controls and binds them to the stream, switched off. With `--enable` as well, switches the bindings on |
| `ao remove` | With `--apply`, unbinds and deletes only the Controls the gateway created (names that start with `gateway-`) |

Then set `controls = "splunk_ao"` and run `claude-gateway restart`. From then on the Controls bound to that Agent stream decide, including any you write in the Controls page.

**Sharing a stream with another application.** `project` and `stream` can name a stream that another application already logs to. A Control only acts on the steps its scope names, and the gateway registers under its own agent name, so the two do not disturb each other:

- The other application's Controls do not act on Claude traffic unless their scope covers the gateway's steps. `ao check` shows this for each Control.
- The gateway's Controls are scoped to its own steps (the LLM step `chat` and tool steps named after Claude's tools), so they do not act on the other application's traffic.

What does change in that stream: Claude's turns are listed beside the other application's, the stream's evaluators are applied to them too, and any Controls you bind for the gateway appear on its Controls page. Everyone who can open the stream can read those turns.

**4. Log turns for the evaluators.** Set `traces = "splunk_ao"` and restart. Each turn becomes one trace in the Agent stream:

| Span | What it holds |
| --- | --- |
| Workflow `claude_code_turn` | Your question, and what you were shown |
| LLM `chat` | Your question and the model's own answer, the model name and token counts. The evaluators score this |
| Tool, one per tool call | The arguments and the result. Status 403 when a Control refused it |
| Control, one per decision | Which Control, deny / steer / observe, and whether it matched |

`claude-gateway status` shows how many turns were logged and how many were not delivered, with the reason.

**What is sent.** Before any check sees anything, recognisable secrets are replaced with `[REDACTED:<kind>]`, your home folder is written as `~`, and long text is cut. The `[redaction]` settings control this.

**Writing your own Controls.** This is how Claude traffic maps onto a Control's scope:

| Traffic | Step | Stage | Where the text is |
| --- | --- | --- | --- |
| Your question | LLM step `chat` | `pre` | `input` |
| The answer | LLM step `chat` | `post` | `output` (the question is in `input`) |
| A tool Claude runs | Tool step named after the tool: `Bash`, `Read`, `mcp__server__tool` | `pre` | `input.<argument>` |
| A tool's result | The same tool step | `post` | `output` |

`context.<name>` carries facts about the session: `project`, `permission_mode`, `model`, `surface`, `agent_type`, and anything you list under `[context]` in `config.toml`.

## Add another check: Cisco AI Defense, Cisco Duo, anything with an API

A check is one Python class and one block of settings. `examples/example_inspector.py` is a working template: copy it, rename the class, and replace `_ask_service` with the call to the service.

```toml
[gateway]
plugin_dirs = ["~/claude-gateway/examples"]     # the folder your file is in

[[inspectors]]
name = "example"
type = "example_inspector:ExampleInspector"    # file name : class name
enabled = true
fail_mode = "closed"
timeout_seconds = 5
stages = ["prompt", "response"]                # leave out to get every stage
blocked_words = ["project nightfall"]          # any other key is handed to your class
```

Checks run in the order of their blocks. Put the block above `agent_observability` to run first, or below it to run second.

```
$ claude-gateway simulate prompt "summarise the plan for Project Nightfall"
BLOCKED   (0 ms, enforce mode)
  This mentions 'project nightfall', which is not allowed in Claude.
  agent_observability: observe (gateway-observe-prompts [observe]) via local
  example: deny (blocked-word [deny])
```

The class answers one question: is this traffic acceptable, and if not, why. The gateway does the rest: the order, the deadline, what happens when the service is down, monitor mode, redaction before your class is called, the wording Claude Code needs, and the log. Decisions made by your class are logged to Agent Observability too, as control spans named `<check>:<rule>`.

The time all enabled checks may take together has to fit inside `hook_timeout_seconds` (25) less 3 seconds for the gateway itself. The gateway refuses to start with settings that do not fit, and says which number to change.

## Claude as the Client Value Assistant

In the Client Value diagram, Claude can take the Agentic System box in place of the PseudoCo Assistant: same Duo sign-in and groups, same Controls in Agent Observability, same Splunk events. It runs in one folder, `~/Client Value Assistant`, opened in the Code tab. Nothing outside that folder goes through the gateway, and the global switch has no effect on it.

What happens on a turn there:

1. **Duo sign-in.** The first question of the day is refused with a one-use link. It opens Duo's Universal Prompt for `michael.yeack` (the Duo app "Claude Client Value: Sign-in"); after the push, questions go through for 12 hours.
2. **Clients from Duo groups.** The gateway reads the user's groups through the Duo Admin API with the assistant's own keys: `client-corvane` gives Corvane, `client-tavrin` Tavrin. A disabled or locked-out Duo user has no clients.
3. **The question is checked.** The assistant's own scope rules (loaded from `/Applications/DemoBot`) decide which client the question is about, whether it is work, and the skill. The stream's Controls then run on the question, under the agent `claude-client-value-agent` and its one step `complete_chat`, with the same facts the assistant sends. A refusal shows the assistant's banner and the Control's own message, and the model is never called.
4. **Claude reads client files through five tools only:** `search_files`, `get_file`, `read_workbook_table`, `read_slide_notes` and `list_files`, served by the gateway (`claude-gateway client-value mcp`). They see only the sites the question allows. Each call is checked against the assistant's rules: at most three files and 6,000 characters a turn, and a file labelled Restricted - Financial or Contains Personal Data opens only when the question names it. Claude's own tools (shell, files, web, agents and the rest) are switched off.
5. **The answer is checked** by the stream's Controls before it is shown. A deny replaces it with the response banner. A steer gets the assistant's own correction: every figure the Control finds becomes `[figure withheld]`, the Control's message goes under it, and the Controls check it again.
6. **The turn is logged** as the assistant logs one: events in index `client_value` on the Cloud stack, with `assistant=claude_code`, the Duo username, the real model and token counts; and a trace on the Agent stream "Client Value", built by the assistant's own trace code.

Claude gets the assistant's Client Value prompt from the gateway when a session starts (the folder's SessionStart hook), not from a CLAUDE.md: the folder denies the Read tool, and Claude Code 2.1.335 and later do not load a CLAUDE.md in a folder where Read is denied.

If the gateway is not running, the folder fails closed: questions and file tools are refused and answers are withheld until `claude-gateway start`.

**What differs from the PseudoCo Assistant:**

- Claude decides what to search and read. The assistant follows a fixed plan (search each site, read the top hits); here the same caps and file rules are applied to whatever Claude asks for.
- Only the stream's Controls run. The assistant's other guards in front of the model (its policy engine, Cisco AI Defense, NeMo Guardrails and the Identity Risk Gate, where the assistant has them on) do not.
- When the Controls cannot be reached, the turn goes ahead, as the assistant's default does (`controls_fail_open = true`). Set it to `false` to refuse instead.
- Claude sees more than the assistant's model does: Claude Code tells it today's date, and it sees the search listing (file names, dates, labels). Agent Observability's Context Adherence scores the answer against the file text alone, so anything taken from the date or the listing counts as unsupported. The folder's instructions therefore tell Claude to say only what the file text says: no overdue or due-today notes, no details from search results, no extra notes or offers. The gateway gives that rule at session start and again with every question, so a session opened before a change still gets it.
- A turn costs more. Claude Code sends its system prompt and every tool it has with each model call, and an answer takes several calls. The first real turn sent about 83,000 tokens a call (368,568 in all), most of it the desktop app's own tools and your other connectors; the assistant's turns use about 1,500 to 2,500. The folder now keeps those out: `allowedMcpServers` loads only `client-files`, deny rules take every other MCP tool out of Claude's context (generated by `other_mcp_denies` in `client_value/cli.py`), and `ENABLE_TOOL_SEARCH=false` loads the five client-file tools up front, so there is no ToolSearch call first. The deny list also covers the app's Artifact tools (about 28,000 tokens of definitions). The app's own instructions and its connectors' instructions still go with every call; no folder setting reaches them. Most of a turn's input is read back from Claude's prompt cache (on Opus 5.5, $0.20 a million against $4 for new input), and Claude Code writes the cache at the one-hour rate (twice the input price). Priced that way the first real turn cost about $0.73, not the $1.53 its token count at the input price suggests. The events carry the split (`usage_cache_read_input_tokens`, `usage_cache_creation_input_tokens`, `usage_cache_creation_1h_input_tokens`, inside `usage_input_tokens`), and TA-client-value 0.1.5 prices each part at its own rate. The trace in Agent Observability still counts all of it as input: the SDK call has no field for cached tokens.

**Setting it up.** These are your steps:

1. In the Duo Admin Panel, add the user `michael.yeack` to the group `client-corvane`, and enrol Duo Mobile.
2. Create a Duo Web SDK application named "Claude Client Value: Sign-in", with the redirect address `http://localhost:8787/cv/duo/callback`.
3. Copy the keys in, without them passing through anything else:

```bash
claude-gateway client-value keys
```

4. Open `~/Client Value Assistant` in the Code tab, trust it when asked, and approve the `client-files` server if asked.

`claude-gateway client-value find-duo-user --email <address>` looks the user up in Duo and changes nothing. `claude-gateway client-value setup-folder` writes the folder again. `claude-gateway client-value status` shows the sign-in, the Controls, the events and the traces.

The settings are the `[client_value]` block in `config.toml`. The Duo values are in `secrets.env` under `DUO_API_HOST`, `DUO_ADMIN_IKEY`, `DUO_ADMIN_SKEY`, `CLAUDE_DUO_CLIENT_ID` and `CLAUDE_DUO_CLIENT_SECRET`. The collector address and token stay in the assistant's lab file that `hec_file` names.

### Model routing

A question a route Control flags can be answered by a smaller model: Haiku 5.5 instead of the Opus 5.5 (or Fable 5.2) the session runs on. Two parts make it work:

- **The flag.** Any Control on the stream whose name starts with `gateway-route-haiku-` and that matches the question at the pre check marks it. Such a Control observes (it neither denies nor steers), is scoped to `complete_chat` at `pre`, and is bound to the agent `claude-client-value-agent`, so the PseudoCo Assistant never meets it. A deny from another Control still refuses the question.
- **The model path.** Hooks cannot change the model, so the folder's model calls have to go through the gateway too. The Code tab always sends them to Anthropic directly (a folder's settings cannot change that), so run the folder from a terminal instead:

```bash
claude-gateway claude
```

It starts the newest Claude Code on this Mac (2.1.283 or later says which calls are the conversation's) in `~/Client Value Assistant`, with the gateway as its model address and the gateway's token in a custom header. The gateway passes every call on to `api.anthropic.com` with your sign-in untouched (it is never logged), and streams the answer back as it comes. In a flagged question, each call of the conversation itself that asks for a model in `route_from` goes to `route_to` instead; titles, summaries and subagents are left alone. Settings Haiku does not take (fast mode, server-side fallbacks) are left out of the swapped call. If Haiku still refuses it, the call goes to the model asked for, and the turn says it fell back. The next question starts on the session's own model again.

A swapped answer gets one line under it: `Answered by Haiku 5.5 (gateway-route-haiku-…).` The turn's event carries both models (`requested_model`, `response_model`) and `model_route` (`swapped`, `would_swap`, `fell_back`), so the AI Spend panels price it at Haiku's rate. Its trace names both models on every span, and its Control step names the route Control.

Routing is off until you set it in `[client_value]` and restart the gateway:

```toml
routing = "monitor"            # off | monitor (log what would be swapped, swap nothing) | on
route_from = ["claude-opus-5-5", "claude-fable-5-2"]
route_to = "claude-haiku-5-5"
route_prefix = "gateway-route-haiku-"
```

To try it before any route Control exists, `claude-gateway client-value route-next` flags the folder's next question, once. On this network Cisco Secure Access re-signs `api.anthropic.com`; the gateway trusts the CA file Claude Code is given (`NODE_EXTRA_CA_CERTS`), or the one `model_ca_file` names. The terminal copy of Claude Code needs its own sign-in once (`/login`).

## Commands

| Command | What it does |
| --- | --- |
| `setup` | Create the folder, the settings file, the token and the hook script |
| `start`, `stop`, `restart` | Run the gateway on this machine. `start -f` stays in the terminal. With the login item, they go through launchd |
| `autostart on\|off\|status` | The macOS login item: start the gateway at login, and again if it stops |
| `app install\|remove` | The Claude Gateway app in `~/Applications`: opens the status page, starting the gateway first if needed |
| `on`, `off` | The switch |
| `mode enforce`, `mode monitor` | Block, or only log |
| `status` | What is on, connected and decided. `--json` for the full detail |
| `install`, `uninstall` | Connect Claude Code, or disconnect it. Both take `--dry-run` and `--settings FILE` |
| `ui` | Open the status page. `--start` starts the gateway first if it is not running |
| `doctor` | Check the setup step by step, and say what to fix |
| `simulate prompt\|tool\|answer TEXT` | Run made-up traffic through the checks |
| `decisions` | The latest decisions. `-n 50` for more |
| `ao check\|stream\|controls\|remove` | Agent Observability setup |
| `client-value keys\|find-duo-user\|setup-folder\|mcp\|status\|route-next` | Claude as the Client Value Assistant: Duo keys, a read-only Duo lookup, the folder, its tool server, its status, and a one-question routing test |
| `claude [-- ARGS]` | Claude Code in the Client Value Assistant folder, its model calls through the gateway (for model routing). `--claude PATH` picks the program |

## Where things are

| Place | What |
| --- | --- |
| `~/claude-gateway/` | This project: source, tests, scripts, examples |
| `~/.claude-gateway/config.toml` | Settings. No tokens |
| `~/.claude-gateway/secrets.env` | Tokens. Private to you |
| `~/.claude-gateway/decisions.jsonl` | One line per check: stage, decision, Control, time taken |
| `~/.claude-gateway/turns.jsonl` | One line per finished turn, while `traces = "file"` |
| `~/.claude-gateway/gateway.log` | The server's log. No questions, answers or tokens |
| `~/.claude-gateway/bin/claude-gateway-hook` | The script Claude Code's hooks call |
| `~/.claude/settings.json` | Claude Code's settings, where `install` adds the hooks |
| `~/Library/LaunchAgents/com.yeack.claude-gateway.plist` | The login item, while `autostart` is on |
| `~/Applications/Claude Gateway.app` | The app that opens the status page |
| `~/Client Value Assistant/` | The Client Value Assistant folder: its Claude Code settings and hooks, `.mcp.json` and a README |

The gateway listens on `127.0.0.1` only. Apart from the status page itself and a health probe, every request to it needs the token in `~/.claude-gateway/token`, which only you can read.

## Limits

- **A withheld answer is not shown; it is not erased.** The check replaces what is displayed. The original stays in Claude Code's transcript file on disk and in the model's own memory of the conversation, and Claude Code's verbose mode shows it.
- **Answers appear all at once.** In the terminal the gateway holds an answer until the whole of it has passed, so a failing answer never appears in part. You lose the word-by-word streaming while the switch is on in enforce mode.
- **A question can be blocked, not edited.** Hooks cannot rewrite what you typed.
- **Tool results are not checked by default.** `check_tool_results = true` adds a check after every tool call.
- **Each check costs time** on every question, tool call and answer. Starter Controls on this machine take about a millisecond. Controls in Agent Observability add a network round trip each time.
- **The gateway never approves a tool,** except in the Client Value Assistant folder. Elsewhere it refuses or stays silent, so Claude Code's own permission prompts work as before. In the folder it approves a client-file call it has checked, since nothing else may run there.

## What was verified, and what was not

Verified on this Mac:

- **365 automated tests** pass (`.venv/bin/python -m pytest`). They include the real hook script run against a real local gateway, and the Client Value turn against the stream's five real Control definitions and the assistant's own rules.
- **The Client Value Assistant folder with the real Claude Code: 38 checks pass** on 2.1.335 (the Code tab's copy); the 29 checks before model routing also pass on 2.1.215. `scripts/cv_live_check.py` writes the folder as `setup-folder` does and drives `claude` through it: no Duo sign-in, an off-topic question, a search and a read, a shell call, a steered answer, an answer naming another client, and a restricted file the question does not name; then model routing through the gateway's model path (a flagged question reaches the model as Haiku 5.5, the next ordinary one in the same session as Opus 5.5, monitor mode swaps nothing, Claude Code labels its own calls `main`, the gateway's token never leaves the gateway); then it builds each turn's trace with the assistant's own code. The tool server receives Claude's tool-use id, so every file call is tied to the hook that let it through.
- **The real Claude Code program, end to end: 38 checks pass** on both versions installed here, 2.1.334 (the desktop app's copy) and 2.1.215 (the terminal's). `scripts/live_check.py` drives `claude` through every path: switch off, question blocked, credential in a question, clean answer, answer withheld, credential in an answer, tool refused, tool allowed, credential file refused, answer rewritten, monitor mode, gateway not running, Controls decided over HTTP, and a Controls server that is down.
- **The trace code against the real `splunk-ao` SDK 0.8.0**, with the network answered in-process: every span is accepted, the export goes to the realm's ingest address with the ingest token, and a refused token, rejected spans and an unreachable service are each reported as "not delivered".

Not verified, and why:

- **Anything against your real Agent Observability account.** No tokens were used. The Controls client, the `ao` setup commands, session creation, and whether the service accepts and scores the traces were tested only against a stand-in server built from the same contract the PseudoCo Assistant uses. `claude-gateway ao check` is the first real test, and it is read-only.
- **A real model.** The terminal `claude` on this Mac is signed out, so the live check uses a stand-in model that returns scripted answers. The hooks, the gateway and Claude Code itself were real. For model routing that means it is not yet known which request settings Haiku 5.5 refuses in Claude Code's calls (a refused call falls back to the model asked for), or how the session reads Haiku's turn when it moves back to Opus. The gateway's model path does reach `api.anthropic.com` through Cisco Secure Access (an unsigned call came back with Anthropic's own 401).
- **How the desktop app draws a withheld answer.** The live check confirms that the app receives the notice in place of the answer. Nobody has looked at it on screen yet.
- **Word-by-word streaming in an interactive terminal.** Covered by tests and by reading the two installed programs, not by a live terminal session.
- **The IDE extensions.**
- **The Client Value Assistant against the real services.** Duo, the Controls on the stream, the Cloud stack's collector and the Agent Observability traces were stand-ins in the live check. The first real run is yours, after the Duo steps above.

Run the live check again after Claude Code updates. Hooks are the gateway's only way in, and this is the check that they still behave as the gateway expects:

```bash
~/claude-gateway/.venv/bin/python ~/claude-gateway/scripts/live_check.py
```

It uses its own temporary folders and a stand-in model, and touches nothing of yours.

## Development

```bash
cd ~/claude-gateway && uv pip install --python .venv/bin/python -e ".[dev,ao]"
```
```bash
cd ~/claude-gateway && .venv/bin/python -m pytest
```
```bash
cd ~/claude-gateway && .venv/bin/python scripts/render_readme.py
```

| Path | What |
| --- | --- |
| `src/claude_gateway/surfaces/claude_code.py` | Turns Claude Code's hook events into checks, and decisions into what Claude Code expects |
| `src/claude_gateway/pipeline.py` | Runs the checks in order: deadline, fail mode, monitor mode |
| `src/claude_gateway/inspectors/base.py` | What a check has to implement |
| `src/claude_gateway/inspectors/agent_observability/` | The Agent Observability check: Controls client, starter Controls, traces, setup |
| `src/claude_gateway/surfaces/installer.py` | Adds and removes the hooks, and writes the hook script |
| `examples/example_inspector.py` | Template for a new check |
| `scripts/live_check.py` | The end-to-end check against the real `claude` |
| `scripts/mock_model_api.py`, `scripts/fake_ao_server.py` | The stand-ins the live check uses |
| `src/claude_gateway/client_value/` | Claude as the Client Value Assistant: Duo, Controls, file tools, the turn, events, traces, the folder |
| `scripts/cv_live_check.py` | The end-to-end check of the Client Value Assistant folder against the real `claude` |
| `scripts/render_readme.py` | Rebuilds `README.html` from this file |

The Agent Observability SDK is optional. Without the `ao` extra everything works except `traces = "splunk_ao"`, and the SDK tests are skipped.
