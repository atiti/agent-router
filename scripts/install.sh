#!/bin/sh
set -eu

AGENTROUTE_PROJECT_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
AGENTROUTE_HOME_DIR=${AGENTROUTE_HOME:-"$HOME/.agentroute"}
AGENTROUTE_BIN_DIR="$AGENTROUTE_HOME_DIR/bin"
AGENTROUTE_CODEX_SOURCE="$AGENTROUTE_HOME_DIR/src/codex-stack"
AGENTROUTE_TEMP_BUILD=
if [ -z "${AGENTROUTE_CODEX_TARGET:-}" ]; then
    AGENTROUTE_TEMP_BUILD=$(mktemp -d "${TMPDIR:-/tmp}/agentroute-codex-build.XXXXXX")
    AGENTROUTE_CODEX_TARGET="$AGENTROUTE_TEMP_BUILD"
fi
cleanup_build() {
    if [ -n "$AGENTROUTE_TEMP_BUILD" ] && [ "${AGENTROUTE_KEEP_BUILD:-0}" != 1 ]; then
        rm -rf "$AGENTROUTE_TEMP_BUILD"
    fi
}
trap cleanup_build EXIT HUP INT TERM
AGENTROUTE_BUILD_PROFILE=${AGENTROUTE_BUILD_PROFILE:-dev-small}
# Debug assertions make the runtime skip the system keychain for compaction
# ownership records and accept a test-only directory in its place.
export CARGO_PROFILE_DEV_SMALL_DEBUG_ASSERTIONS=false
# Cargo's built-in profiles use directory names different from their profile names.
case "$AGENTROUTE_BUILD_PROFILE" in
    dev|test) AGENTROUTE_ARTIFACT_DIR=debug ;;
    release|bench) AGENTROUTE_ARTIFACT_DIR=release ;;
    *) AGENTROUTE_ARTIFACT_DIR="$AGENTROUTE_BUILD_PROFILE" ;;
esac
AGENTROUTE_CODEX_COMMIT=5811cbadcda7f3276d0d7e1574750f9b29f4ba37
AGENTROUTE_CODEX_UPSTREAM=50f488a05be806686c5a512dd32044d8ded0b3ac
AGENTROUTE_CODEX_REPOSITORY=https://github.com/atiti/codex.git
AGENTROUTE_BUILD_ID="$AGENTROUTE_CODEX_COMMIT-provider-routing-v81"
AGENTROUTE_BUILD_ID_FILE="$AGENTROUTE_HOME_DIR/build-id"

for command_name in git cargo uv; do
    if ! command -v "$command_name" >/dev/null 2>&1; then
        printf 'Missing required command: %s\n' "$command_name" >&2
        exit 1
    fi
done

mkdir -p "$AGENTROUTE_BIN_DIR" "$AGENTROUTE_HOME_DIR/src" "$AGENTROUTE_HOME_DIR/build"

AGENTROUTE_INSTALLED_BUILD_ID=
if [ -f "$AGENTROUTE_BUILD_ID_FILE" ]; then
    AGENTROUTE_INSTALLED_BUILD_ID=$(sed -n '1p' "$AGENTROUTE_BUILD_ID_FILE")
fi
if [ ! -x "$AGENTROUTE_BIN_DIR/codex-bin" ] \
    || [ ! -x "$AGENTROUTE_BIN_DIR/codex-code-mode-host" ] \
    || [ "$AGENTROUTE_INSTALLED_BUILD_ID" != "$AGENTROUTE_BUILD_ID" ]; then
    AGENTROUTE_DEFAULT_MIN_FREE_KB=6291456
    if [ -d "$AGENTROUTE_CODEX_TARGET/$AGENTROUTE_ARTIFACT_DIR" ]; then
        AGENTROUTE_DEFAULT_MIN_FREE_KB=2097152
    fi
    AGENTROUTE_MIN_FREE_KB=${AGENTROUTE_MIN_FREE_KB:-$AGENTROUTE_DEFAULT_MIN_FREE_KB}
    AGENTROUTE_FREE_KB=$(df -Pk "$AGENTROUTE_HOME_DIR" | awk 'NR == 2 { print $4 }')
    if [ "$AGENTROUTE_FREE_KB" -lt "$AGENTROUTE_MIN_FREE_KB" ]; then
        printf 'AgentRoute needs at least %s MiB free for this build; only %s MiB is available.\n' \
            "$((AGENTROUTE_MIN_FREE_KB / 1024))" "$((AGENTROUTE_FREE_KB / 1024))" >&2
        printf 'Free disk space and rerun this installer. Existing partial state is reusable.\n' >&2
        exit 1
    fi
