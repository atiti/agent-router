import base64
import json
import stat
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agentroute import gateway_chatgpt
from agentroute.config import default_config
from agentroute.gateway import (
    GatewayRequestError,
    GatewayServer,
    gateway_model_ids,
    load_or_create_gateway_key,
    normalized_input,
    resolve_target,
)
from agentroute.models import Tier


class RecordingRouter:
    def __init__(self, backend="deepseek"):
        self.backend = backend
        self.contexts = []

    def route(self, context):
        self.contexts.append(context)
        return SimpleNamespace(
            backend=self.backend, tier=Tier.SMART, model="routed-model", reasoning_effort="high"
        )


real_login_available = gateway_chatgpt.login_available


@pytest.fixture(autouse=True)
def no_chatgpt_login(monkeypatch):
    monkeypatch.setattr(gateway_chatgpt, "login_available", lambda: False)


def deepseek_config(monkeypatch, base_url="https://api.deepseek.com"):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "upstream-secret")
    config = default_config()
    config.backends["deepseek"].enabled = True
    config.backends["deepseek"].base_url = base_url
    return config


def test_client_key_is_created_owner_only_and_reused(tmp_path):
    path = tmp_path / "gateway.key"
    key = load_or_create_gateway_key(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_or_create_gateway_key(path) == key


def test_client_key_rejects_group_readable_file(tmp_path):
    path = tmp_path / "gateway.key"
    path.write_text("shared\n")
    path.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        load_or_create_gateway_key(path)


def test_abbreviated_messages_are_expanded_for_codex_shaped_bridges():
    assert normalized_input("hi") == [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}
    ]
    call = {"type": "function_call_output", "call_id": "c1", "output": "ok"}
    expanded = normalized_input([{"role": "user", "content": "hi"}, call])
    assert expanded == [{"type": "message", "role": "user", "content": "hi"}, call]


def test_models_list_only_backends_with_an_http_endpoint(monkeypatch):
    ids = gateway_model_ids(deepseek_config(monkeypatch))
    assert "agentroute/auto" in ids and "deepseek/smart" in ids
    assert not any(model.startswith("gpt/") for model in ids)


def test_pinned_backend_uses_its_tier_target_and_credential(monkeypatch):
    config = deepseek_config(monkeypatch)
    target = resolve_target(config, RecordingRouter(), "deepseek/smart", {})
    assert target.backend == "deepseek"
    assert target.model == config.backends["deepseek"].tiers["smart"].model
    assert target.api_key == "upstream-secret"


def test_pinned_subscription_backend_without_endpoint_is_rejected(monkeypatch):
    with pytest.raises(GatewayRequestError, match="not available"):
        resolve_target(deepseek_config(monkeypatch), RecordingRouter(), "gpt/smart", {})


def test_auto_routes_the_latest_user_message_and_excludes_unservable_backends(monkeypatch):
    router = RecordingRouter()
    body = {
        "input": [
            {"role": "user", "content": "old question"},
            {"role": "assistant", "content": "old answer"},
            {"role": "user", "content": [{"type": "input_text", "text": "new question"}]},
        ]
    }
    target = resolve_target(deepseek_config(monkeypatch), router, "agentroute/auto", body)
    context = router.contexts[0]
    assert context.latest_prompt == "new question"
    assert "gpt" in context.failed_backends and "deepseek" not in context.failed_backends
    assert (target.backend, target.tier, target.model) == ("deepseek", "smart", "routed-model")


def test_fixed_tier_is_passed_to_the_router_as_a_prompt_tag(monkeypatch):
    router = RecordingRouter()
    resolve_target(deepseek_config(monkeypatch), router, "agentroute/max", {"input": "hello"})
    assert router.contexts[0].latest_prompt == "@max hello"


def test_router_choice_outside_the_gateway_fails_closed(monkeypatch):
    with pytest.raises(GatewayRequestError, match="cannot serve"):
        resolve_target(deepseek_config(monkeypatch), RecordingRouter("gpt"), "agentroute/auto", {})


