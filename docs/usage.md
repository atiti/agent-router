# Usage, costs and account limits

After a few turns in routed Codex, start with the question you need to answer.

| Question | Run in your terminal |
| --- | --- |
| Why did the last turn use this model? | `agentroute why` |
| What would the same tokens have cost on a fixed model? | `agentroute stats --baseline gpt-6-astra` |
| Which models handled the most work in the last 30 days? | `agentroute analytics --days 30 --bucket day` |
| Which account or budget is limiting the next turn? | `agentroute capacity status` |
| What keeps filling the context window? | [Capture a request profile](usage-profiling.md) |

The first three read local audit data. Capacity status can contact providers.
Use `agentroute capacity status --no-probe` to skip live quota reads.
Missing readings can leave some accounts or windows out of that view.

## Check a routing decision

The route banner in Codex shows the tier, model, effort and backend. For a surprising
choice, find its decision ID in `history`, then replace `43` below with that ID.

```sh
agentroute history
agentroute why --decision-id 43
```

For example, a **MAX → SMART safety fallback** can appear when Codex has already
admitted a different tier and an automatic GPT upgrade would conflict with Node
REPL safety metadata. An explicit `@max` requests MAX directly. Codex can still
reject an incompatible switch.

To record feedback, pick one of `correct`, `too-low`, `too-high`, `changed-task`,
`failed` or `overridden`. Keep private details out of the notes.

```sh
agentroute label 43 too-low --notes "Needed a stronger model for tool use"
agentroute audit-report
```

To see proposed routes while keeping your current model, run `agentroute observe`.
Run `agentroute enable` when you want AgentRoute to switch models again.

## Read the cost comparison

`stats` looks at the last 500 decisions by default. Change the sample size with
`--limit`. For a time range, use `analytics` instead.

```sh
agentroute analytics --days 7 --bucket day --longest 5
agentroute analytics --all --bucket month
agentroute analytics --days 30 --session SESSION_ID --json
```

Replace `SESSION_ID` with the local Codex session ID. Buckets use UTC and accept
`day`, `week` or `month`. The report groups turns by backend and answer model.
It separates completed-turn durations and the longest turns from classifier
latency, failures, timeouts and fallback counts. Treat exports as private. Even
counts-only reports can identify sessions.

Read the report in this order.

1. **Check coverage.** A completed turn can lack a token receipt. The reconciliation
   counts distinguish those turns from failed, interrupted, superseded and pending
   turns. Pending records at least 24 hours old are marked `stale_unreconciled`.
   A missing receipt tells you nothing about what the provider charged.
2. **Check the priced subtotal.** AgentRoute prices fresh input, cache reads,
   cache writes and output using the model attributed to the turn. Reasoning
   tokens already count toward output. Check for unpriced models and incomplete
   request data before treating the subtotal as representative.
3. **Compare like for like.** For turns that can be priced both ways, estimated
   net savings equal the fixed-model estimate minus routed answer cost minus
   recorded classifier cost for those same turns. The classifier total for all
   attempts can be larger. A negative result means routing cost more in this comparison.

In a fictional example, if the same turns cost an estimated $10 on the baseline, $6 on the
selected models and $0.20 to classify, the estimated difference is $3.80.
The calculation reuses the observed token counts. Another model could use a
different number of tokens or require more turns. Use provider invoices for
actual charges and provider quota readings for subscription limits.

### Fix missing or misleading prices

