# Session bridge

The owner-scoped bridge exposes Codex sessions to a trusted client over Streamable HTTP MCP.
Install it on macOS with `agentroute session-bridge install --host 100.115.185.18 --port 18982`.
The LaunchAgent creates and retains a dedicated random token at
`~/.agentroute/session-bridge/token`, mode 0600. It never prints that token. Provision it to the
intended client through an existing secure channel. The bridge runs as the Mac user and connects
to that user's existing shared App Server. No raw App Server socket is exposed.

Use `http://100.115.185.18:18982/mcp` through the private Tailscale route and set
`Authorization: Bearer <token>`. Tailscale encrypts this HTTP connection in transit. If using a
TLS reverse proxy, authenticate the same way and manage its certificate separately. Request and
response bodies are not logged.

The `sessions` tool returns a page and `next_cursor` ordered by update time and thread ID. The
`history` tool returns user and assistant messages in chronological order with an integer
`next_cursor` byte offset. Pass the cursor unchanged for the next page. Individual records over
16 MiB return an error. Tool outputs and developer instructions are excluded. Session list
ordering may change while sessions are being updated, so repeat listing when a consistent view is
needed.

`followup` takes `thread`, `message` and a caller-generated UUID `request_id`. Save and reuse the
same request ID when retrying. It durably records intent before delivery. A reused ID with different
content is rejected. A failed preflight returns `retryable` and can be retried with the same ID. An uncertain
submission is reconciled against the wait or Herdr ledger before retry. The `receipt` tool accepts
either the request UUID or the returned receipt ID. When a Herdr terminal is stopped, the bridge
keeps the instruction in its private local queue and retries the same request ID against the same
thread when the terminal is available. The bridge checks its queue and fired waits every 15 seconds,
restarting the wait daemon if needed. Recovery problems and restart attempts are recorded in the
service log without message contents. Queued instructions are stored in the mode-0600 local receipt
database until manually removed through a future retention workflow. Delivery and recipient read are separate
states. Archived sessions return `unsupported` for follow-up. Unloaded sessions are queued through
the existing wait daemon, which attempts to resume them. Successful queueing alone does not prove
resume, delivery or recipient pickup.

The service installer does not change Tailscale ACLs or configure Rakazo. Validate authorization,
network reachability, private credential delivery, MCP discovery and a disposable follow-up before
using it with live sessions.
