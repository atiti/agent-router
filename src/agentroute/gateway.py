"""Serve AgentRoute's routing to other apps as an OpenAI Responses endpoint.

Codex reaches AgentRoute through hooks. Other agents, such as a self-hosted chat
app, only speak HTTP, so this gateway accepts Responses requests, picks a backend
the same way a Codex turn would, and forwards the request to that backend's
existing endpoint. Clients choose one of these model names:

- ``agentroute/auto``: the router classifies the latest user message and picks
  the tier and provider.
- ``agentroute/<tier>``: the router picks the provider for a fixed tier.
- ``<backend>/<tier>``: a pinned backend and tier, for example ``claude/smart``.

Backends with an HTTP base URL are served directly. The ChatGPT subscription
(``gpt``) is served from the Codex login: the gateway reads Codex's access token
and has Codex refresh it, and never writes the login file.

When a provider reports a usage limit (HTTP 429) on an ``agentroute/...``
request, the gateway sends it to the next provider the router picks and leaves
the limited one out for a while. Pinned models get the provider's 429 as is.

Set ``AGENTROUTE_GATEWAY_GPT_HOMES`` to a JSON object mapping account names to
absolute Codex home paths to expose ``gpt/<name>/<tier>`` on this server. Each
home must have its own Codex file login. The gateway key grants access to all
configured accounts. These model IDs are explicit selections.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import stat
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import gateway_chatgpt, gateway_usage
from .config import AppConfig, agentroute_home, codex_home, load_config
from .grok_bridge import MissingCredential, open_upstream, read_managed_credential
from .models import RouteContext
from .providers import backend_readiness
from .router import Router

DEFAULT_GATEWAY_HOST = "127.0.0.1"
DEFAULT_GATEWAY_PORT = 8095
ROUTED_PREFIX = "agentroute"
AUTO_MODEL = f"{ROUTED_PREFIX}/auto"
GATEWAY_TIERS = ("fast", "normal", "smart", "max")
GPT_HOMES_ENV = "AGENTROUTE_GATEWAY_GPT_HOMES"
UPSTREAM_TIMEOUT_SECONDS = 600
MAX_REQUEST_BYTES = 32 * 1024 * 1024
STREAM_CHUNK_BYTES = 16 * 1024
# How long a limited provider stays out of routing. Probing again is cheap, so cap it.
DEFAULT_LIMIT_SECONDS = 60
MAX_LIMIT_SECONDS = 900


class GatewayRequestError(ValueError):
    """A client request the gateway cannot serve; the message is safe to return."""


@dataclass(frozen=True)
class GatewayTarget:
    backend: str
    tier: str
    model: str
    reasoning_effort: str | None
    base_url: str
    api_key: str | None
    api_key_header: str
    subscription_home: Path | None = None

    @property
    def subscription(self) -> bool:
        return self.subscription_home is not None


def named_gpt_homes() -> dict[str, Path]:
    """Load the operator's gateway-specific account allowlist at startup."""
    raw = os.environ.get(GPT_HOMES_ENV, "{}")
    try:
        settings = json.loads(raw)
    except ValueError:
        raise ValueError(f"{GPT_HOMES_ENV} must be a JSON object") from None
    if not isinstance(settings, dict):
        raise ValueError(f"{GPT_HOMES_ENV} must be a JSON object")
    homes = {}
    for name, value in settings.items():
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", name):
            raise ValueError(f"{GPT_HOMES_ENV} contains an invalid account name")
        if not isinstance(value, str) or not Path(value).is_absolute() or "\0" in value:
            raise ValueError(f"{GPT_HOMES_ENV} account homes must be absolute paths")
        homes[name] = Path(value).resolve()
    return homes


def default_gpt_home(config: AppConfig) -> Path:
    from .fleet import managed_file

    name = config.capacity.active_profile or "default"
    current = managed_file(f"codex/{name}/auth.json")
    return current.parent if current is not None else codex_home()


def gateway_key_path() -> Path:
    return agentroute_home() / "gateway.key"


def load_or_create_gateway_key(path: Path | None = None) -> str:
    """Return the client key, creating an owner-only one on first use."""
    path = path or gateway_key_path()
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(secrets.token_urlsafe(32) + "\n")
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) & 0o077:
        raise ValueError(f"{path} must be an owner-only regular file")
    key = path.read_text(encoding="utf-8").strip()
    if not key:
        raise ValueError(f"{path} is empty")
    return key


def servable_backends(config: AppConfig) -> list[str]:
    """Enabled, ready backends the gateway can call over HTTP."""
    names = [
        name
        for name, backend in config.backends.items()
        if backend.base_url and backend_readiness(config, name)[0]
    ]
    if gateway_chatgpt.login_available(default_gpt_home(config)):
        names.insert(0, gateway_chatgpt.CHATGPT_BACKEND)
    return names


