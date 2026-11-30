"""Derive per-task-type tier floors from a user's own manual tier corrections.

A "manual bump" is an automatic decision whose next turn was manually set to a
stronger tier. When one task type is bumped often enough, the router starts that
task type one tier higher. Everything is computed from the local audit store and
stays local; nothing here is specific to any user or project.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

from .classifier import normalize_task_type
from .models import Tier


def learned_floors(
    rows: Iterable[Mapping[str, Any]],
    *,
    min_samples: int,
    min_bump_rate: float,
    max_tier: Tier,
) -> dict[str, Tier]:
    """Return {task_type: floor} for task types that users keep correcting upward."""
    samples: Counter[str] = Counter()
    bumped_from: dict[str, Counter[Tier]] = {}
    for row in rows:
        if row["manual_override"] or not row["classifier_task_type"]:
            continue
        task_type = normalize_task_type(str(row["classifier_task_type"])).value
        try:
            selected = Tier.parse(str(row["selected_tier"]))
        except ValueError:
            continue
        samples[task_type] += 1
        override = row["next_manual_override_tier"]
        if not override:
            continue
        try:
            if Tier.parse(str(override)) > selected:
                bumped_from.setdefault(task_type, Counter())[selected] += 1
        except ValueError:
            continue
    floors: dict[str, Tier] = {}
    for task_type, tiers in bumped_from.items():
        total = samples[task_type]
        if total < min_samples or sum(tiers.values()) / total < min_bump_rate:
            continue
        most_corrected = max(tiers.items(), key=lambda item: (item[1], int(item[0])))[0]
        floor = Tier(min(int(most_corrected) + 1, int(max_tier)))
        if floor > most_corrected:
            floors[task_type] = floor
    return floors
