# Master-to-worker synchronization

AgentRoute can maintain setup and provider logins on one master and periodically push encrypted updates to unattended workers. The master makes outbound connections only. It does not open a port or serve an HTTP endpoint. Workers either receive through a transport command or run an authenticated listener.

Each worker has its own encryption and receipt-signing keys. Enrollment exchanges public keys; private keys and OAuth refresh tokens stay on their owning machines. The master signs and encrypts each revision for its intended worker. The receiver validates it, stages owner-only files, atomically activates the revision, and returns a signed receipt. Uncertain deliveries resend the identical revision. Other workers can still synchronize if one is unavailable.

## Enroll

On the master:

```sh
agentroute sync init master workstation > master-public.json
```

On each worker:

```sh
agentroute sync init worker worker-a > worker-public.json
agentroute sync trust master-public.json --overrides worker-local.json
```

Exchange the public enrollment files over a channel you already trust. Create `transport.json` on the master as an argument array. The command receives an encrypted snapshot on stdin and must return only the receiver's JSON receipt on stdout:

```json
["ssh", "worker-a", "agentroute", "sync", "receive"]
```

This is a generic transport example. Managed inventory users should supply their approved execution transport instead. AgentRoute does not discover hosts, bypass host verification, or manage SSH keys. No command shell interprets the array locally.

```sh
agentroute sync add worker-a worker-public.json transport.json
agentroute sync push
agentroute sync status
agentroute sync schedule --interval 300
```

## Listener workers

A worker can instead accept pushes on a private address, such as its Tailscale IP. Then the master
needs no command transport, SSH access or tunnel into the worker:

```sh
# On the worker, under a service manager:
agentroute sync listen --host 100.64.0.5 --port 8097

# On the master:
agentroute sync add worker-a worker-public.json --url http://100.64.0.5:8097
```

The listener accepts `POST /v1/fleet/receive` and `POST /v1/fleet/status` only, plus
`GET /healthz`. Each snapshot is signed by the trusted master and encrypted for this worker, so an
unauthenticated sender cannot install anything. A replayed or older generation is ignored or
rejected, and the worker returns its usual signed receipt. Status requests carry the master's
signature, the addressed worker ID, a timestamp within two minutes and a single-use nonce. The
worker signs its report and binds it to that nonce. The listener never logs envelopes or reports.
Bind it to a private interface and restrict the port to the master with your network policy.
Plain HTTP is acceptable on an encrypted private network such as Tailscale because the payload
is already end-to-end encrypted; use HTTPS through a proxy when crossing other networks.

## Limit the logins a worker receives

By default a worker receives every login the master publishes. A service worker should hold
only what it uses. Give it an allowlist of providers or provider/profile pairs:

```sh
agentroute sync add voice voice-public.json --url http://100.64.0.5:8098 --accounts gpt/markster
```

The master then seals only those logins and their files for that worker. Other logins, API keys,
setup files and classifier keys never leave the master for it. Names match the providers in
`agentroute fleet`: `gpt`, `claude`, `grok`, `grok-api`, `gemini`, and the name of an API-key
backend such as `deepseek`. Adding the worker again without `--accounts` keeps its scope.
Use `--all-accounts` to widen it on purpose. The Logins column in `agentroute fleet` shows each
worker's scope.

## Fleet status

`agentroute fleet` (also `agentroute sync fleet`) on the master prints a colored overview. It lists each worker with its transport, last push state, last
successful sync and installed generation, followed by the published account readiness and
expiry. `--live` asks listener workers for a signed report: the installed generation, AgentRoute
version, account readiness and seven days of gateway usage per backend (requests, failures and
token counts). `--json` prints the same data for scripts.

Colors mark what needs attention. A worker that synced within 15 minutes is green, within an hour
yellow and later red. A login that expires in more than a day is green, within a day yellow and
within two hours red, because only the master can renew logins. Unavailable logins and failed
pushes are red, and each provider has its own color. Set `NO_COLOR=1` for plain text. Gateway usage contains counts only,
never prompts, outputs or credentials. It is stored on the worker in `gateway-usage.db`.

macOS uses a LaunchAgent and Linux uses a user systemd timer. `agentroute sync run` can also be supervised by another service manager. The master refreshes provider credentials before publication. When it returns from sleep, the next push catches workers up.

## Setup and worker state

Routing, model capabilities, prices and account choices travel in the snapshot. Loopback endpoints, local service settings, audit paths and chat history belong to the worker. Use the worker's local configuration or `sync trust --overrides` to supply its paths and endpoints. Normal launches supply native provider overrides without rewriting the worker’s Codex configuration. Existing native provider definitions and custom authentication headers are fixed for that launch; start a new native session to adopt those changes. Authorization bearer providers use an endpoint-bound token helper to reload renewed keys. Worker-local gateways and subscription bridges reload supported credentials at request boundaries. The receiver does not restart the app server or interrupt active turns.

Explicit setup files can be allowlisted:

```sh
agentroute sync extra skills/team/SKILL.md ./team/SKILL.md
```

They appear under `AGENTROUTE_FLEET_EXTRAS_DIR`. They are data: synchronization does not execute scripts, grant tool trust, overwrite a user's skills, or install binaries. Known provider credential stores must use their dedicated adapter rather than this file mapping.

Workers retain their own conversations, databases, runtime binaries, private node identity and local bridge authorization keys. The feature does not replicate the live app-server database or merge conversation history.

## Login lifetime

Codex/ChatGPT, Claude, Grok and Gemini adapters publish access credentials with their expiry, while only the master can refresh OAuth logins. Static configured API keys can be synchronized as well. Workers use cached access until its actual expiry, then report that a master update is needed. They cannot renew an expired token while the master is offline. Re-login on the master and the next push publishes fresh access.

File-backed Codex logins and direct macOS Codex Keychain logins are supported. Claude uses its named Keychain/file accounts. Encrypted OS-secret backends, other OS keyrings and provider-specific device identities without an adapter are reported unsupported. Vertex tokens require known expiry and an external master refresh source; copying a token does not create refresh authority. Generic custom-provider API keys and explicitly allowlisted setup files are supported.

Credential storage and automatic schedules currently target macOS and Linux, matching AgentRoute's supported installations. The last three owner-only snapshot generations are retained for bounded rollback; older generations are removed safely. Do not point unrelated applications at a numbered generation directory. Managed readers follow the current revision.

Use `sync status` to inspect revision receipts and account readiness without printing login material. Revoking a worker's transport access prevents future updates; provider-side revocation governs access already delivered to that worker.
