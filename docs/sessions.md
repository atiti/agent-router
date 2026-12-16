# Shared Codex sessions

Use one Codex thread from your terminal and phone, or keep several tasks open
in a terminal workspace. Both options use AgentRoute's shared server on macOS
or Linux. If you only need one local chat, the [quickstart](../README.md) is enough.

- [Share a thread with your phone](#share-a-thread-with-your-phone)
- [Connect Desktop or change server settings](#connect-desktop)
- [Choose a terminal workspace](#choose-a-terminal-workspace) — [Zellij](#zellij) or [Herdr](#herdr)
- [Supervise local workers](#supervise-local-workers) — requires an external work tracker
- [Connect a trusted MCP client](session-bridge.md) — available in source after v0.5.96

## Share a thread with your phone

From a project directory, use the routed `codex` launcher. Finish any work in
the old standalone CLI or Desktop session and close it before resuming that
thread here. Only one server can write to a thread at a time.

```sh
agentroute server enable
agentroute server status
agentroute server pair
```

Enter the short-lived pairing code on your phone and select this host. Keep
the code private. Skip `pair` if you only want local clients.

Start `codex` in the project, or run `codex resume` and select an existing
thread. Open that same thread on your phone. A prompt you send from either
device should appear in both views. Closing the terminal leaves the server
running.

| If you see this | Try this |
| --- | --- |
| The thread is locked | Close the standalone process that still owns it, then run `codex resume` with the full thread ID. |
| Mobile shows a different chat or host | Close Desktop or disable its remote control if it occupies the host registration. Pair with the shared server, then reopen routed Desktop. |
| The server is down after a reboot | Start an interactive routed `codex` session or run `agentroute server start`. Check `agentroute server status` for local and mobile relay status. |
| A profile or provider override fails | Use a provider tag such as `@claude` in the prompt for a configured provider. For a separate local profile, disable shared attachment before relaunching. |

The server uses the patched runtime, hooks and provider credentials associated
with your `CODEX_HOME`. Different Codex homes have separate private Unix
sockets. Interactive `codex`, `codex resume` and `codex fork` attach to the
shared server. New threads use the current directory. Resuming or forking
keeps the saved directory unless you supply `--cd`. Explicit `--remote`
endpoints, `--no-daemon`, `codex exec` and utility commands bypass automatic
attachment.

## Connect Desktop

Relaunch [routed Desktop](desktop.md) after enabling shared mode. Its adapter
checks that the server started with the settings Desktop requests. If it
reports missing options, configure those options before starting the server.
For example, these settings enable the bundled app tools and code review.

```sh
agentroute server configure \
  --codex-config 'plugins.codex-app-tools@openai-bundled.mcp_servers.codex_app.enabled=true' \
  --codex-config 'plugins.code-review@openai-bundled.mcp_servers.code-review.enabled=true'
```

Use repeatable `--codex-config` options only for non-secret `key=value`
settings. If Desktop also requests the analytics default and you want to
enable it, run `agentroute server configure --analytics-default-enabled`.
Use `--no-analytics-default-enabled` to turn that setting off.

`configure` saves settings without restarting the server. After a binary or
startup change, finish work and close loaded sessions, then run
`agentroute server stop` followed by `agentroute server start`. A normal stop
refuses to interrupt loaded sessions. **`stop --force` can interrupt work.**
`agentroute server disable` changes future launches and leaves the current
server running.

To test a source checkout with two clients and a local mock model, use the
installed patched binary.

```sh
AGENTROUTE_TEST_CODEX_BINARY="$HOME/.agentroute/bin/codex-bin" \
  uv run pytest tests/test_shared_server.py
```

## Choose a terminal workspace

Install one terminal manager first. The command in the second column installs
the `ar` and `focus` shortcuts alongside AgentRoute. It selects which manager
those shortcuts control.

| For this layout | After installing the manager, run |
| --- | --- |
| [Zellij](https://zellij.dev/) 0.45.1+ with a live board and tiled chats | `agentroute zellij install` |
| [Herdr TUI](https://herdr.dev/tui/) with one tab per chat and a workspace per project group | `agentroute herdr install` |

Check `command -v ar` before continuing. Some systems also have an archive
utility called `ar`. If a shortcut conflicts, use `agentroute zellij` or
`agentroute herdr` followed by the subcommand, such as `agentroute herdr list`.
Switching shortcuts leaves existing sessions running. Close a chat's previous
client before moving between managers.

Run `ar` from a terminal to start or reuse the shared server, enable shared
attachment and enter the persistent workspace. To start a new workspace
without attaching, run `ar start --background`. From a shell in your project,
group the directory and open a named chat.

```sh
ar group set Billing "$PWD"
ar new --dir "$PWD" --name "Billing fix"
```

From another shell, find the chat and return to it.

```sh
ar list --namespace Billing
focus "Billing fix"
```

`focus` and `ar focus` jump to an existing pane. `ar open "Billing fix"`
also resumes the thread if its pane is closed. Listing and focusing leave
saved threads asleep.

`ar list` shows 30 recent threads plus all loaded threads. Use `--limit 100`
to widen the list or `--json` to see full IDs. Title and ID-prefix searches
cover the latest 100 threads plus loaded threads. Supply the full UUID for
older history. To narrow ambiguous results, use `--namespace Billing` or
`-n Billing` with `list`, `open` or `focus`. Repeat `-n` or use a
comma-separated list for several groups.

### Route projects into groups

A namespace is a named group of chats. Both managers use the `zellij` section
of `~/.agentroute/config.yaml`. Adapt the directory and Git origin below to
your project.

```yaml
zellij:
  default_namespace: Personal
  namespaces:
    Billing:
      project_roots:
        - ~/src/billing
      git_remotes:
        - github.com/example/billing-*
    Personal: {}
```

`ar group list` shows the configured groups and overrides. A directory
override wins, followed by the most specific configured root, then Git
origin rules. Built-in project detection and the default namespace handle
remaining matches. Run `ar group remove "$PWD"` to return the current root to
automatic routing. Overrides live in `~/.agentroute/zellij-project-groups.json`.

## Zellij

Open the **Sessions** tab with `focus board`. Run `ar board -n Billing`
for a filtered board. Alerts still cover other groups. Each group has a tab
where its open chats tile together.

| On the board | Action |
| --- | --- |
| **j/k** or arrows, then **Enter** | Select and open a chat or focus its pane. |
| **/** | Filter the list. |
| **m**, then **Tab** or **[** and **]** | Choose a destination group. **Enter** confirms, **Esc** cancels. |
| **t** | Cycle layouts on the selected chat's tab. |

The board distinguishes running, waiting for approval, waiting for input,
ready, error and saved threads. It puts recent work and requests for attention
near the top when it opens. Rows stay in place as status changes and new
threads appear at the end. A saved thread can still have a standalone writer.

With the example groups above, run `ar move "Billing fix" --tab Personal`
to move just one chat. Add
`--namespace` to narrow the source search. The first move may require Zellij's
**Change application state** permission for the pane mover. Moving an open
pane preserves the running process and writer lock. For a closed chat, the
new group takes effect on its next open. These choices override project rules
and persist in `~/.agentroute/zellij-chat-namespaces.json`. Group setup alone
leaves existing panes in place.

Zellij starts locked so Codex receives your keystrokes. Press **Ctrl-g** to
unlock. Use **Ctrl-t** then **h/l** to change tabs, **Ctrl-p** then **f** to
zoom, or **Ctrl-o** then **d** to detach without stopping work. **Ctrl-g**
locks controls again. Use `ar tile` to cycle layouts without restarting
commands. **Restoring an exited Zellij session with `ar` can rerun saved
commands automatically.** Only restore a workspace whose commands you trust.

In Ghostty on macOS, set `macos-option-as-alt = true` and use **Option+,**
and **Option+.** while unlocked to cycle layouts. To use brackets as aliases,
add these bindings to `~/Library/Application Support/com.mitchellh.ghostty/config.ghostty`.

```ini
keybind = alt+bracket_left=text:\x1b,
keybind = alt+bracket_right=text:\x1b.
```

With Overwatchr installed, `ar start` records the outer terminal for focus
and Stop hooks locate the exact pane through private `zellij-targets/` files.
Keep a board running for mid-turn approval and input alerts. It clears them
when work resumes. Your phone connects independently.

## Herdr

Use `ar` to attach to the `agentroute` session. Herdr shows each Codex
pane as working, idle or blocked. Press **Ctrl+B** then **Q** to detach and
leave processes running.

After a reboot, run `ar r` to restore and attach. If you disabled shared
attachment, run `agentroute server enable` first. For scripts, `ar restore`
restores without attaching and returns a nonzero exit code on pane errors.
Inspect each result for missing, moved or occupied panes. Existing clients
stay in place. On v0.5.96 a pane error can prevent attachment. Newer source
still attaches with a warning when you use `ar r` or `ar restore --attach`.

Herdr records the thread and original pane for `ar new`, `ar open`, bare
`codex` and `codex resume` with a thread UUID. Records are local to the
Herdr session and Codex home. Unnamed chats start as **New chat** so Codex
saves history before attachment. Other launches and in-client thread
switches rely on the Herdr integration's session report.

For an older running client, replace the four identifiers with its exact
values and leave this command running while you need status updates.

```sh
agentroute herdr bridge --thread UUID --pane PANE_ID --pid CODEX_PID --session SESSION
```

The bridge checks the foreground process on each poll and records the pane
for restoration. Restart the client to pick up changed pane environment
settings. The shared server can stay running. Status reporting failures do
not block Codex startup. To return to Zellij, run `agentroute zellij install`.

## Supervise local workers

**Optional integration for existing work trackers.** Ordinary Herdr chats
work without it. Team commands require [Herdr Core](https://herdr.dev/core)
(`hc`) and an external tracker at `~/workspace/tools/scripts/work_packets.py`.
The tracker groups work into packets, assigns items to sessions and records
evidence of completion. The generated [team prompts](../src/agentroute/herdr_team.py)
also name a specific approver for client communications. Review these
assumptions before using this integration outside its original environment.
The adapter launches local workers only.

### Start a supervisor and a reviewer

For a manually managed task, first claim the outcome in your tracker. Replace
`example`, `billing` and `review` with its namespace, packet and item IDs.
Prepare `lead.md` and `review.md` in your working directory with a bounded
task for each role. Run these commands with Herdr selected and running.

```sh
ar team init delivery --namespace example --packet billing --item review
ar team run delivery lead --role supervisor --dir "$PWD" --prompt-file lead.md
ar team run delivery reviewer --parent lead --dir "$PWD" --prompt-file review.md
ar team layout delivery
ar team status delivery
```

`init` checks the tracker and binds the team without claiming or completing
the item. Each member receives a brief and registers its Codex thread from
inside its first turn. For manual launches the coordinator retains the claim,
records checkpoints and decides completion. A supervisor can create bounded
child tasks with `--parent`. Workers do not delegate by default.

To select a route, add `--route '@claude @smart'` to `run` or `dispatch`.
For an exact configured model, use a selector such as
`--route '@grok @model:grok-4.7'`. Availability and policy checks still apply.
Omit `--route` for automatic routing. The launch specification includes the
route, task and directory. Changing them requires a new member.

Herdr Core hosts the processes separately from the TUI. Each member runs
routed Codex with `--no-daemon` and writable access to the private team
ledger and isolated Core directory. New workers drop inherited `NO_COLOR`
for terminal color detection. Running workers keep their environment until
resumed and can outlive their supervisor. Preserve the shared server's local
team state and Core session directories during recovery.

| Task | Command |
| --- | --- |
| List active workers and thread IDs | `ar team status delivery --role worker --state working` |
| Open or reuse an interactive viewer | `ar team view delivery reviewer` |
| Focus the existing viewer | `ar team focus delivery reviewer` |
| Attach directly from another shell | `ar team attach delivery reviewer` |
| Resume the supervisor's saved chat | `ar team resume delivery lead` |

The viewer forwards input, output and terminal size through a private PTY.
`Ctrl+\` detaches the viewer while the worker keeps running. To inspect
Core directly, read `core_session` from the local team file printed by
`ar team init` and substitute it in
`HC_SESSION=CORE_SESSION hc ls --label namespace=example --label role=worker`.

### Send a follow-up and verify receipt

```sh
ar team send delivery reviewer --message-id followup-1 --text 'Check the error path too.'
ar team messages delivery
```

The recipient runs `agentroute herdr team ack delivery followup-1` inside
its own Codex session. `submitted` records terminal submission. A separate
acknowledgment confirms receipt. Review the work before marking it complete.

Launches and messages record intent first. Repeating an identical launch or
a submitted message ID reconciles the existing attempt. Acknowledgments are
idempotent. For an unknown outcome, check messages, team status, the screen,
the tracker and Core's attempt label before retrying. `ar team resume` keeps
the claim, item, registered thread and attempt history without replaying the
original task. `ar restore` also restores recorded Core views. A stopped
member can resume only after Core confirms a restart and AgentRoute verifies
ownership.

### Dispatch ready items automatically

Use this path when workers should claim their own ready items. Select the
items explicitly. Replace `PANE_ID` with the supervisor pane and `tests`
with an authorized, unassigned tracker item.

```sh
ar team anchor delivery --pane PANE_ID
ar team dispatch delivery --dir "$PWD" --max-workers 3 --allow-item tests
```

This runs once. Repeat `--allow-item` for additional items and add `--watch`
to keep filling available slots. The limit includes all active claims in the
packet. Only ready `session` outcomes with completed dependencies qualify.
The tracker checks capacity, coordinator ownership and conflicting resources.
Each worker receives a claim and a fresh brief before work begins.
Uncertain claims and launches require manual reconciliation.

### Monitor and close workers

Run `ar team monitor delivery` for a single inspection without notifications.
For a detached monitor, run `ar team monitor-start delivery`. A lock permits
one monitor per team. Check its last inspection, alerts, PID and log path in
`ar team status delivery`. After reboot, verify the monitor is running.

For a foreground monitor with explicit thresholds in seconds, use this
instead of the detached monitor.

```sh
ar team monitor delivery --watch --notify --interval 30 --ack-after 300 --stale-after 900
```

The monitor checks idle, blocked and exited workers, unacknowledged
timestamped messages after five minutes, and stale output or overdue tracker
checkpoints after fifteen minutes. Fresh output cannot mask a missed
checkpoint. Alerts have a cooldown and pause while the supervisor needs
input. An explicit `agent_blocked` refusal is `rejected`. Timeouts remain
`unknown` without automatic resend. The monitor leaves approval, restarts
and reassignment to the operator.

A finished turn leaves the pane open. Check that the tracker item is `done`
and unassigned, every criterion has evidence, all seven delivery gates are
resolved and no operations remain pending or unknown. After the worker exits,
preview `ar team cleanup delivery reviewer`. Add `--apply` only to archive
the member and close its verified viewer pane. Repurposed panes, live
workers, history, packet bindings and receipts are preserved.

### Schedule maintenance on macOS

Preview with `agentroute maintenance run`. To apply checks at login and
every minute, run `agentroute maintenance install`. Inspect the latest tick
with `agentroute maintenance status`.

Maintenance starts the [wait daemon](event-waits.md) when needed. It can
recover a missing monitor when exactly one verified live supervisor team
is enrolled for the packet. Due handoffs reach the [supervisor inbox](supervisor-inbox.md).
Ordinary conversations that need follow-up are flagged for review.

For a [dashboard decision](dashboard.md), run
`agentroute maintenance receipt NAMESPACE PACKET ITEM REQUEST_ID` from
the intended Codex thread to check the current step, revision and recipient.
Outside Codex, the command provides local inspection only.
