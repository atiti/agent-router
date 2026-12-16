# AgentRoute

[![CI](https://github.com/atiti/agent-router/actions/workflows/ci.yml/badge.svg)](https://github.com/atiti/agent-router/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/atiti/agent-router)](https://github.com/atiti/agent-router/releases/latest)
[![License](https://img.shields.io/github/license/atiti/agent-router)](LICENSE)
[![OpenSSF Scorecard](https://api.securityscorecards.dev/projects/github.com/atiti/agent-router/badge)](https://securityscorecards.dev/viewer/?uri=github.com/atiti/agent-router)

**Switch models without restarting Codex.** Fix a button label with GPT-6.1 Terra, trace a
double charge with Claude Opus 5.5, then have Grok 4.7 and DeepSeek Flash check the edge
cases. Each turn can use a different model and reasoning effort in the same working directory
and conversation. Let AgentRoute choose or override it with a tag.

[**agentroute.tech**](https://agentroute.tech/) · [Try the playground](https://agentroute.tech/#playground) · [Install](#install) · [Models](#execution-backends) · [Guides](#find-your-next-step)

[![Example routes for a checkout fix using GPT-6.1 Terra, Claude Opus 5.5, Grok 4.7 and DeepSeek Flash](assets/terminal-demo.svg)](https://agentroute.tech/#playground)

These [four simulated routes](docs/routing.md#recreate-the-checkout-example) use a custom
configuration. Start with your existing Codex login and add providers as you need them.
AgentRoute runs locally with a patched build of open-source Codex. Each provider you use
receives the prompt and relevant context, including code and tool output from earlier turns.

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
Run the `source` command the installer prints, then `agentroute doctor`.
See [installation, updates and source builds](docs/install.md) for what changed and how to undo it.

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
in the same conversation. Back in the terminal, run `agentroute why` to see the last decision
and whether Codex applied it. Use `agentroute history` to compare turns.

## Check your usage

Run `agentroute analytics --days 30` to see which models handled your work.
Check how many turns have token receipts before comparing costs. The
[usage guide](docs/usage.md#read-the-cost-comparison) explains how to
interpret estimates and account for missing prices.

## Prompt tags

Start a prompt with a tag to override routing. Run `agentroute help` for the tags your
installation supports. AgentRoute removes the leading tags before sending the task.

| What you want | Start the prompt with |
| --- | --- |
| Choose a tier | `@fast`, `@normal`, `@smart` or `@max` |
| Pick a configured provider | `@gpt`, `@claude`, `@grok`, `@azure` or `@deepseek` |
| Specify a model and effort | `@gpt @terra @medium` or `@claude @sonnet @medium`, if configured |
| Return to automatic routing | `@auto` |

### YOLO tier

`@yolo` requests the strongest eligible model at its highest supported effort. It is
blocked by default. Review [provider limits and how to opt in](docs/yolo-tier.md) before
setting `max_tier: yolo` in your routing policy.

## How one turn is routed

<a name="adaptive-provider-selection"></a><a name="optional-llm-classifier"></a><a name="routing-quality-and-autonomy-options"></a><a name="daybreak-blue-for-security-work"></a>
<a name="hosted-typesafe-jev-as-primary-classifier"></a><a name="optional-local-jev-cascade"></a><a name="subscription-backed-llm-classifier"></a>
The router reads your tags, task and recent context before Codex starts a turn. Local rules
pick a tier and effort within your policy. The classifier and the model that answers can be
different. [See how to read a route](docs/routing.md),
[choose among providers](docs/routing.md#try-adaptive-provider-selection) or
[enable a classifier](docs/routing.md#add-an-optional-classifier).

## Execution backends

<a name="local-and-custom-openai-compatible-backends"></a><a name="claude-models-through-the-local-bridge"></a><a name="grok-subscription"></a><a name="gemini--parked"></a>
Each provider maps Fast, Normal, Smart and Max to models your account can use.
[Compare the bundled mappings](docs/routing.md#provider-models) with `agentroute models`
before trying these examples.

| Provider | Example models | Try in Codex |
| --- | --- | --- |
| [GPT](docs/providers.md) | GPT-6 Luna, 6.1 Terra, 6.2 Sol, 6.2 or 6.3 Astra | `@gpt @smart Trace the retry path.` |
| [Azure OpenAI](docs/providers.md#azure-openai) | Your own deployments of Terra, Sol or Astra | `@azure @normal Explain the timeout.` |
| [Claude](docs/claude-bridge.md) | Haiku 5.5, Sonnet 5.5, Opus 5.5, Fable 5.2 | `@claude @smart Review the patch.` |
| [Grok](docs/grok-bridge.md) | Grok 4.7, 4.7 Build Fast, 4.6 | `@grok @smart Find a missing test.` |
| [DeepSeek](docs/providers.md#deepseek) | DeepSeek Flash, V4 Pro | `@deepseek @fast Group the failures.` |

You can also connect a [local Responses endpoint](docs/providers.md#local-models-and-private-gateways).
The [Gemini bridge](docs/gemini-bridge.md) is experimental.

## Codex Desktop on macOS

Quit the official app, then run `agentroute desktop open` to use the routed engine without
modifying the app. The [Desktop guide](docs/desktop.md) covers verification and the optional
locally signed copy. For command-line work, use `codex` or `codex exec` directly.

## Privacy and failure behavior

<a name="provider-owned-checkpoints"></a><a name="native-codex-patch"></a>
The default audit log stores prompt hashes. Codex retains its own transcripts. Optional
remote classification and raw request profiling change what gets sent or stored. A requested
route can be blocked, and a hook failure can leave Codex on its own settings. Check the
[route receipt and data boundaries](docs/runtime.md) before using sensitive code.

## Find your next step

These guides follow the source tree. If your commands differ, check `agentroute --help`
and the [v0.5.96 command names](docs/providers.md#command-names-in-v0596).

| I want to… | Read |
| --- | --- |
| <a name="usage-and-cost-estimates"></a>Check costs with `agentroute analytics --days 30` | [Compare estimated API costs](docs/usage.md#read-the-cost-comparison) |
| <a name="capacity-management-and-subscription-failover"></a><a name="failing-over-after-a-provider-error"></a><a name="multiple-chatgpt-subscriptions-one-codex-home"></a>Handle a limit | [Quota and failover](docs/usage.md#set-a-quota-policy-and-a-fallback) · [Multiple accounts](docs/usage.md#use-more-than-one-chatgpt-account) |
| <a name="usage-and-context-profiling"></a><a name="correlate-chats-for-the-same-work-item"></a>Find what used the context window | [Profiling](docs/usage-profiling.md) · [Related chats](docs/usage.md#find-related-chats) · [Context tips](docs/efficiency-and-context.md) · [Memory](docs/memory-operations.md) |
| <a name="cli-and-mobile-on-the-same-session"></a><a name="zellij-session-cockpit"></a><a name="herdr-session-cockpit"></a>Work across sessions | [Mobile, Zellij and Herdr](docs/sessions.md) · [Session bridge](docs/session-bridge.md) · [Browser profiles](docs/browser-profiles.md) |
| <a name="local-packet-supervisor-and-visible-workers"></a><a name="automatic-herdr-packet-workers"></a><a name="worker-recovery-and-supervision"></a><a name="live-dashboard"></a>Track running work | [Dashboard](docs/dashboard.md) · [Worker supervision](docs/sessions.md#supervise-local-workers) · [Progress review](docs/progress-review.md) |
| <a name="waiting-without-spending-turns"></a><a name="routine-approvals"></a>Manage long tasks | [Wait for an event](docs/event-waits.md) · [Routine approvals](docs/routine-approvals.md) |
| Connect a different client | [Responses gateway](docs/gateway.md) |
| <a name="shared-maintenance"></a>Fix my installation | [Diagnostics](docs/doctor.md) · [Maintenance](docs/sessions.md#schedule-maintenance-on-macos) · [Support](SUPPORT.md) |

## Development

```sh
uv sync --locked --all-extras
uv run --locked pytest
uv run --locked ruff check .
```

[Contributing](CONTRIBUTING.md) · [Native Codex changes](docs/codex-fork.md) · [Changelog](CHANGELOG.md) · [Security](SECURITY.md) · [Code of conduct](CODE_OF_CONDUCT.md) · [Apache 2.0](LICENSE)

AgentRoute is an independent project unaffiliated with OpenAI.
