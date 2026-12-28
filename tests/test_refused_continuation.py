"""The native client kept the previous model and never sent a Stop for the refusal."""
import io
import json

import pytest

from agentroute.audit import AuditStore
from agentroute.config import ModelTarget, default_config
from agentroute.hook import codex_user_prompt_submit

SESSION = "sample"
PROVIDER = "agentroute-azure"
SOL = "gpt-6.2-sol"
LUNA = "gpt-6-luna"


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    config = default_config()
    config.enabled = True
    config.routing.mode = "heuristic"
    config.routing.classifier.enabled = False
    config.routing.keep_explicit_tier = True
    backend = config.backends["azure"]
    backend.enabled = True
    backend.base_url = "https://example.invalid/v1"
    backend.tiers["smart"] = ModelTarget(model=SOL, reasoning_effort="high")
    backend.tiers["fast"] = ModelTarget(model=LUNA, reasoning_effort="xhigh")
    store = AuditStore(tmp_path / "audit.db")
    path = tmp_path / "rollout.jsonl"
    path.write_text(json.dumps({"type": "session_meta", "payload": {"id": SESSION}}) + "\n")

    def invoke(turn, prompt, current=SOL):
        source = io.StringIO(json.dumps({
            "session_id": SESSION, "turn_id": turn, "prompt": prompt,
            "model": current, "model_provider": PROVIDER, "transcript_path": str(path),
        }))
        sink = io.StringIO()
        codex_user_prompt_submit(source, sink, config=config, store=store)
        return json.loads(sink.getvalue())

    assert invoke("first", "@azure @smart @high sample")["continue"]
    applied = {"model": SOL, "provider": PROVIDER, "reasoning_effort": "high"}
    store.record_completion(SESSION, "first", SOL, actual_backend="azure",
                            application_receipt={"status": "applied", "requested": applied,
                                                 "actual": applied})
    switch = invoke("second", "@azure @luna @low sample")["hookSpecificOutput"]
    assert switch["model"] == LUNA and switch["requireAppliedRoute"]
    return invoke, store, path


def refusal(path, *, thread=SESSION, turn="second", source="agentroute-route-", complete=True):
    item = {"type": "AgentMessage", "phase": "commentary", "id": source + turn, "content": [{
        "type": "Text",
        "text": f"◆ MODEL ROUTE NOT APPLIED · requested {PROVIDER}/{LUNA} · "
                "current turn settings kept · the destination changes the admitted "
                "node REPL review requirement",
    }]}
    with path.open("a") as stream:
        for payload in [
            {"type": "item_completed", "thread_id": thread, "turn_id": turn, "item": item},
            *([{"type": "task_complete", "turn_id": turn, "last_agent_message": None}]
              if complete else []),
        ]:
            print(json.dumps({"type": "event_msg", "payload": payload}), file=stream)


def test_continue_after_native_refusal_uses_applied_choice(session):
    invoke, store, path = session
    refusal(path)
    result = invoke("third", "continue")["hookSpecificOutput"]
    assert result["model"] == SOL and result["reasoningEffort"] == "high"
    assert store.latest_route(SESSION)["selected_tier"] == "smart"
    assert store.history(SESSION)[1]["model"] == LUNA


@pytest.mark.parametrize("case", [
    {"turn": "other"}, {"thread": "other"}, {"source": "ordinary-"}, {"complete": False},
])
def test_unverified_notice_does_not_override_selection(session, case):
    invoke, _, path = session
    refusal(path, **case)
    assert invoke("third", "continue")["hookSpecificOutput"]["model"] == LUNA


def test_new_explicit_request_wins(session):
    invoke, _, path = session
    refusal(path)
    assert invoke("third", "@azure @luna retry")["hookSpecificOutput"]["model"] == LUNA


def test_auto_releases_previous_choice(session):
    invoke, store, path = session
    refusal(path)
    invoke("third", "@auto new sample")
    assert store.route_preference(SESSION) is None


def test_never_restore_a_different_native_model(session):
    invoke, _, path = session
    refusal(path)
    result = invoke("third", "continue", current="gpt-6.1-terra")
    assert result["hookSpecificOutput"]["model"] != SOL


def test_no_confirmed_predecessor(session):
    invoke, store, path = session
    refusal(path)
    with store.connection() as db:
        db.execute("UPDATE routing_decisions SET sticky_backend=NULL WHERE turn_id='first'")
    assert invoke("third", "continue")["hookSpecificOutput"]["model"] == LUNA
