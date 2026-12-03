import io
import json
from contextlib import nullcontext
from hashlib import sha256

import pytest

from agentroute import hook, model_upgrade, waits
from agentroute.audit import AuditStore
from agentroute.config import default_config
from agentroute.models import RouteContext, Tier
from agentroute.router import Router

THREAD = "01a2177d-9954-7a90-a6d6-d081a998a3d1"
PARENT = "01a23dcb-7644-7492-a5f4-5ca591439aa6"
CHILD = "01a23dcc-4046-73d3-87b9-5fc997c82530"
REQUEST = "MODEL_REQUEST: SMART\nMODEL_REQUEST_REASON: Coordinate the verified deployment."


@pytest.fixture
def routing(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path))
    config = default_config()
    config.enabled = True
    config.capacity.enabled = False
    config.routing.agent_requests.auto_approve = True
    config.routing.classifier.enabled = False
    config.routing.mode = "heuristic"
    monkeypatch.setattr(hook, "load_config", lambda: config)
    store = AuditStore(tmp_path / "audit.db")
    transcript = tmp_path / "rollout.jsonl"
    transcript.write_text("\n".join(map(json.dumps, [
        {"type": "session_meta", "payload": {"id": THREAD}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
         "phase": "final_answer", "content": [{"type": "output_text",
         "text": "Long answer. " * 1000 + "\n" + REQUEST}]}},
    ])) + "\n")
    decision = Router(config).route(RouteContext(
        session_id=THREAD, turn_id=PARENT, current_tier=Tier.NORMAL,
        latest_prompt="@normal resume the task", manual_override="normal",
    ))
    store.record(decision, Tier.NORMAL, application_state="pending")
    target = {"model": decision.model, "provider": decision.model_provider,
              "reasoning_effort": decision.reasoning_effort}
    payload = {
        "session_id": THREAD, "turn_id": PARENT, "transcript_path": str(transcript),
        "model": decision.model, "hook_event_name": "Stop", "last_assistant_message": REQUEST,
        "stop_hook_active": False, "agentroute_application": {
            "status": "applied", "actual": target, "requested": target,
        },
    }
    hook.codex_stop(io.StringIO(json.dumps(payload)), io.StringIO(), store=store)
    assert (model_upgrade.intent_dir() / f"{PARENT}.json").is_file()
    return config, store, payload


class Owner:
    def __init__(self, *, status="idle", guard=True, lose_reply=False, goal=None):
        self.status = status
        self.guard = guard
        self.lose_reply = lose_reply
        self.goal = goal
        self.starts = []

    def request(self, method, params):
        if method == "experimentalFeature/list":
            return {"data": [{"name": model_upgrade.FEATURE, "enabled": self.guard}]}
        if method == "thread/loaded/list":
            return {"data": [THREAD]}
        if method == "thread/read":
            return {"thread": {"status": {"type": self.status}}}
        if method == "thread/goal/get":
            return {"goal": self.goal}
        if method == "turn/start":
            self.starts.append(params)
            if self.lose_reply:
                raise TimeoutError("reply lost")
            return {"turn": {"id": CHILD}}
        raise AssertionError(method)