fi

AGENTROUTE_STOCK_CODEX=$(command -v codex 2>/dev/null || true)
if [ -L "$AGENTROUTE_BIN_DIR/codex-stock" ]; then
    AGENTROUTE_STOCK_CODEX=$(readlink "$AGENTROUTE_BIN_DIR/codex-stock")
fi

if [ ! -d "$AGENTROUTE_CODEX_SOURCE/.git" ]; then
    # Populate the index/worktree before checking for local edits. A --no-checkout
    # clone appears to have every tracked file deleted in `git status`.
    git clone --filter=blob:none "$AGENTROUTE_CODEX_REPOSITORY" "$AGENTROUTE_CODEX_SOURCE"
fi

# A pristine, immutable fork revision already contains the reviewed commit stack.
# Refuse dirty build sources; preserve developer edits instead of resetting/stashing them.
if [ -n "$(git -C "$AGENTROUTE_CODEX_SOURCE" status --porcelain)" ]; then
    printf 'Codex stack source is dirty; preserve/commit edits before building: %s\n' \
        "$AGENTROUTE_CODEX_SOURCE" >&2
    exit 1
fi
git -C "$AGENTROUTE_CODEX_SOURCE" fetch "$AGENTROUTE_CODEX_REPOSITORY" "$AGENTROUTE_CODEX_COMMIT"
git -C "$AGENTROUTE_CODEX_SOURCE" merge-base --is-ancestor \
    "$AGENTROUTE_CODEX_UPSTREAM" "$AGENTROUTE_CODEX_COMMIT"
git -C "$AGENTROUTE_CODEX_SOURCE" checkout --detach "$AGENTROUTE_CODEX_COMMIT"
# End immutable source preparation.

if [ ! -x "$AGENTROUTE_HOME_DIR/venv/bin/python" ]; then
    uv venv --python 3.12 "$AGENTROUTE_HOME_DIR/venv"
fi
uv pip install --python "$AGENTROUTE_HOME_DIR/venv/bin/python" "$AGENTROUTE_PROJECT_ROOT"
ln -sf "$AGENTROUTE_HOME_DIR/venv/bin/agentroute" "$AGENTROUTE_BIN_DIR/agentroute"

