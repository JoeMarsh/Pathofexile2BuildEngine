"""End-to-end verification tests: leveling progression, guides, playstyles, weapon sets, and PoE2 1.0 tree."""

from __future__ import annotations

from contextlib import nullcontext
import json
from pathlib import Path

from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import extract_all_data, load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.leveling import solve_leveling_progression
from poe2_engine.optimizer import run_endgame_optimization, save_optimization_outputs
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import decode_pob_code, encode_pob_code


def test_leveling_progression_solver(game_data, economy) -> None:
    gd = game_data
    econ = economy

    cps = solve_leveling_progression(
        game_data=gd,
        economy=econ,
        class_name="Ranger",
        ascendancy_name="Deadeye",
        target_skill_name="Lightning Arrow",
        tree_iterations=4,
    )
    assert len(cps) == 6
    assert cps[0].checkpoint.level == 14
    assert cps[-1].checkpoint.level == 92
    # Final checkpoint should be using the target endgame skill with higher DPS than Lv 14
    assert cps[-1].evaluation.stats.effective_dps > cps[0].evaluation.stats.effective_dps
    assert all(cp.evaluation.ok for cp in cps)


def test_sustain_deflection_ssf_uniques_and_weapon_sets(tmp_path: Path, game_data, economy, pob_worker) -> None:
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict, _pick_spirit_gems
    from poe2_engine.tree_optimizer import optimize_passive_tree, optimize_weapon_set_split
    from poe2_engine.uniques import rank_candidate_uniques

    gd = game_data
    econ = economy

    # 1. Verify SSF tier strictly forbids trade uniques and costs 0 Divines
    ssf_tier = BUDGET_TIERS["ssf"]
    assert ssf_tier.is_ssf is True
    assert ssf_tier.allow_uniques is False
    assert ssf_tier.max_divines == 0.0
    la_gem = gd.find_gem("Lightning Arrow")
    assert rank_candidate_uniques(gd, econ, la_gem, "Bow", "life_evasion", ssf_tier, 10.0) == []

    # 2. Verify super_budget strictly blocks chase uniques (> 0.2 Div) and respects budget cap
    sb_tier = BUDGET_TIERS["super_budget"]
    sb_cands = rank_candidate_uniques(gd, econ, la_gem, "Bow", "life_evasion", sb_tier, 0.5, limit=15)
    assert all(c.divine_price <= sb_tier.max_unique_divines for c in sb_cands)
    assert not any(c.name.lower() in ("astramentis", "headhunter", "temporalis", "ingenuity") for c in sb_cands)

    # 3. Verify mid_game unique ranking finds real synergistic uniques
    mid_tier = BUDGET_TIERS["mid_game"]
    mid_cands = rank_candidate_uniques(gd, econ, la_gem, "Bow", "life_evasion", mid_tier, 15.0, limit=10)
    assert len(mid_cands) >= 3

    # 4. Verify PoB2 live sustain, deflection, defensive Spirit buffs, and Dual Weapon-Set Passive Points!
    ranger = gd.find_class("Ranger")
    deadeye = gd.find_ascendancy(ranger, "Deadeye")
    gear = synthesize_gear_plan(gd, la_gem, tier_name="mid", char_level=92, economy=econ)
    from poe2_engine.research_search import experiment
    spirits = _pick_spirit_gems(gd, la_gem, max_spirit=180, defense_profile=gear.defense_profile)
    spirit_names = {g.name for g in spirits}
    assert spirit_names & {"Ghost Dance", "Time of Need", "Eternal Rage"}, spirit_names
    with experiment({"wind_dancer_stage_loss"}):
        exp_spirit_names = {g.name for g in _pick_spirit_gems(gd, la_gem, max_spirit=180, defense_profile=gear.defense_profile)}
    assert "Ghost Dance" in exp_spirit_names or "Wind Dancer" in exp_spirit_names

    with nullcontext(pob_worker) as w:
        spec = _build_spec_dict(
            ranger, deadeye, 92, la_gem, [], spirits, gear, [], {},
            20, 20, HONEST_BOSS_CONFIG,
        )
        ev0 = w.evaluate_spec(spec)
        assert ev0.ok is True
        assert ev0.stats.deflect_chance > 0.0
        assert ev0.stats.life_leech_rate > 0.0 or ev0.stats.life_on_kill > 0.0
        assert len(ev0.stats.active_buffs) >= 2

        tree = optimize_passive_tree(
            w, gd, ranger, deadeye, la_gem, gear.weapon_type, gear.defense_profile,
            mid_tier, gear.estimated_divines, max_passives=105, ascendancy_points=8, iterations=4,
        )
        ws_tree = optimize_weapon_set_split(
            w, gd, ranger, deadeye, la_gem, gear.weapon_type, gear.defense_profile,
            mid_tier, gear.estimated_divines, tree, ws_points=16, map_iterations=4,
        )
        # Verify weapon-set spec exports cleanly into PoB2 XML
        export_spec = _build_spec_dict(
            ranger, deadeye, 92, la_gem, [], spirits, gear, ws_tree.all_nodes,
            ws_tree.attribute_choices, 20, 20, HONEST_BOSS_CONFIG,
            include_exports=True, weapon_sets=ws_tree.weapon_sets_map or None, active_weapon_set=1,
        )
        ev_exp = w.evaluate_spec(export_spec)
        assert ev_exp.ok is True
        assert ev_exp.pob_xml is not None
        if ws_tree.weapon_set2_nodes:
            assert ev_exp.weapon_set1_used > 0
            assert ev_exp.weapon_set2_used > 0
            assert "WeaponSet1" in ev_exp.pob_xml and "WeaponSet2" in ev_exp.pob_xml


