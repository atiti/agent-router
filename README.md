# AgentRoute

[![Latest release](https://img.shields.io/github/v/release/atiti/agent-router)](https://github.com/atiti/agent-router/releases/latest)&nbsp;[![License](https://img.shields.io/github/license/atiti/agent-router)](LICENSE)
[![CI on main](https://github.com/atiti/agent-router/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/atiti/agent-router/actions/workflows/ci.yml)&nbsp;[![OpenSSF workflow on main](https://img.shields.io/github/actions/workflow/status/atiti/agent-router/scorecard.yml?branch=main&label=OpenSSF%20workflow)](https://github.com/atiti/agent-router/actions/workflows/scorecard.yml)

**Switch models without restarting Codex.** Use a fast model for a button rename, ask a
different provider to trace a double charge, then test the fix in the same thread.
AgentRoute chooses a model and reasoning effort for each turn. You can override either
with a prompt tag.

[**agentroute.tech**](https://agentroute.tech/) · [Playground](https://agentroute.tech/#playground) · [Install](#install) · [Demo](examples/presets/README.md#run-the-demo) · [Tags](#prompt-tags) · [YOLO](#yolo-tier) · [Models](#execution-backends) · [Guides](#find-your-next-step)

[![Five example tiers in order. Fast uses Terra, Normal uses DeepSeek Flash, Smart uses Grok, Max uses Claude Opus and opt-in YOLO uses Astra at ultra effort.](assets/routing-tiers.svg)](docs/routing.md#recreate-the-checkout-example)

The bars show the **routing tier**. Automatic routing can choose Fast through Max.
[YOLO](#yolo-tier) requires explicit opt-in. The [example configuration](docs/routing.md#recreate-the-checkout-example)
above maps each tier to a model for that task. Two tiers can share a model.

[**Run the terminal demo**](examples/presets/README.md#run-the-demo) to compare the
Developer and Business presets locally. No provider login or config changes required.

For real work, start with your Codex login. AgentRoute runs locally with a patched build
of open-source Codex. The provider you select receives the prompt and relevant context,
which can include earlier code and tool output.

- **Working on one bug?** [Try two routes](#try-it) and [check which one Codex applied](#check-your-usage).
- **Hitting usage limits?** [Inspect limits and configure fallbacks](#manage-provider-limits).
- **Running several agents?** [Watch their progress or wake a thread when CI finishes](#manage-running-sessions).

## Install

**Alpha · macOS and Linux · ARM64 and x64.** You need [uv](https://docs.astral.sh/uv/getting-started/installation/)
and a working Codex login. Download and review the installer in your terminal.

```sh
curl -fsSL https://raw.githubusercontent.com/atiti/agent-router/main/scripts/bootstrap.sh -o agentroute-install.sh
less agentroute-install.sh
```

The installer checks the [release](https://github.com/atiti/agent-router/releases/latest)
archive’s SHA-256 checksum, installs under `~/.agentroute/`, configures Codex hooks and puts
the routed `codex` first on your PATH. If it finds an existing Codex binary, it keeps a link
to it as `codex-stock`.

```sh
sh agentroute-install.sh
```

<a name="installation-details"></a><a name="build-from-source"></a>
Run the `source` command printed by the installer. Then check the version and setup.

```sh
agentroute version
agentroute doctor
```

See [installation, updates and source builds](docs/install.md) for what changed and how
to undo it. These guides follow the source tree. If you have v0.5.96, check the
[command names for that release](docs/providers.md#command-names-in-v0596).

## Try it

### Preview two decisions

Run these in a shell. With the default settings, both previews run locally and make no model calls.

```sh
agentroute test "Rename the Pay button to Pay now."
agentroute test "Debug the race condition behind duplicate payments."
```

With a fresh install, the rename gets **Fast → GPT-6 Luna**. The concurrency bug gets
**Smart → GPT-6.2 Sol**. A team that maps Fast to **GPT-6.1 Terra** will see Terra instead.
Check your mappings with `agentroute models`. A preview can call an enabled classifier,
but it never runs the coding task.

### Work in one Codex thread

Open `codex` in a project you trust. Send these prompts **one at a time in Codex**.
These are real requests against your provider account.

```text
@fast Rename the Pay button to Pay now.
@smart Trace the checkout retry path. Why could a customer be charged twice?
@max Design a fix that handles timeouts and concurrent retries.
@auto Summarize the plan.
```

With [Claude configured](docs/claude-bridge.md), try `@claude Review the plan for edge cases.`
in the same conversation. Use `@auto` on the next prompt to clear the provider preference.

### Run a one-off review

To start a separate, noninteractive task from a project directory, run the following in a
shell. This sends a real request and does not continue the interactive conversation.

```sh
codex exec '@gpt @smart Review the checkout retry path for duplicate charges.'
```

## Prompt tags

Combine tags at the start of your prompt. AgentRoute removes them before the task
reaches the answer model. Run `agentroute help` for the tags available on your machine.

| What you want | Start the prompt with |
| --- | --- |
| Choose a standard tier | `@fast`, `@normal`, `@smart` or `@max` |
| Request the opt-in fifth tier | [`@yolo`](#yolo-tier) |
| Pick a configured provider | `@gpt`, `@azure`, `@claude`, `@grok` or `@deepseek` |
| Choose a configured family or exact model | `@gpt @terra` or `@gpt @model:gpt-6.2-astra` |
| Set reasoning effort | `@claude @sonnet @medium` or `@gpt @smart @high` |
| Return to automatic routing | `@auto` |

`@max` selects a tier. `@ultra` requests reasoning effort. Some models enforce a
minimum, such as `xhigh` for Luna answers on GPT and Azure. Provider choices can
carry over to follow-ups. See [all supported tags](docs/routing.md#change-models-in-the-same-thread)
and [what carries over](docs/routing.md#what-carries-over).

### YOLO tier

Use `@yolo` when you want an explicit high-effort pass, for example to look for a
failure that survived ordinary review. **YOLO changes the model and reasoning
settings only.** Sandbox restrictions, tool approvals, budgets and account limits
still apply. Automatic routing never starts YOLO on its own.

**New installs block `@yolo`.** The default policy caps requests at `max`.
After you opt in, GPT’s bundled mapping uses GPT-6.2 Astra for both tiers,
with `xhigh` effort for MAX and `ultra` for YOLO. The [checkout example](docs/routing.md#recreate-the-checkout-example)
uses a custom GPT-6.3 Astra mapping for YOLO.

Grok’s two presets are identical. Claude defaults to Fable 5.2 for YOLO.
DeepSeek has no bundled YOLO route.
[Check provider mappings and limits](docs/yolo-tier.md#model-and-effort-choices).

**To opt in**, change `max_tier` in the existing `policy` section of
`~/.agentroute/config.yaml`. Keep the rest of your policy intact.

```yaml
policy:
  max_tier: yolo
```

Preview the route in your terminal before using it.

```sh
agentroute doctor
agentroute test "@gpt @yolo Review the retry plan for a double charge."
```

Read the `yolo` row in `doctor`. It should say `admitted` and list a ready target.
A passing check can also mean YOLO is disabled. If the preview shows `YOLO_BLOCKED`,
the turn will stop even if the first line names a model.

For a real request, type `@gpt @yolo Review the retry plan for a double charge.`
in Codex. This pins GPT and can incur charges. If the pinned route is unavailable,
the turn stops. Follow-ups can stay in YOLO. Use `@auto continue` to exit or
`@max continue` to select MAX. Restore the previous policy value (normally `max`)
to disable YOLO again.

## How one turn is routed

<a name="adaptive-provider-selection"></a><a name="optional-llm-classifier"></a><a name="routing-quality-and-autonomy-options"></a><a name="daybreak-blue-for-security-work"></a>
<a name="hosted-typesafe-jev-as-primary-classifier"></a><a name="optional-local-jev-cascade"></a><a name="subscription-backed-llm-classifier"></a>
1. **Read the task.** Local rules use the prompt and recent context. An
   [optional classifier](docs/routing.md#add-an-optional-classifier) can help
   choose a tier. It can use a different model from the one that answers.
2. **Choose a provider.** A provider tag pins your choice. Otherwise the default
   setup uses your tier mappings. [Adaptive selection](docs/routing.md#try-adaptive-provider-selection)
   can weigh eligible providers, account limits and the cost of switching.
3. **Apply the settings.** Codex checks the proposed route before the turn starts.
   [The route receipt](docs/runtime.md#check-what-ran) shows what it accepted.

To record proposed routes without applying model overrides, run `agentroute observe`.
This changes your settings for subsequent turns. Run `agentroute enable` to resume
switching. Real Codex prompts still use your account in either mode.

## Execution backends

<a name="local-and-custom-openai-compatible-backends"></a><a name="claude-models-through-the-local-bridge"></a><a name="grok-subscription"></a><a name="gemini--parked"></a>
Each provider maps Fast, Normal, Smart and Max to models your account can use.
[Compare the bundled mappings](docs/routing.md#provider-models) with `agentroute models`
before trying these examples.

| Provider | Example models | Try in Codex |
| --- | --- | --- |
| [GPT](docs/providers.md) | GPT-6 Luna, 6.1 Terra, 6.2 Sol, 6.2 or 6.3 Astra | `@gpt @smart Trace the retry path.` |
| [Azure OpenAI](docs/providers.md#azure-openai) | Your own deployments of Terra, Sol or Astra | `@azure @normal Explain the timeout.` |
| [Claude](docs/claude-bridge.md) | Haiku 5.5, Sonnet 5.6, Opus 5.6, Fable 5.2 | `@claude @smart Review the patch.` |
| [Grok](docs/grok-bridge.md) | Grok 4.7, 4.7 Build Fast, 4.6 | `@grok @smart Find a missing test.` |
| [DeepSeek](docs/providers.md#deepseek) | DeepSeek Flash, V4 Pro | `@deepseek @fast Group the failures.` |

[Try a checkout example with Terra, Opus, Grok and DeepSeek](docs/routing.md#recreate-the-checkout-example).
You can also connect a [local Responses endpoint](docs/providers.md#local-models-and-private-gateways).
The [Gemini bridge](docs/gemini-bridge.md) is experimental.

## Check your usage

| Question | Run in a terminal |
| --- | --- |
| What did the router choose most recently across all chats? | `agentroute why` |
| Which decision belongs to my turn? | `agentroute history` |
| Why did it pick that model? | `agentroute why --decision-id 43`, replacing `43` with your ID |
| How did my model mix affect estimated cost? | `agentroute analytics --days 30` |

Check whether Codex applied the route and how many turns have token receipts.
The [cost comparison](docs/usage.md#read-the-cost-comparison) reprices the same
tokens against a fixed model. Use your provider’s invoice for actual charges.

### Manage provider limits

Run `agentroute capacity status --no-probe` to inspect saved limits without a live
quota request. Capacity management is off by default. If you want GPT work to move
to Azure when a subscription runs low, first [connect your Azure deployment](docs/providers.md#azure-openai)
and [check the entire fallback chain](docs/usage.md#set-a-quota-policy-and-a-fallback).
The bundled chain continues from Azure to DeepSeek if it is enabled and ready.
A fallback can send conversation history to another provider and incur API charges.

## Manage running sessions

- **Find a blocked agent.** Run `agentroute dashboard` to open the local dashboard.
  [Focus](docs/dashboard.md) shows which sessions need your input. Stop the server with Ctrl+C.
- **Wait for CI.** In a [shared session](docs/sessions.md#share-a-thread-with-your-phone),
  use `agentroute wait pr OWNER/REPO 123` with your repository and PR number.
  The thread can resume when checks settle without spending turns polling.
  [Inspect or cancel the wait](docs/event-waits.md#inspect-and-cancel).
- **Pick up a thread on your phone.** [Pair the shared server](docs/sessions.md#share-a-thread-with-your-phone)
  to follow the same conversation. For several projects in a terminal, choose
  [Zellij](docs/sessions.md#zellij) or [Herdr](docs/sessions.md#herdr).

## Codex Desktop on macOS

Quit the official app, then run `agentroute desktop open` to use the routed engine
without modifying the app. The [Desktop guide](docs/desktop.md) covers verification
and the optional locally signed copy.

## Privacy and failure behavior

<a name="provider-owned-checkpoints"></a><a name="native-codex-patch"></a>
The default audit log stores prompt hashes. Codex retains its own transcripts. Optional
remote classification and raw request profiling change what gets sent or stored. A requested
route can be blocked, and a hook failure can leave Codex on its own settings. Check the
[route receipt and data boundaries](docs/runtime.md) before using sensitive code.

## Find your next step

The Responses gateway and session bridge require a [source build](docs/install.md#build-from-source)
newer than v0.5.96.

| I want to… | Read |
| --- | --- |
| <a name="usage-and-cost-estimates"></a>Check costs with `agentroute analytics --days 30` | [Compare estimated API costs](docs/usage.md#read-the-cost-comparison) |
| <a name="capacity-management-and-subscription-failover"></a><a name="failing-over-after-a-provider-error"></a><a name="multiple-chatgpt-subscriptions-one-codex-home"></a>Handle a limit | [Quota and failover](docs/usage.md#set-a-quota-policy-and-a-fallback) · [Multiple accounts](docs/usage.md#use-more-than-one-chatgpt-account) |
| <a name="usage-and-context-profiling"></a><a name="correlate-chats-for-the-same-work-item"></a>Find what used the context window | [Profiling](docs/usage-profiling.md) · [Related chats](docs/usage.md#find-related-chats) · [Context tips](docs/efficiency-and-context.md) · [Memory](docs/memory-operations.md) |
| <a name="cli-and-mobile-on-the-same-session"></a><a name="zellij-session-cockpit"></a><a name="herdr-session-cockpit"></a>Work across sessions | [Mobile, Zellij and Herdr](docs/sessions.md) · [Browser profiles](docs/browser-profiles.md) |
| <a name="local-packet-supervisor-and-visible-workers"></a><a name="automatic-herdr-packet-workers"></a><a name="worker-recovery-and-supervision"></a><a name="live-dashboard"></a>Track running work | [Dashboard](docs/dashboard.md) · [Worker supervision](docs/sessions.md#supervise-local-workers) · [Progress review](docs/progress-review.md) |
| <a name="waiting-without-spending-turns"></a><a name="routine-approvals"></a>Manage long tasks | [Wait for an event](docs/event-waits.md) · [Routine approvals](docs/routine-approvals.md) |
| Connect a different client | [Responses gateway](docs/gateway.md) · [MCP session bridge](docs/session-bridge.md) |
| <a name="shared-maintenance"></a>Fix my installation | [Diagnostics](docs/doctor.md) · [Maintenance](docs/sessions.md#schedule-maintenance-on-macos) · [Support](SUPPORT.md) |

## Development

```sh
uv sync --locked --all-extras
uv run --locked pytest
uv run --locked ruff check .
```

[Contributing](CONTRIBUTING.md) · [Native Codex changes](docs/codex-fork.md) · [Changelog](CHANGELOG.md) · [Security](SECURITY.md) · [Code of conduct](CODE_OF_CONDUCT.md) · [Apache 2.0](LICENSE)

AgentRoute is an independent project unaffiliated with OpenAI.