if [ ! -x "$AGENTROUTE_BIN_DIR/codex-bin" ] \
    || [ ! -x "$AGENTROUTE_BIN_DIR/codex-code-mode-host" ] \
    || [ "$AGENTROUTE_INSTALLED_BUILD_ID" != "$AGENTROUTE_BUILD_ID" ]; then
    AGENTROUTE_SOURCE_CODE_MODE_HOST=${AGENTROUTE_CODE_MODE_HOST:-}
    (
        cd "$AGENTROUTE_CODEX_SOURCE/codex-rs"
        set -- -p codex-cli --bin codex
        if [ -z "$AGENTROUTE_SOURCE_CODE_MODE_HOST" ]; then
            # Use the companion from the same immutable revision as the CLI.
            set -- "$@" -p codex-code-mode-host --bin codex-code-mode-host
        fi
        # The AgentRoute 'ar' alias can shadow the system archiver. Use the
        # checkout's pinned Rust toolchain even if Homebrew cargo is on PATH.
        export AR="${AR:-/usr/bin/ar}" RANLIB="${RANLIB:-/usr/bin/ranlib}"
        export CARGO_TARGET_DIR="$AGENTROUTE_CODEX_TARGET" CARGO_INCREMENTAL=0
        export CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-2}"
        AGENTROUTE_RUST_TOOLCHAIN=
        if command -v rustup >/dev/null 2>&1; then
            AGENTROUTE_RUST_TOOLCHAIN=$(sed -n 's/^channel = "\([^"]*\)"/\1/p' rust-toolchain.toml)
            test -n "$AGENTROUTE_RUST_TOOLCHAIN"
        fi
        # The V8 crate's default download has no sandboxed prebuilt. Use the
        # artifacts the pinned source publishes and verifies by checksum.
        if [ -f ../scripts/codex_package/v8.py ]; then
            if [ -n "$AGENTROUTE_RUST_TOOLCHAIN" ]; then
                AGENTROUTE_RUST_HOST=$(rustup run --install "$AGENTROUTE_RUST_TOOLCHAIN" rustc -vV)
            else
                AGENTROUTE_RUST_HOST=$(rustc -vV)
            fi
            AGENTROUTE_RUST_HOST=$(printf '%s\n' "$AGENTROUTE_RUST_HOST" | sed -n 's/^host: //p')
            AGENTROUTE_V8_ENV=$(CODEX_REPO_ROOT="$(cd .. && pwd)" \
                PYTHONPATH="$(cd .. && pwd)/scripts" PYTHONDONTWRITEBYTECODE=1 \
                "$AGENTROUTE_HOME_DIR/venv/bin/python" -c '
import shlex, sys
from codex_package.targets import TARGET_SPECS
from codex_package.v8 import resolve_codex_v8_cargo_env
for name, value in resolve_codex_v8_cargo_env(TARGET_SPECS[sys.argv[1]]).items():
    print(f"export {name}={shlex.quote(value)}")
' "$AGENTROUTE_RUST_HOST")
            eval "$AGENTROUTE_V8_ENV"
        fi
        if [ -n "$AGENTROUTE_RUST_TOOLCHAIN" ]; then
            rustup run --install "$AGENTROUTE_RUST_TOOLCHAIN" cargo build \
                --locked --profile "$AGENTROUTE_BUILD_PROFILE" "$@"
        else
            cargo build --locked --profile "$AGENTROUTE_BUILD_PROFILE" "$@"
        fi
    )
    if [ -z "$AGENTROUTE_SOURCE_CODE_MODE_HOST" ]; then
        AGENTROUTE_SOURCE_CODE_MODE_HOST="$AGENTROUTE_CODEX_TARGET/$AGENTROUTE_ARTIFACT_DIR/codex-code-mode-host"
    fi
    if [ ! -x "$AGENTROUTE_SOURCE_CODE_MODE_HOST" ]; then
        printf 'No executable Code Mode host was found.\n' >&2
        exit 1
    fi

    AGENTROUTE_STAGED_CODEX="$AGENTROUTE_CODEX_TARGET/$AGENTROUTE_ARTIFACT_DIR/codex-agentroute-staged"
    cp "$AGENTROUTE_CODEX_TARGET/$AGENTROUTE_ARTIFACT_DIR/codex" "$AGENTROUTE_STAGED_CODEX"
    chmod 755 "$AGENTROUTE_STAGED_CODEX"
    if [ "$(uname -s)" = Darwin ]; then
        # Sign and verify the staged file before it can replace the live binary.
        # An interrupted installer therefore leaves the previous runtime intact.
        codesign --force --deep --sign - "$AGENTROUTE_STAGED_CODEX"
        codesign --verify --deep --strict "$AGENTROUTE_STAGED_CODEX"
    fi
    "$AGENTROUTE_STAGED_CODEX" --version >/dev/null

    AGENTROUTE_CODEX_STAGED_PATH="$AGENTROUTE_STAGED_CODEX" \
    AGENTROUTE_CODEX_DEST_PATH="$AGENTROUTE_BIN_DIR/codex-bin" \
        "$AGENTROUTE_HOME_DIR/venv/bin/python" -c '
from pathlib import Path
import os
from agentroute.codex_patch import install_source_binary
install_source_binary(
    Path(os.environ["AGENTROUTE_CODEX_STAGED_PATH"]),
    Path(os.environ["AGENTROUTE_CODEX_DEST_PATH"]),
)
'
    rm -f "$AGENTROUTE_STAGED_CODEX"
    if [ "$AGENTROUTE_SOURCE_CODE_MODE_HOST" != "$AGENTROUTE_BIN_DIR/codex-code-mode-host" ]; then
        cp "$AGENTROUTE_SOURCE_CODE_MODE_HOST" "$AGENTROUTE_BIN_DIR/codex-code-mode-host"
    fi
    chmod 755 "$AGENTROUTE_BIN_DIR/codex-bin" "$AGENTROUTE_BIN_DIR/codex-code-mode-host"
    printf '%s\n' "$AGENTROUTE_BUILD_ID" >"$AGENTROUTE_BUILD_ID_FILE"
    if [ "${AGENTROUTE_KEEP_BUILD:-0}" != 1 ]; then
        rm -rf "$AGENTROUTE_CODEX_TARGET"
    fi
fi

AGENTROUTE_CATALOG_SOURCE="$AGENTROUTE_CODEX_SOURCE" \
AGENTROUTE_CATALOG_BUILD_ID="$AGENTROUTE_BUILD_ID" \
AGENTROUTE_CATALOG_HOME="$AGENTROUTE_HOME_DIR" \
    "$AGENTROUTE_HOME_DIR/venv/bin/python" - <<'PY'
import json
import os
from pathlib import Path
import subprocess
import tempfile

