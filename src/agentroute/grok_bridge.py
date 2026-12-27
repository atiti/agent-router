"""Loopback Responses proxy for Grok CLI subscriptions or the public xAI API.

The CLI alone owns OAuth refresh and credential writes. No tokens enter AgentRoute
configuration, command arguments, logs, or provider catalogs.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .config import (
    GROK_SUBSCRIPTION_CONTEXT_WINDOW,
    ExecutionBackendConfig,
    ModelCapabilities,
    ModelTarget,
    agentroute_home,
)

UPSTREAM = "https://cli-chat-proxy.grok.com/v1"
API_UPSTREAM = "https://api.x.ai/v1"
DEFAULT_PORT = 8092
API_PORT = 8093
MAX_BODY = 50 * 1024 * 1024
COMPACTION_OUTPUT_TOKENS = 32_768
MODELS = ("grok-4.7-build-fast", "grok-4.6", "grok-4.7", "grok-4.5")
API_MODELS = tuple(model for model in MODELS if model != "grok-4.7-build-fast")
BRIDGE_KEY_ENV = "AGENTROUTE_GROK_BRIDGE_KEY"
BRIDGE_KEY_PREFIX = "ar-grok-"
SUBSCRIPTION_BRIDGE_KEY_ENV = "AGENTROUTE_GROK_SUBSCRIPTION_BRIDGE_KEY"


class GrokCredential:
    mode = "subscription"
    upstream = UPSTREAM
    models = MODELS

    def __init__(self, binary: str, home: Path | None = None):
        self.binary = binary
        self.home = home or Path(os.environ.get("GROK_HOME", str(Path.home() / ".grok")))
        self.lock = threading.Lock()

    def _read(self):
        from .fleet import managed_file

        managed = managed_file("grok/auth.json")
        path = Path(os.environ.get("GROK_AUTH_PATH", str(self.home / "auth.json")))
        if managed is not None:
            path = managed
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError("Invalid Grok login; run grok login")
        # Select only first-party Grok credentials; custom enterprise issuers must
        # never have their tokens forwarded to the Grok subscription endpoint.
        candidates = [
            credential
            for scope, credential in data.items()
            if isinstance(scope, str)
            and scope.startswith("https://auth.x.ai::")
            and isinstance(credential, dict)
            and isinstance(credential.get("key"), str)
            and credential["key"]
        ]
        if len(candidates) == 1:
            return candidates[0]
        raise ValueError("No Grok subscription login; run grok login")

    def current(self):
        """Read one login so authorization and quota attribution stay together."""
        with self.lock:
            credential = self._read()
            expiry = self._expiry(credential)
            if os.environ.get("AGENTROUTE_FLEET_ACCESS_ONLY") == "1":
                if expiry <= datetime.now(timezone.utc):
                    raise ValueError("Synced Grok access expired; waiting for the master push")
                return credential
            if (expiry - datetime.now(timezone.utc)).total_seconds() < 120:
                # Delegate refresh/locking/rotation to the credential's owner.
                refresh = subprocess.Popen(
                    [self.binary, "models"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                try:
                    code = refresh.wait(timeout=45)
                except subprocess.TimeoutExpired:
                    # Killing the CLI during refresh can lose its rotated token.
                    threading.Thread(target=refresh.wait, daemon=True).start()
                    raise ValueError("Grok refresh still running; retry shortly") from None
                if code:
                    raise ValueError("Grok refresh failed; run grok models")
                credential = self._read()
                expiry = self._expiry(credential)
                if expiry <= datetime.now(timezone.utc):
                    raise ValueError("Grok login expired; run grok login")
            return credential

    @staticmethod
    def _expiry(credential):
        value = credential.get("expires_at")
        if not isinstance(value, str):
            raise ValueError("Invalid Grok login expiry; run grok login")
        expiry = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if expiry.tzinfo is None:
            raise ValueError("Invalid Grok login expiry; run grok login")
        return expiry

    def token(self):
        return self.current()["key"]

    def version(self):
        result = subprocess.run(
            [self.binary, "--version"], capture_output=True, text=True, timeout=10, check=True
        )
        match = re.search(r"\b(\d+\.\d+\.\d+)\b", result.stdout)
        if not match:
            raise ValueError("Cannot determine installed Grok CLI version")
        return match[1]


class MissingCredential(ValueError):
    pass


def api_credentials_path():
    override = os.environ.get("AGENTROUTE_GROK_API_CREDENTIALS_FILE")
    if override:
        return Path(override).expanduser()
    return agentroute_home() / "grok-api-credentials.env"


def read_managed_credential(name, path=None):
    """Read one owner-only credential without evaluating shell-file contents."""
    from .providers import credentials_path

    descriptor = os.open(path or credentials_path(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, encoding="utf-8") as handle:
        metadata = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or stat.S_IMODE(metadata.st_mode) & 0o077
            or metadata.st_size > 65536
        ):
            raise ValueError("Credential file must be an owner-only regular file")
        candidates = []
        for line in handle.read(65536).splitlines():
            if line.startswith(f"export {name}="):
                parts = shlex.split(line)
                if len(parts) != 2 or parts[0] != "export":
                    raise ValueError("Invalid managed credential")
                candidates.append(parts[1].removeprefix(name + "="))
        if not candidates:
            raise MissingCredential("Managed credential is missing")
        if len(candidates) != 1:
            raise ValueError("Duplicate managed credential")
        key = candidates[0]
    if not key or any(not 33 <= ord(char) <= 126 for char in key):
        raise ValueError("Invalid managed credential")
    return key


class GrokApiCredential:
    """Keep public API and local-client credentials at their separate boundaries."""

    mode = "api-key"
    upstream = API_UPSTREAM
    models = API_MODELS

    def _read(self):
        from .providers import credentials_path

        if api_credentials_path().resolve() == credentials_path().resolve():
            raise ValueError("Upstream and client credential files must be separate")
        return {"key": read_managed_credential("XAI_API_KEY", api_credentials_path())}

    def current(self):
        return self._read()

    def token(self):
        return self.current()["key"]

    def version(self):
        return None  # API keys do not require a Grok CLI installation or OAuth refresh.

    def client_key(self):
        return read_managed_credential(BRIDGE_KEY_ENV)

    def health_proof(self, nonce, instance="", port=0):
        # Prove the responding bridge owns both intended credentials without exposing either.
        return hmac.new(
            self.client_key().encode(),
            f"{nonce}\0{instance}\0{port}\0".encode() + self.token().encode(),
            hashlib.sha256,
        ).hexdigest()


def ensure_backend(config, port=None, credential_mode="subscription"):
    if credential_mode not in {"subscription", "api-key"}:
        raise ValueError("Unknown Grok credential mode")
    api_key = credential_mode == "api-key"
    name = "grok-api" if api_key else "grok"
    if port is None:
        port = API_PORT if api_key else DEFAULT_PORT
    if not 1 <= port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    other_name = "grok" if api_key else "grok-api"
    other = config.backends.get(other_name)
    if other is not None and urlsplit(other.base_url).port == port:
        raise ValueError(f"Port {port} is already configured for {other_name}; use a separate port")
    if name not in config.backends:
        config.backends[name] = ExecutionBackendConfig(
            enabled=True,
            codex_provider="agentroute-grok-api" if api_key else "agentroute-grok",
            display_name="Grok API" if api_key else "Grok subscription (Grok CLI)",
            base_url=f"http://127.0.0.1:{port}/v1",
            tool_compatibility="full",
            review_model="grok-4.7" if api_key else MODELS[0],
            tiers={
                tier: ModelTarget(
                    model="grok-4.7" if api_key else model,
                    reasoning_effort=effort,
                    context_window=500000 if api_key else GROK_SUBSCRIPTION_CONTEXT_WINDOW,
                )
                for tier, model, effort in (
                    ("fast", MODELS[0], "low"),
                    ("normal", "grok-4.6", "medium"),
                    ("smart", "grok-4.7", "high"),
                    ("max", "grok-4.7", "xhigh"),
                )
            },
        )
        if not api_key:
            # No Grok effort above xhigh is known, so YOLO intentionally equals MAX.
            from .config import merge_default_yolo_targets

            merge_default_yolo_targets(config)
    else:
        config.backends[name].enabled = True
        config.backends[name].base_url = f"http://127.0.0.1:{port}/v1"
    backend = config.backends[name]
    if backend.tool_compatibility in {
        "functions_and_apply_patch",
        "functions_and_apply_patch_preserve_reasoning",
    }:
        backend.tool_compatibility = "full"
    # Clients authenticate locally with a separate key; xAI credentials stay upstream.
    backend.api_key_env = BRIDGE_KEY_ENV if api_key else None
    backend.api_key_header = "authorization"
    for model in API_MODELS if api_key else MODELS:
        config.capabilities.models.setdefault(
            model,
            ModelCapabilities(
                tool_calling="full",
                reasoning=True,
                vision=True,
                context_window=(
                    500000 if api_key and model == "grok-4.7" else GROK_SUBSCRIPTION_CONTEXT_WINDOW
                ),
            ),
        )


def request_headers(credential, version, model, *, login=None):
    headers = {
        "Authorization": "Bearer " + (login["key"] if login is not None else credential.token()),
        "Content-Type": "application/json",
    }
    if getattr(credential, "mode", "subscription") == "api-key":
        return headers
    return {
        **headers,
        "X-XAI-Token-Auth": "xai-grok-cli",
        "x-grok-model-override": model,
        "x-grok-client-version": version,
        "x-grok-client-identifier": "grok-shell",
    }


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def open_upstream(request, *, timeout):
    # Credentials must never follow a redirect to another origin.
    return urllib.request.build_opener(NoRedirect).open(request, timeout=timeout)


def _is_codex_compaction(metadata: str) -> bool:
    try:
        turn = json.loads(metadata)
    except (ValueError, RecursionError):
        return False
    return isinstance(turn, dict) and turn.get("request_kind") == "compaction"


class GrokServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, credential, instance="", *, gateway_client_key=None):
        self.credential = credential
        self.instance = instance
        self.gateway_client_key = gateway_client_key
        try:
            self.api_client_key = read_managed_credential(BRIDGE_KEY_ENV)
        except (OSError, ValueError):
            self.api_client_key = None
        self._version_lock = threading.Lock()
        self._version_loaded = False
        self._cli_version: str | None = None
        super().__init__(("127.0.0.1", port), GrokHandler)

    @property
    def cli_version(self) -> str | None:
        """Only provider calls need the CLI version. Never cache a failed lookup."""
        with self._version_lock:
            if not self._version_loaded:
                self._cli_version = self.credential.version()
                self._version_loaded = True
            return self._cli_version


class GrokHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass  # Do not record request bodies, credentials, or model output.

    def _json(self, status, body):
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _gateway_client_authorized(self):
        key = self.server.gateway_client_key
        if key is None:
            return True
        supplied = self.headers.get_all("Authorization", [])
        if (
            len(supplied) == 1
            and supplied[0].isascii()
            and hmac.compare_digest(supplied[0], "Bearer " + key)
        ):
            return True
        self._json(401, {"error": "Local bridge authentication required"})
        return False

    def do_GET(self):
        if self.headers.get("Origin") or self.headers.get("Host", "").split(":")[0] not in {
            "127.0.0.1",
            "localhost",
        }:
            self._json(403, {"error": "Browser origins are not accepted"})
            return
        url = urlsplit(self.path)
        if url.path == "/healthz":
            proof = {}
            if url.query and getattr(self.server.credential, "mode", "subscription") == "api-key":
                nonce = parse_qs(url.query).get("nonce", [""])[0]
                if not re.fullmatch(r"[0-9a-f]{64}", nonce):
                    self._json(400, {"error": "Invalid health challenge"})
                    return
                try:
                    proof["credential_proof"] = self.server.credential.health_proof(
                        nonce, self.server.instance, self.server.server_port
                    )
                except (OSError, ValueError):
                    self._json(503, {"error": "Grok credentials unavailable"})
                    return
            self._json(
                200,
                {
                    "provider": "grok",
                    "version": __version__,
                    "credential_mode": getattr(self.server.credential, "mode", "subscription"),
                    "instance": self.server.instance,
                    **proof,
                },
            )
        elif self.path in {"/usage", "/v1/models"} and not self._gateway_client_authorized():
            return
        elif self.path == "/usage":
            from .grok_usage import fetch_usage, read_snapshot

            if getattr(self.server.credential, "mode", "subscription") == "api-key":
                # Public API billing is not Grok CLI subscription allowance.
                self._json(
                    200,
                    dict(
                        read_snapshot(self.server.credential),
                        credential_mode="api-key",
                        billing="unavailable",
                    ),
                )
            else:
                try:
                    version = self.server.cli_version
                except (OSError, ValueError, subprocess.SubprocessError):
                    self._json(503, {"error": "Grok CLI version unavailable"})
                    return
                self._json(200, fetch_usage(self.server.credential, version))
        elif self.path == "/v1/models":
            models = getattr(self.server.credential, "models", MODELS)
            self._json(200, {"object": "list", "data": [{"id": m} for m in models]})
        else:
            self._json(404, {"error": "Unknown route"})

    def do_POST(self):
        if self.path != "/v1/responses":
            self._json(404, {"error": "Unknown route"})
            return
        if self.headers.get("Origin") or self.headers.get("Host", "").split(":")[0] not in {
            "127.0.0.1",
            "localhost",
        }:
            self._json(403, {"error": "Browser origins are not accepted"})
            return
        if not self._gateway_client_authorized():
            return
        if getattr(self.server.credential, "mode", "subscription") == "api-key":
            try:
                expected = "Bearer " + self.server.credential.client_key()
            except (OSError, ValueError):
                self._json(
                    503, {"error": "Local bridge credential unavailable; reinstall the bridge"}
                )
                return
            supplied = self.headers.get("Authorization", "")
            if (
                not expected.startswith("Bearer " + BRIDGE_KEY_PREFIX)
                or not supplied.isascii()
                or not hmac.compare_digest(supplied, expected)
            ):
                self._json(401, {"error": "Local bridge authentication required"})
                return
        elif self.headers.get("Authorization"):
            api_client = (
                "Bearer " + self.server.api_client_key if self.server.api_client_key else ""
            )
            supplied = self.headers["Authorization"]
            if supplied.startswith("Bearer " + BRIDGE_KEY_PREFIX) or (
                api_client and supplied.isascii() and hmac.compare_digest(supplied, api_client)
            ):
                # A loaded API client must not spend subscription allowance after a switch.
                self._json(401, {"error": "Client credential mode does not match the Grok service"})
                return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY:
                raise ValueError("Invalid request size")
            body = json.loads(self.rfile.read(size))
            models = getattr(self.server.credential, "models", MODELS)
            if not isinstance(body, dict) or body.get("model") not in models:
                raise ValueError("Unknown Grok model")
            body["stream"] = True
            body["store"] = False
            if (
                "max_output_tokens" not in body
                and not body.get("tools")
                and getattr(self.server.credential, "mode", "subscription") == "subscription"
                and _is_codex_compaction(self.headers.get("x-codex-turn-metadata", ""))
            ):
                body["max_output_tokens"] = COMPACTION_OUTPUT_TOKENS
            names = tool_names(body)
            body = translate_request(body, copy_input=False)
            from .grok_usage import account_key

            login = self.server.credential.current()
            headers = request_headers(
                self.server.credential, self.server.cli_version, body["model"], login=login
            )
            account = account_key(self.server.credential, login=login)
            request = urllib.request.Request(
                getattr(self.server.credential, "upstream", UPSTREAM)
                + self.path.removeprefix("/v1"),
                data=json.dumps(body).encode(),
                headers=headers,
            )
            upstream = open_upstream(request, timeout=300)
        except (ValueError, KeyError, TypeError):
            self._json(400, {"error": "Invalid request or Grok credential"})
            return
        except urllib.error.HTTPError as error:
            from .provider_failures import (
                EXHAUSTED_CODE,
                context_overflow,
                record,
                request_shape,
                safe_error_code,
                safe_error_detail,
            )

            try:
                raw = error.read(4096)
            except OSError:
                raw = b""
            code = safe_error_code(raw)
            detail = safe_error_detail(raw)
            public = safe_error_detail(raw, free_text=False)
            if error.code in (402, 429) or (code and EXHAUSTED_CODE.search(code)):
                import time

                from .grok_usage import write_snapshot

                try:
                    cooldown = max(1, min(3600, int(error.headers.get("Retry-After", "60"))))
                except (ValueError, TypeError):
                    cooldown = 60
                try:
                    write_snapshot(
                        self.server.credential,
                        {"blocked_until": time.time() + cooldown},
                        account=account,
                    )
                except (OSError, ValueError):
                    pass
            # Keep the stored failure to a short machine code. The log and the client message
            # carry a truncated, redacted description so a rejected request can be diagnosed.
            record("grok", error.code, code)
            shape = request_shape(locals().get("body"))
            print(
                f"grok upstream HTTP {error.code}"
                + (f" code={code}" if code else "")
                + (f" detail={detail!r}" if detail else " detail=<none>")
                + f" model={(locals().get('body') or {}).get('model')} {shape}",
                file=sys.stderr,
                flush=True,
            )
            overflow = context_overflow(detail) if error.code == 400 else None
            if overflow:
                # Codex recognizes this code, reports a context-window error and compacts
                # before the next turn, instead of failing every retry with the same 400.
                self._json(
                    400,
                    {
                        "error": {
                            "code": "context_length_exceeded",
                            "message": f"Grok context limit exceeded ({overflow}).",
                        }
                    },
                )
            else:
                self._json(
                    error.code,
                    {
                        "error": f"Grok upstream HTTP {error.code}"
                        + (f": {public}" if public else "")
                    },
                )
            error.close()
            return
        except (OSError, subprocess.SubprocessError):
            from .provider_failures import record

            record("grok", 502)
            self._json(502, {"error": "Grok unavailable; check the configured credential mode"})
            return
        with upstream:
            self.send_response(200)
            self.send_header(
                "Content-Type", upstream.headers.get("Content-Type", "text/event-stream")
            )
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                for chunk in translate_stream(upstream, names):
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                return


PATCH_FUNCTION = "agentroute_apply_patch"


def translate_request(body, *, copy_input=True):
    """Encode Codex's freeform tools as ordinary functions."""
    if copy_input:
        # Direct callers retain independent input. The HTTP handler owns its decoded body.
        body = json.loads(json.dumps(body))
    # OpenAI account service tiers are not Grok subscription entitlements.
    body = {
        key: value
        for key, value in body.items()
        if key
        in {
            "model",
            "input",
            "instructions",
            "tools",
            "reasoning",
            "stream",
            "store",
            "include",
            "parallel_tool_calls",
            "max_output_tokens",
            "tool_choice",
            "temperature",
            "top_p",
        }
    }

    # Bound unrequested generations: Grok otherwise may stream 128k output tokens.
    # Preserve explicit client limits, including lower limits.
    body.setdefault("max_output_tokens", 16384)

    # These are Codex history envelopes, not part of Grok's Responses schema.
    # Keep their content in place without promoting historical declarations into
    # the current callable tool set. Opaque state must still be handled by Codex.
    history = body.get("input", [])
    if isinstance(history, list):
        translated_history = []
        used_call_ids = {
            item.get("call_id")
            for item in history
            if isinstance(item, dict) and isinstance(item.get("call_id"), str)
        }
        used_names = {
            custom_wire_name(tool.get("_namespace"), tool.get("name"))
            if tool.get("type") == "custom" else tool.get("name")
            for tool in flattened_tools(body.get("tools", []))
        }
        for entry in history:
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                if entry.get("type") == "function_call":
                    used_names.add(wire_name(entry.get("namespace"), entry["name"]))
                elif entry.get("type") == "custom_tool_call":
                    used_names.add(custom_wire_name(entry.get("namespace"), entry["name"]))
        recovered_name = "agentroute_recovered_goal"
        name_suffix = 0
        while recovered_name in used_names:
            name_suffix += 1
            recovered_name = f"agentroute_recovered_goal_{name_suffix}"
        suffix = 0
        for item in history:
            kind = item.get("type") if isinstance(item, dict) else None
            if (
                kind == "function_call_output"
                and not item.get("call_id")
                and item.get("namespace") == "agent"
                and item.get("name") == "goal_objective"
                and isinstance(item.get("output"), str)
            ):
                # This Codex-internal history record has no corresponding call.
                # Preserve it as tool output with an explicitly synthetic call;
                # never promote tool content to a user or developer instruction.
                call_id = f"agentroute_recovered_goal_{suffix}"
                while call_id in used_call_ids:
                    suffix += 1
                    call_id = f"agentroute_recovered_goal_{suffix}"
                used_call_ids.add(call_id)
                suffix += 1
                translated_history.append(
                    {
                        "type": "function_call",
                        "name": recovered_name,
                        "call_id": call_id,
                        "arguments": json.dumps(
                            {
                                "note": "Synthetic history link; no call was executed.",
                            }
                        ),
                    }
                )
                item = {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": (
                        "[Recovered historical agent.goal_objective output]\n" + item["output"]
                    ),
                }
            if kind == "configuration_update":
                reasoning = item.get("reasoning")
                if (
                    set(item) != {"type", "reasoning"}
                    or not isinstance(reasoning, dict)
                    or set(reasoning) != {"effort"}
                    or not isinstance(reasoning.get("effort"), str)
                    or not reasoning["effort"]
                ):
                    raise ValueError("Invalid reasoning configuration update")
                # Codex pins request-level effort for caching and records later
                # changes in history. Grok needs the latest effective effort.
                body["reasoning"] = {
                    **(body.get("reasoning") or {}),
                    "effort": reasoning["effort"],
                }
                continue
            if kind in {"agent_message", "additional_tools"}:
                if item.get("encrypted_content"):
                    raise ValueError("Opaque history envelope cannot be translated")
                if kind == "agent_message":
                    content = item.get("content")
                    if (
                        not isinstance(content, list)
                        or not all(
                            isinstance(part, dict)
                            and part.get("type") == "input_text"
                            and isinstance(part.get("text"), str)
                            for part in content
                        )
                        or not isinstance(item.get("author"), str)
                        or not isinstance(item.get("recipient"), str)
                    ):
                        raise ValueError("Agent history requires plaintext content and attribution")
                    role = "user"
                else:
                    if item.get("role") != "developer" or not isinstance(item.get("tools"), list):
                        raise ValueError("Invalid historical tool declarations")
                    role = "developer"
                item = {
                    "type": "message",
                    "role": role,
                    "content": [
                        {"type": "input_text", "text": json.dumps(item, ensure_ascii=False)}
                    ],
                }
            translated_history.append(item)
        body["input"] = translated_history

    body["tools"] = flattened_tools(body.get("tools", []))
    choice = body.get("tool_choice")
    if isinstance(choice, dict) and choice.get("type") == "custom":
        choice_name = choice.get("name")
        if not isinstance(choice_name, str) or not choice_name:
            raise ValueError("Custom tool_choice requires a non-empty name")
        body["tool_choice"] = {
            "type": "function",
            "name": custom_wire_name(choice.get("namespace"), choice_name),
        }
    for tool in body["tools"]:
        if tool.get("type") == "web_search":
            # Codex's OpenAI-only toggle is rejected by Grok's search tool.
            tool.pop("external_web_access", None)
        if tool.get("type") == "custom":
            name = custom_wire_name(tool.pop("_namespace", None), tool["name"])
            description = (
                tool.get("description", "") + "\n" + tool.get("format", {}).get("definition", "")
            )
            tool.clear()
            tool.update(
                type="function",
                name=name,
                description=description + "\nSupply the complete freeform tool input in input.",
                parameters={
                    "type": "object",
                    "properties": {"input": {"type": "string"}},
                    "required": ["input"],
                    "additionalProperties": False,
                },
                strict=True,
            )
    unique = []
    seen = {}
    for tool in body["tools"]:
        name = tool.get("name") if tool.get("type") == "function" else None
        if name and name in seen:
            if seen[name].get("parameters") != tool.get("parameters"):
                raise ValueError("Conflicting function names across namespaces")
            continue
        if name:
            seen[name] = tool
        unique.append(tool)
    body["tools"] = unique
    if not unique:
        # Codex's local compactor sends auto with an empty tool list.
        body.pop("tool_choice", None)
        body.pop("parallel_tool_calls", None)
    if isinstance(body.get("input"), list):
        # GPT code-mode threads record their tool declarations as an `additional_tools`
        # history item. Grok receives its tools in `tools`, and rejects the item with a 422.
        body["input"] = [
            item
            for item in body["input"]
            if not (isinstance(item, dict) and item.get("type") == "additional_tools")
        ]
    for item in body.get("input", []):
        if not isinstance(item, dict):
            continue
        if item.get("type") == "reasoning":
            # Codex serializes absent content as null. Grok interprets that field
            # as a compaction envelope and rejects otherwise valid reasoning.
            item.pop("content", None)
        if item.get("type") == "function_call":
            namespace = item.pop("namespace", None)
            if namespace:
                item["name"] = wire_name(namespace, item["name"])
        if item.get("type") == "custom_tool_call":
            item.update(
                type="function_call",
                name=custom_wire_name(item.pop("namespace", None), item["name"]),
                arguments=json.dumps({"input": item.pop("input", "")}),
            )
        elif item.get("type") == "custom_tool_call_output":
            item["type"] = "function_call_output"
    return body


