"""End-to-end verification tests against real Headless Path of Building 2."""

from __future__ import annotations

import json
from pathlib import Path

from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import extract_all_data, load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.leveling import solve_leveling_progression
from poe2_engine.optimizer import run_endgame_optimization, save_optimization_outputs
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import decode_pob_code, encode_pob_code


def test_extract_and_load_game_data(tmp_path: Path) -> None:
    # Other workers load the shared cache while this test rewrites every file.
    res = extract_all_data(tmp_path)
    assert res["ok"] is True
    gd = load_game_data(tmp_path, auto_extract=False)
    assert len(gd.classes) >= 6
    assert len(gd.nodes) > 4000
    assert len(gd.active_gems) > 200
    assert len(gd.support_gems) > 200
    assert "Lightning Arrow" in gd.gems_by_name
    assert gd.gems_by_name["Lightning Arrow"].tier >= 1


def test_endgame_optimization_and_roundtrip_exports(tmp_path: Path) -> None:
    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)

    winners = run_endgame_optimization(
        game_data=gd,
        economy=econ,
        budget_name="league_start",
        top_n=3,
        screen_limit=6,
        refine_top_k=3,
        tree_iterations=8,
    )
    assert len(winners) == 3

    # Verify diversity (distinct ascendancy + skill pairs)
    pairs = {(w.ascendancy.name, w.main_gem.name) for w in winners}
    assert len(pairs) == 3

    for w in winners:
        assert w.evaluation.ok is True
        assert w.evaluation.stats.effective_dps > 0
        assert w.evaluation.stats.life + w.evaluation.stats.energy_shield > 500
        assert len(w.main_nodes) > 10
        assert w.pob_code
        # Verify PoB share code round-trip
        xml_roundtrip = decode_pob_code(w.pob_code)
        assert "<PathOfBuilding2>" in xml_roundtrip or "<PathOfBuilding>" in xml_roundtrip
        assert encode_pob_code(xml_roundtrip) == w.pob_code
        # Verify PoE2 native .build JSON export
        assert w.evaluation.poe2_build_json
        parsed = json.loads(w.evaluation.poe2_build_json)
        assert "skills" in parsed

    # Verify XML re-evaluation via PoBWorker
    worker = PoBWorker()
    try:
        re_eval = worker.evaluate_xml(winners[0].evaluation.pob_xml or "")
        assert re_eval.ok is True
        assert re_eval.stats.effective_dps > 0
    finally:
        worker.close()

    out_dir = save_optimization_outputs(winners, "league_start", out_dir=tmp_path)
    assert (out_dir / "report.md").exists()
    assert (out_dir / "summary.json").exists()


def test_leveling_progression_solver() -> None:
    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)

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


def test_boss_map_simulator_and_map_elites_training(tmp_path: Path) -> None:
    from poe2_engine.sim import simulate_build_suite
    from poe2_engine.trainer import train_on_simulator

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)

    archive_file = tmp_path / "archive.json"
    exp_file = tmp_path / "experience.jsonl"

    summary = train_on_simulator(
        game_data=gd,
        economy=econ,
        episodes=4,
        budget_name="league_start",
        top_n=3,
        tree_iterations=4,
        mode="seeded",
        archive_path=archive_file,
        experience_path=exp_file,
        out_dir=tmp_path,
    )
    assert summary.episodes_run == 4
    assert summary.total_archive_episodes == 4
    assert summary.cells_filled >= 1
    assert len(summary.top_elites) >= 1
    assert archive_file.exists()
    assert exp_file.exists()
    assert len(exp_file.read_text(encoding="utf-8").strip().splitlines()) == 4
    assert summary.export_dir is not None and (summary.export_dir / "report.md").exists()

    # Verify direct sim on an exported XML build
    xml_files = list(summary.export_dir.glob("*.xml"))
    assert xml_files
    w = PoBWorker()
    try:
        ev = w.evaluate_xml(xml_files[0].read_text(encoding="utf-8"))
        sim_rep = simulate_build_suite(ev, boss_runs=5, map_runs=3)
        assert sim_rep.pinnacle_boss.runs == 5  # one fight per rung
        assert sim_rep.t15_map.maps_per_hour > 0
        assert sim_rep.combined_sim_score >= 0
    finally:
        w.close()


def test_sustain_deflection_ssf_uniques_and_weapon_sets(tmp_path: Path) -> None:
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict, _pick_spirit_gems
    from poe2_engine.tree_optimizer import optimize_passive_tree, optimize_weapon_set_split
    from poe2_engine.uniques import rank_candidate_uniques

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)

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
    spirits = _pick_spirit_gems(gd, la_gem, max_spirit=180, defense_profile=gear.defense_profile)
    spirit_names = {g.name for g in spirits}
    assert "Ghost Dance" in spirit_names or "Wind Dancer" in spirit_names

    w = PoBWorker()
    try:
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
    finally:
        w.close()


def test_parallel_map_elites_training(tmp_path: Path) -> None:
    from poe2_engine.trainer import train_on_simulator

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)

    archive_file = tmp_path / "parallel_archive.json"
    exp_file = tmp_path / "parallel_exp.jsonl"

    summary = train_on_simulator(
        game_data=gd,
        economy=econ,
        episodes=4,
        budget_name="ssf",
        top_n=3,
        tree_iterations=3,
        mode="seeded",
        workers=2,
        archive_path=archive_file,
        experience_path=exp_file,
        out_dir=tmp_path,
    )
    assert summary.episodes_run == 4
    assert summary.workers_used == 2
    assert summary.total_archive_episodes == 4
    assert len(summary.top_elites) >= 1
    # SSF guarantee: zero equipped uniques across all elites
    for _, elite in summary.top_elites:
        assert elite.equipped_uniques == []
        assert elite.estimated_divines == 0.0
    assert summary.export_dir is not None and (summary.export_dir / "report.md").exists()


def test_per_tier_archives_and_multi_category_search(tmp_path: Path) -> None:
    from poe2_engine.trainer import (
        ArchiveEntry,
        MAPElitesArchive,
        archive_path_for_budget,
        query_multi_category_elites,
        save_multi_category_report,
    )

    def _entry(asc: str, skill: str, tier: str, bosser: float, mapper: float, tank: float, pob: float, dps: float) -> ArchiveEntry:
        return ArchiveEntry(
            verified=True,
            archetype_key=f"{asc}::{skill}",
            behavior_cell="boss_mid|map_fast|tank_mid",
            class_id=2,
            class_name="Ranger",
            ascendancy_id=1,
            ascendancy_name=asc,
            main_skill=skill,
            supports=["Rapid Attacks II"],
            spirit_gems=["Ghost Dance"],
            main_nodes=[1, 2],
            ascendancy_nodes=[3],
            attribute_choices={},
            budget_tier=tier,
            estimated_divines=1.5 if tier == "league_start" else 90.0,
            pob_score=pob,
            sim_combined=0.42 * bosser + 0.38 * mapper + 0.20 * tank,
            sim_bosser=bosser,
            sim_mapper=mapper,
            sim_tank=tank,
            effective_dps=dps,
            total_ehp=20000.0,
            pinnacle_ttk=45.0,
            pinnacle_kill_rate=0.8,
            maps_per_hour=19.0,
            map_survival_rate=1.0,
            fitness=0.45 * pob + 0.55 * (0.42 * bosser + 0.38 * mapper + 0.20 * tank),
        )

    ls_arch = MAPElitesArchive(path=archive_path_for_budget("league_start", tmp_path))
    eg_arch = MAPElitesArchive(path=archive_path_for_budget("endgame", tmp_path))

    # Archetype A excels at BOTH league_start & endgame for mapping+bossing
    ls_arch.record(_entry("Deadeye", "Lightning Arrow", "league_start", 68.0, 82.0, 70.0, 55.0, 60000.0))
    eg_arch.record(_entry("Deadeye", "Lightning Arrow", "endgame", 85.0, 92.0, 80.0, 75.0, 320000.0))

    # Archetype B is great in endgame ONLY, terrible in league_start
    ls_arch.record(_entry("Stormweaver", "Spark", "league_start", 18.0, 22.0, 35.0, 15.0, 8000.0))
    eg_arch.record(_entry("Stormweaver", "Spark", "endgame", 90.0, 94.0, 82.0, 80.0, 410000.0))

    # Archetype C is tanky & solid in both
    ls_arch.record(_entry("Infernalist", "Detonate Dead", "league_start", 75.0, 64.0, 88.0, 60.0, 75000.0))
    eg_arch.record(_entry("Infernalist", "Detonate Dead", "endgame", 88.0, 72.0, 92.0, 72.0, 290000.0))

    ls_arch.save()
    eg_arch.save()

    # Cross-tier query: league_start + high_budget (alias for endgame) with mapping + bossing goals!
    matches = query_multi_category_elites(
        budgets="league_start,high_budget",
        goals="mapping,bossing",
        top_n=3,
        match_mode="all",
        cache_dir=tmp_path,
    )
    assert len(matches) == 3
    assert matches[0].archetype_key == "Deadeye::Lightning Arrow"
    assert set(matches[0].budgets_matched) == {"league_start", "endgame"}
    # Stormweaver Spark should rank below both Deadeye & Infernalist because of its weak league_start
    assert matches[-1].archetype_key == "Stormweaver::Spark"

    # Union mode query: best tanky bosser from either tier
    union_matches = query_multi_category_elites(
        budgets="league_start,endgame",
        goals="bossing,tank",
        top_n=2,
        match_mode="any",
        cache_dir=tmp_path,
    )
    assert len(union_matches) == 2
    assert union_matches[0].archetype_key == "Infernalist::Detonate Dead"

    rep_dir = save_multi_category_report(
        matches, budgets_label="league_start,endgame", goals_label="mapping,bossing", out_dir=tmp_path
    )
    assert (rep_dir / "report.md").exists()
    assert (rep_dir / "summary.json").exists()


def test_endgame_scaling_curses_crit_runes_jewels_anoint_and_seeds() -> None:
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import DEFAULT_SKILL_SEEDS, _build_spec_dict, _pick_spirit_gems, _pick_utility_skill_groups

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)

    # Verify 0.5 S-tier skill seeds are present
    assert "Whirling Assault" in DEFAULT_SKILL_SEEDS["Monk"]
    assert "Spark" in DEFAULT_SKILL_SEEDS["Witch"]

    witch = gd.find_class("Witch")
    bm = gd.find_ascendancy(witch, "Blood Mage")
    spark = gd.find_gem("Spark")
    gear = synthesize_gear_plan(gd, spark, tier_name="endgame", char_level=95, economy=econ)
    assert gear.anoint_notable != ""
    assert gear.jewel_raw != ""
    assert any("Rune:" in it["raw"] for it in gear.items)
    assert any("Allocates " in it["raw"] for it in gear.items)

    spirits = _pick_spirit_gems(gd, spark, max_spirit=190, defense_profile=gear.defense_profile)
    utilities = _pick_utility_skill_groups(gd, spark, gem_level=20, gem_quality=20)
    assert any("Elemental Weakness" in g["label"] for g in utilities)

    w = PoBWorker()
    try:
        ev_no_util = w.evaluate_spec(_build_spec_dict(
            witch, bm, 95, spark, [], spirits, gear, [], {}, 20, 20, HONEST_BOSS_CONFIG,
        ))
        ev_with_util = w.evaluate_spec(_build_spec_dict(
            witch, bm, 95, spark, [], spirits, gear, [], {}, 20, 20, HONEST_BOSS_CONFIG,
            utility_groups=utilities,
        ))
        assert ev_no_util.ok and ev_with_util.ok
        # Curses + Sigil of Power + Archmage (enableGlobal1/2) must substantially boost real PoB2 DPS!
        assert ev_with_util.stats.effective_dps > ev_no_util.stats.effective_dps * 1.4
        # Crit gear must elevate crit multiplier well above base 2.0 (bare 0-node Spark gear = 2.62x with the rolls of this budget)
        assert ev_with_util.stats.crit_multiplier > 2.55
    finally:
        w.close()