def gateway_model_ids(config: AppConfig, gpt_homes: Mapping[str, Path] | None = None) -> list[str]:
    ids = [AUTO_MODEL] + [f"{ROUTED_PREFIX}/{tier}" for tier in GATEWAY_TIERS]
    for name in servable_backends(config):
        ids.extend(f"{name}/{tier}" for tier in config.backends[name].tiers)
    gpt = config.backends.get(gateway_chatgpt.CHATGPT_BACKEND)
    if gpt is not None and gpt.enabled:
        for name, home in (gpt_homes or {}).items():
            if gateway_chatgpt.login_available(home):
                ids.extend(f"gpt/{name}/{tier}" for tier in gpt.tiers)
    return ids


def latest_user_text(body: dict[str, Any]) -> str:
    """The newest user message, which is what the router classifies."""
    items = body.get("input")
    if isinstance(items, str):
        return items
    for item in reversed(items if isinstance(items, list) else []):
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        content = item.get("content")
        if isinstance(content, str):
            return content
        texts = [
            part.get("text", "")
            for part in content or []
            if isinstance(part, dict) and part.get("type") in {"input_text", "text"}
        ]
        return "\n".join(texts)
    return ""


def backend_api_key(
    config: AppConfig, name: str, credential_root: Path | None = None
) -> str | None:
    env_name = config.backends[name].api_key_env
    if not env_name:
        return None
    if credential_root is not None:
        from .fleet_bundle import managed_backend_api_key

        if env_name not in {
            "AGENTROUTE_GROK_BRIDGE_KEY",
            "AGENTROUTE_GROK_SUBSCRIPTION_BRIDGE_KEY",
        }:
            return managed_backend_api_key(credential_root, env_name)
    from .fleet import managed_api_key, managed_file

    if managed_file("agentroute/backend-credentials.env") is not None and env_name not in {
        "AGENTROUTE_GROK_BRIDGE_KEY",
        "AGENTROUTE_GROK_SUBSCRIPTION_BRIDGE_KEY",
    }:
        return managed_api_key(env_name)
    value = os.environ.get(env_name)
    if value:
        return value
    try:
        return read_managed_credential(env_name)
    except (OSError, MissingCredential):
        return None


def limit_seconds(retry_after: str | None, detail: bytes) -> float:
    """Read how long a 429 says the limit lasts, within our own bounds."""
    seconds = None
    try:
        seconds = float(json.loads(detail)["error"]["resets_at"]) - time.time()
    except (ValueError, KeyError, TypeError):
        try:
            seconds = float(retry_after or "")
        except ValueError:
            pass
    if seconds is None or not seconds > 0:
        seconds = DEFAULT_LIMIT_SECONDS
    return min(seconds, MAX_LIMIT_SECONDS)


def resolve_target(
    config: AppConfig,
    router: Router,
    model: str,
    body: dict[str, Any],
    gpt_homes: Mapping[str, Path] | None = None,
    credential_root: Path | None = None,
    limited: frozenset[str] = frozenset(),
) -> GatewayTarget:
    prefix, _, tier = model.partition("/")
    if not tier:
        raise GatewayRequestError(f"Unknown model {model!r}; list models with GET /v1/models")
    if prefix == gateway_chatgpt.CHATGPT_BACKEND and "/" in tier:
        name, _, tier = tier.partition("/")
        home = (gpt_homes or {}).get(name)
        if home is None:
            raise GatewayRequestError(f"GPT account {name!r} is not configured for the gateway")
        backend = config.backends.get(prefix)
        if backend is None or not backend.enabled:
            raise GatewayRequestError("The GPT backend is disabled")
        targets = backend.tiers
        if tier not in targets:
            raise GatewayRequestError(f"GPT account {name!r} has no {tier!r} tier")
        target = targets[tier]
        return subscription_target(
            f"{prefix}/{name}", tier, target.model, target.reasoning_effort, home
        )
    servable = servable_backends(config)
    if prefix == ROUTED_PREFIX:
        if tier != "auto" and tier not in GATEWAY_TIERS:
            raise GatewayRequestError(f"Unknown AgentRoute tier {tier!r}")
        prompt = latest_user_text(body)
        if tier != "auto":
            # The router reads tier tags from the prompt, as with "@smart" in Codex.
            prompt = f"@{tier} {prompt}"
        decision = router.route(
            RouteContext(
                session_id="gateway",
                provider="gateway",
                latest_prompt=prompt,
                failed_backends={
                    name: "reached its usage limit"
                    if name in limited
                    else "no HTTP endpoint for the gateway"
                    for name in config.backends
                    if name in limited or name not in servable
                },
            )
        )
        backend_name, target_tier = decision.backend, decision.tier.name.lower()
        target_model, effort = decision.model, decision.reasoning_effort
        if backend_name not in servable or backend_name in limited:
            raise GatewayRequestError(
                f"The router chose {backend_name}, which the gateway cannot serve"
            )
    else:
        if prefix not in servable:
            raise GatewayRequestError(f"Backend {prefix!r} is not available through the gateway")
        targets = config.backends[prefix].tiers
        if tier not in targets:
            raise GatewayRequestError(f"Backend {prefix!r} has no {tier!r} tier")
        backend_name, target_tier = prefix, tier
        target_model, effort = targets[tier].model, targets[tier].reasoning_effort
    backend = config.backends[backend_name]
    if backend_name == gateway_chatgpt.CHATGPT_BACKEND:
        return subscription_target(
            backend_name, target_tier, target_model, effort, default_gpt_home(config)
        )
    return GatewayTarget(
        backend=backend_name,
        tier=target_tier,
        model=target_model,
        reasoning_effort=effort,
        base_url=backend.base_url.rstrip("/"),
        api_key=backend_api_key(config, backend_name, credential_root),
        api_key_header=backend.api_key_header,
    )


