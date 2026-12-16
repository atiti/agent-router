# What a routed turn sends and records

A routing decision answers “which model should handle this turn?” You need a
second piece of evidence to tell whether Codex applied it. The resulting token
receipt is a third, separate record.

## Check what ran

1. **Preview.** `agentroute test "Explain the checkout retry"` shows a proposed
   route. It has no live conversation history and creates no audit turn. It can
   call an enabled classifier. It never asks the answer model to do the task.
2. **Applied settings.** After a real turn, use `agentroute history`, then
   `agentroute why --decision-id 123` with its ID. Check whether Codex applied
   the requested backend, model and effort. A rejected or missing receipt leaves
   the proposed choice unconfirmed. Compare any provider-reported model with
   the applied model.
3. **Usage.** The Stop hook can associate returned token counters with the
   session and turn. `agentroute analytics --days 30` reports coverage. Old,
   interrupted or incomplete turns can lack receipts. See [how to read estimated
   costs](usage.md#read-the-cost-comparison) before comparing providers.

The percentage in `test` is the strength of the rule match or the classifier’s
own confidence. It does not predict whether a model will solve the bug. Use
[local outcome labels](routing.md#tune-routing-from-real-decisions) to evaluate
your own routes. A manual change on the next turn can reflect a new task.

## Where the data goes

| Component | What it sees |
| --- | --- |
| Local rules | Prompt, leading tags and selected context from the local transcript. Continuations can inherit an earlier task. |
| Optional classifier | Task text and, depending on settings, bounded conversation context. A remote classifier can be a different service from the answer provider. |
| Answer provider | The request Codex builds for the turn. This can include earlier messages, project instructions, code, images and tool results, even after a provider change. |
| AgentRoute audit database | A SHA-256 prompt hash by default, plus routing reasons, model choices, timing, outcome metadata and available usage records. |
| Codex and optional profilers | Codex has its own saved conversation history. Raw request profiling can capture prompts, responses and tool payloads on disk. |

The default `audit.store_prompts` and `audit.store_task_summary` settings are
both false. If enabled, summaries can include the first 160 characters of the
first line. Treat local audit records, diagnostic output and session identifiers
as private. Turning off [profiling](usage-profiling.md) leaves earlier traces
on disk. Use synthetic data when preparing a bug report.

Before sharing sensitive work with a provider, check the enabled backends,
fallbacks, active account and [classifier configuration](routing.md#add-an-optional-classifier).
A classifier can use a separate credential, model and effort. Local classification
can have a remote fallback. Recognized credential patterns may trigger a warning
or skip classification. They cannot guarantee that a request is safe to send.

## How Codex applies a route

The synchronous `UserPromptSubmit` hook returns settings including `model`,
`modelProvider` and `reasoningEffort`. The patched Codex runtime applies accepted
settings before the first step, removes recognized prefixes and uses the
destination model’s limits. Asynchronous hooks cannot change the turn settings.

Switching providers creates a new provider client session. Portable messages and
tool results can continue across that boundary. The runtime keeps provider-owned
reasoning and opaque compaction state scoped to their producer. Same-provider
continuations can keep signed reasoning where supported. This also matters when
resuming or forking threads.

Compaction may itself issue a provider request. The runtime routes before
automatic pre-turn compaction. Mixed histories use portable compaction where
possible. An opaque checkpoint can require going back to its original account.
See [checkpoint behavior by version](routing.md#when-codex-owns-a-checkpoint).

If a proxy balances requests over multiple deployments, it must preserve the
affinity of encrypted reasoning with the deployment that produced it. For
LiteLLM installations supporting this check, review the following setting with
the proxy operator.

```yaml
router_settings:
  enable_pre_call_checks: true
  optional_pre_call_checks:
    - encrypted_content_affinity
```

Tool translation depends on the backend. A function-compatible provider may
receive ordinary functions and `apply_patch`. Codex retains its local approvals
and sandbox. [Automatic review](routine-approvals.md) has its own restricted
tool surface and can use a different model.

## If a turn stalls or a selection changes

- **An explicit request was blocked.** Check model spelling, account access,
  capacity, policy limits and checkpoint ownership. An unknown model or an
  unavailable explicit route can stop a turn. Look up [quota behavior](usage.md#set-a-quota-policy-and-a-fallback).
- **The classifier was unavailable.** A stale remote catalog can return routing
  to local rules. The launcher tries to refresh it at startup. Check classifier
  status before requesting verification, which can make a real call.
- **The hook failed unexpectedly.** The hook can let Codex proceed with its
  original settings. Run [doctor](doctor.md) and check the applied route.
  A routing preference alone cannot enforce a data-access boundary.
- **A provider failed after a tool call.** Check what changed before retrying.
  Changing the provider for the next turn does not replay the failed operation.

For install provenance see [release and source builds](install.md).
For the implementation history see [maintaining the Codex fork](codex-fork.md).

[Back to the README](../README.md)
