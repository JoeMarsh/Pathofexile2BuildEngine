"""Unit & Headless PoB2 integration tests for the offline Six-Act Campaign Boss Benchmark."""

from __future__ import annotations

import copy
import math
from pathlib import Path

import networkx as nx
import pytest

from poe2_engine.campaign_boss_benchmark import (
    CI_NODE_ID,
    DEFAULT_PACK_DIR,
    FALLBACK_ZIP_PATHS,
    benchmark_build_against_campaign_bosses,
    build_act_boss_form_config,
    build_act_encounter_player_config,
    collect_runtime_pin_metadata,
    compute_form_armour_evasion,
    construct_act_checkpoint_spec,
    load_campaign_boss_pack,
    load_exported_build_json,
    parse_form_resistance_info,
    replay_act_encounter,
    validate_campaign_boss_pack,
)
from poe2_engine.config import (
    BUDGET_TIERS,
    HONEST_BOSS_CONFIG,
    HONEST_CAMPAIGN_CONFIG,
    campaign_config_for_level,
)
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.optimizer import _build_spec_dict
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.scoring import score_evaluation


@pytest.fixture(scope="module")
def game_data():
    return load_game_data()


@pytest.fixture(scope="module")
def empty_econ():
    return load_economy_snapshot(allow_network=False)


@pytest.fixture(scope="module")
def pob_worker():
    return PoBWorker()


_HAS_CAMPAIGN_PACK = DEFAULT_PACK_DIR.exists()
_SKIP_NO_PACK = pytest.mark.skipif(
    not _HAS_CAMPAIGN_PACK,
    reason=f"External campaign boss benchmark pack not present at {DEFAULT_PACK_DIR}",
)


@_SKIP_NO_PACK
def test_offline_pack_validation_directory_and_zip():
    pack_dir = load_campaign_boss_pack(DEFAULT_PACK_DIR)
    assert pack_dir.source_kind == "directory"
    val_dir = validate_campaign_boss_pack(pack_dir)
    assert val_dir["valid"] is True
    assert val_dir["encounters"] == 6
    assert val_dir["pools"] == 13
    assert val_dir["total_active_s"] == 717
    assert val_dir["segments"] == 46
    assert val_dir["events"] == 291
    assert val_dir["timeline_seconds"] == 1081
    assert val_dir["boss_records"] == 76
    assert val_dir["hit_profiles"] == 40
    assert val_dir["hit_tests"] == 94
    assert val_dir["observations"] == 27

    # Also verify direct offline .zip loading without extraction if zip is present
    existing_zips = [p for p in FALLBACK_ZIP_PATHS if p.is_file()]
    if existing_zips:
        pack_zip = load_campaign_boss_pack(existing_zips[0])
        assert pack_zip.source_kind == "zip"
        val_zip = validate_campaign_boss_pack(pack_zip)
        assert val_zip == val_dir


@_SKIP_NO_PACK
def test_unknown_resistances_and_unsampled_forms_never_coerced_to_zero():
    pack = load_campaign_boss_pack(DEFAULT_PACK_DIR)
    val = validate_campaign_boss_pack(pack)

    # Act 4 KaruiCaptainBoss at area_level 53 has an unresolved Fire breakpoint between (45, 15) and (64, 20)
    f4 = pack.encounter_for_act(4)["form_stats"]["KaruiCaptainBoss"]
    fire_info = parse_form_resistance_info(f4, "fire")
    assert fire_info["unique_status"] == "unknown"
    assert fire_info["unique_pct"] is None
    assert fire_info["unique_bracket"] == (15, 20)
    assert fire_info["normal_pct"] == 30

    base_cfg = build_act_encounter_player_config(4, 53)
    cfg_lo, sum_lo = build_act_boss_form_config(base_cfg, f4, resistance_mode="unique_low")
    cfg_hi, sum_hi = build_act_boss_form_config(base_cfg, f4, resistance_mode="unique_high")
    cfg_nm, _ = build_act_boss_form_config(base_cfg, f4, resistance_mode="normal")
    assert cfg_lo["enemyFireResist"] == 15
    assert cfg_hi["enemyFireResist"] == 20
    assert cfg_nm["enemyFireResist"] == 30
    assert "fire" in sum_lo["unknown_unique_elements"]
    assert "fire" in sum_hi["unknown_unique_elements"]

    # Four distinct encounter forms have zero sampled attacks in act-hits-27379638.csv
    unsampled_names = {u["form"] for u in val["unsampled_pool_forms"]}
    assert unsampled_names == {
        "DoryaniPast",
        "KaruiCaptainBoss2",
        "KaruiCaptainBoss3",
        "TheBeastPhase2",
    }


