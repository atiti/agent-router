# Choose and check a route

A **tier** describes how demanding the task is. A **backend** supplies the model
for that tier. **Reasoning effort** tells that model how hard to think. You can
change any of these in a routed Codex thread. Start with the [quickstart](../README.md)
if you haven't installed AgentRoute yet.

## Terra or Luna?

`@fast` requests the Fast tier. The mapping for your current provider and
account determines what answers. A fresh GPT setup maps Fast and Normal to
Luna. A working configuration can put both on **GPT-6.1 Terra** and vary the
effort. An optional classifier can also run on Terra and choose a different
model to answer. Compare `agentroute models` with the **answer model** in
`agentroute analytics --days 30`. See [how to read your own usage](usage.md#read-the-cost-comparison).

This guide uses the command names on the development branch. On v0.5.96,
use `agentroute classifier-status` for `agentroute classifier status`.
[See command names for that release](providers.md#command-names-in-v0596).

## Why did two tasks both use Luna?

Run these in a terminal to see what your configuration would choose.

```sh
agentroute models
agentroute classifier status
agentroute test "Rename the Pay button to Pay now."
agentroute test "Debug the race condition behind duplicate payments."
agentroute test "@max Design a fix that handles timeouts and concurrent retries."
```

`test` simulates a single turn without running the answer model or writing an
audit row. It **can call your classifier** if you enabled one. With the bundled
settings, those examples select FAST, SMART and MAX respectively.

| Tier | Default GPT model | Default effort | Example use |
| --- | --- | --- | --- |
| FAST | `gpt-6-luna` | `xhigh` | Change a button label |
| NORMAL | `gpt-6-luna` | `xhigh` | Add validation to a form |
| SMART | `gpt-6.2-sol` | `high` | Trace a duplicate payment |
| MAX | `gpt-6.2-astra` | `xhigh` | Design a retry strategy across services |

FAST and NORMAL deliberately share a target. Both the backend and the account
can have their own tier mappings. Upgrading preserves existing choices. After
adding models, start or resume Codex with a refreshed model catalog.

For a **real turn**, look up the ID in `agentroute history`, then run
`agentroute why --decision-id 123` with that ID. Check the application state
as well as the proposed route. Codex still has to accept the model, and a
simulation has no access to the full history of your active thread.

## Provider models

These are the bundled tier assignments for a new GPT setup, a newly
registered Claude or Grok bridge and the built-in DeepSeek backend.
Your account must have access to the selected model.
Your own deployments and saved mappings can differ.

| Backend | Fast | Normal | Smart | Max |
| --- | --- | --- | --- | --- |
| GPT | 6 Luna | 6 Luna | 6.2 Sol | 6.2 Astra |
| [Claude](claude-bridge.md) | Haiku 5.5 | Sonnet 5.6 | Opus 5.6 | Fable 5.2 |
| [Grok subscription](grok-bridge.md) | 4.7 Build Fast | 4.6 | 4.7 | 4.7 |
| [Grok API](grok-bridge.md#public-xai-api-key) | 4.7 | 4.7 | 4.7 | 4.7 |
| [DeepSeek](providers.md#deepseek) | Flash | Flash | Flash | Flash |

**Azure** uses your own deployment names. The same model can be
available through GPT and Azure with different limits, pricing and effort
settings. [Set the four Azure deployments](providers.md#azure-openai) for
your resource. A backend listed by `agentroute models` may be disabled.

### Recreate the checkout example

Follow a checkout bug from a button rename to a race condition. Each prompt
pins a provider and a tier, so you can see exactly which mapping applies.
You need [four configured providers](providers.md) with access to the models
below. Grok and DeepSeek use their bundled mappings.

Back up your active configuration. Merge these entries into the existing
`backends` section of `~/.agentroute/config.yaml`, keeping the other tiers,
provider settings and credentials. Check for GPT account overrides too.

```yaml
backends:
  gpt:
    tiers:
      fast:   {model: gpt-6.1-terra, reasoning_effort: medium}
      normal: {model: gpt-6.1-terra, reasoning_effort: xhigh}
      yolo:   {model: gpt-6.3-astra, reasoning_effort: ultra}
  claude:
    tiers:
      max: {model: claude-opus-5-5, reasoning_effort: high}
```

**YOLO is optional.** By default, GPT's YOLO preset reuses the Astra model
from GPT MAX (`gpt-6.2-astra` on a fresh install) at `ultra`. The custom
entry above selects `gpt-6.3-astra` for YOLO alone. To allow the fifth route,
[opt in separately](../README.md#yolo-tier) by setting `max_tier: yolo`
under the existing top-level `policy` key. With the default cap of `max`,
the fifth request is blocked. You can still try the first four.

Run `agentroute backend sync` (`agentroute backend-sync` on v0.5.96),
restart the routed session and check the mappings with `agentroute models`.
Preview the routes in a terminal.

```sh
agentroute test "@gpt @fast Rename the Pay button."
agentroute test "@deepseek @normal Group failed tests."
agentroute test "@grok @smart Trace a double charge."
agentroute test "@claude @max Design safe retries."
agentroute test "@gpt @yolo Find a race the fix missed."
```

| Tier | Provider | Expected model | Configured effort |
| --- | --- | --- | --- |
| FAST | GPT | `gpt-6.1-terra` | `medium` |
| NORMAL | DeepSeek | `deepseek-flash` | `medium` |
| SMART | Grok | `grok-4.7` | `high` |
| MAX | Claude | `claude-opus-5-5` | `high` |
| YOLO | GPT | `gpt-6.3-astra` | `ultra` |

Each preview simulates one decision. If it differs, check the selected
account, tier mapping and provider readiness. Use `agentroute doctor` to
check YOLO admission. To undo the example, restore the previous mappings
and policy cap, then sync again.

## Change models in the same thread

Run `agentroute help` to see your enabled backends. Then type prompts like
these **inside routed Codex**. The Claude example needs a configured
[Claude bridge](claude-bridge.md).

```text
@gpt @smart Review the fix.
@claude @sonnet Look for a retry path the tests missed.
@gpt @model:gpt-6.2-astra Check the migration plan.
@auto Add the missing test.
```

Each selected provider receives the task and the context Codex sends with it.
Only switch to a provider you trust with that code. A switch applies to the
next request. Check the result of a failed operation before asking for a retry.

Put tags together at the start of the prompt. AgentRoute strips recognized tags
before sending the task. Use at most one tag from each row.

| Choose | Tags |
| --- | --- |
| Tier or automatic routing | `@fast` `@normal` `@smart` `@max` `@yolo` `@auto` |
| Backend or account | `@gpt`, `@azure`, `@claude`, `@claude:work`, `@grok`, `@deepseek` or another enabled `@name` |
| Family or exact ID | `@terra` `@sol` `@luna` `@astra` `@haiku` `@sonnet` `@opus` or `@model:EXACT_ID` |
| Effort | `@none` `@minimal` `@low` `@medium` `@high` `@xhigh` `@ultra` `@persistent` |

- **Tier.** `@max` requests a tier. `@ultra` requests effort. A manual tier
  skips automatic risk floors and switching delays. The policy cap still
  applies. [YOLO](yolo-tier.md) requires explicit admission and never changes
  tool permissions.
- **Model.** A family tag first looks at the selected source's tier mappings.
  Without `@yolo`, a unique ordinary tier match takes precedence over a
  version used only for YOLO. When multiple matches remain, specify the
  exact ID. An ambiguous or undeclared
  model stops the turn. Extra models go in `backends.<name>.models` or, for a
  GPT profile, `capacity.profiles.<name>.models`. Use the exact ID as the key,
  set `model` to that same ID and supply the verified `context_window` and
  `reasoning_effort`. The provider must grant access separately.
- **Effort.** Provider support varies. Luna answers on GPT and Azure have an
  `xhigh` minimum, even with `@low`. Classifier effort is independent. Check
  [YOLO effort support](yolo-tier.md#model-and-effort-choices) before using
  `@persistent`.
- **Claude account.** To create the example profile, run
  `agentroute account add work --provider claude` and then
  `agentroute account login work --provider claude`. Put `@claude:work` first.
  This selects the account for Claude requests in that conversation. Start a
  new conversation to switch Claude profiles.

### What carries over?

A provider tag pins the backend for later turns. An ordinary continuation can
keep the explicit model and effort. After an interruption, a correction inherits
the interrupted route, with any new tags changing their respective settings.
Use `@auto` to clear the route preference and interrupted-turn state. Omit
explicit model tags when using `@auto`.

An invalid model selector stops the request. The audit records the rejected
attempt, and the previous route keeps its provider preference and any pending
completion. Correct the selector before resubmitting.

To keep the tier and any explicit effort for replies on a pinned provider,
set `keep_explicit_tier: true` under `routing` in your configuration. The
default is off. For example, after `@azure @smart compare two palettes`,
replying `blue` keeps SMART on Azure, even while the turn is running.
A new tier replaces it. Use `@auto` to release the preference before a new task.

This applies to ordinary user replies on the same provider after an applied
turn or during that turn. A provider tag alone does not select a tier. A
retained tier follows the same policy as a manual tier, including the policy
cap and budget checks. Its audit reason is `TIER_AFFINITY`. Workers, goals,
wakes, interrupted turns, direct model requests and YOLO keep their own rules.

Short replies such as `ok do it` use the preceding task or its prior tier. An
agent can also end a response with two visible lines requesting a new tier.

```text
MODEL_REQUEST: SMART
MODEL_REQUEST_REASON: The duplicate charge spans the worker and the checkout service.
```

Reply `proceed` on the next turn to approve it, or use `@smart` with your own
instruction. The current source also recognizes `approve model upgrade`.
Use `proceed` on v0.5.96. The audit records the requested tier and a hash of
the reason.

### When Codex owns a checkpoint

If the transcript is missing or a compaction checkpoint is opaque, Codex
validates ownership. Leave the session on the original account and provider.
If supported, compact to plaintext there before trying to switch again.
AgentRoute cannot repair a foreign checkpoint by changing the model.

In v0.5.96 the hook leaves native settings alone even for explicit tags in
this situation. In the current source, an explicit provider, model, effort or
tier request stops with an explanation. Ordinary untagged turns still defer
to Codex.

### Keep your chosen provider for delegated work

Set `keep_explicit_provider: true` under `routing`. The default is off. After you
type a provider tag such as `@azure`, a child without its own choice stays on
that provider, including under adaptive selection. This applies while the agent
that spawns it is on the same provider.

A child with its own provider, backend or model keeps that choice. Limits still
apply: if the chosen provider is unavailable or over budget, the child is
stopped and AgentRoute does not substitute another. `@auto` or a new provider tag
on the parent ends the old binding for later child turns. Automatic provider
selections never bind children. Enable the setting before typing the tag. The
audit reason is `PROVIDER_AFFINITY`.

To keep a bound worker's current model and reasoning settings, also enable
`routing.keep_worker_settings` (off by default). The worker must start on the
typed provider with a model mapped to an ordinary tier. The hook proposes that
tier and leaves the native effort alone when the final model and tier still
match. The audit records `WORKER_SETTINGS`. Risk floors, tier caps, model
minimums and budgets still apply.

Follow-ups can omit the spawn metadata. AgentRoute checks that worker's
completed decisions and the intervening parent choices. It can recover from an
automatic move to another provider when the worker still reports the original
model and provider and each automatic move points to a parent turn in the same
unbroken preference. Resets, explicit child choices or uncertain receipts
prevent that recovery. The ordinary provider rules still apply.

### Send a subtask to a different provider

A child gets a separate routing decision before its first model call. It
normally inherits the parent's provider. Adaptive selection can treat that
provider as a preference. To pin one child, give the spawn request a qualified
model from an enabled backend. For example, with DeepSeek configured, use
these fields in the spawn request.

```json
{
  "task_name": "checkout_tests",
  "message": "Review the retry tests for gaps.",
  "model": "agentroute-deepseek/deepseek-flash"
}
```

The pin stays with that child. The parent and siblings keep their routes.
An unavailable qualified destination blocks the child request. For opaque
delegations the hook can use `task_name` as a routing hint, so keep secrets
out of it. Follow-ups use the child's own history. `SubagentStop` and the
child transcript supply completion and usage data.

## Try adaptive provider selection

The default `static` mode uses `routing.backend_by_tier`. To compare providers
before changing execution, inspect your current list and try `shadow` mode.

```sh
agentroute provider-selection
agentroute provider-selection shadow
```

Run a few unpinned turns, then inspect them with `agentroute history` and
`agentroute why --decision-id 123`. Shadow mode records a recommendation
without sending your prompt to each candidate or changing the answer provider.

When ready, use `agentroute provider-selection adaptive`. Changes take effect
on the next turn. To restrict selection, repeat `--candidate` for each
configured backend you want to allow. This **replaces** the candidate list.

```sh
agentroute provider-selection adaptive --candidate gpt --candidate deepseek
```

Use `agentroute provider-selection static` to return to tier mappings. That
command keeps the saved candidate list. Explicit provider pins still take
precedence. [YOLO uses its own ordering](yolo-tier.md#selection-and-account-behavior)
in every mode.

### Why was a provider skipped?

1. Check the candidate exclusions in `agentroute why`. A missing login or
   bridge, unavailable quota, budget limit, tool incompatibility, risk floor or
   small context window can rule out a route. Switching with measured context
   also requires a known window. Codex checks the final request size. Adaptive
   routing stops if no admitted route qualifies.
2. Check `billing_class` and `selection_pool`. Eligible subscriptions get
   priority by default (`gpt` and `grok`). Match `subscription_backends` to
   your actual accounts. A Claude bridge using an API key still incurs charges
   even if you list it here. Set `prefer_subscriptions: false` for score-only
   ranking. Enable `capacity.enabled` separately for quota and budget controls.
3. Review `routing.provider_selection.task_preferences`, usage and switching
   costs. Unknown usage gets a penalty. A price estimate uses 4,000 input and
   1,000 output tokens for comparison. Actual charges depend on the request
   and account. Tune `usage_weight`, `unknown_capacity_penalty`, `cost_weight`
   and `switch_penalty` under `routing.provider_selection`.

Switching providers can force a long thread to be read again without the old
cache. The switch penalty scales by `1 + input_tokens / switch_context_scale_tokens`
(default scale 50,000, zero keeps it flat). Separately, once the previous input
reaches 40,000 tokens, an automatic downgrade normally needs two consecutive
lower proposals. Look for `TASK_STICKINESS`. Adjust `hold_context_tokens` and
`downgrade_confirmations` under `routing.switching`. [Compare the Developer and
Business presets](../examples/presets/README.md) to see how quickly the same
thread can move from debugging to a routine status check.

## Add an optional classifier

AgentRoute starts with local rules. A classifier is a separate model call
that helps choose a tier. You can use GPT, Claude or another answer provider
without it. A remote classifier may receive the task and bounded context even
when a different model answers. Review `agentroute classifier status` before
using sensitive prompts.

### Use a local endpoint

If you already serve an OpenAI-compatible model on loopback, substitute its
ID and port below. The example uses a dedicated key variable so a previously
exported cloud key stays out of the local request.

```sh
agentroute classifier enable \
  --endpoint http://127.0.0.1:11434/v1/chat/completions \
  --model qwen3:4b --api-key-env AGENTROUTE_LOCAL_CLASSIFIER_KEY
agentroute classifier status
```

### Use an API or a subscription

For an HTTPS API, set `CLASSIFIER_URL` to the full chat completions URL and
`CLASSIFIER_MODEL` to a model available to your account. Supply the key through
`AGENTROUTE_CLASSIFIER_API_KEY` or add `--api-key-file` with the path to a
private file (mode `600`). The environment variable takes precedence.

```sh
agentroute classifier enable --allow-remote \
  --endpoint "$CLASSIFIER_URL" --model "$CLASSIFIER_MODEL" \
  --timeout 5 --reasoning-effort low
agentroute classifier verify
```

`verify` checks the API catalog. For an independent CA bundle, set
`routing.classifier.tls_ca_file` to a readable PEM file. Private or Tailscale
IP addresses over plain HTTP also require `--allow-private-http`. Public HTTP
is rejected.

For a subscription, select an enabled backend listed in
`routing.provider_selection.subscription_backends`. This command permits
remote classification. Add `--chatgpt-profile NAME` to select a GPT account.

```sh
agentroute classifier use subscription --backend gpt --model gpt-6-luna --timeout 20
agentroute classifier status
```

With a subscription classifier, `agentroute classifier verify` sends a **real
test request**. The subscription classifier defaults to `low` effort.

To skip subscription classification when its backend differs from the one
you pinned, set `routing.classifier.respect_provider_pin: true` (default
`false`). For example, with a GPT subscription classifier, `@azure` and
later tasks pinned to Azure use local scoring instead. The same rule applies
to a worker bound to a provider by an explicit request or by
`keep_explicit_provider`. Use `@auto` to clear the pin.

The audit reason `SUBSCRIPTION_CLASSIFIER_SKIPPED` records a skipped
subscription call, including a skipped fallback after low-confidence JEV.
JEV itself, direct API classifiers and subscription calls on the pinned
backend are unchanged. This checks backend names only. Profiles on the
same backend can still use different accounts.

### Use JEV first

For a running [local JEV service](https://github.com/amithgc/local-jev), use
the first command below. For hosted [TypeSafe System One](https://docs.typesafe.ai/api),
use the second instead with `TYPESAFE_API_KEY` or `--api-key-file`. Hosted
setup checks the catalog before saving.

```sh
agentroute classifier use jev --endpoint http://127.0.0.1:8091/v1/systemone \
  --model nli-deberta-large --timeout 3 --acceptance-threshold 0.55
```

```sh
agentroute classifier use jev --endpoint https://api.typesafe.ai/v1/systemone \
  --model jev-latest --allow-remote --timeout 5 --acceptance-threshold 0.55
```

JEV checks whether FAST is safe, SMART is needed or MAX is warranted.
High-confidence FAST rules can bypass JEV. Below the acceptance threshold,
JEV can consult the configured LLM. **Local JEV can still use a remote
fallback.** Set `routing.classifier.jev_shadow.llm_fallback_enabled: false`
to prevent this. Selecting a subscription re-enables that fallback. Service
errors fall back to local rules.

### Check or undo the change

- `agentroute classifier use llm` selects the configured LLM after JEV.
  `classifier enable` configures the OpenAI-compatible transport and
  `classifier use subscription` selects the subscription transport. Changing
  transport alone can leave JEV primary.
- In hybrid mode the LLM normally runs below `0.80` rule confidence. Manual
  tier and model selections skip classification. Credential detection also
  bypasses classification for recognized sensitive tasks.
- Under `routing.classifier`, set `include_previous_assistant: false` or
  `max_context_chars: 0` to omit extra prior and objective text. JEV has
  separate settings under `jev_shadow` and omits previous assistant context
  by default. The task being classified can itself come from an earlier
  response when you send a short confirmation.
- `agentroute classifier refresh` refreshes a stale catalog.
  `agentroute classifier disable` turns off the primary classifier. Check
  `agentroute classifier status` for any separately enabled shadow service.
- `agentroute classifier shadow report` compares recent JEV shadow results with
  the live classifier. `agentroute classifier shadow disable` stops those extra
  requests and retains the audit observations. This is separate from
  [provider selection in shadow mode](#try-adaptive-provider-selection).
  See [v0.5.96 equivalents](providers.md#command-names-in-v0596).

## Tune routing from real decisions

```sh
agentroute audit-report --limit 500
agentroute audit-sample --count 20 --days 7
```

Use IDs from your sample to record feedback, for example
`agentroute label 123 too-high --notes "A status lookup only needed FAST"`.
Other labels are `correct`, `too-low`, `failed`, `changed-task` and `overridden`.
Review outcomes before treating a manual change as evidence of a bad route.
To include prompt summaries, `audit.store_task_summary: true` stores up to
160 characters of each first line locally. This is off by default.

These options are independent and off by default. Merge only the settings
you want into the existing `routing` section of `~/.agentroute/config.yaml`.

```yaml
routing:
  uncertainty_bump:
    enabled: true
    below_confidence: 0.70
    task_types: [implementation, debugging, security, architecture]
    max_tier: smart
  learned_floors:
    enabled: true
    window_days: 30
    min_samples: 20
    min_bump_rate: 0.25
    max_tier: smart
  agent_requests:
    auto_approve: true
    max_tier: smart
    max_per_session: 3
```

- `UNCERTAINTY_BUMP` raises a low-confidence classification one tier.
- `LEARNED_FLOOR` uses local history of corrections to a stronger tier for
  the same task type.
- `AGENT_ESCALATION` can apply visible model requests on unattended goal
  continuations. Auto-approval cannot reach YOLO.

For a ChatGPT profile with Daybreak Blue access, the separate
`routing.security_daybreak_enabled: true` setting allows automatic GPT
security tasks on supported Sol or Luna targets to request
`gpt-daybreak-blue-latest`. This requires a recent profile catalog listing.
Manual tier or model choices and credential-exposure flags skip the switch.
Check the actual model in the turn receipt.
