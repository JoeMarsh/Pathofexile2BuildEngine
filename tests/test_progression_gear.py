from copy import deepcopy
from types import SimpleNamespace

import networkx as nx
import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.progression_gear import (
    _accuracy_trial, _campaign_rare, _equipment, _frontload_strength, _reallocate, _roll, _tree, fit_stage_attributes,
)
from poe2_engine.progression_skills import _name, _skill_group, _weapon_types
from poe2_engine.progression_switch import earlier_switch, unlock_probe


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def test_campaign_affixes_are_real_weighted_level_appropriate_rolls(gd):
    base = next(b for b in gd.bases if b["name"] == "Iron Greaves")
    raw = "\n".join(("Rarity: RARE", "Engine Boots", "Iron Greaves", "Armour: 322", "Quality: 0",
                     "LevelReq: 11", "Implicits: 0", "35% increased Movement Speed", "+159 to maximum Life",
                     "+110 to maximum Life", "+45% to Fire Resistance", "+37% to Cold Resistance"))
    fit = _campaign_rare(raw, base, 15, 3)
    assert "Armour:" not in fit and "LevelReq:" not in fit
    assert fit.count("maximum Life") == 1
    assert "10% increased Movement Speed" in fit
    assert len(fit.split("Implicits: 0\n")[1].splitlines()) == 3
    assert "159" not in fit and "+45%" not in fit
    # The first mana leech tier has zero spawn weight in Preview.
    assert _roll("Leech 4% of Physical Attack Damage as Mana", {"ring"}, 15) is None
    assert _roll("Leech 5% of Physical Attack Damage as Mana", {"ring"}, 20) is None
    for level in (21, 22, 31):
        mana = "Leech 5% of Physical Attack Damage as Mana"
        assert _roll(mana, {"ring"}, level) == ("Suffix", "ManaLeechPermyriad", mana)
    shield = next(b for b in gd.bases if b["name"] == "Effigial Tower Shield")
    tags = set(shield["tags"])
    assert shield["reqLevel"] == 21
    for level, target in ((22, "+70 to Armour"), (31, "+91 to Armour")):
        assert _roll(target, tags, level)[2] == target
        assert _roll("37% increased Armour", tags, level)[2] == "37% increased Armour"
    assert _roll("+91 to Armour", tags, 22)[2] != "+91 to Armour"


def test_normal_body_restriction_follows_the_allocated_stat_and_preserves_runes(gd):
    node = next(n for n, data in gd.nodes.items()
                if "Can only use a Normal Body Armour" in data.get("stats", ()))
    raw = ("Rarity: RARE\nEngine Chest\nIron Cuirass\nQuality: 10\nSockets: S\nRune: Iron Rune\n"
           "Implicits: 0\n+42 to maximum Life")
    spec = dict(level=31, nodes=[], items=[dict(slot="Body Armour", raw=raw)])
    _equipment(gd, spec, {})
    assert spec["items"][0]["raw"] == raw
    spec["nodes"].append(node)
    _equipment(gd, spec, {})
    converted = spec["items"][0]["raw"]
    assert converted.startswith("Rarity: NORMAL\nIron Cuirass\n")
    assert "Quality: 10" in converted and "Rune: Iron Rune" in converted
    assert "maximum Life" not in converted


def test_unsupported_block_branch_is_deferred_to_the_real_shield_pivot():
    data = SimpleNamespace(
        classes={1: SimpleNamespace(start_node_id=0)},
        nodes={1: dict(name="Armour"), 2: dict(name="Shield Block"), 3: dict(name="Further Armour"),
               4: dict(name="Energy Shield"), 5: dict(name="Strength"), 6: dict(ascendancyName="Trial")},
        main_graph=nx.Graph([(0, 1), (1, 2), (2, 3), (1, 4), (4, 5)]),
    )
    bases = {"Maul": {"tags": ["two_hand_weapon"]}, "Shield": {"type": "Shield"}}
    spec = dict(classId=1, nodes=[1, 2, 3, 6], items=[dict(slot="Weapon 1", raw="Rarity: NORMAL\nMaul\nQuality: 0")])
    after = deepcopy(spec)
    assert _tree(data, spec, {"futureNodes": [5, 4]}, bases) == [2, 3]
    assert spec["nodes"] == [1, 4, 5, 6]
    after["items"].append(dict(slot="Weapon 2", raw="Rarity: NORMAL\nShield\nQuality: 0"))
    assert _tree(data, after, {}, bases) == []
    assert after["nodes"] == [1, 2, 3, 6]


def test_reallocate_uses_new_points_before_changing_a_paid_choice():
    choices = {"a": 1, "b": 2, "c": 2}
    assert _reallocate(choices, {"a": 1, "b": 2}, {1: 20, 2: 5, 3: -5}) == dict(a=1, b=2, c=3)
    assert _reallocate(choices, choices, {1: 5, 2: 4, 3: -7}) == dict(a=3, b=2, c=2)
    assert choices == dict(a=1, b=2, c=2)


def test_strength_frontload_does_not_spend_prior_allocations():
    final = dict(a=2, b=2, c=3, d=1, e=1)
    early = _frontload_strength(dict(a=2, b=2, c=3), {}, final)
    assert early == dict(a=1, b=1, c=3)
    assert _frontload_strength(dict(early, d=1, e=1), early, final) == dict(early, d=2, e=2)