def wire_name(namespace, name):
    if not namespace:
        return name
    digest = hashlib.sha256(f"{namespace}.{name}".encode()).hexdigest()[:24]
    return "ar_" + digest


def custom_wire_name(namespace, name):
    if namespace is None and name == "apply_patch":
        return PATCH_FUNCTION
    digest = hashlib.sha256(json.dumps([namespace, name]).encode()).hexdigest()[:24]
    return "ar_custom_" + digest


def flattened_tools(tools, namespace=None):
    result = []
    for tool in tools:
        tool = dict(tool)
        if tool.get("type") == "namespace":
            result.extend(flattened_tools(tool.get("tools", []), tool["name"]))
        else:
            if namespace and tool.get("type") == "function":
                original = tool["name"]
                tool["name"] = wire_name(namespace, original)
                tool["description"] = f"Tool {namespace}.{original}. " + tool.get("description", "")
            elif namespace and tool.get("type") == "custom":
                tool["_namespace"] = namespace
            result.append(tool)
    return result


def tool_names(body):
    names = {}

    def visit(tools, namespace=None):
        for tool in tools:
            if tool.get("type") == "namespace":
                visit(tool.get("tools", []), tool["name"])
            elif namespace and tool.get("type") == "function":
                names[wire_name(namespace, tool["name"])] = (namespace, tool["name"])
            elif tool.get("type") == "custom":
                names[custom_wire_name(namespace, tool["name"])] = (
                    namespace,
                    tool["name"],
                    "custom",
                )

    visit(body.get("tools", []))
    return names


