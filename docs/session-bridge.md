# Session bridge

**Requires a source build newer than v0.5.96.** Check
`agentroute session-bridge --help` before continuing. For phone access
without MCP, use [mobile pairing](sessions.md#share-a-thread-with-your-phone).

The bridge lets a trusted MCP client list your Codex sessions, read their
history and send follow-up instructions. Anyone with the bearer token and
network access can use these capabilities under your account. The shared
App Server socket stays private.

## Connect a local client on macOS

1. [Start the shared server](sessions.md#share-a-thread-with-your-phone) under
   the same Mac account. Skip mobile pairing.
2. Run `agentroute session-bridge install` to install a persistent per-user
   LaunchAgent. It listens on loopback by default.
3. Set your client's Streamable HTTP MCP endpoint to
   `http://127.0.0.1:18982/mcp`. Configure `Authorization: Bearer <token>`
   through the client's secret store. The installer creates or reuses
   `~/.agentroute/session-bridge/token` (mode `0600`) and prints only its path.
   Keep the token out of chat, logs and source control.
4. Check that unauthenticated access fails and the authenticated client
   discovers all four tools. Test a follow-up on a disposable thread and
   check its receipt before using live conversations.

For a **remote** client, choose the network binding at installation time.
For example, use `agentroute session-bridge install --host PRIVATE_IP --port 18982`
with the Mac's own private Tailscale IP, then use
`http://PRIVATE_IP:18982/mcp` over the encrypted Tailscale route. Restrict
access to the intended client and transfer the token securely. The bridge
uses plain HTTP. Keep it off public interfaces. If you use a TLS reverse
proxy, manage its certificate separately and retain bearer authentication.
The installer leaves network access rules and client configuration to you.

## Read and follow up

| MCP tool | How to use it |
| --- | --- |
| `sessions` | Lists sessions by most recent update, then thread ID. Pass `next_cursor` unchanged as `cursor` for the next page. If sessions change during pagination, refresh the list. |
| `history` | Supply a thread UUID as `thread`. Read user and assistant messages in chronological order. Pass the integer `next_cursor` byte offset unchanged. Tool outputs and developer instructions are excluded. Individual records over 16 MiB return an error. |
| `followup` | Supply `thread`, `message` and a new UUID as `request_id`. Save that UUID before sending. Archived threads return `unsupported`. |
| `receipt` | Pass the original request UUID or the returned receipt ID as `receipt_id`. Check delivery and recipient pickup separately. |

## Recover an interrupted request

Check `receipt` before retrying. Reuse the same request UUID, thread and
message for the same instruction. The bridge records intent before delivery
and rejects a reused ID with different content. An uncertain submission is
checked against the wait or Herdr ledger before another attempt. Using a
new UUID for a retry could deliver a duplicate instruction.

A failed preflight or a stopped Herdr terminal can leave a `retryable`
request queued locally. Every 15 seconds the bridge checks pending requests
and fired [waits](event-waits.md), restarting the wait daemon as needed.
The daemon attempts to resume unloaded threads. A queued receipt alone
cannot confirm that the thread resumed or received the message.

Service logs record recovery issues and restart attempts without request or
response bodies. The private local receipt database (mode `0600`) retains
instruction text, including queued messages. There is no automatic expiry.
