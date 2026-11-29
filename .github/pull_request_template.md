## Summary

- What changes?
- Why is this the smallest safe solution?
- Does it require a native Codex change? If so, link the approved issue and explain why it cannot
  live in AgentRoute ([native change policy](https://github.com/atiti/agent-router/blob/main/docs/codex-fork.md#native-change-policy)).

## Validation

- [ ] `uv run pytest`
- [ ] `uv run ruff check .`
- [ ] Relevant shell scripts pass `sh -n`
- [ ] Routing/provider boundary behavior was tested when applicable
- [ ] Documentation and changelog were updated when user-visible behavior changed

## Safety and privacy

- [ ] No credentials, raw prompts, transcripts, customer data, or generated local state are included
- [ ] Failure behavior remains explicit and fail-open/fail-closed boundaries are preserved
- [ ] Codex patch changes were validated against the pinned upstream commit
