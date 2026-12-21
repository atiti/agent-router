"""Serve Claude models to Codex through a loopback Responses API endpoint.

Codex speaks only ``wire_api = "responses"``, while Anthropic exposes the
Messages API.  This module translates between them: Responses requests become
Anthropic Messages requests, and Anthropic's SSE stream becomes Responses SSE
events, including ``apply_patch``-style freeform tools.

Two credential modes are supported:

``api-key``
    ``ANTHROPIC_API_KEY`` (or the stored backend credential file). This is the
    supported, documented way to call the Anthropic API.

``claude-code``
    The Claude Code subscription credential from the macOS Keychain, with
    automatic refresh. Anthropic serves subscription OAuth only to its own
    client, so this mode replays Claude Code's identity block and beta set.
    Subscription credentials are not covered by Anthropic's terms for
    third-party clients, so this mode is opt-in and never the default.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import io
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import socketserver
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal

from PIL import Image, UnidentifiedImageError

from . import __version__
from . import config as agentroute_config
from .claude_cache import apply_prompt_cache, cache_boundaries
from .claude_cache_usage import record_cache_usage
from .claude_models import (
    CLAUDE_EFFORT_LEVELS,
    EFFORT_MODELS,
    FORCED_TOOL_CHOICE_UNSUPPORTED,
    MODERN_CLAUDE_MODELS,
    PREFIX_BOUND_THINKING_MODELS,
    claude_effort,
)
from .claude_reasoning_summary import summary_delta
from .claude_stream_progress import PROGRESS_TIMEOUT_SECONDS, ClaudeStreamError, observe_stream
from .claude_thinking_store import ThinkingReplayError, load_thinking, store_thinking
from .claude_tool_search import (
    SEARCH_BLOCK_TYPES,
    defer_large_catalog,
    live_web_search,
    validate_search_block,
)
from .config import ClaudeCacheConfig
from .context_profile import (
    capture_enabled,
    normalize_anthropic_usage,
    record_bridge_profile,
    request_identity,
    summarize_context,
)

# The base64 transcript item must stay below 10K characters, leaving its
# worst-case token count under the 10K per-item context limit.
MAX_REASONING_BLOCK_BYTES = 6_000
REASONING_ITEM_PREFIX = "agentroute-thought-v1:"
MAX_REASONING_ITEM_CHARS = len(REASONING_ITEM_PREFIX) + 4 * ((MAX_REASONING_BLOCK_BYTES + 2) // 3)

ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
OAUTH_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
KEYCHAIN_SERVICE = "Claude Code-credentials"
API_KEY_ENV = "ANTHROPIC_API_KEY"
GUARDIAN_PARENT_RESPONSE_HEADER = "X-AgentRoute-Guardian-Parent-Response"
GUARDIAN_PARENT_THREAD_HEADER = "X-AgentRoute-Guardian-Parent-Thread"
GUARDIAN_BINDING_UNAVAILABLE = "guardian_binding_unavailable"
MAX_GUARDIAN_RESPONSE_RECEIPTS = 4_096
# Anthropic gates some models on the Claude Code version a subscription request
# claims (Fable 5.2 refuses anything below 2.1.290 with
# `claude_code_version_too_old`). Mirror the installed CLI when it can be read
# cheaply from its versioned install path; otherwise use this known-good pin.
CC_VERSION_FALLBACK = "2.1.322"
CC_VERSION_ENV = "AGENTROUTE_CLAUDE_CODE_VERSION"


def installed_claude_code_version(
    *,
    environ: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    fallback: str = CC_VERSION_FALLBACK,
) -> str:
    """Return the Claude Code version to present upstream.

    The native installer links ``claude`` to ``.../versions/<version>``; the link
    target is read without executing the CLI so hook and CLI startup stay fast.
    """
    env = os.environ if environ is None else environ
    override = (env.get(CC_VERSION_ENV) or "").strip()
    if re.fullmatch(r"\d+\.\d+\.\d+", override):
        return override
    try:
        executable = which("claude")
        if executable:
            target = os.path.realpath(executable)
            name = os.path.basename(target)
            if re.fullmatch(r"\d+\.\d+\.\d+", name) and _version_tuple(name) > _version_tuple(
                fallback
            ):
                return name
    except OSError:
        pass
    return fallback


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


CC_VERSION = installed_claude_code_version()

# Claude Code identifies itself as `claude-cli/<version> (external, <entry>)`.
# Anthropic's OAuth token endpoint is picky about this: an unknown user agent is
# stopped by Cloudflare (`403 Error 1010`), and the package's own
# `claude-code/<version>` string is answered with `429 rate_limit_error` even
# though it is the string Claude Code itself reports for `--version`. Only the
# `claude-cli/...` form reaches the token handler.
CLAUDE_CODE_USER_AGENT = f"claude-cli/{CC_VERSION} (external, cli)"
CLAUDE_CODE_SDK_USER_AGENT = f"claude-cli/{CC_VERSION} (external, sdk-cli)"

# A refresh is refused outright when the credential is dead, and throttled when
# the endpoint is busy, so retry the transient cases a couple of times and then
# stop trying for a cooldown instead of hammering on every bridge request.
REFRESH_ATTEMPTS = 3
REFRESH_BACKOFF_SECONDS = 2.0
REFRESH_BACKOFF_MAX_SECONDS = 30.0
REFRESH_FAILURE_COOLDOWN_SECONDS = 60.0
REFRESH_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
CREDENTIAL_EXPIRY_SKEW_MS = 300_000

DEFAULT_MODEL = "claude-sonnet-5-5"
DEFAULT_CONTEXT_WINDOW = 200_000
DEFAULT_PORT = 8090
ANTHROPIC_IMAGE_MAX_DIMENSION = 8000
ANTHROPIC_MANY_IMAGE_THRESHOLD = 20
ANTHROPIC_MANY_IMAGE_MAX_DIMENSION = 2000

# Anthropic reports subscription limits on every Messages response as a unified
# header family. Codex reads the equivalent `x-<family>-primary-*` headers off
# the Responses stream it consumes, so the bridge translates one into the other
# and records each observation under `~/.agentroute/state/`.
UNIFIED_RATE_LIMIT_NAMESPACE = "anthropic-ratelimit-unified"
CODEX_RATE_LIMIT_FAMILY = "claude"
CODEX_RATE_LIMIT_NAME = "Claude"
RATE_LIMIT_EVENT = "ratelimits"
# (Anthropic header infix, snapshot key, window length in minutes). Codex labels
# 300 minutes as "5h" and 10080 as "weekly", which is the display we want.
UNIFIED_WINDOWS: tuple[tuple[str, str, int], ...] = (
    ("5h", "five_hour", 5 * 60),
    ("7d", "seven_day", 7 * 24 * 60),
)
SUBSCRIPTION_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_STATE_FILE = "claude-usage.json"
USAGE_HISTORY_LIMIT = 500

LONG_CONTEXT_BETA = "context-1m-2025-08-07"
MODELS_WITHOUT_LONG_CONTEXT = ("claude-haiku",)
# Lets `thinking.block_binding.prefix_mismatch_behavior` ask Anthropic to drop a
# signed thinking block whose prefix changed instead of rejecting the request.
THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01"

API_KEY_BETAS: tuple[str, ...] = ("prompt-caching-2024-07-31",)

CLAUDE_CODE_BETAS: tuple[str, ...] = (
    "claude-code-20250219",
    "oauth-2025-04-20",
    "interleaved-thinking-2025-05-14",
    "thinking-token-count-2026-05-13",
    "context-management-2025-06-27",
    "prompt-caching-scope-2026-01-05",
    "mid-conversation-system-2026-04-07",
    "per-turn-control-2026-07-01",
    "mid-conversation-tool-changes-2026-07-01",
    "advisor-tool-2026-03-01",
    "effort-2025-11-24",
    "extended-cache-ttl-2025-04-11",
)

# Anthropic serves subscription OAuth only for requests that carry Claude Code's
# own identity, including this billing header.
CLAUDE_CODE_IDENTITY_BLOCKS: tuple[dict[str, str], ...] = (
    {
        "type": "text",
        "text": (
            f"x-anthropic-billing-header: cc_version={CC_VERSION}.bridge; cc_entrypoint=sdk-cli;"
        ),
    },
    {
        "type": "text",
        "text": "You are Claude Code, Anthropic's official CLI for Claude.",
    },
)

CLAUDE_PROGRESS_GUIDANCE = (
    "During sustained work, give the user concise progress updates after meaningful "
    "findings and roughly once per minute when work is continuing. State what changed "
    "and the next step; avoid repetitive updates when there is nothing new."
)

CredentialMode = Literal["api-key", "claude-code"]


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


# --------------------------------------------------------------------------- #
# Credentials
# --------------------------------------------------------------------------- #


class CredentialError(RuntimeError):
    """Raised when no usable Anthropic credential is available."""


class UpstreamRateLimitError(CredentialError):
    """An Anthropic 429, with any limit windows returned on the error."""

    def __init__(self, detail: str, snapshot: dict[str, Any] | None) -> None:
        super().__init__(detail)
        self.snapshot = snapshot


class ProfileIdentityChangedError(CredentialError):
    """A Claude profile's account changed while a conversation was in progress."""


@dataclass(frozen=True)
class _ApiKeyReceipt:
    thread_id: str
    generation: bytes


class ApiKeyCredential:
    """An Anthropic Console API key, the supported credential for third parties."""

    mode: Literal["api-key"] = "api-key"

    def __init__(self, api_key: str) -> None:
        if not api_key:
            raise CredentialError(f"{API_KEY_ENV} is empty")
        self._api_key = api_key
        self._guardian_secret = secrets.token_bytes(32)
        self._guardian_lock = threading.Lock()
        self._guardian_receipts: OrderedDict[str, _ApiKeyReceipt] = OrderedDict()

    def token(self) -> str:  # noqa: D102 - small protocol method
        from .fleet import managed_api_key, managed_file
        if managed_file("agentroute/backend-credentials.env") is not None:
            key = managed_api_key(API_KEY_ENV)
            if not key:
                raise CredentialError("Synced Claude API key is unavailable")
            return key
        return self._api_key

    def invalidate(self) -> None:  # noqa: D102 - small protocol method
        return

    def _generation(self, token: str) -> bytes:
        # Compare the exact key sent upstream while keeping receipts process-local
        # and free of API keys.
        return hmac.digest(self._guardian_secret, token.encode(), "sha256")

    def record_guardian_response(
        self, response_id: str, thread_id: str, credential: _ApiKeyRequestCredential
    ) -> None:
        """Record the exact outbound credential used by the issuing response."""
        if credential.source is not self or credential.generation is None:
            return
        with self._guardian_lock:
            self._guardian_receipts[response_id] = _ApiKeyReceipt(thread_id, credential.generation)
            if len(self._guardian_receipts) > MAX_GUARDIAN_RESPONSE_RECEIPTS:
                self._guardian_receipts.popitem(last=False)

    def forget_guardian_response(self, response_id: str) -> None:
        with self._guardian_lock:
            self._guardian_receipts.pop(response_id, None)

    def guardian_review_credential(
        self, response_id: str, thread_id: str, requested_profile: str | None
    ) -> _ApiKeyRequestCredential:
        if requested_profile is not None:
            raise ProfileIdentityChangedError("Claude API keys do not use subscription profiles")
        with self._guardian_lock:
            receipt = self._guardian_receipts.get(response_id)
        if receipt is None or receipt.thread_id != thread_id:
            raise ProfileIdentityChangedError(
                "Claude issuing response is unavailable for Guardian review"
            )
        return _ApiKeyRequestCredential(self, binding=(response_id, receipt))

    def verify_guardian_response(self, response_id: str, thread_id: str) -> None:
        self.guardian_review_credential(response_id, thread_id, None).verify_current()


class _ApiKeyRequestCredential:
    """Capture the actor's key or enforce its receipt before sending a review."""

    mode: Literal["api-key"] = "api-key"

    def __init__(
        self, source: ApiKeyCredential, *, binding: tuple[str, _ApiKeyReceipt] | None = None
    ) -> None:
        self.source = source
        self.generation: bytes | None = None
        self._binding = binding

    def verify_current(self) -> None:
        self.token()

    def token(self) -> str:
        try:
            token = self.source.token()
        except (CredentialError, OSError, ValueError) as exc:
            if self._binding is None:
                raise
            raise ProfileIdentityChangedError(
                "Claude issuing API key is unavailable for Guardian review"
            ) from exc
        generation = self.source._generation(token)
        if self._binding is not None:
            response_id, receipt = self._binding
            with self.source._guardian_lock:
                current = self.source._guardian_receipts.get(response_id)
                matches = current is receipt and hmac.compare_digest(
                    receipt.generation, generation
                )
                if current is receipt and not matches:
                    del self.source._guardian_receipts[response_id]
            if not matches:
                raise ProfileIdentityChangedError(
                    "Claude issuing API key changed or its Guardian receipt is unavailable"
                )
        self.generation = generation
        return token

    def invalidate(self) -> None:
        self.source.invalidate()


