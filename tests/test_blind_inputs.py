"""Exercise the blind boundary without any character-specific fixture files."""

import json
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from poe2_engine.pob_optimizer import _xml_skills_to_payload


@pytest.fixture(autouse=True)
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))


def test_per_seed_caps_are_verified_in_order(tmp_path):
    from discovery_campaign import validate_plan
    from discovery_search import load_ceilings

    path = tmp_path / "caps.json"
    path.write_text("[623.5, 28.125]")
    args = SimpleNamespace(ascendancy="A", skill="S", seed=140, count=2,
                           mode="softcore", budget=None, ceilings=path)
    caps = load_ceilings(path, 140, 2, None)
    assert caps == {140: 623.5, 141: 28.125}
    tasks = {str(seed): dict(seed=seed, ascendancy_name="A", main_skill="S", playstyle="softcore",
                             max_divines_override=cap, tree_iterations=12, audit_map_runs=6, economy={},
                             discovery_trace=True, dependency_search=True, budget_name="endgame")
             for seed, cap in caps.items()}
    plan = dict(selected=[140, 141], tasks=tasks)
    market = SimpleNamespace(to_dict=lambda: {})
    validate_plan(args, plan, market)
    tasks["141"]["max_divines_override"] = caps[140]
    with pytest.raises(ValueError, match="budget"):
        validate_plan(args, plan, market)


@pytest.mark.parametrize("caps", [[True], [False], [0], [-4], [float("inf")], ["10"],
                                  [{"target": "player"}], {"1": 10}, [], [1, 2]])
def test_blind_budget_schedule_only_accepts_one_positive_number_per_seed(tmp_path, caps):
    from discovery_search import load_ceilings

    path = tmp_path / "caps.json"
    path.write_text(json.dumps(caps))
    with pytest.raises(ValueError):
        load_ceilings(path, 1, 1, None)


def test_captured_identity_and_action_survive_a_dynamic_label():
    from discovery_import import captured_minions

    gd = SimpleNamespace(gems_by_id={"gem": SimpleNamespace(name="Summon Spectre")})
    doc = ET.fromstring("""
    <Root><Skills activeSkillSet="1"><SkillSet id="1"><Skill>
      <Gem gemId="gem" nameSpec="Spectre: Example" skillId="SummonSpectrePlayer"
           skillMinion="MonsterA" skillMinionSkill="2">
        <MinionSkillIndexLookup grantedEffect="SummonSpectrePlayer">
          <MinionSkillIndexMap skillIndex="1" statSetIndex="3"/>
          <MinionSkillIndexMap skillIndex="2" statSetIndex="1"/>
        </MinionSkillIndexLookup>
      </Gem>
    </Skill></SkillSet></Skills></Root>""")
    gem = _xml_skills_to_payload(doc.findall(".//Skill"), gd)[0]["gems"][0]
    assert gem["name"] == "Summon Spectre"
    assert gem["skillMinion"] == "MonsterA"
    assert gem["skillMinionSkill"] == 2 and gem["skillMinionSkillStatSet"] == 1
    original = captured_minions(doc)
    doc.find(".//Gem").set("skillMinion", "MonsterB")
    assert captured_minions(doc) != original
    del doc.find(".//Gem").attrib["skillMinion"]
    assert (("gem",), "") in captured_minions(doc)
    assert "skillMinion" not in _xml_skills_to_payload(doc.findall(".//Skill"), gd)[0]["gems"][0]


def test_assignments_survive_failures_and_prevent_shopping_other_budgets():
    from discovery_campaign import assigned_comparisons

    players = [Path("b.json"), Path("a.json")]
    # First seed failed. The remaining seeds must keep their original assignments.
    rows = [dict(seed=str(i), player=name) for i in [51, 52, 53] for name in "ab"]
    assert assigned_comparisons(rows, players, 50, 4, 2) == [rows[0], rows[3], rows[5]]
    assert assigned_comparisons(rows, players, 50, 4, None) == rows
    with pytest.raises(ValueError, match="seed block"):
        assigned_comparisons(rows, players, 50, 4, 3)
    with pytest.raises(ValueError, match="outside"):
        assigned_comparisons(rows, players, 52, 4, 2)


def test_partner_budget_reserves_other_groups_and_rejects_overcommit():
    from poe2_engine.optimizer import _affordable_supports, _partner_support_budget

    costs = {"A": 10, "B": 6, "C": 3, "D": 5}
    gems = {name: SimpleNamespace(name=name, is_lineage=True) for name in costs}
    gd = SimpleNamespace(support_gems_by_name=gems, gems_by_name={})
    market = SimpleNamespace(price_of_lineage_support=lambda name, default_divines: costs.get(name, default_divines))
    base = dict(skills=[dict(gems=[dict(name="Spell"), dict(name="A")]),
                        dict(gems=[dict(name="Partner")]),
                        dict(gems=[dict(name="Buff"), dict(name="C")]),
                        dict(enabled=False, gems=[dict(name="B")])])
    used, available = _partner_support_budget(gd, base, market, 90, 67)
    assert used == {"a", "c"} and available == 10
    trace = dict(exclusions={})
    assert _affordable_supports([gems["B"]], available, market, trace)
    assert not _affordable_supports([gems["B"], gems["D"]], available, market, trace)
    assert trace["budget_rejections"] == [dict(supports=["B", "D"], required=11, available=10)]
    assert not _affordable_supports([gems["B"]], 5, market, trace)
    assert trace["exclusions"] == {"B": "over_budget"}
    assert _partner_support_budget(gd, base, market, 65, 67)[1] == 0
