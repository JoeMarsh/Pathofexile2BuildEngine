"""Blasphemy eligibility, independent of movement and target uptime."""
import xml.etree.ElementTree as ET
from dataclasses import replace

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.optimizer import infer_earned_config
from poe2_engine.pob_optimizer import _xml_skills_to_payload
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import encode_pob_code, load_xml_or_code
from poe2_engine.scoring import delivery_buffs
from poe2_engine.verifier import witness_earned_config

CURSE = "Elemental Weakness"


def group(*names, **kwargs):
    return {"gems": [{"name": n, "level": 20, "quality": 20} for n in names], **kwargs}


def spec(*groups):
    return dict(classId=2, level=90, nodes=[], items=[], mainSocketGroup=1,
                skills=[group("Comet"), *groups], config={"enemyIsBoss": "Pinnacle"}, includeExports=True)


@pytest.fixture(scope="module")
def worker():
    instance = PoBWorker()
    try:
        yield instance
    finally:
        instance.close()


def evaluate(worker, *groups):
    result = worker.evaluate_spec(spec(*groups))
    assert result.ok, result.error
    return result


def test_aura_requires_usable_link(worker):
    plain = evaluate(worker).stats
    linked = evaluate(worker, group("Blasphemy", CURSE)).stats
    assert linked.blasphemy_curses == [CURSE]
    assert 0 <= linked.spirit_unreserved < plain.spirit_unreserved
    assert linked.effective_dps > plain.effective_dps
    assert "blasphemy" in delivery_buffs(linked)
    assert "blasphemy" in delivery_buffs(replace(linked, spirit_unreserved=0))
    assert "blasphemy" not in delivery_buffs(replace(linked, cannot_apply_curses=True))
    assert "blasphemy" not in delivery_buffs(replace(linked, spirit_unreserved=-1))
    assert "blasphemy" not in delivery_buffs(replace(linked, blasphemy_curses=[]))
    for aura in [group("Blasphemy"), group("Blasphemy", CURSE, enabled=False),
                 group("Blasphemy", "Heightened Curse"), group("Blasphemy", CURSE, set1=False)]:
        row = evaluate(worker, aura).stats
        assert not row.blasphemy_curses and "Blasphemy" not in row.active_buffs
        assert row.effective_dps == pytest.approx(plain.effective_dps)
        assert row.spirit_unreserved == plain.spirit_unreserved
    disabled = group("Blasphemy", CURSE)
    disabled["gems"][1]["enabled"] = False
    row = evaluate(worker, disabled).stats
    assert not row.blasphemy_curses and "Blasphemy" not in row.active_buffs
    assert row.effective_dps == pytest.approx(plain.effective_dps)
    over = evaluate(worker, group("Blasphemy", CURSE, "Enfeeble")).stats
    assert over.spirit_unreserved < 0
    assert not over.blasphemy_curses and "Blasphemy" not in over.active_buffs


def test_manual_curse_does_not_fill_empty_wrapper(worker):
    manual = evaluate(worker, group(CURSE)).stats
    split = evaluate(worker, group("Blasphemy"), group(CURSE)).stats
    assert split.effective_dps == pytest.approx(manual.effective_dps)
    assert CURSE in split.active_buffs and "Blasphemy" not in split.active_buffs
    assert not split.blasphemy_curses


@pytest.mark.parametrize("enabled", [False, True])
def test_imported_weapon_set_aura(worker, enabled):
    plain = evaluate(worker).stats
    linked = evaluate(worker, group("Blasphemy", CURSE)).stats
    original = evaluate(worker, group("Blasphemy", CURSE, set1=enabled, set2=True))
    xml = load_xml_or_code(encode_pob_code(original.pob_xml))
    direct = worker.evaluate_xml(xml)
    assert direct.ok, direct.error
    groups = _xml_skills_to_payload(ET.fromstring(xml).findall("./Skills/SkillSet/Skill"))
    assert groups[1]["set1"] is enabled
    fast = worker.evaluate_skills_fast(groups, config={"enemyIsBoss": "Pinnacle"})
    assert fast.ok, fast.error
    parsed = evaluate(worker, groups[1])
    gem = load_game_data(auto_extract=False).find_gem("Comet")
    for result in (original, direct, fast, parsed):
        st = result.stats
        ref = linked if enabled else plain
        assert st.effective_dps == pytest.approx(ref.effective_dps)
        assert st.spirit_unreserved == ref.spirit_unreserved
        assert bool(st.blasphemy_curses) is enabled
        assert ("blasphemy" in delivery_buffs(st)) is enabled
        util = groups[1:]
        inferred = infer_earned_config({}, gem, [], util, st)
        verified, _ = witness_earned_config({}, gem, [], util, st)
        assert bool(inferred.get("conditionEnemyCursed")) is enabled
        assert bool(verified.get("conditionEnemyCursed")) is enabled