class ClaudeCodeCredential:
    """Claude Code's subscription credential, with refresh and persistence."""

    mode: Literal["claude-code"] = "claude-code"

    def __init__(
        self,
        keychain_service: str = KEYCHAIN_SERVICE,
        *,
        urlopen: Callable[..., Any] = urllib.request.urlopen,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.keychain_service = keychain_service
        self._urlopen = urlopen
        self._sleep = sleep
        self._lock = threading.Lock()
        self._access_token: str | None = None
        self._expires_at_ms = 0.0
        self._refresh_failed_at = 0.0
        self._refresh_error: CredentialError | None = None

    def _read_keychain(self) -> dict[str, Any]:
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", self.keychain_service, "-w"],
            capture_output=True,
            text=True,
        )
        if proc.returncode:
            raise CredentialError(
                f"cannot read the Claude Code credential from Keychain: {proc.stderr.strip()[:200]}"
            )
        return json.loads(proc.stdout)

    def _write_keychain(self, payload: dict[str, Any]) -> None:
        proc = subprocess.run(
            [
                "security",
                "add-generic-password",
                "-U",
                "-s",
                self.keychain_service,
                "-a",
                os.environ.get("USER", "user"),
                "-w",
                json.dumps(payload),
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode:
            raise CredentialError(
                f"cannot persist the refreshed credential: {proc.stderr.strip()[:200]}"
            )

    def _refresh_failure(self, code: int, detail: str) -> CredentialError:
        """Turn an OAuth error body into an error an operator can act on."""
        if code == 400 and "invalid_grant" in detail:
            return CredentialError(
                "the Claude Code refresh token is no longer valid; run `claude` and /login again"
            )
        if code == 403 and "1010" in detail:
            return CredentialError(
                "token refresh was blocked by Cloudflare (403 Error 1010); "
                "the request has to carry Claude Code's own user agent"
            )
        if code == 429:
            return CredentialError(
                "the token endpoint is rate limiting this client (429); retry shortly"
            )
        return CredentialError(
            f"token refresh failed ({code}): {detail[:200]}. Run `claude` to log in again."
        )

    def _post_refresh(self, body: bytes) -> dict[str, Any]:
        request = urllib.request.Request(
            OAUTH_TOKEN_URL,
            data=body,
            headers={
                "content-type": "application/x-www-form-urlencoded",
                "accept": "application/json",
                "user-agent": CLAUDE_CODE_USER_AGENT,
            },
            method="POST",
        )
        delay = REFRESH_BACKOFF_SECONDS
        for attempt in range(1, REFRESH_ATTEMPTS + 1):
            try:
                with self._urlopen(request, timeout=60) as response:
                    return json.loads(response.read().decode())
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode(errors="replace")
                failure = self._refresh_failure(exc.code, detail)
                if exc.code not in REFRESH_RETRYABLE_STATUSES or attempt == REFRESH_ATTEMPTS:
                    raise failure from exc
                headers = getattr(exc, "headers", None)
                retry_after = headers.get("retry-after") if headers else None
                wait = float(retry_after) if retry_after else delay
                wait = min(max(wait, 0.0), REFRESH_BACKOFF_MAX_SECONDS)
                log(f"token refresh hit {exc.code}; retrying in {wait:g}s")
                self._sleep(wait)
                delay = min(delay * 2, REFRESH_BACKOFF_MAX_SECONDS)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                failure = CredentialError(f"token refresh could not reach Anthropic: {exc}")
                if attempt == REFRESH_ATTEMPTS:
                    raise failure from exc
                log(f"token refresh transport error; retrying in {delay:g}s")
                self._sleep(delay)
                delay = min(delay * 2, REFRESH_BACKOFF_MAX_SECONDS)
        raise CredentialError("token refresh failed")

    def _refresh(self, payload: dict[str, Any]) -> dict[str, Any]:
        oauth = payload.get("claudeAiOauth") or {}
        refresh_token = oauth.get("refreshToken")
        if not refresh_token:
            raise CredentialError("credential has no refresh token; run `claude` to log in")
        body = urllib.parse.urlencode(
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": OAUTH_CLIENT_ID,
            }
        ).encode()
        try:
            refreshed = self._post_refresh(body)
        except CredentialError as exc:
            self._refresh_failed_at = time.time()
            self._refresh_error = exc
            raise
        access_token = refreshed.get("access_token")
        if not access_token:
            raise CredentialError("token refresh returned no access_token")
        now_ms = time.time() * 1000
        oauth["accessToken"] = access_token
        oauth["expiresAt"] = int(now_ms + float(refreshed.get("expires_in", 28800)) * 1000)
        if refreshed.get("refresh_token"):
            oauth["refreshToken"] = refreshed["refresh_token"]
        if refreshed.get("refresh_token_expires_in"):
            oauth["refreshTokenExpiresAt"] = int(
                now_ms + float(refreshed["refresh_token_expires_in"]) * 1000
            )
        payload["claudeAiOauth"] = oauth
        self._write_keychain(payload)
        self._refresh_failed_at = 0.0
        self._refresh_error = None
        log("refreshed the Claude Code subscription token and persisted it")
        return payload

    def token(self) -> str:
        with self._lock:
            now_ms = time.time() * 1000
            if self._access_token and self._expires_at_ms - time.time() * 1000 > 300_000:
                return self._access_token
            payload = self._read_keychain()
            oauth = payload.get("claudeAiOauth") or {}
            access_token = oauth.get("accessToken") or ""
            expires_at = float(oauth.get("expiresAt") or 0)
            live = bool(access_token) and expires_at - now_ms > 0
            if self._refresh_in_cooldown():
                # Do not hammer the token endpoint; a still-valid access token
                # keeps working until the cooldown lets a refresh through.
                if live:
                    log("token refresh is cooling down after a failure; using the current token")
                    self._remember(access_token, expires_at)
                    return access_token
                raise self._refresh_error or CredentialError(
                    "Claude Code credential refresh failed"
                )
            if not live or expires_at - now_ms <= CREDENTIAL_EXPIRY_SKEW_MS:
                try:
                    payload = self._refresh(payload)
                except CredentialError as exc:
                    if not live:
                        raise
                    log(f"token refresh failed; using the current access token: {exc}")
                else:
                    oauth = payload["claudeAiOauth"]
                    access_token = oauth["accessToken"]
                    expires_at = float(oauth["expiresAt"])
            self._remember(access_token, expires_at)
            return access_token

    def current_token(self) -> str:
        """Return the stored access token without refreshing its credential."""
        with self._lock:
            payload = self._read_keychain()
            oauth = payload.get("claudeAiOauth") or {}
            access_token = oauth.get("accessToken") or ""
            expires_at = float(oauth.get("expiresAt") or 0)
            if not access_token or expires_at <= time.time() * 1000:
                raise CredentialError(
                    "Claude Code access token is expired; open Claude Code to refresh it"
                )
            return access_token

    def _remember(self, access_token: str, expires_at: float) -> None:
        self._access_token = access_token
        self._expires_at_ms = expires_at

    def _refresh_in_cooldown(self) -> bool:
        if not self._refresh_failed_at or self._refresh_error is None:
            return False
        return time.time() - self._refresh_failed_at < REFRESH_FAILURE_COOLDOWN_SECONDS

    def refresh_now(self) -> None:
        """Force a refresh, for operators who do not want to wait for the skew."""
        with self._lock:
            payload = self._refresh(self._read_keychain())
            oauth = payload["claudeAiOauth"]
            self._access_token = oauth["accessToken"]
            self._expires_at_ms = float(oauth["expiresAt"])

    def invalidate(self) -> None:
        with self._lock:
            self._access_token = None
            self._expires_at_ms = 0.0


def resolve_credential(
    mode: str, *, api_key: str | None = None, keychain_service: str = KEYCHAIN_SERVICE
) -> ApiKeyCredential | ClaudeCodeCredential:
    """Build the credential for ``mode``; ``auto`` prefers the API key."""
    if mode == "api-key":
        return ApiKeyCredential(api_key or os.environ.get(API_KEY_ENV, ""))
    if mode == "claude-code":
        return ClaudeCodeCredential(keychain_service)
    if mode != "auto":
        raise CredentialError(f"unknown credential mode: {mode}")
    if api_key or os.environ.get(API_KEY_ENV):
        return ApiKeyCredential(api_key or os.environ[API_KEY_ENV])
    return ClaudeCodeCredential(keychain_service)


# --------------------------------------------------------------------------- #
# Request translation
# --------------------------------------------------------------------------- #


def _text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
            else:
                parts.append(str(item))
        return "".join(parts)
    if content is None:
        return ""
    return json.dumps(content)


def _normalize_tool_output(output: Any) -> str:
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        return _text_from_content(output)
    if output is None:
        return ""
    return json.dumps(output)


def _image_source(image_url: str) -> dict[str, Any] | None:
    """Translate a Responses data URL into an Anthropic base64 image source."""
    if not image_url.startswith("data:"):
        return None
    header, _, data = image_url.partition(",")
    if not data:
        return None
    media = header[5:].split(";")[0] or "image/png"
    return {"type": "base64", "media_type": media, "data": data}


def _image_blocks(content: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for block in content:
        if block.get("type") == "image":
            yield block
        elif block.get("type") == "tool_result" and isinstance(block.get("content"), list):
            yield from _image_blocks(block["content"])


def _resize_image_source(source: dict[str, Any], max_dimension: int) -> dict[str, Any]:
    if source.get("type") != "base64":
        return source
    try:
        decoded = base64.b64decode(source["data"], validate=True)
        with Image.open(io.BytesIO(decoded)) as image:
            if max(image.size) <= max_dimension:
                return source
            image_format = image.format if image.format in ("JPEG", "WEBP") else "PNG"
            # Anthropic uses only the first frame of GIFs. Preserve PNG alpha,
            # and convert palette images before resampling so Lanczos is used.
            resized = (
                image.convert("RGBA" if "transparency" in image.info else "RGB")
                if image.mode == "P"
                else image.copy()
            )
            resized.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            resized.save(output, format=image_format)
    except (KeyError, ValueError, binascii.Error, OSError, UnidentifiedImageError):
        # Preserve malformed/unsupported input for upstream validation instead
        # of silently removing an image from the conversation.
        return source
    return {
        "type": "base64",
        "media_type": Image.MIME[image_format],
        "data": base64.b64encode(output.getvalue()).decode("ascii"),
    }


def _normalize_request_images(messages: list[dict[str, Any]]) -> None:
    # The >20 threshold counts the whole request, including earlier turns and
    # images inside tool_result blocks. It applies to every image, not just the
    # new screenshot. Only change the translated request, never saved history.
    blocks = [block for message in messages for block in _image_blocks(message["content"])]
    max_dimension = (
        ANTHROPIC_MANY_IMAGE_MAX_DIMENSION
        if len(blocks) > ANTHROPIC_MANY_IMAGE_THRESHOLD
        else ANTHROPIC_IMAGE_MAX_DIMENSION
    )
    # Deduplicate decoding/resizing within this request, without retaining
    # image data in a process-wide cache after the request finishes.
    normalized: dict[tuple[str, str], dict[str, Any]] = {}
    for block in blocks:
        source = block["source"]
        key = (source.get("media_type", ""), source.get("data", ""))
        if key not in normalized:
            normalized[key] = _resize_image_source(source, max_dimension)
        block["source"] = normalized[key]


def _is_image_item(item: Any) -> bool:
    return isinstance(item, dict) and item.get("type") == "input_image"


def _tool_result_content(output: Any) -> str | list[dict[str, Any]]:
    """Render a tool output as Anthropic ``tool_result`` content.

    Anthropic accepts either a string or a list of content blocks, and the
    image blocks have to become Anthropic sources. Codex tools such as
    ``view_image`` return their image here, so flattening the list to text
    would silently drop the picture the model was asked to look at.
    """
    if not isinstance(output, list) or not any(_is_image_item(item) for item in output):
        return _normalize_tool_output(output) or "(no output)"
    blocks: list[dict[str, Any]] = []
    for item in output:
        if _is_image_item(item):
            source = _image_source(str((item or {}).get("image_url") or ""))
            if source is not None:
                blocks.append({"type": "image", "source": source})
                continue
        text = _text_from_content([item])
        if text:
            blocks.append({"type": "text", "text": text})
    return blocks or "(no output)"


def anthropic_tool_name(name: str) -> str:
    """Anthropic requires tool names matching ``[a-zA-Z0-9_-]{1,64}``."""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "_", name or "tool")
    return cleaned[:64] or "tool"


def custom_tool_schema(tool: dict[str, Any]) -> dict[str, Any]:
    """Express a freeform Responses custom tool as a single string parameter.

    Codex freeform tools such as ``apply_patch`` carry a grammar instead of a
    JSON schema, so the model is asked for raw text that follows that grammar.
    """
    description = str(tool.get("description") or "")
    tool_format = tool.get("format") or {}
    syntax = tool_format.get("syntax") or "text"
    definition = tool_format.get("definition") or ""
    if definition:
        description = (
            f"{description}\n\nThe input must follow this {syntax} grammar "
            f"exactly; return the raw text, not JSON-wrapped or escaped:\n{definition}"
        ).strip()
    return {
        "name": anthropic_tool_name(str(tool.get("name") or "tool")),
        "description": description or "Freeform tool input.",
        "input_schema": {
            "type": "object",
            "properties": {
                "input": {
                    "type": "string",
                    "description": "The complete freeform input for this tool.",
                }
            },
            "required": ["input"],
        },
    }


@dataclass(frozen=True)
class ToolCatalog:
    """Anthropic tool declarations plus the mapping back to Responses identities.

    Responses tools are identified by ``(namespace, name)``; Anthropic only has a
    flat name. ``names`` maps each Responses identity to the Anthropic name it was
    declared under, and ``namespaces``/``renames`` map that name back, so a model
    call can be returned to Codex with the namespace and name it was declared with.
    """

    tools: list[dict[str, Any]] = field(default_factory=list)
    freeform: set[str] = field(default_factory=set)
    renames: dict[str, str] = field(default_factory=dict)
    namespaces: dict[str, str] = field(default_factory=dict)
    names: dict[tuple[str | None, str], str] = field(default_factory=dict)

    def history_name(self, namespace: Any, name: str) -> str:
        """Return the reserved identity; never alias an undeclared historical tool."""
        return self.names[(_tool_namespace(namespace), name)]


def _tool_namespace(namespace: Any) -> str | None:
    # Codex treats an omitted namespace as its built-in "functions" namespace.
    if not isinstance(namespace, str) or namespace in ("", "functions"):
        return None
    return namespace


def _distinct_tool_name(namespace: str | None, name: str, used: set[str]) -> str:
    """Allocate a valid flat name without merging distinct Responses identities."""
    qualified = f"{namespace}__{name}" if namespace else name
    candidate = anthropic_tool_name(qualified)
    if len(re.sub(r"[^a-zA-Z0-9_-]", "_", qualified)) <= 64 and candidate not in used:
        return candidate
    for salt in range(1_000):
        digest = hashlib.sha256(f"{salt}\0{namespace or ''}\0{name}".encode()).hexdigest()[:8]
        candidate = f"{anthropic_tool_name(qualified)[:55]}_{digest}"
        if candidate not in used:
            return candidate
    raise ValueError(f"Unable to assign a unique tool name for {qualified!r}")


def _flatten_tools(
    tools: list[Any] | None, namespace: str | None = None
) -> Iterator[tuple[str | None, dict[str, Any]]]:
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "namespace":
            child_namespace = str(tool.get("name") or "") or namespace
            yield from _flatten_tools(tool.get("tools"), child_namespace)
        elif tool.get("type") in ("function", "custom"):
            yield namespace, tool
        # Provider-hosted tools are handled separately from local tool identities.


def collect_tool_catalog(
    tools: list[Any] | None, history: list[Any] | None = None, *, log_duplicates: bool = True
) -> ToolCatalog:
    """Declare Responses tools to Anthropic without losing their namespaces."""
    entries: list[tuple[str | None, dict[str, Any]]] = []
    identities: set[tuple[str | None, str]] = set()
    for namespace, tool in _flatten_tools(tools):
        identity = (_tool_namespace(namespace), str(tool.get("name") or "tool"))
        if identity in identities:
            # The same tool declared twice; Anthropic rejects repeated names.
            if log_duplicates:
                log(f"dropping duplicate tool declaration for {identity[1]!r}")
            continue
        identities.add(identity)
        entries.append((namespace, tool))

    # Reserve names for historical identities too, including tools no longer
    # declared. A missing namespace remains default here; this bridge must not
    # guess the identity of old malformed calls from today's declarations.
    reserved = set(identities)
    for item in history or []:
        if isinstance(item, dict) and item.get("type") in ("function_call", "custom_tool_call"):
            reserved.add((_tool_namespace(item.get("namespace")), str(item.get("name") or "tool")))
    names: dict[tuple[str | None, str], str] = {}
    used: set[str] = set()

    def allocation_order(item: tuple[str | None, str]) -> tuple[bool, bool, bool, str, str]:
        # Declared tools claim names before history-only identities, so a retained
        # call can never change what Claude sees in the (cached) tool list. Names
        # that are already valid claim themselves before sanitized look-alikes.
        qualified = f"{item[0]}__{item[1]}" if item[0] else item[1]
        exact = anthropic_tool_name(qualified) == qualified
        return (item not in identities, not exact, item[0] is not None, item[0] or "", item[1])

    for namespace, original in sorted(reserved, key=allocation_order):
        names[(namespace, original)] = _distinct_tool_name(namespace, original, used)
        used.add(names[(namespace, original)])

    catalog_tools: list[dict[str, Any]] = []
    freeform: set[str] = set()
    renames: dict[str, str] = {}
    namespaces: dict[str, str] = {}
    for namespace, tool in entries:  # keep declaration order
        original = str(tool.get("name") or "tool")
        name = names[(_tool_namespace(namespace), original)]
        if tool.get("type") == "custom":
            declaration = {**custom_tool_schema(tool), "name": name}
            freeform.add(name)
        else:
            declaration = {
                "name": name,
                "description": str(tool.get("description") or ""),
                "input_schema": tool.get("parameters") or {"type": "object", "properties": {}},
            }
        if name != original:
            renames[name] = original
        if namespace:
            namespaces[name] = namespace
        catalog_tools.append(declaration)
    return ToolCatalog(catalog_tools, freeform, renames, namespaces, names)


def collect_tools(
    tools: list[Any] | None,
) -> tuple[list[dict[str, Any]], set[str], dict[str, str]]:
    """Return Anthropic tools, freeform tool names, and name-restoring renames."""
    catalog = collect_tool_catalog(tools)
    return catalog.tools, catalog.freeform, catalog.renames


def _betas_for(model: str, mode: CredentialMode) -> str:
    betas = list(API_KEY_BETAS if mode == "api-key" else CLAUDE_CODE_BETAS)
    if mode == "claude-code" and not any(
        model.startswith(prefix) for prefix in MODELS_WITHOUT_LONG_CONTEXT
    ):
        betas.insert(2, LONG_CONTEXT_BETA)
    if model in PREFIX_BOUND_THINKING_MODELS:
        betas.append(THINKING_BINDING_BETA)
    return ",".join(betas)


def _repair_trailing_assistant(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Build the user turn that closes a transcript ending on assistant items.

    Orphaned ``tool_use`` blocks become error tool results, matching how Codex
    recovers interrupted tool calls. Otherwise the model gets a plain
    continuation prompt so the transcript ends on a user message.
    """
    tool_use_ids: list[str] = []
    for message in reversed(messages):
        if message["role"] != "assistant":
            break
        for block in message["content"]:
            if block.get("type") == "tool_use" and block.get("id"):
                tool_use_ids.append(str(block["id"]))
    tool_use_ids.reverse()
    if tool_use_ids:
        return {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": "Tool output unavailable: the previous turn was interrupted.",
                    "is_error": True,
                }
                for tool_use_id in tool_use_ids
            ],
        }
    return {"role": "user", "content": [{"type": "text", "text": "Continue."}]}


HOSTED_SEARCH_RESULTS = {
    "web_search": "web_search_tool_result",
    "tool_search_tool_regex": "tool_search_tool_result",
}


def _drop_unpaired_search_blocks(messages: list[dict[str, Any]]) -> None:
    """Remove hosted search blocks that Anthropic would reject as unpaired.

    A call and its result normally share one assistant message. When Claude calls a client
    tool in the same turn, Anthropic holds the search until a user message holding only the
    client results, and answers it in the next assistant message. Keep both shapes. Drop
    halves lost to compaction or a provider switch, and a pending call whose tool results
    arrive with other content, such as steering text.
    """
    paired: set[tuple[int, str]] = set()  # (message index, call id)
    for index, message in enumerate(messages):
        if message["role"] != "assistant":
            continue
        content = message["content"]
        following = messages[index + 1] if index + 1 < len(messages) else None
        answer = messages[index + 2] if index + 2 < len(messages) else None
        can_defer = any(block.get("type") == "tool_use" for block in content) and (
            following is None
            or all(block.get("type") == "tool_result" for block in following["content"])
        )
        for call in content:
            if call.get("type") != "server_tool_use":
                continue
            result_type = HOSTED_SEARCH_RESULTS.get(call.get("name"))
            use_id = call.get("id")
            if not result_type or not use_id:
                continue

            def answered(candidate, result_type=result_type, use_id=use_id):
                return candidate is not None and any(
                    block.get("type") == result_type and block.get("tool_use_id") == use_id
                    for block in candidate["content"]
                )

            if answered(message):
                paired.add((index, use_id))
            elif can_defer and answer is None:
                paired.add((index, use_id))
            elif can_defer and answered(answer):
                paired.update({(index, use_id), (index + 2, use_id)})

    result_types = set(HOSTED_SEARCH_RESULTS.values())
    for index, message in enumerate(messages):
        if message["role"] != "assistant":
            continue
        content = message["content"]
        kept = []
        for block in content:
            if (
                block.get("type") == "server_tool_use"
                and block.get("name") in HOSTED_SEARCH_RESULTS
            ):
                if (index, block.get("id")) not in paired:
                    continue
            elif block.get("type") in result_types:
                if (index, block.get("tool_use_id")) not in paired:
                    continue
            kept.append(block)
        if len(kept) != len(content):
            log(f"dropped {len(content) - len(kept)} unpaired search block(s) from history")
            message["content"] = kept or [{"type": "text", "text": "(earlier search omitted)"}]


def _normalize_tool_turns(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Make replayed Codex tool calls a valid Anthropic assistant/user pair.

    Responses history stores parallel calls as separate assistant items. Anthropic
    requires their results together in the very next user message. Interrupted
    calls can also lack outputs entirely, so supply an explicit error result.
    """
    grouped: list[dict[str, Any]] = []
    for message in messages:
        grouped_with_previous = bool(
            grouped
            and grouped[-1]["role"] == message["role"]
            and (
                message["role"] == "assistant"
                or any(
                    block.get("type") == "tool_result"
                    for block in grouped[-1]["content"] + message["content"]
                )
            )
        )
        if grouped_with_previous:
            grouped[-1]["content"].extend(message["content"])
        else:
            grouped.append({"role": message["role"], "content": list(message["content"])})

    for index, message in enumerate(grouped):
        if message["role"] != "user":
            continue
        previous = grouped[index - 1] if index else None
        calls = previous["content"] if previous and previous["role"] == "assistant" else []
        use_ids = list(
            dict.fromkeys(
                str(block["id"])
                for block in calls
                if block.get("type") == "tool_use" and block.get("id")
            )
        )
        expected = set(use_ids)
        found: set[str] = set()
        results = []
        other = []
        unpaired = 0
        for block in message["content"]:
            if block.get("type") != "tool_result":
                other.append(block)
                continue
            use_id = str(block.get("tool_use_id") or "")
            if use_id in expected and use_id not in found:
                results.append(block)
                found.add(use_id)
                continue
            # Keep the evidence without inventing a corresponding tool invocation.
            unpaired += 1
            content = block["content"]
            label = "Historical tool output without a matching call in this turn:"
            if isinstance(content, list):
                other.append({"type": "text", "text": label})
                other.extend(content)
            else:
                other.append({"type": "text", "text": f"{label}\n{content}"})
        if unpaired:
            log(f"preserved {unpaired} unpaired tool result(s) as history content")
        missing = [use_id for use_id in use_ids if use_id not in found]
        if missing:
            results[:0] = [
                {
                    "type": "tool_result",
                    "tool_use_id": use_id,
                    "content": "Tool output unavailable: the previous turn was interrupted.",
                    "is_error": True,
                }
                for use_id in missing
            ]
            log(f"repaired {len(missing)} missing tool result(s) in replayed history")
        message["content"] = results + other
    _drop_unpaired_search_blocks(grouped)
    return grouped


def message_tail_hint(messages: list[dict[str, Any]], limit: int = 4) -> str:
    """Compact digest of a payload's last messages, for bridge logs."""
    parts: list[str] = []
    for message in messages[-limit:]:
        role = "assistant" if message["role"] == "assistant" else "user"
        kinds = sorted({str(block.get("type") or "?") for block in message["content"]})
        parts.append(f"{role[0]}:{'+'.join(kinds) if kinds else 'empty'}")
    return " > ".join(parts)


_CODEX_IDENTITY_LINE = re.compile(r"^You are (?:Codex|ChatGPT),[^.]*\. ?")
_CODEX_PERSONALITY_LINE = re.compile(r"^As (?:Codex|ChatGPT), (?:you|You) ")


def neutralize_codex_identity(instructions: str) -> str:
    """Remove harness identity claims while retaining the operating guidance."""
    lines = instructions.splitlines(keepends=True)
    result = []
    for line in lines:
        line = _CODEX_IDENTITY_LINE.sub("", line)
        result.append(_CODEX_PERSONALITY_LINE.sub("You ", line))
    return "".join(result)


def _reasoning_prefix_digests(
    body: dict[str, Any],
    input_items: list[Any],
    indices: set[int],
    *,
    omit_assistant_ids: bool = False,
) -> dict[int, str]:
    """Hash selected history prefixes using the existing replay envelope format."""
    if not indices:
        return {}
    instructions = json.dumps(
        body.get("instructions"), sort_keys=True, separators=(",", ":"), default=str
    )
    tools = json.dumps(body.get("tools"), sort_keys=True, separators=(",", ":"), default=str)
    suffix = f'],"instructions":{instructions},"tools":{tools}}}'.encode()
    prefix = hashlib.sha256(b'{"input":[')
    digests: dict[int, str] = {}
    last_index = max(indices)
    for index in range(last_index + 1):
        if index in indices:
            completed = prefix.copy()
            completed.update(suffix)
            digests[index] = completed.hexdigest()
        if index == last_index:
            break
        item = input_items[index]
        if index:
            prefix.update(b",")
        if (
            omit_assistant_ids and isinstance(item, dict)
            and item.get("type") == "message" and item.get("role") == "assistant"
        ):
            item = {key: value for key, value in item.items() if key != "id"}
        prefix.update(json.dumps(item, sort_keys=True, separators=(",", ":"), default=str).encode())
    return digests


def _web_search_replay_block(block: dict[str, Any]) -> bool:
    return block.get("type") in {"web_search_tool_result", "web_search_cited_text"} or (
        block.get("type") == "server_tool_use" and block.get("name") == "web_search"
    )


def _decode_reasoning_item(
    item: dict[str, Any],
    *,
    prefix_digest: str,
    profile_scope: str,
    web_search_prefix_digest: str | None = None,
) -> dict[str, Any] | None:
    encoded = item.get("encrypted_content")
    if (
        not isinstance(encoded, str)
        or len(encoded) > MAX_REASONING_ITEM_CHARS
        or not encoded.startswith(REASONING_ITEM_PREFIX)
    ):
        return None
    try:
        raw = base64.urlsafe_b64decode(encoded.removeprefix(REASONING_ITEM_PREFIX))
        if len(raw) > MAX_REASONING_BLOCK_BYTES:
            return None
        envelope = json.loads(raw)
    except (ValueError, binascii.Error, RecursionError):
        return None
    if (
        not isinstance(envelope, dict)
        or envelope.get("profile") != hashlib.sha256(profile_scope.encode()).hexdigest()[:16]
    ):
        return None
    web_search_envelope = envelope.get("prefix_kind") == "web_search"
    expected_prefix = web_search_prefix_digest if web_search_envelope else prefix_digest
    if expected_prefix is None or envelope.get("prefix") != expected_prefix:
        return None
    if "block_ref" in envelope:
        stored = load_thinking(envelope["block_ref"])
        if any(
            stored.get(key) != envelope.get(key)
            for key in ("profile", "prefix", "profile_name", "prefix_kind")
        ):
            raise ThinkingReplayError("Claude thinking replay reference does not match its scope.")
        envelope = stored
    block = envelope.get("block")
    if not isinstance(block, dict) or block.get("type") not in {
        "thinking",
        "redacted_thinking",
        "web_search_cited_text",
        *SEARCH_BLOCK_TYPES,
    }:
        return None
    if web_search_envelope != _web_search_replay_block(block):
        return None
    validate_search_block(block)
    return block


def translate_request(
    body: dict[str, Any],
    *,
    mode: CredentialMode = "api-key",
    profile_scope: str = "default",
    cache_config: ClaudeCacheConfig | None = None,
) -> tuple[dict[str, Any], set[str], dict[str, str]]:
    """Convert a Responses API request body into an Anthropic Messages payload."""
    catalog = collect_tool_catalog(body.get("tools"), body.get("input"))
    anthropic_tools, freeform, renames = catalog.tools, catalog.freeform, catalog.renames
    search = live_web_search(body.get("tools"))
    if search and all(tool["name"] != "web_search" for tool in anthropic_tools):
        anthropic_tools.append(search)

    system_blocks: list[dict[str, Any]] = []
    if mode == "claude-code":
        system_blocks.extend(dict(block) for block in CLAUDE_CODE_IDENTITY_BLOCKS)
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        system_blocks.append({"type": "text", "text": neutralize_codex_identity(instructions)})
        if anthropic_tools:
            system_blocks[-1]["text"] += "\n\n" + CLAUDE_PROGRESS_GUIDANCE

    messages: list[dict[str, Any]] = []

    def push(message: dict[str, Any]) -> None:
        if not message["content"]:
            return
        if (
            message["role"] == "user"
            and messages
            and messages[-1]["role"] == "user"
            and all(block.get("type") == "tool_result" for block in message["content"])
            and all(block.get("type") == "tool_result" for block in messages[-1]["content"])
        ):
            # Anthropic wants every tool_result for one assistant turn grouped
            # into a single user message.
            messages[-1]["content"].extend(message["content"])
            return
        messages.append(message)

    input_items = body.get("input") or []
    reasoning_indices = {
        index for index, item in enumerate(input_items)
        if isinstance(item, dict) and item.get("type") == "reasoning"
    }
    prefix_digests = _reasoning_prefix_digests(body, input_items, reasoning_indices)
    web_search_prefix_digests = (
        _reasoning_prefix_digests(body, input_items, reasoning_indices, omit_assistant_ids=True)
        if search else {}
    )
    for item_index, item in enumerate(input_items):
        if not isinstance(item, dict):
            push({"role": "user", "content": [{"type": "text", "text": str(item)}]})
            continue
        item_type = item.get("type")

        if item_type == "message":
            blocks: list[dict[str, Any]] = []
            role = item.get("role") or "user"
            for part in item.get("content") or []:
                if not isinstance(part, dict):
                    blocks.append({"type": "text", "text": str(part)})
                    continue
                part_type = part.get("type")
                if part_type in ("input_text", "output_text", "text"):
                    text = str(part.get("text") or "")
                    if role in ("system", "developer"):
                        text = neutralize_codex_identity(text)
                    blocks.append({"type": "text", "text": text})
                elif part_type == "input_image":
                    source = _image_source(str(part.get("image_url") or ""))
                    if source is not None:
                        blocks.append({"type": "image", "source": source})
            if blocks:
                push(
                    {
                        "role": "assistant" if role in ("assistant", "model") else "user",
                        "content": blocks,
                    }
                )

        elif item_type in ("function_call", "custom_tool_call"):
            call_id = str(item.get("call_id") or item.get("id") or "call")
            name = catalog.history_name(item.get("namespace"), str(item.get("name") or "tool"))
            if item_type == "custom_tool_call":
                tool_input: Any = {"input": str(item.get("input") or "")}
            else:
                raw = item.get("arguments")
                try:
                    tool_input = json.loads(raw) if isinstance(raw, str) else (raw or {})
                except json.JSONDecodeError:
                    tool_input = {"input": raw}
                if not isinstance(tool_input, dict):
                    tool_input = {"input": tool_input}
            push(
                {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": call_id, "name": name, "input": tool_input}
                    ],
                }
            )

        elif item_type in ("function_call_output", "custom_tool_call_output"):
            call_id = str(item.get("call_id") or item.get("id") or "")
            push(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": call_id,
                            "content": _tool_result_content(item.get("output")),
                        }
                    ],
                }
            )

        elif item_type == "reasoning":
            block = _decode_reasoning_item(
                item,
                prefix_digest=prefix_digests[item_index],
                profile_scope=profile_scope,
                web_search_prefix_digest=web_search_prefix_digests.get(item_index),
            )
            if block is None:
                continue
            if block["type"] == "web_search_cited_text":
                # The preceding Codex message contains clickable URLs. Restore the
                # original text and signed citations for Claude on this same prefix.
                if messages and messages[-1]["role"] == "assistant":
                    restored = block.get("blocks") or [{
                        "type": "text", "text": block["text"], "citations": block["citations"],
                    }]
                    messages[-1]["content"][-1:] = restored
            else:
                push({"role": "assistant", "content": [block]})
            continue

    if not messages:
        messages = [{"role": "user", "content": [{"type": "text", "text": ""}]}]

    messages = _normalize_tool_turns(messages)

    # Claude models reject assistant prefills: the transcript must end on a user
    # message. Codex can hand us one that does not, e.g. when a turn is
    # interrupted after a tool call and the transcript is replayed. Leave the
    # recorded turn alone and append the follow-up turn the model needs.
    if messages[-1]["role"] == "assistant":
        original_tail = message_tail_hint(messages)
        repair = _repair_trailing_assistant(messages)
        log(
            "trailing assistant turn repaired for Anthropic: "
            f"{len(repair['content'])} block(s) appended after {original_tail}"
        )
        messages.append(repair)

    _normalize_request_images(messages)

    payload: dict[str, Any] = {
        "model": body.get("model") or DEFAULT_MODEL,
        "max_tokens": int(body.get("max_output_tokens") or 32000),
        "messages": messages,
        "stream": True,
    }
    model = str(payload["model"])
    reasoning = body.get("reasoning")
    requested_effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
    effort = claude_effort(model, requested_effort)
    if effort:
        payload["output_config"] = {"effort": effort}
    if model in MODERN_CLAUDE_MODELS:
        payload["thinking"] = {"type": "adaptive", "display": "summarized"}
        if model in PREFIX_BOUND_THINKING_MODELS:
            # Codex rewrites the prefix between turns (compaction, routed
            # instructions, tool catalog changes). A mismatched block then only
            # loses that block's reasoning continuity instead of the turn.
            payload["thinking"]["block_binding"] = {
                "prefix_mismatch_behavior": "drop_block"
            }
        # Thinking and visible output share the cap. Respect explicit caller caps.
        if not body.get("max_output_tokens"):
            payload["max_tokens"] = 128000
    if system_blocks:
        payload["system"] = system_blocks
    if anthropic_tools:
        payload["tools"] = anthropic_tools
        tool_choice = body.get("tool_choice")
        if tool_choice == "none":
            payload["tool_choice"] = {"type": "none"}
        elif tool_choice == "required":
            if model in FORCED_TOOL_CHOICE_UNSUPPORTED:
                payload["tool_choice"] = {"type": "auto"}
                payload.setdefault("system", []).append(
                    {
                        "type": "text",
                        "text": "You must call at least one available tool before replying.",
                    }
                )
            else:
                payload["tool_choice"] = {"type": "any"}
        elif isinstance(tool_choice, dict) and tool_choice.get("type") in {"function", "custom"}:
            identity = (
                _tool_namespace(tool_choice.get("namespace")), str(tool_choice.get("name") or "")
            )
            declared = {
                (_tool_namespace(namespace), str(tool.get("name") or "tool"))
                for namespace, tool in _flatten_tools(body.get("tools"))
                if tool.get("type") == tool_choice["type"]
            }
            if identity not in declared and not tool_choice.get("namespace"):
                # A bare name worked before namespaces were preserved; keep accepting
                # it when exactly one declared tool of that kind carries the name.
                matches = [item for item in declared if item[1] == identity[1]]
                if len(matches) == 1:
                    identity = matches[0]
            if identity not in declared:
                raise ValueError("Requested tool is not in the available tool list")
            name = catalog.names[identity]
            payload["tools"] = [tool for tool in anthropic_tools if tool["name"] == name]
            if not payload["tools"]:
                raise ValueError("Requested tool is not in the available tool list")
            if model in FORCED_TOOL_CHOICE_UNSUPPORTED:
                payload["tool_choice"] = {"type": "auto"}
                payload.setdefault("system", []).append(
                    {
                        "type": "text",
                        "text": f"You must call the available {name} tool before replying.",
                    }
                )
            else:
                payload["tool_choice"] = {"type": "tool", "name": name}
        else:
            payload["tool_choice"] = {"type": "auto"}
    defer_large_catalog(payload)
    apply_prompt_cache(payload, cache_config or ClaudeCacheConfig())
    return payload, freeform, renames