def subscription_target(
    backend: str, tier: str, model: str, effort: str | None, home: Path
) -> GatewayTarget:
    return GatewayTarget(
        backend=backend,
        tier=tier,
        model=model,
        reasoning_effort=effort,
        base_url=gateway_chatgpt.CHATGPT_BASE_URL,
        api_key=None,
        api_key_header="authorization",
        subscription_home=home,
    )


def normalized_input(items: Any) -> Any:
    """Spell out the message items the Responses API lets clients abbreviate.

    Clients may send a bare string or omit ``"type": "message"`` on role items.
    AgentRoute's bridges were written against Codex, which always sends the full
    form, so the gateway forwards that form to every backend.
    """
    if isinstance(items, str):
        return [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": items}]}
        ]
    if not isinstance(items, list):
        return items
    return [
        {"type": "message", **item}
        if isinstance(item, dict) and "role" in item and "type" not in item
        else item
        for item in items
    ]


def upstream_body(body: dict[str, Any], target: GatewayTarget) -> dict[str, Any]:
    forwarded = dict(body, model=target.model, input=normalized_input(body.get("input")))
    if target.subscription:
        forwarded = gateway_chatgpt.subscription_body(forwarded)
    reasoning = dict(forwarded.get("reasoning") or {})
    if target.reasoning_effort and not reasoning.get("effort"):
        reasoning["effort"] = target.reasoning_effort
        forwarded["reasoning"] = reasoning
    return forwarded


def upstream_request(body: dict[str, Any], target: GatewayTarget) -> urllib.request.Request:
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
    if target.subscription_home is not None:
        login = gateway_chatgpt.current_login(target.subscription_home)
        headers.update(gateway_chatgpt.request_headers(login))
    elif target.api_key:
        if target.api_key_header.lower() == "authorization":
            headers["Authorization"] = f"Bearer {target.api_key}"
        else:
            headers[target.api_key_header] = target.api_key
    return urllib.request.Request(
        f"{target.base_url}/responses",
        data=json.dumps(upstream_body(body, target)).encode(),
        headers=headers,
        method="POST",
    )


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        host: str,
        port: int,
        client_key: str,
        config: AppConfig | None = None,
        router: Router | None = None,
    ):
        self.client_key = client_key
        self.gpt_homes = named_gpt_homes()
        self.config = config or load_config()
        self.router = router or Router(self.config)
        # Provider name to the time its usage limit stops keeping it out of routing.
        self.limited: dict[str, float] = {}
        super().__init__((host, port), GatewayHandler)


class GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "agentroute-gateway"
    server: GatewayServer

    def log_message(self, *_: Any) -> None:
        pass  # Never record prompts, credentials or model output.

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"error": {"message": message, "type": "agentroute_gateway_error"}})

    def _authorized(self) -> bool:
        supplied = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        return hmac.compare_digest(supplied.encode(), self.server.client_key.encode())

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        path = self.path.split("?")[0].rstrip("/")
        if path in {"/healthz", "/health"}:
            self._json(200, {"status": "ok"})
            return
        if not self._authorized():
            self._error(401, "Missing or invalid gateway key")
            return
        if path.endswith("/models"):
            from .fleet import fleet_home

            config = (
                load_config() if (fleet_home() / "worker.json").exists() else self.server.config
            )
            homes = (
                {
                    name: Path(config.capacity.profiles[name].credential_home)
                    for name in self.server.gpt_homes
                    if name in config.capacity.profiles
                    and config.capacity.profiles[name].credential_home
                }
                if (fleet_home() / "worker.json").exists()
                else self.server.gpt_homes
            )
            data = [
                {"id": model, "object": "model", "owned_by": "agentroute"}
                for model in gateway_model_ids(config, homes)
            ]
            self._json(200, {"object": "list", "data": data})
            return
        self._error(404, "Not found")

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        if not self._authorized():
            self._error(401, "Missing or invalid gateway key")
            return
        if not self.path.split("?")[0].rstrip("/").endswith("/responses"):
            self._error(404, "Only POST /v1/responses is supported")
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_REQUEST_BYTES:
            self._error(413, "Request body is too large")
            return
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise GatewayRequestError("Request body must be a JSON object")
            model = str(body.get("model") or AUTO_MODEL)
            from .fleet import fleet_home

            config = self.server.config
            router = self.server.router
            gpt_homes = self.server.gpt_homes
            credential_root = None
            if (fleet_home() / "worker.json").exists():
                from .fleet import pinned_config
                from .fleet_protocol import current_snapshot_dir

                current = current_snapshot_dir(fleet_home())
                if current is None:
                    raise GatewayRequestError("Worker has no synchronized setup")
                credential_root = current / "files"
                from .config import config_path

                config = pinned_config(current, load_config(config_path()))
                router = Router(config)
                gpt_homes = {
                    name: Path(config.capacity.profiles[name].credential_home)
                    for name in self.server.gpt_homes
                    if name in config.capacity.profiles
                    and config.capacity.profiles[name].credential_home
                }
            routed = model.partition("/")[0] == ROUTED_PREFIX
            now = time.time()
            limited = frozenset(
                name for name, until in list(self.server.limited.items()) if routed and until > now
            )

            def resolve(skip: frozenset[str]) -> GatewayTarget:
                return resolve_target(config, router, model, body, gpt_homes, credential_root, skip)

            try:
                target = resolve(limited)
            except GatewayRequestError:
                if not limited:
                    raise
                # Everything usable is limited: ask anyway and let the provider answer.
                target = resolve(frozenset())
        except json.JSONDecodeError:
            self._error(400, "Request body is not valid JSON")
            return
        except GatewayRequestError as exc:
            self._error(400, str(exc))
            return
        self._forward(body, target, resolve if routed else None, limited)

    def _forward(
        self,
        body: dict[str, Any],
        target: GatewayTarget,
        reroute: Callable[[frozenset[str]], GatewayTarget] | None = None,
        limited: frozenset[str] = frozenset(),
    ) -> None:
        route = f"{target.backend}/{target.tier} {target.model}"
        try:
            upstream = open_upstream(
                upstream_request(body, target), timeout=UPSTREAM_TIMEOUT_SECONDS
            )
        except urllib.error.HTTPError as exc:
            gateway_usage.record(target.backend, target.tier, target.model, ok=False)
            detail = exc.read(64 * 1024)
            # A 429 comes before any answer, so another provider can safely take the request.
            if exc.code == 429 and reroute is not None:
                seconds = limit_seconds(exc.headers.get("Retry-After"), detail)
                self.server.limited[target.backend] = time.time() + seconds
                limited |= {target.backend}
                try:
                    fallback = reroute(limited)
                except GatewayRequestError:
                    fallback = None
                if fallback is not None:
                    self._forward(body, fallback, reroute, limited)
                    return
            self.send_response(exc.code)
            self.send_header("Content-Type", exc.headers.get("Content-Type", "application/json"))
            self.send_header("Content-Length", str(len(detail)))
            self.send_header("X-AgentRoute-Route", route)
            self.end_headers()
            self.wfile.write(detail)
            return
        except gateway_chatgpt.ChatGptLoginError as exc:
            gateway_usage.record(target.backend, target.tier, target.model, ok=False)
            self._error(502, str(exc))
            return
        except ValueError as exc:
            self._error(400, str(exc))
            return
        except OSError as exc:
            gateway_usage.record(target.backend, target.tier, target.model, ok=False)
            self._error(502, f"{target.backend} is unreachable: {exc}")
            return
        with upstream:
            self.send_response(upstream.status)
            self.send_header(
                "Content-Type", upstream.headers.get("Content-Type", "application/json")
            )
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("X-AgentRoute-Route", route)
            self.end_headers()
            tail = bytearray()
            completed = False
            try:
                while chunk := upstream.read1(STREAM_CHUNK_BYTES):
                    tail.extend(chunk)
                    del tail[: max(0, len(tail) - gateway_usage.MAX_TAIL_BYTES)]
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                completed = True
            except (BrokenPipeError, ConnectionResetError):
                pass
            gateway_usage.record(
                target.backend,
                target.tier,
                target.model,
                ok=completed and upstream.status < 400,
                usage=gateway_usage.usage_from_tail(bytes(tail)),
            )


def serve(host: str = DEFAULT_GATEWAY_HOST, port: int = DEFAULT_GATEWAY_PORT) -> None:
    server = GatewayServer(host, port, load_or_create_gateway_key())
    print(f"AgentRoute gateway listening on http://{host}:{port}/v1", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
