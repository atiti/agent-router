import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentroute import codex_patch, shared_server
from agentroute.codex_patch import install_binary, install_source_binary, patch_path, patch_paths


def test_native_patch_is_packaged():
    content = "\n".join(path.read_text() for path in patch_paths())

    assert "reasoningEffort" in content
    assert '"ultra" => ReasoningEffortConfig::Ultra' in content
    assert "settings_updated" in content
    assert "UserPromptSubmit" in content
    assert "MODEL ROUTE" in content
    assert "routeMessage" in content
    assert "routed_turn_model" in content
    assert "history_cell::new_agentroute_route_event(message)" in content
    assert "Keep routing notices out of the warning channel" in content
    assert "AgentRouteNoticeHistoryCell" in content
    assert "agentroute_route_notices_are_transcript_cells_not_warnings" in content
    assert 'notification.item_id.starts_with("agentroute-route-")' in content
    assert "Color::Magenta" in content
    assert "Color::Green" in content
    assert "Color::Yellow" in content
    assert "Color::Cyan" in content
    assert "modelProvider" in content
    assert "apply_routed_turn_settings" in content
    assert "new_session_for_provider" in content
    assert "TurnInput::InterAgentCommunication" in content
    assert "ToolCompatibility::FunctionsAndApplyPatch" in content
    assert "provider_tool_compatibility_preserves_admitted_safety_authority" in content
    assert "guardian review session could not disable incompatible" in content
    assert "fn normalize_prompt_for_provider" not in content
    assert "compaction_survives_same_provider_but_not_provider_or_account_switch" in content
    assert "let mut model_info = destination.clone();" in content
    assert "openai_prompt_drops_third_party_plaintext_reasoning" in content
    assert "compatible_third_party_provider_drops_encrypted_provider_state" in content
    assert "final_request_boundary_drops_third_party_encrypted_state" in content
    assert "normalize_response_items_for_provider(" in content
    assert "self.strip_unattributed_provider_state" in content
    assert "guardian_review_session_config_uses_routed_turn_provider" in content
    assert "compatibility: Option<ToolCompatibility>" in content
    assert "Some(tool_compatibility)," in content
    assert "if let Some((_, tool_compatibility, _)) = requested_provider.as_ref()" in content
    assert "routed_parent_config.model_provider = provider.info().clone()" in content
    assert "approval_review_model" in content
    assert "config.model_provider.tool_compatibility" in content
    assert "stripPromptPrefixBytes" in content
    assert "stripProviderState" in content
    assert "new_session_for_mixed_provider_history" in content
    assert "Route the turn before pre-sampling compaction" in content
    assert "inspect_input_hooks(&sess, &turn_context, &input).await" in content
    assert "model_info_for_provider_compatibility" in content
    assert "new_turn_reapplies_provider_tool_compatibility_after_model_resolution" in content
    assert "new_turn_without_provider_tool_compatibility_preserves_fallback_metadata" in content
    assert "direct_provider_compatibility_hides_code_mode_exec" in content
    assert "client_session: &mut ModelClientSession" in content
    assert "run_inline_auto_compact_task" in content
    assert "request_step_context" in content
    assert "skip_previous_model_compact" in content
    assert "model_provider_id" in content
    assert "foreign_provider_state_ids" in content
    assert "history_has_foreign_provider_state" in content
    assert "Keep routing notices out of the warning channel" in content
    assert "MessagePhase::Commentary" in content
    assert "emit_turn_item_completed" in content
    assert "model never receives it as prompt context" in content
    assert "routing_prompt" in content
    assert "Some(args.task_name.clone())" in content
    assert "routing_inherited_model_provider" in content
    assert "routing_requested_backend" in content
    assert "routing_model_explicit" in content
    assert "make_inter_agent_input_portable_for_provider" not in content
    assert "cross_provider_inter_agent_input_converts_payload_to_plaintext" not in content
    assert 'DEFAULT_MULTI_AGENT_V2_TOOL_NAMESPACE: &str = "agentroute_collaboration"' in content
    assert "spawn_agent_tool_v2_requires_task_name_and_lists_visible_models" in content
    assert "namespace == DEFAULT_MULTI_AGENT_V2_TOOL_NAMESPACE" in content
    assert '"spawn_agent" | "send_message" | "followup_task"' in content
    assert "message.encrypted = None;" in content
    assert "plaintext_v2_custom_namespace_calls_are_redacted_without_encryption_metadata" in content
    assert "encrypted_v2_collaboration_calls_remain_encrypted" in content
    assert "reserved_collaboration_calls_without_metadata_remain_provider_managed" in content
    assert "multi_agent_v2_reserved_namespace_message_schemas_are_encrypted" in content
    assert ".is_none_or(Vec::is_empty)" in content
    assert "plaintext_communication_renders_exact_task_for_cross_provider_delivery" in content
    assert "Payload:\\nReply with exactly: deepseek child ok" in content
    assert "provider_capabilities" in content
    assert ".namespace_tools" in content
    assert 'format!("functions.{namespace}.spawn_agent")' in content
    assert '"functions.collaboration.spawn_agent".to_string()' in content
    assert "fn tool_dispatch_payload(payload: &ToolPayload, source: &ToolCallSource)" in content
    assert "matches!(source, ToolCallSource::DirectPlaintextMessage)" in content
    assert 'arguments: "{}".to_string()' in content
    assert "ToolDispatchPayload::Function" in content
    assert "AgentMessageMetadata" in content
    assert "communication_id: Some(agent_message_id(tool_call_id))" in content
    assert "fn agent_message_id(tool_call_id: &str) -> String" in content
    assert 'format!("amsg_{tool_call_id}")' in content
    assert "sanitize_inference_request" in content
    assert "inference_trace_redacts_only_plaintext_collaboration_messages" in content
    assert '"backend".to_string()' not in content
    assert "+    backend: Option<String>," not in content
    assert "properties.keys().map(String::as_str).collect::<Vec<_>>()" in content
    assert '!properties.contains_key("routing_prompt")' in content
    assert "response_input_serialization_excludes_ephemeral_routing_prompt" in content
    assert "encrypted_subagent_input_uses_ephemeral_routing_prompt" in content
    assert "encrypted_communication_keeps_ephemeral_routing_prompt_in_memory" in content
    # App-server quota polling is propagated into each live thread so the local hook
    # makes a safe decision without a network call on every user turn.
    assert "ordinary_usage_allowed" in content
    assert "capacity_snapshot" in content
    assert "record_ordinary_usage_allowed" in content
    assert "account/rateLimits/read" in content
    continuation_test = (
        "mixed_provider_history_preserves_destination_reasoning_across_tool_continuations"
    )
    assert continuation_test in content
    assert "AgentRouteApplicationReceipt" in content
    assert '"agentroute_application"' in content
    assert "MODEL ROUTE NOT APPLIED" in content