def serve_in_thread(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{server.server_address[1]}"


def test_requests_are_authenticated_rewritten_and_streamed(monkeypatch):
    received = {}

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            received["path"] = self.path
            received["authorization"] = self.headers["Authorization"]
            received["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            payload = b'data: {"type":"response.completed"}\n\n'
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    upstream_url = serve_in_thread(upstream)
    config = deepseek_config(monkeypatch, f"{upstream_url}/v1")
    gateway = GatewayServer("127.0.0.1", 0, "client-key", config, RecordingRouter())
    gateway_url = serve_in_thread(gateway)
    try:
        request = {"model": "agentroute/auto", "stream": True, "input": "hello"}

        def post(key):
            return urllib.request.urlopen(
                urllib.request.Request(
                    f"{gateway_url}/v1/responses",
                    data=json.dumps(request).encode(),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
                ),
                timeout=10,
            )

        with pytest.raises(urllib.error.HTTPError) as rejected:
            post("wrong")
        assert rejected.value.code == 401
        assert "path" not in received

        with post("client-key") as response:
            assert response.headers["X-AgentRoute-Route"] == "deepseek/smart routed-model"
            assert b"response.completed" in response.read()
        assert received["path"] == "/v1/responses"
        assert received["authorization"] == "Bearer upstream-secret"
        assert received["body"]["model"] == "routed-model"
        assert received["body"]["reasoning"] == {"effort": "high"}
        assert received["body"]["input"][0]["type"] == "message"
    finally:
        gateway.shutdown()
        upstream.shutdown()


def fake_token(expires_in):
    claims = json.dumps({"exp": time.time() + expires_in}).encode()
    return "h." + base64.urlsafe_b64encode(claims).decode().rstrip("=") + ".s"


def write_login(home, expires_in, token_name="access"):
    (home / "auth.json").write_text(
        json.dumps(
            {
                "auth_mode": "chatgpt",
                "tokens": {
                    "access_token": fake_token(expires_in) + token_name,
                    "account_id": "acct-1",
                    "refresh_token": "never-read",
                },
            }
        )
    )


def test_subscription_body_adapts_general_clients():
    body = {"model": "m", "input": [], "temperature": 0.2, "max_output_tokens": 50, "tools": []}
    adapted = gateway_chatgpt.subscription_body(body)
    assert adapted == {
        "model": "m",
        "input": [],
        "tools": [],
        "stream": True,
        "store": False,
        "instructions": "",
    }
    with pytest.raises(ValueError, match="streaming"):
        gateway_chatgpt.subscription_body({"stream": False})


def test_subscription_body_sends_system_messages_as_developer_messages():
    body = {"input": [{"role": "system", "content": "be terse"}, {"role": "user", "content": "hi"}]}
    roles = [item["role"] for item in gateway_chatgpt.subscription_body(body)["input"]]
    assert roles == ["developer", "user"]


def test_subscription_is_served_only_with_a_chatgpt_login(monkeypatch, tmp_path):
    monkeypatch.setattr(gateway_chatgpt, "login_available", real_login_available)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    assert not gateway_chatgpt.login_available()
    write_login(tmp_path, 3600)
    assert gateway_chatgpt.login_available()
    config = default_config()
    target = resolve_target(config, RecordingRouter(), "gpt/smart", {})
    assert target.subscription and target.base_url == gateway_chatgpt.CHATGPT_BASE_URL
    assert target.model == config.backends["gpt"].tiers["smart"].model


def test_live_token_is_used_without_starting_codex(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    write_login(tmp_path, 3600)
    monkeypatch.setattr(
        gateway_chatgpt, "_CodexAppServer", lambda *a, **k: pytest.fail("refresh not needed")
    )
    headers = gateway_chatgpt.request_headers(gateway_chatgpt.current_login())
    assert headers["chatgpt-account-id"] == "acct-1"
    assert headers["Authorization"].startswith("Bearer ")


def test_expiring_token_is_refreshed_by_codex_then_reread(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    write_login(tmp_path, 60, "old")
    refreshed = []

    class FakeCodex:
        def __init__(self, binary):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def request(self, method, params):
            refreshed.append(method)
            write_login(tmp_path, 3600, "new")

    monkeypatch.setattr(gateway_chatgpt, "_CodexAppServer", FakeCodex)
    login = gateway_chatgpt.current_login()
    assert refreshed == ["model/list"] and login.access_token.endswith("new")


def test_refresh_that_leaves_an_expired_token_fails(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    write_login(tmp_path, -5)

    class IdleCodex:
        def __init__(self, binary):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def request(self, method, params):
            pass

    monkeypatch.setattr(gateway_chatgpt, "_CodexAppServer", IdleCodex)
    with pytest.raises(gateway_chatgpt.ChatGptLoginError, match="expired"):
        gateway_chatgpt.current_login()
