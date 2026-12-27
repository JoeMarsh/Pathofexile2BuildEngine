"""Regression tests for Batch 2 generic mechanics & diagnostic fixes (P2, P3, E6-E9, D1)."""
import contextlib
import copy
import json
from pathlib import Path
from types import SimpleNamespace

from poe2_engine.affix_witness import explain_explicit
from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.discovery_goals import main_links, primary, propose
from poe2_engine.pob_runtime import BuildStats, PoBWorker
from poe2_engine.scoring import score_evaluation
from poe2_engine.synergy import ProducerConsumerGraph
from poe2_engine.uniques import format_unique_for_pob
from poe2_engine.verifier import witness_earned_config


def _bases():
    data = json.loads((CACHE_DIR / "bases.json").read_text(encoding="utf-8"))
    return {b["name"]: b for b in data["bases"]}


def test_d1_affix_witness_case_insensitive_damage_to_attacks():
    bases = _bases()
    # ModItem.lua uses lowercase "damage to Attacks" while generated rares use uppercase "Damage"
    assert explain_explicit(["Adds 26 to 41 Fire Damage to Attacks"], bases["Prismatic Ring"]["tags"]) is not None
    assert explain_explicit(["Adds 22 to 34 Cold Damage to Attacks"], bases["Polished Bracers"]["tags"]) is not None
    assert explain_explicit(["Adds 3 to 64 Lightning Damage to Attacks"], bases["Prismatic Ring"]["tags"]) is not None


def test_d1_discovery_goals_active_set_parameterization():
    build = {
        "nodes": {1, 2, 3, 4},
        "sets": {1: {2}, 2: {3}, 3: {4}},
        "groups": [
            (["Incendiary Shot", "SupportA", "SupportB"], {2}),
            (["Incendiary Shot", "SupportC"], {1}),
        ],
    }
    assert primary(build, active_set=1) == {1, 2}
    assert primary(build, active_set=2) == {1, 3}
    assert main_links(build, "Incendiary Shot", active_set=1) == ["SupportC"]
    assert main_links(build, "Incendiary Shot", active_set=2) == ["SupportA", "SupportB"]


def test_d1_discovery_goals_two_node_ascendancy_branch_swap():
    gd = load_game_data(auto_extract=False)
    graph = gd.ascendancy_graphs["Acolyte of Chayula"]
    by_name = {gd.nodes[n]["name"]: n for n in graph}
    start = next(n for n in graph if gd.nodes[n].get("isAscendancyStart"))
    sap = by_name["Sap of Nightmares"]
    sap_parent = next(p for p in graph.neighbors(sap) if p != start)
    target = by_name["Order of the Keepers"]
    spec = {
        "nodes": [start, sap_parent, sap],
        "weaponSets": {},
        "attributeChoices": {},
        "skills": [],
    }
    data = {
        "audit_spec": spec,
        "entry": {"budget_tier": "endgame", "ascendancy_name": "Acolyte of Chayula", "main_skill": "Ice Shot"},
    }
    trace = {}
    trial, err = propose(gd, data, {"kind": "ascendancy", "name": "Order of the Keepers", "node": target}, trace)
    assert err is None, err
    assert trial is not None
    assert target in set(trial["nodes"])
    assert sap not in set(trial["nodes"])
    assert len(set(trial["nodes"]) & set(graph)) == len(set(spec["nodes"]) & set(graph))


def test_e6_grip_of_kulemak_preserves_element_variants():
    gd = load_game_data(auto_extract=False)
    raw = gd.uniques_by_name["Grip of Kulemak"]["raw"]
    variants = [
        ln.split(":", 1)[1].strip().lower()
        for ln in raw.splitlines()
        if ln.strip().startswith("Variant:")
    ]
    def _vidx(sub: str) -> int:
        return next(i for i, v in enumerate(variants, start=1) if sub in v)

    fire_out = format_unique_for_pob(raw, slot="Ring 1", offense_profile="hit_crit", element="Fire")
    cold_out = format_unique_for_pob(raw, slot="Ring 1", offense_profile="hit_crit", element="Cold")
    fallback_out = format_unique_for_pob(raw, slot="Ring 1", offense_profile="hit_crit", element="")
    assert f"Selected Variant: {_vidx('amanamu damage as extra fire')}" in fire_out
    assert f"Selected Alt Variant: {_vidx('amanamu ignite magnitude')}" in fire_out
    assert f"Selected Variant: {_vidx('kurgal damage as extra cold')}" in cold_out
    assert f"Selected Variant: {_vidx('kurgal critical strike chance percent')}" in fallback_out


def test_e7_exploit_weakness_and_fakehit_do_not_self_credit_armour_break():
    gd = load_game_data(auto_extract=False)
    gem = gd.find_gem("Gas Arrow")
    ew = gd.support_gems_by_name["Exploit Weakness"]
    st = BuildStats.from_dict({"mana": 500.0, "canArmourBreak": True, "speed": 2.0})
    cfg_ew, _ = witness_earned_config({}, gem, [], [], st, supports=[ew], game_data=gd)
    assert not cfg_ew.get("conditionEnemyArmourBroken")
    st_fake = BuildStats.from_dict({"mana": 500.0, "canArmourBreak": True, "speed": 2.0, "skillFlags": {"fakeHit": True}})
    cfg_fake, _ = witness_earned_config({}, gem, [], [], st_fake, supports=[], game_data=gd)
    assert not cfg_fake.get("conditionEnemyArmourBroken")
    st_real = BuildStats.from_dict({"mana": 500.0, "canArmourBreak": True, "speed": 2.0})
    cfg_real, _ = witness_earned_config({}, gem, [], [], st_real, supports=[], game_data=gd)
    assert cfg_real.get("conditionEnemyArmourBroken") is True


