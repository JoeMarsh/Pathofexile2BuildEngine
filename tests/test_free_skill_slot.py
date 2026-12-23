"""A build whose nine skill slots are full cannot add a tenth skill for packs."""
from types import SimpleNamespace

import pytest

from poe2_engine import optimizer, trainer
from poe2_engine.pob_runtime import BuildStats, EvaluationResult
from poe2_engine.rotation_optimizer import optimize_clear_rotation
from test_imported_fights import gd  # noqa: F401 (fixture)

RING = [dict(slot="Ring 1", raw="Rarity: RARE\nTest\nUnset Ring")]


@pytest.mark.parametrize("groups, items, label, free", [
    (8, [], "", True), (9, [], "", False), (9, RING, "", True), (10, RING, "", False), (9, [], "Ascendancy (Elemental Storm)", True)])
def test_the_clear_search_only_adds_a_skill_to_a_free_slot(gd, monkeypatch, groups, items, label, free):  # noqa: F811
    asked = set()

    def evaluate(spec):
        asked.add(spec["skills"][0]["gems"][0]["name"])
        return EvaluationResult(True, 95, "", "", "", 0, 0, BuildStats.from_dict(dict(effectiveDPS=1e6, speed=1)))
    monkeypatch.setattr(optimizer, "_build_spec_dict", lambda *a, **k: dict(
        skills=[dict(gems=[dict(name=a[3].name)])], config=a[11]))
    monkeypatch.setattr(trainer, "sync_main_skill_stat_set", lambda *a, **k: None)
    tier = SimpleNamespace(character_level=95, support_slots=4, is_ssf=False, max_divines=500., gem_level=20, gem_quality=20)
    tree = SimpleNamespace(main_nodes=[1], weapon_set1_nodes=[], weapon_set2_nodes=[], ascendancy_nodes=[],
                           attribute_choices={}, ws2_evaluation=None, evaluation=SimpleNamespace(group_witnesses=[]))
    skills = [dict(gems=[dict(name="Snap")])] + [dict(gems=[dict(name=f"Aura {n}")], label="") for n in range(groups - 1)]
    skills[-1]["label"] = label
    options = []
    optimize_clear_rotation(
        SimpleNamespace(evaluate_spec=evaluate, score_supports=lambda **_: {}), gd, None, None, tier, gd.find_gem("Snap"), [], [],
        SimpleNamespace(offense_profile=""), tree, dict(enemyIsBoss="Pinnacle", enemyLevel=82),
        verified_spec=dict(skills=skills, items=items, mainSocketGroup=1), options=options)
    assert "Snap" in asked and (len(asked) > 1) is free