def test_fit_rechecks_active_requirements_without_forcing_final_respecs():
    gd = SimpleNamespace(nodes={i: dict(isAttribute=True) for i in [1, 2]},
                         classes={1: SimpleNamespace(start_node_id=0)}, main_graph=nx.path_graph(3))
    spec = dict(level=90, classId=1, nodes=[1, 2], attributeChoices={"1": 2, "2": 1}, items=[])
    previous = {"spec": dict(nodes=[1], attributeChoices={"1": 1})}
    stage = dict(gearTier="endgame")

    def evaluate(s):
        axes = list(s["attributeChoices"].values())
        stats = SimpleNamespace(str_val=5*axes.count(1), dex_val=5*axes.count(2), int_val=5*axes.count(3),
                                req_str=5, req_dex=0, req_int=5, spirit_unreserved=0,
                                disabled_item_slots=[], hit_chance=98)
        return SimpleNamespace(ok=True, stats=stats)

    result = fit_stage_attributes(SimpleNamespace(evaluate_spec=evaluate), gd, spec, stage, previous=previous)
    assert result["evidence"]["valid"]
    assert result["spec"]["attributeChoices"] == {"1": 1, "2": 3}
    assert result["stage"]["attributeRespecs"] == result["stage"]["respecs"] == 0
    assert spec["attributeChoices"] == {"1": 2, "2": 1}
    assert stage == {"gearTier": "endgame"}

    previous["spec"].update(nodes=[1, 2, 9], attributeChoices={"1": 1, "2": 1})
    result = fit_stage_attributes(SimpleNamespace(evaluate_spec=evaluate), gd, spec, stage, previous=previous)
    assert result["stage"]["treeRespecs"] == result["stage"]["attributeRespecs"] == 1
    assert result["stage"]["respecs"] == 2


def test_accuracy_roll_respects_open_prefixes(gd):
    ring = next(b for b in gd.bases if b["name"] == "Prismatic Ring")
    bases = {ring["name"]: ring}
    raw = ("Rarity: RARE\nEngine Ring\nPrismatic Ring\nImplicits: 0\n"
           "+95 to maximum Life\nAdds 6 to 10 Physical Damage to Attacks\n+33% to Cold Resistance")
    spec = dict(level=88, items=[dict(slot="Ring 1", raw=raw)])
    candidate = _accuracy_trial(spec, bases)
    assert "Accuracy Rating" in candidate["items"][0]["raw"]
    assert _accuracy_trial(candidate, bases) is None
    spec["items"][0]["raw"] += "\nAdds 9 to 14 Fire Damage to Attacks"
    assert _accuracy_trial(spec, bases) is None


def test_earlier_switch_respects_unlock_links_and_existing_gear(gd):
    current = dict(
        spec=dict(level=15, classId=6, items=[
            dict(slot="Weapon 1", raw="Rarity: NORMAL\nCultist Greathammer\nQuality: 0"),
            dict(slot="Boots", raw="Rarity: NORMAL\nIron Greaves\nQuality: 0")],
            skills=[_skill_group(gd.find_gem("Perfect Strike"), 15, "Main Skill")]),
        stage=dict(gearTier="campaign_early"),
    )
    links = [gd.find_gem(n) for n in ("Brutality II", "Mana Leech", "Rapid Attacks I")]
    destination = dict(spec=dict(
        items=[dict(slot="Weapon 1", raw="Rarity: NORMAL\nWarpick\nQuality: 0"),
               dict(slot="Weapon 2", raw="Rarity: NORMAL\nEffigial Tower Shield\nQuality: 0")],
        skills=[_skill_group(gd.find_gem("Shield Wall"), 45, "Main Skill", links),
                _skill_group(gd.find_gem("Earthquake"), 45, "Combo (Earthquake)")],
    ))
    assert earlier_switch(gd, current, destination) is None
    current["spec"]["level"] = 22
    before = deepcopy(current)
    trial = earlier_switch(gd, current, destination)
    assert current == before
    assert _weapon_types(gd, trial["spec"]) == _weapon_types(gd, destination["spec"])
    assert trial["spec"]["items"][-1] == current["spec"]["items"][-1]
    assert [_name(g) for g in trial["spec"]["skills"]] == ["Shield Wall", "Earthquake"]
    assert [g["gems"][0]["level"] for g in trial["spec"]["skills"]] == [7, 7]
    assert len(trial["stage"]["supports"]) == 2
    assert earlier_switch(gd, trial, destination) is None
    solo = earlier_switch(gd, current, destination, one_button=True)
    assert len(solo["spec"]["skills"]) == 1

    tree = nx.bfs_tree(gd.main_graph, gd.classes[6].start_node_id)
    current["spec"].update(nodes=list(tree)[1:61], level=31, items=[])
    current["spec"]["skills"][0]["gems"][0]["level"] = 9
    before = deepcopy(current)
    probe = unlock_probe(gd, current, destination)
    assert current == before
    for seed in probe.values():
        spec = seed["spec"]
        assert spec["level"] == spec["config"]["enemyLevel"] == 22
        assert spec["skills"][0]["gems"][0]["level"] == 7
        assert len(spec["nodes"]) == 25
        assert seed["stage"]["ascPoints"] == 0
        assert spec["config"]["resistancePenalty"] == -10
        assert not spec["config"]["questAct 2Spires of DesharSisters of Garukhan Shrine"]
    assert _weapon_types(gd, probe["candidate"]["spec"]) == {"One Hand Mace", "Shield"}
    assert _name(probe["control"]["spec"]["skills"][0]) == "Perfect Strike"
    assert probe["control"]["spec"]["nodes"] == probe["candidate"]["spec"]["nodes"]
    assert not unlock_probe(gd, probe["candidate"], destination)