def test_mechanical_audit_minion_counts_earned_config_and_pob_diff() -> None:
    from poe2_engine.audit import audit_reference_pob, run_engine_mechanical_audit

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)

    rep = run_engine_mechanical_audit(gd, econ)
    assert rep.tree_version
    status_by_sub = {c.subsystem: c.status for c in rep.checks}
    # Core new mechanics must all PASS live PoB2 introspection!
    assert any("Ring 3" in k and v == "PASS" for k, v in status_by_sub.items())
    assert any("Catalysts" in k and v == "PASS" for k, v in status_by_sub.items())
    assert any("Spirit Skill Support" in k and v == "PASS" for k, v in status_by_sub.items())
    assert any("Dynamic Minion Counts" in k and v == "PASS" for k, v in status_by_sub.items())
    assert any("Earned Combat Conditions" in k and v == "PASS" for k, v in status_by_sub.items())
    assert any("Hollow Palm" in k and v == "PASS" for k, v in status_by_sub.items())
    assert any("Meta-Trigger Loops" in k and v == "PASS" for k, v in status_by_sub.items())
    assert all(c.status == "PASS" for c in rep.checks)
    assert rep.sample_builds["Infernalist::Skeletal Arsonist"]["count"] >= 6
    assert rep.sample_builds["Infernalist::Skeletal Arsonist"]["dps"] > 15_000
    coc_sample = rep.sample_builds["Stormweaver::Cast on Critical"]
    if coc_sample.get("skill_trigger_rate", 0.0) > 0.0:
        assert coc_sample["dps"] > 2_000
    else:
        assert coc_sample["dps"] > 30_000

    # Verify audit_reference_pob works cleanly on a real exported XML build
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict, _pick_spirit_gems, _pick_utility_skill_groups, infer_earned_config

    ranger = gd.find_class("Ranger")
    de = gd.find_ascendancy(ranger, "Deadeye")
    gem = gd.find_gem("Ice Shot")
    gear = synthesize_gear_plan(gd, gem, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Deadeye")
    sp = _pick_spirit_gems(gd, gem, max_spirit=190, defense_profile=gear.defense_profile)
    ut = _pick_utility_skill_groups(gd, gem, gem_level=20, gem_quality=20)
    cfg = infer_earned_config(HONEST_BOSS_CONFIG, gem, sp, ut)
    w = PoBWorker()
    try:
        ev = w.evaluate_spec(_build_spec_dict(
            ranger, de, 95, gem, gd.get_compatible_supports(gem, limit=5)[:5], sp, gear,
            [], {}, 20, 20, cfg, include_exports=True, utility_groups=ut, game_data=gd,
        ))
        assert ev.ok and ev.pob_xml
    finally:
        w.close()

    diff = audit_reference_pob(ev.pob_xml, budget_tier="endgame")
    assert diff.reference_ascendancy == "Deadeye"
    assert diff.reference_skill == "Ice Shot"
    assert diff.potential_padding_flags == []


def test_day0_all_skills_factorized_bandit_and_tree_crossover(tmp_path: Path) -> None:
    import random
    import networkx as nx

    from poe2_engine.optimizer import enumerate_archetypes
    from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive, train_on_simulator
    from poe2_engine.tree_optimizer import (
        _keywords_for_skill,
        build_initial_connected_tree,
        crossover_passive_trees,
    )

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)

    # 1. Unrestricted patch-agnostic skill catalog
    archs = enumerate_archetypes(gd, all_skills=True)
    distinct_skills = {g.name for _, _, g in archs}
    assert len(distinct_skills) >= 140
    assert len(archs) >= 2500
    # Includes real endgame archetypes (Meta-Triggers, Minions, Shapeshift, Off-Meta Spells/Totems)
    for must_have in ("Cast on Critical", "Skeletal Arsonist", "Maul", "Plasma Blast", "Dark Effigy", "Whirling Assault"):
        assert must_have in distinct_skills
    # Excludes tier==0 internal/monster gems and pure utility/curse/mark/aura gems (Concoctions appear ONLY on Pathfinder!)
    # A Curse can be one since the toads of Doedre's Undoing are proven, see tests/test_toads.py.
    for must_exclude in ("Sniper's Mark", "Ghost Dance", "Pain Offering", "Cast on Block"):
        assert must_exclude not in distinct_skills
    assert sum(1 for _, a, g in archs if g.name == "Acidic Concoction") <= 1

    # 2. Factorized Skill x Ascendancy UCB1 cross-breeds breakout skill + breakout ascendancy
    arch = MAPElitesArchive(path=tmp_path / "bandit.json")
    ascs = [f"Asc{i}" for i in range(12)]
    skills = [f"Skill{j}" for j in range(30)]
    all_keys = [f"{a}::{s}" for s in skills for a in ascs]  # 360 > 250 triggers factorized mode
    # Seed all 30 skills once at mediocre baseline, except Skill0 (breakout on Asc0) & Asc5 (strong on Skill1)
    for idx, s in enumerate(skills):
        a = ascs[idx % len(ascs)]
        k = f"{a}::{s}"
        arch.arm_pulls[k] = 1
        arch.arm_reward_sum[k] = 35.0
        arch.total_episodes += 1
    arch.arm_reward_sum["Asc0::Skill0"] = 95.0
    arch.arm_pulls["Asc5::Skill1"] = 1
    arch.arm_reward_sum["Asc5::Skill1"] = 90.0
    arch.total_episodes += 1

    wave = arch.select_batch_ucb1(all_keys, batch_size=6, rng=random.Random(7))
    assert "Asc5::Skill0" in wave  # Immediately cross-breeds breakout Skill0 with breakout Asc5!

    # 3. Connected Tree Crossover preserves connectivity, budget, and protected Hollow Palm node
    monk = gd.find_class("Monk")
    wa = gd.find_gem("Whirling Assault")
    kws = _keywords_for_skill(wa, "Unarmed", "es_hybrid")
    g = gd.main_graph
    root = monk.start_node_id
    hp_path = [n for n in nx.shortest_path(g, root, 64601) if n != root]
    tree_a = build_initial_connected_tree(gd, monk, 60, kws, seed_nodes=hp_path)
    tree_b = build_initial_connected_tree(gd, monk, 60, _keywords_for_skill(gd.find_gem("Spark"), "Wand", "es_hybrid"))
    child = crossover_passive_trees(
        g, root, tree_a, tree_b, max_passives=60, rng=random.Random(123),
        keywords=kws, nodes_meta=gd.nodes, protected=set(hp_path),
    )
    assert 20 <= len(child) <= 60
    assert 64601 in child
    sub = g.subgraph({root} | set(child))
    assert nx.is_connected(sub)

    # 4. End-to-end Day-0 unrestricted from_zero + crossover training smoke test
    summary = train_on_simulator(
        game_data=gd,
        economy=econ,
        episodes=4,
        budget_name="league_start",
        top_n=3,
        tree_iterations=6,
        mode="from_zero",
        all_skills=True,
        enable_crossover=True,
        workers=2,
        archive_path=tmp_path / "day0_arch.json",
        experience_path=tmp_path / "day0_exp.jsonl",
        out_dir=tmp_path,
    )
    assert summary.episodes_run == 4
    # Two workers finish in any order, and the next pick depends on what is known by then, so one pair may repeat.
    assert 3 <= summary.archetypes_explored <= 4
    assert len(summary.top_elites) >= 1


