# Usage and context profiling

If you only need totals by model or a cost comparison, start with
[`agentroute analytics` or `agentroute stats`](usage.md#read-the-cost-comparison).
Neither requires raw profiling.

Use the profiler to find out why a short task sent so much input. A 20 KB
instruction block sent with 100 requests contributes 2 MB across the task,
even if it only occupies 20 KB in each request. Cache hits can reduce the
price while the repeated text still occupies context.

## Enable and use

**Check what you can record first.** Native traces can store prompts, responses
and tool payloads on disk. Enable capture only for work you can retain locally.
The capture setting also applies to other newly launched routed sessions.

```sh
agentroute context profile on
```

Start a **new** Codex session through the AgentRoute terminal launcher or routed Desktop app.
For Desktop, fully quit and reopen the app so its app-server inherits the capture setting.
The launcher enables Codex's existing `CODEX_ROLLOUT_TRACE_ROOT` recorder. No Codex rebuild
is required on the current pinned runtime. Older runtimes without that recorder can still
produce Claude bridge receipts, but other providers will have no request captures.

If you use Claude, restart the bridge after upgrading. It checks the capture
setting on every request and records counts from the translated Anthropic
payload. The JSON report also includes measurements before translation.

Reproduce the task, then run these commands in a terminal. The default report
covers the last 24 hours. Turning capture off retains existing records.

```sh
agentroute context profile status
agentroute context profile report
agentroute context profile off
```

Runtime v50 and later stop managed capture in running sessions when you switch
it off. Restart older runtimes. If you explicitly set
`AGENTROUTE_PROFILE_CAPTURE=1` or a custom `CODEX_ROLLOUT_TRACE_ROOT`, unset
those overrides and restart affected processes to stop tracing.

### Narrow the report

Use one filter at a time to start. Substitute your root or child thread ID,
turn ID or rollout path for the examples. Fractional days are supported.

```sh
agentroute context profile report --days 0.04
agentroute context profile report --session SESSION_ID
agentroute context profile report --turn TURN_ID --json
agentroute context profile report --output "$HOME/agentroute-profile.json"
```

Use a new filename with `--output` to avoid overwriting an existing export.
`--root` reads another profiling directory containing `traces/` and `bridge/`.
The launcher preserves a custom Codex trace root. For the report to find those
bundles, place them under the selected profiling directory's `traces/`.

For a session recorded before capture was enabled, point the report at its
existing rollout file.

```sh
agentroute context profile report --rollout /path/to/rollout.jsonl --days 7 --json
```

This recovers per-response token receipts when available. Those receipts do not prove the
actual model or assembled context, so unmatched responses are explicitly unpriced and have
no component breakdown. Lost historical cache counters cannot be reconstructed.

## Interpreting the report

**Measured usage.** Counts come from individual provider completions. The reader
uses inference or response IDs to match Claude receipts with Codex traces. This
counts each call once. WebSocket context is reconstructed from the previous response
chain. Absent prefixes are flagged as partial. Parent and child threads are listed separately.

Anthropic `input_tokens` excludes cache reads and writes. The bridge exposes Responses API
input as `input + cache_read_input + cache_creation_input`, with the latter two counters as
subsets. The same accounting applies to ordinary Codex and AgentRoute receipts.
Cache TTL details are preserved in bridge sidecars. Output includes thinking when the provider
counts it there. A separate exact Anthropic thinking-token count may be unavailable.

**Cost estimates.** USD uses your configured `pricing.models` rates. Input is split into fresh
input, cache reads and writes, and output. Reasoning is not charged a second time. Known
5-minute and 1-hour cache writes use their corresponding rates. If write TTL is missing,
the configured default write price is used and the report records the assumption. Missing
model prices, missing 1-hour write prices, and missing usage are unpriced. Totals include only
priced components and may be incomplete. JSON includes rates and assumptions for every call.
`cache_write_1h_per_million` is optional in model pricing. Existing saved model entries need
this field to price 1-hour writes. The bundled Claude defaults supply it.

These **API-equivalent estimates** require correct rates for the actual service tier and
any long-context pricing. Subscription charges and quota weights follow separate rules. See
[Anthropic's prompt caching guide](https://platform.claude.com/docs/en/build-with-claude/prompt-caching).

**Context.** Text section sizes are measured UTF-8 bytes. Structured tool definitions and
arguments are measured from JSON serialization. Section token counts use bytes / 4 and are
estimates. They are not a provider tokenizer or an exact allocation of billed input tokens.
Provider-reported total input is the measured token load of that request. Marker-based
AGENTS/skill/memory attribution is a structural hint. Quoted markers can affect classification.
Skills read through ordinary tools may appear under tool results rather than loaded skill blocks.

Images/audio are counted separately, including encoded payload size. They are not treated as
base64 text tokens. Opaque provider state is counted separately too. Provider input remains
necessary to see their real context impact. A bridge window comparison uses its advertised
model window. Other records may not report one. JSON retains both largest and latest captured
context, while the terminal shows the largest captured context and input growth per thread.

**Coverage.** Recorded classifier usage is read from the existing audit database without
initializing or migrating it. These calls are included in cost totals, with unavailable context.
Some Codex compaction paths disable inference tracing. The profiler recovers their usage from
associated rollout receipts, while leaving unknown models unpriced. Non-streaming compaction
captures with no usage receipt are counted as unmeasured. Cancelled/failed streams can have
partial counters or none. Missing receipts are not evidence of zero consumption. Concurrent
traffic, unrecorded classifier fallback attempts, requests outside AgentRoute, and provider-side
work with no returned receipt are not fully attributable by this tool.

## Investigating a quickly exhausted Claude window

Inspect request count, fresh-input share, cache-hit share, output, the biggest repeated sections,
and parent/child thread activity. Compare the captured account quota samples and their reset
times. Samples describe a **shared account**. Other sessions and sampling delay
can affect them. The report shows how much input and output coincided with a
change in usage. Published API prices cannot tell you how many subscription
minutes are left.

## Local data and retention

The default directory is `~/.agentroute/profiling/`. The `enabled` marker controls
managed capture. Reports omit raw request text but can include tool and skill
names, model names and session IDs. Review exports before sharing them. The
profiler keeps its records local and leaves prompt caching and skill selection
unchanged.

| Directory | Contents | Pruning target |
| --- | --- | --- |
| `traces/` | Native bundles with raw requests, responses and tool data | 512 MiB, seven days |
| `bridge/` | Counts, IDs, sizes and quota samples | 64 MiB, 30 days |

<a name="storage-limits-0563--runtime-v50"></a>

## Storage limits

The native writer shares a 512 MiB budget across processes. At the limit,
capture stops and model execution continues. Pruning protects bundles modified
within the last hour, so a directory can temporarily exceed its target. Reports
only cover retained records.

Inspect storage first. Run the second command to prune old or excess diagnostics.

```sh
agentroute storage status
agentroute context profile prune
```

For broader cleanup, `agentroute storage prune --build-cache --desktop-backups`
also removes inactive Rust build output and keeps the two newest routed Desktop
backups. It preserves chats, configuration, credentials and source edits.
Build-cache cleanup refuses to run while Cargo or rustc is active. Set
`AGENTROUTE_KEEP_BUILD=1` to keep temporary build output during development.

## Session performance and concurrency

`agentroute context profile report --session SESSION_ID --days 1` includes a request
performance table. `--json` exports all measured attempts under `performance`.
Effective output tokens/sec is exact reported output tokens divided by request duration.
It includes connection setup, prompt processing, queueing, and streaming, and excludes tool
execution between requests. Output includes reasoning. Failed requests have no reported speed.

New Claude bridge captures also record the delay to the first nonempty text, thinking, or
tool-argument delta. JSON includes output tokens/sec over the interval after that delta,
which is an observed streaming rate, not a server-side decode benchmark. Native Codex
traces currently lack first-token timestamps; these values appear as unavailable. Usage-only
rollout receipts cannot reconstruct request latency. Capture must be enabled before the work.

The overlap column counts distinct other captured sessions with requests overlapping any part
of this request, on the same provider. A session filter retains this comparison against other
captured sessions. It does not mean those sessions were all active at once or prove they used
the same account. Traffic outside retained captures or on other machines is invisible.
Native errors matching HTTP 429 or rate-limit messages, and explicit Claude rate-limit
responses, are flagged without retaining error text in reports.

To investigate shared-account throttling, compare the same model and account with similar
input size, output length, reasoning effort, and cache state during quiet and busy periods.
Compare effective speed, Claude first-token delay, overlap, and rate-limit outcomes.
Slow responses during busy periods can have several causes, including provider
throttling, queueing, large prompts, network delays and local CPU or GPU contention.
