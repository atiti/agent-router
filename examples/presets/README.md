# Developer or Business?

You’re debugging a checkout race when someone asks for a refund update.
Should that quick detour switch the model? Pick the preset that matches
how often you change tasks, whatever your job title.

| Preset | Good for | How it handles a lower tier |
| --- | --- | --- |
| [Developer](developer.yaml) | A long investigation with quick side questions | Waits for two consecutive lower-tier suggestions, even in a short thread. One quick check can cost more. |
| [Business](business.yaml) | Moving between research, status checks and customer replies | Can switch on the first suggestion at 90% confidence or higher, even in a long thread. A switch may require the new model to reread uncached context. |

Both presets leave your models, providers, permissions and upgrade rules alone.
Confidence is the router’s score for a decision.

## Run the demo

![Both presets debug a checkout race on Smart. For a refund check, Developer stays on Smart and Business moves to Fast.](../../assets/terminal-demo.svg)

From the repository root with [uv](https://docs.astral.sh/uv/) installed, run

```sh
uv run --locked examples/presets/preview.py
```

The [script](preview.py) starts with the bundled defaults in memory. It applies
each preset separately and passes the first decision’s tier into the second turn.
It uses local rules, skips the classifier and makes no model calls. It never
accesses an order, drafts a real reply or changes your configuration.

| Prompt | Developer | Business |
| --- | --- | --- |
| Debug the checkout race condition. | Smart | Smart |
| Check the refund status. Draft a reply. | Smart | Fast |

“Check the refund status” makes this a lookup. Developer holds Smart for one
more turn. Business allows Fast immediately. Try changing the second prompt
in `preview.py` to “Draft a reply.” Without the lookup, both can stay on Smart.

## Apply one preset

1. Back up your active config, normally `~/.agentroute/config.yaml`.
2. Open [developer.yaml](developer.yaml) or [business.yaml](business.yaml).
   These are **partial settings**. Copy only the two values under `routing.switching`
   into the matching section of your config. Keep the rest of the file intact.
3. Start a new routed session. Inspect the latest choice with `agentroute why`.
   Your classifier, policy, account and conversation can affect the outcome.
   Look for `TASK_STICKINESS` when AgentRoute holds the previous tier.

To undo the change or try the other preset, restore the original settings first.
The two files override different keys.

[How routing works](../../docs/routing.md) · [Back to AgentRoute](../../README.md)