def test_ordinary_model_upgrade_admits_once_and_routes_without_confirmation(routing):
    config, store, stop = routing
    owner = Owner(goal={"status": "complete"})
    result = model_upgrade.reconcile(config, store, client_factory=lambda: nullcontext(owner))
    assert result["state"] == "admitted"
    [start] = owner.starts
    assert start["parentTurnId"] == PARENT
    assert start["turnTrigger"] == model_upgrade.TRIGGER + PARENT
    prompt = start["input"][0]["text"]
    payload = {**stop, "turn_id": CHILD, "prompt": prompt}
    first, duplicate = io.StringIO(), io.StringIO()
    hook.codex_user_prompt_submit(
        io.StringIO(json.dumps(payload)), first, config=config, store=store
    )
    output = json.loads(first.getvalue())["hookSpecificOutput"]
    assert output["model"] == "gpt-6.2-sol" and output["requireAppliedRoute"]
    assert prompt[output["stripPromptPrefixBytes"]:] == model_upgrade.CONTINUATION
    assert "approve model upgrade" not in output["additionalContext"]
    assert store.latest_route(THREAD)["classification_source"] == "agent_request"
    assert store.latest_route(THREAD)["agent_request_reason_hash"] == sha256(
        b"Coordinate the verified deployment."
    ).hexdigest()
    hook.codex_user_prompt_submit(
        io.StringIO(json.dumps(payload)), duplicate, config=config, store=store
    )
    assert json.loads(duplicate.getvalue())["continue"] is False
    hook.codex_stop(io.StringIO(json.dumps(stop)), io.StringIO(), store=store)
    assert model_upgrade.reconcile(
        config, store, client_factory=lambda: nullcontext(owner)
    )["state"] == "no_candidate"


@pytest.mark.parametrize("mode", [
    "busy", "guard", "waiting", "unresolved_wake", "paused", "lost_reply", "superseded",
])
def test_automatic_upgrade_does_not_steer_or_replay(routing, mode):
    config, store, _ = routing
    owner = Owner(status="active" if mode == "busy" else "idle", guard=mode != "guard",
                  lose_reply=mode == "lost_reply",
                  goal={"status": "paused"} if mode == "paused" else None)
    if mode in {"waiting", "unresolved_wake"}:
        wait = waits.register(THREAD, "timer", {}, timeout=180)
        if mode == "unresolved_wake":
            waits.update(wait["id"], lambda current: current.update(state="delivered"))
    elif mode == "superseded":
        store.record(Router(config).route(RouteContext(
            session_id=THREAD, turn_id=CHILD, current_tier=Tier.NORMAL,
            latest_prompt="Start an unrelated new task",
        )), Tier.NORMAL)
    for _ in range(2):
        model_upgrade.reconcile(config, store, client_factory=lambda: nullcontext(owner))
    assert len(owner.starts) == int(mode == "lost_reply")



def test_automatic_gpt_max_request_keeps_the_compatibility_guard(routing):
    config, store, _ = routing
    config.routing.agent_requests.max_tier = "max"
    assert not model_upgrade.eligible(config, store, THREAD, Tier.MAX, store.latest_route(THREAD))



@pytest.mark.parametrize("mode", ["eligible", "disabled", "stale", "ceiling", "limit"])
def test_goal_upgrade_requires_the_immediately_preceding_stop_receipt(routing, mode):
    config, store, stop = routing
    objective = "Implement the current objective"
    store.remember_goal_route(
        THREAD, "root", None, "goal-1", sha256(objective.encode()).hexdigest()
    )
    if mode == "disabled":
        config.routing.agent_requests.auto_approve = False
    elif mode == "ceiling":
        config.routing.agent_requests.max_tier = "normal"
    elif mode == "stale":
        newer = Router(config).route(RouteContext(
            session_id=THREAD, turn_id=CHILD, current_tier=Tier.NORMAL,
            latest_prompt="continue",
        ))
        store.record(newer, Tier.NORMAL)
        store.record_completion(THREAD, CHILD, newer.model, None)
    elif mode == "limit":
        config.routing.agent_requests.max_per_session = 1
        # A lower-tier, previously accepted request uses up the configured budget.
        with store.connection() as conn:
            conn.execute("UPDATE routing_decisions SET classification_source='agent_request' "
                         "WHERE turn_id=?", (PARENT,))
    payload = {**stop, "turn_id": "latest-goal-turn", "goal_id": "goal-1", "prompt": objective}
    output = io.StringIO()
    hook.codex_user_prompt_submit(
        io.StringIO(json.dumps(payload)), output, config=config, store=store
    )
    row = store.latest_route(THREAD)
    assert row["agent_requested_tier"] == ("smart" if mode == "eligible" else None)