build_id = os.environ["AGENTROUTE_CATALOG_BUILD_ID"]
commit = build_id.split("-", 1)[0]
catalog = json.loads(subprocess.check_output([
    "git", "-C", os.environ["AGENTROUTE_CATALOG_SOURCE"], "show",
    f"{commit}:codex-rs/models-manager/models.json",
], text=True))
if not isinstance(catalog, dict) or not isinstance(catalog.get("models"), list) or not catalog["models"]:
    raise RuntimeError("Native runtime model catalog is missing or invalid")
path = Path(os.environ["AGENTROUTE_CATALOG_HOME"]) / "models/native-catalog.json"
path.parent.mkdir(parents=True, exist_ok=True)
with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
    staged = Path(handle.name)
    json.dump({"build_id": build_id, "catalog": catalog}, handle)
staged.replace(path)
PY

if [ "$(uname -s)" = Darwin ]; then
    # Re-sign even when the compiled build ID is unchanged so installer-only
    # entitlement fixes repair an existing helper without rebuilding Codex.
    codesign --force --deep --sign - \
        --entitlements "$AGENTROUTE_PROJECT_ROOT/assets/desktop/codex-code-mode-host.entitlements.plist" \
        "$AGENTROUTE_BIN_DIR/codex-code-mode-host"
fi
"$AGENTROUTE_HOME_DIR/venv/bin/python" \
    "$AGENTROUTE_PROJECT_ROOT/src/agentroute/code_mode_smoke.py" \
    "$AGENTROUTE_BIN_DIR/codex-code-mode-host"

if [ -n "$AGENTROUTE_STOCK_CODEX" ] && [ "$AGENTROUTE_STOCK_CODEX" != "$AGENTROUTE_BIN_DIR/codex" ]; then
    ln -sf "$AGENTROUTE_STOCK_CODEX" "$AGENTROUTE_BIN_DIR/codex-stock"
fi

cp "$AGENTROUTE_PROJECT_ROOT/packaging/codex-launcher" "$AGENTROUTE_BIN_DIR/codex"
chmod 755 "$AGENTROUTE_BIN_DIR/codex"

# Record provenance for `agentroute doctor` after the last write to the runtime files.
AGENTROUTE_SOURCE_REF=$(git -C "$AGENTROUTE_PROJECT_ROOT" rev-parse HEAD 2>/dev/null || printf unknown)
AGENTROUTE_SOURCE_DIRTY=
if [ -n "$(git -C "$AGENTROUTE_PROJECT_ROOT" status --porcelain 2>/dev/null)" ]; then
    AGENTROUTE_SOURCE_DIRTY=--dirty
fi
if ! "$AGENTROUTE_HOME_DIR/venv/bin/python" -m agentroute.install_manifest \
    --home "$AGENTROUTE_HOME_DIR" --source-kind source \
    --source-ref "$AGENTROUTE_SOURCE_REF" $AGENTROUTE_SOURCE_DIRTY; then
    printf 'Could not record the install manifest; agentroute doctor will report unknown provenance.\n' >&2
fi

if [ "${AGENTROUTE_INSTALL_ACTIVATE:-1}" = 1 ]; then
    AGENTROUTE_RUNTIME_BUILD_ID="$AGENTROUTE_BUILD_ID" "$AGENTROUTE_BIN_DIR/agentroute" setup
    sh "$AGENTROUTE_PROJECT_ROOT/scripts/install-progress-skill.sh" \
        "$AGENTROUTE_PROJECT_ROOT/skills/goal-checkpoint" "${CODEX_HOME:-$HOME/.codex}/skills"

    AGENTROUTE_SHELL_RC=${ZDOTDIR:-"$HOME"}/.zshrc
    AGENTROUTE_PATH_LINE='export PATH="$HOME/.agentroute/bin:$PATH" # agentroute'
    if ! grep -F "$AGENTROUTE_PATH_LINE" "$AGENTROUTE_SHELL_RC" >/dev/null 2>&1; then
        printf '\n%s\n' "$AGENTROUTE_PATH_LINE" >>"$AGENTROUTE_SHELL_RC"
    fi

    printf '\nAgentRoute installed in %s\n' "$AGENTROUTE_HOME_DIR"
    printf 'Run: source %s\n' "$AGENTROUTE_SHELL_RC"
    printf 'Then launch Codex normally: codex\n'
    printf 'Original Codex remains available as: codex-stock\n'
else
    printf '\nAgentRoute build payload prepared in %s\n' "$AGENTROUTE_HOME_DIR"
fi
