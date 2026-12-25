"""End-to-end verification tests: MAP-Elites training, archives, parallel workers, Day-0 search, and schedulers."""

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


def test_boss_map_simulator_and_map_elites_training(tmp_path: Path, game_data, economy, pob_worker) -> None:
    from poe2_engine.sim import simulate_build_suite
    from poe2_engine.trainer import train_on_simulator

    gd = game_data
    econ = economy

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
    with nullcontext(pob_worker) as w:
        ev = w.evaluate_xml(xml_files[0].read_text(encoding="utf-8"))
        sim_rep = simulate_build_suite(ev, boss_runs=5, map_runs=3)
        assert sim_rep.pinnacle_boss.runs == 5  # one fight per rung
        assert sim_rep.t15_map.maps_per_hour > 0
        assert sim_rep.combined_sim_score >= 0


def test_parallel_map_elites_training(tmp_path: Path, game_data, economy) -> None:
    from poe2_engine.trainer import train_on_simulator

    gd = game_data
    econ = economy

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


def test_day0_all_skills_factorized_bandit_and_tree_crossover(tmp_path: Path, game_data, economy) -> None:
    import random
    import networkx as nx

    from poe2_engine.optimizer import enumerate_archetypes
    from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive, train_on_simulator
    from poe2_engine.tree_optimizer import (
        _keywords_for_skill,
        build_initial_connected_tree,
        crossover_passive_trees,
    )

    gd = game_data
    econ = economy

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
