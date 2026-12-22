"""Unit & calibration regression tests for Simulator v3, HC Certification, Gate-Fork routing, and 2x2 progression."""

from __future__ import annotations

from pathlib import Path

from poe2_engine.certification import (
    PROGRESSIVE_BUDGETS,
    CertificationCache,
    certify_build,
    compute_certification_cache_key,
)
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.lifecycle_curve import (
    annotate_early_trade_unique_swaps,
    compute_milestone_respecs,
)
from poe2_engine.pob_runtime import BuildStats, EvaluationResult
from poe2_engine.scoring import PLAYSTYLE_INFO, normalize_playstyle, score_evaluation
from poe2_engine.sim import (
    BOSS_PROFILES,
    SIM_VERSION,
    _build_telegraph_dodge_profile,
    _lv95_xp_efficiency,
    run_deterministic_hc_stress_test,
    simulate_boss_encounter,
    simulate_build_suite,
    simulate_map_suite,
)
from poe2_engine.trainer import ArchiveEntry, archive_path_for_budget, qualify_entry_for_forks


def _make_stats(**kw: object) -> BuildStats:
    base: dict[str, object] = dict(
        total_dps=0.0, combined_dps=0.0, full_dps=0.0, total_dot_dps=0.0,
        average_damage=0.0, speed=1.8, hit_chance=100.0, crit_chance=30.0,
        crit_multiplier=3.5, effective_dps=400_000.0,
        life=3000.0, energy_shield=0.0, mana=900.0, mana_unreserved=700.0,
        mana_cost=24.0, mana_regen=90.0, life_regen=150.0, life_leech_rate=250.0,
        total_ehp=35000.0,
        phys_max_hit=5000.0, fire_max_hit=15000.0, cold_max_hit=15000.0,
        lightning_max_hit=15000.0, min_ele_max_hit=15000.0, chaos_max_hit=5000.0,
        fire_res=75.0, cold_res=75.0, lightning_res=75.0, chaos_res=45.0,
        armour=6000.0, evasion=0.0, block_chance=0.0,
        str_val=160.0, dex_val=160.0, int_val=160.0,
        req_str=80.0, req_dex=80.0, req_int=80.0,
        spirit=160.0, spirit_unreserved=10.0,
        move_speed_mod=1.30,
    )
    base.update(kw)
    if "min_ele_max_hit" in kw:
        emh = float(kw["min_ele_max_hit"])  # type: ignore[arg-type]
        base["fire_max_hit"] = emh
        base["cold_max_hit"] = emh
        base["lightning_max_hit"] = emh
    if float(base["total_dps"]) <= 0.0:  # type: ignore[arg-type]
        base["total_dps"] = base["effective_dps"]
        base["combined_dps"] = base["effective_dps"]
        base["full_dps"] = base["effective_dps"]
    return BuildStats(**base)  # type: ignore[arg-type]


def _make_eval(st: BuildStats, asc: str = "Deadeye", skill: str = "Ice Shot") -> EvaluationResult:
    return EvaluationResult(
        ok=True,
        character_level=95,
        class_name="Test",
        ascendancy_name=asc,
        main_skill_name=skill,
        used_passives=118,
        used_ascendancy=8,
        stats=st,
    )


def test_v3_playstyle_consolidation_and_legacy_alias(tmp_path: Path) -> None:
    assert set(PLAYSTYLE_INFO.keys()) == {"softcore", "hardcore"}
    assert normalize_playstyle(None) == "softcore"
    assert normalize_playstyle("balanced") == "softcore"
    assert normalize_playstyle("sc") == "softcore"
    assert normalize_playstyle("hc") == "hardcore"
    assert archive_path_for_budget("endgame", tmp_path, playstyle="softcore").name == "map_elites_endgame.json"
    assert archive_path_for_budget("endgame", tmp_path, playstyle="balanced").name == "map_elites_endgame.json"
    assert archive_path_for_budget("endgame", tmp_path, playstyle="hardcore").name == "map_elites_endgame_hc.json"


