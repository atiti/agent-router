# Grok backend

Choose **one** path to start. `@grok` uses your signed-in Grok CLI subscription.
[`@grok-api`](#public-xai-api-key) bills the xAI API account that issued your key.
The two can coexist. Each provider tag stays selected for follow-ups until you
switch providers or use `@auto`.

On v0.5.96 the `grok` commands are the same for ordinary setup. See
[backend command names by version](providers.md#command-names-in-v0596).

## Subscription login

Install the [official Grok CLI](https://github.com/xai-org/grok-build), run
`grok login`, and confirm `grok models` works. Then:

```sh
agentroute grok install
agentroute grok status
```

Start a new routed Codex session and try `@grok explain what an idempotency key does`.
This sends a live request. Add a tier such as `@fast`, `@normal`, `@smart` or `@max`,
and optionally an effort such as `@high` or `@xhigh`. Installing leaves your automatic
tier routes alone. To change defaults or adjust a model, choose one command.

| Goal | Terminal command |
| --- | --- |
| Route NORMAL work to Grok | `agentroute backend route normal grok` |
| Route all four standard tiers to Grok | `agentroute backend default grok` |
| Change only the FAST model | `agentroute backend enable grok --fast-model grok-4.7` |

### Default subscription models

| Tier | Model | Reasoning |
| --- | --- | --- |
| FAST | `grok-4.7-build-fast` | low |
| NORMAL | `grok-4.6` | medium |
| SMART | `grok-4.7` | high |
| MAX | `grok-4.7` | xhigh |

`grok-4.5` is also supported. Fast requires a paid account with access to that
model. Check `grok models` before changing mappings. Reinstall preserves existing
tier choices and re-enables a previously uninstalled backend.

The subscription catalog defaults to **450,000 tokens on main** and **256,000 on v0.5.96**.
Grok subscription models reject a prompt
above 500,000 tokens, which was measured with oversized requests to `grok-4.7`, `grok-4.6`,
`grok-4.5` and `grok-4.7-build-fast`. Codex counts fewer tokens than Grok for the same history
(about 11% in one session) and compacts at 95% of the window, so the setting leaves headroom. A
request Grok still rejects as too large is returned as `context_length_exceeded`, which makes
Codex compact before the next turn. Operator overrides under `capabilities.models.<id>.context_window`
or a backend model target's `context_window` use the standard generated Codex catalog. Existing
configurations are upgraded on load only where the window is still the earlier default of 256,000.
Codex uses local summary compaction for this provider.

## Public xAI API key

The API route is a separate opt-in backend. `@grok` uses the signed-in flat-rate
CLI subscription through `https://cli-chat-proxy.grok.com/v1` on local port 8092.
`@grok-api` uses a public xAI key through `https://api.x.ai/v1` on local port 8093.
The API path works independently of the Grok CLI subscription installer.

Set `XAI_API_KEY` privately in the current shell, then import it.

```sh
agentroute grok credential-import XAI_API_KEY
```

After a successful import, remove the shell variable and start the foreground bridge.
Keep this terminal open while you use the API.

```sh
unset XAI_API_KEY
agentroute grok serve --credential api-key
```

In a second terminal, run `agentroute grok status --port 8093`. Look for a healthy
bridge in `api-key` mode. This checks local health. Open a new routed Codex session
there and prefix a prompt with `@grok-api` when you want to send a billable request.

Import registers only `grok-api` / `agentroute-grok-api`, preserving the subscription
backend, tiers, routing and service. Use `credential-import SOURCE_ENV --port PORT`
and `serve --credential api-key --port PORT` for a custom port. Rotation preserves
an existing API backend's port. API persistence uses an explicitly configured
supervisor; the subscription installer owns only its existing subscription service.

The upstream key is stored in the owner-only `grok-api-credentials.env`; a separate
random local bearer is stored in `backend-credentials.env`. The ordinary launcher
loads only the local bearer. Requests use standard API headers, `store=false`, and
refuse redirects. Both modes share patch, function namespace and encrypted-reasoning
translation, but use separate credentials and usage snapshots. The API snapshot is
`grok-api-usage.json`; the subscription retains `grok-usage.json`.

API defaults use `grok-4.7` at all tiers with low, medium, high and xhigh reasoning,
and a backend-specific 500,000-token context. Subscription targets use the
450,000-token default on main (256,000 on v0.5.96). Custom target context overrides are preserved. Public
`grok-4.6` and `grok-4.5` are supported; `grok-4.7-build-fast` is subscription-only.
Verify account access and context limits before overriding them.

Both routes share standard token accounting and configurable cost estimates.
Subscription allowance and reset telemetry comes from the CLI billing endpoint.
API mode reports credit balance as unavailable, passes through response token usage,
and records independent rate-limit cooldowns. Local daily/monthly budget ceilings
and recovery thresholds apply to `grok-api` through the standard capacity machinery:

```sh
agentroute capacity budget grok-api --daily 10 --monthly 100
```

The API key's funding belongs to its issuing account; subscription allowance is
never inferred from API token receipts. No key is sent to the other upstream.

Large connector catalogs can occupy most of the context. Use supported per-session
controls such as `codex --disable apps -c 'mcp_servers.NAME.enabled=false'` for
unnecessary tools. API function support does not imply support for Codex tool search.

## Subscription capacity monitoring

Start with `agentroute capacity status --no-probe`. With capacity management
off, you can configure GPT as Grok’s first fallback and set an optional local
cost ceiling independent of the subscription allowance.

```sh
agentroute capacity fallback grok gpt
agentroute capacity budget grok --daily 10
agentroute capacity status --no-probe
```

Check the [full fallback chain](usage.md#set-a-quota-policy-and-a-fallback).
Conversation history can reach providers beyond GPT, and API charges may apply.
Once you approve all destinations, enable capacity management for all backends.
The command below uses the default thresholds.

```sh
agentroute capacity enable
agentroute capacity status
agentroute capacity status --json
```

The subscription mode appears in the standard backend capacity table and JSON with used/remaining
percentages and a reset timestamp in machine-local time. The bridge reads the
same `billing?format=credits` endpoint as Grok CLI. New percentage/period fields
are preferred; legacy monthly limit/used fields are supported. Malformed measurements
and reset timestamps are rejected. Billing reads
consume no inference tokens. Samples are bound to the signed-in account, saved
with owner-only permissions, and cached for 60 seconds. Stale or failed reads
show `unknown`, rather than a healthy zero. `--no-probe` makes no live requests.

Routing uses the standard warning, switching and recovery thresholds. Automatic
routes use the configured fallback chain when Grok is exhausted; explicit
`@grok` and sticky Grok routes block until capacity recovers or you choose `@auto`
or another backend. An upstream HTTP 429 records a bounded retry cooldown for
subsequent turns. An active request is never replayed by the bridge. Unknown
telemetry permits routing, consistent with the standard subscription behavior.
The shared pool can also be consumed by other Grok or Cursor clients; local token
receipts cannot predict its remaining balance.

## Usage and cost estimates

Responses usage counters pass through to Codex and its standard per-turn audit.
`agentroute stats`, analytics, and daily/monthly ceilings use the existing token
cost calculation. Reasoning output is included in output tokens and is counted
once. Published rates below were checked on **2026-11-01** against
[xAI's pricing](https://docs.x.ai/developers/pricing), in USD per million tokens:

| Model | Input | Cached input | Output | Long-context multiplier |
| --- | ---: | ---: | ---: | ---: |
| `grok-4.7`, `grok-4.6` | $2 | $0.50 | $6 | 2× |
| `grok-4.5` | $2 | $0.30 | $6 | 2× |
| `grok-4.7-build-fast` | unpublished | unpublished | unpublished | unpublished |

The public price list does not currently list `grok-4.7-build-fast`. Its tokens
are audited, but standard cost reports flag it as unpriced and exclude it from
cost totals until you configure verified rates under `pricing.models`.
Map FAST to a model with a published price when relying on local cost ceilings:
`agentroute backend enable grok --fast-model grok-4.7`.
The priced models use an inclusive long-context threshold of 200,000 prompt
tokens (`long_context_threshold_inclusive: true`). Prices are configurable under
`pricing.models`. These are token-rate equivalents; subscription charges and
remaining allowance come from your account. Standard reports aggregate a turn's
observed tokens, so estimates can differ from request-level charges when several
requests cross a context threshold in aggregate. Server-side tool fees are not
included. Ephemeral Codex runs do not persist the transcript needed for standard
per-turn auditing.

The bridge defaults `max_output_tokens` to 16,384 when the caller does not specify a limit. For tool-free Codex subscription requests marked as context compaction, the default is 32,768. An explicit caller limit takes precedence. Codex reports incomplete responses as errors.

For local summary compaction on `@grok`, the bundled Codex runtime retries an
output-limit failure once with the original history and a concise checkpoint
instruction. It discards the incomplete summary, accounts for the failed
attempt's token usage, and continues only after a complete summary. A second
failure ends compaction with an error. This recovery is specific to subscription
compaction; the bridge does not replay active inference or tool requests.

## Service, authentication and troubleshooting

The proxy listens only on `127.0.0.1:8092` (`--port` overrides it). It runs as a
separate LaunchAgent on macOS or `systemd --user` service on Linux.
`agentroute grok uninstall` stops the service and disables the backend. Existing
automatic routes pointing at Grok should be reassigned before uninstalling.
For foreground operation:

```sh
agentroute grok serve --grok-binary /absolute/path/to/grok
```

### Gateway authentication on main only

For a [gateway-managed subscription bridge](gateway.md), set `backends.grok.api_key_env` to
`AGENTROUTE_GROK_SUBSCRIPTION_BRIDGE_KEY` in the gateway's AgentRoute config
and use `authorization` for `backends.grok.api_key_header`. Point
`backends.grok.base_url` at the loopback bridge's `/v1` URL. Import a
dedicated random bearer from a private environment variable, then start the
bridge with the same protected backend credential store as the gateway:

```sh
agentroute backend import-credential grok GROK_SUBSCRIPTION_CLIENT_KEY
unset GROK_SUBSCRIPTION_CLIENT_KEY
agentroute grok serve --require-gateway-client-key
```

Use the flag in the command that supervises the protected bridge. The regular
`grok install` command configures the default local service with no bearer
requirement. Restart the protected bridge after rotating the bearer. With the
flag, `POST /v1/responses`, `GET /usage`, and `GET /v1/models` require
`Authorization: Bearer <key>`, and `GET /healthz` remains available for health
checks. The current capacity probe sends no bearer to `/usage`, so it cannot
refresh subscription allowance through a protected bridge.

### Subscription service troubleshooting

The installed service uses the absolute CLI path discovered during installation.
It carries explicit `GROK_HOME`, `GROK_AUTH_PATH`, and `AGENTROUTE_HOME` overrides
from installation. Reinstall after moving the CLI or changing these paths.

The bridge reads the single first-party OAuth login from `~/.grok/auth.json`.
Credentials never enter AgentRoute config, command arguments, catalogs, snapshots,
or logs. Near expiry it invokes `grok models`, letting Grok own refresh, locking,
and rotation, then rereads the file. Each upstream request uses one credential snapshot
for authorization and account attribution, including its rate-limit cooldown.
Custom enterprise issuers and ambiguous
first-party logins are rejected. If authentication fails, run `grok login` and
`grok models`, then retry. No API key is required.

Requests use Grok's CLI proxy Responses endpoint and its required token-auth,
model override, and installed CLI version headers. Namespace tools retain their
identities across the wire; freeform tools, including Code Mode and patch input,
become ordinary upstream functions and are restored to Codex's custom tools downstream.
Code Mode keeps connector discovery local, avoiding Grok's 1,000-tool limit without
dropping tools or enabling upstream alpha tool search. The bridge retains encrypted reasoning;
the incompatible Codex `content: null` field is removed on replay. Codex retains
tool execution, sandbox, and approval authority.

Grok can overlap a message with search and function-call events. The bridge keeps
each output item's events contiguous for Codex while streaming the first item
immediately. Overlapping items are delivered when the preceding item finishes;
this prevents tool completion events from clearing an answer that is still arriving.

Browser-origin requests and non-loopback host headers are rejected. Authenticated
upstream requests do not follow redirects. Upstream HTTP codes are preserved
without exposing upstream diagnostics or prompt content.

`agentroute doctor` and `agentroute grok status` allow eight seconds for a local
Grok listener to start. A healthy result confirms that the bridge answers locally.
The subscription bridge looks up the CLI version on the first usage or inference
request and caches a successful result. If the lookup fails, the next request
tries again. A bounded `@grok @fast` file-read
prompt checks authentication, streaming and tool continuation together.

Validated with Grok CLI 1.0.70 and AgentRoute's Codex 0.165 runtime. This integration
depends on the CLI proxy contract and applicable xAI account terms; availability,
models, and quota behavior can change.