@_SKIP_NO_PACK
def test_replay_parity_no_overkill_carryover_and_encounter_sensitivities():
    pack = load_campaign_boss_pack(DEFAULT_PACK_DIR)

    # Overkill on Pool 1 must NEVER carry forward into Pool 2
    geonor = pack.encounter_for_act(1)
    rep_split = replay_act_encounter(
        geonor,
        dps_by_form={"BaronHumanForm": 10_000.0, "BaronCorruptedWolfForm": 10.0},
    )
    assert rep_split["pools"][0]["shortfall"] == 0.0
    assert rep_split["pools"][0]["reached_by_t_s"] == 1
    # Wolf phase has 97s active * 10 DPS = 970 damage against 11,852 HP -> shortfall 10,882.0 (zero carryover!)
    assert rep_split["pools"][1]["active_s"] == 97
    assert rep_split["pools"][1]["shortfall"] == round(11852.0 - 970.0, 2)
    assert rep_split["all_pools_cleared_on_schedule"] is False

    # Act 6 cinematic (64s) + intro (6s) + transition (14s) + outro (1s) = 85s excluded from combat clock
    beast = pack.encounter_for_act(6)
    rep_beast_100 = replay_act_encounter(beast, dps=15_000.0, beast_middle=1.0)
    rep_beast_075 = replay_act_encounter(beast, dps=15_000.0, beast_middle=0.75)
    assert rep_beast_100["excluded_noncombat_s"] == 85
    assert rep_beast_100["combat_clock_s"] == 177  # 156 active + 21 limited
    assert rep_beast_100["pools"][1]["target_life"] == 539661.0
    assert rep_beast_075["pools"][1]["target_life"] == 404745.75

    # Act 2 Jamanra +10% refill & Act 3 Doryani +20% Pool 1 shield sensitivity
    rep_jam = replay_act_encounter(pack.encounter_for_act(2), jamanra_refill_extra_fraction=0.10)
    assert math.isclose(rep_jam["pools"][0]["target_life"], 110838 * 1.10, rel_tol=1e-9)
    rep_dor = replay_act_encounter(pack.encounter_for_act(3), doryani_shield_extra_fraction=0.20)
    assert math.isclose(rep_dor["pools"][0]["target_life"], 88092 * 1.40, rel_tol=1e-6)  # (0.50 + 0.20) / 0.50 = 1.4x


