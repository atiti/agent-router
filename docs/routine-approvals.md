# Routine approvals

AgentRoute can add command prefixes to Codex’s allow rules. Review the list
below before installing. Matching commands may run outside the sandbox without
another prompt. Some prefixes let an agent register or cancel waits, record a
decision about a wait, acknowledge reports or send team messages.

Check the active configuration first.

```sh
agentroute approvals status
```

If these permissions fit your workflow, run `agentroute approvals install`.
It writes a managed block to `$CODEX_HOME/rules/default.rules`, preserving rules
outside that block. New sessions pick up the change. To remove the whole managed
block, including any extras, run `agentroute approvals uninstall`.

## What is allowed

| Group | Commands |
|---|---|
| GitHub reads | `gh pr view/checks/list/diff/status`, `gh run view/list`, `gh issue view/list/status`, `gh repo view`, `gh release view/list`, `gh workflow view/list`, `gh search`, `gh auth status` |
| Work packets | `agentroute packet-read --namespace NAMESPACE startup/status/next/execution/brief/audit/claims` requires the external tracker at `~/workspace/tools/scripts/work_packets.py` |
| GitHub REST reads | `agentroute gh-get PATH [--jq EXPR] [--paginate]`, which always sends `GET` |
| AgentRoute reads | `history`, `why`, `version`, `analytics`, `audit-report`, `stats`, `models`, `classifier status`, `commands`, `approvals status/explain`, `herdr list` |
| Waits | `agentroute wait pr/run/file/timer/event/packet/list/show/stats/resolve/cancel` |
| Team ledger | `agentroute herdr team status/messages/inbox/inbox-ack/ack/send`, also through the venv Python |
| Output filters | `head`, `tail`, `wc`, `cut`, `jq`, `grep` |

On v0.5.96, the classifier prefix is `agentroute classifier-status` and
`agentroute commands` is unavailable. The current source supports both classifier
spellings. Run `agentroute approvals status` after updating. If `current` is false,
review the changes before running `agentroute approvals install` again.

The managed block leaves other rules in place. The installer removes its legacy `work_packets.py` blanket extra because that prefix also allowed mutations.

Everything else stays reviewed unless another existing rule allows it, including `gh api`, merges, comments, workflow dispatch, pushes,
`agentroute wake`, `wait url`, `wait command`, `wait fire`, and launching or cleaning up workers.
Filters that can write a file or run a program (`sort`, `sed`, `awk`, `rg`, `xargs`, `tee`) are
left out on purpose.

`--extra` adds a command prefix. Additional arguments can still match the rule.
For `python3`, the next word must be the absolute path of an existing script.
Check what that script can do with different arguments before allowing it.

## Write commands so the rules can match

`agentroute approvals explain` checks a command against the allow prefixes it can
read from `default.rules`. These constructs can prevent a match.

| Construct | Example | Write instead |
|---|---|---|
| `~` | `python3 ~/workspace/tools/x.py` | the absolute path |
| Redirection | `gh pr view 179 2>&1` | drop the redirection |
| Variables, `$(...)` | `gh pr view $PR` | the literal value |
| Unquoted `# * ? [ ] { } ^ \` | `agentroute wait pr owner/repo#179` | `'owner/repo#179'` or `owner/repo 179` |
| Environment prefix | `GH_PAGER=cat gh pr view 179` | drop the prefix |
| Unlisted segment | `gh pr view 179 \| python3 -c ...` | use `--jq`, or a listed filter |

Pipes, `&&`, `||` and `;` are fine when every segment is covered. To check a line:

```sh
agentroute approvals explain "gh pr checks 179 | head -20"
```

The result predicts a match and flags likely problems. Codex applies the active
approval policy when the command runs.
