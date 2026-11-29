from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace

from agentroute import quota_continuation as recovery
from agentroute import quota_recovery, waits
from agentroute.config import default_config
from agentroute.profiles import account_hash

ORIGINAL = "11111111-1111-7111-8111-111111111111"
THREAD = "22222222-2222-7222-8222-222222222222"
SOURCE = account_hash("source")


class Client:
    def __init__(self, guard=True, drop_reply=False):
        self.guard = guard
        self.drop_reply = drop_reply
        self.starts = []

    def request(self, method, params):
        if method == "experimentalFeature/list":
            return {"data": [{"name": recovery.FEATURE, "enabled": self.guard}]}
        if method == "account/rateLimits/read":
            return {"accountId": "source", "ordinaryUsageAllowed": False}
        if method == "thread/loaded/list":
            return {"data": [THREAD]}
        if method == "thread/read":
            return {
                "thread": {
                    "status": {"type": "systemError"},
                    "path": "fixture",
                    "modelProvider": "openai",
                }
            }
        if method == "thread/goal/get":
            return {"goal": None}
        if method == "turn/start":
            self.starts.append(params)
            if self.drop_reply:
                raise TimeoutError
            return {"turn": {"id": "admitted"}}
        raise AssertionError(method)


def test_recovery_never_dispatches_without_guard_and_never_repeats_ambiguous_admission(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    monkeypatch.setattr(quota_recovery, "failed_account_fingerprint", lambda *args: SOURCE)
    monkeypatch.setattr(
        quota_recovery,
        "latest_quota_failure",
        lambda *args, **kwargs: (
            SimpleNamespace(completed_at=int(datetime.now(timezone.utc).timestamp())),
            "verified",
        ),
    )

    def replacement(*args, **kwargs):
        return (
            SimpleNamespace(
                name="alternate",
                account_hash="distinct",
                codex_home=tmp_path,
                model="gpt-6.2-sol",
                reasoning_effort="medium",
                login_fingerprint="b" * 16,
            ),
            "verified",
        )

    monkeypatch.setattr(quota_recovery, "select_recovery_profile", replacement)
    config = default_config()
    config.enabled = config.capacity.enabled = config.capacity.auto_continue_on_exhaustion = True
    row = {
        "id": 1,
        "session_id": THREAD,
        "turn_id": ORIGINAL,
        "route_scope": "root",
        "backend": "gpt",
        "capacity_account_id": SOURCE,
    }
    store = SimpleNamespace(rows_since=lambda *args: [row], latest_route=lambda *args: row)
    client = Client(guard=False, drop_reply=True)

    def once():
        return recovery.reconcile(config, store, client_factory=lambda: nullcontext(client))

    assert once()["state"] == "guard_unavailable"
    assert client.starts == []
    client.guard = True

    def register_during_probe(*args, **kwargs):
        waits.register(THREAD, "external", {"name": "fixture"}, fired_payload="reply")
        return replacement()

    with monkeypatch.context() as change:
        change.setattr(quota_recovery, "select_recovery_profile", register_during_probe)
        assert once()["state"] == "no_candidate"
        assert client.starts == []
        assert not recovery._receipt(ORIGINAL).exists()
    with waits.mutate() as records:
        records.clear()

    assert once() == {"state": "held", "reason": "TimeoutError"}
    assert once()["state"] == "no_candidate"
    assert len(client.starts) == 1
    assert client.starts[0]["turnTrigger"] == recovery.TRIGGER + ORIGINAL