def test_v3_boss_paused_clocks_and_clean_kill_ttk() -> None:
    gd = load_game_data()
    sw = gd.gems_by_name["Shield Wall"]
    # High-burst build (1.2M DPS, 5.7k Phys MH) should kill 5.04M boss in ~7-10s with >=90% first-attempt
    st_burst = _make_stats(
        effective_dps=1_200_000.0,
        physical_dps=1_200_000.0,
        life=3200.0,
        phys_max_hit=5700.0,
        min_ele_max_hit=14500.0,
        chaos_max_hit=6500.0,
        armour=12000.0,
        total_ehp=46000.0,
    )
    rep = simulate_boss_encounter(st_burst, "pinnacle_boss", runs=30, seed=77, main_gem=sw, playstyle="softcore")
    assert rep.kill_ttk_seconds < 12.0
    assert rep.first_attempt_rate >= 0.85
    assert rep.kills_per_hour > 150.0

    # Same player dodge baseline across SC & HC, with stationary channels paying higher dodge uptime loss
    fb = gd.gems_by_name["Flameblast"]
    sp = gd.gems_by_name["Summon Spectre"]
    p_fb, pause_fb = _build_telegraph_dodge_profile(st_burst, fb)
    p_sp, pause_sp = _build_telegraph_dodge_profile(st_burst, sp)
    assert pause_fb > pause_sp + 0.5
    assert p_sp > p_fb
    st_nododge = _make_stats(cannot_dodge_roll=True)
    assert _build_telegraph_dodge_profile(st_nododge, sw)[0] == 0.0


def test_v3_exposure_maps_reward_freeze_clear_and_catch_glass_and_bad_sustain() -> None:
    gd = load_game_data()
    ice_shot = gd.gems_by_name["Ice Shot"]
    la = gd.gems_by_name["Lightning Arrow"]
    arc = gd.gems_by_name["Arc"]
    tier = BUDGET_TIERS["endgame"]

    # 1. Fast Freeze / Evasion / Deflect Ice Shot (3.95k Phys MH) -> XP-safe juiced T15!
    st_ice = _make_stats(
        effective_dps=950_000.0, cold_dps=820_000.0, physical_dps=130_000.0,
        speed=2.8, freeze_chance=45.0, projectile_count=5.0, chain_count=2.0,
        area_of_effect_mod=1.35, move_speed_mod=1.40,
        life=2550.0, energy_shield=1200.0, es_recharge_rate=520.0, es_recharge_delay=2.4,
        evasion=24000.0, evade_chance=74.0, deflect_chance=62.0,
        phys_max_hit=3950.0, min_ele_max_hit=15000.0, chaos_max_hit=4900.0, total_ehp=46000.0,
        active_buffs=["Herald of Ice", "Wind Dancer", "Ghost Dance"],
    )
    # 2. Deliberate glass cannon (1.45k Life, 0 rec, 1.2M DPS) -> must fail juiced T15 despite >355k DPS!
    st_glass = _make_stats(
        effective_dps=1_200_000.0, lightning_dps=1_000_000.0, speed=2.8,
        projectile_count=4.0, chain_count=2.0, move_speed_mod=1.35,
        life=1450.0, energy_shield=0.0, life_regen=5.0, life_leech_rate=0.0,
        evasion=500.0, evade_chance=10.0, deflect_chance=0.0, chaos_res=0.0,
        phys_max_hit=1500.0, min_ele_max_hit=5800.0, chaos_max_hit=1450.0, total_ehp=5400.0,
        active_buffs=["Herald of Thunder"],
    )
    # 3. Zero-recovery + mana-starved control build -> must be caught!
    st_bad = _make_stats(
        effective_dps=850_000.0, lightning_dps=850_000.0, speed=3.2,
        life=3400.0, energy_shield=1400.0, mana=750.0, mana_unreserved=420.0,
        mana_cost=65.0, mana_regen=14.0, life_regen=0.0, life_leech_rate=0.0,
        es_regen=0.0, es_leech_rate=0.0, es_recharge_rate=0.0, es_recharge_delay=6.0,
        phys_max_hit=5600.0, min_ele_max_hit=19200.0, chaos_max_hit=8000.0, total_ehp=36000.0,
    )

    m_ice = simulate_map_suite(st_ice, main_gem=ice_shot, runs=42, seed=2026, playstyle="softcore")
    m_glass = simulate_map_suite(st_glass, main_gem=la, runs=42, seed=2026, playstyle="softcore")
    m_bad = simulate_map_suite(st_bad, main_gem=arc, runs=42, seed=2026, playstyle="softcore")

    assert m_ice.deathless_rate >= 0.95
    # Far below the 97.5% that a build needs. The hits are those of the client's monsters.
    assert m_glass.deathless_rate < 0.90, f"Glass cannon survived too often ({m_glass.deathless_rate})"
    # 4,800 life and shield survive plain T15 maps without recovery, but the missing mana costs time.
    assert m_bad.maps_per_hour < 0.85 * m_ice.maps_per_hour and m_bad.map_score < m_ice.map_score - 5.0
    assert _lv95_xp_efficiency(0.99) > 0.80 and _lv95_xp_efficiency(0.92) == 0.0

    # Overall Softcore fitness must put legitimate Freeze/Evasion Ice Shot far ahead of both broken controls
    s_ice = simulate_build_suite(_make_eval(st_ice, "Deadeye", "Ice Shot"), main_gem=ice_shot, boss_runs=24, map_runs=28, playstyle="softcore")
    s_glass = simulate_build_suite(_make_eval(st_glass, "Deadeye", "Lightning Arrow"), main_gem=la, boss_runs=24, map_runs=28, playstyle="softcore")
    s_bad = simulate_build_suite(_make_eval(st_bad, "Stormweaver", "Arc"), main_gem=arc, boss_runs=24, map_runs=28, playstyle="softcore")
    assert s_bad.pinnacle_boss.mana_uptime < 0.85
    p_ice = score_evaluation(_make_eval(st_ice, "Deadeye", "Ice Shot"), tier, ice_shot, 80.0, playstyle="softcore")
    p_glass = score_evaluation(_make_eval(st_glass, "Deadeye", "Lightning Arrow"), tier, la, 80.0, playstyle="softcore")
    assert (0.45 * p_ice.overall + 0.55 * s_ice.combined_sim_score) > (0.45 * p_glass.overall + 0.55 * s_glass.combined_sim_score) + 25.0


