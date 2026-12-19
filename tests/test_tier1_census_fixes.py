from __future__ import annotations

from poe2_engine.config import CACHE_DIR, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import _weapon_type_for_skill, eligible_offense_profiles, synthesize_gear_plan
from poe2_engine.optimizer import _build_spec_dict, _default_stat_set_for_gem
from poe2_engine.pob_runtime import BuildStats
from poe2_engine.verifier import has_unfunded_life_cost_drain


def _gd():
    return load_game_data(CACHE_DIR, auto_extract=False)


def test_supporting_fire_only_gets_legal_supports():
    gd = _gd()
    witch = gd.find_class("Mercenary")
    tact = gd.find_ascendancy(witch, "Tactician")
    zombie = gd.active_gems_by_name["Raise Zombie"]
    sf_node = next(
        nid for nid, nd in gd.nodes.items()
        if nd.get("ascendancyName") == "Tactician"
        and "supporting fire" in str(nd.get("name", "")).lower()
        or (nd.get("ascendancyName") == "Tactician" and "supporting fire" in " ".join(nd.get("stats") or ()).lower())
    )
    gp = synthesize_gear_plan(gd, zombie, tier_name="endgame", char_level=95, economy=EconomySnapshot("Standard", 0), ascendancy_name=tact.name)
    spec = _build_spec_dict(witch, tact, 95, zombie, [], [], gp, [sf_node], {}, 20, 0, HONEST_BOSS_CONFIG, game_data=gd)
    sf_grp = next((g for g in spec["skills"] if g.get("gems") and g["gems"][0]["name"] == "Supporting Fire"), None)
    if sf_grp is not None:
        sf_gem = gd.gems_by_name["Supporting Fire"]
        for s_entry in sf_grp["gems"][1:]:
            s_obj = gd.support_gems_by_name.get(s_entry["name"]) or gd.gems_by_name.get(s_entry["name"])
            assert s_obj is not None and s_obj.is_support
            assert gd.can_support_gem(sf_gem, s_obj), f"Illegal support {s_obj.name} on Supporting Fire"


def test_pounce_and_seismic_cry_roll_legal_weapon_types_and_profiles():
    gd = _gd()
    econ = EconomySnapshot("Standard", 0)

    pounce = gd.active_gems_by_name["Pounce"]
    assert "minion_spirit" not in eligible_offense_profiles(pounce, "Shaman")
    gp_p = synthesize_gear_plan(gd, pounce, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Shaman")
    assert gp_p.weapon_type == "Talisman"
    assert gp_p.offense_profile != "minion_spirit"
    w1_p = next(it["raw"] for it in gp_p.items if it["slot"] == "Weapon 1")
    assert "Minion Skills" not in w1_p
    assert "Allies in your Presence" not in w1_p

    sc = gd.active_gems_by_name["Seismic Cry"]
    assert _weapon_type_for_skill(sc, gd) in ("Two Hand Mace", "One Hand Mace")
    gp_s = synthesize_gear_plan(gd, sc, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Warbringer")
    assert gp_s.weapon_type in ("Two Hand Mace", "One Hand Mace")
    w1_s = next(it["raw"] for it in gp_s.items if it["slot"] == "Weapon 1")
    assert "Wand" not in w1_s


def test_wrapper_stat_set_fallback_selects_damaging_part():
    gd = _gd()
    for name, expected in (
        ("Elemental Sundering", 2),
        ("Frozen Locus", 2),
        ("Rolling Slam", 3),
        ("Spearfield", 2),
    ):
        g = gd.active_gems_by_name[name]
        picked = _default_stat_set_for_gem(g, "hit_crit")
        assert picked == expected, f"{name}: expected statSet {expected}, got {picked}"


def test_has_unfunded_life_cost_drain_matches_verifier_rule():
    bad = BuildStats.from_dict({"lifeCost": 40.0, "speed": 2.0, "lifeRegen": 10.0, "lifeLeechRate": 0.0, "lifeOnHitRate": 0.0})
    assert has_unfunded_life_cost_drain(bad) is True
    good = BuildStats.from_dict({"lifeCost": 40.0, "speed": 2.0, "lifeRegen": 50.0, "lifeLeechRate": 0.0, "lifeOnHitRate": 0.0})
    assert has_unfunded_life_cost_drain(good) is False
    tiny = BuildStats.from_dict({"lifeCost": 1.0, "speed": 1.0, "lifeRegen": 0.0})
    assert has_unfunded_life_cost_drain(tiny) is False