def patch_item(item, names=None):
    if item.get("type") != "function_call":
        return item
    original = (names or {}).get(item.get("name"))
    custom = item.get("name") == PATCH_FUNCTION or (original and len(original) == 3)
    if original:
        namespace, item["name"] = original[:2]
        if namespace is not None:
            item["namespace"] = namespace
    elif item.get("name") == PATCH_FUNCTION:
        item["name"] = "apply_patch"
    if custom:
        item["type"] = "custom_tool_call"
        arguments = item.pop("arguments", "")
        item["input"] = json.loads(arguments)["input"] if arguments else ""
    return item


def _sequential_events(upstream):
    """Yield parsed events or raw lines, keeping each output item contiguous.

    Grok can finish a tool call while a message is still streaming. Forwarding
    that done event clears Codex's active message; its next text delta can panic
    the sampling task and leave the turn open with only reviewers running.
    Stream the first item immediately, buffering overlapping items until it ends.
    """
    pending = {}
    finished = set()
    for raw in upstream:
        if not raw.startswith(b"data: "):
            if not raw.startswith(b"event:"):
                yield raw
            continue
        try:
            event = json.loads(raw[6:])
        except ValueError:
            yield raw
            continue
        if not isinstance(event, dict):
            yield raw
            continue
        kind = event.get("type", "")
        item = event.get("item") or {}
        key = event.get("output_index", event.get("item_id", item.get("id")))
        if key is None:
            yield event
            continue
        backlog = pending.setdefault(key, [])
        if kind == "response.output_item.done":
            finished.add(key)
        first = next(iter(pending))
        if first != key:
            # Only overlapping items wait. Keep them in their compact wire form.
            backlog.append(raw)
            continue
        yield event
        while first in finished:
            del pending[first]
            finished.remove(first)
            if not pending:
                break
            first = next(iter(pending))
            for buffered in pending[first]:
                yield json.loads(buffered[6:])
            pending[first].clear()


def translate_stream(upstream, names=None):
    """Leave Responses events intact except freeform function encoding."""
    patches = set()
    for event in _sequential_events(upstream):
        if isinstance(event, bytes):
            yield event
            continue
        kind = event.get("type", "")
        item = event.get("item")
        if isinstance(item, dict) and (
            item.get("name") == PATCH_FUNCTION or len((names or {}).get(item.get("name"), ())) == 3
        ):
            patches.add(item["id"])
        if isinstance(item, dict):
            patch_item(item, names)
        if event.get("item_id") in patches:
            if kind == "response.function_call_arguments.delta":
                continue
            if kind == "response.function_call_arguments.done":
                event["type"] = "response.custom_tool_call_input.delta"
                event["delta"] = json.loads(event.pop("arguments"))["input"]
        for output in event.get("response", {}).get("output", []):
            patch_item(output, names)
        yield b"event: " + event.get("type", "message").encode() + b"\n"
        # Buffered items no longer share the upstream blank-line timing.
        yield b"data: " + json.dumps(event).encode() + b"\n\n"
