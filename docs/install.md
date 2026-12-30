# Install and update AgentRoute

Use the [release installer](../README.md#install) on macOS or Linux (ARM64 or x64).
It selects the archive for your platform and checks its SHA-256 digest before running
the included installer. You need [uv](https://docs.astral.sh/uv/getting-started/installation/),
`curl`, `tar`, either `sha256sum` or `shasum`, and a working Codex login for real turns.
Use a [source build](#build-from-source) for changes that haven’t shipped yet.

## Check the installation

Run the `source` command printed at the end of installation, or start a shell that
reads the updated startup file. In that shell, run these checks.

```sh
command -v codex
agentroute version
codex --version
agentroute doctor
agentroute test "Rename the Pay button to Pay now."
```

- **Path** — by default, `codex` resolves to `~/.agentroute/bin/codex`. If another
  alias or binary wins, check your shell startup file and PATH order.
- **Versions** — `agentroute version` identifies the router. `codex --version`
  identifies the underlying Codex release. Expect different numbers. Use
  [doctor](doctor.md) to check which runtime and hooks are active.
- **First turn** — `test` previews a route. To check a real request, launch
  `codex`, send `@smart Reply with ready.` and inspect `agentroute why` in another
  terminal. This uses your provider account.

The [release page](https://github.com/atiti/agent-router/releases/latest) has downloads
and checksums. To check a downloaded archive’s build provenance separately, substitute
its filename for `ARCHIVE` in `gh attestation verify ARCHIVE --repo atiti/agent-router`.

## What changes on disk

| Location | What the installer does |
| --- | --- |
| `~/.agentroute/` | Installs the router, launcher, patched Codex and Code Mode host. Stores configuration in `config.yaml` and records a build ID. |
| `~/.agentroute/bin/codex-stock` | Links to the previously active Codex binary when the installer finds one. The original executable stays in place. |
| `~/.codex/hooks.json` | Merges the submit and stop hooks. Setup asks Codex to trust those specific commands. |
| `~/.codex/config.toml` | Synchronizes the marked provider configuration. Keep any backup paths printed during setup. |
| `~/.codex/skills/` | Installs the `goal-checkpoint` skill. |
| Shell startup file | Adds a PATH line marked `# agentroute`. Release installs use `.zshrc` for zsh and `~/.profile` otherwise. The source installer targets `.zshrc`. |

If your shell skips that file, put `~/.agentroute/bin` first on PATH in the file
your shell actually reads. Both installers honor `ZDOTDIR` for zsh. `CODEX_HOME`
changes the Codex directory. `AGENTROUTE_HOME` changes the installation root, but
the generated PATH line assumes the default, so adjust it for a custom root.
`AGENTROUTE_CONFIG` and `AGENTROUTE_DATA_DIR` override configuration and data paths.

## Update an installed release

Save your work. Run `agentroute update`, restart routed sessions and run
`agentroute doctor`. The updater follows published releases. A newer version in
[the source changelog](../CHANGELOG.md) may still be awaiting distribution.

For a source installation, review your chosen revision and rerun its source
installer. **By default, the installer runs `agentroute setup` and turns model
switching back on**, even if you previously chose observation mode. If you only
want to record decisions, run `agentroute observe` again before resuming work.

If you use the official macOS app, fully quit and reopen it with
`agentroute desktop open`. A rebuilt copy has its own embedded runtime.
See [how to refresh that copy](desktop.md#update-an-existing-installation).

## Build from source

Install Git, [uv](https://docs.astral.sh/uv/getting-started/installation/), Rust/Cargo
and platform build tools. Keep at least 6 GiB free for a clean build. The current
source installer can use `rustup` to select the pinned toolchain.

```sh
git clone https://github.com/atiti/agent-router.git
cd agent-router
less scripts/install.sh
./scripts/install.sh
```

Follow [the installation checks](#check-the-installation) above. This activates the
build in your installation directory. For documentation or Python development,
[run the tests](../README.md#development) without installing a new Codex runtime.

The [installer](../scripts/install.sh) pins a reviewed Codex fork commit and checks
its upstream ancestry. It builds the CLI and Code Mode host from the same revision.
The older [v0.5.96 source installer](https://github.com/atiti/agent-router/blob/v0.5.96/scripts/install.sh)
also needs Node.js and npm for its packaged companion. See [runtime history](codex-fork.md)
for how these components fit together.

The default profile for source installs is `dev-small`. Packaged releases use
the optimized `release` profile. Set `AGENTROUTE_BUILD_PROFILE=release`
to optimize a source install as well. Only override
`AGENTROUTE_CODE_MODE_HOST` with a verified compatible executable.

On macOS, run source upgrades from an interactive login when a shared server is running.
A new ad-hoc signature can trigger a Keychain prompt when Codex looks up MCP credentials.
Before replacing the CLI, the installer runs `mcp list --json` with the installed and staged
binaries from the Codex home directory. Each check has 30 seconds. A timeout, failed check,
or missing previous OAuth connection stops the upgrade. Check the prompt and retry the
installer before restarting the shared server. Project-specific credentials can still require
approval when you reopen a conversation.

## Pause routing or remove it

To keep recording decisions without applying overrides, run `agentroute observe`.
Use `agentroute enable` to resume. To run the original executable, use `codex-stock`
if available. Both binaries can still read the same Codex configuration and hooks.

For permanent removal, save your work and stop routed clients and any optional
services you installed. Preserve any configuration and local audit history you need.
Compare the Codex files above with your backups and remove only AgentRoute’s hook
entries and provider block. Keep unrelated changes made since installation. Remove
the tagged PATH entry and any AgentRoute-specific skill or rebuilt app you no longer
use. Open a new shell and verify `command -v codex` before removing the installation
directory. [The uninstall script](../scripts/uninstall.sh) only prints reminders.

[Back to the quickstart](../README.md#try-it)