def test_primary_patch_path_is_backwards_compatible():
    assert patch_path() == patch_paths()[0]


def test_release_metadata_uses_current_version_and_runtime():
    root = Path(__file__).parents[1]
    package = (root / "pyproject.toml").read_text(encoding="utf-8")
    lock = (root / "uv.lock").read_text(encoding="utf-8")
    public_api = (root / "src/agentroute/__init__.py").read_text(encoding="utf-8")
    installer = (root / "scripts/install.sh").read_text(encoding="utf-8")
    doctor = (root / "src/agentroute/doctor.py").read_text(encoding="utf-8")
    ci = (root / ".github/workflows/ci.yml").read_text(encoding="utf-8")

    version = re.search(r'^version = "([^"]+)"$', package, re.MULTILINE).group(1)
    assert f'version = "{version}"' in lock
    assert f'__version__ = "{version}"' in public_api
    assert "provider-routing-v81" in installer
    assert 'EXPECTED_RUNTIME_REVISION = "provider-routing-v81"' in doctor
    assert "5811cbadcda7f3276d0d7e1574750f9b29f4ba37" in installer
    assert "./scripts/check_upstream.sh" in ci


def test_installer_preserves_dirty_source_before_upstream_upgrade(tmp_path):
    origin = tmp_path / "origin"
    source = tmp_path / "codex"
    origin.mkdir()

    def git(cwd, *args):
        return subprocess.check_output(
            ["git", "-C", str(cwd), *args], text=True, stderr=subprocess.STDOUT
        ).strip()

    git(origin, "init")
    git(origin, "config", "user.name", "Test")
    git(origin, "config", "user.email", "test@example.invalid")
    (origin / "source.rs").write_text("old upstream\n")
    git(origin, "add", ".")
    git(origin, "commit", "-m", "old")
    old = git(origin, "rev-parse", "HEAD")
    (origin / "source.rs").write_text("new upstream\n")
    git(origin, "commit", "-am", "new")
    new = git(origin, "rev-parse", "HEAD")
    git(tmp_path, "clone", str(origin), str(source))
    git(source, "checkout", "--detach", old)
    git(source, "config", "user.name", "Test")
    git(source, "config", "user.email", "test@example.invalid")
    (source / "source.rs").write_text("old AgentRoute patches\n")
    git(source, "add", "source.rs")
    (source / "source.rs").write_text("additional local edits\n")
    (source / "local-note.txt").write_text("preserve untracked work\n")
    installer = (Path(__file__).parents[1] / "scripts/install.sh").read_text()
    start = installer.index("# A pristine, immutable fork revision")
    end = installer.index("# End immutable source preparation.", start)
    env = {
        **os.environ,
        "AGENTROUTE_CODEX_SOURCE": str(source),
        "AGENTROUTE_CODEX_COMMIT": new,
        "AGENTROUTE_CODEX_UPSTREAM": old,
        "AGENTROUTE_CODEX_REPOSITORY": str(origin),
    }
    dirty = subprocess.run(
        ["sh", "-eu", "-c", installer[start:end]], env=env, capture_output=True, text=True
    )
    assert dirty.returncode != 0
    assert "dirty" in dirty.stderr
    assert git(source, "rev-parse", "HEAD") == old
    assert (source / "source.rs").read_text() == "additional local edits\n"
    assert (source / "local-note.txt").read_text() == "preserve untracked work\n"
    assert git(source, "show", ":source.rs") == "old AgentRoute patches"
    git(source, "add", ".")
    git(source, "commit", "-m", "preserved local work")
    subprocess.run(
        ["sh", "-eu", "-c", installer[start:end]],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert git(source, "rev-parse", "HEAD") == new
    assert git(source, "status", "--porcelain") == ""


def test_installer_prepares_fresh_clone_at_pinned_revision(tmp_path):
    origin = tmp_path / "origin"
    source = tmp_path / "codex"
    origin.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(origin), *args], text=True, stderr=subprocess.STDOUT
        ).strip()

    git("init")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (origin / "source.rs").write_text("pinned source\n")
    git("add", ".")
    git("commit", "-m", "pinned")
    pinned = git("rev-parse", "HEAD")
    (origin / "source.rs").write_text("newer default branch\n")
    git("commit", "-am", "newer")
    installer = (Path(__file__).parents[1] / "scripts/install.sh").read_text()
    start = installer.index('if [ ! -d "$AGENTROUTE_CODEX_SOURCE/.git" ]; then')
    end = installer.index("# End immutable source preparation.", start)
    env = {
        **os.environ,
        "AGENTROUTE_CODEX_SOURCE": str(source),
        "AGENTROUTE_CODEX_COMMIT": pinned,
        "AGENTROUTE_CODEX_UPSTREAM": pinned,
        "AGENTROUTE_CODEX_REPOSITORY": str(origin),
    }
    subprocess.run(
        ["sh", "-eu", "-c", installer[start:end]],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert (source / "source.rs").read_text() == "pinned source\n"
    assert (
        subprocess.check_output(["git", "-C", str(source), "status", "--porcelain"], text=True)
        == ""
    )


def test_install_binary_atomically_replaces_destination(tmp_path, monkeypatch):
    source = tmp_path / "source"
    destination = tmp_path / "bin" / "codex-bin"
    source.write_bytes(b"new binary")
    destination.parent.mkdir()
    destination.write_bytes(b"old binary")
    replacements: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def record_replace(staged: Path, installed: Path) -> None:
        assert staged.parent == destination.parent
        assert staged.read_bytes() == b"new binary"
        assert installed.read_bytes() == b"old binary"
        replacements.append((staged, installed))
        real_replace(staged, installed)

    monkeypatch.setattr("agentroute.codex_patch.os.replace", record_replace)

    install_binary(source, destination)

    assert replacements
    assert destination.read_bytes() == b"new binary"
    assert destination.stat().st_mode & 0o111


@pytest.fixture
def shared_macos_upgrade(tmp_path, monkeypatch):
    installed = tmp_path / "codex-bin"
    installed.write_text("current")
    staged = tmp_path / "codex-agentroute-staged"
    staged.write_text("candidate")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(codex_patch, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(shared_server, "_metadata", lambda: {"binary": str(installed.resolve())})
    monkeypatch.setattr(shared_server, "_owns_process", lambda owner: True)
    return installed, staged


@pytest.mark.parametrize("result", ["timeout", "denied", "invalid", "error", "authorized"])
def test_source_upgrade_requires_shared_mcp_access(
    shared_macos_upgrade, monkeypatch, capsys, result
):
    installed, staged = shared_macos_upgrade
    checked = []

    def discover(args, **options):
        executable = Path(args[0])
        checked.append(executable)
        assert installed.read_text() == "current"
        assert args[1:] == ["mcp", "list", "--json"]
        assert options["cwd"] == installed.parent
        assert options["stderr"] == subprocess.DEVNULL
        assert options["stdin"] == subprocess.DEVNULL
        assert options["timeout"] == 30
        assert options["check"]
        if executable == staged:
            if result == "timeout":
                raise subprocess.TimeoutExpired(args, 30, output=b"private-config")
            if result == "error":
                raise subprocess.CalledProcessError(1, args, output=b"private-config")
            if result == "invalid":
                return subprocess.CompletedProcess(args, 0, stdout=b"private-config")
            if result == "denied":
                return subprocess.CompletedProcess(
                    args, 0, stdout=b'[{"name":"private-config","auth_status":"not_logged_in"}]'
                )
        return subprocess.CompletedProcess(
            args, 0, stdout=b'[{"name":"private-config","auth_status":"o_auth"}]'
        )

    monkeypatch.setattr(subprocess, "run", discover)
    if result == "authorized":
        install_source_binary(staged, installed)
        assert installed.read_text() == "candidate"
    else:
        with pytest.raises(RuntimeError, match="MCP") as failure:
            install_source_binary(staged, installed)
        assert "private-config" not in str(failure.value)
        assert installed.read_text() == "current"
    assert checked == [installed, staged]
    out, err = capsys.readouterr()
    assert "private-config" not in out + err


def test_source_install_without_running_owner_skips_mcp(shared_macos_upgrade, monkeypatch):
    installed, staged = shared_macos_upgrade
    monkeypatch.setattr(shared_server, "_owns_process", lambda owner: False)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected auth check"))
    install_source_binary(staged, installed)
    assert installed.read_text() == "candidate"


def test_installer_enables_code_mode_and_signs_macos_binary():
    installer = (Path(__file__).parents[1] / "scripts" / "install.sh").read_text()
    launcher = (Path(__file__).parents[1] / "src/agentroute/launcher.py").read_text()

    assert '"features.code_mode=true"' in launcher
    assert '"features.code_mode_host=true"' in launcher
    assert "codex-code-mode-host" in installer
    assert "AGENTROUTE_CODE_MODE_HOST_VERSION" not in installer
    assert "npm pack" not in installer
    assert 'set -- "$@" -p codex-code-mode-host --bin codex-code-mode-host' in installer
    assert "Use the companion from the same immutable revision as the CLI." in installer
    assert "RUSTY_V8_MIRROR=" not in installer
    packaged_launcher = (Path(__file__).parents[1] / "packaging" / "codex-launcher").read_text()
    assert "classifier refresh" in packaged_launcher
    assert 'cp "$AGENTROUTE_PROJECT_ROOT/packaging/codex-launcher"' in installer
    assert "codesign --force --deep --sign -" in installer
    assert "codesign --verify --deep --strict" in installer
    assert '"$AGENTROUTE_STAGED_CODEX" --version' in installer
    assert "codex-code-mode-host.entitlements.plist" in installer
    assert "code_mode_smoke.py" in installer
    assert "agentroute-codex-build.XXXXXX" in installer
    assert "trap cleanup_build EXIT HUP INT TERM" in installer
    assert "codex-provider-provenance.patch" not in installer
    assert "provider-routing-v81" in installer
    assert "--locked --profile" in installer
    assert 'AR="${AR:-/usr/bin/ar}"' in installer
    assert 'RANLIB="${RANLIB:-/usr/bin/ranlib}"' in installer
    assert 'AGENTROUTE_CODEX_STAGED_PATH="$AGENTROUTE_STAGED_CODEX"' in installer
    assert 'Path(os.environ["AGENTROUTE_CODEX_DEST_PATH"])' in installer
    assert "install_source_binary(" in installer
    assert "reset --hard" not in installer
    assert "AGENTROUTE_PATCHES" not in installer
    assert "https://github.com/atiti/codex.git" in installer
    assert "routed_turn_model_provider" in "\n".join(path.read_text() for path in patch_paths())
    assert "model_with_provider_display_name" in "\n".join(
        path.read_text() for path in patch_paths()
    )
    assert "reviewerFallbackProfiles" in "\n".join(path.read_text() for path in patch_paths())
    assert "ReviewerFallbackReady" in "\n".join(path.read_text() for path in patch_paths())
    assert "APPROVAL REVIEWER FALLBACK" in "\n".join(path.read_text() for path in patch_paths())
    assert "0.155.0-alpha.2.6" in "\n".join(path.read_text() for path in patch_paths())
    assert "Recover interrupted custom calls in debug builds too." in "\n".join(
        path.read_text() for path in patch_paths()
    )
    same_host_guard = (
        'AGENTROUTE_SOURCE_CODE_MODE_HOST" != "$AGENTROUTE_BIN_DIR/codex-code-mode-host'
    )
    assert same_host_guard in installer


def test_installer_bootstraps_checkout_toolchain_without_active_toolchain(tmp_path):
    root = Path(__file__).parents[1]
    installer = (root / "scripts/install.sh").read_text()
    start = installer.index("        if command -v rustup >/dev/null 2>&1; then")
    end = installer.index("\n    )", start)
    (tmp_path / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.99.1"\n')
    binary = tmp_path / "bin"
    binary.mkdir()
    rustup = binary / "rustup"
    rustup.write_text(
        "#!/bin/sh\n"
        'if [ "$1" != run ] || [ "$2" != --install ] || [ "$3" != 1.99.1 ]; then exit 42; fi\n'
        'printf "%s\\n" "$@" > "$RECEIPT"\n'
    )
    rustup.chmod(0o755)
    receipt = tmp_path / "receipt"
    env = {
        **os.environ,
        "PATH": str(binary) + os.pathsep + os.environ["PATH"],
        "RECEIPT": str(receipt),
        "AGENTROUTE_BUILD_PROFILE": "dev-small",
    }
    subprocess.run(
        ["sh", "-eu", "-c", installer[start:end], "install", "-p", "codex-cli", "--bin", "codex"],
        cwd=tmp_path,
        env=env,
        check=True,
    )
    assert receipt.read_text().splitlines() == [
        "run",
        "--install",
        "1.99.1",
        "cargo",
        "build",
        "--locked",
        "--profile",
        "dev-small",
        "-p",
        "codex-cli",
        "--bin",
        "codex",
    ]


@pytest.mark.parametrize(
    ("profile", "directory"),
    [
        ("dev", "debug"),
        ("test", "debug"),
        ("release", "release"),
        ("bench", "release"),
        ("dev-small", "dev-small"),
    ],
)
def test_installer_resolves_cargo_profile_artifact_directory(tmp_path, profile, directory):
    installer = (Path(__file__).parents[1] / "scripts/install.sh").read_text()
    start = installer.index("AGENTROUTE_BUILD_PROFILE=${AGENTROUTE_BUILD_PROFILE:-dev-small}")
    end = installer.index("AGENTROUTE_CODEX_COMMIT=", start)
    env = {**os.environ, "AGENTROUTE_BUILD_PROFILE": profile}
    result = subprocess.check_output(
        ["sh", "-eu", "-c", installer[start:end] + '\nprintf "%s" "$AGENTROUTE_ARTIFACT_DIR"'],
        env=env,
        text=True,
    )
    assert result == directory


def test_installer_stages_dev_profile_binaries_from_debug(tmp_path):
    installer = (Path(__file__).parents[1] / "scripts/install.sh").read_text()
    mapping_start = installer.index(
        "AGENTROUTE_BUILD_PROFILE=${AGENTROUTE_BUILD_PROFILE:-dev-small}"
    )
    mapping_end = installer.index("AGENTROUTE_CODEX_COMMIT=", mapping_start)
    stage_start = installer.index(
        '    if [ -z "$AGENTROUTE_SOURCE_CODE_MODE_HOST" ]; then\n'
        '        AGENTROUTE_SOURCE_CODE_MODE_HOST='
    )
    stage_end = installer.index('    if [ "${AGENTROUTE_KEEP_BUILD:-0}" != 1 ]; then', stage_start)
    home = tmp_path / "home"
    target = tmp_path / "target"
    (home / "bin").mkdir(parents=True)
    (home / "venv/bin").mkdir(parents=True)
    (target / "debug").mkdir(parents=True)
    python = home / "venv/bin/python"
    python.write_text(
        '#!/bin/sh\ncp "$AGENTROUTE_CODEX_STAGED_PATH" "$AGENTROUTE_CODEX_DEST_PATH"\n'
    )
    python.chmod(0o755)
    for name in ("codex", "codex-code-mode-host"):
        binary = target / "debug" / name
        binary.write_text(f"#!/bin/sh\n# {name} fixture\nexit 0\n")
        binary.chmod(0o755)
    tools = tmp_path / "tools"
    tools.mkdir()
    uname = tools / "uname"
    uname.write_text("#!/bin/sh\necho Linux\n")
    uname.chmod(0o755)
    env = {
        **os.environ,
        "PATH": str(tools) + os.pathsep + os.environ["PATH"],
        "AGENTROUTE_BUILD_PROFILE": "dev",
        "AGENTROUTE_HOME_DIR": str(home),
        "AGENTROUTE_BIN_DIR": str(home / "bin"),
        "AGENTROUTE_CODEX_TARGET": str(target),
        "AGENTROUTE_SOURCE_CODE_MODE_HOST": "",
        "AGENTROUTE_BUILD_ID": "fixture",
        "AGENTROUTE_BUILD_ID_FILE": str(home / "build-id"),
    }
    subprocess.run(
        [
            "sh",
            "-eu",
            "-c",
            installer[mapping_start:mapping_end] + installer[stage_start:stage_end],
        ],
        env=env,
        check=True,
    )
    assert (home / "bin/codex-bin").read_text() == (target / "debug/codex").read_text()
    assert (home / "bin/codex-code-mode-host").read_text() == (
        target / "debug/codex-code-mode-host"
    ).read_text()
    assert (home / "build-id").read_text() == "fixture\n"
