# Releasing AgentRoute

AgentRoute releases patched open-source Codex binaries, the AgentRoute wheel, a Code Mode host
built from the same Codex source revision, checksums, and build-provenance attestations. They never
contain ChatGPT.app, credentials, user configuration, transcripts, or audit data.

For the upstream mirror, downstream development branch, and stable-release port workflow,
see [Maintaining the Codex fork](codex-fork.md).

## Release gate

1. Let CI pass, including the pinned commit-stack check and wheel-content check.
2. Run `scripts/check_upstream.sh <candidate-codex-tag>` and review every rebase conflict
   and the resulting `range-diff`. Update the immutable fork/upstream commit pins together.
   There is no separate Code Mode host version pin: the host is built from the same pinned source
   revision as the CLI. Keep upstream's real CLI version unchanged.
3. Test GPT subscription, Azure, and DeepSeek turns; a provider switch; a tool continuation; an
   automatic approval review; a subagent route; compaction; and a resumed mixed-provider session.
   When the bridge changed, also run `agentroute claude install`, `agentroute claude check`, and
   `agentroute claude status` on a clean profile, and confirm `agentroute doctor` reports the bridge row as PASS on
   both macOS (LaunchAgent) and Linux (`systemd --user`).
4. Run `agentroute desktop rebuild` from the available official app, verify the route banner in
   Desktop, and verify mobile remote connection against the routed app-server.
5. Confirm the bundled Desktop entrypoint launches the same routed runtime as the local AgentRoute
   binary. The official frontend may be on a different release line; rebuild should warn and
   continue by default, so exercise Desktop and mobile-remote behavior rather than treating
   matching version strings as a protocol guarantee.
6. Update the AgentRoute version and changelog and commit. When the runtime pin, installer or
   release workflow changed since the last published release, dry-run the four platform builds first
   with `gh workflow run release.yml --ref <branch>`. A branch run uploads and publishes nothing.
7. Tag `vX.Y.Z`.

Pushing a release tag on a commit already on `main` creates a draft GitHub Release. Each
platform job uploads its archive and checksum directly to the draft. The publish job checks the
four archives against their checksums and workflow attestations before publishing. A retry can
replace files on the draft. Published releases are immutable. The workflow does not use Actions
artifacts or the Actions cache for release builds.

Consumers can verify an archive with `gh attestation verify ARCHIVE --repo atiti/agent-router` in
addition to the checksum enforced by the installer.

## Apple signing

Public macOS release builds fail closed without signing secrets. Configure these Actions secrets:

- `MACOS_CERTIFICATE_P12_BASE64`: base64-encoded Developer ID Application `.p12`
- `MACOS_CERTIFICATE_PASSWORD`: `.p12` password
- `MACOS_CODESIGN_IDENTITY`: exact Developer ID Application identity
- `APPLE_ID`: Apple developer account email
- `APPLE_TEAM_ID`: Apple Developer team identifier
- `APPLE_APP_SPECIFIC_PASSWORD`: app-specific password used by `notarytool`

These names intentionally match Overwatchr's signing setup. Do not tag a public release until all
six are present. Each macOS matrix job imports the certificate into an ephemeral keychain, signs
both native binaries with hardened runtime and a secure timestamp, submits their CDHashes for Apple
notarization, and requires strict Developer ID signature verification and accepted notarization.
The payload contains standalone command-line executables, so validation does not use `spctl`'s
app-bundle assessment, which can reject valid CLI tools as not being apps. Ad-hoc signatures remain appropriate for
local source builds, but are deliberately rejected by the release artifact builder because a
downloaded ad-hoc binary can be blocked by macOS Gatekeeper.

The Desktop app itself is always created locally from the user's official installation. Users may
choose an ad-hoc signature or their own Apple identity with `agentroute desktop install
--signing-identity ...`.

## Rollback

GitHub releases are immutable and older assets remain downloadable. The local installer preserves
the original `codex` as `codex-stock`; Desktop rebuilds preserve timestamped app backups under
`~/.agentroute/backups/desktop/`. Use `agentroute desktop rollback` for the Desktop app, or download
and install a prior release asset for the CLI.