def test_importable_poe2_guide_and_unified_pob_xml(tmp_path: Path, game_data, economy) -> None:
    import xml.etree.ElementTree as ET
    from poe2_engine.leveling import save_leveling_report, solve_leveling_progression

    gd = game_data
    econ = economy

    cps = solve_leveling_progression(
        game_data=gd,
        economy=econ,
        class_name="Mercenary",
        ascendancy_name="Gemling Legionnaire",
        target_skill_name="Twister",
        tree_iterations=3,
    )
    assert len(cps) == 6
    install_dir = tmp_path / "PoE2_BuildPlanner"
    out_dir = save_leveling_report(
        "Mercenary",
        "Gemling Legionnaire",
        "Twister",
        cps,
        out_dir=tmp_path,
        tree_version=gd.tree_version,
        install_to_poe2=True,
        poe2_planner_dir=install_dir,
    )

    # 1. Verify all 6 annotated .build loadouts were created & installed cleanly
    installed = sorted(install_dir.glob("*.build"))
    assert len(installed) == 6
    parsed_stage1 = json.loads(installed[0].read_text(encoding="utf-8"))
    assert parsed_stage1["author"] == "PoE2 Build Engine"
    assert "Stage 1/6" in parsed_stage1["description"]
    assert parsed_stage1["passives"] and "additional_text" in parsed_stage1["passives"][0]
    assert parsed_stage1["skills"] and "Uncut Tier" in parsed_stage1["skills"][0]["additional_text"]

    # 2. Verify unified multi-stage PoB2 XML + share code bundles all 6 specs, skill sets, item sets, and notes
    unified_xml_path = out_dir / "unified_leveling_guide.xml"
    unified_code_path = out_dir / "unified_leveling_guide.pob.txt"
    assert unified_xml_path.exists() and unified_code_path.exists()
    root = ET.fromstring(unified_xml_path.read_text(encoding="utf-8"))
    assert len(root.findall("./Tree/Spec")) == 6
    assert len(root.findall("./Skills/SkillSet")) == 6
    assert len(root.findall("./Items/ItemSet")) == 6
    notes = root.findtext("Notes") or ""
    assert "Stage 1" in notes and "Stage 6" in notes
    # Verify roundtrip decode of unified share code
    decoded = decode_pob_code(unified_code_path.read_text(encoding="utf-8").strip())
    assert "<PathOfBuilding" in decoded and "Stage 6" in decoded


