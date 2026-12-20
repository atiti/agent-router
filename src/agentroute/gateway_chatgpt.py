"""ChatGPT subscription access for the gateway.

Codex owns the ChatGPT login. The gateway only reads the current access token from
Codex's ``auth.json`` and never writes it. When the token is close to expiry, a
short-lived Codex app-server is started so Codex itself performs the refresh and
rotation, and the gateway reads the file again.
"""

from __future__ import annotations

import base64
import json
import math
import os
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any

from .config import codex_home
from .install import _CodexAppServer
from .profiles import routed_codex_binary

CHATGPT_BASE_URL = "https://chatgpt.com/backend-api/codex"
CHATGPT_BACKEND = "gpt"
ORIGINATOR = "codex_cli_rs"
REFRESH_MARGIN_SECONDS = 600
_refresh_locks: dict[Path, Lock] = {}
_refresh_locks_guard = Lock()
# The subscription endpoint rejects sampling and bookkeeping fields that general
# Responses clients send by default.
UNSUPPORTED_FIELDS = (
    "max_output_tokens",
    "temperature",
    "top_p",
    "user",
    "metadata",
    "truncation",
)


class ChatGptLoginError(RuntimeError):
    """The Codex ChatGPT login is missing or could not be refreshed."""


@dataclass(frozen=True)
class ChatGptLogin:
    access_token: str
    account_id: str


def _read_login(home: Path) -> tuple[ChatGptLogin, float] | None:
    try:
        payload = json.loads((home / "auth.json").read_text(encoding="utf-8"))
        tokens = payload["tokens"]
        token, account_id = tokens["access_token"], tokens["account_id"]
        if not isinstance(token, str) or not isinstance(account_id, str) or not account_id:
            return None
        claims = token.split(".")[1]
        padding = "=" * (-len(claims) % 4)
        expires_at = float(json.loads(base64.urlsafe_b64decode(claims + padding))["exp"])
    except (OSError, KeyError, IndexError, OverflowError, TypeError, ValueError):
        return None
    if payload.get("auth_mode") not in {"chatgpt", "chatgptAuthTokens"} or not math.isfinite(
        expires_at
    ):
        return None
    return ChatGptLogin(token, account_id), expires_at


def login_available(home: Path | None = None) -> bool:
    return _read_login(home if home is not None else codex_home()) is not None


def current_login(home: Path | None = None) -> ChatGptLogin:
    """The live access token, refreshed through Codex when it is about to expire."""
    home = home if home is not None else codex_home()
    if os.environ.get("AGENTROUTE_FLEET_ACCESS_ONLY") == "1":
        from .fleet import managed_file

        # Profile directories are stable names; resolve their current generation once.
        name = home.name if home.parent.name == "codex" else "default"
        current = managed_file(f"codex/{name}/auth.json")
        if current is not None:
            home = current.parent
    missing_login = "No ChatGPT login found; sign in with `codex login`"
    found = _read_login(home)
    if found is None:
        raise ChatGptLoginError(missing_login)
    login, expires_at = found
    if os.environ.get("AGENTROUTE_FLEET_ACCESS_ONLY") == "1":
        if expires_at <= time.time():
            raise ChatGptLoginError("Synced ChatGPT access expired; waiting for the master push")
        return login
    if expires_at - time.time() > REFRESH_MARGIN_SECONDS:
        return login
    with _refresh_locks_guard:
        lock = _refresh_locks.setdefault(home, Lock())
    with lock:
        # A concurrent request may have already rotated this home's refresh token.
        found = _read_login(home)
        if found is None:
            raise ChatGptLoginError(missing_login)
        if found[1] - time.time() > REFRESH_MARGIN_SECONDS:
            return found[0]
        try:
            with _CodexAppServer(
                routed_codex_binary(), codex_home=home, model_provider="openai"
            ) as client:
                client.request("model/list", {"limit": 1})
        except (OSError, RuntimeError) as exc:
            raise ChatGptLoginError("Codex could not refresh the ChatGPT login") from exc
        refreshed = _read_login(home)
        if refreshed is None or refreshed[1] - time.time() <= 0:
            raise ChatGptLoginError("The ChatGPT login expired; sign in again with `codex login`")
        return refreshed[0]


def request_headers(login: ChatGptLogin) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {login.access_token}",
        "chatgpt-account-id": login.account_id,
        "originator": ORIGINATOR,
    }


def developer_role_for_system(items: Any) -> Any:
    """The subscription endpoint rejects the system role but accepts developer."""
    if not isinstance(items, list):
        return items
    return [
        {**item, "role": "developer"}
        if isinstance(item, dict) and item.get("role") == "system"
        else item
        for item in items
    ]


def subscription_body(body: dict[str, Any]) -> dict[str, Any]:
    """Adapt a general Responses request to what the subscription endpoint accepts."""
    if body.get("stream") is False:
        raise ValueError("The ChatGPT subscription route only supports streaming requests")
    adapted = {k: v for k, v in body.items() if k not in UNSUPPORTED_FIELDS}
    adapted["input"] = developer_role_for_system(adapted.get("input"))
    adapted.update(stream=True, store=False)
    adapted.setdefault("instructions", "")
    return adapted
