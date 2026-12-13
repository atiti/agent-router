import json
import threading
from http.client import HTTPConnection
from io import BytesIO
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from agentroute.config import default_config
from agentroute.gateway import resolve_target, upstream_request
from agentroute.grok_bridge import (
    SUBSCRIPTION_BRIDGE_KEY_ENV,
    UPSTREAM,
    GrokCredential,
    GrokServer,
    ensure_backend,
)
from agentroute.grok_cli import app
from agentroute.providers import import_backend_credential

CLIENT_KEY = "fixture-gateway-to-bridge-key"
SUBSCRIPTION_TOKEN = "fixture-subscription-token"


@pytest.fixture
def managed_backend(tmp_path, monkeypatch):
    store = tmp_path / "backend-credentials.env"
    monkeypatch.setenv("AGENTROUTE_CREDENTIALS_FILE", str(store))
    monkeypatch.delenv(SUBSCRIPTION_BRIDGE_KEY_ENV, raising=False)
    config = default_config()
    ensure_backend(config)
    config.backends["grok"].api_key_env = SUBSCRIPTION_BRIDGE_KEY_ENV
    monkeypatch.setenv("FIXTURE_CLIENT_KEY", CLIENT_KEY)
    import_backend_credential(config, "grok", "FIXTURE_CLIENT_KEY")
    return config, store


def test_gateway_bearer_required_before_subscription_calls(managed_backend, monkeypatch):
    config, _ = managed_backend
    monkeypatch.setattr("agentroute.gateway.gateway_chatgpt.login_available", lambda: False)
    monkeypatch.setattr(GrokCredential, "version", lambda self: "1.0.70")
    login_reads = []
    upstream_calls = []
    usage_calls = []

    def current(self):
        login_reads.append(True)
        return {"key": SUBSCRIPTION_TOKEN}

    def upstream(request, *, timeout):
        upstream_calls.append(request)
        response = BytesIO(b'data: {"type":"response.completed","response":{"output":[]}}\n\n')
        response.headers = {"Content-Type": "text/event-stream"}
        return response

    def fetch_usage(credential, version):
        usage_calls.append(version)
        return {"fixture": "usage"}

    monkeypatch.setattr(GrokCredential, "current", current)
    monkeypatch.setattr("agentroute.grok_bridge.open_upstream", upstream)
    monkeypatch.setattr("agentroute.grok_usage.fetch_usage", fetch_usage)

    def serve_fixture(bridge):
        with bridge:
            config.backends["grok"].base_url = f"http://127.0.0.1:{bridge.server_port}/v1"
            body = {"input": "fixture prompt"}
            target = resolve_target(config, None, "grok/normal", body)
            forwarded = upstream_request(body, target)
            authorization = forwarded.get_header("Authorization")
            assert authorization == f"Bearer {CLIENT_KEY}"

            def request(method, path, headers=(), data=None):
                connection = HTTPConnection("127.0.0.1", bridge.server_port, timeout=3)
                try:
                    connection.putrequest(method, path)
                    for header in headers:
                        connection.putheader("Authorization", header)
                    if data is not None:
                        connection.putheader("Content-Length", str(len(data)))
                    connection.endheaders(data)
                    response = connection.getresponse()
                    return response.status, response.read()
                finally:
                    connection.close()

            thread = threading.Thread(target=serve_forever, args=(bridge,), daemon=True)
            thread.start()
            try:
                for headers in (
                    (),
                    ("Bearer wrong-key",),
                    ("Bearer ar-grok-fixture-api-key",),
                    (CLIENT_KEY,),
                    ("Bearer café",),
                    (authorization, "Bearer wrong-key"),
                ):
                    assert request("POST", "/v1/responses", headers, forwarded.data)[0] == 401
                    assert request("GET", "/usage", headers)[0] == 401
                    assert request("GET", "/v1/models", headers)[0] == 401
                assert request("POST", "/v1/responses", data=b"bad JSON")[0] == 401
                assert request("GET", "/healthz")[0] == 200
                assert login_reads == upstream_calls == usage_calls == []

                status, stream = request(
                    "POST", "/v1/responses", (authorization,), forwarded.data
                )
                assert status == 200 and b"response.completed" in stream
                status, usage = request("GET", "/usage", (authorization,))
                assert status == 200 and json.loads(usage) == {"fixture": "usage"}
                assert request("GET", "/v1/models", (authorization,))[0] == 200
            finally:
                bridge.shutdown()
                thread.join()

    serve_forever = GrokServer.serve_forever
    monkeypatch.setattr(GrokServer, "serve_forever", serve_fixture)
    monkeypatch.setattr("agentroute.grok_cli.DEFAULT_PORT", 0)
    result = CliRunner().invoke(app, ["serve", "--require-gateway-client-key"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert len(login_reads) == len(upstream_calls) == len(usage_calls) == 1
    assert upstream_calls[0].full_url == f"{UPSTREAM}/responses"
    assert upstream_calls[0].get_header("Authorization") == f"Bearer {SUBSCRIPTION_TOKEN}"


@pytest.mark.parametrize("unsafe_store", ["missing", "group-readable"])
def test_protected_serve_rejects_unavailable_key(managed_backend, monkeypatch, unsafe_store):
    _, store = managed_backend
    if unsafe_store == "missing":
        store.unlink()
    else:
        store.chmod(0o640)
    monkeypatch.setenv(SUBSCRIPTION_BRIDGE_KEY_ENV, CLIENT_KEY)
    monkeypatch.setattr(
        "agentroute.grok_cli.GrokServer", lambda *a, **k: pytest.fail("must not start the bridge")
    )
    result = CliRunner().invoke(app, ["serve", "--require-gateway-client-key"])
    assert result.exit_code == 2
    assert "owner-only backend credential store" in result.output
    assert CLIENT_KEY not in result.output


def test_serve_stays_unauthenticated_by_default(managed_backend, monkeypatch):
    server_factory = Mock()
    monkeypatch.setattr("agentroute.grok_cli.GrokServer", server_factory)
    result = CliRunner().invoke(app, ["serve"])
    assert result.exit_code == 0
    assert server_factory.call_args.kwargs["gateway_client_key"] is None
    server_factory.return_value.serve_forever.assert_called_once_with()


def test_gateway_bearer_option_is_subscription_only():
    result = CliRunner().invoke(
        app, ["serve", "--credential", "api-key", "--require-gateway-client-key"]
    )
    assert result.exit_code == 2
    assert "for subscription mode" in result.output