def test_v030_offense_axis_minion_levels_and_set2_clear_skill(tmp_path: Path, game_data, economy) -> None:
    from poe2_engine.gear import eligible_offense_profiles, synthesize_gear_plan
    from poe2_engine.pob_runtime import BuildStats
    from poe2_engine.sim import simulate_map_run
    from poe2_engine.synergy import is_slow_boss_nuke, resolve_clear_skill
    from poe2_engine.trainer import train_on_simulator

    gd = game_data
    econ = economy

    # 1. Searchable offense scaling axis (Blood Mage bleed, Minion +Level Helm/Amulet, Pathfinder poison)
    pb = gd.find_gem("Plasma Blast")
    assert "bleed" in eligible_offense_profiles(pb, "Blood Mage")
    g_bleed = synthesize_gear_plan(gd, pb, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Blood Mage", offense_profile_override="bleed")
    assert g_bleed.offense_profile == "bleed"
    # PoE2 0.5 ModItem.lua: Rings cannot roll Magnitude of Bleeding (decay-only); bleed Rings roll legal Phys Attack mods while Ruby Jewels carry legal Magnitude of Bleeding
    assert not any("Magnitude of Bleeding" in it["raw"] for it in g_bleed.items if it["slot"] == "Ring 1")
    assert any("Physical Damage to Attacks" in it["raw"] for it in g_bleed.items if it["slot"] == "Ring 1")
    assert "Magnitude of Bleeding" in g_bleed.jewel_raw

    ars = gd.find_gem("Skeletal Arsonist")
    assert eligible_offense_profiles(ars, "Infernalist") == ("minion_spirit",)
    g_min = synthesize_gear_plan(gd, ars, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Infernalist")
    assert g_min.offense_profile == "minion_spirit"
    assert any("+3 to Level of all Minion Skills" in it["raw"] for it in g_min.items if it["slot"] == "Amulet")
    assert any("+2 to Level of all Minion Skills" in it["raw"] for it in g_min.items if it["slot"] == "Helmet")

    # 2. Slow boss nuke detector (charge-and-release only; sustained/travel channels like Incinerate/Rampage are NOT penalized!)
    assert is_slow_boss_nuke(pb) is True
    assert is_slow_boss_nuke(gd.find_gem("Ice Shot")) is False
    assert is_slow_boss_nuke(gd.find_gem("Incinerate")) is False
    assert is_slow_boss_nuke(gd.find_gem("Rampage")) is False
    assert is_slow_boss_nuke(gd.find_gem("Flame Breath")) is False
    clr = resolve_clear_skill(pb, gd, one_button=False)
    assert clr is not None and clr.name in ("Galvanic Shards", "Shockburst Shards")
    assert resolve_clear_skill(pb, gd, one_button=True) is None

    st = BuildStats.from_dict({
        "effectiveDPS": 400_000.0, "combinedDPS": 400_000.0, "totalDPS": 400_000.0,
        "life": 3200.0, "energyShield": 400.0, "totalEHP": 32_000.0,
        "physMaxHit": 7000.0, "minEleMaxHit": 22_000.0, "moveSpeedMod": 1.35, "speed": 2.0,
        "evadeChance": 65.0, "deflectChance": 60.0, "deflectEffect": 40.0,
    })
    rep_solo = simulate_map_run(st, main_gem=pb, runs=4, seed=42)
    rep_dual = simulate_map_run(st, main_gem=pb, runs=4, seed=42, boss_stats=st, clear_gem=clr)
    assert rep_dual.maps_per_hour > rep_solo.maps_per_hour + 3.0

    # 3. Live end-to-end episode sets clear_skill and offense_profile cleanly on ArchiveEntry
    summary = train_on_simulator(
        game_data=gd, economy=econ, episodes=1, budget_name="endgame", top_n=1,
        tree_iterations=3, class_filter="Witch", ascendancy_filter="Blood Mage",
        skill_filter="Plasma Blast", workers=1, cache_dir=tmp_path, out_dir=tmp_path / "out", rng_seed=7,
    )
    assert summary.episodes_run == 1
    if summary.top_elites:
        ent = summary.top_elites[0][1]
        assert ent.clear_skill in ("", "Galvanic Shards", "Shockburst Shards")
        assert ent.offense_profile in ("hit_crit", "elemental_hit", "bleed")


def test_playstyles_and_map_clear_physics(tmp_path: Path, game_data) -> None:
    from starlette.testclient import TestClient
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.pob_runtime import BuildStats, EvaluationResult
    from poe2_engine.scoring import normalize_playstyle, score_evaluation
    from poe2_engine.sim import simulate_build_suite, simulate_map_run
    from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive, archive_path_for_budget, query_multi_category_elites
    from poe2_engine.web_ui import create_web_app

    gd = game_data
    la = gd.find_gem("Lightning Arrow")
    melee = gd.find_gem("Mace Strike")
    tier = BUDGET_TIERS["endgame"]

    assert normalize_playstyle("sc") == "softcore"
    assert normalize_playstyle("hc") == "hardcore"
    assert normalize_playstyle("balanced") == "softcore"
    assert normalize_playstyle(None) == "softcore"

    # 1. Glass zoomer vs Tanky caster scoring across Softcore / Balanced / Hardcore
    glass_st = BuildStats.from_dict({
        "effectiveDPS": 450_000.0, "combinedDPS": 450_000.0, "totalDPS": 450_000.0,
        "life": 1900.0, "energyShield": 300.0, "totalEHP": 16_000.0,
        "physMaxHit": 4200.0, "minEleMaxHit": 11_000.0, "chaosMaxHit": 6000.0,
        "fireRes": 75.0, "coldRes": 75.0, "lightningRes": 75.0, "chaosRes": 15.0,
        "moveSpeedMod": 1.48, "speed": 3.5, "evadeChance": 72.0, "deflectChance": 45.0,
        "projectileCount": 5.0, "pierceCount": 2.0,
        "activeBuffs": ["Herald of Ice", "Herald of Thunder", "Blink"],
        "str": 150.0, "dex": 250.0, "int": 150.0,
    })
    tank_st = BuildStats.from_dict({
        "effectiveDPS": 120_000.0, "combinedDPS": 120_000.0, "totalDPS": 120_000.0,
        "life": 2400.0, "energyShield": 6500.0, "totalEHP": 65_000.0,
        "physMaxHit": 13_500.0, "minEleMaxHit": 42_000.0, "chaosMaxHit": 22_000.0,
        "fireRes": 75.0, "coldRes": 75.0, "lightningRes": 75.0, "chaosRes": 75.0,
        "moveSpeedMod": 1.15, "speed": 1.8, "esRechargeRate": 2600.0, "esRechargeDelay": 2.0,
        "str": 150.0, "dex": 150.0, "int": 250.0,
    })
    ev_glass = EvaluationResult(
        ok=True, character_level=95, class_name="Ranger", ascendancy_name="Deadeye",
        main_skill_name="Lightning Arrow", used_passives=100, used_ascendancy=8, stats=glass_st,
    )
    ev_tank = EvaluationResult(
        ok=True, character_level=95, class_name="Sorceress", ascendancy_name="Disciple of Varashta",
        main_skill_name="Firestorm", used_passives=100, used_ascendancy=8, stats=tank_st,
    )

    sc_glass = score_evaluation(ev_glass, tier, la, 80.0, playstyle="softcore")
    sc_tank = score_evaluation(ev_tank, tier, la, 80.0, playstyle="softcore")
    hc_glass = score_evaluation(ev_glass, tier, la, 80.0, playstyle="hardcore")
    hc_tank = score_evaluation(ev_tank, tier, la, 80.0, playstyle="hardcore")

    assert sc_glass.overall > sc_tank.overall, "Softcore must favor high-DPS zoomer over low-DPS tank"
    assert hc_tank.overall > hc_glass.overall, "Hardcore must strongly favor high-Max-Hit tank over glass zoomer"

    # 2. Map clear physics: Heralds + Blink + Multi-Proj + Ranged engagement beat bare single-proj / pure melee
    bare_st = BuildStats.from_dict({
        "effectiveDPS": 450_000.0, "combinedDPS": 450_000.0, "totalDPS": 450_000.0,
        "life": 3500.0, "energyShield": 1000.0, "totalEHP": 35_000.0,
        "physMaxHit": 9000.0, "minEleMaxHit": 28_000.0, "moveSpeedMod": 1.30, "speed": 2.5,
        "projectileCount": 1.0, "activeBuffs": [],
    })
    zoom_st = BuildStats.from_dict({
        "effectiveDPS": 450_000.0, "combinedDPS": 450_000.0, "totalDPS": 450_000.0,
        "life": 3500.0, "energyShield": 1000.0, "totalEHP": 35_000.0,
        "physMaxHit": 9000.0, "minEleMaxHit": 28_000.0, "moveSpeedMod": 1.30, "speed": 2.5,
        "projectileCount": 5.0, "chainCount": 2.0, "activeBuffs": ["Herald of Ice", "Blink"],
        "blinkCooldown": 2.33, "blinkCastTime": 0.45,
    })
    rep_melee = simulate_map_run(bare_st, main_gem=melee, runs=4, seed=7)
    rep_bare = simulate_map_run(bare_st, main_gem=la, runs=4, seed=7)
    from dataclasses import replace as _replace
    # Blink travel is `blink_roll_availability`, an unverified hypothesis. Official runs ignore the name,
    # so the zoom comparison below runs inside the paired experiment that applies it.
    assert simulate_map_run(zoom_st, main_gem=la, runs=4, seed=7).maps_per_hour == simulate_map_run(
        _replace(zoom_st, active_buffs=["Herald of Ice"]), main_gem=la, runs=4, seed=7).maps_per_hour
    from poe2_engine.research_search import experiment as _experiment
    with _experiment({"blink_roll_availability"}):
        rep_zoom = simulate_map_run(zoom_st, main_gem=la, runs=4, seed=7)
    assert rep_bare.maps_per_hour > rep_melee.maps_per_hour
    assert rep_zoom.coverage_factor > rep_bare.coverage_factor
    assert rep_zoom.maps_per_hour > rep_bare.maps_per_hour + 3.0
    assert rep_zoom.map_score > rep_bare.map_score + 3.0
    assert rep_zoom.maps_per_hour > 25.0  # Uncapped past old 25 maps/hr ceiling!

    # 3. Softcore 1-portal forgiveness vs Hardcore strict death penalty in full sim suite
    sim_sc = simulate_build_suite(ev_glass, main_gem=la, boss_runs=10, map_runs=6, seed=99, playstyle="softcore")
    sim_hc = simulate_build_suite(ev_glass, main_gem=la, boss_runs=10, map_runs=6, seed=99, playstyle="hardcore")
    assert sim_sc.pinnacle_boss.kill_rate >= sim_hc.pinnacle_boss.kill_rate
    # The hardcore score follows the death rate over all rungs, so a single death costs less than it did.
    assert sim_sc.combined_sim_score > sim_hc.combined_sim_score + 10.0

    # 4. Separate archive paths per playstyle + zero-wait preview re-ranking + Web UI endpoints
    assert archive_path_for_budget("endgame", tmp_path, playstyle="balanced").name == "map_elites_endgame.json"
    assert archive_path_for_budget("endgame", tmp_path, playstyle="softcore").name == "map_elites_endgame.json"
    assert archive_path_for_budget("endgame", tmp_path, playstyle="hardcore").name == "map_elites_endgame_hc.json"
    assert archive_path_for_budget("endgame", tmp_path, one_button=True, playstyle="hardcore").name == "map_elites_endgame_hc_one_button.json"

    bal_arch = MAPElitesArchive(path=archive_path_for_budget("endgame", tmp_path, playstyle="balanced"))
    bal_arch.record(ArchiveEntry(
        verified=True,
        archetype_key="Deadeye::Lightning Arrow", behavior_cell="boss_fast|map_fast|tank_glass",
        class_id=2, class_name="Ranger", ascendancy_id=1, ascendancy_name="Deadeye", main_skill="Lightning Arrow",
        supports=[], spirit_gems=[], main_nodes=[], ascendancy_nodes=[], attribute_choices={},
        budget_tier="endgame", estimated_divines=90.0, pob_score=64.0, sim_combined=74.0,
        sim_bosser=82.0, sim_mapper=90.0, sim_tank=40.0, effective_dps=420_000.0, total_ehp=18_000.0,
        pinnacle_ttk=12.0, pinnacle_kill_rate=0.92, maps_per_hour=28.5, map_survival_rate=0.98, fitness=69.5,
    ))
    bal_arch.record(ArchiveEntry(
        verified=True,
        archetype_key="Disciple of Varashta::Firestorm", behavior_cell="boss_mid|map_mid|tank_high",
        class_id=6, class_name="Sorceress", ascendancy_id=3, ascendancy_name="Disciple of Varashta", main_skill="Firestorm",
        supports=[], spirit_gems=[], main_nodes=[], ascendancy_nodes=[], attribute_choices={},
        budget_tier="endgame", estimated_divines=80.0, pob_score=48.0, sim_combined=72.0,
        sim_bosser=68.0, sim_mapper=74.0, sim_tank=96.0, effective_dps=160_000.0, total_ehp=45_000.0,
        pinnacle_ttk=48.0, pinnacle_kill_rate=0.9, maps_per_hour=17.5, map_survival_rate=1.0, fitness=63.0,
    ))
    bal_arch.save()

    sc_prev = query_multi_category_elites("endgame", "all_rounder", top_n=2, playstyle="softcore", cache_dir=tmp_path)
    hc_prev = query_multi_category_elites("endgame", "all_rounder", top_n=2, playstyle="hardcore", cache_dir=tmp_path)
    assert sc_prev[0].main_skill == "Lightning Arrow"
    assert hc_prev[0].main_skill == "Firestorm"

    client = TestClient(create_web_app())
    r_boot = client.get("/api/bootstrap")
    assert r_boot.status_code == 200 and "softcore" in r_boot.json()["playstyles"]
    r_sc = client.get("/api/leaderboard?budgets=endgame&goals=all_rounder&playstyle=softcore&top=5")
    assert r_sc.status_code == 200 and r_sc.json()["ok"] is True and r_sc.json()["playstyle"] == "softcore"
    r_home = client.get("/")
    assert "Playstyle Ruleset" in r_home.text and "setTrainPlaystyle" in r_home.text


def test_tree_1_0_duelist_shadow_variants_and_exclusivity(game_data, economy, pob_worker) -> None:
    """Verify PoE2 1.0 Duelist & Shadow optimization, Master at Arms single-Mastery legality, and <VariantOverride> round-trip."""
    import pytest
    import xml.etree.ElementTree as ET
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict, _pick_spirit_gems
    from poe2_engine.tree_optimizer import optimize_passive_tree

    gd = game_data
    if gd.tree_version == "0_5":
        pytest.skip("Tree 1_0+ test skipped on 0_5 passive tree")

    econ = economy
    tier = BUDGET_TIERS["endgame"]
    ls = gd.find_gem("Lightning Spear")
    pb = gd.find_gem("Poisonburst Arrow")

    with nullcontext(pob_worker) as w:
        for cls_name, asc_name, gem in (
            ("Duelist", "Master at Arms", ls),
            ("Duelist", "Knight", ls),
            ("Shadow", "Assassin", pb),
            ("Shadow", "Infiltrator", ls),
        ):
            cls = gd.find_class(cls_name)
            asc = gd.find_ascendancy(cls, asc_name)
            gear = synthesize_gear_plan(gd, gem, tier_name="endgame", char_level=95, economy=econ, ascendancy_name=asc_name)
            spirits = _pick_spirit_gems(gd, gem, max_spirit=180, defense_profile=gear.defense_profile)
            spec0 = _build_spec_dict(cls, asc, 95, gem, [], spirits, gear, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)
            ev0 = w.evaluate_spec(spec0)
            assert ev0.ok

            sol = optimize_passive_tree(
                w, gd, cls, asc, gem, gear.weapon_type, gear.defense_profile,
                tier, gear.estimated_divines, max_passives=60, ascendancy_points=8, iterations=3,
            )
            assert sol.evaluation.ok
            assert sol.evaluation.used_ascendancy <= 8
            assert sol.evaluation.stats.effective_dps > ev0.stats.effective_dps

            if asc_name == "Master at Arms":
                wm_nodes = [
                    nid for nid in sol.ascendancy_nodes
                    if str(gd.nodes.get(nid, {}).get("name", "")).lower().startswith("weapon mastery:")
                ]
                assert len(wm_nodes) <= 1, f"Illegal multiple Weapon Masteries on Set 1: {wm_nodes}"

            # Verify PoB2 XML round-trip & <VariantOverride> emission when any variant notable is allocated
            exp_spec = _build_spec_dict(
                cls, asc, 95, gem, [], spirits, gear, sol.all_nodes, sol.attribute_choices,
                20, 20, HONEST_BOSS_CONFIG, include_exports=True, game_data=gd,
            )
            ev_exp = w.evaluate_spec(exp_spec)
            assert ev_exp.ok and ev_exp.pob_xml
            alloc_variants = [nid for nid in sol.all_nodes if gd.nodes.get(nid, {}).get("isMultipleChoiceVariant")]
            if alloc_variants:
                root = ET.fromstring(ev_exp.pob_xml)
                vo_ids = {int(el.attrib["nodeId"]) for el in root.findall(".//Spec//Overrides//VariantOverride")}
                assert set(alloc_variants) <= vo_ids
            rt = w.inspect_xml(ev_exp.pob_xml)
            assert rt.get("ok")
            rt_dps = float(rt["stats"]["effectiveDPS"])
            assert abs(rt_dps - ev_exp.stats.effective_dps) / max(1.0, ev_exp.stats.effective_dps) < 1e-4


def test_tier0_skill_unlock_progression_spectre_companion_ascendancy_and_unique(game_data) -> None:
    """Verify Summon Spectre, Tamed Companion, Ascendancy skills, and Unique-granted skills never appear at Stage 1 Lv 14."""
    from poe2_engine.config import LEVELING_CHECKPOINTS
    from poe2_engine.leveling import _candidate_leveling_skills
    from poe2_engine.site_exporter import _build_leveling_roadmap
    from poe2_engine.trainer import ArchiveEntry

    gd = game_data
    cp_lv14 = LEVELING_CHECKPOINTS[0]  # Stage 1: Lv 14, 0 asc
    cp_lv28 = LEVELING_CHECKPOINTS[1]  # Stage 2: Lv 28, 2 asc
    cp_lv45 = LEVELING_CHECKPOINTS[2]  # Stage 3: Lv 45, 4 asc

    # 1. Bound / Captured gems (Bind Spectre & Tame Beast = Lv 22 -> locked at Stage 1 Lv 14, unlocked at Stage 2 Lv 28)
    spectre = gd.find_gem("Summon Spectre")
    companion = gd.find_gem("Tamed Companion")
    assert gd.skill_unlock_info(spectre).min_level == 22
    assert "Bind Spectre" in gd.skill_unlock_info(spectre).label
    assert gd.is_skill_unlocked(spectre, 14) is False
    assert gd.is_skill_unlocked(spectre, 28) is True

    assert gd.skill_unlock_info(companion).min_level == 22
    assert "Tame Beast" in gd.skill_unlock_info(companion).label
    assert gd.is_skill_unlocked(companion, 14) is False
    assert gd.is_skill_unlocked(companion, 28) is True

    # Stage 1 candidates for Druid Summon Spectre start with a persistent Act 1 Minion (Skeletal Sniper), NOT Summon Spectre!
    druid = gd.find_class("Druid")
    oracle = gd.find_ascendancy(druid, "Oracle")
    s1_cands = _candidate_leveling_skills(gd, druid, spectre, cp_lv14, ascendancy_name="Oracle")
    assert all(c.name != "Summon Spectre" for c in s1_cands)
    assert s1_cands[0].name in ("Skeletal Sniper", "Skeletal Arsonist")
    s2_cands = _candidate_leveling_skills(gd, druid, spectre, cp_lv28, prev_skill_name=s1_cands[0].name, ascendancy_name="Oracle")
    assert s2_cands[0].name == "Summon Spectre"

    # Verify site_exporter 6-stage roadmap for Summon Spectre pivots cleanly from Skeletal Sniper (Stage 1) -> Summon Spectre (Stage 2)
    dummy_entry = ArchiveEntry(
        archetype_key="Oracle::Summon Spectre",
        behavior_cell="b|m|t",
        class_id=druid.id,
        class_name="Druid",
        ascendancy_id=oracle.id,
        ascendancy_name="Oracle",
        main_skill="Summon Spectre",
        supports=["Feeding Frenzy II", "Minion Mastery"],
        spirit_gems=[],
        main_nodes=[],
        ascendancy_nodes=[],
        attribute_choices={},
        budget_tier="endgame",
        estimated_divines=50.0,
        pob_score=75.0,
        sim_combined=80.0,
        sim_bosser=80.0,
        sim_mapper=80.0,
        sim_tank=80.0,
        effective_dps=700_000.0,
        total_ehp=120_000.0,
        pinnacle_ttk=12.0,
        pinnacle_kill_rate=1.0,
        maps_per_hour=24.0,
        map_survival_rate=1.0,
        fitness=79.0,
    )
    roadmap = _build_leveling_roadmap(
        gd, druid, oracle, spectre, dummy_entry, "endgame",
        final_skills=[{"role": "main", "gems": [{"n": "Summon Spectre", "l": 20, "q": 20}]}],
    )
    assert roadmap[0]["skill"] in ("Skeletal Sniper", "Skeletal Arsonist", "Skeletal Frost Mage")
    assert roadmap[0]["unlockLabel"].startswith("Uncut Lv ")
    assert roadmap[1]["skill"] == "Summon Spectre"
    assert roadmap[1]["pivotedFrom"] == roadmap[0]["skill"]
    assert "Bind Spectre" in roadmap[1]["unlockLabel"] or "Lv 22" in roadmap[1]["unlockLabel"]

    # 2. Ascendancy-granted skills never unlock at Stage 1 (0 asc), and 3-pt Blood Mage Exsanguinate waits for Stage 3
    kelari = gd.find_gem("Kelari, the Tainted Sands")
    assert gd.is_skill_unlocked(kelari, cp_lv14.max_gem_req_level, ascendancy_name="Disciple of Varashta", max_asc_points=0) is False
    assert gd.is_skill_unlocked(kelari, cp_lv28.max_gem_req_level, ascendancy_name="Disciple of Varashta", max_asc_points=2) is True
    assert gd.skill_unlock_info(kelari, ascendancy_name="Disciple of Varashta").label == "Ascendancy"

    if "Exsanguinate" in gd.gems_by_name:
        exsang = gd.find_gem("Exsanguinate")
        assert gd.is_skill_unlocked(exsang, cp_lv14.max_gem_req_level, ascendancy_name="Blood Mage", max_asc_points=0) is False
        assert gd.is_skill_unlocked(exsang, cp_lv28.max_gem_req_level, ascendancy_name="Blood Mage", max_asc_points=2) is False
        assert gd.is_skill_unlocked(exsang, cp_lv45.max_gem_req_level, ascendancy_name="Blood Mage", max_asc_points=4) is True

    # 3. True Lv 1 weapon-innate Maul unlocks at Stage 1, while Unique-only Molten Crash (Lv 72 Fury of the King) waits for Lv 72+
    maul = gd.find_gem("Maul")
    assert gd.is_skill_unlocked(maul, 14) is True
    assert gd.skill_unlock_info(maul).label == "Innate"

    if "Molten Crash" in gd.gems_by_name:
        mc = gd.find_gem("Molten Crash")
        assert gd.is_skill_unlocked(mc, 14) is False
        assert gd.is_skill_unlocked(mc, 65) is False
        assert gd.is_skill_unlocked(mc, 80) is True
        assert "Unique" in gd.skill_unlock_info(mc).label