def test_deflection_scoring_patch10_neutrality_defense_override_and_unique_skills(tmp_path: Path) -> None:
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _compute_main_skill_count
    from poe2_engine.pob_runtime import BuildStats, EvaluationResult
    from poe2_engine.scoring import score_evaluation

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)
    tier = BUDGET_TIERS["endgame"]

    # 1. Deflection-aware Max Hit scoring rewards Evasion+Deflection fairly vs 0% Deflect glass cannon
    twister = gd.find_gem("Twister")
    base_raw = {
        "effectiveDPS": 600_000.0, "combinedDPS": 600_000.0, "totalDPS": 600_000.0, "life": 3400.0, "energyShield": 400.0,
        "totalEHP": 35_000.0, "physMaxHit": 3200.0, "minEleMaxHit": 11_000.0, "fireMaxHit": 11_000.0, "coldMaxHit": 11_000.0,
        "lightningMaxHit": 11_000.0, "chaosMaxHit": 10_000.0,
        "fireRes": 75.0, "coldRes": 75.0, "lightningRes": 75.0, "chaosRes": 75.0,
        "spirit": 200.0, "spiritUnreserved": 20.0, "str": 150.0, "dex": 200.0, "int": 150.0,
        "reqStr": 100.0, "reqDex": 150.0, "reqInt": 100.0, "moveSpeedMod": 1.3, "speed": 3.5,
        "manaRegen": 80.0, "manaCost": 20.0, "lifeRegen": 50.0, "lifeLeechRate": 400.0,
        "deflectEffect": 40.0,
    }
    ev_meta = dict(character_level=95, class_name="Huntress", ascendancy_name="Ritualist", main_skill_name="Twister", used_passives=100, used_ascendancy=8)
    ev_glass = EvaluationResult(ok=True, stats=BuildStats.from_dict({**base_raw, "evadeChance": 0.0, "deflectChance": 0.0}), **ev_meta)
    ev_defl = EvaluationResult(ok=True, stats=BuildStats.from_dict({**base_raw, "evadeChance": 72.0, "deflectChance": 60.0}), **ev_meta)
    sc_glass = score_evaluation(ev_glass, tier, twister, 70.0)
    sc_defl = score_evaluation(ev_defl, tier, twister, 70.0)
    assert sc_defl.overall > sc_glass.overall
    assert sc_defl.defense_score > sc_glass.defense_score

    # 2. Patch 1.0 auto-disables hardcoded 0.5 overlaps while keeping Spirit Minions active
    arsonist = gd.find_gem("Skeletal Arsonist")
    assert _compute_main_skill_count(twister, [], tree_version="0_5", strict_single_hit=False) == 5
    assert _compute_main_skill_count(twister, [], tree_version="1_0", strict_single_hit=False) == 1
    assert _compute_main_skill_count(twister, [], tree_version="0_5", strict_single_hit=True) == 1
    assert _compute_main_skill_count(arsonist, [], estimated_spirit=260, tree_version="1_0", strict_single_hit=True) >= 4

    # 3. Searchable Defense Profile override (CI/ES Deadeye Bow) + Structural Relative Rare Cost
    ice_shot = gd.find_gem("Ice Shot")
    g_es_bow = synthesize_gear_plan(gd, ice_shot, tier_name="endgame", char_level=95, economy=econ, defense_profile_override="es_hybrid")
    assert g_es_bow.defense_profile == "es_hybrid"
    assert any("Energy Shield" in it["raw"] for it in g_es_bow.items if it["slot"] == "Body Armour")

    g_unarmed = synthesize_gear_plan(gd, gd.find_gem("Whirling Assault"), tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Martial Artist")
    g_ritualist = synthesize_gear_plan(gd, twister, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Ritualist")
    g_ssf = synthesize_gear_plan(gd, twister, tier_name="ssf", char_level=92, economy=econ, ascendancy_name="Ritualist")
    assert g_unarmed.estimated_divines < g_ritualist.estimated_divines
    assert g_ssf.estimated_divines == 0.0


def test_importable_poe2_guide_and_unified_pob_xml(tmp_path: Path) -> None:
    import xml.etree.ElementTree as ET
    from poe2_engine.leveling import save_leveling_report, solve_leveling_progression

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)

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


def test_mcp_server_tools_and_setup_status(tmp_path: Path) -> None:
    from poe2_engine.mcp_server import (
        create_mcp_server,
        poe2_best_builds,
        poe2_discovery_status,
        poe2_engine_status,
        poe2_evaluate_pob,
    )

    # 1. Verify status helper & MCP server creation
    st = poe2_engine_status()
    assert st["pob2_ready"] is True
    assert st["cache_ready"] is True
    assert st["tree_version"]

    server = create_mcp_server()
    assert server is not None

    # 2. Verify discovery status returns cleanly
    ds = poe2_discovery_status()
    assert ds["ok"] is True

    # 3. Verify best builds MCP tool works on trained archive (if present)
    res_best = poe2_best_builds(budgets="endgame", goals="all_rounder", top_n=3, unique_skills=True)
    assert res_best["ok"] is True

    # 4. Verify isolated stdio-safe PoB2 worker evaluates a real XML cleanly without corrupting stdout
    xml_candidates = sorted(
        (Path(st["project_root"]) / "data" / "output").rglob("*.xml"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if xml_candidates:
        ev = poe2_evaluate_pob(str(xml_candidates[0]))
        assert ev["ok"] is True
        assert ev["stats"]["effective_dps"] > 0


def test_mechanical_prerequisites_ranged_supports_and_boss_cadence() -> None:
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import (
        _pick_utility_skill_groups,
        infer_earned_config,
        is_viable_main_skill,
        optimize_support_gems,
    )
    from poe2_engine.scoring import realized_cycle_dps_multiplier as _skill_boss_uptime_factor

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)

    # 1. Exclude Cull-only / Corpse-only charge generators and Glory/Combo conditional finishers from standalone sweep
    for excluded in ("Profane Ritual", "Cull The Weak", "Killing Palm", "Devour", "Hammer of the Gods", "Tempest Bell"):
        assert is_viable_main_skill(gd.find_gem(excluded)) is False
    for included in ("Spark", "Twister", "Lightning Arrow", "Detonate Dead", "Arc", "Skeletal Arsonist"):
        assert is_viable_main_skill(gd.find_gem(included)) is True

    # 2. Automatic mechanical trigger enablers (Ball Lightning for Lightning Warp, Unearth for Detonate Dead)
    lw_util = _pick_utility_skill_groups(gd, gd.find_gem("Lightning Warp"))
    assert any("Ball Lightning" in g["label"] for g in lw_util)
    dd_util = _pick_utility_skill_groups(gd, gd.find_gem("Detonate Dead"))
    assert any("Unearth" in g["label"] for g in dd_util)

    # 3. Exact PoE2 cycle-time DPS physics distinguishes 1-button vs 2-button / expiry-gated skills
    assert _skill_boss_uptime_factor(gd.find_gem("Spark"), 2.0) == 1.0
    assert _skill_boss_uptime_factor(gd.find_gem("Lightning Arrow"), 2.5) == 1.0
    assert 0.30 <= _skill_boss_uptime_factor(gd.find_gem("Lightning Warp"), 2.0) <= 0.35   # 0.5 / (1.0 + 0.5) = 0.333x
    assert _skill_boss_uptime_factor(gd.find_gem("Hexblast"), 2.0) <= 0.16                 # 50% curse expiry + activation delay
    assert 0.43 <= _skill_boss_uptime_factor(gd.find_gem("Detonate Dead"), 2.0) <= 0.48    # 0.80 / (0.95 + 0.80) = 0.457x
    assert _skill_boss_uptime_factor(gd.find_gem("Hammer of the Gods"), 1.0) <= 0.40       # Glory-gated conditional

    # 4. Ranged Bow skill (Rain of Arrows) never equips Close Combat or Spear-only Caltrops, and sets enemyDistance
    roa = gd.find_gem("Rain of Arrows")
    cfg = infer_earned_config(HONEST_BOSS_CONFIG, roa, [], [])
    assert cfg.get("enemyDistance", 0) >= 20
    ranger = gd.find_class("Ranger")
    de = gd.find_ascendancy(ranger, "Deadeye")
    gear = synthesize_gear_plan(gd, roa, tier_name="endgame", char_level=95, economy=econ)
    w = PoBWorker()
    try:
        sups, _ = optimize_support_gems(
            w, gd, ranger, de, 95, roa, [], gear, [], {}, BUDGET_TIERS["endgame"], max_supports=5, config=cfg
        )
    finally:
        w.close()
    sup_names = {s.name.lower() for s in sups}
    assert not any("close combat" in n for n in sup_names)
    assert not any("caltrops" in n for n in sup_names)


def test_synergy_graph_ascendancy_skills_affinity_and_one_button(tmp_path: Path) -> None:
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.mcp_server import poe2_best_builds, poe2_list_combos
    from poe2_engine.optimizer import (
        _compute_main_skill_count,
        _pick_utility_skill_groups,
        enumerate_archetypes,
        infer_earned_config,
    )
    from poe2_engine.synergy import (
        compute_skill_ascendancy_affinity,
        extract_ascendancy_granted_skills,
        get_synergy_graph,
        is_one_button_skill,
        required_ascendancy_node_for_skill,
    )
    from poe2_engine.trainer import archive_path_for_budget, train_on_simulator
    from poe2_engine.tree_optimizer import choose_ascendancy_nodes

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)
    sg = get_synergy_graph(gd)

    # 1. Producer -> Consumer graph discovers real PoE2 combos live from gem metadata
    la_pair = sg.resolve_combo_partner(gd.find_gem("Lightning Arrow"))
    assert la_pair is not None and la_pair.partner_skill == "Lightning Rod"
    assert la_pair.include_partner_in_full_dps is False and la_pair.rotation_dps_mult < 0.90, "one bow fires both"

    is_pair = sg.resolve_combo_partner(gd.find_gem("Ice Strike"))
    assert is_pair is not None and is_pair.partner_skill == "Tempest Bell"
    assert is_pair.include_partner_in_full_dps is True

    arc_pair = sg.resolve_combo_partner(gd.find_gem("Arc"))
    assert arc_pair is not None and arc_pair.partner_skill == "Orb of Storms"
    assert arc_pair.earned_config.get("arcLightningInfused") is True
    assert arc_pair.include_partner_in_full_dps is False

    ent_pair = sg.resolve_combo_partner(gd.find_gem("Entangle"))
    assert ent_pair is not None and ent_pair.partner_skill == "Thunderstorm"
    assert ent_pair.mechanic == "drenched_plant"

    # 2. Ascendancy-granted main skills parsed from tree.json & exclusively bound to granting ascendancy
    granted = extract_ascendancy_granted_skills(gd)
    assert ("Disciple of Varashta", "Kelari, the Tainted Sands") in granted
    assert ("Pathfinder", "Explosive Concoction") in granted
    req_nid = required_ascendancy_node_for_skill(gd, "Disciple of Varashta", "Kelari, the Tainted Sands")
    assert req_nid is not None

    sorc = gd.find_class("Sorceress")
    varashta = gd.find_ascendancy(sorc, "Disciple of Varashta")
    asc_nodes = choose_ascendancy_nodes(gd, varashta, max_points=8, keywords=[], required_node_id=req_nid)
    assert req_nid in asc_nodes

    all_pairs = enumerate_archetypes(gd, all_skills=True)
    kelari_ascs = {asc.name for _, asc, gem in all_pairs if gem.name == "Kelari, the Tainted Sands"}
    assert kelari_ascs == {"Disciple of Varashta"}

    # 3. Data-driven affinity scorer ranks natural-home ascendancies at top without hardcoded lists
    ranger = gd.find_class("Ranger")
    deadeye = gd.find_ascendancy(ranger, "Deadeye")
    witch = gd.find_class("Witch")
    infernalist = gd.find_ascendancy(witch, "Infernalist")
    assert compute_skill_ascendancy_affinity(gd.find_gem("Ice Shot"), deadeye, ranger, gd) > compute_skill_ascendancy_affinity(gd.find_gem("Ice Shot"), infernalist, witch, gd)
    assert compute_skill_ascendancy_affinity(gd.find_gem("Skeletal Arsonist"), infernalist, witch, gd) > compute_skill_ascendancy_affinity(gd.find_gem("Skeletal Arsonist"), deadeye, ranger, gd)
    assert compute_skill_ascendancy_affinity(gd.find_gem("Kelari, the Tainted Sands"), varashta, sorc, gd) == 100.0
    assert compute_skill_ascendancy_affinity(gd.find_gem("Kelari, the Tainted Sands"), deadeye, ranger, gd) == -100.0

    # 4. One-Button / Lazy Build mode strips manual active buttons & uses passive Blasphemy aura
    for bad_1b in ("Hexblast", "Detonate Dead", "Lightning Warp", "Living Bomb", "Tempest Bell"):
        assert is_one_button_skill(gd.find_gem(bad_1b))[0] is False
    for good_1b in ("Ice Shot", "Bone Cage", "Skeletal Arsonist", "Cast on Critical", "Kelari, the Tainted Sands"):
        assert is_one_button_skill(gd.find_gem(good_1b))[0] is True

    twister = gd.find_gem("Twister")
    assert _compute_main_skill_count(twister, [], tree_version="0_5", one_button=True) == 1
    assert sg.resolve_combo_partner(twister, one_button=True) is None
    u_1b = _pick_utility_skill_groups(gd, gd.find_gem("Bone Cage"), one_button=True, spirit_gems=[], max_spirit=190)
    assert len(u_1b) == 1 and "Blasphemy" in u_1b[0]["label"]
    cfg_1b = infer_earned_config(HONEST_BOSS_CONFIG, twister, [], u_1b, one_button=True)
    assert "whirlwindStages" not in cfg_1b

    # 5. End-to-end 1-button training writes separate *_one_button.json archive & MCP tools succeed
    p_1b = archive_path_for_budget("endgame", tmp_path, one_button=True)
    assert p_1b.name == "map_elites_endgame_one_button.json"
    summary = train_on_simulator(
        game_data=gd,
        economy=econ,
        episodes=1,
        budget_name="endgame",
        top_n=1,
        tree_iterations=3,
        class_filter="Ranger",
        ascendancy_filter="Deadeye",
        skill_filter="Ice Shot",
        one_button=True,
        workers=1,
        cache_dir=tmp_path,
        out_dir=tmp_path / "out",
    )
    assert summary.episodes_run == 1 and p_1b.exists()
    ent = summary.top_elites[0][1]
    assert ent.one_button is True and ent.button_count == 1 and ent.effective_dps > 0

    res_combos = poe2_list_combos(skill_filter="Lightning", limit=10)
    assert res_combos["ok"] is True and res_combos["combo_count"] >= 1
    res_1b_best = poe2_best_builds(budgets="endgame", goals="all_rounder", top_n=5, one_button=True)
    assert res_1b_best["ok"] is True


def test_adaptive_stagnation_damping_cools_only_plateaued_builds(tmp_path: Path) -> None:
    from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive

    arch = MAPElitesArchive(path=tmp_path / "stagnation.json")

    def _mk(asc: str, sk: str, fit: float) -> ArchiveEntry:
        return ArchiveEntry(
            verified=True,
            archetype_key=f"{asc}::{sk}",
            behavior_cell="boss_fast|map_fast|tank_high",
            class_id=1, class_name="Witch", ascendancy_id=1, ascendancy_name=asc,
            main_skill=sk, supports=[], spirit_gems=[], main_nodes=[], ascendancy_nodes=[],
            attribute_choices={}, budget_tier="endgame", estimated_divines=50.0,
            pob_score=fit, sim_combined=fit, sim_bosser=fit, sim_mapper=fit, sim_tank=fit,
            effective_dps=200_000.0, total_ehp=30_000.0, pinnacle_ttk=20.0, pinnacle_kill_rate=0.9,
            maps_per_hour=20.0, map_survival_rate=1.0, fitness=fit,
        )

    # Bone Cage hits 57.0 on pull #1, then stalls for 6 dead pulls with no improvement
    arch.record(_mk("Blood Mage", "Bone Cage", 57.0))
    assert arch.arm_stale_pulls["Blood Mage::Bone Cage"] == 0
    assert arch.skill_stale_pulls["Bone Cage"] == 0
    for _ in range(6):
        arch.record(_mk("Blood Mage", "Bone Cage", 56.5))
    assert arch.arm_stale_pulls["Blood Mage::Bone Cage"] == 6
    assert arch.skill_stale_pulls["Bone Cage"] == 6

    # Arc is actively climbing (48 -> 53) so its stale counters stay 0
    arch.record(_mk("Blood Mage", "Arc", 48.0))
    arch.record(_mk("Blood Mage", "Arc", 53.0))
    assert arch.arm_stale_pulls["Blood Mage::Arc"] == 0
    assert arch.skill_stale_pulls["Arc"] == 0

    # UCB1 must now prefer actively climbing Arc over plateaued Bone Cage
    picked = arch.select_arm_ucb1(["Blood Mage::Bone Cage", "Blood Mage::Arc"])
    assert picked == "Blood Mage::Arc"

    # If Bone Cage finds a genuine breakthrough (60.0), its stale counters reset immediately to 0!
    arch.record(_mk("Blood Mage", "Bone Cage", 60.0))
    assert arch.arm_stale_pulls["Blood Mage::Bone Cage"] == 0
    assert arch.skill_stale_pulls["Bone Cage"] == 0


def test_web_ui_endpoints_and_html() -> None:
    from starlette.testclient import TestClient
    from poe2_engine.web_ui import create_web_app

    client = TestClient(create_web_app())
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "PoE2 Build Engine" in r_home.text and "Live Evolution Arena" in r_home.text

    r_boot = client.get("/api/bootstrap")
    assert r_boot.status_code == 200
    boot = r_boot.json()
    assert boot["ok"] is True
    assert len(boot["classes"]) >= 8
    assert len(boot["skills"]) >= 140

    r_lb = client.get("/api/leaderboard?budgets=endgame&goals=all_rounder&top=5&unique_skills=true")
    assert r_lb.status_code == 200
    assert r_lb.json()["ok"] is True

    r_combos = client.get("/api/combos?skill=Lightning")
    assert r_combos.status_code == 200
    cj = r_combos.json()
    assert cj["ok"] is True and len(cj["combos"]) >= 1 and len(cj["ascendancy_skills"]) >= 10


def test_v030_offense_axis_minion_levels_and_set2_clear_skill(tmp_path: Path) -> None:
    from poe2_engine.gear import eligible_offense_profiles, synthesize_gear_plan
    from poe2_engine.pob_runtime import BuildStats
    from poe2_engine.sim import simulate_map_run
    from poe2_engine.synergy import is_slow_boss_nuke, resolve_clear_skill
    from poe2_engine.trainer import train_on_simulator

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)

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


def test_playstyles_and_map_clear_physics(tmp_path: Path) -> None:
    from starlette.testclient import TestClient
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.pob_runtime import BuildStats, EvaluationResult
    from poe2_engine.scoring import normalize_playstyle, score_evaluation
    from poe2_engine.sim import simulate_build_suite, simulate_map_run
    from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive, archive_path_for_budget, query_multi_category_elites
    from poe2_engine.web_ui import create_web_app

    gd = load_game_data(CACHE_DIR, auto_extract=True)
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
    assert rep_zoom.maps_per_hour > rep_bare.maps_per_hour + 4.0
    assert rep_zoom.map_score > rep_bare.map_score + 4.0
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