@_SKIP_NO_PACK
def test_pob_worker_enemy_overrides_and_hit_test_mitigation(game_data, empty_econ, pob_worker):
    pack = load_campaign_boss_pack(DEFAULT_PACK_DIR)
    sorc = next(c for c in game_data.classes.values() if c.name == "Sorceress")
    chrono = next(a for a in sorc.ascendancies if a.name == "Chronomancer")
    frostbolt = game_data.gems_by_name["Frostbolt"]
    gear = synthesize_gear_plan(
        game_data, frostbolt, tier_name="campaign_early", char_level=31, economy=empty_econ, max_divines=0.0
    )

    # Act 2 Jamanra (PerennialKing, Lv 31): Cold vulnerability (-15% unique / -30% normal) vs stock PoB "+30%" Boss
    jamanra_stat = pack.encounter_for_act(2)["form_stats"]["PerennialKing"]
    base_p_cfg = build_act_encounter_player_config(2, 31)
    cfg_stock, _ = build_act_boss_form_config(base_p_cfg, jamanra_stat, resistance_mode="pob_default_boss")
    cfg_uniq, _ = build_act_boss_form_config(base_p_cfg, jamanra_stat, resistance_mode="unique_low")
    cfg_norm, _ = build_act_boss_form_config(base_p_cfg, jamanra_stat, resistance_mode="normal")

    def _eval_with_cfg(c_dict, extra_nodes=()):
        sp = _build_spec_dict(
            sorc, chrono, 31, frostbolt, [], [], gear, list(extra_nodes), {}, 9, 0, c_dict,
            include_exports=False, game_data=game_data,
        )
        res = pob_worker.evaluate_spec(sp)
        assert res.ok, res.error
        return res

    ev_stock = _eval_with_cfg(cfg_stock)
    ev_uniq = _eval_with_cfg(cfg_uniq)
    ev_norm = _eval_with_cfg(cfg_norm)

    # Pure cold spell with 0 penetration: DPS must scale linearly with (1 - enemyColdResist / 100)
    # Stock Boss = +30% (0.70x), Unique = -15% (1.15x), Normal = -30% (1.30x)
    assert math.isclose(ev_uniq.stats.effective_dps / ev_stock.stats.effective_dps, 1.15 / 0.70, rel_tol=1e-3)
    assert math.isclose(ev_norm.stats.effective_dps / ev_stock.stats.effective_dps, 1.30 / 0.70, rel_tol=1e-3)

    # Verify ENGINE_EVAL_HIT_TESTS multi-component single-hit mitigation & read-only non-mutation
    dps_before = ev_uniq.stats.effective_dps
    hit_out = pob_worker.evaluate_hit_tests([
        {
            "id": "split_elem_slam",
            "physical_raw": 100.0,
            "fire_raw": 0.0,
            "cold_raw": 200.0,
            "lightning_raw": 0.0,
            "chaos_raw": 0.0,
            "cannot_block_flag": 1,
            "cannot_parry_flag": 1,
            "kind": "attack",
        },
        {
            "id": "pure_chaos_probe",
            "physical_raw": 0.0,
            "fire_raw": 0.0,
            "cold_raw": 0.0,
            "lightning_raw": 0.0,
            "chaos_raw": 50.0,
            "cannot_block_flag": 0,
            "cannot_parry_flag": 0,
            "kind": "spell",
        },
    ])
    assert hit_out["ok"] is True
    init_es = float(hit_out["initial"]["es"])
    init_life = float(hit_out["initial"]["life"])
    r_slam, r_chaos = hit_out["results"]
    assert r_slam["cannotBlock"] is True
    assert r_slam["blockApplicable"] is False
    assert r_slam["mitigatedByType"]["Physical"] > 0
    assert r_slam["mitigatedByType"]["Cold"] > 0

    # In PoE2, Chaos removes 2x from Energy Shield before touching Life!
    if init_es >= 120.0:
        chaos_mit = float(r_chaos["mitigatedTotal"])
        es_lost = init_es - float(r_chaos["esAfter"])
        assert math.isclose(es_lost, 2.0 * chaos_mit, abs_tol=0.3)
        assert math.isclose(float(r_chaos["lifeAfter"]), init_life, abs_tol=0.2)

    # Confirm Chaos Inoculation grants complete Chaos immunity in ENGINE_EVAL_HIT_TESTS
    ci_path = nx.shortest_path(game_data.main_graph, sorc.start_node_id, CI_NODE_ID)[1:]
    ev_ci = _eval_with_cfg(cfg_uniq, extra_nodes=ci_path)
    assert ev_ci.stats.life == 1.0
    ci_hit = pob_worker.evaluate_hit_tests([
        {
            "id": "ci_massive_chaos",
            "physical_raw": 0.0,
            "fire_raw": 0.0,
            "cold_raw": 0.0,
            "lightning_raw": 0.0,
            "chaos_raw": 50_000.0,
            "cannot_block_flag": 1,
            "cannot_parry_flag": 1,
            "kind": "spell",
        }
    ])
    assert ci_hit["ok"] is True
    assert ci_hit["results"][0]["mitigatedTotal"] == 0.0
    assert ci_hit["results"][0]["survivesUnavoided"] is True

    # Re-evaluating original spec yields bit-for-bit identical DPS (no worker state corruption)
    ev_uniq_after = _eval_with_cfg(cfg_uniq)
    assert ev_uniq_after.stats.effective_dps == dps_before


