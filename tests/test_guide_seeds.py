from copy import deepcopy

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.guide_seeds import (
    _campaign_groups, _link_subsets, _stage_nodes, starter_seed, unlock_pair, without_manual_curses,
)
from poe2_engine.progression_skills import _name, _skill_group, _weapon_types


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def test_campaign_inputs_respect_gem_unlocks_and_drop_only_manual_curses(gd):
    stage = dict(level=22, skillGroups=[
        dict(name="Shield Wall", role="main", supports=["Brutality II", "Mana Leech", "Rapid Attacks I"]),
        dict(name="Mace Strike", role="innate"),
        dict(name="Earthshatter", role="combo"),
        dict(name="Vulnerability", role="curse"),
        dict(name="Time of Need", role="spirit"),
    ])
    groups = _campaign_groups(gd, stage, {"Shield", "One Hand Mace"})
    assert [_name(g) for g in groups] == ["Shield Wall", "Earthshatter", "Vulnerability"]
    assert len(groups[0]["gems"]) == 3
    assert groups[0]["gems"][0]["level"] == 7
    rows = [dict(spec=dict(skills=groups, config=dict(conditionEnemyCursed=True, conditionMoving=True)))]
    trial = without_manual_curses(gd, rows)
    assert trial[0]["spec"]["skills"] == groups[:2] and len(rows[0]["spec"]["skills"]) == 3
    assert trial[0]["spec"]["config"] == {"conditionMoving": True}
    with pytest.raises(ValueError):
        _campaign_groups(gd, dict(stage, level=21), {"Shield", "One Hand Mace"})


def test_finish_notable_only_when_it_converges_with_published_route(gd):
    stage = dict(stage=2, level=31, ascPoints=2, nodes=[17058, 22661])
    target = dict(ascNodes=[17058, 34785, 22661, 30233])
    assert _stage_nodes(gd, stage, target, stage) == stage["nodes"]
    assert _stage_nodes(gd, stage, target, dict(nodes=target["ascNodes"])) == [17058, 34785]


def test_unlock_link_trials_include_later_socket_and_exclude_future_lineage(gd):
    supports = [gd.find_gem(n) for n in ("Brutality II", "Concentrated Area", "Mana Leech", "Ahn's Citadel")]
    later = _skill_group(gd.find_gem("Shield Wall"), 31, "Main Skill", supports)
    subsets = _link_subsets(gd, later, 22)
    assert len(subsets) == 3
    assert all(len(s["gems"]) == 3 and s["gems"][0]["level"] == 7 for s in subsets)
    names = [{link["name"] for link in group["gems"][1:]} for group in subsets]
    assert {"Brutality II", "Mana Leech"} in names
    assert all("Ahn's Citadel" not in group for group in names)


def test_early_weapon_family_trial_and_equal_gear_unlock(gd):
    start = dict(spec=dict(classId=8, level=15, items=[], nodes=[],
                          skills=[_skill_group(gd.find_gem("Blade Plunge"), 15, "Main Skill")]),
                 stage=dict(level=15, gearTier="campaign_early"))
    dest = dict(spec=dict(classId=8, level=31, nodes=[], items=[
        dict(slot="Weapon 1", raw="Rarity: NORMAL\nWarpick\nQuality: 0"),
        dict(slot="Weapon 2", raw="Rarity: NORMAL\nEffigial Tower Shield\nQuality: 0")],
        skills=[_skill_group(gd.find_gem("Shield Wall"), 31, "Main Skill"),
                _skill_group(gd.find_gem("Earthshatter"), 31, "Combo (Earthshatter)")]))
    original = deepcopy(start)
    trial = starter_seed(gd, start, dest)
    assert start == original
    assert _weapon_types(gd, trial["spec"]) == {"One Hand Mace", "Shield"}
    pair = unlock_pair(gd, trial, dest)
    assert pair["candidate"]["spec"]["items"] == pair["control"]["spec"]["items"]
    assert pair["candidate"]["spec"]["level"] == 22
    assert _name(pair["candidate"]["spec"]["skills"][1]) == "Earthshatter"