Run `agentroute models` to check model names, tool support, reasoning, vision,
context windows and pricing coverage. Edit `pricing.models` and `pricing.aliases`
in `~/.agentroute/config.yaml`. Use an alias only when the rates really match.
Check Azure deployment rates, service tiers and cache durations in particular.
The bundled comparison baseline `gpt-6-astra` and the GPT MAX target
`gpt-6.2-astra` are different model IDs. A routable model can lack a bundled
price. See also [Grok pricing coverage](grok-bridge.md#usage-and-cost-estimates).

The Stop hook records per-request counters and reconciles them against the
turn total. Inconsistent receipts are excluded from comparisons. Older records
with only a turn total can still be priced when the rate is flat or the total
stays below the long-context threshold. Above it, the same total might represent
several small requests or one expensive request. The bundled Terra example in
[the pricing configuration](../src/agentroute/config.py) uses a separate
`long_context_output_multiplier` for output. When omitted, output inherits
`long_context_multiplier`.

For historical data from runtimes before v23, the Stop hook could report the
session's starting model. AgentRoute preserves that value for audit and uses the
routed step model for attribution. Analytics flags the mismatch.

## Set a quota policy and a fallback

Capacity management starts off. Viewing status leaves that setting unchanged.
The report separates GPT and Claude profiles, shows backend budgets and fallback
chains, and displays reset times in local time. GPT quota checks use OpenAI even
if another backend is selected. Grok subscription checks can refresh the
billing snapshot after 60 seconds. See [Claude usage limits](claude-bridge.md#subscription-usage-limits)
and [Grok monitoring](grok-bridge.md#subscription-capacity-monitoring).

**Check the full chain before enabling automatic fallback.** The bundled
settings link GPT → Azure → DeepSeek → GPT. Each backend is tried at most
once per turn. If Azure is unavailable or over budget, an enabled, ready
DeepSeek backend can receive the prompt, conversation and tool history.
Only allow destinations you trust with that data. API charges may apply.

```sh
agentroute provider-selection
agentroute capacity status --no-probe
```

### Use Azure as the only fallback for GPT

This example covers ordinary, unpinned GPT turns with `static` provider
selection and capacity management initially off. [Adaptive selection](routing.md#try-adaptive-provider-selection)
and [YOLO](yolo-tier.md#selection-and-account-behavior) can use other candidates.

[Configure and test Azure](providers.md#azure-openai). Back up your active
configuration before changing budgets or routes. The command with just
`azure` clears Azure’s next destination. The next command sets GPT’s first
fallback to Azure.

```sh
agentroute capacity budget azure --daily 20 --monthly 300
agentroute capacity fallback azure
agentroute capacity fallback gpt azure
agentroute capacity status --no-probe
```

In the **Fallback** column, check that GPT lists only `azure` and Azure
shows `—`. If another provider appears, stop and check the backend settings
and `capacity.default_fallback_backend`. A global fallback can still apply
after you clear a backend’s own destination.

Once the chain is correct, enable capacity management. This affects all
backends and resets the thresholds to the defaults below unless you supply
your own values.

```sh
agentroute capacity enable
agentroute capacity status --no-probe
```

- **Subscription thresholds.** The defaults warn at 85% used and treat a
  subscription as exhausted at 95% used or when the provider reports a limit.
  `capacity enable` accepts `--warn-percent`, `--switch-percent` and
  `--recovery-margin-percent` to customize these values.
- **API budgets.** The example uses $20 per UTC day and $300 per UTC month.
  AgentRoute checks locally recorded answer costs at turn boundaries. A turn
  can overshoot the limit. Missing receipts, unpriced models and work on other
  machines can leave spending out of the calculation. For priced models with
  incomplete request detail, the guard can use a conservative upper bound.
  Keep provider-side spending controls in place.

To undo this example, restore the configuration you backed up and check
`agentroute capacity status --no-probe` again. Running `agentroute capacity disable`
alone turns off enforcement across all backends but keeps the new routes,
budgets and thresholds.

### If a turn is blocked

A **CAPACITY WARNING** lets the turn continue. **CAPACITY FALLBACK** identifies
the replacement backend. **CAPACITY BLOCKED** means the route could not proceed.
If you explicitly choose `@gpt` or keep it pinned for the session, AgentRoute
keeps that turn on GPT or blocks it. Another signed-in ChatGPT account may
still qualify. An exhausted Claude window alone should not block an explicit
GPT turn.

To release a pin, type `@auto continue` **in Codex**. With fixed routing, set a
fallback chain first. Adaptive routing can also consider other eligible providers.
To choose a destination directly, use a configured tag such as `@azure continue`.
AgentRoute does not replay a request already in flight. On an allowed switch,
portable history stays available and provider-bound encrypted state is removed.
An opaque or unverifiable compaction checkpoint can prevent a switch.

After a failed or interrupted turn, the Claude and Grok bridges can help an
automatic retry avoid the failed backend. The local file
`~/.agentroute/state/provider-failures.json` stores the backend, timestamp, HTTP
status and optional error code. Naming a provider explicitly requests it again,
subject to capacity checks. Grok can enter cooldown after HTTP 402, HTTP 429 or
a quota or credit error.

## Use more than one ChatGPT account

The normal Codex login is `default`. With the standard Codex home, its file-backed
credentials live in `~/.codex/auth.json`. Named accounts use
`~/.codex/accounts/NAME/auth.json`. Chats, history, settings, hooks, MCP servers
and skills stay in one Codex home. Use separate homes if you need separate
work histories.

```sh
agentroute account list
agentroute account add work
agentroute account login work
agentroute account use work
```

Choose an unused name in place of `work`. The selected account is preferred for
new threads. Existing threads normally stay with their account. Use
`agentroute account use default` to restore the original preference.
`agentroute account remove work` removes the configuration and leaves stored
credentials on disk.

If the work account supports Sol but lacks Astra, override only its MAX target.
Use a model listed in that account's own catalog.

```sh
agentroute account model work max gpt-6.2-sol --reasoning-effort high
```

To restore the shared tier mapping, run `agentroute account model work max --clear`.
An explicit model request still requires access to that exact model.

### When accounts can switch

With capacity management and automatic profile selection enabled, the
`UserPromptSubmit` hook checks the account at turn boundaries. Confirmed
exhaustion can move the next turn to a compatible signed-in account. Missing
quota data alone cannot trigger that move. If a live check is inconclusive,
AgentRoute keeps the current account.

A new destination needs a native model catalog no more than a day old. AgentRoute
can try to refresh it in an isolated temporary home, with a five-minute cooldown
per account. The current account can continue with `model access unverified`.
Known lack of access can force another account or block the turn.

The preferred account (`capacity.active_profile`) can recover when it has
verified model access, healthy quota and usage at or below the switch threshold
minus the recovery margin. The default 20-point margin means usage must fall
from 95% to 75% or less. Look for `preferred account recovered` in the account banner.

### Migrate a file-backed login

As an alternative to adding and signing in, use an **unused** destination name.
Migration copies the old home's `auth.json` and can overwrite an existing slot.

```sh
agentroute account migrate legacy-work ~/.codex-work --select
```

The source stays intact. Leave its configuration, chats and hooks there. For a
Keychain-only login, use `account add` and `account login` instead.

### Claude accounts

On v0.5.96, inspect Claude subscriptions with `agentroute bridge profile status`.
On `main`, use `agentroute account list --provider claude`.
See [multiple Claude subscriptions](claude-bridge.md#multiple-claude-subscriptions)
for setup and account selection.

## Find related chats

With the [shared server](sessions.md) running, link each saved thread after
its first turn to the same canonical HTTPS issue or pull request URL. Substitute
your URL and thread ID below. Leave off query strings and fragments.

```sh
agentroute work link https://github.com/OWNER/REPO/issues/123 --thread THREAD_ID
agentroute work show https://github.com/OWNER/REPO/issues/123
agentroute sessions related --thread THREAD_ID
```

Without a ticket, run `agentroute work new` once and use its `local:` ID in
place of the URL. The attachment belongs to one Codex home and is inherited by
forked chats. The CLI can find related threads across clients without merging
histories or sending their contents to a provider.

## Check a machine after an upgrade

Run `agentroute doctor` for local checks of the runtime, hooks, provider setup,
catalog freshness, audit database and pricing coverage. Use `--json` for scripts.
For two machines, save a redacted snapshot on one with
`agentroute doctor --fingerprint > fingerprint.json`, then compare it on the
other with `agentroute doctor --compare fingerprint.json`. See [Doctor](doctor.md)
for the fields included, provenance warnings and suggested fixes.

[Back to the README](../README.md)
