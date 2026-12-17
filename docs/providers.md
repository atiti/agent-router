# Connect a provider and switch models in Codex

Your existing Codex login is enough to start. Add a provider when you want to use another
account, put a particular task on a different model, or run a model locally.

**Check your CLI first.** Run `agentroute version`. The examples use the grouped commands
on `main`. If you installed v0.5.96, use [the equivalent commands below](#command-names-in-v0596).

## Choose where your work goes

| I want to use… | Set up | Start a Codex prompt with |
| --- | --- | --- |
| My existing ChatGPT plan | Sign in to Codex | `@gpt` |
| My Azure deployments | [Azure OpenAI API key](#azure-openai) | `@azure` |
| My DeepSeek account | [DeepSeek API key](#deepseek) | `@deepseek` |
| Claude | [Claude bridge](claude-bridge.md) · choose API billing or review the subscription caveat first | `@claude` or `@fable` |
| My Grok CLI subscription | [Sign in and install the Grok bridge](grok-bridge.md#subscription-login) | `@grok` |
| My xAI API credits | [Register the separate API bridge](grok-bridge.md#public-xai-api-key) | `@grok-api` |
| Ollama or a private gateway | [Register a Responses endpoint](#local-models-and-private-gateways) | `@ollama` or your chosen name |

[Gemini](gemini-bridge.md) is parked. The experimental bridge needs a Google API project
and OAuth setup. It has no default route and cannot use an Antigravity subscription.

**Before you switch**, make sure the destination may receive the conversation, including
earlier messages, code and tool results. The router and any local bridge run on
your machine. A remote answer model still receives context. An optional remote classifier
can also receive task data. Check `agentroute classifier status` if that matters for your work.

## Try a route before changing defaults

In a terminal, inspect the installed providers and simulate a decision with a sample prompt.

```sh
agentroute backend list
agentroute test "@gpt @smart explain why this retry can charge a card twice"
```

Read the first line as `TIER → MODEL via BACKEND/PROVIDER`. The model comes
before `via`. For example, `via gpt/openai` identifies the GPT backend and
its Codex provider.

The list checks local configuration and credential presence. The simulation
doesn’t run the answer model, but it can call an enabled classifier. Neither
check proves the provider will accept a request. Use a harmless example for
the first live turn.

After setting up a provider, open a fresh routed `codex` session. For example, with DeepSeek
enabled, enter these prompts one at a time **inside Codex**. These are live requests.

```text
@deepseek @smart How could two checkout retries create duplicate charges?
@gpt Turn that explanation into three test cases.
@auto Which test should I write first?
```

A provider tag stays in effect for follow-ups. Another provider tag switches the thread.
`@auto` clears the manual preference and follows your current routing policy. Subagents
can keep independent preferences. AgentRoute strips the routing tags before sending the
task to the answer model.

## DeepSeek

Make `DEEPSEEK_API_KEY` available in the shell that will launch Codex. The built-in
backend already has its endpoint and tier models.

```sh
agentroute backend enable deepseek
agentroute backend list
agentroute test "@deepseek @smart review this retry policy"
```

The fresh configuration assigns `deepseek-flash` to all four tiers, varying
effort from low to medium, high and max. AgentRoute also recognizes
`deepseek-v4-pro`. The bundled capability table marks Flash as supporting
`apply_patch` and V4 Pro as having no tool calling. Check `agentroute models`
before assigning work that requires file edits. A price entry alone cannot
confirm that a model is enabled or will accept your request.

## Azure OpenAI

Set `AZURE_OPENAI_API_KEY` in your launch environment. Replace the resource and deployment
names below with the names from your Azure account. A single deployment may fill several
tiers. Each flag takes a deployment name, which may differ from the model ID.

```sh
agentroute backend enable azure \
  --base-url https://YOUR-RESOURCE.openai.azure.com/openai/v1 \
  --fast-model YOUR_FAST_DEPLOYMENT \
  --normal-model YOUR_NORMAL_DEPLOYMENT \
  --smart-model YOUR_SMART_DEPLOYMENT \
  --max-model YOUR_MAX_DEPLOYMENT
agentroute backend list
agentroute test "@azure @normal summarize the failing test"
```

Some resources use `https://YOUR-RESOURCE.cognitiveservices.azure.com/openai/v1`.
Direct Azure requests use the `api-key` header. For a bearer-auth proxy, use the proxy's
`/v1` base URL and add `--api-key-header authorization`.

## Local models and private gateways

The examples here connect AgentRoute to an existing endpoint. To let another app send
requests **to AgentRoute**, see [serve the Responses gateway](gateway.md). Serving the
gateway requires a source build from main and is unavailable in v0.5.96.

Use an endpoint that accepts OpenAI **Responses API** requests. The base URL must end in
`/v1`. A Chat Completions-only server can serve as a compatible classifier through
`agentroute classifier enable`, but Codex needs Responses for execution.

For Ollama, start its local server and make sure the example model is available.
`ollama pull qwen3-coder:30b` downloads it if needed. Substitute a model that fits your machine.

```sh
agentroute backend add ollama \
  --base-url http://127.0.0.1:11434/v1 \
  --model qwen3-coder:30b \
  --display-name "Local Ollama"
agentroute test "@ollama fix the lint error"
```

For a private gateway, substitute your endpoint and models. Set `PRIVATE_GATEWAY_KEY`
privately in your environment. The `--api-key-env` argument takes the variable's **name**.

```sh
agentroute backend add private-gateway \
  --base-url https://models.example.com/v1 \
  --model fast-model \
  --smart-model reasoning-model \
  --api-key-env PRIVATE_GATEWAY_KEY
```

The backend name becomes a prompt tag, here `@private-gateway`. The base model covers
all four standard tiers unless a per-tier flag overrides it. Use `backend enable` to
change an existing mapping. The default `functions_and_apply_patch` profile sends function
tools and `apply_patch`. Use `--tool-compatibility full` only after checking how the server
handles Codex's custom tools.

### Keep a key across launches

For Azure, DeepSeek or a custom backend configured with a key variable, you can import
its value from the environment. This writes the secret to an owner-only file, normally
`~/.agentroute/backend-credentials.env`. Keep that file private. The key stays out of
the YAML configuration and Codex provider block. With the DeepSeek variable already set, run the following command.

```sh
agentroute backend import-credential deepseek DEEPSEEK_API_KEY
```

After a successful import you can `unset DEEPSEEK_API_KEY`. Claude and Grok use the
credential paths in their bridge guides.

## Change defaults or recover from a limit

Note the current mappings shown by `agentroute backend list` before making changes.
Choose **one** action at a time. These settings persist beyond the current conversation.

| Goal | Terminal command |
| --- | --- |
| Put only FAST work on DeepSeek | `agentroute backend route fast deepseek` |
| Use Azure for NORMAL work | `agentroute backend route normal azure` |
| Move all four standard tiers to a ready Azure backend | `agentroute backend default azure` |
| Return all four to GPT | `agentroute backend default gpt` |
| Disable DeepSeek and return tiers mapped to it to GPT | `agentroute backend disable deepseek` |

[YOLO](yolo-tier.md) has its own selection order. To switch only the current thread,
use a provider tag instead of changing defaults.

With [capacity checks enabled](usage.md#set-a-quota-policy-and-a-fallback), an unavailable
pinned route can block. Automatic routes
can use configured fallbacks. With capacity checks off, an unavailable ordinary backend
can fall back to GPT. Inspect the route notice before continuing. If a provider fails
mid-task, check what already ran before asking another provider to continue. AgentRoute
does not automatically replay the failed task across providers.

### What changes during a switch

Codex rebuilds the provider request session while retaining the thread and portable tool
history. When crossing a provider boundary, Codex filters out foreign opaque state,
including encrypted reasoning and compaction data. See [runtime behavior](runtime.md).
DeepSeek uses function tools and `apply_patch` because its Responses endpoint rejects
Codex's custom `exec` tool. Compatibility translation also applies to the isolated
automatic reviewer. Codex retains local sandbox and approval authority.

API backends normally use their FAST model at low effort for automatic approval reviews,
independent of the worker tier. The reviewer stays on the same backend. Check the
**Reviewer** column in `agentroute backend list` or specify `--review-model MODEL` when
adding or enabling a backend. Change it later with `agentroute backend review-model NAME MODEL`
(`default` resets it, and omitting MODEL shows the current one). Start a new session to pick it
up. AgentRoute writes the choice into the generated model catalog so Codex stops asking a
provider for the OpenAI-only `codex-auto-review` name. Guardian still enforces the local review
policy.

### Tune effort and roll out new settings

- **Effort.** The default `adaptive` policy lets the classifier choose reasoning separately
  from the model. Set `reasoning_effort_policy: tier_default` under `routing` to use the
  tier's configured effort over classifier or inherited effort. An explicit effort tag
  takes precedence, subject to the model's minimum.
- **New sessions.** Set top-level `launch_config` to the path of a complete configuration.
  Each ordinary `codex` launch selects that file once and exports `AGENTROUTE_CONFIG` for
  its hooks. Existing sessions keep their original configuration. The Codex home and audit
  directory stay the same. Relative paths resolve beside the original file.
- **Maintenance.** An explicit `AGENTROUTE_CONFIG` wins. Without it, configuration commands
  still edit the original file. Maintain the selected file separately. The launcher rejects
  missing targets, redirect chains and targets with shared-server ownership enabled.
  It leaves existing owners running.

## Command names in v0.5.96

Keep the same arguments and options after the command unless the table shows otherwise.
For example, on v0.5.96 run `agentroute backend-enable deepseek`, then `agentroute backend-status`.
Run `agentroute --help` to see which spelling your installation advertises.

| After `agentroute` on main | After `agentroute` on v0.5.96 |
| --- | --- |
| `backend list` | `backend-status` |
| `backend add`, `backend enable`, `backend disable` | `backend-add`, `backend-enable`, `backend-disable` |
| `backend route`, `backend default`, `backend sync` | `backend-route`, `backend-default`, `backend-sync` |
| `backend import-credential` | `backend-credential-import` |
| `classifier status`, `classifier enable` | `classifier-status`, `classifier-enable` |
| `classifier verify`, `classifier refresh`, `classifier disable` | `classifier-verify`, `classifier-refresh`, `classifier-disable` |
| `classifier use subscription` | `classifier-subscription-enable` |
| `classifier use jev`, `classifier use llm` | `classifier-jev-enable`, `classifier-llm-enable` |
| `classifier shadow report`, `classifier shadow disable` | `classifier-jev-shadow-report`, `classifier-jev-shadow-disable` |
| `claude …` | `bridge …` |
| `account list --provider claude` | `bridge profile status` |
| `account use NAME --provider claude` | `bridge profile use NAME` (same pattern for `add`, `login` and `remove`) |
| `grok …`, `gemini …`, `test`, `models` | Same names |
