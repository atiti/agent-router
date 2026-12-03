# AgentRoute

[![CI](https://github.com/atiti/agent-router/actions/workflows/ci.yml/badge.svg)](https://github.com/atiti/agent-router/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/atiti/agent-router)](https://github.com/atiti/agent-router/releases/latest)
[![License](https://img.shields.io/github/license/atiti/agent-router)](LICENSE)
[![OpenSSF Scorecard](https://api.securityscorecards.dev/projects/github.com/atiti/agent-router/badge)](https://securityscorecards.dev/viewer/?uri=github.com/atiti/agent-router)

AgentRoute is a local-first, auditable model router for coding agents. It selects a model,
reasoning effort, and execution backend for every user turn while keeping the same Codex thread,
transcript, tools, and working context.

It is deliberately boring infrastructure: rules are inspectable, decisions are auditable, and
`@fast`, `@normal`, `@smart`, or `@max` always gives the human control. Prefix `@none`, `@minimal`,
`@low`, `@medium`, `@high`, `@xhigh`, `@ultra`, or `@persistent` to override the request reasoning
effort independently of the selected model tier and backend—for example, `@azure @ultra investigate
this incident`. General answer turns using GPT-6 Luna on GPT or Azure have a minimum `xhigh` floor,
so lower requested efforts are raised to `xhigh`. This does not raise the separate routing
classifier's effort; its default remains `low`. An optional LLM classifier can resolve ambiguous
turns; it is disabled until explicitly configured.

![AgentRoute routing three Codex tasks across GPT, Azure, and DeepSeek](assets/terminal-demo.svg)

```sh
curl -fsSL https://raw.githubusercontent.com/atiti/agent-router/main/scripts/bootstrap.sh | sh
source ~/.zshrc
agentroute doctor
codex
```

AgentRoute supports the interactive Codex CLI, `codex exec`, locally rebuilt Codex Desktop,
multiple ChatGPT subscription profiles, Claude and Grok subscriptions, Azure OpenAI, and
tool-compatible DeepSeek endpoints. See
[Install](#install) for prerequisites and the review-before-running flow.

The optional [progress review](docs/progress-review.md) checks the direction of long-running
work, including ordinary prompts, when enabled in a compatible Codex build.

## Zellij session cockpit

With Zellij 0.45.1+ installed, run `agentroute zellij install` once. The installer
adds `ar` and `focus` commands alongside the existing AgentRoute launcher on PATH.

```sh
ar                                # attach/create the persistent workspace
ar list                           # recent chats plus every loaded chat
ar list --namespace Markster     # scope the list (repeat -n or use comma-separated names)
ar board --namespace Private     # scope the live board and keep all alerts active
ar new --dir ~/build/my-project --name "Billing fix"
ar open <id-or-title>              # reuse the chat's pane, or open one
ar move <id-or-title> --tab Markster # move its live pane without restarting Codex
focus <id-or-title>                # jump to an already-open chat
focus board                       # return to the live board
ar tile                           # cycle adaptive vertical/horizontal/stack layouts
ar group set CabinPals ~/build/cabin-pals # route a root into a custom namespace
ar group list
```

The board uses **j/k** or arrow keys to select, **Enter** to open/focus, **/** to
filter, **m** to move the selected chat to another namespace, and **t** to tile the selected
chat's namespace tab. Press **Esc** to cancel a move before confirming it. Pane moves run in the
background, so the board stays responsive while Zellij waits for its permission prompt. Its
states distinguish running, approval,
user input, ready, error, and saved chats. Saved chats can still belong to an older
standalone process; opening one preserves Codex's writer lock and reports a conflict.
ID prefixes/title searches cover the latest 100 chats and every loaded chat; a full
UUID can address older history. Listing and focusing never resume a chat.
Rows begin with chats needing attention and recent activity near the top, then stay in place
while live status and activity times update. New chats are appended during that board run.

The workspace has a **Sessions** tab for the live board and one tab per configured
namespace. The default namespaces are **Markster** and **Private**. New chats route
automatically by configured project root or Git remote; built-in Markster detection
handles Markster-named project directories, Markster GitHub origins, and AgentRoute.
Everything else uses the default namespace. Use `--namespace` with `ar list`, `ar board`,
`ar open`, `focus`, and `ar move` to limit session lookup or display. Repeat the flag or
pass a comma-separated list to select several namespaces.

Namespaces and automatic project routing can be configured in `~/.agentroute/config.yaml`:

```yaml
zellij:
  default_namespace: Private
  namespaces:
    Markster:
      project_roots:
        - ~/build/markster-core
      git_remotes:
        - github.com/markster-io/*
        - github.com/atiti/agent-router
    CabinPals:
      project_roots:
        - ~/build/cabin-pals
    Private: {}
```

CLI overrides remain convenient for one-off project roots: `ar group set CabinPals <project-root>`.
An explicit CLI override takes precedence, then the most specific configured project root,
then Git remote rules. `ar group list` shows configured namespaces and rules, and
`ar group remove <project-root>` removes a CLI override and returns that root to automatic routing.
Project root overrides are stored locally in `~/.agentroute/zellij-project-groups.json`.

Each namespace tab tiles its chats together, so 10–20 sessions stay in a few manageable
views instead of becoming 10–20 terminal windows. Enter on the board opens or focuses
a chat in its namespace tab. `focus <id-or-title>` jumps to an already-open pane; add
`--namespace` when the title is ambiguous. To switch tabs, unlock with **Ctrl-g**, press
**Ctrl-t**, then use **h/l** or select the namespace tab by name. Press **Ctrl-g** again
to lock Zellij controls.

Existing panes are left running during setup. Their current tab stays as it is until
you move them. On the board, press **m** on a chat, choose a namespace with **Tab** or **[ ]**,
then press **Enter**; **Esc** cancels. From a shell, run
`ar move <id-or-title> --tab Markster`, and add `--namespace` to disambiguate the chat lookup.
Either way, the chat's namespace is saved in `~/.agentroute/zellij-chat-namespaces.json`, and
its open terminal moves into that tab without restarting Codex or releasing its writer lock.
A chat without an open pane keeps the saved namespace and opens there next time. A move changes
only that chat; other chats in the same project keep their project routing. Use
`ar group set` to move a whole project folder.
The first move asks Zellij to grant AgentRoute's pane mover **Change application state** permission.

Zellij starts in locked mode so Codex receives its usual keys. **Ctrl-g** unlocks
Zellij controls: **Ctrl-p f** zooms the selected pane; **Ctrl-o d** detaches;
**Ctrl-g** locks again. Detaching leaves the terminal views and shared owner alive.
New panes trigger native adaptive layout cycling; `ar tile` rearranges existing
panes without starting commands again. On restart, Zellij's session resurrection
asks before rerunning saved commands.

To cycle layouts from Ghostty, use **Option+,** for the previous layout and
**Option+.** for the next. Ghostty's `macos-option-as-alt = true` already enables
the other Option shortcuts. Option+[ and Option+] start terminal control sequences,
so Ghostty should translate them to safe aliases. Add these to
`~/Library/Application Support/com.mitchellh.ghostty/config.ghostty` to keep the
bracket keys:

```ini
keybind = alt+bracket_left=text:\x1b,
keybind = alt+bracket_right=text:\x1b.
```

AgentRoute binds those aliases to the previous/next swap layout actions.

With the matching Overwatchr integration installed, Codex Stop hooks resolve the
chat's exact Zellij pane through private, per-chat files under the shared owner's
`zellij-targets/` directory. The running board also observes live approval/input
status changes and clears alerts when work resumes. Keep a board running for those
mid-turn alerts. `ar start` records the outer terminal context for Overwatchr focus.
Mobile stays connected to the same AgentRoute owner independently of Zellij.

## CLI and mobile on the same session

Opt in to a shared routed app-server on macOS or Linux:

```sh
agentroute server enable
agentroute server pair
codex
# Or resume an existing session after its old CLI process has exited:
codex resume <session-id>
```

Pair mobile with this server using the printed short-lived code. Interactive `codex`,
`codex resume`, and `codex fork` attach automatically. Terminal and mobile then view and
prompt one agent through the same session owner. Routed Desktop also joins this owner through
a stdio/WebSocket transport adapter on its next launch. The server stays running after the terminal
closes; each client receives session events. New sessions use the terminal's working directory;
resume/fork retain the saved directory unless `--cd` is explicit. Models, reasoning settings,
permissions, and routed backend tags still apply per session/turn.

The shared owner uses AgentRoute's patched binary, private Unix socket, canonical `CODEX_HOME`,
hooks, and stored backend credentials. It keeps Codex's single-writer protection. Sessions still
owned by an older embedded CLI or Desktop process must be closed there before this server can
resume them. Select this paired host in mobile; a different Desktop server cannot join its
in-memory sessions. An already-running Desktop can occupy the same mobile host registration;
turn off its remote control or close it before connecting the shared owner's relay. Reopening
routed Desktop after enabling shared mode uses the shared owner and avoids this conflict.
`codex exec` and utility subcommands retain their existing execution path.

Desktop startup overrides must also be configured on the shared owner. For the bundled
Desktop tools, run this before enabling the owner (or after safely stopping it):

```sh
agentroute server configure \
  --codex-config 'plugins.codex-app-tools@openai-bundled.mcp_servers.codex_app.enabled=true' \
  --codex-config 'plugins.code-review@openai-bundled.mcp_servers.code-review.enabled=true' \
  --analytics-default-enabled
```

`--codex-config` accepts repeatable non-secret startup `key=value` settings. The Desktop
adapter reports missing overrides before attaching, so its tools are not silently disabled.
`configure` saves settings without restarting an owner or interrupting its work.

`agentroute server status` reports local ownership and mobile relay state. Following a reboot
or server crash, the next interactive CLI launch starts it again. Changing the binary or its
startup routing settings requires an explicit stop/start; active sessions are never restarted
automatically. `agentroute server stop` refuses to stop a server with loaded sessions;
`--force` explicitly allows interruption. `agentroute server disable` changes future CLI
launches while leaving existing shared sessions running. An explicit `codex --remote …`
continues to use the supplied endpoint. CLI provider/profile overrides require embedded mode;
use AgentRoute's `@backend` tags to switch providers in a shared session.

The real runtime integration test uses a local mock model and two connected clients:

```sh
AGENTROUTE_TEST_CODEX_BINARY="$HOME/.agentroute/bin/codex-bin" \
  uv run pytest tests/test_shared_server.py
```

## Prompt tags

Select a model directly with a source and optional effort, for example
`@azure @terra @xhigh`, `@gpt @luna @xhigh`, or `@claude @sonnet @medium`.
Use `@model:EXACT_ID` for an exact deployment identifier. Source, model, tier and effort prefixes
may appear in any order. `@max` remains the MAX tier; `@ultra` selects maximum reasoning.

Family names resolve only within the selected source's configured tier models and explicit
`models` declarations. Unknown or ambiguous models block the turn instead of silently selecting
another model or source. Additional source models use their exact identifier as the map key and
declare `model`, `reasoning_effort` and `context_window`; GPT account-specific declarations belong
to that account profile. Declaring a model records operator access knowledge; it does not grant
provider access, which still needs verification. Ordinary continuation retains an explicit model
and effort; a new source/tier selector or `@auto` returns to that routing mode. Switching sources
submits the next prompt there; it does not automatically replay a failed provider operation.

Run `agentroute help` in a terminal to show the currently enabled tag reference. Tier, backend,
model, reasoning and Claude profile selectors may be combined in any order within the leading
prefix. AgentRoute removes tags before your task is sent to the model.

| Group | Tags | Purpose |
|---|---|---|
| Tier | `@fast` `@normal` `@smart` `@max` | Select the capability tier. |
| Opt-in tier | `@yolo` | Strongest configured model at its highest supported effort; blocked until admitted. See [YOLO tier](#yolo-tier). |
| Automatic | `@auto` | Clear a manual tier/backend preference and return to automatic routing. |
| Backend | `@gpt` `@azure` `@deepseek` `@qwen` | Select an enabled backend. Custom backend names use the same `@name` form. |
| Claude subscription | `@claude:<profile>` | Select a named Claude Code subscription profile for the conversation. |
| Reasoning | `@none` `@minimal` `@low` `@medium` `@high` `@xhigh` `@ultra` `@persistent` | Request reasoning effort independently of tier. |

Examples:

```text
@azure @max @ultra implement this end to end
@gpt @normal @medium explain this architecture
@qwen @normal @low fix this focused test failure
@claude:second @max review this migration
@auto continue
```

Create and sign in to named Claude profiles with `agentroute bridge profile add <name>` and
`agentroute bridge profile login <name>`. A profile handle pins that conversation's Claude
requests to the selected account; if the conversation is already pinned to another Claude profile,
start a new conversation to switch.

If you interrupt a turn and send a correction, the next turn keeps that interrupted turn's
effective tier, backend/model, and reasoning effort. Any explicit tag overrides only its own
setting—for example, `@normal` changes the tier while retaining the backend and effort. Use `@auto`
to clear the interrupted-turn affinity and route automatically. Capacity, account, and safety
policies can still select a visible fallback when the prior route is no longer usable. AgentRoute
uses Codex's `Interrupt` hook to mark the interrupted turn in the local audit store.

> **Alpha:** Codex does not currently accept model overrides from `UserPromptSubmit` hooks. The
> installer builds a narrowly patched Codex from the pinned upstream commit documented below.
> This makes routing native to the active session instead of launching a new process per turn.

## How one turn is routed

```text
user prompt
    │
    ▼
Codex UserPromptSubmit hook ──► AgentRoute classifier ──► SQLite audit
    │                                  │
    │                    provider + model + reasoning effort
    ▼                                  │
the same active Codex thread ◄─────────┘
    │
    └── Stop hook ──► exact per-turn token counters ──► cost statistics
```

The native patch applies the chosen settings before the first model call of that turn. Explicit
read-only retrievals, mechanical edits, bounded replies/messages, and simple questions about existing context take a
deterministic high-confidence FAST lane; hard risk floors still win. Ambiguous decisions can be
sent to a small OpenAI-compatible classifier with a two-second timeout and immediate heuristic
fallback. A short
confirmation such as `ok do it` is never scored as a new tiny task: AgentRoute reads the previous
assistant final answer from Codex's local transcript and classifies that task definition. If the
transcript is unavailable, it inherits the previous selected tier.

Spawned subagents are routed independently. Their triggering task is classified by the same hook
before the child's first model call, and each audit row and route banner identifies whether the
decision belongs to the root agent or a subagent. A child starts with the parent's full or bounded
context according to Codex's spawn request and inherits the parent's effective provider by default.
A qualified explicit `model` can select another configured provider for one child:

```json
{
  "task_name": "policy_audit",
  "message": "Review the policy boundary and report only actionable findings.",
  "model": "agentroute-deepseek/deepseek-flash"
}
```

That qualified model changes only the new child and becomes affinity for that child's later
follow-ups; the parent and siblings keep their own providers. Invalid or unavailable qualified
destinations are blocked before the child calls a provider. For the initial child decision,
AgentRoute reuses
Codex's existing non-secret `task_name` as an internal routing hint. The actual delegated task
remains provider-encrypted, and all routing metadata is ephemeral: it is stripped before rollout
serialization and never appears in the child model's visible input. An opaque follow-up inherits
the exact child's most recent tier and backend, without borrowing state from the root or a sibling.
Child completion and token accounting use Codex's `SubagentStop` event and the child's own
transcript.

The classifier is a second-stage judge, not the primary router. Explicit overrides, approved agent
requests, high-confidence rules, and credential-shaped prompts never reach it. It returns the
cheapest sufficient tier, confidence, and task type; only the task type, confidence, and a hash of
its explanation are audited.

### Provider-owned checkpoints

When an opaque checkpoint is present or its transcript cannot be safely inspected,
AgentRoute leaves the native model, provider, account and effort unchanged. This
also applies to explicit routing tags: the hook returns no route overrides and
does not stop the turn. Codex validates checkpoint ownership; valid same-owner
continuation remains available and a genuinely foreign checkpoint is still rejected.

AgentRoute never infers account ownership from older routing records, clears
native history filters, or edits saved history. Sessions without a transcript
use the same native-only fallback. To enable adaptive routing again, compact to
plaintext on the original provider/account. This fallback does not repair an
already foreign checkpoint or automatically convert its history.

### Adaptive provider selection

Tier classification answers how much capability the task needs. Optional provider selection then
chooses among your configured tier targets on GPT, Claude, Grok and DeepSeek. Enable and inspect it:

```bash
agentroute provider-selection shadow --candidate gpt --candidate claude --candidate grok --candidate deepseek
agentroute provider-selection adaptive
agentroute provider-selection
agentroute provider-selection static  # return to backend_by_tier
```

`static` is the default. `shadow` records a recommendation while execution keeps the existing
provider. `adaptive` uses the recommendation on the next turn; it requires no chat/server restart.
It does not switch a model in the middle of a running request. Existing explicit source/model tags,
session preferences and qualified child models still win. Use `@auto` to clear a prior explicit
provider pin. Automatic provider choices, including goal continuations, do not create pins. An
automatically inherited child provider becomes a preference rather than a lock in adaptive mode.

The selector excludes disabled/unconfigured providers, missing credentials, unavailable local
Claude/Grok bridges, exhausted quotas, reached configured API budgets, models without tools and
known insufficient context windows, and providers whose configured risk floor exceeds the
classified tier. Switching an existing measured context to a model with no
configured context limit is also excluded; add its verified `context_window` to the tier target or
model capabilities. The prior input count is a lower bound, not proof that a future assembled
request fits. Codex still owns compaction and final request admission. If every admitted provider
is excluded, the turn stops with an explanation instead of escaping the candidate list.

By default the selector ranks eligible subscription backends (`gpt` and `grok`)
first. Claude must be explicitly added to this list after confirming its bridge uses
`claude-code` credentials; API-key and auto modes may incur per-token charges. It considers other
eligible backends when no subscription is eligible; unknown quota does
not count as exhausted. Explicit provider and model choices still take precedence. Configure
`routing.provider_selection.subscription_backends` for your billing arrangements, or set
`prefer_subscriptions: false` for score-only ranking. Receipts include `billing_class` and
`selection_pool` to explain the choice.

Ranking uses task preferences, fresh subscription usage, configured budget headroom, an
API-equivalent 4K-input/1K-output cost proxy, and a penalty for switching providers. Unknown usage
and prices remain labeled unknown and receive conservative penalties. The cost proxy is not a
subscription charge or a forecast of the task's total cost. GPT account failover uses the existing
account/catalog validation before rejecting an exhausted account pool. Claude reads identity-bound
local quota samples (up to one hour old); Grok reads its existing short-lived usage/cooldown cache.
Inspect a recorded decision with `agentroute why --decision-id 123` (find IDs with
`agentroute history`). The report shows candidate billing classes, scores, quota status, exclusions,
provider pool and actual application state. `agentroute audit-report --limit 500` summarizes
classifier status, outcomes, provider selection and feedback coverage. Add human judgments with
`agentroute label 123 correct` or `too-low`, `too-high`, `failed`, `changed-task`, or `overridden`.
Unlabeled decisions and manual overrides alone do not establish routing quality. The report uses
existing local receipts and does not add prompt logging.

The selector sends no prompt to candidate execution providers. API budgets/quotas require
`capacity.enabled: true`; it does not create budgets or enable providers for you.

Configure `routing.provider_selection.task_preferences` to reorder providers for a task type,
for example `architecture: [claude, gpt, grok, deepseek]`. These defaults are operator-tunable
policy priors, not benchmark rankings. `switch_penalty`, `usage_weight`,
`unknown_capacity_penalty` and `cost_weight` tune the tradeoffs. Each route's selection receipt
includes `provider_selection` with scores, usage observations, exclusions and the recommendation.

Changing the model in a long conversation re-reads the whole context uncached, so routing
holds steady once a conversation is large. A provider change costs
`switch_penalty * (1 + context / switch_context_scale_tokens)` (default scale 50,000 tokens):
free choice at the start of a session, effectively pinned at a few hundred thousand tokens
unless the active provider runs out of capacity. Within a provider, a lower tier is applied only
after it has been proposed on `routing.switching.downgrade_confirmations` consecutive prompts
(default 2) once the context exceeds `hold_context_tokens` (default 40,000). Upgrades, explicit
tags and capacity failover always apply immediately. A held proposal appears in the route as
`TASK_STICKINESS` and in the receipt under `task_stickiness`.

To build accuracy evidence, set `audit.store_task_summary: true` to keep the first 160 characters
of each routed prompt, then draw a labelling sample across classifier sources:

```sh
agentroute audit-sample --count 20 --days 7
agentroute label 23584 too-high --notes "status lookup did not need SMART"
```

Short continuations such as `ok continue`, `okay, please continue`, and `finish it` preserve the
ongoing task's capability. Classifiers receive bounded prior context plus objective, coordination
role, scope and failure counters. `include_previous_assistant: false` or `max_context_chars: 0`
omits prior/objective text; runtime signals remain bounded and contain no conversation text.

An agent that knows its current tier is insufficient can explicitly ask for the next turn's tier by
ending its final response with two visible plain-text lines:

```text
MODEL_REQUEST: SMART
MODEL_REQUEST_REASON: The production failure spans several services.
```

When `routing.agent_requests.auto_approve` is enabled, AgentRoute continues eligible shared Codex
chats from maintenance and upgrades existing goals on their next native continuation. The tier
must increase and stay within the configured ceiling and session limit. GPT MAX still requires
explicit selection because it uses a different tool policy. Waits and newer turns take priority. Use an agent request only when work can continue under the existing authorization.

With auto approval disabled, reply `approve model upgrade` on the next turn to accept the tier. Short confirmations
such as `ok do it` and `proceed` also work. To select a tier and give an instruction in the same
message, start it with a tier tag such as `@smart you can flash it`. Policy caps, risk floors,
and Codex model compatibility checks still apply. The routing audit records the requested tier
and a SHA-256 hash of the reason.

| Tier | Default Codex target | Typical work |
|---|---|---|
| FAST | `gpt-6-luna`, xhigh | greetings, exact retrieval, status checks, formatting, mechanical edits |
| NORMAL | `gpt-6-luna`, xhigh | routine communication, analysis, and implementation |
| SMART | `gpt-6.1-sol`, high | debugging, security, complex changes, and tool orchestration |
| MAX | `gpt-6-astra`, xhigh | exceptional architecture and high-risk cross-cutting work |

Mappings, thresholds, and risk floors are editable in `~/.agentroute/config.yaml`. The GPT/Azure
Luna `xhigh` minimum is a model-safety floor and cannot be lowered by tier defaults or prompt tags.
Existing GPT model and effort selections are preserved when configuration loads.
New installations receive the current bundled defaults. To adopt a newer model,
update its mapping explicitly and start or resume Codex with a refreshed model
catalog; a running process retains the catalog it loaded at startup.

### YOLO tier

`@yolo` is an explicit fifth tier above MAX: the strongest configured model at its highest
supported reasoning effort. It changes only the model and effort; tool permissions,
approvals, sandboxing, budgets and account access are unchanged. Automatic routing never
selects it: classifiers, risk floors, hysteresis and progress review stay within FAST–MAX.

```text
@yolo solve this difficult problem
@gpt @yolo review this design
@claude @yolo investigate the failure
@grok @yolo research this question
@azure @yolo use my Astra deployment
@max return to my normal maximum tier
```

**Admission.** YOLO is disabled until the operator raises the existing policy cap:

```yaml
policy:
  max_tier: yolo
```

With the default `max_tier: max`, `@yolo` stops the turn with a visible message; it never
runs MAX under a YOLO label. A blocked attempt is audited (`capacity_status: yolo_blocked`) but
does not leave the thread in YOLO: the next plain prompt routes normally. `agentroute doctor` reports admission and each backend's YOLO
target.

| Backend | Bundled YOLO target | Wire effort |
|---|---|---|
| `gpt` | The Astra model your MAX names (`gpt-6.2-astra` by default), `ultra`; none if MAX is not Astra | `ultra` |
| `claude`, `fable` | `claude-fable-5-2`, `ultra` | Anthropic `max` (bridge translation) |
| `grok` | `grok-4.7`, `xhigh` (equal to MAX; no stronger Grok effort is known) | `xhigh` |
| `azure` | The Astra deployment your Azure MAX names (for example `dev-gpt-6-astra`), `ultra`; none otherwise | `ultra` |

Bundled targets are added in memory without changing any mapping and are never written to
your config file unless you configure or change them. They cannot be removed by deleting
them from the file (they are re-added on load); remove the backend from
`routing.provider_selection.candidates`, override the entry, or keep `policy.max_tier: max`
instead. Other
backends (Gemini, DeepSeek, local or custom) have no YOLO mapping, which means unavailable;
there is no fallback to their MAX target. Add `backends.<name>.tiers.yolo` (or a ChatGPT
account's `capacity.profiles.<name>.tiers.yolo`) only after verifying that model and effort
with a live request. A target whose effort the provider is not known to accept (GPT/Azure up
to `ultra`, Claude `low`–`max`/`ultra` on effort-capable models, Grok up to `xhigh`) is excluded
with a reason, and so is an unsupported explicit pair such as `@grok @yolo @ultra`; effort is
never silently lowered. `@yolo @high` applies an explicit lower effort and records both the
preset and the applied effort in the receipt. A continuation carries an explicit effort only
on the same backend; after a backend change the new backend's YOLO preset applies.

**Provider order.** Without a provider tag, YOLO ranks only the admitted
`routing.provider_selection.candidates`: eligible subscriptions (GPT, Claude, Grok; ordered
within the group by task preference, usage and switching cost), then other candidates with a
YOLO mapping, and Azure last if `azure` is in the list (it is not by default; `@azure @yolo`
pins it directly). A
cheaper or less disruptive Azure route never outranks an eligible subscription. Account
rotation, capacity, login, context-window and tool checks apply as for other tiers; unknown
quota is not treated as exhaustion. Provider, session and interrupted-turn pins are binding:
if `@azure @yolo` cannot run, the turn stops instead of moving to another provider.

**Continuation.** Continuations of the opted-in task (`ok continue`, interruption recovery,
goal continuation) keep YOLO only when the previous route recorded its opt-in source. A new
independent task returns to ordinary classification, and `@max`, any other tier tag or `@auto`
exits YOLO. A confirmed `MODEL_REQUEST: YOLO` is offered to agents only while YOLO is admitted.
Receipts include a `yolo` block with the opt-in source, model, backend and the preset,
requested and applied efforts.

**Rollback.** Select `@max` (or another tier), set `policy.max_tier: max`, and restore your
saved configuration. Before downgrading to a release without YOLO, remove `tiers.yolo`
entries and `max_tier: yolo` (an older release cannot parse it and fails open). It also
cannot parse a `yolo` audit tier, so its hook fails open in a session whose latest route was
YOLO; start a new session there. Do not delete audit history or credentials. See [docs/yolo-tier.md](docs/yolo-tier.md) for the acceptance matrix.

### Routing quality and autonomy options

These options are off by default. Existing routing is unchanged until you enable them in
`~/.agentroute/config.yaml`.

```yaml
routing:
  # Go one tier up when the classifier is unsure on consequential work.
  uncertainty_bump:
    enabled: true
    below_confidence: 0.70
    task_types: [implementation, debugging, security, architecture]
    max_tier: smart        # never raises past this tier, and never to MAX or YOLO

  # Start a task type one tier higher once you keep correcting it upward.
  learned_floors:
    enabled: true
    window_days: 30
    min_samples: 20        # turns of that task type before anything is learned
    min_bump_rate: 0.25    # share followed by a stronger manual tier
    max_tier: smart

  # Continue automatically on a higher tier after an eligible agent model request.
  agent_requests:
    auto_approve: true
    max_tier: smart        # never YOLO
    max_per_session: 3
```

`learned_floors` reads only your local audit history, so each installation learns from its own
corrections. Manual tier choices such as `@normal` are never overridden by any of these options.
Each raise appears in the decision's reason codes (`UNCERTAINTY_BUMP`, `LEARNED_FLOOR`,
`AGENT_ESCALATION`).

### Daybreak Blue for security work

For ChatGPT accounts that have [Daybreak Blue access in Codex](https://help.openai.com/en/articles/20001258-openai-daybreak-trusted-access-for-cyber-overview),
set `routing.security_daybreak_enabled: true` in `~/.agentroute/config.yaml`.
AgentRoute checks the **selected ChatGPT profile's** recent Codex model catalog. When a security,
authentication, or vulnerability task would use GPT-6 Sol or Luna and that profile lists
`gpt-daybreak-blue-latest`, it requests that Daybreak Blue model on the existing `gpt` backend.
No API key, extra backend, or separate Codex home is needed. A profile without the model keeps
its ordinary GPT target. Explicit tier choices (including `@max` Astra) and Azure/other backend
choices are respected. The route banner shows whether Daybreak was requested or the standard
model was kept.

The local catalog is an access hint, not proof that a particular request succeeded. Check the
Codex route-application receipt for the actual model and any rejection. If an account gains
Daybreak access, refresh its Codex model catalog by starting a new Codex session. Daybreak
availability still depends on the account and its approved access controls.

## Execution backends

Tier model and reasoning defaults can be kept together with
`routing.reasoning_effort_policy: tier_default`. The default `adaptive` policy still lets the
classifier choose reasoning independently. Under `tier_default`, the selected tier's configured
effort wins over classifier and inherited effort; an explicit reasoning tag still wins, subject to
the model's required minimum. This also supports `max` effort on models that accept it.

To roll out new defaults without changing running sessions, set `launch_config` in the ordinary
AgentRoute configuration to the path of a complete new configuration. Ordinary `codex` launches
select that file once and export `AGENTROUTE_CONFIG` for their hooks; existing hook processes
continue reading their original configuration. Relative paths resolve beside the original file.
An explicit `AGENTROUTE_CONFIG` always wins. Missing targets, redirect chains and redirected
configurations with shared-server ownership enabled are rejected; existing owners are not restarted.
This setting is opt-in, preserves the canonical Codex home and audit directory, and does not
restart sessions. Refresh and maintain the selected complete configuration as its own settings;
commands launched without `AGENTROUTE_CONFIG` continue to edit the original configuration.

The built-in `gpt` backend uses the existing ChatGPT subscription login. Azure OpenAI and
DeepSeek use API credentials from environment variables; AgentRoute never writes those secrets to
configuration or audit storage. Enable and map them with:

```sh
# Azure's URL includes /openai/v1; both Azure hostname forms are supported.
export AZURE_OPENAI_API_KEY="..."
agentroute backend-enable azure \
  --base-url https://YOUR-RESOURCE.openai.azure.com/openai/v1 \
  --fast-model YOUR_FAST_DEPLOYMENT \
  --normal-model YOUR_NORMAL_DEPLOYMENT \
  --smart-model YOUR_SMART_DEPLOYMENT \
  --max-model YOUR_MAX_DEPLOYMENT

# Some resources expose the equivalent hostname:
# https://YOUR-RESOURCE.cognitiveservices.azure.com/openai/v1

export DEEPSEEK_API_KEY="..."
agentroute backend-enable deepseek

agentroute backend-route fast deepseek
agentroute backend-route normal azure
# Or make one ready backend the default for every tier (for example, when a
# ChatGPT subscription has exhausted its current usage allowance):
agentroute backend-default azure
agentroute backend-status
```

For an OpenAI-compatible bearer-auth proxy in front of Azure, use its `/v1` base URL and add
`--api-key-header authorization`.

### Local and custom OpenAI-compatible backends

Add any endpoint that implements the OpenAI **Responses API** with `backend-add`. It is not
restricted to a provider allowlist. The backend name becomes both the route target and the prompt
prefix, so `ollama` is selected with `@ollama` inside Codex. Custom backends default to
`functions_and_apply_patch`: this deliberately keeps the admitted Codex safety authority while
only passing function calls and `apply_patch` to an unvalidated provider. Use `--tool-compatibility
full` only after validating the endpoint's tool behavior for your workload.

Ollama's local OpenAI-compatible endpoint needs no API key:

```sh
ollama pull qwen3-coder:30b
agentroute backend-add ollama \
  --base-url http://127.0.0.1:11434/v1 \
  --model qwen3-coder:30b \
  --display-name "Local Ollama"
agentroute backend-route fast ollama
```

Use `@ollama fix the lint error` to select it for one session, or `agentroute backend-default
ollama` to make it the default for every tier. An arbitrary authenticated gateway works the same
way; AgentRoute records only the environment-variable name, never the key:

```sh
agentroute backend-add private-gateway \
  --base-url https://models.example.com/v1 \
  --model fast-model \
  --smart-model reasoning-model \
  --api-key-env PRIVATE_GATEWAY_KEY
export PRIVATE_GATEWAY_KEY="..."
# Or persist it in AgentRoute's owner-only credential file:
agentroute backend-credential-import private-gateway PRIVATE_GATEWAY_KEY
```

`backend-add` requires a `/v1` base URL because Codex sends Responses API requests. A provider
that only implements Chat Completions is not compatible as an execution backend yet; it can still
be used for the classifier through `agentroute classifier-enable`.

For a persistent local test without putting a key in YAML or Codex TOML, import it from the
current process into AgentRoute's owner-only credential file, then unset the source variable:

```sh
agentroute backend-credential-import deepseek DEEPSEEK_API_KEY
unset DEEPSEEK_API_KEY
```

Backend mappings are defaults, not lock-in. Prefix a prompt with `@gpt`, `@azure`, or
`@deepseek`; combine it with a tier override in either order, such as
`@deepseek @smart review this design`. Disabled or unavailable configured backends visibly fall
back to `gpt`. An explicit backend becomes the root session preference, so contextual follow-ups
stay on the same backend and selected tier by default; use another backend prefix to switch or
`@auto` to return to automatic backend selection. Subagents keep independent preferences. Routing
prefixes are removed before the task is recorded or sent to the model.

`agentroute backend-default BACKEND` is the quota/failover control for future turns: it changes all
four tier defaults after verifying that the destination backend is enabled and credential-ready.
Run `codex` normally afterward. Provider prefixes are prompt syntax inside Codex—for example,
`@azure hello`—not shell commands such as `azure hello`. AgentRoute does not automatically replay a
failed provider request against a different provider because that could repeat a side effect or move
provider-bound state across a trust boundary.

Provider changes happen inside the active thread: Codex rebuilds only its
provider-specific request session while retaining the local conversation, tools, and turn state.
Once a thread has mixed providers, AgentRoute removes provider-bound
encrypted reasoning, compaction state, encrypted function arguments, and response item IDs while
preserving ordinary messages and portable tool-call history on every later provider request.
AgentRoute also applies a provider-declared tool compatibility profile. DeepSeek currently receives
ordinary function tools plus the `apply_patch` custom tool because its Responses API rejects
Codex's custom Code Mode `exec` tool. This changes only the wire format: the active Codex sandbox,
approval, Guardian, reviewer, and Node/Code Mode safety authority remains local and unchanged.
The same compatibility profile is applied when Codex starts an isolated automatic-review session,
so its existing read-only inspection tools are encoded as ordinary functions rather than an
unsupported custom `exec` tool.

Automatic approval review is routed independently from the worker tier. Each API backend defaults
to its FAST model at low reasoning effort, so a SMART or MAX worker does not make a bounded command
review unnecessarily expensive. The review stays on the same backend and credential boundary for
predictable availability and tool compatibility. Pin a separately validated reviewer when enabling
a backend with `--review-model MODEL`; `agentroute backend-status` shows the effective reviewer.
Guardian remains fail-closed and retains the same local policy, sandbox evidence, and authority
regardless of reviewer model.

### Claude models through the local bridge

New bridge defaults: Haiku 5.5 FAST (low effort), Sonnet 5.5 NORMAL (medium) / SMART (high), Fable 5.2 MAX (high). Use `@fable` to keep every tier on Fable 5.2 and `agentroute bridge install --update-models` to update existing mappings. See [the bridge guide](docs/claude-bridge.md) for reasoning effort and subscription setup.

Claude models are not served through the OpenAI Responses API, so AgentRoute ships a small local
bridge that accepts Responses requests from Codex, calls the Anthropic Messages API, and streams
the result back in the shape Codex expects. One command registers the backend, installs it as a
background service, and waits until it answers:

```sh
agentroute bridge install     # idempotent; safe to re-run after changing the port
agentroute bridge check       # one live round trip through the configured credential
agentroute bridge usage       # subscription limits: 5h, weekly, and any scoped weekly cap

# then, inside Codex:
@claude explain this stack trace

# or make a tier, or everything, route through Claude:
agentroute backend-route normal claude
```

`agentroute bridge status` reports whether the service is installed, loaded, and answering, and
`agentroute doctor` includes a `bridge` row that fails with the exact next command when the
service is missing or silent. `agentroute bridge uninstall` removes it. The service is a
LaunchAgent on macOS and a `systemd --user` unit on Linux, restarting automatically and logging
to `~/.agentroute/bridge.log`; `agentroute bridge serve` runs the same bridge in the foreground
for debugging.

Large tool catalogs on current Claude models use Anthropic's native tool search:
all tools remain available, while their full definitions load only when needed.
Search results survive tool continuations and resumed tasks in the private local
replay store. The bridge publishes the models' 1M context limits into Codex's
routing catalog. After upgrading, run `agentroute bridge install` and restart
Codex Desktop or your CLI session so it reloads that catalog. Existing tasks can
be resumed.

For a subscription bridge, the `◆ MODEL ROUTE` notice shows the last recorded 5h and weekly
usage percentages and their recording time. Use `agentroute bridge usage` for a current account
read. The Codex runtime and Claude bridge remove Codex identity claims from requests sent
to models; subscription traffic still carries the Claude Code identity block required
for that credential.

The bridge reads the same credential Claude Code already stores. `--credential claude-code` is
the install default: it uses the rotating subscription token from the macOS Keychain, refreshes
it through Claude Code's own flow when it expires, and writes the result back, so Claude Code
keeps working. The bridge also replays Claude Code's identity block, which Anthropic requires
before it will serve a subscription credential. `--credential api-key` reads
`ANTHROPIC_API_KEY` instead, which is the path Anthropic's terms cover. `--credential auto`
prefers the API key and falls back to the subscription credential, and `serve` prints a warning
when it runs on the subscription.

Bridging is translation, not a wrapper: Codex keeps its sandbox, approvals, Guardian policy, and
tool authority. Requests are converted to Anthropic Messages payloads (`instructions` become the
system block, function and freeform `apply_patch` calls become `tool_use` blocks, tool outputs
become `tool_result` blocks, images are passed through as base64), and the stream is converted
back into Responses SSE events including the output-item events Codex requires for streaming
text. Long-context beta is negotiated per model, because Anthropic rejects it for Haiku. Prompt
prefixes, tier overrides, and mid-thread provider switches work unchanged: `@claude @smart ...`
runs that turn on `claude-sonnet-5-5` at high effort, and the next prompt can switch back to `@gpt`. Claude tokens
are priced with Anthropic's published rates, so `agentroute usage` reports their cost beside
every other backend.

Full setup, credential, usage-limit, and troubleshooting detail lives in
[Running Claude models through the bridge](docs/claude-bridge.md).

## Gemini — parked

Gemini support is parked. The direct API backend (`agentroute-gemini`) is kept so
the work is not lost, but it is not installed, routed, or recommended: Google
requires an OAuth client of your own for the `generative-language` scope, and the
subscription route cannot be reached without impersonating Google's client.
`agentroute-gemini` stays available for anyone who creates that client; see
[the Gemini guide](docs/gemini-bridge.md).

The earlier `agy`-based Antigravity bridge was withdrawn: Codex could not drive it
as a plain model, so using it meant running a second agent with a second approval
path and its own instructions.


`agentroute gemini login` stores a Google OAuth refresh token, and
`agentroute gemini install` runs a loopback bridge on `127.0.0.1:8817` that calls
Gemini's `generateContent` API itself. Nothing shells out to Antigravity or any
other CLI. Tool declarations become native Gemini `functionDeclarations`, and
Gemini's `functionCall` parts return as Codex tool calls, so `@gemini` runs with
the same sandbox, approvals, and tool authority as every other backend.

Model tiers are discovered from the account rather than hardcoded, because
Google renames and retires models. `agentroute gemini check` refreshes the token,
lists the models the credential may use, and sends one live prompt.
The alternative Vertex AI transport reuses an existing `cloud-platform` token.

Gemini turns are accounted like every other backend: `agentroute gemini usage`
shows today's and this month's tokens and spend, and
`agentroute capacity budget gemini --daily 10` adds a spend guard that also
drives failover. See
[Gemini setup, transports, usage and troubleshooting](docs/gemini-bridge.md).

## Grok subscription

With the official Grok CLI installed and signed in (`grok login`), run
`agentroute grok install`, then select `@grok` in Codex. The independent loopback
service reuses the CLI login and delegates refresh to Grok. Automatic tier routes
stay as configured. Defaults map FAST to `grok-4.7-build-fast`, NORMAL to `grok-4.6`,
and SMART/MAX to `grok-4.7`, with a conservative 256,000-token context window.
`agentroute capacity status` shows the account's shared allowance and local reset
time; stats and analytics include configurable Grok token-rate estimates.
See [Grok setup, monitoring, pricing and troubleshooting](docs/grok-bridge.md).

The separate `@grok-api` backend can use public xAI API keys with explicit credential import
and `agentroute grok serve --credential api-key` on port 8093. `@grok` retains the
flat-rate CLI subscription on port 8092. API mode keeps upstream and local
client credentials separate; token-cost estimates and retry cooldowns are available,
while API credit-balance telemetry is unavailable. Follow the [API setup guide](docs/grok-bridge.md#public-xai-api-key)
for backend registration and persistent operation.

## Capacity management and subscription failover

Capacity management is opt-in. It reads the ordinary ChatGPT subscription allowance already
polled by Codex's app-server, and uses locally audited token receipts to enforce optional
daily/monthly USD ceilings for API backends. Grok subscription routing reads the CLI's
billing endpoint when its 60-second snapshot expires; GPT uses the existing app-server snapshot. Account identifiers are reduced to a local 16-character hash in the audit database and are
never shown in a banner, config file, or report.

```sh
# Warn at 85%, move automatic routes away at 95%, and require 20% headroom before recovery.
agentroute capacity enable

# API ceilings use actual local receipt-derived API-equivalent cost, not a subscription invoice.
agentroute capacity budget azure --daily 20 --monthly 300
agentroute capacity budget deepseek --daily 10

# Choose the preference ring. A ring is allowed; each backend is tried once per turn.
agentroute capacity fallback gpt azure
agentroute capacity fallback azure deepseek
agentroute capacity fallback deepseek gpt

agentroute capacity status
agentroute analytics --days 30
```

`capacity status` labels GPT subscription profiles and Claude subscription profiles separately,
and includes the Grok allowance in the backend table.
Each Claude profile has its own usage and identity row; `Default` marks the profile used for new
Claude threads. Account IDs in the GPT profile table are masked hashes. `--no-probe` skips live
quota reads and shows saved samples only. Reset times are displayed in local time.
GPT status probes use OpenAI regardless of the execution provider in your Codex configuration.
They show live subscription usage even when capacity management is disabled; viewing status
does not enable automatic account or provider switching.

When capacity is healthy the route banner includes `capacity healthy · subscription 62% used`.
At the warning threshold it says `CAPACITY WARNING` and includes the reset time when available.
For an automatic route AgentRoute can safely move the *next* turn to the next ready backend:

```text
CAPACITY FALLBACK: gpt capacity unavailable (…) · using azure
```

Provider-specific encrypted state is stripped on that boundary, while ordinary conversation and
portable tool history remain. AgentRoute never replays an in-flight provider request.

An explicit `@gpt`, `@azure`, or sticky session route is intentionally fail-closed when that
backend is exhausted or over budget. The banner and stop message explain the next action:

```text
CAPACITY BLOCKED: explicit session route gpt is capacity-locked. Use @auto to permit backend fallback.
```

Limits belong to their provider: Claude's exhausted window cannot block `@gpt continue`.
A fresh healthy ChatGPT account read can recover an old session lock. `@auto` clears a manual
route and follows the configured fallback chain; without a fallback configured it does not
try every enabled backend. Use an explicit destination tag to switch directly, or configure
`agentroute capacity fallback gpt azure-direct` for that automatic fallback.

### Failing over after a provider error

When the Grok or Claude bridge sees an upstream error, it records the backend, HTTP status and a
short error code (never prompt or response text) in `~/.agentroute/state/provider-failures.json`.
If you then retry after that failed or interrupted turn, AgentRoute does not pin the retry back to
the provider that just failed: adaptive ranking or the configured fallback chain picks another
provider, and the route banner says why. A provider you name in the prompt (`@grok`) is always
retried as asked. The Grok bridge also treats HTTP 402 and quota or credit error codes like a 429
and pauses routing to Grok until the cooldown ends. Bridge logs now show `grok upstream HTTP <status>
code=<code>` for each failure.

### Multiple ChatGPT subscriptions, one Codex home

AgentRoute keeps the normal Codex state directory as the only `CODEX_HOME`. Sessions, `config.toml`,
hooks, MCP servers, skills, plugins, history, and rules therefore remain shared and resumable. The
stock `~/.codex/auth.json` is the implicit **default** account. Additional accounts contain only
credentials under `~/.codex/accounts/<name>/auth.json`.

```sh
# Your normal Codex login is already the default account.
agentroute account list

# Add a second subscription without creating another Codex setup.
agentroute account add work --select
agentroute account login work

# Keep MAX on Astra where this account supports it, and use Sol where it does not.
agentroute account model default max gpt-6-astra --reasoning-effort xhigh
agentroute account model work max gpt-6-sol --reasoning-effort high

# Use an account for new threads. Existing threads preserve account affinity.
agentroute account use default
```

Selection happens inside the active `UserPromptSubmit` hook, not at Codex launch. When a
subscription is authoritatively exhausted, the next turn can continue the same thread using another
signed-in account:

```text
◆ ACCOUNT FAILOVER · work → default · current subscription exhausted · continuing this thread on the next turn
```

The transcript and thread remain in the canonical home. When a switch is admitted, foreign
provider-bound reasoning, encrypted function arguments, and response item IDs are removed from
the outgoing request. If the latest checkpoint is opaque or unverified, AgentRoute keeps the
native route and lets the runtime validate it; failover may be blocked to preserve the history. AgentRoute
never interrupts or replays an in-flight request, and
unknown quota telemetry never triggers an account switch. When a turn has neither a quota snapshot
nor account affinity, AgentRoute checks the matched account directly; a confirmed exhaustion for the same
identity can then trigger failover. A failed or inconclusive check retains the current account.
Automatic failover requires the destination account's own fresh model catalog to list
its effective target for the requested tier (including per-account overrides). Missing or stale
catalogs do not qualify an account as a new failover destination. Before considering a destination with an unknown catalog, AgentRoute attempts native catalog discovery
in an isolated temporary Codex home, with a five-minute retry cooldown per account. It trusts the
native cache rather than generated aliases. Existing accounts with unknown
model access continue with a `model access unverified` notice; known unsupported targets trigger
selection of a compatible account or block the turn if none is available. Explicit model requests
retain their requested model and are checked against the destination account as well.

A session returns to `capacity.active_profile` when that account has verified model support and
known healthy quota below `switch_percent - recovery_margin_percent`. Recovery occurs at a turn
boundary and uses the same credential/state isolation as failover. With the default thresholds,
usage must be at most 75% before recovery. Unknown quota never triggers recovery. The account banner
shows `preferred account recovered`, `failover`, or `session affinity`, plus whether model access
was verified. Configure compatibility mappings with
`agentroute capacity profile-model ACCOUNT TIER MODEL`.

To migrate an old isolated home, copy only its file-backed credentials; its original directory is
left untouched as a rollback option:

```sh
agentroute account migrate work ~/.codex-work --select
```

If the old login is Keychain-backed rather than stored in `auth.json`, add the account and sign in
again with `agentroute account login work`. Do not copy configuration, sessions, skills, MCP
configuration, or hooks: the canonical `~/.codex` already owns them.

## Optional LLM classifier

For best routing quality, use a small cloud model only for ambiguous turns. This avoids maintaining
a local model runtime while deterministic turns remain sub-millisecond. AgentRoute requires a
dedicated environment variable and explicit permission before any bounded task context leaves the
machine:

```sh
export AGENTROUTE_CLASSIFIER_API_KEY="..."
agentroute classifier-enable --allow-remote \
  --endpoint https://api.openai.com/v1/chat/completions \
  --model gpt-5.6-luna
agentroute classifier-status
```

The key is never written to AgentRoute configuration or audit storage. It can also be read from an
owner-only file, which avoids requiring a long-lived shell environment variable. Verify the model
against the provider's `/v1/models` catalog after enabling it:

```sh
install -m 600 /private/path/classifier.key ~/.agentroute/classifier.key
agentroute classifier-enable --allow-remote \
  --endpoint https://models.example.com/v1/chat/completions \
  --model classifier-model \
  --api-key-file ~/.agentroute/classifier.key
agentroute classifier-verify
```

For a LiteLLM service exposed only on a private or Tailscale IP, HTTP requires a second, narrowly
scoped acknowledgement. Public HTTP endpoints remain rejected:

```sh
agentroute classifier-enable --allow-remote --allow-private-http \
  --endpoint http://100.64.0.10:4000/v1/chat/completions \
  --model dev-classifier \
  --api-key-file ~/.agentroute/classifier.key \
  --timeout 5 --reasoning-effort low
agentroute classifier-verify
```

To keep all classification local, point the same interface at an OpenAI-compatible loopback
endpoint such as Ollama; loopback HTTP is permitted without remote-egress flags:

```sh
agentroute classifier-enable \
  --endpoint http://127.0.0.1:11434/v1/chat/completions \
  --model qwen3:4b
```

Use `agentroute classifier-disable` to return to deterministic-only routing.

For an HTTPS classifier that needs a trust bundle independent of the launching
process, set `routing.classifier.tls_ca_file` to a readable PEM CA bundle in your
AgentRoute configuration. It applies only to that OpenAI-compatible classifier's
catalog and inference requests. Leaving it unset preserves the usual environment
and system trust selection. Explicit invalid bundles fail closed; certificate and
hostname verification remain enabled. Local HTTP and other services are unchanged.

### Hosted TypeSafe JEV as primary classifier

Use [TypeSafe's official System One API](https://docs.typesafe.ai/api) with a private key file
(mode `600`) or the `TYPESAFE_API_KEY` environment variable:

```sh
agentroute classifier-jev-enable \
  --endpoint https://api.typesafe.ai/v1/systemone \
  --model jev-latest \
  --api-key-file ~/.agentroute/credentials/typesafe-api-key \
  --allow-remote \
  --timeout 5 \
  --acceptance-threshold 0.55
agentroute classifier-status
agentroute classifier-verify
agentroute doctor
```

The setup command authenticates and checks the model catalog before saving. `--allow-remote`
authorizes sending the current classification prompt to TypeSafe; previous assistant context
is excluded by default. The key stays in its private file, outside the config and audit receipts.
The hosted model is primary, while your existing OpenAI-compatible classifier configuration
remains the fallback for low-confidence selections. Timeouts and API failures use deterministic
heuristics. Manual tags, credential-sensitive prompt handling, and risk floors still apply.
Audit receipts distinguish `cloud_jev` from the local substitute and record the actual responding
model, latency, token usage, and tier signals. `classifier-refresh` refreshes its catalog when stale.
New prompts load the configuration immediately; no Codex restart is required.

`jev-latest` is TypeSafe's stable alias, currently pointing to `jev-1.13.0`. The alias can move
with a future release; see [TypeSafe models](https://docs.typesafe.ai/models). The bundled
Jev 1.13 price is $0.042 per million input tokens, with free output; receipts include its
classifier overhead.
`agentroute classifier-llm-enable` switches back to your configured LLM classifier.

### Optional local JEV cascade

If you run a loopback-compatible [local-JEV](https://github.com/amithgc/local-jev)
service, AgentRoute can use its typed System One classification as a fast first pass:

```sh
agentroute classifier-jev-enable \
  --endpoint http://127.0.0.1:8091/v1/systemone \
  --model nli-deberta-large \
  --timeout 3 \
  --acceptance-threshold 0.55
```

Manual prompt tags and policy safeguards always take precedence. JEV selections at or above the
acceptance threshold are used directly; lower-confidence selections fall through to the configured
LLM classifier (GPT Luna by default), then to deterministic heuristics if either local service is
unavailable. `agentroute classifier-llm-enable` restores the normal LLM-only classifier.

JEV uses three concrete yes/no checks—clearly safe FAST, requires SMART, and requires exceptional
MAX—rather than ranking four adjacent abstract labels. The raw signals and the derived tier are
audited so the threshold can be calibrated from real overrides. High-confidence deterministic FAST
rules bypass JEV entirely; this preserves exact status/retrieval/formatting routes where an NLI
model is less reliable than a purpose-built rule.

## Install

The recommended installer downloads the release for the current OS and CPU, verifies its SHA-256
checksum, and installs it under `~/.agentroute/`. It never replaces the official Codex binary.
`uv` and a working Codex login are the only prerequisites.

```sh
curl -fsSL https://raw.githubusercontent.com/atiti/agent-router/main/scripts/bootstrap.sh | sh
source ~/.zshrc  # use ~/.profile on non-zsh shells
agentroute doctor
codex
```

For a review-before-running flow, download `scripts/bootstrap.sh`, inspect it, and execute it with
`sh`. Every GitHub release includes per-platform checksums and GitHub build-provenance attestations.
Public macOS release jobs fail closed unless both binaries are Developer ID signed; the installer
also verifies the published checksum and executes the new runtime before committing an update.
Downloaded archives can also be independently checked with
`gh attestation verify ARCHIVE --repo atiti/agent-router`.

To update later:

```sh
agentroute update
```

### Build from source

Source builds require macOS or Linux, Git, Node/npm, `uv`, Rust/Cargo, a working Codex login, and
at least 6 GiB of free disk space.

```sh
git clone https://github.com/atiti/agent-router.git
cd agentroute
./scripts/install.sh
source ~/.zshrc
agentroute doctor
codex
```

Both installers place everything under `~/.agentroute/`, add `~/.agentroute/bin` to PATH, merge a
hook into `~/.codex/hooks.json` after making a backup, and expose:

- `codex`: patched Codex with native step model switching and Code Mode enabled
- `codex-code-mode-host`: a pinned official Codex package host from the same release lineage as the
  patched CLI, selected for wire-protocol compatibility instead of copying an arbitrary stock host
- `codex-stock`: the Codex binary that was active before installation
- `agentroute`: configuration, simulation, audit, and diagnostics CLI

It never replaces the original Codex binary. Set `AGENTROUTE_HOME` to choose another installation
root. `AGENTROUTE_CONFIG` and `AGENTROUTE_DATA_DIR` can override individual state paths.
During setup, AgentRoute asks the installed Codex app-server to calculate canonical hashes for the
two exact AgentRoute hook commands and records trust only for those entries. This makes the same
routing lifecycle work in the interactive TUI, Desktop, and headless `codex exec`; no global hook
trust bypass is enabled, and unrelated hooks retain their existing trust state.
The default local build uses Codex's stripped `dev-small` profile to limit disk use; set
`AGENTROUTE_BUILD_PROFILE=release` if you prefer an optimized build and have ample free space.
The installer pins the official Code Mode host package alongside the Codex source commit. Advanced
installations can provide a preverified executable with `AGENTROUTE_CODE_MODE_HOST`.

## Try it

```sh
agentroute test "Rename the account label"
agentroute test "Redesign authentication for a zero-downtime migration"
agentroute test "@deepseek @smart audit this concurrency design"
codex exec '@azure summarize the latest test result'
agentroute why
agentroute history
agentroute audit-report
agentroute stats --baseline gpt-6-astra
agentroute models
agentroute doctor
agentroute label 42 correct --notes "appropriate model for the completed task"
agentroute label 43 too-low --notes "needed Normal for reliable tool use"
```

Use `agentroute observe` to audit decisions without changing models and `agentroute enable` to
resume native switching.

`agentroute stats` uses Codex's cumulative per-turn transcript counters for input, cached input,
cache-write input, output, and reasoning-output tokens. It estimates routed answer cost, the cost
of running the same observed token counts on a fixed baseline model, classifier overhead, and net
savings. Reasoning tokens are already included in output tokens and are not charged twice. Prices
and aliases are editable under `pricing` in `~/.agentroute/config.yaml`; the bundled defaults were
checked on 2026-09-17 against the official OpenAI and DeepSeek model pages. DeepSeek's bundled Flash
rate uses its conservative peak price; actual off-peak charges are lower. Azure deployment prices
vary, so add their rates or aliases explicitly; unpriced models are named and excluded instead of
silently presented as free. This is an API-equivalent estimate, not a Codex subscription invoice,
and a different model may produce a different number of tokens. Grok rates were checked on
2026-11-01 against [xAI pricing](https://docs.x.ai/developers/pricing); see the
[Grok guide](docs/grok-bridge.md#usage-and-cost-estimates) for rates and estimate limitations.
Grok's subscription FAST model has no verified published rate and is reported as unpriced
unless you configure one; use a priced model for local cost ceilings.

GPT-6.1 Terra Standard API rates were checked on 2026-11-03 against the
[model documentation](https://developers.openai.com/api/docs/models/gpt-6.1-terra) and
[pricing table](https://developers.openai.com/api/docs/pricing): per million tokens, input is
$1, cached input $0.05, default 30-minute cache writes $1.25, and output $5. A request
with more than 272,000 input tokens uses twice the input/cache rates and 1.5 times the
output rate. `long_context_output_multiplier` supports this distinction; omitting it
preserves the existing shared input/output multiplier. These are Standard API equivalents;
subscription credits, other service tiers, regional prices and 12-hour cache writes differ.

New Stop-hook receipts retain deduplicated request token counters, including observed cache
writes, without prompt or tool content. `stats` and `analytics` price each request and reconcile
the sum against the turn total. The configured rate uses the turn's attributed model; this is
an estimate, not independent billing proof for every inference. Incomplete or mismatched request
receipts are excluded from both sides of savings comparisons and named in the output. Older
aggregate-only receipts can be priced when rates are flat or their total input remains below
the long-context threshold; a larger aggregate cannot establish the request price tier. Local
budget guards conservatively use the aggregate upper bound when request detail is unavailable.

For a local model mix and timeline, use:

```sh
agentroute analytics --days 30 --bucket day
# Longer rollup:
agentroute analytics --all --bucket month
# Private, scriptable output (contains no prompt text):
agentroute analytics --days 7 --json
```

`analytics` groups answer usage by backend and answer model, then repeats that breakdown over UTC
day/week/month buckets. It reports classifier success, timeout, error, and fallback counts, token
usage, average/p50/p95 latency, and estimated overhead separately. Every completed turn records its
first completion timestamp and duration,
including turns for which the provider supplies no token receipt. Reports include average, p50,
p95, and maximum duration by model, plus the longest completed turns; control the latter with
`--longest`. `--session` limits the report to a single local Codex session. Like `stats`, it uses
local audit metadata and observed token counters only; no prompts, tool arguments, or response text
are emitted.

Turn reconciliation separates completed turns with usage receipts from completed turns without
receipts, pending turns, failed/interrupted turns, and pending rows older than 24 hours
(`stale_unreconciled`). The Codex `Interrupt` hook records user-interrupted root turns directly;
the stop hook accounts for usage without changing that outcome. Historical classifier fallbacks
without an explicit failure receipt remain labeled as generic fallbacks; new attempts record
timeout or error type.

`agentroute models` displays the configured backend/tier matrix together with declared tool-calling,
reasoning, vision, context-window, and pricing capabilities. These facts live under `capabilities`
and `pricing` in `~/.agentroute/config.yaml`; unknown or unpriced custom deployments stay visibly
unknown instead of inheriting an optimistic capability claim. Candidate capability facts are also
included in each hashed selection receipt.

Run `agentroute doctor` after installation, upgrades, or provider changes. It performs local checks
of the routed binary and build revision, both Codex hooks, generated provider configuration, backend
credential presence, classifier catalog freshness, SQLite integrity, model capability/pricing
coverage, and the routed Desktop bundle when installed. It never prints credential values or makes
network requests; `--json` is available for automation.

Doctor also checks setup provenance. It reports how the package was installed (release,
editable, or VCS), package files edited after installation, runtime binaries that differ from
the install manifest, processes still running a replaced or private runtime, a shared server
whose settings no longer match, computer-use tools wired to re-signed copies, duplicate account
logins, and runtimes too old for portable cross-provider compaction. These rows warn but never
fail. To compare two machines, run `agentroute doctor --fingerprint > fingerprint.json` on one
machine and `agentroute doctor --compare fingerprint.json` on the other. The fingerprint is a
redacted snapshot: it has no keys, account IDs, emails, hostnames, or home paths. See
[docs/doctor.md](docs/doctor.md).

Codex runtimes before AgentRoute runtime v23 supplied the frozen session-start model to Stop hooks.
AgentRoute preserves that reported value for audit, attributes the receipt to the routed step model,
and labels the mismatch in analytics. Runtime v23 reports the routed step model directly. A zero-token
or zero-cost row means no token receipt was captured, not that the provider necessarily ran for free.

When a route is applied, Codex prints a highlighted line before the response, for example:

```text
◆ MODEL ROUTE · SMART → deepseek-flash · high reasoning · backend deepseek/agentroute-deepseek · scope subagent · source LLM/private · classifier confidence 84% · rule score 2.5 · implementation
```

DeepSeek documents `deepseek-flash` as the API model ID for the current DeepSeek-V4.1-Flash release.
AgentRoute uses it for every DeepSeek intelligence tier and varies reasoning effort by tier. The
status bar also reflects the active model and effort. Code Mode remains enabled by installing
the companion host already distributed with stock Codex. Set `AGENTROUTE_CODE_MODE_HOST` if your
Codex package keeps it in a non-standard location.

The pinned Codex build rejects automatic transitions to `gpt-6-astra` when its Node REPL safety
metadata differs from the model admitted at turn start. AgentRoute therefore reports and applies a
MAX→SMART safety fallback for automatic routes instead of claiming a rejected switch. An explicit
`@max` remains the operator escape hatch and may be rejected by Codex when that incompatibility is
present.

## Codex Desktop on macOS

AgentRoute can derive a separate routed copy from the official app already installed on the Mac:

```sh
agentroute desktop install
open -a /Applications/ChatGPT-Routed.app
```

The builder does not modify the original app. It embeds the AgentRoute Codex binary, its matching
Code Mode host, and a launcher that loads the owner-only backend credential file. It retains the
original bundle identifier for frontend compatibility, changes the visible name, disables automatic
updates, signs nested code inside the copied bundle, verifies the complete signature, and smoke-tests
the embedded app-server before publishing the destination. The official app is never uploaded,
packaged, or redistributed.
The installer reports the official app and routed runtime versions separately. A release-line
mismatch warns but does not block `agentroute desktop install` or `rebuild` by default; the rebuilt
app still checks that its bundled entrypoint launches the routed runtime and that the app-server
starts. These startup checks do not prove that every frontend or mobile-remote workflow is
compatible. Test the routed app after rebuilding. Pass `--strict-version-match` when a release-line
mismatch should stop the build. `agentroute desktop status` reports the source/runtime release-line
and exact version-string comparisons before changes are made.

After updating the official ChatGPT app or AgentRoute, rebuild with an automatic rollback copy:

```sh
agentroute desktop rebuild
agentroute desktop status
# If needed:
agentroute desktop rollback
```

The default `-` identity is an ad-hoc signature for local testing. To use an installed Apple signing
identity instead, pass `--signing-identity 'Developer ID Application: …'`. The copied app
cannot retain OpenAI-only application groups, push, or Keychain access groups under another identity,
so those restricted entitlements are deliberately omitted. Close the stock app before normal use of
the routed copy: both retain `com.openai.codex` and therefore share the normal Codex profile and
single-instance identity. App updates do not update the routed copy; rebuild it from the new stock app.

## Privacy and failure behavior

- Deterministic routing is local. The optional classifier makes inference requests only after
  `classifier-enable --allow-remote`; loopback endpoints do not require that flag. Non-loopback
  HTTP is accepted only for literal private/Tailscale IPs with `--allow-private-http`.
- Remote credentials can come from an environment variable or a mode-600 file. Provider catalog
  verification is cached in configuration; turns do not add a catalog request to the hot path.
  An unverified or stale remote catalog fails back to deterministic routing until
  `agentroute classifier-verify` refreshes it. The installed Codex launcher runs a no-op-fast
  `classifier-refresh` at session start and contacts the catalog only when the receipt is missing
  or stale.
- SQLite stores a SHA-256 prompt hash, not prompt text, by default.
- Continuation routing reads only a bounded tail of Codex's local transcript; task text is not
  copied into the AgentRoute audit database.
- Credential-shaped values trigger a visible warning and a SMART minimum route.
- Hook failures fail open so a router error does not block Codex.
- Existing Codex hooks are preserved during installation.
- A fail-open Stop hook records exact answer token counters against the matching session and turn.
- Config can cap the highest tier and set mandatory floors for risky work.

For deterministic routes, the displayed percentage is explicitly **rule confidence**, not a
statistically calibrated probability. For LLM-classified routes, it is the classifier's stated
confidence and remains uncalibrated until enough labeled local outcomes exist. The separate rule
score always remains visible. Audit rows include the classification source, classifier task type,
hashed classifier reason, proposed and final tiers, comparison tier, task-context usage, and
risk-floor application. Each row also contains a hashed selection receipt with the resolved-task
hash, candidate model/effort pairs, explicit exclusions, policy state, cached catalog receipt, and
provider-returned model metadata. LLM rows distinguish previous context sent from explicit task
inheritance, hash the exact request body, and record request latency plus numeric token-usage fields
returned by the provider. Prompt and classifier reason text remain excluded. Use `agentroute label`
to build a local calibration set. Approved agent requests are also recorded. Manual overrides
records a next-turn manual tier choice as a calibration signal without assuming the earlier route
was wrong. Label it explicitly as `correct`, `too-low`, `too-high`, `changed-task`, or `failed`.

The hybrid classifier chooses model tier and reasoning effort independently. FAST is protected by a
quality floor: authored communication, explanation, analysis, implementation, debugging, and
orchestration use at least NORMAL even if the classifier proposes FAST. Continuations retain the
previous task's model tier and strongest known reasoning effort. Explicit prefixes such as
`@normal @high` normally win, except that a model-specific minimum reasoning floor (currently
`xhigh` for GPT/Azure Luna) is enforced and recorded in the route receipt.

## Native Codex patch

The patch extends synchronous `UserPromptSubmit` hook output with optional `model`,
`modelProvider`, `reasoningEffort`, prompt-prefix stripping, and mixed-provider-state fields, then
applies them through Codex's existing
turn-settings machinery before the first step begins. Triggering subagent communications pass
through the same hook. A provider switch creates a fresh provider-specific client session so
websocket, authentication fallback, and sticky-routing state cannot leak across backends. Every
provider-owned history item is tagged with its producer provider. At a provider boundary, Codex
removes only opaque reasoning/compaction state produced by another provider; portable messages and
tool results remain, while reasoning produced by the active provider survives later tool-call
continuations and turns. Legacy untagged opaque state is removed on the first mixed-provider turn.
Routing and provider-state filtering also happen before automatic pre-turn compaction, because
compaction is itself a provider request and can otherwise fail before the ordinary turn begins.
Local compaction reuses that routed request session instead of silently constructing an unfiltered
default-provider session. When the turn crosses a provider boundary, Codex also skips the
previous-model compaction pass: that model belongs to the old backend and cannot safely be sent
through the newly selected provider.
This boundary is inferred from transcript provenance as well as hook audit state, so resumed and
forked sessions remain safe even when they have a new audit-session identifier.
The local compactor consumes the immutable routed step settings, including its model, reasoning,
service-tier, and telemetry selection; it never falls back to stale turn-start model metadata.
For function-compatible providers, automatic approval reviews retain the same read-only Guardian
authority but explicitly disable Code Mode so reviewer tools are serialized as ordinary functions.
Async hooks cannot change execution settings.

For a load-balanced Responses API backend, the proxy must also keep encrypted reasoning on the
deployment that created it. LiteLLM supports this with:

```yaml
router_settings:
  enable_pre_call_checks: true
  optional_pre_call_checks:
    - encrypted_content_affinity
```

AgentRoute deliberately leaves same-provider encrypted item identifiers intact so that affinity
can work. This preserves reasoning continuity without attempting to decrypt or copy provider-private
state across trust boundaries.

Remote compaction checkpoints from the active provider are preserved, including on Azure and
after resuming a thread. Routing uses the destination model's context window and compaction
limits; retained approval requirements do not overwrite those limits.

The source installer pins the AgentRoute Codex fork at
`2385f6b58e3d380f10d5f2d8d5d13d4c65ef1021`, based on `rust-v0.160.0`.
The routed CLI preserves upstream's real `0.160.0` version. AgentRoute `0.5.65` uses runtime v50
and includes goal routing. The scheduled compatibility check prepares a candidate stack; it never
publishes an unreviewed upgrade. AgentRoute is not affiliated with OpenAI.

Desktop supports both legacy `Contents/Resources/codex` and the new
`Contents/Resources/codex-cli/bin/codex` package entrypoint (including `CodexCLI.app`).
Run `agentroute desktop status` to inspect the exact entrypoints, source/destination
versions, embedded build, and whether Desktop matches the installed runtime. A CLI
update requires a separate Desktop rebuild. After rebuilding, the bundled CLI entrypoint must
report the same version as the routed runtime; the official app frontend can report a different
version. A release-line mismatch warns but does not block a rebuild by default. See [Desktop
setup](docs/desktop.md).

In the CLI, `agentroute why` and `agentroute history` show whether Codex applied a routed setting;
`agentroute analytics` summarizes applied, rejected, unavailable, and unverified turns. The
receipt comes from the CLI's post-hook settings result and Stop hook, so a route banner by itself
is not treated as proof that the requested model handled the turn. Older CLI turns without a
receipt remain unverified.

## Development

```sh
uv sync --all-extras
uv run pytest
uv run ruff check .
```

See [CONTRIBUTING.md](CONTRIBUTING.md), [SUPPORT.md](SUPPORT.md), and
[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md). Run `./scripts/uninstall.sh` for safe removal
instructions. Licensed under Apache-2.0.

## Usage and context profiling

Use `agentroute context profile on`, start a new routed Codex session, then run
`agentroute context profile report`. The report separates fresh input, cache reads/writes,
output, API-equivalent costs, and context sections. Native capture retains request text locally;
reports contain counts and sizes. See [usage profiling](docs/usage-profiling.md) for filtering,
coverage, subscription quota interpretation, and retention.

See [goal routing](docs/codex-fork.md#goal-routing-runtime-v48) for autonomous objective classification.


### Correlate chats for the same work item

With the shared server enabled, link each saved chat (after its first turn) to a canonical ticket
or PR URL. The same work ID can be attached to independent chats, including chats
prompted from both CLI and mobile. Links are native Codex attachments, scoped to
one Codex home, and inherited by Codex forks. They do not merge histories or
send context to another provider.

```sh
agentroute work link https://github.com/OWNER/REPO/issues/123 --thread THREAD_ID
agentroute work show https://github.com/OWNER/REPO/issues/123
agentroute sessions related --thread THREAD_ID
agentroute work new  # local work ID when there is no ticket yet
```

The CLI provides this lookup; the closed mobile app does not yet expose the work
links as a separate UI. Raw profiling is optional and bounded; inspect or clean
storage using `agentroute storage status` and `agentroute storage prune`.

## Waiting without spending turns

A goal that is blocked on CI, a deploy or another process otherwise continues turn after turn to
report the same state. `agentroute wait` parks the thread instead: it pauses the active goal,
checks the condition in a small background daemon, and wakes the thread with one turn on the
event or its deadline.

```sh
agentroute wait pr atiti/agent-router 179 --note "merge when green, then tag the release"
agentroute wait timer 20m
agentroute wait event import-finished          # a script later runs: agentroute wait fire import-finished
agentroute wake --name "Ivan work packet" --message "nightly sync finished"   # from cron or an app
```

See [event-driven waits](docs/event-waits.md) for every condition, outside triggers and limits.

## Live dashboard

`agentroute dashboard` serves a local page showing every agent's state (working, waiting,
blocked, needs you, done), its current tool call, goal, tokens and context use, with pending
waits, work packets, a map of what agents touch and token use by model. From Focus you can
open the packet’s exact session in Herdr and send a reply. Outcomes without a bound session
get a dedicated review conversation. See
[live dashboard](docs/dashboard.md).

## Routine approvals

`agentroute approvals install` adds allow rules for routine read-only commands so they stop
costing an approval review each time; mutations stay reviewed. `agentroute approvals explain
"<command>"` shows why a given line would still be reviewed. See
[routine approvals](docs/routine-approvals.md).

## Herdr session cockpit

Install [Herdr TUI](https://herdr.dev/tui/), then run `agentroute herdr install`
to select it for `ar` and `focus`. Run `ar` to start/reuse the shared Codex owner
and attach to the persistent `agentroute` Herdr session. `ar start --background`
starts it without attaching. Existing Zellij sessions keep running.

- `ar list --namespace markster` lists shared chats without resuming them.
- `ar open <chat-id-or-title>` opens/resumes a chat or focuses its existing Herdr view.
- `ar new --dir /path/to/repo --name "Task"` creates a shared chat and opens a tab.
- `ar focus <chat>` focuses an existing view without starting a client.
- `ar group set markster /path/to/repo` uses the existing project namespace rules.

Each namespace has a Herdr workspace and each chat a tab. The launcher identifies
the wrapped Codex process to Herdr, which detects working, idle, and blocked from
the pane. Existing views adopt the new behavior the next time they are opened. Shared writer guards remain in effect when a chat is
already open elsewhere. Close a view before moving that chat from Zellij.
Detach from Herdr with Ctrl+B then Q; the server and terminal processes persist.
After a reboot, run `ar r` to restore the chats and attach to Herdr.
It starts the shared owner and Herdr, then reopens recorded Codex threads in their
original panes. Omit `--attach` to restore from a script. The command leaves existing
clients and occupied panes alone and reports missing panes. The restore records are
local to the Herdr session and Codex home.
If an individual pane fails to restore, `ar r` reports the error and still
attaches to the Herdr session. `ar restore` without `--attach` exits nonzero
on a pane error so scripts can detect a partial restore.

AgentRoute records threads opened with `ar new`, `ar open`, bare `codex`, or
`codex resume <thread-id>` in a Herdr pane. Unnamed new chats start with the title
`New chat` so Codex saves their history before the client attaches. Other direct
launches and in-client
thread changes use the Herdr Codex integration's session report. An older live
chat can be enrolled with `ar bridge` and its exact thread ID, pane ID and PID.
The same command restores recorded Herdr Core views in their original panes.
A stopped Core member resumes only if Core confirms a restart and its saved
ownership can be verified. The command reports members that need reconciliation.
It also reports shared or Core panes that have been moved or are occupied.
To return the shortcuts to Zellij, run `agentroute zellij install`.

### Local packet supervisor and visible workers

Install [herdr-core](https://herdr.dev/core) (`hc`) alongside Herdr TUI. Their servers
are separate: AgentRoute bridges core terminals into named TUI panes. Codex is the
agent; AgentRoute supplies routing and durable packet/session bindings. Supervisor
and worker are roles, carried as labels rather than agent brands.

```sh
ar team init delivery --namespace markster --packet my-packet --item my-outcome
ar team run delivery lead --role supervisor --dir /path/to/worktree --prompt-file /tmp/lead.md
ar team run delivery reviewer --parent lead --dir /path/to/worktree --prompt-file /tmp/review.md
ar team layout delivery                    # watch them together in one tab
ar team focus delivery reviewer
ar team status delivery --role worker --state working
ar team send delivery reviewer --message-id followup-1 --text 'Check the error path too.'
ar team messages delivery
ar team attach delivery reviewer           # deliberate interaction; Ctrl+\ detaches
ar team resume delivery lead               # reuse live terminal, or resume saved chat
```

The canonical `~/workspace` tracker must already contain the explicitly selected
namespace, packet and item. Claim the outcome before starting a team. The generated
resume brief is included in each member's first task. The packet coordinator retains
claim/checkpoint/completion authority; workers return evidence for it to reconcile.
This local prototype does not automatically claim new outcomes or mark packets done.
A supervisor can split authorized work by writing bounded worker prompts and using
`team run` with its own member name as `--parent`. Workers do not delegate further by
default. Each member registers its native Codex thread ID from inside its first turn.

Members are interactive routed Codex sessions with `--no-daemon`; they inherit their
own core identity and can report to one another. The team ledger and its isolated
core state directory are added to each member's writable roots for coordination.
Workers outlive their parent so supervisor exit does not discard their terminals.
Use `team resume` explicitly after a process exits: it resumes the registered chat
without resubmitting its original task. Team state is private local metadata under
AgentRoute's shared-server state directory; core session names are short to fit Unix
socket limits. Preserve these directories when moving or recovering the installation.

`team view` opens or reuses an interactive TUI pane. It forwards keyboard input,
output and pane size through a private PTY. Focus the worker pane to type directly.
Ctrl+\ closes only that attachment. `team attach` also connects from another shell;
closing or detaching a viewer keeps the agent running.

For a specific worker route, add `--route '@claude @smart'` to `team run` or
`team dispatch`; exact models can use `--route '@grok @model:grok-4.7'`. The route is
saved with the launch identity and cannot be changed by repeating a member. Omit it to
let AgentRoute choose dynamically. Availability and policy checks still apply.

`team layout` arranges existing
views into one tab; `team focus` selects an individual view. Herdr shows the Codex
identity, member name and live working/idle/blocked status. Filter core directly with
`HC_SESSION=<team-core-session> hc ls --label namespace=markster --label role=worker`,
or use `team status` for role/status filters and the exact bound session IDs.

Launches and messages save intent before calling core. Repeating the same member
reconciles its unique attempt, and repeating a successfully submitted message ID
returns its receipt. A timeout is recorded as unknown and is never automatically
resent. Inspect `team messages`, `team status`, the target screen and core's terminal
list before resolving an uncertain operation. A submitted receipt proves terminal
submission, not acknowledgment or successful work. Reports remain evidence to review;
idle/done is never packet completion.

Remote machines are a separate rollout: this adapter launches local agents only.
Core supports custom `--via` transports, but inventory-managed hosts must use the
approved `marksterctl`/`privateinfractl` execution path and require a verified
byte-transparent connection. Remote coordinator writeback and remote acceptance
have not been implemented by this local prototype.

### Automatic Herdr packet workers

Bind a team with `ar team init TEAM --namespace markster --packet PACKET --item ITEM`.
Anchor worker views beside an existing supervisor with
`ar team anchor TEAM --pane PANE_ID`, then run
`ar team dispatch TEAM --dir ~/workspace --max-workers 3 --allow-item ITEM --watch` in a dedicated
terminal. The supervisor reviews the packet and selects items, repeating `--allow-item` for each.
Workers and supervisor ask Attila before any client communication and prepare it for review. Without `--watch`, dispatch runs once. The cap counts every active claim
in that packet, including existing sessions. Only ready `session` outcomes with
completed dependencies are eligible. The canonical tracker enforces namespace
capacity, coordinator ownership and resource conflicts. Each worker receives its
own claim identity and fresh brief and must satisfy ordinary delivery gates.

Launch intent and canonical operations precede process creation. Uncertain claims
or launches remain recorded and are never automatically replayed. Inspect the
canonical claim and `hc` attempt label before recovery. Status alone does not
complete a claim. `ar team status TEAM --role worker --state idle` filters views;
`ar team attach TEAM MEMBER` opens deliberate interaction.

For an existing shared Codex terminal, `agentroute herdr bridge --thread UUID
--pane PANE_ID --pid CODEX_PID --session SESSION` reports live shared-server status
while that exact foreground Codex process remains present. It also records this
pane for `ar restore`. The terminal launcher follows explicit session identity reports from the Herdr Codex integration.
A launcher status outage never prevents Codex from starting.

Herdr pane identity is passed to shared Codex threads through per-thread shell
environment overrides when a client launches from Herdr. Restart the client to
apply updated launcher settings; the shared owner does not need restarting.
New team workers remove inherited `NO_COLOR` so Codex can detect terminal colors.
Existing worker processes retain their startup environment until resumed.

### Worker recovery and supervision

`team resume TEAM MEMBER` retains the worker's packet claim, item and saved
conversation. It never replays the initial task or automatically retries an
uncertain launch. Terminal-specific view and health state are reset for the new
attempt; earlier attempts remain in local history.

Messages carry an envelope ID. The addressed recipient runs
`agentroute herdr team ack TEAM MESSAGE_ID` from its own Codex session to record
receipt. The transport remains `submitted`; `acknowledgment` is separate and does
not approve an action or certify task completion. Repeated acknowledgments are
idempotent. Older messages without envelope timestamps do not acquire retroactive
receipt deadlines.

Start persistent supervision with `agentroute herdr team monitor-start TEAM`.
A per-team lock prevents concurrent monitors. It writes its PID, log path, last
inspection and alerts into team metadata, visible with `team status`. The monitor
checks every 30 seconds and alerts the supervisor about blocked/exited workers,
idle workers awaiting follow-up, unacknowledged messages after five minutes, and
output/checkpoint inactivity after fifteen minutes. Output activity does not hide
an overdue canonical checkpoint. These deadlines are configurable with
`team monitor TEAM --watch --notify --ack-after 300 --stale-after 900`.
A one-shot `team monitor TEAM` reports without sending notifications. Repeated
alerts have a cooldown; unknown delivery is retained without automatic resend.
The monitor observes and requests inspection; it never approves, restarts, or
reassigns work. Its inspection timestamp must itself be checked if it stops.
When the supervisor requires interactive input, inspections continue and status
shows a notification hold until it becomes available. Herdr's explicit
`agent_blocked` refusal is recorded as `rejected`; a timeout remains `unknown`.
The detached monitor survives its invoking shell; start it again after reboot.

A completed turn leaves the worker and pane open. For genuine completion, the
canonical packet must be `done`, unassigned, have evidence for every criterion,
resolve all seven delivery gates, and contain no pending/unknown operations.
The monitor then tells the supervisor to arrange a safe worker exit. After the
worker exits, `team cleanup TEAM MEMBER` previews eligibility;
`team cleanup TEAM MEMBER --apply` archives the member and closes only its
verified owned viewer pane. A pane repurposed by the user is preserved for manual
reconciliation. Conversation history, packet binding, core terminal history and
message receipts remain available. Cleanup never kills a working or idle worker
and never treats the terminal's `done` badge as packet completion.

### Subscription-backed LLM classifier

Select the model and configured subscription backend used for ambiguous requests:

```bash
agentroute classifier-subscription-enable --backend gpt --model gpt-6-luna --timeout 20
agentroute classifier-status
```

When JEV is primary, this changes its LLM fallback while retaining JEV. Otherwise
it enables the selected LLM classifier. `--reasoning-effort low` is the default;
`--chatgpt-profile NAME` selects a GPT subscription profile. Other configured
subscription backends can be selected with `--backend` and their model ID.
The backend must be enabled and explicitly listed in
`routing.provider_selection.subscription_backends`; that list describes the
operator's actual credential setup. A bridge using API credentials remains
metered even if its name is listed there. The classifier uses the Codex
subscription transport with routing isolated from its own classification call.
Use `classifier-enable` to return to an OpenAI-compatible API or local endpoint.

### Shared maintenance

On macOS, run `agentroute maintenance install` to schedule checks at login and
every minute. `agentroute maintenance status` shows the latest tick.
`agentroute maintenance run` previews recovery and owner-bound reviews.

Maintenance starts the wait daemon when saved waits need attention. It recovers
a team monitor when there is one verified live enrolled supervisor team and
no existing monitor for its packet. Enrolled supervisors receive due handoffs
through the native inbox. Ordinary due conversations are reported for review
until the runtime has an idle-only admission path. The report distinguishes
delivered approvals, outstanding decisions, unassigned work and unresolved
effects. It can suggest a specialist role for a review.

For dashboard decisions, run
`agentroute maintenance receipt NAMESPACE PACKET ITEM DECISION_ID` to verify the
delivered decision against the current step, revision and recipient.