def anthropic_headers(token: str, model: str, mode: CredentialMode) -> dict[str, str]:
    """Headers Claude/Codex traffic uses; subscription mode mirrors Claude Code."""
    headers = {
        "anthropic-version": "2023-06-01",
        "anthropic-beta": _betas_for(model, mode),
        "content-type": "application/json",
        "accept": "text/event-stream",
    }
    if mode == "claude-code":
        headers["authorization"] = f"Bearer {token}"
        headers["user-agent"] = CLAUDE_CODE_SDK_USER_AGENT
        headers["x-app"] = "cli"
        headers["anthropic-dangerous-direct-browser-access"] = "true"
    else:
        headers["x-api-key"] = token
    return headers


def anthropic_stream(
    credentials: ApiKeyCredential | ClaudeCodeCredential,
    payload: dict[str, Any],
    *,
    urlopen: Callable[..., Any] = urllib.request.urlopen,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ``(event_type, data)`` pairs from Anthropic's SSE stream."""
    model = str(payload.get("model") or DEFAULT_MODEL)
    request = urllib.request.Request(
        ANTHROPIC_MESSAGES_URL,
        data=json.dumps(payload).encode(),
        method="POST",
        headers=anthropic_headers(credentials.token(), model, credentials.mode),
    )
    try:
        response = urlopen(request, timeout=PROGRESS_TIMEOUT_SECONDS)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        from .provider_failures import record, safe_error_code

        record("claude", exc.code, safe_error_code(detail))
        if exc.code in (401, 403):
            credentials.invalidate()
        if exc.code == 429:
            raise UpstreamRateLimitError(
                f"anthropic 429: {detail[:400]}",
                parse_unified_rate_limits(getattr(exc, "headers", None)),
            ) from exc
        raise CredentialError(f"anthropic {exc.code}: {detail[:400]}") from exc

    with response:
        # Anthropic reports subscription usage on every Messages response, so
        # forward it once, before the content events Codex consumes.
        snapshot = parse_unified_rate_limits(getattr(response, "headers", None))
        if snapshot is not None:
            yield RATE_LIMIT_EVENT, snapshot
        event_type = ""
        for raw_line in response:
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if line.startswith("event:"):
                event_type = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip()
                if not data:
                    continue
                try:
                    parsed = json.loads(data)
                except json.JSONDecodeError:
                    continue
                yield event_type or str(parsed.get("type") or "message"), parsed
            elif line.startswith(":"):
                yield "ping", {}
            elif not line:
                event_type = ""


# --------------------------------------------------------------------------- #
# Stream translation
# --------------------------------------------------------------------------- #


class ResponsesStream:
    """Builds Responses API SSE events from an Anthropic message stream."""

    def __init__(
        self,
        response_id: str,
        model: str,
        freeform: set[str] | None = None,
        renames: dict[str, str] | None = None,
        request_body: dict[str, Any] | None = None,
        profile_scope: str = "default",
        profile_name: str | None = None,
        namespaces: dict[str, str] | None = None,
    ) -> None:
        self.response_id = response_id
        self.model = model
        self.request_body = request_body or {}
        # Anything not passed explicitly is derived from the declarations the request
        # was translated with, so a call returns under its declared name and namespace.
        catalog = collect_tool_catalog(
            self.request_body.get("tools"), self.request_body.get("input"), log_duplicates=False
        )
        self.freeform = freeform if freeform is not None else catalog.freeform
        self.renames = renames if renames is not None else catalog.renames
        self.namespaces = namespaces if namespaces is not None else catalog.namespaces
        self.profile_scope = profile_scope
        self.profile_name = profile_name
        self.reasoning_history = list(self.request_body.get("input") or [])
        self.blocks: dict[int, dict[str, Any]] = {}
        self.items: list[dict[str, Any]] = []
        self.usage = {"input_tokens": 0, "output_tokens": 0}
        self.anthropic_usage: dict[str, Any] = {}
        self.actual_model = model
        self.stop_reason: str | None = None
        self.pending_text: dict[str, Any] | None = None
        self.open_text: dict[str, Any] | None = None
        self.terminal_error = False
        self.item_counter = 0
        # Item ids are recorded into the Codex transcript, so they must stay
        # unique across the requests of one turn. Scope them to the response.
        self.item_scope = response_id.removeprefix("resp_")[:10] or "0"

    def _next_item_id(self, prefix: str) -> str:
        self.item_counter += 1
        return f"{prefix}_{self.item_scope}_{self.item_counter}"

    def _output_index(self, block: dict[str, Any]) -> int:
        """Assign an item's response output index when it is first emitted."""
        index = block.get("output_index")
        if index is None:
            index = len(self.items)
            block["output_index"] = index
        return int(index)

    @staticmethod
    def sse(event: str, data: dict[str, Any]) -> bytes:
        return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()

    def feed(self, event_type: str, data: dict[str, Any]) -> list[bytes]:
        if self.terminal_error:
            return []
        handler = getattr(self, f"_on_{event_type}", None)
        if handler is None:
            return []
        return list(handler(data) or [])

    # -- handlers ----------------------------------------------------------- #

    def _update_usage(self, usage: dict[str, Any]) -> None:
        # Streaming usage counters are cumulative snapshots, not additive deltas.
        for key in (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
            "cache_creation",
        ):
            if key in usage:
                if key == "cache_creation" and isinstance(usage[key], dict):
                    previous = self.anthropic_usage.get(key) or {}
                    self.anthropic_usage[key] = {**previous, **usage[key]}
                else:
                    self.anthropic_usage[key] = usage[key]
        self.usage = normalize_anthropic_usage(self.anthropic_usage)

    def _on_message_start(self, data: dict[str, Any]) -> Iterator[bytes]:
        usage = (data.get("message") or {}).get("usage") or {}
        self.actual_model = str((data.get("message") or {}).get("model") or self.model)
        self._update_usage(usage)
        yield self.sse(
            "response.created",
            {
                "type": "response.created",
                "response": {
                    "id": self.response_id,
                    "object": "response",
                    "status": "in_progress",
                    "model": self.model,
                },
            },
        )

    def _on_content_block_start(self, data: dict[str, Any]) -> Iterator[bytes]:
        index = int(data.get("index") or 0)
        block = data.get("content_block") or {}
        block_type = block.get("type")
        if self.pending_text is None and self.open_text is not None:
            self.pending_text = self.open_text
        self.open_text = None
        if self.pending_text is not None:
            if block_type == "text":
                self.blocks[index] = self.pending_text
                self.pending_text = None
                self.open_text = self.blocks[index]
                self.open_text["citations"].extend(block.get("citations") or [])
                native_block = dict(block)
                native_block["text"] = ""
                self.open_text["native_text_blocks"].append(native_block)
                initial_text = str(block.get("text") or "")
                if initial_text:
                    yield from self._on_content_block_delta({
                        "index": index, "delta": {"type": "text_delta", "text": initial_text}
                    })
                return
            yield from self._finish_pending_text("commentary")
            if self.terminal_error:
                return
        if block_type == "text":
            self.blocks[index] = {
                "kind": "text",
                "item_id": self._next_item_id("msg"),
                "text": str(block.get("text") or ""),
                "citations": list(block.get("citations") or []),
                "native_text_blocks": [dict(block)],
                "output_index": None,
                "announced": False,
                "done": False,
            }
            self.blocks[index]["native_text_blocks"][0].setdefault("text", "")
            self.open_text = self.blocks[index]
        elif block_type == "tool_use":
            name = str(block.get("name") or "tool")
            self.blocks[index] = {
                "kind": "tool_use",
                "item_id": self._next_item_id("ctc" if name in self.freeform else "fc"),
                "call_id": str(block.get("id") or "call"),
                "name": name,
                "json": "",
                "output_index": None,
            }
        elif block_type in ("thinking", "redacted_thinking", *SEARCH_BLOCK_TYPES):
            self.blocks[index] = {
                "kind": "thinking",
                "content": dict(block),
                "output_index": None,
            }
            if block_type == "thinking":
                state = self.blocks[index]
                state["item_id"] = self._next_item_id("rs")
                state["output_index"] = len(self.items)
                item = {
                    "type": "reasoning",
                    "id": state["item_id"],
                    "summary": [],
                    "content": None,
                    "encrypted_content": None,
                }
                self.items.append(item)
                yield self.sse(
                    "response.output_item.added",
                    {
                        "type": "response.output_item.added",
                        "output_index": state["output_index"],
                        "item": item,
                    },
                )
                yield self.sse(
                    "response.reasoning_summary_part.added",
                    {
                        "type": "response.reasoning_summary_part.added",
                        "item_id": state["item_id"],
                        "output_index": state["output_index"],
                        "summary_index": 0,
                        "part": {"type": "summary_text", "text": ""},
                    },
                )
        return
        yield  # pragma: no cover - keeps this handler a generator

    def _on_content_block_delta(self, data: dict[str, Any]) -> Iterator[bytes]:
        block = self.blocks.get(int(data.get("index") or 0))
        if block is None:
            return
        delta = data.get("delta") or {}
        delta_type = delta.get("type")
        if block["kind"] == "thinking" and delta_type == "input_json_delta":
            block["json"] = block.get("json", "") + str(delta.get("partial_json") or "")
        elif block["kind"] == "thinking" and delta_type == "thinking_delta":
            content = block["content"]
            content["thinking"] = str(content.get("thinking") or "") + str(
                delta.get("thinking") or ""
            )
            if "item_id" in block and (
                text := summary_delta(block, str(delta.get("thinking") or ""))
            ):
                yield self.sse(
                    "response.reasoning_summary_text.delta",
                    {
                        "type": "response.reasoning_summary_text.delta",
                        "item_id": block["item_id"],
                        "output_index": block["output_index"],
                        "summary_index": 0,
                        "delta": text,
                    },
                )
        elif block["kind"] == "thinking" and delta_type == "signature_delta":
            content = block["content"]
            content["signature"] = str(content.get("signature") or "") + str(
                delta.get("signature") or ""
            )
        elif block["kind"] == "text" and delta_type == "citations_delta":
            citation = delta.get("citation")
            if isinstance(citation, dict) and citation.get("type") == "web_search_result_location":
                block["citations"].append(citation)
                native_block = block["native_text_blocks"][-1]
                if not isinstance(native_block.get("citations"), list):
                    native_block["citations"] = []
                native_block["citations"].append(citation)
        elif block["kind"] == "text" and delta_type == "text_delta":
            text = str(delta.get("text") or "")
            block["text"] += text
            block["native_text_blocks"][-1]["text"] += text
            if text:
                output_index = self._output_index(block)
                if not block["announced"]:
                    # Codex tracks an "active item" for text deltas and panics
                    # when a delta arrives before the item is announced.
                    block["announced"] = True
                    yield self.sse(
                        "response.output_item.added",
                        {
                            "type": "response.output_item.added",
                            "output_index": output_index,
                            "item": {
                                "type": "message",
                                "id": block["item_id"],
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": ""}],
                            },
                        },
                    )
                yield self.sse(
                    "response.output_text.delta",
                    {
                        "type": "response.output_text.delta",
                        "item_id": block["item_id"],
                        "output_index": output_index,
                        "content_index": 0,
                        "delta": text,
                    },
                )
        elif block["kind"] == "tool_use" and delta_type == "input_json_delta":
            block["json"] += str(delta.get("partial_json") or "")

    def _on_content_block_stop(self, data: dict[str, Any]) -> Iterator[bytes]:
        block = self.blocks.get(int(data.get("index") or 0))
        if block is None:
            return
        if block.get("kind") == "text":
            # Keep streaming deltas, but defer item completion until the next
            # block or stop reason identifies commentary versus final answer.
            self.pending_text = block
            self.open_text = None
            return
        if block.get("kind") != "tool_use":
            if block.get("kind") == "thinking":
                if block.get("json"):
                    block["content"]["input"] = json.loads(block["json"])
                web_search = _web_search_replay_block(block["content"])
                history_length = len(self.reasoning_history)
                envelope = {
                    "profile": hashlib.sha256(self.profile_scope.encode()).hexdigest()[:16],
                    "prefix": _reasoning_prefix_digests(
                        self.request_body,
                        self.reasoning_history,
                        {history_length},
                        omit_assistant_ids=web_search,
                    )[history_length],
                    "block": block["content"],
                }
                if web_search:
                    # Codex removes response message IDs when resending the prefix.
                    envelope["prefix_kind"] = "web_search"
                if self.profile_name:
                    envelope["profile_name"] = self.profile_name
                encoded = json.dumps(envelope, separators=(",", ":")).encode()
                try:
                    validate_search_block(block["content"])
                    if (
                        block["content"].get("type") in SEARCH_BLOCK_TYPES
                        or web_search
                        or len(encoded) > MAX_REASONING_BLOCK_BYTES
                    ):
                        # The signed block must be returned verbatim to Claude,
                        # but must not inflate the Codex context item. Persist it
                        # before emitting a small, profile/prefix-bound reference.
                        digest = store_thinking(encoded)
                        envelope.pop("block")
                        envelope["block_ref"] = digest
                        encoded = json.dumps(envelope, separators=(",", ":")).encode()
                except ThinkingReplayError as exc:
                    if block.get("output_index") is not None:
                        self.items.pop(block["output_index"])
                    self.terminal_error = True
                    yield self.sse(
                        "response.failed",
                        {
                            "type": "response.failed",
                            "response": {
                                "id": self.response_id,
                                "status": "failed",
                                "error": {
                                    "code": "invalid_prompt",
                                    "message": str(exc),
                                },
                            },
                        },
                    )
                    return
                else:
                    output_index = block.get("output_index")
                    announced = output_index is not None
                    if output_index is None:
                        output_index = len(self.items)
                    preview = block.get("summary_text", "")
                    item = {
                        "type": "reasoning",
                        "id": block["item_id"] if announced else self._next_item_id("rs"),
                        "summary": [{"type": "summary_text", "text": preview}] if preview else [],
                        "content": None,
                        "encrypted_content": REASONING_ITEM_PREFIX
                        + base64.urlsafe_b64encode(encoded).decode(),
                    }
                    if announced:
                        self.items[output_index] = item
                        yield self.sse(
                            "response.reasoning_summary_text.done",
                            {
                                "type": "response.reasoning_summary_text.done",
                                "item_id": item["id"],
                                "output_index": output_index,
                                "summary_index": 0,
                                "text": preview,
                            },
                        )
                        yield self.sse(
                            "response.reasoning_summary_part.done",
                            {
                                "type": "response.reasoning_summary_part.done",
                                "item_id": item["id"],
                                "output_index": output_index,
                                "summary_index": 0,
                                "part": {"type": "summary_text", "text": preview},
                            },
                        )
                    else:
                        self.items.append(item)
                    self.reasoning_history.append(item)
                    if not announced:
                        yield self.sse(
                            "response.output_item.added",
                            {
                                "type": "response.output_item.added",
                                "output_index": output_index,
                                "item": item,
                            },
                        )
                    yield self.sse(
                        "response.output_item.done",
                        {
                            "type": "response.output_item.done",
                            "output_index": output_index,
                            "item": item,
                        },
                    )
            return
        try:
            parsed = json.loads(block["json"]) if block["json"].strip() else {}
        except json.JSONDecodeError:
            parsed = {"input": block["json"]}
        if not isinstance(parsed, dict):
            parsed = {"input": parsed}
        output_index = self._output_index(block)
        name = block["name"]
        original = self.renames.get(name, name)
        namespace = self.namespaces.get(name)
        if name in self.freeform:
            raw_input = parsed.get("input")
            if not isinstance(raw_input, str):
                raw_input = json.dumps(raw_input) if raw_input is not None else block["json"]
            item = {
                "type": "custom_tool_call",
                "id": block["item_id"],
                "call_id": block["call_id"],
                "name": original,
                "input": raw_input,
            }
            if namespace:
                item["namespace"] = namespace
            # Codex renders freeform tool input from this delta event.
            yield self.sse(
                "response.custom_tool_call_input.delta",
                {
                    "type": "response.custom_tool_call_input.delta",
                    "item_id": block["item_id"],
                    "call_id": block["call_id"],
                    "delta": raw_input,
                },
            )
        else:
            item = {
                "type": "function_call",
                "id": block["item_id"],
                "call_id": block["call_id"],
                "name": original,
                "arguments": json.dumps(parsed),
            }
            if namespace:
                item["namespace"] = namespace
        self.items.append(item)
        self.reasoning_history.append(item)
        yield self.sse(
            "response.output_item.added",
            {
                "type": "response.output_item.added",
                "output_index": output_index,
                "item": item,
            },
        )
        yield self.sse(
            "response.output_item.done",
            {
                "type": "response.output_item.done",
                "output_index": output_index,
                "item": item,
            },
        )

    def _on_message_delta(self, data: dict[str, Any]) -> Iterator[bytes]:
        usage = data.get("usage") or {}
        self._update_usage(usage)
        stop_reason = (data.get("delta") or {}).get("stop_reason")
        if stop_reason:
            self.stop_reason = str(stop_reason)
        return
        yield  # pragma: no cover - keeps this handler a generator

    def _emit_text_item(self, block: dict[str, Any], phase: str) -> Iterator[bytes]:
        """Emit a finished assistant text block as a completed message item."""
        if block.get("done"):
            return
        block["done"] = True
        text = str(block.get("text") or "")
        if not text:
            return
        output_index = self._output_index(block)
        if not block.get("announced"):
            # A block can carry its whole text in ``content_block_start``.
            # Announce it so Codex has an active item for the completed text.
            block["announced"] = True
            yield self.sse(
                "response.output_item.added",
                {
                    "type": "response.output_item.added",
                    "output_index": output_index,
                    "item": {
                        "type": "message",
                        "id": block["item_id"],
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": ""}],
                    },
                },
            )
        urls = dict.fromkeys(
            citation["url"]
            for citation in block["citations"]
            if isinstance(citation.get("url"), str)
            and re.fullmatch(r"https?://[^\s<>\x00-\x1f\x7f]+", citation["url"])
        )
        if urls:
            links = " ".join(f"[{index}](<{url}>)" for index, url in enumerate(urls, 1))
            suffix = " " + links
            text += suffix
            yield self.sse(
                "response.output_text.delta",
                {
                    "type": "response.output_text.delta",
                    "item_id": block["item_id"],
                    "output_index": output_index,
                    "content_index": 0,
                    "delta": suffix,
                },
            )
        item = {
            "type": "message",
            "id": block["item_id"],
            "role": "assistant",
            "phase": phase,
            "content": [{"type": "output_text", "text": text}],
        }
        self.items.append(item)
        self.reasoning_history.append(item)
        yield self.sse(
            "response.output_item.done",
            {
                "type": "response.output_item.done",
                "output_index": output_index,
                "item": item,
            },
        )

    def _finish_pending_text(self, phase: str) -> Iterator[bytes]:
        block = self.pending_text
        if block is None:
            return
        self.pending_text = None
        # Joined text blocks may share the same object; stop markers can be
        # absent in older/nonstandard streams, so complete it only once.
        if block.get("done"):
            return
        if block["text"] and block["citations"]:
            # Prepare the signed replay reference before exposing a final item.
            # Its prefix includes the exact text item, so buffer its events and
            # the replay events together until persistence has succeeded.
            text_events = list(self._emit_text_item(block, phase))
            index = next(i for i, candidate in self.blocks.items() if candidate is block)
            self.blocks[index] = {
                "kind": "thinking",
                "content": {
                    "type": "web_search_cited_text",
                    "text": block["text"],
                    "citations": block["citations"],
                    "blocks": block["native_text_blocks"],
                },
            }
            replay_events = list(self._on_content_block_stop({"index": index}))
            if self.terminal_error:
                yield from replay_events
                return
            yield from text_events
            yield from replay_events
        else:
            yield from self._emit_text_item(block, phase)

    def _on_message_stop(self, data: dict[str, Any]) -> Iterator[bytes]:
        phase = (
            "final_answer" if self.stop_reason in {"end_turn", "stop_sequence", "refusal"}
            else "commentary"
        )
        if self.pending_text is None:
            self.pending_text = next(
                (block for block in reversed(list(self.blocks.values()))
                 if block.get("kind") == "text" and not block.get("done")),
                None,
            )
        yield from self._finish_pending_text(phase)
        if self.terminal_error:
            return
        total = self.usage["input_tokens"] + self.usage["output_tokens"]
        if self.stop_reason == "refusal" and not any(
            item.get("type") == "message" for item in self.items
        ):
            output_index = len(self.items)
            item = {
                "type": "message",
                "id": self._next_item_id("msg"),
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Claude declined this request."}],
            }
            self.items.append(item)
            self.reasoning_history.append(item)
            yield self.sse(
                "response.output_item.added",
                {"type": "response.output_item.added", "output_index": output_index, "item": item},
            )
            yield self.sse(
                "response.output_item.done",
                {"type": "response.output_item.done", "output_index": output_index, "item": item},
            )
        incomplete = self.stop_reason in {"max_tokens", "model_context_window_exceeded"}
        event = "response.completed"
        incomplete_reason = None
        if incomplete:
            incomplete_reason = (
                "model_context_window_exceeded"
                if self.stop_reason == "model_context_window_exceeded"
                else "max_output_tokens"
            )
            notice = (
                "AgentRoute: Claude stopped because its context window was full."
                if incomplete_reason == "model_context_window_exceeded"
                else "AgentRoute: Claude stopped at its response token limit."
            )
            output_index = len(self.items)
            item = {
                "type": "message",
                "id": self._next_item_id("msg"),
                "role": "assistant",
                "phase": "commentary",
                "content": [{"type": "output_text", "text": notice}],
            }
            self.items.append(item)
            self.reasoning_history.append(item)
            yield self.sse(
                "response.output_item.added",
                {"type": "response.output_item.added", "output_index": output_index, "item": item},
            )
            yield self.sse(
                "response.output_item.done",
                {"type": "response.output_item.done", "output_index": output_index, "item": item},
            )
        response: dict[str, Any] = {
            "id": self.response_id,
            "object": "response",
            "status": "completed",
            "model": self.model,
            "output": self.items,
            "usage": {
                "input_tokens": self.usage["input_tokens"],
                "input_tokens_details": {
                    "cached_tokens": self.usage.get("cached_input_tokens", 0),
                    "cache_write_tokens": self.usage.get("cache_write_input_tokens", 0),
                },
                "output_tokens": self.usage["output_tokens"],
                "output_tokens_details": None,
                "total_tokens": total,
            },
        }
        metadata = {}
        if self.profile_name:
            metadata["agentroute_claude_profile"] = self.profile_name
        if incomplete_reason:
            metadata["agentroute_incomplete_reason"] = incomplete_reason
        if metadata:
            response["metadata"] = metadata
        yield self.sse(
            event,
            {"type": event, "response": response},
        )

    def _on_error(self, data: dict[str, Any]) -> Iterator[bytes]:
        yield from self._finish_pending_text("commentary")
        if self.terminal_error:
            return
        error = data.get("error") or {}
        yield self.sse(
            "response.failed",
            {
                "type": "response.failed",
                "response": {
                    "id": self.response_id,
                    "status": "failed",
                    "error": {
                        "code": str(error.get("type") or "api_error"),
                        "message": str(error.get("message") or "unknown error"),
                    },
                },
            },
        )


# --------------------------------------------------------------------------- #
# Model catalog
# --------------------------------------------------------------------------- #


def catalog_from_config(config: Any, backend_name: str = "claude") -> list[tuple[str, int]]:
    """Derive ``(slug, context_window)`` entries from an AgentRoute backend."""
    backend = getattr(config, "backends", {}).get(backend_name)
    if backend is None:
        return [(DEFAULT_MODEL, DEFAULT_CONTEXT_WINDOW)]
    seen: list[str] = []
    for tier in ("fast", "normal", "smart", "max", "yolo"):
        target = backend.tiers.get(tier)
        if target and target.model not in seen:
            seen.append(target.model)
    for target in backend.models.values():
        if target.model not in seen:
            seen.append(target.model)
    for other in config.backends.values():
        if other.enabled and other.base_url == backend.base_url:
            for target in other.tiers.values():
                if target.model not in seen:
                    seen.append(target.model)
            if other.review_model and other.review_model not in seen:
                seen.append(other.review_model)
    return [
        (model, 1_000_000 if model in MODERN_CLAUDE_MODELS else DEFAULT_CONTEXT_WINDOW)
        for model in seen
    ] or [(DEFAULT_MODEL, DEFAULT_CONTEXT_WINDOW)]


def model_catalog(
    models: list[tuple[str, int]] | None = None,
) -> dict[str, Any]:
    """Build the Codex model descriptor list for ``GET /v1/models``."""
    entries = models or [(DEFAULT_MODEL, DEFAULT_CONTEXT_WINDOW)]
    descriptors = [
        {
            "slug": slug,
            "display_name": slug,
            "description": "Claude served through the AgentRoute bridge.",
            # Keep model metadata neutral. The Codex harness supplies its own
            # operational instructions; a provider descriptor must not tell
            # Claude that it is Codex or another named model.
            "model_messages": {"instructions_template": ""},
            "default_reasoning_level": (
                "medium"
                if slug == "claude-haiku-5-5"
                else "high"
                if slug in EFFORT_MODELS
                else None
            ),
            "supported_reasoning_levels": [
                {
                    "effort": "ultra" if level == "max" else level,
                    "description": f"Claude {level} effort",
                }
                for level in CLAUDE_EFFORT_LEVELS
            ]
            if slug in EFFORT_MODELS
            else [],
            "shell_type": "unified_exec",
            "visibility": "list",
            "supported_in_api": True,
            "priority": 40,
            "availability_nux": None,
            "upgrade": None,
            "default_reasoning_summary": "none",
            "support_verbosity": False,
            "default_verbosity": None,
            "apply_patch_tool_type": "freeform",
            "truncation_policy": {"mode": "bytes", "limit": 10000},
            "effective_context_window_percent": 85 if slug == "claude-haiku-5-5" else 95,
            "experimental_supported_tools": [],
            "supports_reasoning_summary_parameter": False,
            "context_window": context_window,
            "max_context_window": context_window,
            # Claude models accept images, and the bridge translates them, so
            # declaring text only would make Codex refuse `view_image` and strip
            # attachments before the model ever saw them.
            "input_modalities": ["text", "image"],
            "supports_search_tool": False,
            "supports_experimental_context": False,
            "use_responses_lite": False,
            "supports_reasoning_effort_updates": slug in EFFORT_MODELS,
            "node_repl_auto_review_required": True,
            "node_repl_disabled": False,
        }
        for slug, context_window in entries
    ]
    return {
        "object": "list",
        "data": [{"id": slug} for slug, _ in entries],
        "models": descriptors,
    }


# --------------------------------------------------------------------------- #
# Subscription usage
# --------------------------------------------------------------------------- #


def _lower_headers(headers: Any) -> dict[str, str]:
    """Return header pairs keyed by lowercase name, or ``{}`` when there are none."""
    items = getattr(headers, "items", None)
    if items is None:
        return {}
    return {str(name).lower(): str(value) for name, value in items()}


def _number(raw: Any) -> float | None:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _unified_percent(raw: Any) -> float | None:
    """Convert a unified utilization value into a used percentage.

    Anthropic sends utilization as a fraction (``0.74`` means 74%), so values at
    or below 1 are scaled and larger values are read as percentages already.
    """
    value = _number(raw)
    if value is None or value < 0:
        return None
    return round(value * 100 if value <= 1 else value, 1)


def parse_unified_rate_limits(headers: Any) -> dict[str, Any] | None:
    """Normalize Anthropic's unified rate-limit headers into a JSON snapshot."""
    values = _lower_headers(headers)
    if not values:
        return None
    windows: dict[str, dict[str, Any]] = {}
    for infix, key, window_minutes in UNIFIED_WINDOWS:
        used = values.get(f"{UNIFIED_RATE_LIMIT_NAMESPACE}-{infix}-utilization")
        percent = _unified_percent(used)
        if percent is None:
            continue
        window: dict[str, Any] = {
            "used_percent": percent,
            "window_minutes": window_minutes,
            "resets_at": None,
        }
        reset = values.get(f"{UNIFIED_RATE_LIMIT_NAMESPACE}-{infix}-reset")
        if reset is not None and reset.lstrip("-").isdigit():
            window["resets_at"] = int(reset)
        status = values.get(f"{UNIFIED_RATE_LIMIT_NAMESPACE}-{infix}-status")
        if status:
            window["status"] = status
        windows[key] = window
    if not windows:
        return None
    snapshot: dict[str, Any] = {"captured_at": int(time.time()), "windows": windows}
    for key, suffix in (
        ("status", "status"),
        ("representative_claim", "representative-claim"),
        ("fallback_status", "fallback"),
        ("overage_status", "overage-status"),
        ("overage_disabled_reason", "overage-disabled-reason"),
    ):
        raw = values.get(f"{UNIFIED_RATE_LIMIT_NAMESPACE}-{suffix}")
        if raw:
            snapshot[key] = raw
    return snapshot


def codex_rate_limit_headers(snapshot: dict[str, Any] | None) -> dict[str, str]:
    """Translate a unified snapshot into the limit headers Codex renders.

    Codex discovers limit families from ``x-<family>-primary-used-percent`` and
    labels the windows by their length, so the five-hour session becomes the
    primary window and the seven-day limit the secondary one.
    """
    if not isinstance(snapshot, dict):
        return {}
    windows = snapshot.get("windows")
    if not isinstance(windows, dict):
        return {}
    family = CODEX_RATE_LIMIT_FAMILY
    headers: dict[str, str] = {f"x-{family}-limit-name": CODEX_RATE_LIMIT_NAME}
    for slot, key in (("primary", "five_hour"), ("secondary", "seven_day")):
        window = windows.get(key)
        if not isinstance(window, dict):
            continue
        percent = _number(window.get("used_percent"))
        minutes = _number(window.get("window_minutes"))
        if percent is None or minutes is None:
            continue
        headers[f"x-{family}-{slot}-used-percent"] = f"{percent:g}"
        headers[f"x-{family}-{slot}-window-minutes"] = str(int(minutes))
        reset = window.get("resets_at")
        if reset is not None:
            headers[f"x-{family}-{slot}-reset-at"] = str(int(reset))
    if len(headers) == 1:
        return {}
    return headers


def describe_usage(snapshot: dict[str, Any] | None) -> str:
    """Summarize a snapshot for the bridge log, e.g. ``5h 79%; 7d 9%``."""
    if not isinstance(snapshot, dict):
        return "usage unknown"
    windows = snapshot.get("windows")
    if not isinstance(windows, dict):
        return "usage unknown"
    parts = []
    for label, key in (("5h", "five_hour"), ("7d", "seven_day")):
        window = windows.get(key)
        if isinstance(window, dict) and window.get("used_percent") is not None:
            parts.append(f"{label} {window['used_percent']:g}%")
    return "; ".join(parts) if parts else "usage unknown"


def usage_state_path() -> Path:
    """Return the tracked-usage file AgentRoute keeps for the bridge."""
    override = os.environ.get("AGENTROUTE_HOME")
    home = Path(override).expanduser() if override else Path.home() / ".agentroute"
    return home / "state" / USAGE_STATE_FILE


def read_usage_state(path: Path | None = None) -> dict[str, Any]:
    """Read the tracked-usage file, treating anything unreadable as empty."""
    target = path or usage_state_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record_usage_snapshot(snapshot: dict[str, Any], path: Path | None = None) -> Path | None:
    """Persist the newest usage sample so AgentRoute can report it later.

    Failures are logged and swallowed: usage tracking must never break a turn.
    """
    target = path or usage_state_path()
    state = read_usage_state(target)
    captured_at = datetime.now(timezone.utc).isoformat()
    state["snapshot"] = snapshot
    state["updated_at"] = captured_at
    windows = snapshot.get("windows") if isinstance(snapshot.get("windows"), dict) else {}
    sample: dict[str, Any] = {"at": captured_at}
    for key in ("five_hour", "seven_day"):
        window = windows.get(key)
        if isinstance(window, dict) and window.get("used_percent") is not None:
            sample[key] = window["used_percent"]
    history = state.get("history")
    if not isinstance(history, list):
        history = []
    history = [*history, sample][-USAGE_HISTORY_LIMIT:]
    state["history"] = history
    handle = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
        handle = name
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(state, indent=2, sort_keys=True) + "\n")
        os.replace(name, target)
        handle = None
    except OSError as exc:
        log(f"could not record Claude usage: {exc}")
        return None
    finally:
        if handle is not None:
            Path(handle).unlink(missing_ok=True)
    return target