def test_aura_on_selected_second_set(worker):
    alt = spec(group("Blasphemy", CURSE, set1=False, set2=True))
    alt.update(activeWeaponSet=2)
    alt["skills"][0].update(set1=False, set2=True)
    enabled = worker.evaluate_spec(alt)
    assert enabled.ok and enabled.active_weapon_set == 2
    assert enabled.stats.blasphemy_curses == [CURSE]
    alt["skills"][1].update(set1=True, set2=False)
    inactive = worker.evaluate_spec(alt)
    assert inactive.ok and inactive.active_weapon_set == 2
    assert not inactive.stats.blasphemy_curses
    assert enabled.stats.spirit_unreserved < inactive.stats.spirit_unreserved
    assert enabled.stats.effective_dps > inactive.stats.effective_dps


def test_fast_gem_swap_cannot_leave_automation_latched(worker):
    linked = group("Blasphemy", CURSE)
    active = evaluate(worker, linked)
    empty = worker.evaluate_group_gems_fast(2, group("Blasphemy")["gems"])
    assert empty.ok and not empty.stats.blasphemy_curses
    assert "Blasphemy" not in empty.stats.active_buffs
    # The single-group API makes its target the main group. Re-select Comet for damage.
    off = worker.evaluate_group_gems_fast(1, group("Comet")["gems"])
    assert off.ok and off.main_skill_name == "Comet"
    assert off.stats.effective_dps < active.stats.effective_dps
    restored = worker.evaluate_group_gems_fast(2, linked["gems"])
    assert restored.ok and restored.stats.blasphemy_curses == [CURSE]
    on = worker.evaluate_group_gems_fast(1, group("Comet")["gems"])
    assert on.ok and on.main_skill_name == "Comet"
    assert on.stats.effective_dps == pytest.approx(active.stats.effective_dps)


def test_withering_presence_is_offered_to_every_burning_build_and_counts_in_the_estimate():
    """Withered raises all Damage over Time since 1.0. The Spirit step offered the aura to Chaos skills only.

    Its Presence ends at 4 metres, so a skill that reaches further waits for a rule.
    """
    from types import SimpleNamespace as NS

    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.gear import GearPlan
    from poe2_engine.optimizer import WITHER_ESTIMATE, optimize_spirit_gems
    from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness
    from poe2_engine.scoring import score_evaluation

    gd = load_game_data(auto_extract=False)
    cls = gd.find_class("Witch")
    asc, gem, tier = gd.find_ascendancy(cls, "Lich"), gd.find_gem("Flameblast"), BUDGET_TIERS["endgame"]
    gear = GearPlan(weapon_type="Wand", defense_profile="es_hybrid", offense_profile="elemental_hit", items=[], estimated_divines=0.0)
    result = lambda ok, **s: EvaluationResult(ok, 95, "Witch", "Lich", "Flameblast", 0, 0, stats=BuildStats.from_dict(s))
    refuse = lambda *a, **k: result(False)
    for dot, radius, offered in ((90., 25., True), (5., 25., False), (90., 60., False)):
        ev = result(True, effectiveDPS=100., totalDotDPS=dot, life=2000., spiritUnreserved=40, areaRadius=radius)
        trace = {}
        optimize_spirit_gems(NS(evaluate_spec=refuse, evaluate_skills_fast=refuse), gd, cls, asc, gem, [], [], gear, [], {}, tier,
                             ev, score_evaluation(ev, tier, gem, 0.), trace=trace)
        assert ("Withering Presence" in trace["eligible"]) == offered
    aura = gd.find_gem("Withering Presence")
    near, stacks = result(True, areaRadius=25., mana=100.).stats, "multiplierWitheredStackCount"
    assert infer_earned_config({}, gem, [aura], eval_stats=near)[stacks] == WITHER_ESTIMATE
    pulses = [GroupWitness(5, "Aura", aura.name, is_reservation=True, wither_period=1.4, duration=6.)]
    assert infer_earned_config({}, gem, [aura], eval_stats=near, group_witnesses=pulses)[stacks] == 4
    assert stacks not in infer_earned_config({stacks: 3}, gem, [], eval_stats=near)
    assert stacks not in infer_earned_config({}, gd.find_gem("Gas Arrow"), [aura], eval_stats=near)
