# Running Claude models through the bridge

The local bridge translates Codex Responses requests into Anthropic Messages and streams the
answer back to Codex. Anthropic receives your prompt and context. Codex retains the sandbox,
approvals and tool authority.

On **v0.5.96**, use `agentroute bridge` wherever this guide says `agentroute claude`.
See [command names by version](providers.md#command-names-in-v0596) for backend and account commands.

## Choosing a credential

Choose a credential **before** installing. A plain `install` selects the Claude Code
subscription even if you have an API key in your shell.

### Anthropic Console API key

For per-token billing, make `ANTHROPIC_API_KEY` available privately to the **background
service** through your service manager. An export in an interactive shell alone may leave
launchd or the systemd user service without the key. The generated bridge backend has no
`api_key_env` setting and cannot use `backend import-credential claude` for this.

```sh
agentroute claude install --credential api-key
agentroute claude status
```

Pass `--credential api-key` again when reinstalling, updating mappings or changing ports.
If you only want to test API access from your shell, make the key available to that shell
and run `agentroute claude check --credential api-key`. This sends a billable test prompt
directly to Anthropic. It does not check the background service.

### Claude Code subscription

AgentRoute warns that Anthropic does not cover third-party subscription clients. Use
the Console API path for supported API access. The subscription mode uses Claude Code's
rotating macOS Keychain credential, writes refreshed tokens back and uses your plan limits.
If you choose this mode, sign in with Claude Code first, then run

```sh
agentroute claude install --credential claude-code
agentroute claude status
```

### Send a first turn

Either install registers `claude` and `fable`, syncs the Codex provider block and starts
a per-user service on loopback. Existing model choices and automatic tier routes stay in
place. Open a new routed `codex` session and send a harmless live prompt.

```text
@claude Explain the difference between a retry and a timeout.
```

Use `@gpt` to switch back or `@auto` to clear the manual provider preference.

## Prompt caching

The bridge enables Anthropic prompt caching by default: a five-minute automatic breakpoint follows
the growing conversation, with explicit breakpoints after tools and system instructions to preserve
those prefixes when later messages change. It keeps the conversation content and order intact.

```sh
agentroute claude cache status                 # cache reuse by profile and model
agentroute claude cache status --days 7 --json  # numeric counters and prefix sizes
agentroute claude cache configure auto --ttl 1h
agentroute claude cache configure off
agentroute claude cache configure auto --ttl 5m
```

Settings apply to the next request without restarting the bridge. `GET /healthz` includes the running
package version and current cache settings, so an older service can be distinguished from a newly
installed package. Existing services must be restarted once to load the caching implementation.

The optional one-hour TTL helps when turns are farther apart; cache writes cost more under API
billing. Cache hits depend on an identical prefix, the model's minimum cacheable size, and the TTL.
Changes to tools, system instructions, thinking, or model settings can invalidate parts of the cache.
See [Anthropic's prompt caching documentation](https://platform.claude.com/docs/en/build-with-claude/prompt-caching).

The report keeps at most 2,000 numeric receipts for 30 days in
`~/.agentroute/state/claude-cache.sqlite3`, grouped by profile and model. It records fresh input,
cache reads, writes by TTL, output, request outcome, and serialized tools/system/message sizes.
It stores no prompts, responses, tool results, credentials, account identities, or conversation IDs,
and requires no raw profiling. Missing provider usage is shown as unmeasured. Telemetry failures
leave model requests unaffected.

Cached tokens still occupy the context window. Cache read percentages measure provider-reported
reuse; they do not establish an exact reduction in subscription quota usage.

## Large tool catalogs

On main, the bridge uses Anthropic's native tool search for large catalogs on supported
models. It loads definitions on demand and saves search results in the private replay
store for tool continuations and resumed tasks. After upgrading, reinstall with your
chosen credential mode and restart Codex Desktop or your CLI session to reload the
model catalog and context limits. Existing tasks can be resumed.

## Web search

The bridge translates Codex live search to Anthropic's hosted web search tool. Choose
`web_search = "live"` in Codex configuration, or use `codex --search` for a CLI session.
Cached, indexed-only and disabled search modes do not use Claude's live search. Claude
must have hosted search access on the configured account. The bridge carries links in
the answer and keeps the provider's signed search results in the local replay store,
so a follow-up can reuse the sources.

## Checking that it works

```sh
agentroute claude status      # installed, loaded by the supervisor, and answering?
agentroute claude usage --offline  # last recorded subscription sample
agentroute doctor             # includes a `bridge` row
```

For a live credential test, run `agentroute claude check --credential api-key` or
`agentroute claude check --credential claude-code` in the shell with that credential.
The `check` and `serve` commands default to `auto`, which prefers an API key when present.

`agentroute doctor` reports the bridge alongside the rest of the install. The row PASSes when the
service is installed and answering on loopback, and FAILs with the exact next command otherwise.
It is skipped when no Claude backend is configured, so an install that never opted in does not
collect a permanent warning.

## Subscription usage limits

`agentroute claude usage --credential claude-code` prints the live 5-hour session, the weekly limit across all models, and
any model-scoped weekly cap, read from Anthropic's OAuth usage endpoint:

```
┏━━━━━━━━━━━━━━━━━━━━━┳━━━━━━┳━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━┓
┃ limit               ┃ used ┃ left ┃ resets                  ┃ active ┃
┡━━━━━━━━━━━━━━━━━━━━━╇━━━━━━╇━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━┩
│ 5h session          │  42% │  58% │ 2026-09-27 11:30 CEST │  yes   │
│ weekly (all models) │   9% │  91% │ 2026-10-02 14:00 CEST │        │
│ weekly (Fable)      │   0% │ 100% │ 2026-10-02 14:00 CEST │        │
└─────────────────────┴──────┴──────┴─────────────────────────┴────────┘
```

`--offline` prints only the last recorded sample. The same two windows show up inside Codex: the
bridge translates Anthropic's rate-limit headers into Codex's own limit family, so `/status`
renders them as 5h and Weekly rows while a Claude turn is active.

The `◆ MODEL ROUTE` notice also shows the recorded 5h and weekly percentages for a bridge
installed with `--credential claude-code`, including when the sample was recorded. It replaces
the API-equivalent dollar estimate on that route. It does not fetch the account endpoint during
every prompt. Run `agentroute claude usage --credential claude-code` for a fresh reading. An API-key
bridge keeps its ordinary budget notice.

The bridge renews an expired subscription token through Claude Code's own refresh flow. If the
endpoint refuses, the error names the case: a dead refresh token asks you to run `claude` and
`/login`, a Cloudflare block names the cause, and a throttle says to retry.
`agentroute claude refresh` forces a renewal on demand.
AgentRoute permits one refresh writer per profile. If another refresh is in
progress, retry shortly. A valid cached token can still serve an ordinary request.

The Claude backend's FAST tier uses Haiku 5.5. To route AgentRoute's default FAST tier through
Claude, install the bridge and run:

```sh
agentroute backend route fast claude
```

### Multiple Claude subscriptions

Each profile has its own Claude Code configuration and quota history. Register another account,
sign in through Claude Code's subscription login, then inspect or select it:

```sh
agentroute account add second --provider claude
agentroute account login second --provider claude
agentroute account list --provider claude
agentroute account use second --provider claude
```

The default account continues using Claude Code's usual `~/.claude` settings and Keychain item.
New named accounts use `~/.agentroute/claude-accounts/<name>`; on macOS Claude Code stores their
OAuth credentials in its own account-specific Keychain item. AgentRoute keeps no copy of the
tokens. Profile status verifies the account identity from Claude Code's local metadata and displays
each account's subscription usage without refreshing OAuth credentials; unverified profiles cannot
route.

`account use` selects the account for new conversations; existing ones retain their last
accepted account across restarts unless explicitly switched or automatically failed over.
The bridge persists hashed thread IDs and account identities after Claude accepts the first request.
Failed first requests do not occupy an affinity slot. It keeps up to 7,000 thread assignments; when
full, it preserves recorded routes and rejects unrecorded thread assignments instead of silently
changing an old thread's account. Every successful `agentroute account login` gives the profile a
new replay scope, even when you sign in to the same account, and conversations created before
scoped reasoning existed have no scope to match. An existing conversation always continues with its
messages and tool history. The bridge replays signed reasoning only when its saved account scope
and history prefix match the current request, and otherwise sends the transcript without it, so
switching or renewing a profile never requires a new conversation. While `agentroute account login`
runs for a profile, requests on that profile fail with a retry message instead of using a
half-updated credential.

Conversations use automatic account selection by default. After `agentroute account list --provider claude`
records current readings, AgentRoute routes requests away from a profile with a fresh 100% quota
to a signed-in profile with available or unreported quota, including existing threads. A live quota
rejection before generation also retries available profiles once each in the same request, even
after heartbeat pings. Once generation starts, errors are returned without replaying the request.
Set
`claude_subscriptions.auto_select: false` in `~/.agentroute/config.yaml` to disable it.

To choose an account directly, put its profile handle at the start of the prompt:

```text
@claude:second explain this stack trace
@claude:second @max review this migration
```

The profile selector implies the Claude backend and is removed before the task reaches the model.
The first accepted Claude request assigns the selected account to that conversation, and later
requests keep using it. You can switch an existing conversation with `@claude:second`.
The bridge retains messages and tool calls/results while excluding the other account's signed
reasoning from the upstream request. Mixed-account history remains resumable across restarts;
only reasoning for the selected account is replayed. Normal context compaction still applies
when needed, and switching accounts does not require the exhausted account to summarize history.
The new account is saved only after it accepts a request. This explicit choice skips automatic quota
selection: if that account is exhausted, the request reports the limit instead of silently using
another account for that request. Later prompts without a selector permit automatic fallback.
Profile names are the lowercase names shown by `agentroute account list --provider claude`.

Token and context limits return a partial answer with a notice in response metadata.

## Managing the service

```sh
# Example for API billing. Choose claude-code instead for subscription mode.
agentroute claude install --credential api-key --port 8091
agentroute claude status
```

The service is a LaunchAgent at `~/Library/LaunchAgents/com.agentroute.claude-bridge.plist` on
macOS, or a `systemd --user` unit at `~/.config/systemd/user/agentroute-claude-bridge.service` on
Linux. It restarts automatically and logs to `~/.agentroute/bridge.log`.

Run `agentroute claude uninstall` to stop and remove the service. For foreground
debugging with a key in your shell, use a free port matching the registered backend.

```sh
agentroute claude serve --credential api-key --port 8091
```

## Routing Claude for some or all turns

A prompt such as `@claude @smart explain this retry` selects the Claude backend
and, with the default SMART mapping, Opus 5.6 at high effort. Claude stays selected
for follow-ups until you switch provider or clear the preference.

To change future defaults, choose one command in a terminal.

| Goal | Command |
| --- | --- |
| Route NORMAL work to Claude | `agentroute backend route normal claude` |
| Route all four standard tiers to Claude | `agentroute backend default claude` |
| Return NORMAL work to GPT | `agentroute backend route normal gpt` |

### Switching after a Claude usage limit

When Claude reaches its 5-hour or weekly limit, use a different backend in the same session:

```text
@gpt continue
@azure @max continue
```

Claude's recorded limit belongs to Claude and does not count against your ChatGPT quota.
AgentRoute keeps a genuine ChatGPT account lock and API budget limits in force, and a fresh
healthy account read can recover a stale session lock. Check `agentroute capacity status`
for the destination account's current capacity.

Use the Azure example only after [setting up Azure](providers.md#azure-openai).
`@auto continue` clears the manual route and follows your current settings.
For automatic GPT routes, [check the full fallback chain](usage.md#use-azure-as-the-only-fallback-for-gpt)
before enabling capacity management. The bundled chain can continue past Azure to DeepSeek.

An explicit provider remains selected until another provider tag or `@auto` clears it. A tier
such as `@max` chooses the model within that provider; it does not select a different provider.

## Models, tiers, and pricing

The bridge serves the tiers of the `claude` backend and advertises them through
`model_catalog_url`, so Codex's model picker shows real Claude slugs instead of "unknown model".

| Tier | Model | Input | Cached input | Cache write (5m) | Output |
|---|---|---|---|---|---|
| FAST (low effort) | `claude-haiku-5-5` | $0.10 / $0.50 | $0.01 / $0.05 | $0.125 / $0.625 | $0.50 / $2.50 |
| NORMAL (medium effort) | `claude-sonnet-5-6` | $2 | $0.10 | $2.50 | $10 |
| SMART (high effort) | `claude-opus-5-6` | $4 | $0.20 | $5.00 | $20 |
| MAX (high effort) | `claude-fable-5-2` | $8 | $0.20 | $10.00 | $40 |
| Explicit `@fable` (high effort, every tier) | `claude-fable-5-2` | $8 | $0.20 | $10.00 | $40 |

Fable 5.2 has a 1M-token context window at standard pricing (no long-context
multiplier) and up to 128K output tokens per request. The 1-hour cache write
rate is $16. These are API-equivalent estimates; the subscription bills by
quota, and Fable usage counts against its own weekly scoped window. The older
`claude-fable-5-1` price ($10 / $0.25 / $12.50 / $50) is retained for sessions
that still reference it.

Automatic Claude routes with auth, security, database migration or production risk flags
use MAX/Fable 5.2. These backend-specific floors are under `policy.backend_risk_floors.claude`;
other backend policies keep their existing floors. An explicit tier tag overrides automatic floors.

New installs use these tiers. Existing custom mappings survive a plain reinstall. To adopt
these defaults on both the `claude` and `fable` backends and restart the bridge:

```sh
# Use your installed credential mode here.
agentroute claude install --credential api-key --update-models
```

Fable is also registered as a separate `@fable` backend that pins every tier to Fable 5.2, so a
tier tag never moves a Fable session onto another family. That backend is never added to
automatic tier mappings or fallback chains. Automatic Claude routing reaches Fable 5.2 only
through MAX (classifier, risk floor or `@max`); FAST/NORMAL/SMART stay on Haiku and Sonnet.
Both routes use the same bridge and credential. Your account needs Fable access.
On subscription plans its weekly scoped quota is distinct from the overall weekly limit.

```text
@claude @normal continue               # Sonnet 5.6, medium effort
@claude @smart continue                # Opus 5.6, high effort
@claude @max continue                  # Fable 5.2, high effort
@fable @high solve this difficult task # Fable 5.2 on every tier, explicit opt-in
@fable @ultra continue                 # Fable 5.2, Anthropic max effort
@claude continue                      # leave Fable
@auto continue                        # clear the manual backend preference
```

Like other provider tags, `@fable` persists until another backend tag or `@auto`. It is not a
one-request opt-in. Fable's automatic approval reviewer remains Haiku, so reviewing a command
never consumes Fable tokens just because the worker is Fable.

The bridge forwards Responses `reasoning.effort` as Anthropic `output_config.effort`:
`low`, `medium`, `high`, and `xhigh` pass through; `ultra` and `persistent` map to `max`;
`none` and `minimal` map to `low`. Opus 5.5 and Fable cannot disable thinking. Fable 5.2 defaults to `high` effort upstream, so an omitted effort runs one level above Opus 5.5's `medium`. Haiku 5.5 supports all effort levels and uses adaptive thinking. Legacy Haiku 4.5 still
advertises no effort levels.
Modern models use adaptive thinking and a default 128k output cap (thinking plus visible text);
an explicit caller cap is preserved. Top-level effort changes can invalidate Anthropic's prompt
cache; per-message cache-preserving effort is not implemented by this bridge.
See [Anthropic effort guidance](https://platform.claude.com/docs/en/build-with-claude/effort).

Signed thinking envelopes up to 6 KB remain inline in task history. Larger envelopes are
stored verbatim in `~/.agentroute/state/claude-thinking/replay.sqlite3` (or under
`AGENTROUTE_HOME`); history contains a small, content-addressed reference. The bridge
checks the original profile, history prefix and content hash before replay. This lets
large thinking responses continue into tool use without enlarging the Codex history item.
The private replay store survives bridge restarts. Back it up or move it together with
tasks that use large Claude thinking; those references require a bridge with this feature.
It contains thinking and signatures, is restricted to the current user, and is separate
from numeric cache telemetry. Blocks are limited to 4 MiB and total stored content to
128 MiB. Existing blocks are never evicted automatically. Missing, corrupt or unavailable
storage produces an explicit error rather than silently discarding signed thinking.

Fable 5.2, Sonnet 5.6 and Opus 5.6 validate each signed thinking block against the exact system prompt, tools and
history that preceded it, for every account. Codex edits that prefix legitimately between
turns (compaction, routed instructions, tool catalog changes), so for these models the
bridge sends the `thinking-binding-controls-2026-08-01` beta with
`prefix_mismatch_behavior: "drop_block"`. A mismatched block is then dropped by Anthropic and
the turn continues without that block's reasoning continuity; the bridge log records any
reported `input_transformations`. Fable 5.1 and Opus 5.5 do not read Fable 5.2's thinking
blocks, so a session that moves off Fable 5.2 continues without them.

Haiku 5.5 accepts native forced tool choices; thinking is skipped for those calls.
Sonnet 5.5, Opus 5.5, Sonnet 5.6, Opus 5.6, Fable 5.1 and Fable 5.2 reject forced `tool_choice` modes. For required calls the
bridge uses `auto` plus a tool-call instruction; for a named call it exposes only that tool.
This is a prompting request, not a provider-enforced guarantee. Legacy models retain native
forced tool choice. Execution sandbox and approval checks remain enforced by Codex.

Haiku 5.5 has a 1M context window and 128k output cap. Its paired prices above apply
to prompts at or below / above 100,000 input tokens, including cache reads and writes.
AgentRoute applies the long-context multiplier to the whole request.

All rates are USD per million tokens, taken from Anthropic's published pricing page. They ship
with AgentRoute, so `agentroute stats` and `agentroute analytics` report Claude cost alongside
every other backend instead of treating those turns as free. The 1-hour cache TTL tier costs more
than the 5-minute rate shown above.

Long-context beta is negotiated per model, because Anthropic rejects it for Haiku. The bridge
keeps prompt images and images returned by tools such as `view_image`. Before sending a request,
it counts all images, including earlier turns and nested tool results. With more than 20 images,
it resizes any image larger than 2000 px on either axis to fit within 2000 × 2000 px, preserving
its aspect ratio. With 20 or fewer images, the maximum is 8000 px. These are
[Anthropic's image limits](https://platform.claude.com/docs/en/build-with-claude/vision).
Images within the limit are sent unchanged; local files and saved conversation history are
never modified. This lets a long screenshot-heavy session continue without manually clearing
its image history.

The Claude model descriptor has an empty instruction template. The routed Codex runtime removes
its `You are Codex` / `As Codex` identity claims from the outbound request copy sent to all
providers, and the bridge filters the same claims from forwarded Codex base instructions.
Other operating guidance and saved history are preserved. Subscription requests still include
the Claude Code identity block required by Anthropic for that credential; the API-key path has
no such block.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `agentroute doctor` fails `bridge` | Read `~/.agentroute/bridge.log`, then reinstall with the [chosen credential](#choosing-a-credential) |
| `agentroute claude check` reports an auth error | Verify the shell's API key for API mode. For subscription mode, sign in with `claude` and run `agentroute claude refresh` |
| Codex says "Unknown model claude-..." | Reinstall with the same credential mode and restart Codex |
| Turns fail with a connection error | Run `agentroute claude status`. For API mode check the service's key separately from the shell's key |
| Port already in use | Reinstall with the same credential mode and add `--port PORT` with a free port |
| Image error mentions the 2000 px maximum | Upgrade the bridge and reinstall with the same credential mode to enable automatic image resizing |
| Anthropic says a `tool_use` lacks a `tool_result` immediately after | Upgrade to 0.5.59 or later and reinstall with the same credential mode for interrupted call repair |
| Anthropic returns 429 | Check the reported reset time. For subscription mode, run `agentroute claude usage --credential claude-code` |
| Anthropic returns 403 | Check the account's model access and credential mode. Review the [subscription caveat](#claude-code-subscription) |

## Tool identity across provider switches

The bridge maps each Responses `(namespace, name)` identity to a unique Anthropic tool name.
The built-in `functions` namespace and an omitted namespace identify the same default tools.
Other namespaces use qualified names; deterministic digest suffixes prevent sanitized or long names
from colliding. Historical calls reserve their identities even when their tools are no longer
available, and explicit tool choices must match an available declaration and its function/custom kind.

Streamed Responses calls restore the declaration's original namespace and name. Translation does
not mutate the submitted history or change result call IDs. This prevents new Claude calls from
losing their namespaces before a switch to a strict Responses provider. It does not rewrite saved
calls produced by older bridge versions or infer a missing historical namespace from today's tool
list; recovery of those calls belongs to the native history owner.
