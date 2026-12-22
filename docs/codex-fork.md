# Maintaining the Codex fork

The downstream fork is [atiti/codex](https://github.com/atiti/codex).
It tracks [openai/codex](https://github.com/openai/codex). To see the revision
built by this checkout, check `AGENTROUTE_CODEX_COMMIT` and
`AGENTROUTE_CODEX_UPSTREAM` in [the source installer](../scripts/install.sh).
The port notes below record history. For an installed runtime, check
[doctor](doctor.md) and [how a turn is applied](runtime.md).

## Native change policy

AgentRoute ships a pinned Codex fork, and every downstream line must be carried across each upstream
release. A fork that drifts far from upstream makes every port slow and risky, so native changes are
a last resort. This policy applies equally to human contributors and to coding agents.

1. **Solve it outside Codex first.** Prefer AgentRoute (routing hook, wait daemon, launcher, bridges,
   configuration, provider catalogs, doctor) or Codex extension points (hooks, config, MCP, app-server
   protocol). A native pull request must explain why the problem cannot be solved there.
2. **Upstream first.** If the behavior is an upstream bug or gap, open it against `openai/codex`.
   A downstream patch may bridge the gap, but it is removed once upstream fixes it.
3. **Proposal before code for anything substantial.** Native changes above roughly 200 changed lines,
   or any change to the sampling loop, compaction, session/thread lifecycle or history handling, need
   an issue approved by the maintainer before implementation starts. Agents must not open native pull
   requests for unapproved changes.
4. **Plug in, don't weave in.** Put new behavior in its own module behind a configuration flag or
   capability, with thin call sites in upstream code. Avoid edits spread across core loops. Keep each
   patch independently revertible.
5. **Reproduce on a release.** Bug reports and fixes must reproduce on the latest official AgentRoute
   release (not a locally patched or privately built runtime) and include the output of
   `agentroute doctor --fingerprint`.
6. **Measure the cost.** Every native pull request states its line count, the upstream files it
   touches, and the expected rebase risk. Features that only some environments need stay out of the
   fork unless they can be isolated and switched off.
7. **Limit open work.** At most two open native pull requests per contributor at a time. Fixes are
   batched into planned releases rather than released one by one.

The maintainer may decline any native change that fails these criteria, even when it is correct and
tested. A declined change can often be reworked as an AgentRoute-level feature.

## Branch ownership

- `main`: pristine upstream mirror. No AgentRoute commits or release-version rewrites.
- `agentroute`: downstream development branch. Rebase our changes onto a reviewed `main`
  update; tracking a branch does not automatically incorporate its commits.
- `agentroute-release-<version>`: stable-release ports, based on the exact upstream release
  commit. Upstream `main` can be substantially ahead of a stable release.
- `archive/main-before-agentroute-2026-09-25`: preserved old fork main at
  `140cde7376247ae3c6e3cf3792f01c995cb7023a`, including its two remote-session commits.

On September 25, the fork main was synchronized to upstream commit
`d7b07d45517a793acfba4cbf8de697d723cceb46`. The initial synchronization required an
exact-SHA force-with-lease after verifying the archive because the old main had diverged.
Future normal main updates must fast-forward; unexpected divergence is a stop condition.

## Safe update cycle

For a normal clone with `origin` pointing to the fork and `upstream` to OpenAI:

```sh
git fetch upstream main --tags
git fetch origin
git switch main
git merge --ff-only upstream/main
git push origin main
git switch agentroute
git branch archive/agentroute-before-update
git rebase main
# Review conflicts, run focused tests, and validate routing and provider state.
git push --force-with-lease origin agentroute
```

Use a unique archive branch name for each update. Rebase only with a clean worktree, and
coordinate before rewriting a shared development branch. Never force-push `main` as part of
routine synchronization. A stable release port should start from its release tag instead of
following unreleased `main` commits.

Some existing source-build checkouts use `origin` for OpenAI and `fork` for `atiti/codex`.
Check `git remote -v` before using the example commands. If a local `agentroute` branch
tracks `fork/main` with rebase-on-pull enabled, push explicitly with
`git push fork HEAD:agentroute`; do not rely on an implicit push destination when the
tracked branch and development branch have different names.

## Release boundary

The fork is the authoritative source for new builds. `scripts/install.sh` pins the exact
downstream commit, its upstream ancestor, and the Code Mode host built from that same revision.
It uses a separate `src/codex-stack` checkout and refuses dirty source trees. The older
`src/codex` checkout is preserved. Legacy packaged patches remain available only for their
old exact upstream base; they are not applied on top of the new fork stack.

Do not change the pin, publish a release, or replace an installed binary merely because a
rebase completed. Record the exact source/build identity and follow
[the release gate](releasing.md). The scheduled compatibility check now rebases the ordered
stack into a fresh worktree; it never installs or publishes a release automatically.

The 0.157.0 candidate is `00c972ed5d6ff6499317fd41b7f23605b8e6850d`
(`rust-v0.157.0`). It is separate from the newer mirrored main. The initial port is not a
release until its compilation, regression checks, and runtime smoke tests pass.

## Ordered 0.157 stack and subsequent ports

`agentroute-stack-0.157` is the reviewable 20-commit stack, ending at
`c6833a2bc48776d002da147bbccf62529878c1c5`. The current installer pin
`0d2fa6eb996cf0b643e9ed993cf3d8e925fbc5cb` adds the Azure Direct
`access_programs` guard on top of that stack. Its final tree is the
validated initial port plus the TUI status-line fix that keeps the routed
model and provider visible when a route notice omits the effort field, and the
status-row fix that lets a routed provider's streamed limit family appear in
`/status` while Codex families stay owned by the account read, with the API-side
contract test that pins the routed header family. The final stack commit removes Codex identity
claims from the request copy sent to every provider while keeping saved session
instructions unchanged. The earlier history remains available as
`archive/agentroute-0.157-before-split-2026-09-25`; no published branch was rewritten
to produce the split stack.

Commits separate lockfiles, protocol ownership, hook contracts, generated schemas,
provider capabilities, request-state normalization, turn activation, pre-compaction
routing, compaction, child routing, tool adaptation, reviewer fallback, hook runtime,
tracing, TUI presentation, history recovery, and documentation. Apply the entire
ordered stack: neighboring API-definition and caller commits are not independently
buildable releases. Do not squash it into one routing patch.

After fetching the next release tag, prepare a new candidate without modifying the
working installation or published branches:

```sh
python3 scripts/codex_stack.py /path/to/codex \
  --base 00c972ed5d6ff6499317fd41b7f23605b8e6850d \
  --tip 0d2fa6eb996cf0b643e9ed993cf3d8e925fbc5cb \
  --onto rust-vNEXT \
  --branch agentroute-port-NEXT \
  --worktree /path/to/new-candidate
```

The helper resolves refs to commits, validates ancestry, requires a new branch and
worktree, enables Git's conflict-resolution reuse, and prints a `range-diff` command.
Conflicts remain in that isolated worktree for review. It never pushes or installs.
After resolving, keep each fix with its relevant feature using fixup/autosquash in
the unpublished candidate. Compare the old and new stacks with `range-diff` before
publishing a new versioned branch.

Validate the complete stack with formatting, `cargo check -p codex-cli`, focused
core/hook/TUI regressions, a CLI build, a version-matched Code Mode host smoke test,
and live provider tests. A green rebase alone does not establish runtime compatibility.
Keep the previous installed binary until candidate validation passes.

The local test entry point is `codex-0157`, installed separately from `codex` with
its matching host under `~/.agentroute/candidates/codex-0.157`. It uses the same
Codex home, hooks, provider credentials, and account routing. It is a test build,
not a public signed/notarized release; the normal CLI and Desktop remain intact.

## Desktop 0.158 port (AgentRoute 0.5.57)

The release pin is `e17c80b71da526e083043c9a0055cbe9b9279376` on
`codex/desktop-0158-runtime`, based on the exact Desktop release
`0d9c7cbfa6cf1489f55a8a9542b75ddd2c061807` (`rust-v0.158.0-alpha.2.1`).
All 24 routing-stack commits were ported. The substantive conflict preserves
upstream's inherited agent-control initialization and downstream's isolated reviewer
credentials. Lockfile workspace versions now match upstream; child spawning imports
the upstream AgentControl trait. The native CLI version is unchanged.

## Goal routing (runtime v48)

Development source pins `af578870da6c605a5d9f5648d295d7769668070b`
(`codex/goal-routing`), based on the v47 Desktop-compatible fork.

The `/goal` command stores an objective and starts autonomous work. Its internal
continuations previously bypassed `UserPromptSubmit`, so they inherited whichever
model the task already used. The goal-aware runtime supplies the persisted objective
and goal ID to AgentRoute before sampling.

- The first autonomous turn classifies the objective using the configured classifier
  (including hosted JEV), with the usual rule and capability checks.
- Editing the objective or replacing the goal triggers a fresh classification.
- Later continuations reuse the active route tier, backend, and reasoning effort;
  they do not pay for another objective classification. This state survives restart.
- Capacity checks still run every turn. Reusing a route does not bypass quotas.
- Objective tags apply on activation. A later explicit prompt such as `@normal continue`
  or `@claude @smart continue` changes the active route for subsequent continuations.

For example, set `/goal @smart Implement the migration and verify rollback` to opt
into SMART immediately, or omit the tag to classify the objective automatically.
The goal payload is routing metadata, not an extra user message in the model history.

`agentroute history --limit 10` lists routing decisions; `agentroute explain <ID>`
shows the goal ID and `classify_objective` or `continuation` mode. Each goal turn's
stored selection receipt also includes the objective hash.
The continuity table stores the hash rather than an additional copy of the objective.
This requires both the goal-aware fork and companion AgentRoute hook; installing only
one side does not enable objective classification. AgentRoute 0.5.58/runtime v49
includes both.

## Stable 0.159.2 port (AgentRoute 0.5.58)

The release pin is `550d7b423e57a2d4a60f72302c25e8f7051f44cf` on
`agentroute-release-0.159.2`, based on OpenAI's stable `rust-v0.159.2`
(`ff6aec96948b70d94983af2641a6b67c94faeff5`). The port retains the 26
ordered routing commits and repairs upstream changes to provider session state,
Guardian review, and input metadata. Its native CLI version and Code Mode host
are both 0.159.2.


## Stable 0.160.0 port (AgentRoute 0.5.63 / runtime v50)

The release pin is `2385f6b58e3d380f10d5f2d8d5d13d4c65ef1021` on
`agentroute-release-0.160.0`, based on `rust-v0.160.0`
(`a956835d020762cb2b570053af06f643a11c0ecc`). All 27 existing patch commits
were replayed; range-diff showed only changed upstream context for the TUI patch.
Native Codex and the official Code Mode host both use 0.160.0.

The stack also includes upstream attachment reverse lookup (#50083 and #50094),
regenerated protocol exports, workspace lock alignment, and a shared raw trace
budget. The quota lock is held until the file write completes, and pruning uses
the same lock to reconcile the budget. Trace errors remain best-effort diagnostics.

Validation: 849 tests across rollout-trace, state, thread-store and app-server
protocol; focused routed-provider core tests; scoped Clippy; schema regeneration
including the Python SDK using Python 3.12; required Bazel lock refresh.

## Stable 0.162.0 candidate (AgentRoute 0.5.68 / runtime v55)

The candidate pin is `883f0082c7bdc5e4e83772435daebf0e912d3e09` on
`codex/agentroute-stable-0.162.0`, based on OpenAI's stable `rust-v0.162.0`
(`c1382380de69521303b416720a52f42d51af6248`). It carries the downstream routing,
provider-state, Guardian, shared-owner, and Code Mode stack, with a compatibility
commit for the 0.162 API and lockfile changes. Encrypted state remains scoped to its
owning provider during resume and compaction; Daybreak Blue receives its required
access program after routing selects the model.

The release fixes also preserve same-provider signed Claude and Fable reasoning with
its item IDs across multiple thinking blocks, apply provider ownership filtering to
standalone local compaction, and carry tool compatibility and approval-review settings
through remote thread configuration.

AgentRoute writes the signed-reasoning compatibility value only after the installed
runtime receipt reports provider-routing v54 or newer. Older runtimes keep the existing
function-and-apply-patch mode until the routed runtime is upgraded and providers are
synchronized again.

The signed reasoning envelope is capped at 6,000 decoded bytes and about 8,022 wire
characters including its prefix. It stays intact because its signature covers the exact
block; even a one-token-per-character estimate remains below the 10,000-token context
item ceiling.

Native Codex and the official Code Mode host use 0.162.0. The companion shared-server
bootstrap raises only its child's open-file soft limit, to at most 8192 within the
inherited hard limit. It does not change machine or parent limits.

Validation completed: schema regeneration, formatting, scoped Clippy, and focused tests
covering multi-block reasoning replay, local compaction after a provider switch, and
remote-config roundtrips. The broader 5,545-test
local package run had prompt-sensitive snapshot changes and timeout failures under the
local desktop test environment; those snapshots were not accepted. Exact-head macOS/Linux
CI remains the publication gate. The temporary build tree was isolated outside the user
Codex home. Mac is the primary release target and Linux is secondary.

This candidate is separate from the active installation. The locally authorized CLI and
Desktop replacement will occur after exact-head CI passes. Full live provider and
Desktop acceptance remains part of the release gate before a public tag is published.

## Goal completion review (AgentRoute 0.5.70 / runtime v56)

The release pin is `1c1c4c0496cfa2c3356189fdc7d3780093fbe93a` on
`agentroute-release-0.162.0`, still based on OpenAI's stable `rust-v0.162.0`
(`c1382380de69521303b416720a52f42d51af6248`). It adds the Goal completion reviewer
as separate modules in the goal extension and core (`goal_completion_review.rs`,
`ext/goal/src/completion_review.rs`) so upstream merges touch few existing files. The
reviewer runs read-only on the active provider and model, and the latest bounded verdict
is persisted with the goal.

CI note: Bazel tests on the fork fail on tests this change does not touch (stale TUI and
core snapshots already failing on the 0.162.0 port base, plus one live-model flake in the
Python SDK job). The Goal extension tests pass locally.


## Stable 0.163.0 port with memory budgets (runtime v61)

The runtime is based on the exact official `rust-v0.163.0` commit
`83086188ae0614bd882818ff1aa23f3194962012`, with the existing routed provider,
compaction, task-coordination, and completion-review integrations carried forward.
Native Codex and the official Code Mode host both use 0.163.0.

Large terminal tool results and dynamic arguments spill to shared temporary files above
64 KiB. Compact rendering retains a bounded preview and expanded output reads the exact
saved text. Replay event payloads are bounded at 8 MiB per thread. Optional exact diff
tracking stops above 1 MiB per file, 16 MiB retained contents, or 4 MiB aggregate diff;
committed edits and saved history remain available. Invalid tracking releases baselines.

The port adapts cross-provider history normalization to upstream's new foreground/background
compaction installation and shared child-spawn APIs. It includes the fixed ZIP 9.0.5 dependency
and masks extracted Unix privilege bits. Runtime installation requires final-head CI and
focused acceptance; an already running process keeps its loaded binary until restarted.

## Stable 0.165 port (AgentRoute 0.5.79)

The runtime is based on exact upstream `rust-v0.165.0`
(`360319d8dee62d87e2d59fc0c21805d79519cfed`). The inherited fork port,
completion hardening, ordinary-prompt progress review, provider context fixes, and
compatibility follow-ups remain separate commits on the release branch. Older
release branches retain their original history.

State database migrations 60–63 shipped in the 0.163 fork remain unchanged. The
new attached-parent migration is 64. Official upstream 0.165 databases are recognized
only by exact migration checksums and rekeyed atomically before normal migration;
unknown, dirty, or conflicting records fail without ledger mutation. Existing data
and receipts are preserved. The shipped fork can reopen this canonical ledger.
Unpatched official upstream uses different migration numbering and requires its
pre-upgrade database backup to roll back. Test upgrades on disposable copies first.

Progress review works for ordinary long-running prompts and explicit Goals. See
[progress-review.md](progress-review.md) for activation and limitations.

## Stable 0.171.0 port

The downstream runtime is based on upstream `rust-v0.171.0`
(`ccf9be8cc458bd6b8336fe84d68d8893f2691a5e`) and pins
`13eeefb06002a222554d244ece034a3f87c9fd65`. The reviewed net port preserves
the prior 0.167 fork features; its original branch history remains available.
Mixed-provider histories use portable compaction. A foreign or unknown opaque
checkpoint is blocked before transmission; recover an owned checkpoint using the
original provider and the explicit plaintext compaction procedure in the fork.

## Stable 0.172.0 port

The runtime descends from upstream `rust-v0.172.0` at `3d86e43b075adeba2193ec5c22ac92f55afd82e6`. Routed turns that require provider-state isolation use portable foreground compaction and avoid speculative opaque checkpoints. The matching Code Mode host uses gRPC, which the installer verifies by opening a session and executing JavaScript.

## TUI wait-status cache (runtime v73)

The TUI shows AgentRoute wait state in its status line and terminal title. It used to read and parse
`~/.agentroute/state/waits/waits.json` on the UI thread before every frame while a turn ran, so a
large registry pinned each active TUI at a full core and delayed keyboard input. The runtime pins
atiti/codex#58 (`5c3a817d50`), which caches the status per thread by the file's identity, checks it at
most once per second and re-parses only when the file changes. AgentRoute also archives finished
waits so the registry stays small.

## Provider image limit (runtime v74)

Some providers reject requests above a fixed image count (Azure: 50 per request), which stopped
screenshot-heavy threads. The runtime pins atiti/codex#55 (`e64d808afe`): every request is checked
against the provider's `max_input_images` before sending, and an over-limit history is compacted with
older images replaced by a text notice while the original attachments stay in the saved transcript.
Older checkpoint images use at most 80% of the cap. AgentRoute sets `max_input_images = 50` for
Azure-backed providers (by host or name); set `max_input_images` on any backend to override it.

## Lazy MCP refresh and tool-namespace recovery (runtime v75)

- atiti/codex#69 (`5e24f62c2b`): a credential renewal (token refresh) only marks each session's MCP
  runtime dirty; sessions rebuild when they next use tools. Previously every loaded session rebuilt its
  MCP runtime and tool catalog at once on each renewal, briefly costing gigabytes on servers with many
  threads. Login, logout and account switches still refresh eagerly.
- atiti/codex#61 (`b6f132bcf8`): conversations containing legacy Claude-bridge tool calls without a
  namespace are repaired in the outbound request when an earlier declaration identifies the namespace
  uniquely, so strict Responses providers no longer reject them. Saved history is unchanged. New calls
  keep their namespace through the bridge (agent-router#278).

## Azure assistant history (runtime v77)

The pin moves from `36baa512d3` to `5300120d25` for atiti/codex#70, contributed by Ivan. Azure
Responses accepts only `output_text` in assistant messages, but Codex keeps some harness notices,
such as the task-overlap notice, as assistant `input_text`. Once a conversation held one, every
later Azure turn failed with HTTP 400 `invalid_value`, which stopped four Herdr reviews. The
outgoing request copy now converts that content to `output_text` and sets a completed status.
Saved history is unchanged and other providers are unaffected. The change is 93 lines in
`core/src/client.rs` and its test, behind the Azure provider check.


## Stable 0.177.2 port

The runtime uses the exact upstream `rust-v0.177.2` commit
`50f488a05be806686c5a512dd32044d8ded0b3ac`. Runtime v81 and the Code Mode host are
built from fork commit `5811cbadcda7f3276d0d7e1574750f9b29f4ba37`. The package retains Codex's upstream version.

Runtime v81 selects the automatic approval reviewer from the active provider, so switching
providers no longer conflicts with a reviewer tied to the previous one. It saves a keychain record
of which account produced each compaction summary; older summaries are never assigned to an account.

Runtime v80 drops saved reasoning settings that the destination model does not support, so a
session can continue after switching models. With `persistent` effort it uses the highest effort
the model lists.

Runtime v79 recognizes LiteLLM's confirmed context overflow envelope and attempts one
plaintext summarizing compaction within the current model step before retrying it.
Recovery requires a fresh nonempty summary and an unchanged history snapshot; it keeps
tool results and audio in the compactor request and stops if that request cannot fit.
Repeated overflow and failed compaction terminate without replaying the user's turn.
Compact session-start hooks run before retrying, and realtime transcript persistence is
ordered with checkpoint publication so accepted input survives restart. Deployment
context limits remain explicit provider settings; this patch does not infer them from
gateway addresses. The approved design and validation are recorded in issue #347.

This port uses upstream's Guardian runtime, Persistent reasoning mode, retained-image
compaction, hook context limits, search lifecycle, MCP attribution and SQLite migration
handling. AgentRoute's reviewer account fallback and GitHub evidence policy remain as
small additions to the upstream reviewer. The fork retains provider routing, portable
compaction, goal progress checks and quota continuation where upstream has no equivalent.

Live provider changes capture the provider and account with each request's model settings.
A progress review can change the next request without pending user input; that request is
sent to the captured backend. Trusted destination safety settings are checked before
compatibility normalization, and same-provider updates preserve the selected OAuth profile.

GPT-6.3 Astra is available to the new native harness. Configure an explicit GPT YOLO target
as `gpt-6.3-astra` with `ultra` effort after refreshing the selected ChatGPT account's catalog.
Persistent mode is supplied by upstream and remains subject to the account/model catalog.