def test_v3_hc_deterministic_stress_and_held_out_certification(tmp_path: Path) -> None:
    gd = load_game_data()
    la = gd.gems_by_name["Lightning Arrow"]
    cache = CertificationCache(path=tmp_path / "cert_cache.json")

    # Fragile build fails deterministic HC stress in < 1ms without spending Monte Carlo runs!
    st_fragile = _make_stats(
        effective_dps=1_100_000.0, life=2400.0, phys_max_hit=3600.0, min_ele_max_hit=11000.0, total_ehp=22000.0
    )
    stress_bad = run_deterministic_hc_stress_test(st_fragile, main_gem=la)
    assert not stress_bad.passed
    cert_bad = certify_build(_make_eval(st_fragile, "Deadeye", "Lightning Arrow"), la, playstyle="hardcore", map_runs_override=70, boss_runs_override=40, cache=cache)
    assert not cert_bad.certified
    assert cert_bad.map_runs_completed == 0 and cert_bad.boss_runs_completed == 0

    # Genuine HC tank (12k CI ES + Convalescence + Ghost Dance + strong damage) passes stress & held-out HC cert!
    st_hc = _make_stats(
        effective_dps=420_000.0, lightning_dps=420_000.0, speed=2.4,
        life=1.0, energy_shield=11_500.0, chaos_immune=True,
        es_regen=220.0, es_leech_rate=300.0, es_recharge_rate=2800.0, es_recharge_delay=2.2,
        evasion=18000.0, evade_chance=68.0, deflect_chance=50.0,
        phys_max_hit=12_000.0, min_ele_max_hit=42_000.0, chaos_max_hit=1e9, total_ehp=110_000.0,
        mana=1200.0, mana_unreserved=950.0, mana_cost=22.0, mana_regen=120.0,
        active_buffs=["Convalescence", "Ghost Dance", "Herald of Thunder"],
    )
    stress_ok = run_deterministic_hc_stress_test(st_hc, main_gem=la)
    assert stress_ok.passed, f"HC tank failed deterministic stress: {stress_ok.failed_checks}"
    cert_ok = certify_build(_make_eval(st_hc, "Acolyte of Chayula", "Lightning Arrow"), la, playstyle="hardcore", stage="promising", cache=cache)
    assert cert_ok.certified and cert_ok.completed_full_budget
    assert (cert_ok.map_runs_completed, cert_ok.boss_runs_completed) == PROGRESSIVE_BUDGETS["promising"]
    cache.save()

    # Cache hit works on second call
    cache2 = CertificationCache(path=tmp_path / "cert_cache.json")
    assert cache2.get(cert_ok.cache_key) is not None
    assert compute_certification_cache_key(st_hc, "Lightning Arrow", "hardcore", "promising", seed=918_273,
                                           map_runs=24, boss_runs=24) != cert_ok.cache_key, "the key covers the evaluation"


