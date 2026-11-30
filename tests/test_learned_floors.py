from agentroute.learned_floors import learned_floors
from agentroute.models import Tier


def row(task_type, selected, override=None, manual=False):
    return {
        "classifier_task_type": task_type,
        "selected_tier": selected,
        "next_manual_override_tier": override,
        "manual_override": manual,
    }


def derive(rows, **kwargs):
    settings = {"min_samples": 4, "min_bump_rate": 0.25, "max_tier": Tier.SMART}
    return learned_floors(rows, **{**settings, **kwargs})


def test_task_type_corrected_often_enough_gets_a_higher_floor():
    rows = [row("debugging", "normal", "smart")] * 2 + [row("debugging", "normal")] * 3
    assert derive(rows) == {"debugging": Tier.SMART}


def test_too_few_samples_or_too_rare_corrections_learn_nothing():
    assert derive([row("debugging", "normal", "smart")] * 3) == {}
    rows = [row("debugging", "normal", "smart")] + [row("debugging", "normal")] * 9
    assert derive(rows) == {}


def test_manual_rows_and_weaker_overrides_are_not_corrections():
    weaker = [row("debugging", "smart", "normal")] * 5
    manual = [row("debugging", "normal", "smart", True)] * 5
    rows = weaker + manual
    assert derive(rows) == {}


def test_floor_never_exceeds_the_configured_ceiling():
    rows = [row("security", "smart", "max")] * 5
    assert derive(rows, max_tier=Tier.SMART) == {}


def test_hook_helper_is_off_by_default_and_never_breaks_routing():
    from agentroute.config import default_config
    from agentroute.hook import _learned_task_floors

    class Store:
        def rows_since(self, since=None):
            return [row("debugging", "normal", "smart")] * 30

    class Broken:
        def rows_since(self, since=None):
            raise OSError("locked")

    config = default_config()
    assert _learned_task_floors(config, Store()) == {}
    config.routing.learned_floors.enabled = True
    assert _learned_task_floors(config, Store()) == {"debugging": "smart"}
    assert _learned_task_floors(config, Broken()) == {}