@_SKIP_NO_PACK
def test_player_level_decoupled_from_fixed_enemy_level_and_baseline_unchanged(game_data, empty_econ, pob_worker):
    pack = load_campaign_boss_pack(DEFAULT_PACK_DIR)
    sample_files = sorted((Path(__file__).resolve().parents[1] / "site" / "data" / "exports").glob("*.json"))
    if not sample_files:
        pytest.skip("Requires a local export-site catalogue")
    build_id = sample_files[0].stem
    bdoc = load_exported_build_json(build_id)

    # Snapshot baseline HONEST_CAMPAIGN_CONFIG, campaign_config_for_level & score_evaluation before benchmark
    orig_campaign_const = copy.deepcopy(HONEST_CAMPAIGN_CONFIG)
    orig_boss_const = copy.deepcopy(HONEST_BOSS_CONFIG)
    orig_lvl28_cfg = campaign_config_for_level(28)

    ckpt_under = construct_act_checkpoint_spec(
        pob_worker, game_data, empty_econ, bdoc, act=1, encounter_area_level=15, player_level=13
    )
    ckpt_over = construct_act_checkpoint_spec(
        pob_worker, game_data, empty_econ, bdoc, act=1, encounter_area_level=15, player_level=24
    )

    # Player level changes character progression, while enemy area_level, Act 1 res penalty & Act 1 quest gates stay fixed!
    assert ckpt_under["player_level"] == 13
    assert ckpt_over["player_level"] == 24
    assert ckpt_under["enemy_area_level"] == 15
    assert ckpt_over["enemy_area_level"] == 15
    assert ckpt_under["spec"]["config"]["enemyLevel"] == 15
    assert ckpt_over["spec"]["config"]["enemyLevel"] == 15
    assert ckpt_under["spec"]["config"]["resistancePenalty"] == 0
    assert ckpt_over["spec"]["config"]["resistancePenalty"] == 0
    # Even at player_level=24, an Act 1 character must NOT have Act 3 Ignagduk (+30 Spirit) enabled!
    assert ckpt_over["spec"]["config"]["questAct 3Azak BogIgnagduk"] is False
    assert ckpt_over["passive_count"] > ckpt_under["passive_count"]

    # Run full Act 1 & Act 4 benchmark on this build and verify metadata & baseline invariance
    rep = benchmark_build_against_campaign_bosses(
        pob_worker, game_data, empty_econ, pack, bdoc, acts=(1, 4)
    )
    meta = collect_runtime_pin_metadata(pack)
    assert rep["metadata"]["snapshot_steam_build"] == "27379638"
    assert rep["metadata"]["benchmark_enabled_in_ranking"] is False
    assert meta["pob_revision"] != "unknown"
    assert meta["engine_revision"] != "unknown"
    assert [a["enemy_area_level"] for a in rep["acts"]] == [15, 53]

    # Verify baseline constants, campaign_config_for_level, and score_evaluation are 100% untouched
    assert HONEST_CAMPAIGN_CONFIG == orig_campaign_const
    assert HONEST_BOSS_CONFIG == orig_boss_const
    assert campaign_config_for_level(28) == orig_lvl28_cfg

    ev_under = pob_worker.evaluate_spec(ckpt_under["spec"])
    sc1 = score_evaluation(ev_under, BUDGET_TIERS["league_start"], ckpt_under["active_gem"], estimated_divines=0.0)
    sc2 = score_evaluation(ev_under, BUDGET_TIERS["league_start"], ckpt_under["active_gem"], estimated_divines=0.0)
    assert sc1.overall == sc2.overall