def test_e9_synergy_prefers_rolling_magma_and_rapid_shot(monkeypatch):
    from poe2_engine import combat_mechanics
    gd = load_game_data(auto_extract=False)
    sg = ProducerConsumerGraph(gd)
    gas = sg.resolve_combo_partner(gd.find_gem("Gas Arrow"))
    assert gas is not None and gas.partner_skill == "Rolling Magma"
    inc = sg.resolve_combo_partner(gd.find_gem("Incendiary Shot"))
    assert inc is not None and inc.partner_skill == "Rapid Shot"
    # Official mode: never leak unverified incendiaryShotConsumedHeat via synergy.earned_config!
    assert not inc.earned_config.get("incendiaryShotConsumedHeat")
    real = combat_mechanics.training_verified
    monkeypatch.setattr(combat_mechanics, "training_verified", lambda rule: rule == "incendiary_shot_heat_supply" or real(rule))
    inc_exp = sg.resolve_combo_partner(gd.find_gem("Incendiary Shot"))
    assert inc_exp is not None and inc_exp.earned_config.get("incendiaryShotConsumedHeat") is True


def test_e9_verifier_witnesses_heat_only_with_rapid_shot(monkeypatch):
    from poe2_engine import combat_mechanics
    gd = load_game_data(auto_extract=False)
    gem = gd.find_gem("Incendiary Shot")
    st = BuildStats.from_dict({"mana": 500.0, "speed": 2.0})
    cfg_no, _ = witness_earned_config({}, gem, [], [], st, supports=[], game_data=gd)
    assert not cfg_no.get("incendiaryShotConsumedHeat")
    rapid = [{"label": "Rapid Shot", "enabled": True, "gems": [{"name": "Rapid Shot", "enabled": True}]}]
    # Nobody has counted how many shots are heated, so the rule is open and pays nothing.
    cfg_open, _ = witness_earned_config({}, gem, [], rapid, st, supports=[], game_data=gd)
    assert not cfg_open.get("incendiaryShotConsumedHeat")
    real = combat_mechanics.training_verified
    monkeypatch.setattr(combat_mechanics, "training_verified", lambda rule: rule == "incendiary_shot_heat_supply" or real(rule))
    cfg_yes, _ = witness_earned_config({}, gem, [], rapid, st, supports=[], game_data=gd)
    assert cfg_yes.get("incendiaryShotConsumedHeat") is True


def test_e8_shotgun_does_not_multiply_dot_dps():
    gd = load_game_data(auto_extract=False)
    gem = gd.find_gem("Incendiary Shot")
    from poe2_engine.config import BUDGET_TIERS
    tier = BUDGET_TIERS["endgame"]
    st_hit = BuildStats.from_dict({
        "effectiveDPS": 100000.0, "totalDotDPS": 0.0, "life": 3000.0, "mana": 500.0,
        "totalEHP": 30000.0, "speed": 2.0, "canShotgun": True, "projectileCount": 6,
    })
    st_dot = BuildStats.from_dict({
        "effectiveDPS": 100000.0, "totalDotDPS": 80000.0, "life": 3000.0, "mana": 500.0,
        "totalEHP": 30000.0, "speed": 2.0, "canShotgun": True, "projectileCount": 6,
    })
    ev_hit = SimpleNamespace(ok=True, stats=st_hit, warnings=[], error="")
    ev_dot = SimpleNamespace(ok=True, stats=st_dot, warnings=[], error="")
    sc_hit = score_evaluation(ev_hit, tier, gem, estimated_divines=50.0)
    sc_dot = score_evaluation(ev_dot, tier, gem, estimated_divines=50.0)
    assert sc_dot.dps_score < sc_hit.dps_score


def test_p2_and_p3_preview_fixes():
    root = Path(__file__).resolve().parents[1]
    sc02_p = root / "build/ninja-audit/SC02/759001/accepted/759006.json"
    sc04_p = root / "build/ninja-audit/SC04/763001/accepted/763015.json"
    if not sc02_p.exists() or not sc04_p.exists():
        return
    d2 = json.loads(sc02_p.read_text(encoding="utf8"))
    d4 = json.loads(sc04_p.read_text(encoding="utf8"))
    with contextlib.closing(PoBWorker()) as w:
        r2 = w.evaluate_spec(d2["audit_spec"])
        assert r2.stats.mana_leech_rate == 0.0
        assert r2.stats.life_leech_rate == 0.0
        s_base = copy.deepcopy(d4["audit_spec"])
        r_base = w.evaluate_spec(s_base)
        s_sf = copy.deepcopy(d4["audit_spec"])
        s_sf["skills"][0]["gems"].append({"name": "Searing Flame III", "level": 1, "quality": 0, "enabled": True})
        r_sf = w.evaluate_spec(s_sf)
        assert abs(r_sf.stats.average_damage / r_base.stats.average_damage - 0.60) < 0.02
        assert abs(r_sf.stats.ignite_dps / r_base.stats.ignite_dps - 1.50) < 0.02
