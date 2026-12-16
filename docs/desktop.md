# Use AgentRoute with Codex Desktop on macOS

[Install the CLI first](../README.md#install). Then choose how you want to open
Desktop. Most people can use the official signed app.

| What you want | First launch | After a CLI update |
| --- | --- | --- |
| Keep the official app and its macOS identity | `agentroute desktop open` | Quit and run `agentroute desktop open` again |
| Keep a separate app with an embedded runtime | [Install a routed copy](#install-a-routed-copy) | Quit both apps and [rebuild the copy](#update-an-existing-installation) |

## Open the official signed app

Save your work. Fully quit the official app and any routed copy. Closing a window
can leave the app running with the previous engine.

```sh
agentroute desktop open
```

This sets `CODEX_CLI_PATH` to the installed AgentRoute launcher for this launch.
It leaves the app bundle and signature intact. The default source is
`/Applications/ChatGPT.app`. Pass `--source /path/to/App.app` if yours is elsewhere.
Use `--runtime` only to select another AgentRoute launcher. To go back to the
ordinary launch, quit the app fully and open it normally.

Grant browser and computer-use permissions in the app you actually run. A separate
terminal session does not inherit the Desktop chat’s browser authorization.
See [browser profile bindings](browser-profiles.md) and the
[official browser documentation](https://learn.chatgpt.com/docs/browser).

## Confirm routing works

In a **new Desktop turn**, send `@smart Reply with ready.` This is a real
provider request. Then check the corresponding turn in your terminal.

```sh
agentroute history
agentroute why
```

If another session has worked since then, run `agentroute why --decision-id 123`
with the correct ID from history. Look for an applied route and check the backend
and model. A banner or a successful Stop hook alone cannot confirm the switch.
[Understand missing receipts](runtime.md#check-what-ran).

## Install a routed copy

Use this option if you want to launch a separate app directly. The builder copies
the official app, replaces its CLI entrypoints, signs the copy locally and checks
the embedded runtime and Code Mode host. It supports legacy and nested CLI layouts.
It leaves the source app intact. Quit both apps first.

```sh
agentroute desktop install
agentroute desktop status
open -a /Applications/ChatGPT-Routed.app
```

The copy has its own local signature. Features that require the official identity
can behave differently. The builder preserves valid Developer ID signatures on
the embedded CLI and companion. It signs unsigned or ad-hoc binaries locally.

Inspect `Destination Matches Runtime`, the destination build ID and the
`Routed Binary Version`. For a current copy the match should be `True`, with the
same binary version and build ID. The source app’s version can differ. This
destination check applies only to a separate copy. Use an actual turn to verify
the engine of a running app.

## Update an existing installation

<a name="upgrade-an-existing-installation"></a>
For a [published installation](install.md#update-an-installed-release), quit
both apps and run `agentroute update`. For a source build, rerun the installer
from your chosen revision. Then run `agentroute doctor`.

- **Official app** — use `agentroute desktop open` and check a new turn.
- **Routed copy** — update the embedded runtime with the commands below.

```sh
agentroute desktop rebuild
agentroute desktop status
open -a /Applications/ChatGPT-Routed.app
```

A rebuild backs up the previous copy under `~/.agentroute/backups/desktop/`.
If you chose a custom source or destination, pass the same paths to status
and rebuild. Verify your normal workflow after opening the app, including
[phone access](sessions.md#share-a-thread-with-your-phone) if you use it.

## Troubleshooting

- **No route or invalid hook JSON.** Check `agentroute doctor` and quit both
  apps. They share a bundle ID, so a running app can intercept an open request.
  Relaunch using the chosen method. Rebuild only if you use a separate copy.
- **Unknown source version.** Inspect the source CLI path from `desktop status`.
  Run that executable with `--version` to see whether it is missing or fails to start.
- **Version warning.** Different release lines warn by default. Pass
  `--strict-version-match` to install or rebuild to make that warning blocking.
  A passing build verifies startup, including an app-server help check. Test
  your own Desktop workflow separately.
- **Restore a routed copy.** Fully quit both apps. If a backup exists, use
  `agentroute desktop rollback` to restore the most recent copy.

## Claude and usage profiling

For [Claude setup](claude-bridge.md), check your credential type and the command
names for your version. For [context profiling](usage-profiling.md), restart
Desktop after enabling capture. Raw traces can include code, prompts and tool
output. Leave profiling off unless you need it.

[Back to the README](../README.md)
