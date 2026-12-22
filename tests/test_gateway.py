import base64
import io
import json
import os
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from textwrap import dedent
from types import SimpleNamespace

import pytest

from agentroute import gateway, gateway_chatgpt
from agentroute.config import default_config
from agentroute.gateway import (
    GPT_HOMES_ENV,
    GatewayRequestError,
    GatewayServer,
    gateway_model_ids,
    load_or_create_gateway_key,
    named_gpt_homes,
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


@pytest.fixture(autouse=True)
def isolate_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "agentroute"))
    monkeypatch.setenv("AGENTROUTE_CREDENTIALS_FILE", str(tmp_path / "backend-credentials.env"))
    monkeypatch.delenv(GPT_HOMES_ENV, raising=False)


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


class BackendOrderRouter:
    """Picks the first of its backends that the gateway has not ruled out."""

    def __init__(self, *order):
        self.order = order

    def route(self, context):
        backend = next(
            (name for name in self.order if name not in context.failed_backends), self.order[0]
        )
        return SimpleNamespace(
            backend=backend, tier=Tier.SMART, model=f"{backend}-model", reasoning_effort="high"
        )


def test_usage_limit_moves_a_routed_request_to_the_next_provider(monkeypatch):
    calls = []

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            model = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["model"]
            calls.append(model)
            limited = model.startswith("deepseek") or model == "pinned-limited"
            payload = json.dumps(
                {"error": {"type": "usage_limit_reached", "resets_at": time.time() + 3600}}
                if limited
                else {"ok": model}
            ).encode()
            self.send_response(429 if limited else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    upstream_url = serve_in_thread(upstream)
    config = deepseek_config(monkeypatch, f"{upstream_url}/v1")
    config.backends["azure"].enabled = True
    config.backends["azure"].base_url = f"{upstream_url}/v1"
    monkeypatch.setattr(gateway, "servable_backends", lambda _config: ["deepseek", "azure"])
    server = GatewayServer(
        "127.0.0.1", 0, "client-key", config, BackendOrderRouter("deepseek", "azure")
    )
    url = serve_in_thread(server)

    def post(model):
        return urllib.request.urlopen(
            urllib.request.Request(
                f"{url}/v1/responses",
                data=json.dumps({"model": model, "input": "hello"}).encode(),
                headers={"Authorization": "Bearer client-key"},
            ),
            timeout=10,
        )

    try:
        with post("agentroute/auto") as response:
            assert response.headers["X-AgentRoute-Route"] == "azure/smart azure-model"
        assert calls == ["deepseek-model", "azure-model"]
        # The limited provider is left out of the next routed request.
        with post("agentroute/auto") as response:
            response.read()
        assert calls[2:] == ["azure-model"]
        # A pinned model keeps the provider's own answer.
        with pytest.raises(urllib.error.HTTPError) as pinned:
            post("deepseek/smart")
        assert pinned.value.code == 429
    finally:
        server.shutdown()
        upstream.shutdown()


def test_usage_limit_is_passed_through_when_no_provider_is_left(monkeypatch):
    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(429)
            self.send_header("Retry-After", "5")
            self.send_header("Content-Length", "0")
            self.end_headers()

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    config = deepseek_config(monkeypatch, f"{serve_in_thread(upstream)}/v1")
    server = GatewayServer("127.0.0.1", 0, "client-key", config, RecordingRouter())
    url = serve_in_thread(server)
    try:
        for _ in range(2):
            with pytest.raises(urllib.error.HTTPError) as limited:
                urllib.request.urlopen(
                    urllib.request.Request(
                        f"{url}/v1/responses",
                        data=b'{"model": "agentroute/auto", "input": "hello"}',
                        headers={"Authorization": "Bearer client-key"},
                    ),
                    timeout=10,
                )
            assert limited.value.code == 429
    finally:
        server.shutdown()
        upstream.shutdown()


def fake_token(expires_in):
    claims = json.dumps({"exp": time.time() + expires_in}).encode()
    return "h." + base64.urlsafe_b64encode(claims).decode().rstrip("=") + ".s"


def write_login(home, expires_in, token_name="access", *, account_id="acct-1"):
    (home / "auth.json").write_text(
        json.dumps(
            {
                "auth_mode": "chatgpt",
                "tokens": {
                    "access_token": fake_token(expires_in) + token_name,
                    "account_id": account_id,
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
        def __init__(self, binary, *, codex_home, model_provider):
            assert codex_home == tmp_path
            assert model_provider == "openai"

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
        def __init__(self, binary, **kwargs):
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


@pytest.mark.parametrize(
    "value",
    ["not-json", "[]", '{"team/other":"/absolute"}', '{"team":"relative"}', '{"team":null}'],
)
def test_invalid_named_account_config_fails_at_startup(monkeypatch, value):
    monkeypatch.setenv(GPT_HOMES_ENV, value)
    with pytest.raises(ValueError, match=GPT_HOMES_ENV):
        named_gpt_homes()


def test_named_account_model_is_unavailable_when_gpt_is_disabled(tmp_path):
    write_login(tmp_path, 3600)
    config = default_config()
    config.backends["gpt"].enabled = False
    homes = {"team": tmp_path}
    assert "gpt/team/normal" not in gateway_model_ids(config, homes)
    with pytest.raises(GatewayRequestError, match="disabled"):
        resolve_target(config, RecordingRouter(), "gpt/team/normal", {}, homes)


def test_named_gpt_requests_use_separate_refresh_subprocesses(monkeypatch, tmp_path):
    write_login(tmp_path, 3600, "default", account_id="acct-default")
    homes = {name: tmp_path / name for name in ("alpha", "beta", "missing", "invalid", "stale")}
    for name in ("alpha", "beta", "stale"):
        home = homes[name]
        home.mkdir()
        if name != "stale":
            write_login(home, 3600, f"{name}-new", account_id=f"acct-{name}")
            (home / "auth.json").rename(home / "refreshed.json")
        write_login(home, -60, f"{name}-old", account_id=f"acct-{name}")
    homes["invalid"].mkdir()
    (homes["invalid"] / "auth.json").write_text(
        '{"auth_mode":"chatgpt","tokens":{"access_token":42,"account_id":"acct-invalid"}}'
    )
    monkeypatch.setenv(GPT_HOMES_ENV, json.dumps({name: str(path) for name, path in homes.items()}))

    codex = tmp_path / "fixture-codex"
    codex.write_text(
        f"#!{sys.executable}\n"
        + dedent("""\
        import json
        import os
        import sys
        from pathlib import Path

        assert sys.argv[1:] == ["app-server", "--stdio", "-c", 'model_provider="openai"']
        home = Path(os.environ["CODEX_HOME"])
        for line in sys.stdin:
            request = json.loads(line)
            if request["method"] == "model/list":
                with (home / "refresh-attempts").open("a") as log:
                    log.write("refresh\\n")
                if home.name == "stale":
                    print(json.dumps({"id": request["id"], "error": "fixture secret"}), flush=True)
                    continue
                (home / "refreshed.json").replace(home / "auth.json")
            if "id" in request:
                print(json.dumps({"id": request["id"], "result": {}}), flush=True)
        """)
    )
    codex.chmod(0o700)
    monkeypatch.setattr(gateway_chatgpt, "routed_codex_binary", lambda: codex)

    class FakeUpstream(io.BytesIO):
        status = 200
        headers = {"Content-Type": "text/event-stream"}

    def upstream(request, *, timeout):
        assert request.full_url == f"{gateway_chatgpt.CHATGPT_BASE_URL}/responses"
        body = json.loads(request.data)
        return FakeUpstream(
            json.dumps(
                {
                    "account": request.get_header("Chatgpt-account-id"),
                    "auth": request.get_header("Authorization"),
                    "model": body["model"],
                }
            ).encode()
        )

    monkeypatch.setattr(gateway, "open_upstream", upstream)
    config = default_config()
    router = RecordingRouter("gpt")
    with GatewayServer("127.0.0.1", 0, "client-key", config, router) as server:
        url = serve_in_thread(server)
        headers = {"Authorization": "Bearer client-key"}

        def post(model):
            request = urllib.request.Request(
                f"{url}/v1/responses", data=json.dumps({"model": model}).encode(), headers=headers
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.headers["X-AgentRoute-Route"], json.load(response)

        try:
            # Configuration is captured when the server starts.
            monkeypatch.delenv(GPT_HOMES_ENV)
            request = urllib.request.Request(f"{url}/v1/models", headers=headers)
            with urllib.request.urlopen(request, timeout=10) as response:
                models = {model["id"] for model in json.load(response)["data"]}
            assert {"gpt/normal", "gpt/alpha/normal", "gpt/beta/normal"} <= models
            assert {"gpt/missing/normal", "gpt/invalid/normal"}.isdisjoint(models)

            selections = ["alpha", "beta", "alpha"]
            with ThreadPoolExecutor(max_workers=3) as executor:
                responses = list(executor.map(lambda name: post(f"gpt/{name}/normal"), selections))
            model = config.backends["gpt"].tiers["normal"].model
            for name, (route, payload) in zip(selections, responses, strict=True):
                assert route == f"gpt/{name}/normal {model}"
                assert payload["account"] == f"acct-{name}"
                assert payload["auth"].startswith("Bearer ")
                assert payload["auth"].endswith(f"{name}-new")
                assert payload["model"] == model
            for name in ("alpha", "beta"):
                assert (homes[name] / "refresh-attempts").read_text() == "refresh\n"
            for model_id, error_code in (
                ("gpt/unknown/normal", 400),
                ("gpt/alpha/unknown", 400),
                ("gpt/missing/normal", 502),
                ("gpt/invalid/normal", 502),
                ("gpt/stale/normal", 502),
            ):
                with pytest.raises(urllib.error.HTTPError) as rejected:
                    post(model_id)
                with rejected.value as error:
                    assert error.code == error_code
                    assert b"fixture secret" not in error.read()
            assert not router.contexts
            assert post("gpt/normal")[1]["account"] == "acct-default"
            assert post("agentroute/normal")[1]["account"] == "acct-default"
            assert router.contexts[0].latest_prompt.startswith("@normal ")
            assert os.environ["CODEX_HOME"] == str(tmp_path)
            assert not (tmp_path / "refresh-attempts").exists()
        finally:
            server.shutdown()
