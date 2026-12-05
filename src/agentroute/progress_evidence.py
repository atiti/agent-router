"""Persist the evidence observed for each packet claim, independently of check-ins."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path

from .shared_server import state_dir
from .supervisor_inbox import atomic_write

_OBJECT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def timestamp(value: str | None) -> float | None:
    try:
        parsed = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def blocker_identity(wait: dict) -> tuple:
    """Use the source event reference as the identity of a blocked dependency."""
    return (wait.get("state"), wait.get("owner"), wait.get("event_ref"), wait.get("question_ref"))


def _git(path: str, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", path, *args], capture_output=True, text=True, timeout=2, check=False,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0",
                 "GIT_NO_LAZY_FETCH": "1"},
        )
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return None


def _heads(item: dict) -> dict[str, str]:
    heads = {}
    for repo in item.get("repositories") or []:
        path = repo.get("path")
        if not isinstance(path, str) or not Path(path).is_absolute():
            continue
        root = _git(path, "rev-parse", "--show-toplevel")
        if root is None or os.path.realpath(path) != os.path.realpath(root):
            continue
        head = _git(path, "rev-parse", "--verify", "HEAD^{commit}")
        if head and _OBJECT_ID.fullmatch(head):
            heads[path] = head
    return heads


def _receipts(item: dict, heads: dict[str, str]) -> set[str]:
    from . import waits

    owner = (item.get("assignment") or {}).get("session")
    refs = {ref for criterion in item.get("criteria") or []
            for ref in criterion.get("evidence") or [] if isinstance(ref, str)}
    refs.update(ref for operation in (item.get("operations") or {}).values()
                if operation.get("state") == "verified"
                for ref in operation.get("evidence") or [] if isinstance(ref, str))
    receipts = set()
    for ref in refs:
        match = re.fullmatch(r"(?:agentroute:wait/)?(w-[0-9a-f]{8})", ref)
        if not match:
            continue
        record = waits.lookup(match[1]) or {}
        outcome = record.get("outcome") or {}
        spec = record.get("spec") or {}
        head = outcome.get("verified_head")
        if (record.get("kind") == "run" and record.get("thread_id") == owner
                and outcome.get("reason") == "condition" and head in heads.values()):
            receipts.add(json.dumps([spec.get("repo"), spec.get("run_id"), head]))
    return receipts


def observe(key: tuple[str, str, str], item: dict, now: float, *, persist: bool = True) -> dict:
    """Return the deadline anchor and generation for this claim's observed evidence."""
    identity = hashlib.sha256(json.dumps(key).encode()).hexdigest()
    directory = state_dir() / "maintenance" / "progress"
    path = directory / f"{identity}.json"
    if not persist:
        return _observe(path, item, now, persist=False)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with os.fdopen(os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _observe(path, item, now, persist=True)


def _observe(path: Path, item: dict, now: float, *, persist: bool) -> dict:
    assignment = item.get("assignment") or {}
    claim = [assignment.get("session"), assignment.get("at")]
    try:
        previous = json.loads(path.read_text())
    except (OSError, ValueError):
        previous = {}
    if not isinstance(previous, dict):
        previous = {}
    if item.get("revision", 0) < previous.get("revision", 0):
        return previous
    heads = _heads(item) if claim[0] else {}
    receipts = _receipts(item, heads)
    if previous.get("claim") != claim:
        base = timestamp(assignment.get("at"))
        state = {"claim": claim, "since": min(base, now) if base is not None else now,
                 "generation": hashlib.sha256(json.dumps(claim).encode()).hexdigest(),
                 "heads": heads, "receipts": sorted(receipts), "last_evidence": None}
    else:
        state = dict(previous)
        old_heads = dict(previous.get("heads", {}))
        known_receipts = set(previous.get("receipts", []))
        advanced = []
        for repo, head in heads.items():
            ancestor = old_heads.get(repo)
            if ancestor is None:
                old_heads[repo] = head
            elif ancestor != head and _OBJECT_ID.fullmatch(ancestor) and (
                _git(repo, "merge-base", "--is-ancestor", ancestor, head) is not None
            ):
                changed = _git(repo, "diff-tree", "--no-commit-id", "--name-only",
                               "-r", ancestor, head, "--")
                if changed is not None:
                    old_heads[repo] = head
                if changed:
                    advanced.append(f"Git commit {head}")
        if receipts - known_receipts:
            advanced.append("Passing CI for the observed Git revision")
        if advanced:
            generation = json.dumps([previous["generation"], old_heads, sorted(receipts)])
            state.update(since=now, generation=hashlib.sha256(generation.encode()).hexdigest(),
                         last_evidence=", ".join(advanced))
        state.update(heads=old_heads, receipts=sorted(receipts | known_receipts))
    state["revision"] = item.get("revision", 0)
    if persist and state != previous:
        atomic_write(path, state)
    return state