def test_stagger_delayed_damage_and_patch_special_case_scanner() -> None:
    from poe2_engine.audit import scan_patch_special_cases
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict
    from poe2_engine.pob_runtime import BuildStats, PoBWorker
    from poe2_engine.sim import simulate_boss_encounter

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)

    # 1. Patch special-case scanner automatically detects stagger, dodge/flask restrictions, and watchlist
    scan = scan_patch_special_cases(gd)
    assert "Chronomancer: Phased Form" in scan["auto_modeled_stagger"]
    assert "Blood Mage: Grasping Wounds" in scan["auto_modeled_stagger"]
    assert any(
        k in scan["auto_modeled_restrictions"]
        for k in ("Keystone: Bulwark", "Keystone: Unwavering Stance")
    )
    assert "Keystone: Vaal Pact" in scan["auto_modeled_restrictions"]
    assert "Keystone: Eternal Youth" in scan["patch_watchlist"]

    # 2. Live PoB2 bridge parses Phased Form's 30% / 4s delayed hit directly from allocated node text
    from poe2_engine.tree_optimizer import choose_ascendancy_nodes

    sorc = gd.find_class("Sorceress")
    chrono = gd.find_ascendancy(sorc, "Chronomancer")
    phased_nid = next(
        nid for nid, meta in gd.nodes.items()
        if meta.get("ascendancyName") == "Chronomancer" and meta.get("name") == "Phased Form"
    )
    asc_nodes = choose_ascendancy_nodes(gd, chrono, max_points=8, keywords=[], required_node_id=phased_nid)
    gem = gd.find_gem("Bone Cage")
    gear = synthesize_gear_plan(gd, gem, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Chronomancer")
    w = PoBWorker()
    try:
        ev = w.evaluate_spec(_build_spec_dict(
            sorc, chrono, 95, gem, [], [], gear, asc_nodes, {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd
        ))
    finally:
        w.close()
    assert ev.ok and ev.used_ascendancy >= 2
    assert ev.stats.stagger_delay_pct == 30.0
    assert ev.stats.stagger_delay_seconds == 4.0
    assert ev.stats.stagger_is_dot is False

    # 3. Simulator enforces delayed echo hit (eliminating free permanent 30% DR) and keystone downsides
    base_kwargs = dict(
        effectiveDPS=120_000.0, combinedDPS=120_000.0, totalDPS=120_000.0,
        life=2500.0, energyShield=1500.0, totalEHP=22_000.0,
        physMaxHit=8500.0, minEleMaxHit=24_000.0, chaosMaxHit=12_000.0,
        moveSpeedMod=1.20, speed=2.0, lifeRegen=80.0, esRechargeRate=400.0, esRechargeDelay=3.0,
    )
    st_fake_free_dr = BuildStats.from_dict(base_kwargs)
    st_honest_stagger = BuildStats.from_dict({**base_kwargs, "staggerDelayPct": 30.0, "staggerDelaySeconds": 4.0})
    st_no_dodge = BuildStats.from_dict({**base_kwargs, "cannotDodgeRoll": True, "noLifeFlaskRecovery": True})

    r_free = simulate_boss_encounter(st_fake_free_dr, "pinnacle_boss", runs=20, seed=123, main_gem=gem)
    r_stagger = simulate_boss_encounter(st_honest_stagger, "pinnacle_boss", runs=20, seed=123, main_gem=gem)
    r_nododge = simulate_boss_encounter(st_no_dodge, "pinnacle_boss", runs=20, seed=123, main_gem=gem)
    assert r_stagger.survival_rate <= r_free.survival_rate
    assert r_stagger.boss_score < r_free.boss_score
    assert r_nododge.survival_rate <= r_free.survival_rate


def test_unique_honest_suffix_rebalancing() -> None:
    from poe2_engine.pob_runtime import BuildStats
    from poe2_engine.uniques import rebalance_rare_suffixes

    econ = load_economy_snapshot(allow_network=False)
    assert econ.price_of_unique("Headhunter") >= 50.0
    assert econ.price_of_unique("Brand New 1.0 Mystery Unique") == 3.0
    assert econ.price_of_unique("Goldrim") <= 0.25

    items = [
        {"slot": "Belt", "raw": "Rarity: UNIQUE\nIngenuity\nUtility Belt\n+20% to Cold Resistance"},
        {"slot": "Ring 1", "raw": "Rarity: RARE\nEngine Ring 1\nSapphire Ring\n+90 to maximum Life\n+42% to Cold Resistance\n+36 to Strength"},
        {"slot": "Ring 2", "raw": "Rarity: RARE\nEngine Ring 2\nTopaz Ring\n+90 to maximum Life\n+42% to Cold Resistance\n+42% to Lightning Resistance"},
        {"slot": "Boots", "raw": "Rarity: RARE\nEngine Boots\nWrapped Sandals\n+42% to Fire Resistance\n+42% to Cold Resistance"},
    ]
    orig_line_counts = [len(it["raw"].splitlines()) for it in items]

    # Fire Res dropped to 42% after equipping Unique Belt, while Cold Res is 75% across 3 rare slots; Int short by 20 while Str has +60 surplus
    st = BuildStats.from_dict({
        "fireRes": 42.0, "coldRes": 75.0, "lightningRes": 75.0,
        "str": 160.0, "dex": 120.0, "int": 100.0,
        "reqStr": 90.0, "reqDex": 100.0, "reqInt": 120.0,
    })

    rebal, changed = rebalance_rare_suffixes(items, {"Belt"}, st, target_ele_res=75.0)
    assert changed is True
    # Strict 1-for-1 invariant: exact same affix line count on every single item, Unique untouched, no duplicate Fire Res on Boots!
    assert [len(it["raw"].splitlines()) for it in rebal] == orig_line_counts
    assert rebal[0]["raw"] == items[0]["raw"]
    assert rebal[3]["raw"].count("Fire Resistance") == 1
    assert any("+42% to Fire Resistance" in it["raw"] for it in rebal[1:3])
    assert "+36 to Intelligence" in rebal[1]["raw"] and "+36 to Strength" not in rebal[1]["raw"]

    # 2. Pre-tree build-defining unique keyword extraction & SSF guard
    import random
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.gear import GearPlan, synthesize_gear_plan
    from poe2_engine.uniques import extract_unique_tree_keywords, pick_pre_tree_unique_seed

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    la = gd.find_gem("Lightning Arrow")
    fake_howa_gear = GearPlan(
        items=[{"slot": "Gloves", "raw": "Rarity: UNIQUE\nHand of Wisdom and Action\nFurtive Wraps\nAdds 1 to 10 Lightning Damage to Attacks per 10 Intelligence\n3% increased Attack Speed per 25 Dexterity"}],
        estimated_divines=60.0, weapon_type="Bow", defense_profile="life_evasion",
        equipped_uniques=[{"name": "Hand of Wisdom and Action", "slot": "Gloves", "base": "Furtive Wraps", "divines": 12.0}],
    )
    kws = {k for k, _ in extract_unique_tree_keywords(fake_howa_gear)}
    assert "intelligence" in kws and "dexterity" in kws

    base_g = synthesize_gear_plan(gd, la, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Deadeye")
    seeded_ssf = pick_pre_tree_unique_seed(gd, econ, la, base_g, BUDGET_TIERS["ssf"], random.Random(42))
    assert seeded_ssf.equipped_uniques == []
    seeded_eg = pick_pre_tree_unique_seed(gd, econ, la, base_g, BUDGET_TIERS["endgame"], random.Random(42))
    assert len(seeded_eg.equipped_uniques) == 1

    # 3. Character level override allows Lv 95 endgame progression on a 2-Div / SSF gear budget
    from poe2_engine.trainer import _resolve_tier_with_level

    ls95 = _resolve_tier_with_level(BUDGET_TIERS["league_start"], 95)
    assert ls95.character_level == 95 and ls95.ascendancy_points == 8 and ls95.gem_level == 20
    assert ls95.max_divines == 2.0 and ls95.rare_tier == "starter"


def test_v050_live_spirit_meta_containers_empowers_and_partner_supports(tmp_path: Path) -> None:
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict, _pick_utility_skill_groups, infer_earned_config
    from poe2_engine.pob_runtime import PoBWorker
    from poe2_engine.trainer import train_on_simulator
    from poe2_engine.tree_optimizer import choose_ascendancy_nodes

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)

    # 1. Class Empower / Repeat / Warcry force-multipliers automatically attach with real supports (and stay off in 1-button!)
    u_bow = _pick_utility_skill_groups(gd, gd.find_gem("Lightning Arrow"), 20, 20, weapon_type="Bow")
    u_bow_labels = " | ".join(g["label"] for g in u_bow)
    assert "Barrage" in u_bow_labels and "Tornado Shot" in u_bow_labels
    u_bow_1b = _pick_utility_skill_groups(gd, gd.find_gem("Lightning Arrow"), 20, 20, one_button=True, weapon_type="Bow")
    assert all("Barrage" not in g["label"] and "Tornado Shot" not in g["label"] for g in u_bow_1b)

    u_xbow = _pick_utility_skill_groups(gd, gd.find_gem("Galvanic Shards"), 20, 20, weapon_type="Crossbow")
    assert any("Emergency Reload" in g["label"] for g in u_xbow)

    u_slam = _pick_utility_skill_groups(gd, gd.find_gem("Sunder"), 20, 20, weapon_type="Two Hand Mace")
    assert any("Cry" in g["label"] for g in u_slam)

    u_qs = _pick_utility_skill_groups(gd, gd.find_gem("Ice Strike"), 20, 20, weapon_type="Quarterstaff")
    assert any("Tempest Bell" in g["label"] or "Charged Staff" in g["label"] for g in u_qs)

    u_spk = _pick_utility_skill_groups(gd, gd.find_gem("Spark"), 20, 20, weapon_type="Wand")
    assert any("Mana Tempest" in g["label"] for g in u_spk)

    # 2. Ascendancy Meta-Container auto-linker sockets Lightning Arrow inside Mirage Deadeye ONLY when node is allocated
    ranger = gd.find_class("Ranger")
    deadeye = gd.find_ascendancy(ranger, "Deadeye")
    la = gd.find_gem("Lightning Arrow")
    mirage_nid = next(nid for nid, m in gd.nodes.items() if m.get("ascendancyName") == "Deadeye" and m.get("name") == "Mirage Deadeye")
    asc_nodes = choose_ascendancy_nodes(gd, deadeye, max_points=8, keywords=[], required_node_id=mirage_nid)
    gear = synthesize_gear_plan(gd, la, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Deadeye")
    sups = [gd.gems_by_name[n] for n in ("Elemental Armament II", "Rapid Attacks II") if n in gd.gems_by_name]
    sp_ma = []
    for n in ("Ghost Dance", "Wind Dancer", "Mirage Archer"):
        try:
            sp_ma.append(gd.find_gem(n))
        except KeyError:
            pass

    spec_with_mir = _build_spec_dict(ranger, deadeye, 95, la, sups, sp_ma, gear, asc_nodes, {}, 20, 20, HONEST_BOSS_CONFIG, utility_groups=u_bow, game_data=gd)
    labels = [g["label"] for g in spec_with_mir["skills"]]
    # PoE2 0.5 active gem uniqueness: Mirage Archer & Mirage Deadeye socket distinct compatible secondary ranged skills (never duplicating Lightning Arrow!)
    ma_labels = [lb for lb in labels if lb.startswith("Mirage Archer (")]
    md_labels = [lb for lb in labels if lb.startswith("Mirage Deadeye (")]
    assert len(ma_labels) == 1 and "Lightning Arrow" not in ma_labels[0]
    assert len(md_labels) == 1 and "Lightning Arrow" not in md_labels[0]
    assert ma_labels[0].split("(", 1)[1] != md_labels[0].split("(", 1)[1]
    # PoE2 9-skill-slot cap enforced on non-ascendancy socketed skills (Mirage Deadeye is ascendancy-granted = free)
    non_asc_skills = [g for g in spec_with_mir["skills"] if not g["label"].startswith(("Mirage Deadeye", "Called Shots", "Ascendancy ("))]
    assert len(non_asc_skills) == 9
    assert not any(lb.startswith("Boss Payoff") for lb in labels)
    # Unset Ring grants +1 skill slot (10 non-ascendancy socketed skills)
    gear.items.append({"slot": "Ring 1", "raw": "Rarity: RARE\nTest Band\nUnset Ring\n"})
    spec_unset = _build_spec_dict(ranger, deadeye, 95, la, sups, sp_ma, gear, asc_nodes, {}, 20, 20, HONEST_BOSS_CONFIG, utility_groups=u_bow, game_data=gd)
    non_asc_unset = [g for g in spec_unset["skills"] if not g["label"].startswith(("Mirage Deadeye", "Called Shots", "Ascendancy ("))]
    assert len(non_asc_unset) == 10
    gear.items.pop()

    spec_no_mir = _build_spec_dict(ranger, deadeye, 95, la, sups, [], gear, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)
    assert all("Mirage Deadeye" not in g["label"] for g in spec_no_mir["skills"])

    # 3. End-to-end training episode optimizes Spirit gems AND Co-DPS Lightning Rod supports (4-5 links)
    summary = train_on_simulator(
        game_data=gd, economy=econ, episodes=1, budget_name="endgame", top_n=1,
        tree_iterations=4, class_filter="Ranger", ascendancy_filter="Deadeye",
        skill_filter="Lightning Arrow", playstyle="softcore", workers=1, rng_seed=1,
        cache_dir=tmp_path, out_dir=tmp_path / "out",
    )
    ent = summary.top_elites[0][1]
    assert ent.combo_partner != "Lightning Rod", "how many rods an arrow sets off is not proven, so they earn nothing"
    assert not ent.combo_partner or len(ent.partner_supports) >= 3
    assert ent.effective_dps > 50_000.0


def test_elastic_3_stage_tournament_scheduler(tmp_path: Path) -> None:
    import random
    from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive, TournamentController

    arch = MAPElitesArchive(path=tmp_path / "tourn_test.json")
    skills = [f"Skill{i}" for i in range(60)]
    ascs = [f"Asc{j}" for j in range(6)]
    cands = [f"{a}::{s}" for a in ascs for s in skills]  # 360 arms, 60 skills

    def _rec(arm_key: str, fit: float) -> ArchiveEntry:
        a, s = arm_key.split("::", 1)
        e = ArchiveEntry(
            verified=True,
            archetype_key=arm_key, behavior_cell="c1",
            class_id=1, class_name="Ranger",
            ascendancy_id=1, ascendancy_name=a, main_skill=s,
            supports=[], spirit_gems=[], main_nodes=[],
            ascendancy_nodes=[], attribute_choices={}, budget_tier="endgame",
            estimated_divines=10.0, pob_score=fit, sim_combined=fit,
            sim_bosser=fit, sim_mapper=fit, sim_tank=fit,
            effective_dps=fit * 1000.0, total_ehp=20000.0,
            pinnacle_ttk=10.0, pinnacle_kill_rate=1.0,
            maps_per_hour=25.0, map_survival_rate=1.0, fitness=fit,
        )
        arch.record(e)
        return e

    rng = random.Random(42)
    tc = TournamentController(
        archive=arch, candidate_keys=cands, total_episodes=500,
        base_tree_iterations=40, budget_name="endgame", top_n=10,
    )
    # Stage 1: screens unseen skills at 0.65x tree iterations
    w1, it1, fin1 = tc.select_wave(0, 16, rng)
    assert tc.current_stage == 1 and not fin1 and it1 == 26 and len(w1) == 16
    # Simulate completing all 60 distinct skills
    for idx, sk in enumerate(skills):
        _rec(f"Asc0::{sk}", 50.0 + idx)

    # Stage 2A: cross-breed Top 48 skills + wildcards at 1.0x iterations
    w2a, it2a, fin2a = tc.select_wave(100, 16, rng)
    assert tc.current_stage == 2 and tc.current_subphase == "crossbreed" and not fin2a and it2a == 40
    assert tc.sleeper_probes_run >= 1

    # Complete all Phase 2A pairs -> Stage 2B deep sleeper mining activates automatically!
    for sk in skills:
        for j in range(4):
            _rec(f"Asc{j}::{sk}", 50.0 + int(sk[5:]) + j * 0.1)
    w2b, it2b, fin2b = tc.select_wave(250, 16, rng)
    assert tc.current_stage == 2 and tc.current_subphase == "sleeper_mining" and not fin2b and it2b == 40

    # Stage 3: Finals Polish at 1.5x iterations + convergence plateau tracking
    w3, it3, fin3 = tc.select_wave(450, 8, rng)
    assert tc.current_stage == 3 and fin3 and it3 == 60
    # Feed 2 stagnant Finals passes -> finalist marked converged
    for k in w3[:2]:
        base_fit = arch.archetypes[k].fitness
        tc.on_episode_done(_rec(k, base_fit), was_finals=True)
        tc.on_episode_done(_rec(k, base_fit), was_finals=True)
    st = tc.status_dict()
    assert st["converged_finalists"] >= 2 and st["stage"] == 3


def test_wave1_integrity_ci_mom_bases_qstaff_supports_meta() -> None:
    import networkx as nx
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.gear import _pick_best_base, _pick_weapon_base, _weapon_type_for_skill, synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict, _probabilistic_uptime, infer_earned_config, is_viable_main_skill
    from poe2_engine.pob_runtime import BuildStats, EvaluationResult
    from poe2_engine.scoring import honest_meta_dps_multiplier, score_evaluation
    from poe2_engine.sim import BossProfile, simulate_boss_encounter

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)

    # 1. _pick_best_base uses PoE2 0_5 keys (Armour/Evasion/EnergyShield) & avoids Ward-diluted Focuses
    arm_chest = _pick_best_base(gd, "Body Armour", 90, prefer_defense="armour")
    es_focus = _pick_best_base(gd, "Focus", 90, prefer_defense="es")
    assert "runeforged" not in es_focus.lower()
    arm_obj = next(b for b in gd.bases_by_type["Body Armour"] if b["name"] == arm_chest)
    assert int((arm_obj.get("armour") or {}).get("Armour", 0)) > 0

    # 2. Quarterstaff attacks map to Quarterstaff and pick a Warstaff base even at Lv75
    ice_strike = gd.find_gem("Ice Strike")
    assert _weapon_type_for_skill(ice_strike, gd) == "Quarterstaff"
    assert "quarterstaff" in _pick_weapon_base(gd, "Quarterstaff", 75).lower()

    # 3. Support pool excludes grants_active_skill trigger pollution & deduplicates tier families
    eq = gd.find_gem("Earthquake")
    eq_sups = [s.name for s in gd.get_compatible_supports(eq, max_level=90, limit=12)]
    assert "Fist Of Kalguur" not in eq_sups and "Brambleslam" not in eq_sups
    assert any("Heavy Swing" in s or "Aftershock" in s or "Brutality" in s for s in eq_sups)

    # 4. tier==0 Cast on Block excluded; Charge Regulation does NOT grant fake Power Charges; probabilistic uptime works
    if "Cast on Block" in gd.gems_by_name:
        assert not is_viable_main_skill(gd.gems_by_name["Cast on Block"])
    la = gd.find_gem("Lightning Arrow")
    cfg_cr = infer_earned_config(HONEST_BOSS_CONFIG, la, [gd.gems_by_name["Charge Regulation"]])
    assert not cfg_cr.get("usePowerCharges") and cfg_cr.get("enemyDistance") == 35
    assert _probabilistic_uptime(40.0, 3.0, 2.0) > 0.95  # 1 - 0.6^6 = 95.3%
    assert _probabilistic_uptime(15.0, 0.5, 4.0) < 0.35

    # 5. Live PoB2 CI immunity + pure-Chaos survival + CI+EB+MoM effective pool scoring
    sorc = gd.find_class("Sorceress")
    sw = gd.find_ascendancy(sorc, "Stormweaver")
    spark = gd.find_gem("Spark")
    ci_nid = next(nid for nid, m in gd.nodes.items() if m.get("name") == "Chaos Inoculation")
    gear = synthesize_gear_plan(gd, spark, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Stormweaver")
    sups = gd.get_compatible_supports(spark, max_level=95, limit=5)
    path_to_ci = nx.shortest_path(gd.main_graph, sorc.start_node_id, ci_nid)[1:]
    spec_ci = _build_spec_dict(sorc, sw, 95, spark, sups, [], gear, path_to_ci, {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)
    w = PoBWorker()
    try:
        ev_ci = w.evaluate_spec(spec_ci)
    finally:
        w.close()
    assert ev_ci.ok and ev_ci.stats.chaos_immune and ev_ci.stats.chaos_max_hit >= 1e8
    chaos_only_boss = BossProfile(
        name="Chaos Test", hp=500_000, hit_interval=1.0,
        base_phys_hit=0, base_ele_hit=0, base_chaos_hit=5000,
        slam_interval=3.0, slam_phys=0, slam_ele=0, slam_chaos=15000,
        timeout_seconds=30.0, phases=1,
    )
    csim = simulate_boss_encounter(ev_ci.stats, profile=chaos_only_boss, runs=6, main_gem=spark)
    assert csim.survival_rate == 1.0 and csim.one_shot_deaths == 0

    # CI+EB+MoM with 1 Life, 0 ES, 2600 unreserved Mana passes pool gate
    mom_stats = BuildStats(
        effective_dps=150_000, total_dps=150_000, combined_dps=150_000, full_dps=150_000,
        total_dot_dps=0, average_damage=50_000, speed=3.0, crit_chance=30, crit_multiplier=300,
        hit_chance=100, mana_cost=20, life=1, energy_shield=0, mana=2800, spirit=100,
        spirit_unreserved=40, total_ehp=18000, phys_max_hit=4500, fire_max_hit=8000,
        cold_max_hit=8000, lightning_max_hit=8000, chaos_max_hit=1e9, min_ele_max_hit=8000,
        fire_res=75, cold_res=75, lightning_res=75, chaos_res=100, armour=0, evasion=0,
        block_chance=0, life_regen=0, mana_regen=350, move_speed_mod=1.2,
        str_val=50, dex_val=50, int_val=250, req_str=0, req_dex=0, req_int=150,
        chaos_immune=True, mind_over_matter_pct=100.0, mana_unreserved=2600.0,
    )
    ev_mom = EvaluationResult(True, 95, "Sorceress", "Stormweaver", "Spark", 90, 8, mom_stats)
    sc_mom = score_evaluation(ev_mom, BUDGET_TIERS["endgame"], spark, 10.0)
    assert all("Low Effective Pool" not in v for v in sc_mom.violations)

    # Honest Meta/Mirage throttling
    coc = gd.find_gem("Cast on Critical")
    low_crit = BuildStats(**{**mom_stats.__dict__, "crit_chance": 5.0})
    assert honest_meta_dps_multiplier(coc, low_crit) <= 0.25
    # Mirage Archer uptime is `mirage_archer_uptime_credit`, an unverified hypothesis: 1.0 officially.
    mirage = BuildStats(**{**mom_stats.__dict__, "active_buffs": ["Mirage Archer"]})
    assert honest_meta_dps_multiplier(la, mirage) == 1.0
    from poe2_engine.research_search import experiment as _experiment
    with _experiment({"mirage_archer_uptime_credit"}):
        assert honest_meta_dps_multiplier(la, mirage) == 1.28


def test_wave2_ascendancies_weapons_totems_and_dot() -> None:
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict, is_viable_main_skill
    from poe2_engine.tree_optimizer import choose_ascendancy_nodes

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)

    # 1. Abyssal Lich allocates 8/8 ascendancy points + Essence Drain uses statSet[2] Chaos DoT
    witch = gd.find_class("Witch")
    alich = gd.find_ascendancy(witch, "Abyssal Lich")
    al_nodes = choose_ascendancy_nodes(gd, alich, 8, [("chaos damage", 5.0), ("spell damage", 5.0)])
    ed = gd.find_gem("Essence Drain")
    g_ed = synthesize_gear_plan(gd, ed, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Abyssal Lich")
    assert g_ed.offense_profile == "chaos_dot"
    s_ed = gd.get_compatible_supports(ed, max_level=95, limit=5, offense_profile="chaos_dot")
    spec_ed = _build_spec_dict(witch, alich, 95, ed, s_ed, [], g_ed, al_nodes, {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)

    # 2. Shockwave Totem (2H Mace + mainActiveSkill=2 + statSet=2 + ActiveTotemLimit)
    war = gd.find_class("Warrior")
    titan = gd.find_ascendancy(war, "Titan")
    swt = gd.find_gem("Shockwave Totem")
    g_swt = synthesize_gear_plan(gd, swt, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Titan")
    assert g_swt.weapon_type == "Two Hand Mace"
    s_swt = gd.get_compatible_supports(swt, max_level=95, limit=4)
    spec_swt = _build_spec_dict(war, titan, 95, swt, s_swt, [], g_swt, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd, main_count=2)

    # 3. Ancestral Warrior Totem (viable + auto-sockets Sunder payload!)
    awt = gd.find_gem("Ancestral Warrior Totem")
    assert is_viable_main_skill(awt)
    g_awt = synthesize_gear_plan(gd, awt, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Titan")
    s_awt = gd.get_compatible_supports(gd.find_gem("Sunder"), max_level=95, limit=4)
    spec_awt = _build_spec_dict(war, titan, 95, awt, s_awt, [], g_awt, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd, main_count=2)

    # 4. Shield Charge (1H Mace + high-Armour Tower Shield -> real DPS!)
    sc = gd.find_gem("Shield Charge")
    g_sc = synthesize_gear_plan(gd, sc, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Titan")
    s_sc = gd.get_compatible_supports(sc, max_level=95, limit=4)
    spec_sc = _build_spec_dict(war, titan, 95, sc, s_sc, [], g_sc, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)

    # 5. Smith of Kitava Normal Body Armour (unlocks Smith's Masterwork forged notables)
    g_sk = synthesize_gear_plan(gd, gd.find_gem("Sunder"), tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Smith of Kitava")
    chest_raw = next(it["raw"] for it in g_sk.items if it["slot"] == "Body Armour")
    assert "Rarity: NORMAL" in chest_raw

    w = PoBWorker()
    try:
        ev_ed = w.evaluate_spec(spec_ed)
        ev_swt = w.evaluate_spec(spec_swt)
        ev_awt = w.evaluate_spec(spec_awt)
        ev_sc = w.evaluate_spec(spec_sc)
    finally:
        w.close()

    assert ev_ed.used_ascendancy == 8 and ev_ed.stats.total_dot_dps > 5000
    # The slam alone. Nobody creates the Jagged Ground here that would erupt under it.
    assert ev_swt.stats.effective_dps > 1400 and ev_swt.stats.active_totem_limit >= 1.0
    assert ev_awt.stats.effective_dps > 10_000
    assert ev_sc.stats.effective_dps > 400


def test_wave3_uniques_jewels_inheritance_and_flasks() -> None:
    import networkx as nx
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict
    from poe2_engine.uniques import format_unique_for_pob, rank_candidate_uniques

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)

    # 1. Prism of Belief ('generated' Unique Jewel) + Astramentis + Pillar of the Caged God are now reachable!
    la = gd.find_gem("Lightning Arrow")
    cands_la = rank_candidate_uniques(gd, econ, la, "Bow", "life_evasion", BUDGET_TIERS["endgame"], 150.0, limit=40)
    cand_names = {c.name for c in cands_la}
    assert "Prism of Belief" in cand_names
    assert any(c.slot == "Unique Jewel" for c in cands_la)

    # 2. Unique Flask/Charm routing: Mana Flask -> Flask 2, Charm -> Charm 1
    from poe2_engine.uniques import _slot_compatible
    assert _slot_compatible("flask", "Bow", base="Ultimate Mana Flask") == "Flask 2"
    assert _slot_compatible("flask", "Bow", base="Golden Charm") == "Charm 1"
    assert _slot_compatible("generated", "Bow", base="Diamond") == "Unique Jewel"

    # 3. Amulet unique inherits Anoint + Catalyst from replaced crafted rare Amulet
    amu_rare = "Rarity: RARE\nEngine Amulet\nSolar Amulet\nCatalyst: Adaptive\nCatalystQuality: 20\n{enchant}Allocates Overwhelming Strike\n+50 to Life"
    astr_raw = gd.uniques_by_name["Astramentis"]["raw"]
    fmt_astr = format_unique_for_pob(astr_raw, replaced_rare_raw=amu_rare, main_gem_name="Lightning Arrow", slot="Amulet")
    assert "{enchant}Allocates Overwhelming Strike" in fmt_astr and "Catalyst: Adaptive" in fmt_astr

    # 4. Live PoB2 verification: Prism of Belief (+3 Spark) boosts Spark DPS significantly in an allocated jewel socket!
    sorc = gd.find_class("Sorceress")
    sw = gd.find_ascendancy(sorc, "Stormweaver")
    spark = gd.find_gem("Spark")
    gear = synthesize_gear_plan(gd, spark, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Stormweaver")
    sups = gd.get_compatible_supports(spark, max_level=95, limit=5)
    # Find nearest jewel socket to Sorceress start
    sock_nid = min(
        (nid for nid, m in gd.nodes.items() if m.get("isJewelSocket") and not m.get("ascendancyName") and nx.has_path(gd.main_graph, sorc.start_node_id, nid)),
        key=lambda nid: nx.shortest_path_length(gd.main_graph, sorc.start_node_id, nid),
    )
    path_sock = nx.shortest_path(gd.main_graph, sorc.start_node_id, sock_nid)[1:]
    spec_rare_j = _build_spec_dict(sorc, sw, 95, spark, sups, [], gear, path_sock, {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)
    gear.unique_jewel_raw = format_unique_for_pob(gd.uniques_by_name["Prism of Belief"]["raw"],
                                                 main_gem_name="Spark", slot="Unique Jewel", skill_level_roll=3)
    assert "+3 to Level of all Spark Skills" in gear.unique_jewel_raw
    spec_prism = _build_spec_dict(sorc, sw, 95, spark, sups, [], gear, path_sock, {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)
    w = PoBWorker()
    try:
        ev_r = w.evaluate_spec(spec_rare_j)
        ev_p = w.evaluate_spec(spec_prism)
    finally:
        w.close()
    assert ev_r.ok and ev_p.ok
    assert ev_p.stats.effective_dps > ev_r.stats.effective_dps * 1.15


def test_wave4_synergies_non_linear_armour_and_cc_window() -> None:
    from poe2_engine.sim import _mitigated_damage
    from poe2_engine.synergy import ProducerConsumerGraph

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    graph = ProducerConsumerGraph(gd)

    # 1. Fixed synergies: Sunder -> Armour Break; Essence Drain <-> Dark Effigy; Gas Arrow -> Flame Wall; Earthshatter -> Warcry (NOT Frost Bomb!)
    p_sunder = graph.resolve_combo_partner(gd.find_gem("Sunder"), one_button=False)
    assert p_sunder is not None and p_sunder.mechanic == "armour_break"

    p_ed = graph.resolve_combo_partner(gd.find_gem("Essence Drain"), one_button=False)
    assert p_ed is not None and p_ed.partner_skill == "Dark Effigy" and p_ed.include_partner_in_full_dps

    p_de = graph.resolve_combo_partner(gd.find_gem("Dark Effigy"), one_button=False)
    assert p_de is not None and p_de.mechanic == "chaos_dot"

    p_es = graph.resolve_combo_partner(gd.find_gem("Earthshatter"), one_button=False)
    assert p_es is not None and p_es.mechanic == "warcry_shatter" and "Frost Bomb" not in p_es.partner_skill

    p_gas = graph.resolve_combo_partner(gd.find_gem("Gas Arrow"), one_button=False)
    assert p_gas is not None and p_gas.mechanic == "poison_gas"

    p_ft = graph.resolve_combo_partner(gd.find_gem("Falling Thunder"), one_button=False)
    assert p_ft is not None and p_ft.partner_skill == "Lingering Illusion"

    # 2. Non-linear PoE2 Armour reduces sub-lethal 2000 phys hit accurately vs linearized max-hit scaling
    lin = _mitigated_damage(2000.0, max_hit_taken=6000.0, pool=4000.0, armour=0.0, is_phys=True)
    arm = _mitigated_damage(2000.0, max_hit_taken=6000.0, pool=4000.0, armour=30000.0, is_phys=True)
    assert arm < lin * 0.75


def test_site_exporter_topology_and_static_export(tmp_path: Path) -> None:
    from poe2_engine.lifecycle_curve import UNIFIED_LIFECYCLE_CHECKPOINTS
    from poe2_engine.site_exporter import build_tree_topology, export_static_site

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    topo = build_tree_topology(CACHE_DIR)
    assert topo["treeVersion"] == gd.tree_version
    assert len(topo["nodes"]) >= 4900
    assert len(topo["edges"]) > 5000
    assert len(topo["classes"]) == len(gd.classes)
    assert "Abyssal Lich" in topo["ascendancyClusters"]
    if gd.tree_version != "0_5":
        cls_names = {c["name"] for c in topo["classes"]}
        assert {"Duelist", "Shadow"} <= cls_names
        assert {"Master at Arms", "Knight", "Assassin", "Infiltrator"} <= set(topo["ascendancyClusters"])
    # Verify every node has valid coordinates & stringId for .build export
    for nid, nd in topo["nodes"].items():
        assert isinstance(nd["x"], (int, float)) and isinstance(nd["y"], (int, float))
        assert nd["sid"], f"Node {nid} missing stringId"

    if not list(CACHE_DIR.glob("map_elites_*.json")):
        import pytest

        pytest.skip("No trained map_elites_*.json archives in data/cache/ (topology verified above)")

    try:
        res = export_static_site(
            out_dir=tmp_path,
            cache_dir=CACHE_DIR,
            top_per_view=2,
            enrich_pob=False,
        )
    except RuntimeError as exc:
        if "Site refresh incomplete" in str(exc):
            import pytest

            pytest.skip("local site_eval_cache.json needs fresh export-site enrichment")
        raise
    assert res["ok"] is True
    assert res["exported_builds"] >= 4
    assert (tmp_path / ".nojekyll").exists()
    manifest = json.loads((tmp_path / "data" / "manifest.json").read_text(encoding="utf-8"))
    index = json.loads((tmp_path / "data" / "builds_index.json").read_text(encoding="utf-8"))
    catalog = json.loads((tmp_path / "data" / "catalog.json").read_text(encoding="utf-8"))
    assert manifest["treeVersion"] == gd.tree_version
    assert isinstance(manifest.get("tradeLeagues"), list) and "Standard" in manifest["tradeLeagues"]
    assert len(index["views"]) >= 6
    assert len(catalog["gems"]) >= 5
    first_bid = next(iter(index["builds"]))
    exp = json.loads((tmp_path / "data" / "exports" / f"{first_bid}.json").read_text(encoding="utf-8"))
    expected_levels = [cp.level for cp in UNIFIED_LIFECYCLE_CHECKPOINTS]
    assert [stage["level"] for stage in exp["levelingStages"]] == expected_levels
    assert index.get("unified") is True
    assert [point["level"] for point in exp["powerCurve"]["points"]] == expected_levels
    assert "variants" in exp and {"balanced", "softcore", "hardcore"} <= set(exp["variants"].keys())
    assert exp["levelingStages"][0]["respecs"] == 0
    assert any(it.get("tradeSlug") for it in exp["gearSlots"])
    for stg in exp["levelingStages"]:
        assert len(stg.get("gearSlots", [])) >= 7
        assert all(it.get("tradeSlug") for it in stg["gearSlots"])


def test_poe2_trade_links_and_leveling_stage_gear() -> None:
    import re
    from poe2_engine.config import POB_SRC
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.site_exporter import _parse_item_summary
    from poe2_engine.trade_links import (
        STAT_IDS,
        build_item_trade_spec,
        build_trade2_url,
        decode_trade2_query,
    )

    # 1. Every stat ID in STAT_IDS must exist verbatim in GGG's official TradeSiteStats.lua
    stats_lua = (POB_SRC / "Data" / "TradeSiteStats.lua").read_text(encoding="utf-8")
    valid_ids = set(re.findall(r'\["id"\]\s*=\s*"([^"]+)"', stats_lua))
    for key, sid in STAT_IDS.items():
        assert sid in valid_ids, f"STAT_IDS[{key!r}]={sid!r} not found in TradeSiteStats.lua"

    # 2. Unique search encodes/decodes cleanly and targets exact name without over-constraining rolls
    u_spec = build_item_trade_spec(
        {"slot": "Belt", "name": "Headhunter", "base": "Heavy Belt", "rarity": "UNIQUE", "mods": []},
    )
    assert u_spec is not None
    u_q = decode_trade2_query(u_spec["slug"])
    assert u_q["name"] == "Headhunter"
    assert u_q["status"]["option"] == "available"
    u_url = build_trade2_url(u_spec["slug"], league="Runes of Aldur")
    assert u_url.startswith("https://www.pathofexile.com/trade2/search/poe2/Runes%20of%20Aldur/")

    # 3. Synthesized leveling & endgame gear across Attack, Spell, and Minion archetypes produce valid Trade2 queries
    gd = load_game_data(CACHE_DIR, auto_extract=False)
    for skill_name, asc_name, tier_name, lvl in [
        ("Lightning Arrow", "Deadeye", "campaign_early", 14),
        ("Lightning Arrow", "Deadeye", "campaign_mid", 45),
        ("Spark", "Stormweaver", "endgame", 95),
        ("Skeletal Arsonist", "Infernalist", "starter", 65),
        ("Boneshatter", "Smith of Kitava", "endgame", 95),
    ]:
        gem = gd.find_gem(skill_name)
        plan = synthesize_gear_plan(gd, gem, tier_name=tier_name, char_level=lvl, ascendancy_name=asc_name)
        for raw_it in plan.items:
            slot = raw_it["slot"]
            if slot in ("Weapon 1 Swap", "Weapon 2 Swap"):
                continue
            parsed = _parse_item_summary(raw_it["raw"], slot)
            spec = build_item_trade_spec(parsed, gd=gd, max_level=lvl, stage_tier=tier_name)
            assert spec is not None, f"Missing trade spec for {skill_name} {tier_name} {slot}"
            q = decode_trade2_query(spec["slug"])
            assert q["status"]["option"] == "available"
            # Verify level cap enforced on leveling stages (<= 84)
            if lvl <= 84:
                assert q["filters"]["req_filters"]["filters"]["lvl"]["max"] == lvl
            # Verify every stat ID inside decoded query is an official PoE2 stat ID
            for grp in q.get("stats", []):
                for flt in grp.get("filters", []):
                    assert flt["id"] in valid_ids, f"Invalid stat ID {flt['id']} in {skill_name} {slot}"
        if plan.jewel_raw:
            j_parsed = _parse_item_summary(plan.jewel_raw, "Jewel")
            j_spec = build_item_trade_spec(j_parsed, gd=gd, max_level=lvl, stage_tier=tier_name)
            assert j_spec is not None
            j_q = decode_trade2_query(j_spec["slug"])
            assert j_q["filters"]["type_filters"]["filters"]["category"]["option"] == "jewel"
            assert j_q["type"] in ("Ruby", "Emerald", "Sapphire")


def test_mechanical_audit_trigger_weapon_and_brutality_guards() -> None:
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import (
        HONEST_BOSS_CONFIG,
        _build_spec_dict,
        _pick_utility_skill_groups,
        _spirit_buff_compatible,
        is_viable_main_skill,
    )
    from poe2_engine.synergy import is_one_button_skill

    gd = load_game_data(CACHE_DIR, auto_extract=True)

    # 1. Trigger-only ascendancy-granted skills must be rejected as standalone main skills
    for blocked in ("Ancestral Spirits", "Elemental Surge", "Vivid Stampede", "Elemental Storm"):
        g = gd.gems_by_name.get(blocked)
        if g is not None:
            assert is_viable_main_skill(g, granted=True) is False, f"{blocked} should not be a standalone main skill"
    for allowed in ("Acidic Concoction", "Summon Infernal Hound", "Manifest Weapon"):
        g = gd.gems_by_name.get(allowed)
        if g is not None:
            assert is_viable_main_skill(g, granted=True) is True, f"{allowed} should remain a viable granted main skill"

    # 2. Fortifying Cry requires a Shield Attack trigger -> never 1-button
    fc = gd.find_gem("Fortifying Cry")
    ok_1b, _ = is_one_button_skill(fc)
    assert ok_1b is False

    # 3. Equipped weapon_type strictly gates weapon-specific utilities (no Crossbow/Quarterstaff skills on a Bow!)
    vs = gd.gems_by_name.get("Vivid Stampede")
    if vs is not None:
        util_bow = _pick_utility_skill_groups(gd, vs, weapon_type="Bow", offense_profile="hit_crit")
        util_names = {g["name"].lower() for grp in util_bow for g in grp.get("gems", [])}
        assert "emergency reload" not in util_names
        assert "charged staff" not in util_names
        assert _spirit_buff_compatible("Shard Scavenger", vs, weapon_type="Bow") is False
        assert _spirit_buff_compatible("Shard Scavenger", vs, weapon_type="Crossbow") is True

    # 4. Brutality III on main skill strips Elemental Weakness & Elemental Heralds cleanly
    war = gd.find_class("Warrior")
    wb = gd.find_ascendancy(war, "Warbringer")
    brut = gd.find_gem("Brutality III")
    assert brut is not None
    gear = synthesize_gear_plan(gd, fc, tier_name="mid_game", char_level=85, ascendancy_name="Warbringer")
    util_ele = _pick_utility_skill_groups(gd, fc, weapon_type="One Hand Mace", offense_profile="elemental_hit")
    sp_ele = [gd.gems_by_name[n] for n in ("Herald of Ice", "Herald of Thunder", "Time of Need") if n in gd.gems_by_name]
    spec = _build_spec_dict(
        war, wb, 85, fc, [brut], sp_ele, gear, [], {}, 20, 20, HONEST_BOSS_CONFIG,
        utility_groups=util_ele, game_data=gd,
    )
    all_spec_gems = {g["name"].lower() for sk in spec["skills"] for g in sk.get("gems", [])}
    assert "elemental weakness" not in all_spec_gems
    assert "herald of ice" not in all_spec_gems
    assert "herald of thunder" not in all_spec_gems
    assert "time of need" in all_spec_gems


def test_audit_site_exports_scanner_detects_and_clears_violations(tmp_path: Path) -> None:
    import base64
    import zlib
    from poe2_engine.audit import audit_site_exports

    gd = load_game_data(CACHE_DIR, auto_extract=True)

    def _pack(xml: str) -> str:
        return base64.urlsafe_b64encode(zlib.compress(xml.encode("utf-8"))).decode("ascii")

    # Clean build -> 0 violations
    clean_xml = """<?xml version="1.0" encoding="UTF-8"?>
<PathOfBuilding2>
  <Build ascendClassName="Deadeye"/>
  <Tree><Spec nodes=""/></Tree>
  <Items>
    <Item id="1">Rarity: RARE\nTest Bow\nFanatic Bow</Item>
    <ItemSet><Slot name="Weapon 1" itemId="1"/></ItemSet>
  </Items>
  <Skills><SkillSet>
    <Skill label="Main Skill" enabled="true"><Gem nameSpec="Twister" enabled="true"/></Skill>
    <Skill label="Empower (Barrage)" enabled="true"><Gem nameSpec="Barrage" enabled="true"/></Skill>
  </SkillSet></Skills>
  <Config><ConfigSet><Input name="multiplierTailwind" number="6"/></ConfigSet></Config>
</PathOfBuilding2>"""
    (tmp_path / "endgame_balanced_std_deadeye_twister.json").write_text(
        json.dumps({"id": "endgame_balanced_std_deadeye_twister", "pobCode": _pack(clean_xml)}),
        encoding="utf-8",
    )
    rep_clean = audit_site_exports(tmp_path, gd)
    assert rep_clean.scanned_files == 1 and rep_clean.ok, rep_clean.violations

    # Broken build -> catches cross-weapon utility, 1b Fortifying Cry, Brutality + Ele Weakness, wrong asc Tailwind
    bad_xml = """<?xml version="1.0" encoding="UTF-8"?>
<PathOfBuilding2>
  <Build ascendClassName="Warbringer"/>
  <Tree><Spec nodes=""/></Tree>
  <Items>
    <Item id="1">Rarity: RARE\nTest Bow\nFanatic Bow</Item>
    <ItemSet><Slot name="Weapon 1" itemId="1"/></ItemSet>
  </Items>
  <Skills><SkillSet>
    <Skill label="Main Skill" enabled="true">
      <Gem nameSpec="Fortifying Cry" enabled="true"/>
      <Gem nameSpec="Brutality III" enabled="true"/>
    </Skill>
    <Skill label="Empower (Emergency Reload)" enabled="true"><Gem nameSpec="Emergency Reload" enabled="true"/></Skill>
    <Skill label="Curse (Elemental Weakness)" enabled="true"><Gem nameSpec="Elemental Weakness" enabled="true"/></Skill>
  </SkillSet></Skills>
  <Config><ConfigSet><Input name="multiplierTailwind" number="6"/></ConfigSet></Config>
</PathOfBuilding2>"""
    (tmp_path / "endgame_balanced_1b_warbringer_fortifying_cry.json").write_text(
        json.dumps({"id": "endgame_balanced_1b_warbringer_fortifying_cry", "pobCode": _pack(bad_xml)}),
        encoding="utf-8",
    )
    rep_bad = audit_site_exports(tmp_path, gd)
    assert rep_bad.scanned_files == 2 and not rep_bad.ok
    assert "one_button_requires_setup" in rep_bad.violations
    assert "cross_weapon_utility" in rep_bad.violations
    assert "brutality_dead_ele_utility" in rep_bad.violations
    assert "wrong_ascendancy_config" in rep_bad.violations


























def test_snipers_mark_only_for_crit_dex_attacks() -> None:
    from poe2_engine.optimizer import _pick_mark_name, snipers_mark_procs

    gd = load_game_data(CACHE_DIR, auto_extract=False)
    rain = gd.gems_by_name["Rain of Arrows"]
    for op in ("", "hit_crit", "elemental_hit"):
        assert _pick_mark_name(rain, op) == "Sniper's Mark"
    assert _pick_mark_name(rain, "ignite") == ""
    assert _pick_mark_name(rain, "bleed") == "Bloodhound's Mark"
    for op in ("", "hit_crit", "elemental_hit"):
        assert _pick_mark_name(gd.gems_by_name["Rampage"], op) == ""
    assert _pick_mark_name(gd.gems_by_name["Lightning Arrow"], "hit_crit") == "Voltaic Mark"

    assert snipers_mark_procs(30.0, 2.0)
    assert not snipers_mark_procs(5.0, 1.3)
    assert not snipers_mark_procs(0.0, 5.0)


def test_tamed_companion_and_summon_spectre_live_pob2_parity() -> None:
    import networkx as nx

    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import (
        HONEST_BOSS_CONFIG,
        _build_spec_dict,
        _solve_exact_minion_count,
        candidate_captured_minions,
        is_viable_main_skill,
        select_best_captured_minion,
    )

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    assert len(gd.beasts) >= 20
    assert len(gd.spectres) >= 20

    tc = gd.gems_by_name["Tamed Companion"]
    ss = gd.gems_by_name["Summon Spectre"]
    tb = gd.gems_by_name["Tame Beast"]
    assert is_viable_main_skill(tc) is True
    assert is_viable_main_skill(ss) is True
    assert is_viable_main_skill(tb) is False

    # Unique Boss Beasts (e.g. Zekoa, the Headcrusher) strictly gated to Spirit Walker!
    sw_cands = candidate_captured_minions(gd, tc, ascendancy_name="Spirit Walker", max_candidates=10)
    assert any(b.name == "Zekoa, the Headcrusher" and b.is_unique_boss for b in sw_cands)
    non_sw_cands = candidate_captured_minions(gd, tc, ascendancy_name="Lich", max_candidates=15)
    assert len(non_sw_cands) >= 5
    assert all(not b.is_unique_boss for b in non_sw_cands)

    w = PoBWorker()
    try:
        # 1. Spirit Walker + Tamed Companion (live beast screening + Zekoa 0.00% XML parity)
        huntress = gd.find_class("Huntress")
        sw = gd.find_ascendancy(huntress, "Spirit Walker")
        gear_sw = synthesize_gear_plan(gd, tc, tier_name="endgame", char_level=95, ascendancy_name="Spirit Walker")
        sups_sw = [gd.support_gems_by_name[n] for n in ("Feeding Frenzy II", "Brutality III", "Minion Mastery", "Concentrated Area") if n in gd.support_gems_by_name]
        zekoa_id = "Metadata/Monsters/Quadrilla/QuadrillaBossMinion2"
        gear_sw.skill_minion_id = zekoa_id
        # Spirit Walker alone cannot summon a unique beast. PoB requires the connected notable.
        locked = _build_spec_dict(huntress, sw, 95, tc, sups_sw, [], gear_sw, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)
        blocked = w.evaluate_spec(locked)
        assert blocked.ok and blocked.stats.effective_dps == 0
        graph = gd.ascendancy_graphs[sw.name]
        notable = next(n for n in graph if gd.nodes[n].get("name") == "The Natural Order")
        path = nx.shortest_path(graph, sw.start_node_id, notable)
        spec_sw = _build_spec_dict(huntress, sw, 95, tc, sups_sw, [], gear_sw, path, {}, 20, 20, HONEST_BOSS_CONFIG, include_exports=True, game_data=gd)
        ev_sw = w.evaluate_spec(spec_sw)
        # The client names no animation for Zekoa's Pillar Slam. Its longest action (5.9 s) stands in, and even the
        # shortest (2.3 s) would stay below the 50,000 of the one second that an empty cast time used to leave.
        assert ev_sw.ok and ev_sw.stats.effective_dps > 20_000
        assert ev_sw.stats.spirit_unreserved >= 0
        assert "<BeastCompanion " in ev_sw.pob_xml and zekoa_id in ev_sw.pob_xml
        ev_sw_xml = w.evaluate_xml(ev_sw.pob_xml)
        assert ev_sw_xml.ok
        assert abs(ev_sw_xml.stats.effective_dps - ev_sw.stats.effective_dps) / ev_sw.stats.effective_dps < 0.001

        best_b = select_best_captured_minion(w, spec_sw, gd, tc, ascendancy_name="Spirit Walker", max_candidates=6)
        assert best_b is not None and best_b.is_unique_boss

        # 2. Lich + Summon Spectre (live spectre screening + exact multi-spectre Spirit count + 0.00% XML parity)
        witch = gd.find_class("Witch")
        lich = gd.find_ascendancy(witch, "Lich")
        gear_ss = synthesize_gear_plan(gd, ss, tier_name="endgame", char_level=95, ascendancy_name="Lich")
        sups_ss = [gd.support_gems_by_name[n] for n in ("Feeding Frenzy II", "Minion Mastery", "Concentrated Area") if n in gd.support_gems_by_name]
        spec_ss0 = _build_spec_dict(witch, lich, 95, ss, sups_ss, [], gear_ss, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd, main_count=1)
        ev_ss0 = w.evaluate_spec(spec_ss0)
        assert ev_ss0.ok
        best_s = select_best_captured_minion(w, spec_ss0, gd, ss, ascendancy_name="Lich", max_candidates=6)
        assert best_s is not None
        gear_ss.skill_minion_id = best_s.id
        spec_ss1 = _build_spec_dict(witch, lich, 95, ss, sups_ss, [], gear_ss, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd, main_count=1)
        cnt = _solve_exact_minion_count(w, spec_ss1, max_cap=12)
        assert cnt >= 2
        spec_ss_f = _build_spec_dict(witch, lich, 95, ss, sups_ss, [], gear_ss, [], {}, 20, 20, HONEST_BOSS_CONFIG, include_exports=True, game_data=gd, main_count=cnt)
        ev_ss_f = w.evaluate_spec(spec_ss_f)
        assert ev_ss_f.ok and ev_ss_f.stats.effective_dps > 5_000
        assert ev_ss_f.stats.spirit_unreserved >= 0
        assert "<Spectre " in ev_ss_f.pob_xml and best_s.id in ev_ss_f.pob_xml
        ev_ss_xml = w.evaluate_xml(ev_ss_f.pob_xml)
        assert ev_ss_xml.ok
        assert abs(ev_ss_xml.stats.effective_dps - ev_ss_f.stats.effective_dps) / ev_ss_f.stats.effective_dps < 0.001
    finally:
        w.close()


def test_secondary_group_support_compatibility_stripped_in_pob2() -> None:
    import xml.etree.ElementTree as ET
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import (
        HONEST_BOSS_CONFIG,
        SPIRIT_SUPPORT_MAP,
        _build_spec_dict,
        _pick_utility_skill_groups,
    )

    gd = load_game_data(CACHE_DIR, auto_extract=True)

    # 1. Contagion utility attaches the real Unleash SUPPORT gem (never the active Unleash skill!)
    ed = gd.find_gem("Essence Drain")
    u_ed = _pick_utility_skill_groups(gd, ed)
    ct_grp = next((g for g in u_ed if "contagion" in g.get("label", "").lower()), None)
    assert ct_grp is not None
    unleash_entries = [g for g in ct_grp["gems"] if g["name"] == "Unleash"]
    assert len(unleash_entries) == 1
    assert unleash_entries[0]["id"] == gd.support_gems_by_name["Unleash"].id

    # 2. Dead entries cleaned from SPIRIT_SUPPORT_MAP
    assert all(n != "Innervate" for n, _ in SPIRIT_SUPPORT_MAP["herald of thunder"])
    assert SPIRIT_SUPPORT_MAP["herald of plague"] == []
    assert SPIRIT_SUPPORT_MAP["overwhelming presence"] == []

    # 3. Live PoB2 engine_bridge.lua strips incompatible supports automatically on export!
    ranger = gd.find_class("Ranger")
    de = gd.find_ascendancy(ranger, "Deadeye")
    la = gd.find_gem("Lightning Arrow")
    gear = synthesize_gear_plan(gd, la, tier_name="endgame", char_level=95, ascendancy_name="Deadeye")
    hot = gd.gems_by_name["Herald of Thunder"]
    inn = gd.support_gems_by_name["Innervate"]
    mag = gd.support_gems_by_name["Magnified Area II"]
    unearth = gd.gems_by_name["Unearth"]
    multi = gd.support_gems_by_name["Multishot II"]
    pdur = gd.support_gems_by_name["Prolonged Duration II"]
    fake_utils = [
        {
            "label": "Probe HoT",
            "enabled": True,
            "includeInFullDPS": False,
            "gems": [
                {"id": hot.id, "name": hot.name, "level": 20, "quality": 0},
                {"id": inn.id, "name": inn.name, "level": 1, "quality": 0},   # Incompatible!
                {"id": mag.id, "name": mag.name, "level": 1, "quality": 0},   # Compatible!
            ],
        },
        {
            "label": "Probe Unearth",
            "enabled": True,
            "includeInFullDPS": False,
            "gems": [
                {"id": unearth.id, "name": unearth.name, "level": 20, "quality": 0},
                {"id": multi.id, "name": multi.name, "level": 1, "quality": 0},  # Incompatible!
                {"id": pdur.id, "name": pdur.name, "level": 1, "quality": 0},    # Compatible!
            ],
        },
    ]
    spec = _build_spec_dict(
        ranger, de, 95, la, [], [], gear, [], {}, 20, 20, HONEST_BOSS_CONFIG,
        include_exports=True, utility_groups=fake_utils, game_data=gd,
    )
    w = PoBWorker()
    try:
        ev = w.evaluate_spec(spec)
        assert ev.ok and ev.pob_xml
        root = ET.fromstring(ev.pob_xml)
        by_lbl = {
            sk.attrib.get("label", ""): [g.attrib.get("nameSpec", "") for g in sk.findall("Gem")]
            for sk in root.findall(".//Skills//Skill")
        }
        assert "Innervate" not in by_lbl["Probe HoT"] and "Magnified Area II" in by_lbl["Probe HoT"]
        assert "Multishot II" not in by_lbl["Probe Unearth"] and "Prolonged Duration II" in by_lbl["Probe Unearth"]
    finally:
        w.close()


def test_extracted_item_bases_have_display_names_not_metadata_ids() -> None:
    gd = load_game_data(CACHE_DIR, auto_extract=True)
    assert len(gd.bases) > 500
    assert not any(str(b.get("name", "")).startswith("Metadata/") for b in gd.bases)
    for required_type in ("Bow", "Wand", "Amulet", "Ring", "Body Armour", "Sceptre"):
        assert len(gd.bases_by_type.get(required_type, [])) >= 3, f"Missing extracted bases for {required_type}"


def test_duplicate_gem_names_resolve_to_canonical_player_gem() -> None:
    """Duplicate gem display names (e.g. Spark vs UniqueEarthboundTriggeredSpark) must always resolve to the real player gem."""
    gd = load_game_data(CACHE_DIR, auto_extract=True)
    for name, expected_id_substr in (
        ("Spark", "SkillGemSpark"),
        ("Ember Fusillade", "SkillGemEmberFusillade"),
        ("Lightning Bolt", "SkillGemLightningBolt"),
    ):
        g = gd.gems_by_name.get(name)
        if g is not None:
            assert g.id.endswith(expected_id_substr), f"{name} resolved to wrong variant: {g.id}"
            assert "trigger" not in {t.lower() for t in g.tags}, f"{name} resolved to triggered variant: {g.id}"


def test_honest_meta_dps_multiplier_skips_double_throttle_when_pob2_computes_trigger_rate() -> None:
    """PoB2 #2589+ natively computes Meta Energy trigger rates; scoring must not double-throttle when skill_trigger_rate > 0."""
    from poe2_engine.pob_runtime import BuildStats
    from poe2_engine.scoring import honest_meta_dps_multiplier

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    coc = gd.find_gem("Cast on Critical")
    stats_legacy = BuildStats.from_dict({"critChance": 10.0, "skillTriggerRate": 0.0})
    stats_native = BuildStats.from_dict({"critChance": 10.0, "skillTriggerRate": 0.25})
    assert honest_meta_dps_multiplier(coc, stats_legacy) < 0.35
    assert honest_meta_dps_multiplier(coc, stats_native) == 1.0


def test_tree_1_0_duelist_shadow_variants_and_exclusivity() -> None:
    """Verify PoE2 1.0 Duelist & Shadow optimization, Master at Arms single-Mastery legality, and <VariantOverride> round-trip."""
    import pytest
    import xml.etree.ElementTree as ET
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.economy import load_economy_snapshot
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict, _pick_spirit_gems
    from poe2_engine.tree_optimizer import optimize_passive_tree

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    if gd.tree_version == "0_5":
        pytest.skip("Tree 1_0+ test skipped on 0_5 passive tree")

    econ = load_economy_snapshot(allow_network=False)
    tier = BUDGET_TIERS["endgame"]
    ls = gd.find_gem("Lightning Spear")
    pb = gd.find_gem("Poisonburst Arrow")

    w = PoBWorker()
    try:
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
    finally:
        w.close()


def test_issue5_cli_build_use_combos_and_issue6_mcp_audit_pob(tmp_path: Path) -> None:
    """Regression test for GitHub Issues #5 (cli.build use_combos NameError) and #6 (poe2_audit_pob to_dict & share-code/path inputs)."""
    import inspect
    from typer.testing import CliRunner

    from poe2_engine.audit import AuditCheck, EngineAuditReport, PoBDiffReport
    from poe2_engine.cli import app, build as cli_build_cmd
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.mcp_server import poe2_audit_pob
    from poe2_engine.optimizer import _build_spec_dict, _pick_spirit_gems

    # 1. Issue #5: cli.build defines `use_combos` parameter and CLI accepts --use-combos / --no-use-combos
    sig = inspect.signature(cli_build_cmd)
    assert "use_combos" in sig.parameters
    runner = CliRunner()
    help_res = runner.invoke(app, ["build", "--help"])
    assert help_res.exit_code == 0
    assert "--use-combos" in help_res.stdout and "--no-use-combos" in help_res.stdout

    # 2. Issue #6: AuditCheck, EngineAuditReport, and PoBDiffReport implement JSON-serializable .to_dict()
    chk = AuditCheck(subsystem="Test", status="PASS", details="ok")
    eng_rep = EngineAuditReport(tree_version="1_0", checks=[chk], sample_builds={"Test": {"dps": 1.0}})
    diff_rep = PoBDiffReport(
        reference_class="Ranger",
        reference_ascendancy="Deadeye",
        reference_skill="Ice Shot",
        reference_level=95,
        reference_stats={"effectiveDPS": 1000.0},
        reference_inspection={},
        potential_padding_flags=[],
        engine_match_tier="endgame",
        engine_stats={"effective_dps": 1200.0},
        gaps_detected=[],
    )
    assert json.loads(json.dumps(chk.to_dict()))["status"] == "PASS"
    assert json.loads(json.dumps(eng_rep.to_dict()))["checks"][0]["subsystem"] == "Test"
    assert json.loads(json.dumps(diff_rep.to_dict()))["reference_ascendancy"] == "Deadeye"

    # 3. Live poe2_audit_pob supports raw XML, PoB2 share codes, AND .xml file paths without falling back to default Punch
    gd = load_game_data(CACHE_DIR, auto_extract=True)
    econ = load_economy_snapshot(allow_network=False)
    ranger = gd.find_class("Ranger")
    de = gd.find_ascendancy(ranger, "Deadeye")
    gem = gd.find_gem("Ice Shot")
    gear = synthesize_gear_plan(gd, gem, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Deadeye")
    sp = _pick_spirit_gems(gd, gem, max_spirit=180, defense_profile=gear.defense_profile)
    w = PoBWorker()
    try:
        ev = w.evaluate_spec(
            _build_spec_dict(
                ranger, de, 95, gem, [], sp, gear, [], {}, 20, 20, HONEST_BOSS_CONFIG,
                include_exports=True, game_data=gd,
            )
        )
        assert ev.ok and ev.pob_xml
    finally:
        w.close()

    xml_text = ev.pob_xml
    share_code = encode_pob_code(xml_text)
    xml_file = tmp_path / "deadeye_ice_shot.xml"
    xml_file.write_text(xml_text, encoding="utf-8")

    for payload in (xml_text, share_code, str(xml_file)):
        res = poe2_audit_pob(payload, budget_tier="endgame")
        assert res["ok"] is True
        aud = res["audit"]
        assert aud["reference_class"] == "Ranger"
        assert aud["reference_ascendancy"] == "Deadeye"
        assert aud["reference_skill"] == "Ice Shot"
        assert aud["reference_level"] == 95
        assert float(aud["reference_stats"]["effectiveDPS"]) > 0


def test_tier0_skill_unlock_progression_spectre_companion_ascendancy_and_unique() -> None:
    """Verify Summon Spectre, Tamed Companion, Ascendancy skills, and Unique-granted skills never appear at Stage 1 Lv 14."""
    from poe2_engine.config import LEVELING_CHECKPOINTS
    from poe2_engine.leveling import _candidate_leveling_skills
    from poe2_engine.site_exporter import _build_leveling_roadmap
    from poe2_engine.trainer import ArchiveEntry

    gd = load_game_data(CACHE_DIR, auto_extract=True)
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