@_SKIP_NO_PACK
def test_xesht82_overwhelm_and_9stage_curve_classifier(game_data, empty_econ, pob_worker):
    from poe2_engine.campaign_boss_benchmark import evaluate_xesht_stage_check
    from poe2_engine.lifecycle_curve import (
        STAGE_PAR_DPS_ANCHORS,
        STAGE_PAR_EHP_ANCHORS,
        UNIFIED_LIFECYCLE_CHECKPOINTS,
        normalize_catalog_power_curves,
    )

    assert len(UNIFIED_LIFECYCLE_CHECKPOINTS) == 9
    assert [cp.level for cp in UNIFIED_LIFECYCLE_CHECKPOINTS] == [15, 31, 45, 53, 60, 64, 88, 92, 95]

    # Verify Physical Overwhelm (20% PDR penalty) increases mitigated physical hit on an armoured Warrior
    warr = next(c for c in game_data.classes.values() if c.name == "Warrior")
    smith = next(a for a in warr.ascendancies if a.name == "Smith of Kitava")
    sunder = game_data.gems_by_name["Sunder"]
    gear = synthesize_gear_plan(game_data, sunder, tier_name="endgame", char_level=95, economy=empty_econ)
    sp = _build_spec_dict(warr, smith, 95, sunder, [], [], gear, [warr.start_node_id], {}, 20, 20, dict(HONEST_BOSS_CONFIG), game_data=game_data)
    ev = pob_worker.evaluate_spec(sp)
    assert ev.ok and ev.stats.armour > 500
    ht_res = pob_worker.evaluate_hit_tests([
        {"id": "no_pen", "physical_raw": 1485.41, "phys_reduction_penalty_pct": 0.0, "kind": "attack"},
        {"id": "pen_20", "physical_raw": 1485.41, "phys_reduction_penalty_pct": 20.0, "kind": "attack"},
    ])
    assert ht_res["ok"] is True
    assert ht_res["results"][1]["mitigatedTotal"] > ht_res["results"][0]["mitigatedTotal"]

    x82 = evaluate_xesht_stage_check(pob_worker, sp, 450_000.0, scenario_level=82)
    assert x82 is not None
    assert x82["provisional"] is True
    assert x82["areaLvl"] == 82
    assert x82["pass60"] is True
    assert x82["worstSkill"] is not None

    # Regression test for live website screenshot bug: an early-peaking build with starterViable=False
    # whose Endgame Par tapers BELOW 0-Uniq Par must NEVER be labeled "Gear / Spike Scaler"!
    builds_out = {
        "gemling_test": {
            "id": "gemling_test",
            "mainSkill": "Fragmentation Rounds",
            "starterViable": False,
            "dps": 158_993.0,
            "ehp": 12_012.0,
            "uniques": [{"name": "Test Unique"}],
        }
    }
    exports_out = {
        "gemling_test": {
            "levelingStages": [
                {
                    "stage": i + 1,
                    "level": cp.level,
                    "skill": "Fragmentation Rounds",
                    "pobDps": STAGE_PAR_DPS_ANCHORS[i] * (2.5 if i < 6 else 0.45),
                    "pobEhp": STAGE_PAR_EHP_ANCHORS[i] * (1.1 if i < 6 else 0.45),
                }
                for i, cp in enumerate(UNIFIED_LIFECYCLE_CHECKPOINTS)
            ]
        }
    }
    normalize_catalog_power_curves(builds_out, exports_out)
    pc = builds_out["gemling_test"]["powerCurve"]
    assert pc["tag"] == "Early Cruiser · Soft Ceiling", pc
    assert "Late-blooming" not in pc["summary"], pc


