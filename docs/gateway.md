# Use AgentRoute from a Responses API client

Use the gateway when a chat app or coding tool lets you set an OpenAI **Responses** base URL,
API key and model. Clients that only call `/v1/chat/completions` need a different integration.

**Source checkout required for v0.5.96 users.** That release has no `gateway` command.
These examples use [uv](https://docs.astral.sh/uv/) and the current
[AgentRoute source](https://github.com/atiti/agent-router) on macOS or Linux.

## Check the connection without spending tokens

In the repository root, start the server in the foreground.

```sh
uv run --frozen agentroute gateway serve
```

Wait for `AgentRoute gateway listening on http://127.0.0.1:8095/v1`. Keep the default
loopback address. This is plain HTTP, and **one key grants access to every exposed
backend and account**. Only give it to apps you trust with that access.

Open a second terminal in the same checkout, using the same user and `AGENTROUTE_HOME`.
Check that the server is up, then list the routes available to your client.

```sh
curl -q --noproxy '*' -fsS http://127.0.0.1:8095/healthz

.venv/bin/agentroute gateway key | sed 's/^/Authorization: Bearer /' |
  curl -q --noproxy '*' -fsS -H @- http://127.0.0.1:8095/v1/models
```

Health returns `{"status":"ok"}` without a key. The second command pipes the key straight
to curl through standard input, keeping it out of shell history and process arguments.
Both checks stay local. The model list includes `agentroute/auto` even if no provider is
ready. Look for a specific route such as `gpt/fast`. If none appears, check your
[provider setup](providers.md) and restart the gateway.

## Choose a route

Set the app's base URL to `http://127.0.0.1:8095/v1`. For its API key, use the gateway
key stored in `$AGENTROUTE_HOME/gateway.key` (default `~/.agentroute/gateway.key`, mode
`0600`). Use the app's secret field. Keep your provider credentials on the server.

| Model ID | How the gateway handles a request |
| --- | --- |
| `agentroute/auto` | Uses the latest user message to choose a tier and provider. |
| `agentroute/smart` | Requests a tier and lets the router choose the provider. Also accepts `fast`, `normal` and `max`. |
| `claude/smart` | Pins a backend and tier. Use an ID from the model list and start the corresponding bridge if needed. |
| `gpt/fast` | Uses the default Codex ChatGPT login. |
| `gpt/work/fast` | Selects a named Codex login configured below. |

**Before sending code**, check where the route goes. The chosen backend receives the
conversation you supply, including previous messages and tool results. Automatic routing
can also send task text to a configured remote classifier. Pin a backend to bypass
classification. The gateway suppresses HTTP access logs. The client, bridges and
provider each have their own data handling.

## Send one live request

This example uses subscription quota if `gpt/fast` is available. You can substitute
another listed backend and tier, which may incur API charges. Look for the
`X-AgentRoute-Route` response header to see the selected backend, tier and model.

```sh
.venv/bin/agentroute gateway key | sed 's/^/Authorization: Bearer /' |
  curl -q --noproxy '*' -sS -iN -H @- -H 'Content-Type: application/json' \
    --data '{"model":"gpt/fast","input":"Reply with OK.","stream":true}' \
    http://127.0.0.1:8095/v1/responses
```

**Stop the gateway** with Ctrl+C in the server terminal. The key stays on disk for
the next start. A `401` usually means the client and server used different keys.
Check that both terminals use the same AgentRoute home.

## Use a ChatGPT subscription

The current source supports a ChatGPT login saved in `$CODEX_HOME/auth.json`
(default `~/.codex/auth.json`). The gateway reads the access token and asks Codex to
refresh it when needed. A keychain-only login cannot supply this file. If a refresh
fails, check the Codex installation and sign in again with `codex login` in the
corresponding home. Never paste the contents of `auth.json` into a client.

ChatGPT routes require streaming. The gateway rejects `"stream":false`, sets
`store` to `false`, converts system messages to developer messages and drops
`max_output_tokens`, `temperature`, `top_p`, `user`, `metadata` and `truncation`.
Do not rely on `max_output_tokens` to limit subscription usage.

To add a named account, stop the server. Replace the path below with the **absolute
path** of a separate Codex home that already has its own file login, then restart.

```sh
AGENTROUTE_GATEWAY_GPT_HOMES='{"work":"/absolute/path/to/work-codex-home"}' \
  uv run --frozen agentroute gateway serve
```

With the GPT backend enabled, look for `gpt/work/fast` in the model list. Named
accounts require explicit selection. Adding one leaves the default login available
to clients that hold the same gateway key.
