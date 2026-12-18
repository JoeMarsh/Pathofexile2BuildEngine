"""Calculated Traps turns off proximity triggering, even when PoB still reports DPS."""

import pytest

from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import GearPlan
from poe2_engine.optimizer import optimize_support_gems
from poe2_engine.pob_runtime import EvaluationResult
from poe2_engine.verifier import verify_build_spec


@pytest.fixture(scope="module")
def data():
    return load_game_data()


class TrapWorker:
    """Make Calculated Traps the only support with a positive DPS delta."""

    def evaluate_spec(self, spec):
        return EvaluationResult.from_raw({"ok": True, "stats": {"effectiveDPS": 100}})

    def witness_groups(self):
        return []

    def score_supports(self, **kwargs):
        return {}

    def evaluate_skills_fast(self, skills, main_index, config):
        gems = skills[main_index - 1]["gems"]
        supported = any(g.get("name") == "Calculated Traps" for g in gems)
        return EvaluationResult.from_raw({"ok": True, "stats": {"effectiveDPS": 150 if supported else 100}})


@pytest.mark.parametrize("groups,one_button,allowed", [
    ([], False, False),
    ([{"gems": [{"name": "Dart Traps"}]}], False, False),
    ([{"gems": [{"name": "Fire Trap", "enabled": False}]}], False, False),
    ([{"enabled": False, "gems": [{"name": "Fire Trap"}]}], False, False),
    ([{"label": "Set-2 Clear", "gems": [{"name": "Fire Trap"}]}], False, False),
    ([{"gems": [{"name": "Fire Trap"}]}], True, False),
    ([{"gems": [{"name": "Fire Trap"}]}], False, True),
])
def test_calculated_traps_needs_a_usable_detonator(data, groups, one_button, allowed):
    main = data.find_gem("Shrapnel Trap")
    cls = data.find_class("Ranger")
    supports, _ = optimize_support_gems(
        TrapWorker(), data, cls, data.find_ascendancy(cls, "Deadeye"), 95, main, [],
        GearPlan([], 0, "Trap", "life_evasion"), [], {}, BUDGET_TIERS["endgame"],
        max_supports=1, preferred_supports={"Calculated Traps"}, utility_groups=groups, one_button=one_button,
    )
    assert [s.name for s in supports] == (["Calculated Traps"] if allowed else [])

    link = {"name": "Calculated Traps"}
    spec = {"skills": [{"gems": [{"name": main.name}, link]}, *groups], "one_button": one_button}
    report = verify_build_spec(TrapWorker(), data, spec, main)
    assert ("calculated_traps_without_detonator" in report.hard_violations) == (not allowed)
    link["enabled"] = False
    assert "calculated_traps_without_detonator" not in verify_build_spec(
        TrapWorker(), data, spec, main
    ).hard_violations