def test_waystone_mapping_pack_and_opt_in_interleaved_sim(game_data, empty_econ, pob_worker):
    from poe2_engine.sim import _level_aware_evasion_avoid_prob, simulate_map_run
    from poe2_engine.waystone_map_benchmark import (
        evaluate_route_synthetic_pace,
        evaluate_waystone_stage_summary,
        load_waystone_map_pack,
        validate_waystone_map_pack,
    )

    wpack = load_waystone_map_pack()
    val = validate_waystone_map_pack(wpack)
    assert val["ok"] is True
    assert val["scenarios"] == 5
    assert val["routes"] == 30
    assert val["hit_tests"] == 610
    assert val["level_accuracies"] == {65: 1114, 69: 1300, 74: 1572, 79: 1893}

    # Verify post-boss cleanup tracking on T10 MapGreenhouse compact (`cleanup: true`)
    r_gh = wpack.route_by_id("t10-MapGreenhouse-compact")
    p_gh = evaluate_route_synthetic_pace(
        r_gh, dps=70_000.0, boss_dps=130_000.0, coverage=3.0, speed_mps=5.0, floor_s=0.35, overlap=0.0
    )
    assert p_gh["cleanup_after_boss"] is True
    assert p_gh["objective_s"] > p_gh["boss_defeat_s"]

    # Verify paired T15 vs T15 Juiced stage summary applies +37 ele res & +28% life slowdown once
    ws_juiced = evaluate_waystone_stage_summary(
        "t15_juiced",
        clear_dps=220_000.0,
        boss_dps=280_000.0,
        move_speed_mod=1.25,
        coverage_factor=4.5,
        phys_max_hit=6500.0,
        ele_max_hit=18000.0,
        pool=4200.0,
        elemental_damage_share=0.80,
        pack=wpack,
    )
    assert ws_juiced["provisional"] is True
    assert ws_juiced["juicedSlowdownPct"] is not None and ws_juiced["juicedSlowdownPct"] > 10.0

    # Verify cached Lv 82 evade_chance does NOT mask effective T1 (65) vs T15 (79) accuracy!
    ranger = next(c for c in game_data.classes.values() if c.name == "Ranger")
    deadeye = next(a for a in ranger.ascendancies if a.name == "Deadeye")
    la = game_data.gems_by_name["Lightning Arrow"]
    gear = synthesize_gear_plan(game_data, la, tier_name="endgame", char_level=92, economy=empty_econ)
    sp = _build_spec_dict(ranger, deadeye, 92, la, [], [], gear, [ranger.start_node_id], {}, 20, 20, dict(HONEST_BOSS_CONFIG), game_data=game_data)
    ev = pob_worker.evaluate_spec(sp)
    assert ev.ok and ev.stats.evasion > 500
    ev65 = _level_aware_evasion_avoid_prob(ev.stats, 65, accuracy_base=1114)
    ev79 = _level_aware_evasion_avoid_prob(ev.stats, 79, accuracy_base=1893)
    assert ev65 > ev79

    # Baseline simulate_map_run (`interleaved=False`) remains deterministic & tracks raw completed_maps_per_elapsed_hour while omitting interleaved route_id
    base1 = simulate_map_run(ev.stats, main_gem=la, profile="waystone_t10", runs=4, seed=4242, interleaved=False)
    base2 = simulate_map_run(ev.stats, main_gem=la, profile="waystone_t10", runs=4, seed=4242, interleaved=False)
    assert base1 == base2
    assert base1.route_id is None and base1.completed_maps_per_elapsed_hour is not None

    # Opt-in interleaved run tracks separate completed_maps_per_elapsed_hour & post-boss cleanup objective
    inter_obj = simulate_map_run(
        ev.stats,
        main_gem=la,
        profile="waystone_t10",
        runs=4,
        seed=4242,
        interleaved=True,
        interleaved_route=r_gh,
        stop_at_objective=True,
    )
    assert inter_obj.completed_maps_per_elapsed_hour is not None
    assert inter_obj.effective_enemy_level == 74
    assert inter_obj.effective_enemy_accuracy == 1572.0
    if inter_obj.boss_defeat_seconds is not None and inter_obj.objective_seconds is not None:
        assert inter_obj.objective_seconds >= inter_obj.boss_defeat_seconds