def test_v3_gate_fork_routing_and_milestone_respecs() -> None:
    gd = load_game_data()
    econ = load_economy_snapshot(allow_network=False)

    # Gate A OR-router
    e_all = ArchiveEntry(
        archetype_key="Smith of Kitava::Shield Wall", behavior_cell="boss_fast|map_fast|tank_high",
        class_id=1, class_name="Warrior", ascendancy_id=3, ascendancy_name="Smith of Kitava",
        main_skill="Shield Wall", supports=[], spirit_gems=[], main_nodes=[1, 2], ascendancy_nodes=[3],
        attribute_choices={}, budget_tier="endgame", estimated_divines=0.0, pob_score=80.0,
        sim_combined=75.0, sim_bosser=80.0, sim_mapper=75.0, sim_tank=80.0,
        effective_dps=900_000.0, total_ehp=65_000.0, pinnacle_ttk=9.0, pinnacle_kill_rate=1.0,
        maps_per_hour=22.0, map_survival_rate=0.99, fitness=77.0, equipped_uniques=[],
        hc_stress_passed=True, hc_stress_margin=72.0, verified=True,
    )
    gates = qualify_entry_for_forks(e_all)
    assert gates == {"endgame_sc": True, "endgame_hc": True, "maxed_ssf": True}

    # Milestone respecs: Acts 1-6 stay 0-respec, big jump to BiS reports exact dropped count
    stages = [
        {"stage": 1, "level": 15, "nodes": [1, 2, 3]},
        {"stage": 2, "level": 31, "nodes": [1, 2, 3, 4, 5]},
        {"stage": 7, "level": 88, "nodes": [1, 2, 3, 4, 5, 6, 7]},
        {"stage": 9, "level": 95, "nodes": [1, 2, 6, 7, 8, 9, 10]},  # dropped 3,4,5 -> 3 respecs
    ]
    compute_milestone_respecs(stages)
    assert [s["respecs"] for s in stages] == [0, 0, 0, 3]

    # Early Trade unique swap annotation (e.g. Pillar of the Caged God @ Lv 1 / cheap)
    if "Pillar of the Caged God" in gd.uniques_by_name:
        e_pillar = ArchiveEntry.from_dict(e_all.to_dict())
        e_pillar.equipped_uniques = [{"name": "Pillar of the Caged God", "slot": "Weapon 1", "divines": 0.2}]
        camp_stages = [{"stage": 1, "level": 15}, {"stage": 2, "level": 31}, {"stage": 3, "level": 45}]
        annotate_early_trade_unique_swaps(gd, econ, e_pillar, camp_stages)
        assert any("tradeEarlyUniques" in s for s in camp_stages)

    # Maxed Lv 95 SSF Endgame tier benchmarks against Juiced T15 + Pinnacle (not T10 early maps!)
    from poe2_engine.sim import TIER_SIM_BENCHMARKS
    from poe2_engine.trainer import TrainingSummary
    from poe2_engine.wasm_packager import transpile_pob_lua_for_lua54
    esf = BUDGET_TIERS["endgame_ssf"]
    assert esf.is_ssf and not esf.allow_uniques and esf.character_level == 95 and esf.support_slots == 5
    assert TIER_SIM_BENCHMARKS["endgame_ssf"] == ("pinnacle_boss", "waystone_t15_juiced")
    ts = TrainingSummary(episodes_run=1, total_archive_episodes=1, cells_filled=1, archetypes_explored=1, top_elites=[])
    assert ts.archetypes_explored == 1

    # Smith of Kitava :: Shield Wall upgrades (no Bleed detour, +2 Melee Gloves, 2x Perfect Iron Shield, 3-rune Smith chest, Farrul Boots)
    from poe2_engine.gear import eligible_offense_profiles, synthesize_gear_plan
    sw_gem = gd.find_gem("Shield Wall")
    assert "bleed" not in eligible_offense_profiles(sw_gem, ascendancy_name="Smith of Kitava")
    sw_gear = synthesize_gear_plan(
        gd, sw_gem, tier_name="endgame", char_level=95, economy=econ,
        ascendancy_name="Smith of Kitava", defense_profile_override="life_armour",
    )
    by_slot = {str(it.get("slot")): str(it.get("raw", "")) for it in sw_gear.items}
    assert "+2 to Level of all Melee Skills" in by_slot["Gloves"]
    assert by_slot["Weapon 2"].count("Perfect Iron Rune") >= 2
    assert "Rarity: NORMAL" in by_slot["Body Armour"] and "Tecrod's Gaze" in by_slot["Body Armour"]
    assert "Farrul's Rune of the Chase" in by_slot["Boots"]
    assert "Soul Core of Opiloti" not in by_slot["Weapon 1"] and "Wolf Idol" not in by_slot["Gloves"]

    # Lua 5.4 WASM transpiler handles PoB2 optional method calls (`?.:method(...)`) cleanly
    t1 = transpile_pob_lua_for_lua54('tradeName = (tradeName:match("^(.-)%s+%d+$") or tradeName)?.:lower()')
    assert t1 == 'tradeName = __opt_call((tradeName:match("^(.-)%s+%d+$") or tradeName), "lower")'
    t2 = transpile_pob_lua_for_lua54('local x = obj?.:gsub("%s+", "")')
    assert t2 == 'local x = __opt_call(obj, "gsub", "%s+", "")'