_LIMIT_LABELS = {
    "session": "5h session",
    "weekly_all": "weekly (all models)",
    "weekly_scoped": "weekly (scoped)",
}


def summarize_subscription_usage(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Shape Anthropic's OAuth usage summary into rows for the CLI."""
    rows: list[dict[str, Any]] = []
    limits = payload.get("limits")
    if isinstance(limits, list):
        for limit in limits:
            if not isinstance(limit, dict):
                continue
            kind = str(limit.get("kind") or "unknown")
            scope = limit.get("scope") if isinstance(limit.get("scope"), dict) else {}
            model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
            label = _LIMIT_LABELS.get(kind, kind.replace("_", " "))
            display_name = str(model.get("display_name") or "").strip()
            if kind == "weekly_scoped" and display_name:
                label = f"weekly ({display_name})"
            rows.append(
                {
                    "kind": kind,
                    "group": limit.get("group"),
                    "label": label,
                    "percent": _number(limit.get("percent")),
                    "severity": limit.get("severity"),
                    "resets_at": limit.get("resets_at"),
                    "is_active": limit.get("is_active"),
                }
            )
    if rows:
        return rows
    # The bridge-recorded snapshot stores just the unified 5h and 7d windows.
    windows = payload.get("windows")
    if isinstance(windows, dict):
        for key, label in (("five_hour", "5h session"), ("seven_day", "weekly")):
            window = windows.get(key)
            if isinstance(window, dict):
                rows.append(
                    {
                        "kind": key,
                        "group": key,
                        "label": label,
                        "percent": _number(window.get("used_percent")),
                        "severity": window.get("status"),
                        "resets_at": window.get("resets_at"),
                        "is_active": None,
                    }
                )
    if rows:
        return rows
    # Older payloads expose the two windows at the top level instead of `limits`.
    for key, label in (("five_hour", "5h session"), ("seven_day", "weekly (all models)")):
        window = payload.get(key)
        if isinstance(window, dict):
            rows.append(
                {
                    "kind": key,
                    "group": key,
                    "label": label,
                    "percent": _number(window.get("utilization")),
                    "severity": None,
                    "resets_at": window.get("resets_at"),
                    "is_active": None,
                }
            )
    return rows


def fetch_subscription_usage(
    credentials: ApiKeyCredential | ClaudeCodeCredential,
    *,
    refresh: bool = True,
    urlopen: Callable[..., Any] = urllib.request.urlopen,
    timeout: int = 30,
) -> dict[str, Any]:
    """Read subscription limits, optionally without refreshing the stored access token."""
    if credentials.mode != "claude-code":
        raise CredentialError(
            "subscription usage needs the claude-code credential; an API key has no usage limits"
        )
    if not isinstance(credentials, ClaudeCodeCredential):
        raise CredentialError("subscription usage needs the Claude Code credential")
    token = credentials.token() if refresh else credentials.current_token()
    request = urllib.request.Request(
        SUBSCRIPTION_USAGE_URL,
        headers={
            "authorization": f"Bearer {token}",
            "anthropic-version": "2023-06-01",
            "accept": "application/json",
            "user-agent": CLAUDE_CODE_SDK_USER_AGENT,
        },
        method="GET",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        if exc.code in (401, 403):
            credentials.invalidate()
        raise CredentialError(f"anthropic usage {exc.code}: {detail[:400]}") from exc
    return payload if isinstance(payload, dict) else {}


# --------------------------------------------------------------------------- #
# HTTP surface
# --------------------------------------------------------------------------- #


class BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "agentroute-claude-bridge"
    credentials: ApiKeyCredential | ClaudeCodeCredential
    models: list[tuple[str, int]] = [(DEFAULT_MODEL, DEFAULT_CONTEXT_WINDOW)]
    default_model: str = DEFAULT_MODEL
    # staticmethod keeps instance access from binding `self` as the first
    # argument, which would call anthropic_stream(handler, credentials, payload).
    stream_factory: Callable[..., Any] = staticmethod(anthropic_stream)
    logger: Callable[[str], None] = staticmethod(log)
    # The newest Anthropic limit snapshot seen by this request, translated into
    # Codex's own `x-<family>-*` header family on the SSE response.
    usage_snapshot: dict[str, Any] | None = None

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _json(
        self, status: int, payload: dict[str, Any], headers: dict[str, str] | None = None
    ) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _start_sse(self) -> None:
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("transfer-encoding", "chunked")
        for name, value in codex_rate_limit_headers(self.usage_snapshot).items():
            self.send_header(name, value)
        self.end_headers()

    def _chunk(self, data: bytes) -> bool:
        try:
            self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError):
            return False

    def _end_chunks(self) -> None:
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        parsed_path = urllib.parse.urlsplit(self.path)
        path = parsed_path.path
        if path in ("/healthz", "/health"):
            self._json(
                200,
                {
                    "status": "ok",
                    "version": __version__,
                    "prompt_cache": agentroute_config.load_config().claude_cache.model_dump(),
                    "thinking_replay": "local-reference-v1",
                },
            )
        elif path.endswith("/usage"):
            usage_path = getattr(self.credentials, "usage_path", None)
            selected_profile = None
            if callable(getattr(self.credentials, "select", None)):
                from . import claude_profiles

                config = agentroute_config.load_config()
                requested_profile = urllib.parse.parse_qs(parsed_path.query).get("profile", [None])[
                    0
                ]
                selected_profile = requested_profile or config.claude_subscriptions.active_profile
                profile = config.claude_subscriptions.profiles.get(selected_profile)
                if profile is None:
                    self._json(400, {"error": "unknown Claude subscription profile"})
                    return
                usage_path = claude_profiles.profile_usage_path(
                    selected_profile,
                    claude_profiles.profile_account_identity(profile),
                    profile.auth_generation,
                )
            state = read_usage_state(usage_path)
            payload = {
                "updated_at": state.get("updated_at"),
                "snapshot": state.get("snapshot"),
                "history": state.get("history"),
            }
            if selected_profile is not None:
                payload["profile"] = selected_profile
            self._json(
                200,
                payload,
            )
        elif path.endswith("/models"):
            self._json(200, model_catalog(self.models))
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        path = self.path.split("?")[0]
        verify_only = path.endswith("/guardian/review/verify")
        bound_review = verify_only or path.endswith("/guardian/review")
        if not bound_review and not path.endswith("/responses"):
            self._json(404, {"error": "not found"})
            return
        parent_responses = self.headers.get_all(GUARDIAN_PARENT_RESPONSE_HEADER, [])
        parent_threads = self.headers.get_all(GUARDIAN_PARENT_THREAD_HEADER, [])
        if not bound_review and (parent_responses or parent_threads):
            self.close_connection = True
            self._guardian_error("Guardian binding requires the dedicated review endpoint")
            return
        guardian_parent = None
        if bound_review:
            peer = ipaddress.ip_address(self.client_address[0])
            if isinstance(peer, ipaddress.IPv6Address) and peer.ipv4_mapped is not None:
                peer = peer.ipv4_mapped
            if not peer.is_loopback:
                self.close_connection = True
                self._guardian_error("Guardian review requires a loopback connection")
                return
            if (
                len(parent_responses) != 1
                or len(parent_threads) != 1
                or self.headers.get_all("x-openai-subagent", []) != ["guardian"]
                or re.fullmatch(r"resp_[a-f0-9]{24}", parent_responses[0]) is None
                or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", parent_threads[0]) is None
            ):
                self.close_connection = True
                self._guardian_error("Guardian review requires its subagent, response and thread")
                return
            guardian_parent = (parent_responses[0], parent_threads[0])
            if verify_only:
                self._verify_guardian_response(*guardian_parent)
                return
        request_order = time.monotonic_ns()
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw)
        except json.JSONDecodeError as exc:
            self._json(400, {"error": f"invalid JSON: {exc}"})
            return

        self._respond(body, raw, request_order=request_order, guardian_parent=guardian_parent)

    def _guardian_error(self, message: str) -> None:
        self._json(400, {"error": {"code": GUARDIAN_BINDING_UNAVAILABLE, "message": message}})

    def _verify_guardian_response(self, response_id: str, thread_id: str) -> None:
        if (
            self.headers.get_all("content-length", []) not in ([], ["0"])
            or self.headers.get_all("transfer-encoding", [])
        ):
            self.close_connection = True
            self._guardian_error("Guardian receipt verification requires an empty request")
            return
        verify = getattr(self.credentials, "verify_guardian_response", None)
        try:
            if not callable(verify):
                raise ProfileIdentityChangedError(
                    "Claude issuing account is unavailable for Guardian review"
                )
            verify(response_id, thread_id)
        except CredentialError as exc:
            self._guardian_error(str(exc))
            return
        self.send_response(204)
        self.end_headers()

    def _respond(
        self,
        body: dict[str, Any],
        raw: bytes,
        *,
        request_order: int,
        guardian_parent: tuple[str, str] | None = None,
        selected_credentials: Any = None,
        attempted_profiles: frozenset[str] = frozenset(),
        sse_started: bool = False,
    ) -> None:
        bound_review = guardian_parent is not None
        requested_model = str(body.get("model") or self.default_model)
        # The subscription selector is internal routing metadata. Keep it on the
        # body for ClaudeProfilePool.select(), but send only the base model upstream.
        from .claude_profiles import split_profile_model

        model, manual_profile = split_profile_model(requested_model)
        if model == "codex-auto-review" and not bound_review:
            # A GPT turn routed to Claude keeps asking for Codex's GPT reviewer,
            # which Anthropic rejects. Use the reviewer configured for Claude.
            from .providers import CLAUDE_BRIDGE_TIERS, effective_review_model

            try:
                model = effective_review_model(agentroute_config.load_config(), "claude")
            except KeyError:
                model = CLAUDE_BRIDGE_TIERS["fast"]
        selector = getattr(self.credentials, "select", None)
        if not bound_review and manual_profile is not None and not callable(selector):
            self._json(
                400,
                {
                    "error": {
                        "code": "invalid_prompt",
                        "message": (
                            "Explicit Claude profile routing requires subscription profiles."
                        ),
                    }
                },
            )
            return
        try:
            if guardian_parent is not None:
                bind = getattr(self.credentials, "guardian_review_credential", None)
                if not callable(bind):
                    raise ProfileIdentityChangedError(
                        "Claude issuing account is unavailable for Guardian review"
                    )
                request_credentials = bind(*guardian_parent, manual_profile)
            else:
                request_credentials = selected_credentials or (
                    selector(body, self.headers) if callable(selector) else self.credentials
                )
        except ProfileIdentityChangedError as exc:
            code = GUARDIAN_BINDING_UNAVAILABLE if bound_review else "invalid_prompt"
            self._json(400, {"error": {"code": code, "message": str(exc)}})
            return
        except CredentialError as exc:
            self._json(502, {"error": str(exc)})
            return
        profile_scope = str(getattr(request_credentials, "profile_scope", request_credentials.mode))
        usage_path = getattr(request_credentials, "usage_path", None)
        self.usage_snapshot = None
        try:
            cache_config = agentroute_config.load_config().claude_cache
            payload, freeform, renames = translate_request(
                {**body, "model": model},
                mode=request_credentials.mode,
                profile_scope=profile_scope,
                cache_config=cache_config,
            )
        except Exception as exc:  # noqa: BLE001 - report translation faults to the client
            self.logger(f"translation failed: {exc}")
            self._json(400, {"error": f"translation failed: {exc}"})
            return

        response_id = f"resp_{hashlib.sha256(raw + str(time.time()).encode()).hexdigest()[:24]}"
        stream = ResponsesStream(
            response_id,
            model,
            freeform,
            renames,
            request_body=body,
            profile_scope=profile_scope,
            profile_name=getattr(request_credentials, "profile_name", None),
        )
        profile: dict[str, Any] | None = None
        if capture_enabled():
            try:
                before = read_usage_state(usage_path).get("snapshot") or {}
                profile = {
                    "version": 1,
                    "source": "anthropic_bridge",
                    "response_id": response_id,
                    **request_identity(self.headers, body),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "model": model,
                    "provider": "anthropic",
                    "credential_mode": request_credentials.mode,
                    "subscription_profile": getattr(request_credentials, "profile_name", None),
                    "context_window": dict(self.models).get(model),
                    "context": summarize_context(payload, anthropic=True),
                    "harness_context": summarize_context(body),
                    "subscription_windows_before": before.get("windows", {}),
                    "subscription_sample_before_at": before.get("captured_at"),
                }
            except Exception:  # Telemetry must never reject an otherwise valid request.
                self.logger("request profiling unavailable")
        profile_started = time.monotonic()
        first_token_ms = None
        outcome = "incomplete"
        started = sse_started
        upstream_started = False
        stop_reason = None
        self.logger(
            f"{model}: {len(payload.get('messages') or [])} messages, "
            f"{len(payload.get('tools') or [])} tools, "
            f"tail={message_tail_hint(payload.get('messages') or [])}"
        )
        mark_started = getattr(self.credentials, "mark_started", None)
        record_response = getattr(self.credentials, "record_guardian_response", None)
        forget_response = getattr(self.credentials, "forget_guardian_response", None)
        request = request_identity(self.headers, body)
        actor_thread = request["thread_id"] or request["session_id"]
        record_actor = (
            actor_thread is not None
            and not bound_review
            and self.headers.get("x-openai-subagent") != "guardian"
            and callable(record_response)
        )
        if record_actor and isinstance(request_credentials, ApiKeyCredential):
            request_credentials = _ApiKeyRequestCredential(request_credentials)
        recorded_actor = False

        def revoke_actor_receipt() -> None:
            nonlocal recorded_actor
            if recorded_actor and callable(forget_response):
                forget_response(response_id)
                recorded_actor = False

        try:
            if bound_review:
                request_credentials.verify_current()
            last_heartbeat = time.monotonic()
            events = observe_stream(
                self.stream_factory(request_credentials, payload),
                logger=lambda message: self.logger(f"{response_id} {model}: {message}"),
            )
            for event_type, data in events:
                if event_type not in {RATE_LIMIT_EVENT, "ping"}:
                    upstream_started = True
                if first_token_ms is None and event_type == "content_block_delta":
                    delta = data.get("delta") or {}
                    if any(delta.get(key) for key in ("text", "thinking", "partial_json")):
                        first_token_ms = (time.monotonic() - profile_started) * 1000
                if event_type == RATE_LIMIT_EVENT:
                    self.usage_snapshot = data
                    record_usage_snapshot(data, usage_path)
                    self.logger(f"{model}: {describe_usage(data)}")
                    continue
                if event_type == "ping":
                    if not started:
                        self._start_sse()
                        started = True
                    if not self._chunk(b'event: ping\ndata: {"type":"ping"}\n\n'):
                        outcome = "disconnected"
                        return
                    continue
                if event_type == "message_start":
                    if not bound_review and callable(mark_started):
                        mark_started(body, self.headers, request_credentials, order=request_order)
                    if record_actor and not recorded_actor:
                        record_response(response_id, actor_thread, request_credentials)
                        recorded_actor = True
                    transformations = (data.get("message") or {}).get("input_transformations")
                    if transformations:
                        self.logger(
                            f"{response_id} {model}: upstream input transformations "
                            f"{json.dumps(transformations)[:500]}"
                        )
                if event_type == "message_delta":
                    stop_reason = (data.get("delta") or {}).get("stop_reason") or stop_reason
                if event_type == "message_stop":
                    outcome = "completed"
                elif event_type == "error":
                    outcome = "failed"
                    revoke_actor_receipt()
                if not started:
                    self._start_sse()
                    started = True
                chunks = stream.feed(event_type, data)
                if stream.terminal_error:
                    outcome = "failed"
                    revoke_actor_receipt()
                # Thinking/signature/tool argument deltas can be buffered until
                # block completion. Keep Codex's transport alive during that work.
                if not chunks and time.monotonic() - last_heartbeat >= 10:
                    if not self._chunk(b'event: ping\ndata: {"type":"ping"}\n\n'):
                        outcome = "disconnected"
                        return
                    last_heartbeat = time.monotonic()
                for chunk in chunks:
                    if bound_review and event_type == "message_stop" and chunk.startswith(
                        b"event: response.completed\n"
                    ):
                        request_credentials.verify_current()
                    if not self._chunk(chunk):
                        outcome = "disconnected"
                        return
        except UpstreamRateLimitError as exc:
            outcome = "rate_limited"
            revoke_actor_receipt()
            self.logger(f"upstream rate limit for {model}: {exc}")
            snapshot = exc.snapshot
            if snapshot is not None:
                self.usage_snapshot = snapshot
                record_usage_snapshot(snapshot, usage_path)
            failover = getattr(self.credentials, "failover", None)
            attempted_profiles = attempted_profiles | {
                str(getattr(request_credentials, "profile_name", "default"))
            }
            alternative = (
                failover(body, self.headers, attempted_profiles)
                if not bound_review and not upstream_started and callable(failover)
                else None
            )
            if alternative is not None:
                self.logger(
                    f"Claude account fallback: {request_credentials.profile_name} "
                    f"-> {alternative.profile_name} before generation"
                )
                # Transfer the SSE transport if only heartbeat pings were sent.
                # No model output has been exposed, so retry cannot duplicate work.
                transport_started, started = started, False
                try:
                    self._respond(
                        body, raw, request_order=request_order, selected_credentials=alternative,
                        attempted_profiles=attempted_profiles, sse_started=transport_started,
                    )
                finally:
                    # Each attempt's receipt must retain its own account's quota.
                    self.usage_snapshot = snapshot
                return
            if not started:
                headers = codex_rate_limit_headers(snapshot)
                if request_credentials.mode == "claude-code":
                    headers = {
                        "x-codex-active-limit": "claude",
                        "x-claude-limit-name": "Claude",
                        **headers,
                    }
                    resets_at = None
                    if isinstance(snapshot, dict):
                        windows = snapshot.get("windows")
                        if isinstance(windows, dict):
                            five_hour = windows.get("five_hour")
                            if isinstance(five_hour, dict):
                                reset = five_hour.get("resets_at")
                                if isinstance(reset, (int, float)) and reset > time.time():
                                    resets_at = int(reset)
                    error: dict[str, Any] = {"type": "usage_limit_reached"}
                    if resets_at is not None:
                        error["resets_at"] = resets_at
                    self._json(429, {"error": error}, headers)
                else:
                    self._json(
                        429,
                        {"error": {"type": "rate_limit_error", "message": str(exc)}},
                        headers,
                    )
                return
            for chunk in stream.feed(
                "error", {"error": {"type": "rate_limit_error", "message": str(exc)}}
            ):
                self._chunk(chunk)
        except CredentialError as exc:
            outcome = "failed"
            revoke_actor_receipt()
            self.logger(f"upstream error for {model}: {exc}")
            stale_binding = bound_review and isinstance(exc, ProfileIdentityChangedError)
            if not started:
                if stale_binding:
                    self._json(400, {"error": {
                        "code": GUARDIAN_BINDING_UNAVAILABLE,
                        "message": str(exc),
                    }})
                else:
                    self._json(502, {"error": str(exc)})
                return
            code = GUARDIAN_BINDING_UNAVAILABLE if stale_binding else "api_error"
            for chunk in stream.feed(
                "error", {"error": {"type": code, "message": str(exc)}}
            ):
                self._chunk(chunk)
        except Exception as exc:  # noqa: BLE001 - never leak a traceback to the client
            outcome = "failed"
            revoke_actor_receipt()
            self.logger(f"bridge failure for {model}: {type(exc).__name__}: {exc}")
            if not started:
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
                return
            for chunk in stream.feed(
                "error",
                {
                    "error": {
                        "type": "api_error",
                        "message": (
                            str(exc)
                            if isinstance(exc, ClaudeStreamError)
                            else f"Claude stream failed ({type(exc).__name__}). Retry this turn."
                        ),
                    }
                },
            ):
                self._chunk(chunk)
        finally:
            if outcome != "completed":
                revoke_actor_receipt()
            record_cache_usage(
                profile=getattr(request_credentials, "profile_name", None)
                or ("default" if request_credentials.mode == "claude-code" else "api-key"),
                model=stream.actual_model,
                mode=cache_config.mode,
                ttl=cache_config.ttl,
                outcome=outcome,
                usage=stream.usage if stream.anthropic_usage else None,
                boundaries=cache_boundaries(payload),
            )
            if profile is not None:
                profile.update(
                    {
                        "outcome": outcome,
                        "model": stream.actual_model,
                        "duration_ms": (time.monotonic() - profile_started) * 1000,
                        "time_to_first_token_ms": first_token_ms,
                        "usage": stream.usage if stream.anthropic_usage else None,
                        "cache_fields_present": "cache_read_input_tokens" in stream.anthropic_usage,
                        "cache_ttl_breakdown_present": "cache_creation" in stream.anthropic_usage,
                        "subscription_profile": getattr(request_credentials, "profile_name", None),
                        "subscription_windows": (self.usage_snapshot or {}).get("windows", {}),
                        "subscription_sample_at": (self.usage_snapshot or {}).get("captured_at"),
                    }
                )
                record_bridge_profile(profile)
            if started:
                self._end_chunks()
            self.logger(f"{model}: finished, stop_reason={stop_reason}")


class BridgeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self) -> None:
        # http.server's own server_bind calls socket.getfqdn(), which stalls on
        # hosts whose loopback address has no usable PTR record.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


def serve(
    credentials: ApiKeyCredential | ClaudeCodeCredential | Any,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    models: list[tuple[str, int]] | None = None,
    default_model: str | None = None,
) -> None:
    """Run the bridge until interrupted.

    Bound Guardian reviews require an API key or a managed subscription profile
    pool. A raw ClaudeCodeCredential can serve ordinary responses, but it does
    not track the account generation needed to authorize a bound review.
    """
    from .fleet import activate_worker
    activate_worker()
    entries = models or [(DEFAULT_MODEL, DEFAULT_CONTEXT_WINDOW)]
    BridgeHandler.credentials = credentials
    BridgeHandler.models = entries
    BridgeHandler.default_model = default_model or entries[0][0]
    server = BridgeServer((host, port), BridgeHandler)
    log(
        f"claude bridge listening on http://{host}:{port}/v1 "
        f"({credentials.mode} credential, models: {', '.join(m for m, _ in entries)})"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("stopping")
    finally:
        server.server_close()
