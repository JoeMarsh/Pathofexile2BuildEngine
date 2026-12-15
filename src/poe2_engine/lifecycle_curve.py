"""Unified Build Playstyle Variants (Balanced / Softcore / Hardcore), 7-Stage Lifecycle Back-Projection,
and Headless PoB2 Progression Power Curve (Lv 14 -> Lv 95 BiS)."""

from __future__ import annotations

import copy
import math
from typing import Any

from poe2_engine.config import (
    BUDGET_TIERS,
    HONEST_BOSS_CONFIG,
    LevelingCheckpoint,
    campaign_config_for_level,
)
from poe2_engine.data_extractor import AscendancyInfo, ClassInfo, GameData, GemInfo
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import cap_charms_to_belt, synthesize_gear_plan
from poe2_engine.optimizer import (
    _build_spec_dict,
    _pick_spirit_gems,
    _pick_utility_skill_groups,
    _solve_exact_minion_count,
    infer_earned_config,
    prune_unwitnessed_utility_groups,
)
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import encode_pob_code
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
from poe2_engine.scoring import score_evaluation
from poe2_engine.sim import simulate_build_suite
from poe2_engine.synergy import get_synergy_graph
from poe2_engine.trainer import (
    ArchiveEntry,
    _alloc_notable_names,
    _apply_saved_uniques,
    fit_off_attribute_gem_levels,
    resolve_main_gem_index,
    resolve_totem_limit,
    set_main_skill_count,
    solve_companion_minion_army_count,
    sync_main_skill_stat_set,
)
from poe2_engine.tree_optimizer import repair_attribute_choices
from poe2_engine.uniques import repair_rare_item_attributes
from poe2_engine.verifier import witness_earned_config

CI_NODE_ID = 56349

# 7 Unified Lifecycle & Budget Milestones (0-Respec Connected Prefix + Starter/SSF -> Mid-Game -> Endgame BiS)
UNIFIED_LIFECYCLE_CHECKPOINTS: tuple[LevelingCheckpoint, ...] = (
    LevelingCheckpoint(14, "Act 1 Boss", 10, 5, 2, 17, 0, "campaign_early", 14),
    LevelingCheckpoint(28, "Act 2–3 Campaign", 22, 8, 3, 33, 2, "campaign_early", 28),
    LevelingCheckpoint(45, "Act 4–6 Campaign", 41, 11, 3, 56, 4, "campaign_mid", 45),
    LevelingCheckpoint(65, "Early Waystones (T1–T5)", 58, 15, 4, 88, 6, "starter", 65),
    LevelingCheckpoint(88, "Starter / SSF (0 Uniques)", 78, 19, 4, 111, 6, "ssf", 74),
    LevelingCheckpoint(92, "Mid-Game (≤25 Div)", 88, 20, 5, 115, 8, "mid", 79),
    LevelingCheckpoint(95, "Endgame BiS", 95, 20, 5, 118, 8, "endgame", 82),
)

# Encounter-anchored Par targets (blended 50/50 in log-space with live cross-catalog medians)
STAGE_PAR_DPS_ANCHORS: tuple[float, ...] = (
    450.0,      # Stage 1: Lv 14 Act 1 Boss
    2_200.0,    # Stage 2: Lv 28 Act 2-3 Boss
    9_500.0,    # Stage 3: Lv 45 Act 4-6 Campaign
    28_000.0,   # Stage 4: Lv 65 Early Waystones (T1-T5)
    75_000.0,   # Stage 5: Lv 88 Starter / SSF (0 Uniques, T10 Waystones)
    220_000.0,  # Stage 6: Lv 92 Mid-Game (<=25 Div, T15 Waystones)
    550_000.0,  # Stage 7: Lv 95 Endgame BiS (Juiced T15 / Pinnacle)
)

STAGE_PAR_EHP_ANCHORS: tuple[float, ...] = (
    450.0,
    1_400.0,
    3_800.0,
    9_000.0,
    15_000.0,
    23_000.0,
    32_000.0,
)


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _swap_leaf_passives_for_defense(
    worker: PoBWorker,
    gd: GameData,
    cls: ClassInfo,
    spec: dict[str, Any],
    node_impacts: dict[str, list[float | int]],
    max_swaps: int = 5,
) -> list[int]:
    """Trade up to `max_swaps` pure-offense leaf passives for adjacent high-EHP defensive passives."""
    cur_nodes = [int(n) for n in (spec.get("nodes") or ())]
    asc_set = {n for n in cur_nodes if gd.nodes.get(n, {}).get("ascendancyName")}
    ws_keys = {int(k) for k in (spec.get("weaponSets") or {}) if str(k).isdigit()}
    main_set = {n for n in cur_nodes if n not in asc_set}
    if len(main_set) < 25:
        return cur_nodes

    start_id = cls.start_node_id
    g_main = gd.main_graph

    # Find degree-1 leaves in main_set that have 0% EHP contribution and aren't Keystones/Jewels/WS-split
    sub = g_main.subgraph(main_set | {start_id})
    removable_leaves: list[tuple[float, int]] = []
    for nid in main_set:
        if nid == start_id or nid in ws_keys or nid not in sub:
            continue
        nd = gd.nodes.get(nid) or {}
        if nd.get("isKeystone") or nd.get("isJewelSocket") or nd.get("containJewelSocket") or nd.get("isAttribute"):
            continue
        if sub.degree(nid) != 1:
            continue
        imp = node_impacts.get(str(nid)) or [0.0, 0.0]
        dps_pct = float(imp[0] if len(imp) > 0 else 0.0)
        ehp_pct = float(imp[1] if len(imp) > 1 else 0.0)
        if ehp_pct <= 0.15 and 0.0 <= dps_pct <= 5.5:
            removable_leaves.append((dps_pct, nid))
    removable_leaves.sort(key=lambda r: r[0])
    if not removable_leaves:
        return cur_nodes

    has_ci = CI_NODE_ID in main_set
    def_kws = (
        ("maximum energy shield", "energy shield", "block", "deflection", "evasion", "armour")
        if has_ci
        else ("maximum life", "block", "deflection", "armour also applies", "chaos resistance", "maximum energy shield")
    )
    cand_neighbors: list[int] = []
    seen_nb: set[int] = set(cur_nodes) | {start_id}
    for u in main_set:
        if u not in g_main:
            continue
        for nb in g_main.neighbors(u):
            if nb in seen_nb:
                continue
            seen_nb.add(nb)
            nd = gd.nodes.get(nb) or {}
            if nd.get("isKeystone") or nd.get("isClassStart") or nd.get("ascendancyName"):
                continue
            st_low = " ".join(str(s) for s in (nd.get("stats") or ())).lower()
            if "bypasses energy shield" in st_low or "converted to life" in st_low:
                continue
            if any(kw in st_low for kw in def_kws):
                cand_neighbors.append(nb)
    if not cand_neighbors:
        return cur_nodes

    sc_res = worker.score_passive_nodes(
        node_ids=cand_neighbors[:40],
        include_allocated=False,
        include_keystones=False,
        fast=True,
    )
    scores_map = (sc_res.get("scores") or {}) if sc_res.get("ok") else {}
    best_def_adds: list[tuple[float, int]] = []
    for nb in cand_neighbors[:40]:
        vec = scores_map.get(str(nb))
        if not isinstance(vec, list) or len(vec) < 2:
            continue
        ehp_gain_pct = (math.exp(float(vec[1] or 0.0)) - 1.0) * 100.0
        dps_gain_pct = (math.exp(float(vec[0] or 0.0)) - 1.0) * 100.0
        if ehp_gain_pct >= 1.5 and dps_gain_pct >= -1.0:
            best_def_adds.append((ehp_gain_pct + 0.25 * max(0.0, dps_gain_pct), nb))
    best_def_adds.sort(reverse=True)
    if not best_def_adds:
        return cur_nodes

    n_swaps = min(max_swaps, len(removable_leaves), len(best_def_adds))
    drop_ids = {removable_leaves[i][1] for i in range(n_swaps)}
    add_ids = [best_def_adds[i][1] for i in range(n_swaps)]
    return [n for n in cur_nodes if n not in drop_ids] + add_ids


def evaluate_playstyle_variants(
    worker: PoBWorker,
    gd: GameData,
    econ: EconomySnapshot,
    cls: ClassInfo,
    asc: AscendancyInfo,
    gem: GemInfo,
    base_entry: ArchiveEntry,
    base_spec: dict[str, Any],
    base_ev: Any,
    base_paid_dps: float,
    node_impacts: dict[str, list[float | int]],
    s1b: bool,
    enforce_spirit_fn: Any,
    reconstruct_fn: Any,
    format_skills_fn: Any,
    alt_entries: dict[str, ArchiveEntry] | None = None,
) -> dict[str, Any]:
    """Evaluate Balanced, Softcore, and Hardcore Endgame variants + honest hcViable status."""
    st_bal = base_ev.stats
    clear_gem_bal = gd.gems_by_name.get(base_entry.clear_skill) if (base_entry.clear_skill and not s1b) else None
    sim_bal = simulate_build_suite(
        base_ev, main_gem=gem, boss_runs=8, map_runs=5, playstyle="balanced", tier_name="endgame", clear_gem=clear_gem_bal
    )
    sc_bal = score_evaluation(
        base_ev, BUDGET_TIERS["endgame"], gem, estimated_divines=base_entry.estimated_divines, playstyle="balanced"
    )
    bal_pob_code = encode_pob_code(base_ev.pob_xml) if base_ev.pob_xml else ""
    bal_skills_ui = format_skills_fn(gd, base_spec.get("skills") or [], base_entry)

    def _pack_variant(
        ev_v: Any,
        paid_dps_v: float,
        sim_v: Any,
        score_v: float,
        pob_code_v: str,
        skills_ui_v: list[dict[str, Any]],
        nodes_v: list[int],
    ) -> dict[str, Any]:
        stv = ev_v.stats
        asc_nids = [n for n in nodes_v if gd.nodes.get(int(n), {}).get("ascendancyName")]
        main_nids = [n for n in nodes_v if n not in set(asc_nids)]
        return {
            "dps": round(paid_dps_v, 0),
            "ehp": round(stv.total_ehp, 0),
            "physMaxHit": round(stv.phys_max_hit, 0),
            "eleMaxHit": round(stv.min_ele_max_hit, 0),
            "chaosMaxHit": round(stv.chaos_max_hit, 0),
            "life": round(stv.life, 0),
            "es": round(stv.energy_shield, 0),
            "fireRes": round(stv.fire_res, 0),
            "coldRes": round(stv.cold_res, 0),
            "lightningRes": round(stv.lightning_res, 0),
            "chaosRes": round(stv.chaos_res, 0),
            "spirit": round(stv.spirit, 0),
            "spiritUnreserved": round(stv.spirit_unreserved, 0),
            "bossKillPct": round(sim_v.pinnacle_boss.kill_rate * 100.0, 0),
            "bossTtk": round(sim_v.pinnacle_boss.avg_ttk_seconds, 1),
            "oneShotDeaths": int(sim_v.pinnacle_boss.one_shot_deaths),
            "mapsPerHour": round(sim_v.t15_map.maps_per_hour, 1),
            "mapSurvivalPct": round(sim_v.t15_map.survival_rate * 100.0, 0),
            "manaPct": round(sim_v.pinnacle_boss.mana_uptime * 100.0, 0),
            "score": round(0.55 * score_v + 0.45 * sim_v.combined_sim_score, 2),
            "pobCode": pob_code_v,
            "skillGroups": skills_ui_v,
            "mainNodes": main_nids,
            "ascNodes": asc_nids,
        }

    bal_variant = _pack_variant(
        base_ev,
        base_paid_dps,
        sim_bal,
        sc_bal.overall,
        bal_pob_code,
        bal_skills_ui,
        [int(n) for n in (base_spec.get("nodes") or ())],
    )

    def _eval_candidate_for_playstyle(cand_entry: ArchiveEntry, ps: str, try_def_tree_swap: bool) -> dict[str, Any]:
        c_spec, c_gear, _, _ = reconstruct_fn(
            gd, econ, cand_entry, "endgame", s1b, eval_stats=None, include_exports=False
        )
        # Re-tune Spirit buffs toward target playstyle when main skill isn't a Spirit minion
        if not ("minion" in set(gem.tags) and gem.spirit_cost > 0):
            est_sp = max(150, int(round(st_bal.spirit or 190)))
            ps_sp_gems = _pick_spirit_gems(
                gd,
                gem,
                max_spirit=est_sp,
                defense_profile=c_gear.defense_profile,
                one_button=s1b,
                playstyle=ps,
                weapon_type=c_gear.weapon_type,
                offense_profile=c_gear.offense_profile,
                gear=c_gear,
            )
            if ps_sp_gems:
                non_sp_rest = [
                    grp for grp in (c_spec.get("skills") or [])[1:]
                    if not (
                        grp.get("gems")
                        and gd.gems_by_name.get(str(grp["gems"][0].get("name", ""))) is not None
                        and gd.gems_by_name[str(grp["gems"][0].get("name", ""))].spirit_cost > 0
                    )
                ]
                sp_groups = [
                    {
                        "label": sg.name,
                        "enabled": True,
                        "includeInFullDPS": False,
                        "gems": [{"id": sg.id, "name": sg.name, "level": 20, "quality": 20}],
                    }
                    for sg in ps_sp_gems
                ]
                if c_spec.get("skills"):
                    c_spec["skills"] = [c_spec["skills"][0], *sp_groups, *non_sp_rest][:9]

        if try_def_tree_swap and cand_entry.archetype_key == base_entry.archetype_key:
            c_spec["nodes"] = _swap_leaf_passives_for_defense(worker, gd, cls, c_spec, node_impacts, max_swaps=5)

        c_spec["config"] = dict(HONEST_BOSS_CONFIG)
        c_spec["includeGroupWitness"] = True
        c_spec["includeExports"] = False
        ev0 = worker.evaluate_spec(c_spec)
        if not ev0.ok:
            return bal_variant
        if "totem" in set(gem.tags):
            tlim = resolve_totem_limit(gd, gem, ev0.stats, list(c_spec.get("nodes") or ()), [], c_spec.get("skills", [])[1:])
            set_main_skill_count(c_spec, tlim, game_data=gd)
            ev0 = worker.evaluate_spec(c_spec)
        elif "minion" in set(gem.tags) and gem.spirit_cost > 0:
            mc_v = _solve_exact_minion_count(worker, c_spec)
            set_main_skill_count(c_spec, mc_v, game_data=gd)
            ev0 = worker.evaluate_spec(c_spec)
        elif "minion" in set(gem.tags) and gem.spirit_cost == 0:
            _, ev_a = solve_companion_minion_army_count(worker, c_spec)
            if ev_a and ev_a.ok:
                ev0 = ev_a
        if ev0.ok and ev0.stats.spirit_unreserved < -1e-4:
            ev0 = enforce_spirit_fn(worker, c_spec, ev0, gd)

        sup_objs = [gd.gems_by_name[n] for n in cand_entry.supports if n in gd.gems_by_name]
        sp_objs = [
            gd.gems_by_name[str(sgrp["gems"][0].get("name", ""))]
            for sgrp in (c_spec.get("skills") or [])[1:]
            if sgrp.get("gems")
            and str(sgrp["gems"][0].get("name", "")) in gd.gems_by_name
            and gd.gems_by_name[str(sgrp["gems"][0].get("name", ""))].spirit_cost > 0
        ]
        w_cfg, _ = witness_earned_config(
            HONEST_BOSS_CONFIG,
            gem,
            sp_objs,
            (c_spec.get("skills") or [])[1:],
            ev0.stats,
            group_witnesses=ev0.group_witnesses,
            one_button=s1b,
            supports=sup_objs,
            game_data=gd,
        )
        pruned_rest = prune_unwitnessed_utility_groups(
            (c_spec.get("skills") or [])[1:],
            w_cfg,
            damage_shares=ev0.stats.damage_shares(),
            game_data=gd,
            has_rakiatas_flow=any(s.name.lower() == "rakiata's flow" for s in sup_objs),
        )
        if c_spec.get("skills"):
            c_spec["skills"] = [c_spec["skills"][0], *pruned_rest]
        c_spec["config"] = w_cfg
        sync_main_skill_stat_set(c_spec, gem, c_gear.offense_profile, game_data=gd)
        c_spec["includeGroupWitness"] = True
        c_spec["includeExports"] = True
        ev_fin = worker.evaluate_spec(c_spec)
        if ev_fin.ok and ev_fin.stats.spirit_unreserved < -1e-4:
            c_spec["includeExports"] = False
            enforce_spirit_fn(worker, c_spec, ev_fin, gd)
            c_spec["includeExports"] = True
            ev_fin = worker.evaluate_spec(c_spec)
        if not (ev_fin.ok and ev_fin.pob_xml):
            return bal_variant
        # Reject candidate variant if attribute requirements broke during leaf swap
        if (
            ev_fin.stats.str_val < ev_fin.stats.req_str
            or ev_fin.stats.dex_val < ev_fin.stats.req_dex
            or ev_fin.stats.int_val < ev_fin.stats.req_int
        ):
            return bal_variant

        paid_v = evaluate_paid_boss_cycle(gem, sup_objs, ev_fin.stats, ev_fin.group_witnesses, game_data=gd, one_button=s1b)
        sim_v = simulate_build_suite(
            ev_fin, main_gem=gem, boss_runs=8, map_runs=5, playstyle=ps, tier_name="endgame", clear_gem=clear_gem_bal
        )
        sc_v = score_evaluation(
            ev_fin, BUDGET_TIERS["endgame"], gem, estimated_divines=cand_entry.estimated_divines, playstyle=ps
        )
        return _pack_variant(
            ev_fin,
            paid_v.realized_paid_dps,
            sim_v,
            sc_v.overall,
            encode_pob_code(ev_fin.pob_xml),
            format_skills_fn(gd, c_spec.get("skills") or [], cand_entry),
            [int(n) for n in (c_spec.get("nodes") or ())],
        )

    # Softcore: evaluate balanced under SC rules, adapted SC from base, and optional dedicated SC entry
    sim_bal_sc = simulate_build_suite(
        base_ev, main_gem=gem, boss_runs=8, map_runs=5, playstyle="softcore", tier_name="endgame", clear_gem=clear_gem_bal
    )
    sc_bal_sc = score_evaluation(
        base_ev, BUDGET_TIERS["endgame"], gem, estimated_divines=base_entry.estimated_divines, playstyle="softcore"
    )
    best_sc = _pack_variant(
        base_ev, base_paid_dps, sim_bal_sc, sc_bal_sc.overall, bal_pob_code, bal_skills_ui,
        [int(n) for n in (base_spec.get("nodes") or ())],
    )
    sc_adapted = _eval_candidate_for_playstyle(base_entry, "softcore", try_def_tree_swap=False)
    if (sc_adapted["score"], sc_adapted["dps"]) > (best_sc["score"], best_sc["dps"]):
        best_sc = sc_adapted
    alt_sc = (alt_entries or {}).get("softcore")
    if alt_sc is not None and alt_sc.main_nodes != base_entry.main_nodes:
        sc_ded = _eval_candidate_for_playstyle(alt_sc, "softcore", try_def_tree_swap=False)
        if (sc_ded["score"], sc_ded["dps"]) > (best_sc["score"], best_sc["dps"]):
            best_sc = sc_ded

    # Hardcore: evaluate balanced under HC rules, defensively re-tuned base, and optional dedicated HC entry
    sim_bal_hc = simulate_build_suite(
        base_ev, main_gem=gem, boss_runs=8, map_runs=5, playstyle="hardcore", tier_name="endgame", clear_gem=clear_gem_bal
    )
    sc_bal_hc = score_evaluation(
        base_ev, BUDGET_TIERS["endgame"], gem, estimated_divines=base_entry.estimated_divines, playstyle="hardcore"
    )
    best_hc = _pack_variant(
        base_ev, base_paid_dps, sim_bal_hc, sc_bal_hc.overall, bal_pob_code, bal_skills_ui,
        [int(n) for n in (base_spec.get("nodes") or ())],
    )
    hc_adapted = _eval_candidate_for_playstyle(base_entry, "hardcore", try_def_tree_swap=True)
    if (hc_adapted["oneShotDeaths"] == 0, hc_adapted["score"], hc_adapted["ehp"]) > (
        best_hc["oneShotDeaths"] == 0, best_hc["score"], best_hc["ehp"]
    ):
        best_hc = hc_adapted
    alt_hc = (alt_entries or {}).get("hardcore")
    if alt_hc is not None and alt_hc.main_nodes != base_entry.main_nodes:
        hc_ded = _eval_candidate_for_playstyle(alt_hc, "hardcore", try_def_tree_swap=False)
        if (hc_ded["oneShotDeaths"] == 0, hc_ded["score"], hc_ded["ehp"]) > (
            best_hc["oneShotDeaths"] == 0, best_hc["score"], best_hc["ehp"]
        ):
            best_hc = hc_ded

    hc_viable = bool(
        best_hc["oneShotDeaths"] == 0
        and best_hc["mapSurvivalPct"] >= 67.0
        and best_hc["ehp"] >= 20_000.0
        and best_hc["physMaxHit"] >= 3_500.0
        and best_hc["eleMaxHit"] >= 11_000.0
        and best_hc["dps"] >= 60_000.0
    )

    return {
        "balanced": bal_variant,
        "softcore": best_sc,
        "hardcore": best_hc,
        "hc_viable": hc_viable,
    }


def evaluate_lifecycle_stages_in_pob(
    worker: PoBWorker,
    gd: GameData,
    econ: EconomySnapshot,
    cls: ClassInfo,
    asc: AscendancyInfo,
    target_gem: GemInfo,
    entry: ArchiveEntry,
    stages: list[dict[str, Any]],
    endgame_variant: dict[str, Any],
    s1b: bool,
    enforce_spirit_fn: Any,
) -> dict[str, Any]:
    """Evaluate all 7 lifecycle checkpoints (Lv 14 -> Lv 95 BiS) directly in Headless PoB2.

    Computes per-stage PoB2 DPS/EHP/MaxHit, Smart-Pivot delays for premature skill transitions,
    dedicated Starter/SSF (Stage 5) & Mid-Game (Stage 6) PoB2 share codes, and starterViable gating.
    """
    synergy_graph = get_synergy_graph(gd)
    stage_metrics: list[dict[str, Any]] = []
    starter_summary: dict[str, Any] = {}
    mid_summary: dict[str, Any] = {}

    delayed_carry_gem: GemInfo | None = None

    for idx, stg in enumerate(stages):
        is_final = idx == len(stages) - 1
        lvl = int(stg.get("level", 14))
        if is_final:
            stg["pobDps"] = float(endgame_variant["dps"])
            stg["pobEhp"] = float(endgame_variant["ehp"])
            stg["physMaxHit"] = float(endgame_variant["physMaxHit"])
            stg["eleMaxHit"] = float(endgame_variant["eleMaxHit"])
            stg["bossKillPct"] = float(endgame_variant["bossKillPct"])
            stg["mapSurvivalPct"] = float(endgame_variant["mapSurvivalPct"])
            stg["mapsPerHour"] = float(endgame_variant["mapsPerHour"])
            stg["pobCode"] = str(endgame_variant.get("pobCode") or "")
            stg["divines"] = round(float(entry.estimated_divines or 0.0), 1)
            stg["benchmarkLabel"] = "Juiced T15 & Lv 82 Pinnacle"
            stage_metrics.append({
                "stage": idx + 1,
                "level": lvl,
                "dps": stg["pobDps"],
                "ehp": stg["pobEhp"],
                "skill": stg["skill"],
            })
            continue

        # If previous stage delayed a premature pivot, propagate carry candidate forward for testing
        if delayed_carry_gem is not None and stg.get("skill") == target_gem.name and not stg.get("pivotedFrom"):
            stg["pivotedFrom"] = delayed_carry_gem.name

        sk_name = str(stg.get("skill") or target_gem.name)
        active_gem = gd.gems_by_name.get(sk_name) or target_gem
        is_budget_checkpoint = idx in (4, 5)  # Stage 5 = Starter/SSF (0 Uniques), Stage 6 = Mid-Game (<=25 Div)
        g_tier = "ssf" if idx == 4 else ("mid" if idx == 5 else str(stg.get("gearTier") or "campaign_early"))

        stg_nodes = [int(n) for n in (stg.get("nodes") or ())]
        # Guard against premature 1-Life Chaos Inoculation during campaign (Lv <= 65)
        if lvl <= 65 and CI_NODE_ID in stg_nodes:
            stg_nodes = [n for n in stg_nodes if n != CI_NODE_ID]
            stg["nodes"] = stg_nodes
            stg["keystones"] = [k for k in (stg.get("keystones") or []) if k.lower() != "chaos inoculation"]

        def_prof_stg = entry.defense_profile or None
        if CI_NODE_ID not in stg_nodes and def_prof_stg in ("ci_es", "ci_evasion_es"):
            def_prof_stg = "es_hybrid"

        alloc_notables = _alloc_notable_names(gd, stg_nodes)
        gear_stg = synthesize_gear_plan(
            gd,
            active_gem,
            tier_name=g_tier,
            char_level=lvl,
            economy=econ,
            max_divines=(0.0 if idx <= 4 else 25.0),
            ascendancy_name=asc.name,
            defense_profile_override=def_prof_stg,
            offense_profile_override=(entry.offense_profile if active_gem.name == target_gem.name else None),
            excluded_notables=alloc_notables,
            empty_offhand=bool(getattr(entry, "empty_offhand", False)) if idx >= 4 else False,
            giants_blood_shield=bool(getattr(entry, "giants_blood_shield", False)) if idx >= 5 else False,
            stat_axis=str(getattr(entry, "stat_axis", "") or "").strip().lower() if idx >= 5 else "",
        )
        applied_uniques_div = 0.0
        if idx == 5 and entry.equipped_uniques:
            # Mid-Game (Stage 6): include affordable uniques (<=16 Div each, <=22 Div total)
            mid_uniques: list[dict[str, Any]] = []
            running_div = 0.0
            for u in entry.equipped_uniques:
                u_div = float(u.get("divines", 0.0) or 0.0)
                if u_div <= 16.0 and running_div + u_div <= 22.0:
                    mid_uniques.append(u)
                    running_div += u_div
            if mid_uniques:
                gear_stg = _apply_saved_uniques(gd, gear_stg, mid_uniques, main_skill=active_gem.name, tier_name="mid_game")
                applied_uniques_div = running_div
        gear_stg.items = cap_charms_to_belt(gear_stg.items)

        sup_objs = [gd.gems_by_name[sn] for sn in (stg.get("supports") or []) if sn in gd.gems_by_name and gd.gems_by_name[sn].is_support]
        sp_objs = [gd.gems_by_name[sn] for sn in (stg.get("spiritGems") or []) if sn in gd.gems_by_name]

        u_grps_stg: list[dict[str, Any]] = []
        for sgrp in (stg.get("skillGroups") or [])[1:]:
            gn = str(sgrp.get("name") or "")
            if not gn or sgrp.get("role") in ("spirit", "innate"):
                continue
            go = gd.gems_by_name.get(gn)
            if go is None:
                continue
            gms = [{"id": go.id, "name": go.name, "level": int(sgrp.get("level") or 10), "quality": 0}]
            for sub_sn in (sgrp.get("supports") or []):
                so = gd.gems_by_name.get(str(sub_sn))
                if so is not None:
                    gms.append({"id": so.id, "name": so.name, "level": 1 if so.is_support else int(sgrp.get("level") or 10), "quality": 0})
            u_grps_stg.append({
                "label": f"{str(sgrp.get('role') or 'Utility').title()} ({go.name})",
                "enabled": True,
                "includeInFullDPS": sgrp.get("role") == "co_dps",
                "gems": gms,
            })

        base_cfg_stg = dict(HONEST_BOSS_CONFIG) if is_budget_checkpoint else campaign_config_for_level(lvl)
        combo_p = synergy_graph.resolve_combo_partner(active_gem, one_button=s1b) if not s1b else None
        cfg_stg = (
            dict(HONEST_BOSS_CONFIG)
            if is_budget_checkpoint
            else infer_earned_config(
                base_cfg_stg,
                active_gem,
                sp_objs,
                u_grps_stg,
                campaign_mode=True,
                one_button=s1b,
                combo_pair=combo_p,
                supports=sup_objs,
                gear=gear_stg,
            )
        )
        gem_lvl_stg = 19 if idx == 4 else (20 if idx == 5 else int(UNIFIED_LIFECYCLE_CHECKPOINTS[idx].gem_level))
        gem_qual_stg = 10 if idx == 4 else (20 if idx == 5 else 0)
        spec_stg = _build_spec_dict(
            cls,
            asc,
            lvl,
            active_gem,
            sup_objs,
            sp_objs,
            gear_stg,
            stg_nodes,
            entry.attribute_choices,
            gem_lvl_stg,
            gem_qual_stg,
            cfg_stg,
            include_exports=False,
            export_name=f"{asc.name} {active_gem.name} - Stage {idx + 1} ({stg.get('label')})",
            utility_groups=u_grps_stg,
            game_data=gd,
            main_count=1,
            one_button=s1b,
        )
        if is_budget_checkpoint:
            spec_stg["includeGroupWitness"] = True
        ev_stg = worker.evaluate_spec(spec_stg)
        if is_budget_checkpoint and ev_stg.ok:
            if (
                ev_stg.stats.str_val < ev_stg.stats.req_str
                or ev_stg.stats.dex_val < ev_stg.stats.req_dex
                or ev_stg.stats.int_val < ev_stg.stats.req_int
            ):
                stg_asc_n = [n for n in stg_nodes if gd.nodes.get(int(n), {}).get("ascendancyName")]
                stg_main_n = [n for n in stg_nodes if n not in set(stg_asc_n)]
                rep_attr_s, rep_ev_s = repair_attribute_choices(
                    worker, gd, cls, asc, active_gem, stg_main_n, stg_asc_n,
                    current_choices=spec_stg.get("attributeChoices"), eval_result=ev_stg,
                )
                if rep_ev_s.ok:
                    spec_stg["attributeChoices"] = rep_attr_s
                    ev_stg = rep_ev_s
                spec_stg, ev_stg, _ = repair_rare_item_attributes(
                    worker, gd, spec_stg, ev_stg, rare_tier=("ssf" if idx == 4 else "mid"), target_ele_res=75.0
                )
                spec_stg, ev_stg, _ = fit_off_attribute_gem_levels(worker, gd, spec_stg, ev_stg)
                spec_stg["includeGroupWitness"] = True
                ev_stg = worker.evaluate_spec(spec_stg)
            w_cfg_stg, _ = witness_earned_config(
                HONEST_BOSS_CONFIG,
                active_gem,
                sp_objs,
                u_grps_stg,
                ev_stg.stats,
                group_witnesses=ev_stg.group_witnesses,
                one_button=s1b,
                supports=sup_objs,
                game_data=gd,
            )
            spec_stg["config"] = w_cfg_stg
            sync_main_skill_stat_set(spec_stg, active_gem, gear_stg.offense_profile, game_data=gd)
            spec_stg["includeExports"] = True
            ev_stg = worker.evaluate_spec(spec_stg)

        # Stage 5 (Starter/SSF 0-Unique) CI fallback: if 0-unique ES < 2,800, revert CI to Life+ES for starter smoothness!
        if idx == 4 and CI_NODE_ID in stg_nodes and ev_stg.ok and (ev_stg.stats.energy_shield < 2_800 or ev_stg.stats.total_ehp < 8_500):
            stg_nodes_noci = [n for n in stg_nodes if n != CI_NODE_ID]
            gear_noci = synthesize_gear_plan(
                gd, active_gem, tier_name="ssf", char_level=lvl, economy=econ, max_divines=0.0,
                ascendancy_name=asc.name, defense_profile_override="es_hybrid",
                offense_profile_override=entry.offense_profile or None, excluded_notables=alloc_notables,
            )
            spec_stg["nodes"] = stg_nodes_noci
            spec_stg["items"] = gear_noci.items
            ev_noci = worker.evaluate_spec(spec_stg)
            if ev_noci.ok and ev_noci.stats.total_ehp > ev_stg.stats.total_ehp:
                ev_stg = ev_noci
                stg["nodes"] = stg_nodes_noci
                stg["keystones"] = [k for k in (stg.get("keystones") or []) if k.lower() != "chaos inoculation"]
                stg["ciDeferredNote"] = "Run Life + Energy Shield at Starter/SSF; spec Chaos Inoculation once ES ≥ 4,000 in Mid-Game."

        if ev_stg.ok:
            if "minion" in set(active_gem.tags) and active_gem.spirit_cost > 0:
                mc_s = _solve_exact_minion_count(worker, spec_stg)
                set_main_skill_count(spec_stg, mc_s, game_data=gd)
                ev_stg = worker.evaluate_spec(spec_stg)
            elif "totem" in set(active_gem.tags):
                tl_s = resolve_totem_limit(gd, active_gem, ev_stg.stats, stg_nodes, sp_objs, u_grps_stg)
                set_main_skill_count(spec_stg, tl_s, game_data=gd)
                ev_stg = worker.evaluate_spec(spec_stg)
            if ev_stg.ok and ev_stg.stats.spirit_unreserved < -1e-4:
                spec_stg["includeExports"] = False
                ev_stg = enforce_spirit_fn(worker, spec_stg, ev_stg, gd)
                if is_budget_checkpoint:
                    spec_stg["includeExports"] = True
                    ev_stg = worker.evaluate_spec(spec_stg)

        # Smart Pivot Check: if pivoting from carry_skill -> target_gem during Stages 2..4, verify target_gem >= 55% of carry_skill!
        piv_from = str(stg.get("pivotedFrom") or "")
        if idx <= 3 and piv_from and active_gem.name == target_gem.name and ev_stg.ok:
            carry_g = gd.gems_by_name.get(piv_from)
            if carry_g is not None and carry_g.name != target_gem.name:
                carry_sups = gd.get_compatible_supports(
                    carry_g, max_level=lvl, limit=int(UNIFIED_LIFECYCLE_CHECKPOINTS[idx].support_slots), allow_lineage=False
                )
                carry_spec = _build_spec_dict(
                    cls, asc, lvl, carry_g, carry_sups, sp_objs, gear_stg, stg_nodes, entry.attribute_choices,
                    gem_lvl_stg, gem_qual_stg, campaign_config_for_level(lvl), include_exports=False, game_data=gd, one_button=s1b,
                )
                ev_carry = worker.evaluate_spec(carry_spec)
                if ev_carry.ok and ev_carry.stats.effective_dps > 50.0 and ev_stg.stats.effective_dps < ev_carry.stats.effective_dps * 0.55:
                    # Target skill is premature without later gear/ascendancy -> keep carry skill through this stage!
                    ev_stg = ev_carry
                    active_gem = carry_g
                    delayed_carry_gem = carry_g
                    stg["skill"] = carry_g.name
                    stg["supports"] = [s.name for s in carry_sups]
                    stg["pivotedFrom"] = None
                    if stg.get("skillGroups"):
                        stg["skillGroups"][0]["name"] = carry_g.name
                        stg["skillGroups"][0]["supports"] = [s.name for s in carry_sups]
                    stg["playTip"] = (
                        f"Stay on {carry_g.name} through Lv {lvl} — {target_gem.name} unlocks on paper, "
                        f"but {carry_g.name} deals ~{ev_carry.stats.effective_dps / max(1.0, ev_stg.stats.effective_dps):.1f}× higher damage until later gear/synergies come online."
                    )
                else:
                    delayed_carry_gem = None

        dps_s = round(float(ev_stg.stats.effective_dps if ev_stg.ok else 100.0), 0)
        ehp_s = round(float(ev_stg.stats.total_ehp if ev_stg.ok else 500.0), 0)
        pmh_s = round(float(ev_stg.stats.phys_max_hit if ev_stg.ok else 200.0), 0)
        emh_s = round(float(ev_stg.stats.min_ele_max_hit if ev_stg.ok else 400.0), 0)
        stg["pobDps"] = dps_s
        stg["pobEhp"] = ehp_s
        stg["physMaxHit"] = pmh_s
        stg["eleMaxHit"] = emh_s

        if idx == 4:
            # Stage 5: Starter / SSF (0 Uniques) -> T10 Mid Waystone benchmark
            stg["pobCode"] = encode_pob_code(ev_stg.pob_xml) if (ev_stg.ok and ev_stg.pob_xml) else ""
            stg["divines"] = 0.0
            stg["benchmarkLabel"] = "T10 Mid Waystone & Boss (0 Uniques)"
            if ev_stg.ok:
                paid_s5 = evaluate_paid_boss_cycle(active_gem, sup_objs, ev_stg.stats, ev_stg.group_witnesses, game_data=gd, one_button=s1b)
                if paid_s5.realized_paid_dps > 0:
                    dps_s = round(paid_s5.realized_paid_dps, 0)
                    stg["pobDps"] = dps_s
                sim_s5 = simulate_build_suite(ev_stg, main_gem=active_gem, boss_runs=6, map_runs=4, playstyle="balanced", tier_name="starter")
                sc_s5 = score_evaluation(ev_stg, BUDGET_TIERS["ssf"], active_gem, estimated_divines=0.0, playstyle="balanced")
                attr_ok = (
                    ev_stg.stats.str_val >= ev_stg.stats.req_str
                    and ev_stg.stats.dex_val >= ev_stg.stats.req_dex
                    and ev_stg.stats.int_val >= ev_stg.stats.req_int
                )
                starter_viable = bool(
                    active_gem.name == target_gem.name
                    and attr_ok
                    and dps_s >= 22_000.0
                    and ehp_s >= 9_500.0
                    and (sim_s5.pinnacle_boss.kill_rate >= 0.30 or sim_s5.t15_map.completion_rate >= 0.50)
                )
                stg["bossKillPct"] = round(sim_s5.pinnacle_boss.kill_rate * 100.0, 0)
                stg["mapSurvivalPct"] = round(sim_s5.t15_map.survival_rate * 100.0, 0)
                stg["mapsPerHour"] = round(sim_s5.t15_map.maps_per_hour, 1)
                if not starter_viable:
                    req_uniques = ", ".join(u["name"] for u in (entry.equipped_uniques or ())[:2]) or "Mid-Game stats"
                    stg["gateNote"] = f"Item/Threshold-Gated Setup: reaches full stride once {req_uniques} come online in Mid-Game/Endgame."
                starter_summary = {
                    "viable": starter_viable,
                    "dps": dps_s,
                    "ehp": ehp_s,
                    "physMaxHit": pmh_s,
                    "eleMaxHit": emh_s,
                    "bossKillPct": stg["bossKillPct"],
                    "bossTtk": round(sim_s5.pinnacle_boss.avg_ttk_seconds, 1),
                    "mapsPerHour": stg["mapsPerHour"],
                    "mapSurvivalPct": stg["mapSurvivalPct"],
                    "score": round(0.55 * sc_s5.overall + 0.45 * sim_s5.combined_sim_score, 2),
                    "divines": 0.0,
                }
        elif idx == 5:
            # Stage 6: Mid-Game (<=25 Div) -> T15 Waystone benchmark
            stg["pobCode"] = encode_pob_code(ev_stg.pob_xml) if (ev_stg.ok and ev_stg.pob_xml) else ""
            stg["divines"] = round(max(3.0, applied_uniques_div + 4.0), 1)
            stg["benchmarkLabel"] = "T15 Waystone & T15 Boss (≤25 Div)"
            if ev_stg.ok:
                paid_s6 = evaluate_paid_boss_cycle(active_gem, sup_objs, ev_stg.stats, ev_stg.group_witnesses, game_data=gd, one_button=s1b)
                if paid_s6.realized_paid_dps > 0:
                    dps_s = round(paid_s6.realized_paid_dps, 0)
                    stg["pobDps"] = dps_s
                sim_s6 = simulate_build_suite(ev_stg, main_gem=active_gem, boss_runs=6, map_runs=4, playstyle="balanced", tier_name="mid_game")
                sc_s6 = score_evaluation(ev_stg, BUDGET_TIERS["mid_game"], active_gem, estimated_divines=stg["divines"], playstyle="balanced")
                stg["bossKillPct"] = round(sim_s6.pinnacle_boss.kill_rate * 100.0, 0)
                stg["mapSurvivalPct"] = round(sim_s6.t15_map.survival_rate * 100.0, 0)
                stg["mapsPerHour"] = round(sim_s6.t15_map.maps_per_hour, 1)
                mid_summary = {
                    "viable": bool(dps_s >= 65_000.0 and ehp_s >= 14_000.0),
                    "dps": dps_s,
                    "ehp": ehp_s,
                    "physMaxHit": pmh_s,
                    "eleMaxHit": emh_s,
                    "bossKillPct": stg["bossKillPct"],
                    "bossTtk": round(sim_s6.pinnacle_boss.avg_ttk_seconds, 1),
                    "mapsPerHour": stg["mapsPerHour"],
                    "mapSurvivalPct": stg["mapSurvivalPct"],
                    "score": round(0.55 * sc_s6.overall + 0.45 * sim_s6.combined_sim_score, 2),
                    "divines": stg["divines"],
                }

        stage_metrics.append({
            "stage": idx + 1,
            "level": lvl,
            "dps": dps_s,
            "ehp": ehp_s,
            "skill": stg["skill"],
        })

    return {
        "stages": stages,
        "stage_metrics": stage_metrics,
        "starter": starter_summary,
        "mid_game": mid_summary,
    }


def normalize_catalog_power_curves(
    builds_out: dict[str, dict[str, Any]],
    exports_by_bid: dict[str, dict[str, Any]],
) -> None:
    """Compute cross-catalog stage-normalized Power Curves (`offPar`, `defPar`, `overallPar`) & auto-spike annotations."""
    n_stages = len(UNIFIED_LIFECYCLE_CHECKPOINTS)
    dps_by_stage: list[list[float]] = [[] for _ in range(n_stages)]
    ehp_by_stage: list[list[float]] = [[] for _ in range(n_stages)]

    for bid_p, exp in exports_by_bid.items():
        stgs = exp.get("levelingStages") or []
        if len(stgs) != n_stages:
            continue
        b_p = builds_out.get(bid_p) or {}
        end_d = max(100.0, float(b_p.get("dps") or STAGE_PAR_DPS_ANCHORS[-1]))
        end_e = max(500.0, float(b_p.get("ehp") or STAGE_PAR_EHP_ANCHORS[-1]))
        for i, s in enumerate(stgs):
            if s.get("pobDps") is None:
                s["pobDps"] = round(end_d * (STAGE_PAR_DPS_ANCHORS[i] / STAGE_PAR_DPS_ANCHORS[-1]), 0)
            if s.get("pobEhp") is None:
                s["pobEhp"] = round(end_e * (STAGE_PAR_EHP_ANCHORS[i] / STAGE_PAR_EHP_ANCHORS[-1]), 0)
            d = float(s.get("pobDps") or 0.0)
            e = float(s.get("pobEhp") or 0.0)
            if d > 10.0:
                dps_by_stage[i].append(d)
            if e > 50.0:
                ehp_by_stage[i].append(e)

    par_dps: list[float] = []
    par_ehp: list[float] = []
    for i in range(n_stages):
        d_list = sorted(dps_by_stage[i])
        e_list = sorted(ehp_by_stage[i])
        med_d = d_list[len(d_list) // 2] if d_list else STAGE_PAR_DPS_ANCHORS[i]
        med_e = e_list[len(e_list) // 2] if e_list else STAGE_PAR_EHP_ANCHORS[i]
        # 50/50 geometric blend of encounter par anchor and catalog stage median
        par_dps.append(math.sqrt(max(1.0, STAGE_PAR_DPS_ANCHORS[i]) * max(1.0, med_d)))
        par_ehp.append(math.sqrt(max(1.0, STAGE_PAR_EHP_ANCHORS[i]) * max(1.0, med_e)))

    short_labels = ("Act 1", "Act 2–3", "Act 4–6", "T1 Maps", "Starter 0-Uniq", "Mid-Game ≤25D", "Endgame BiS")

    for bid, b_rec in builds_out.items():
        exp = exports_by_bid.get(bid)
        if not exp:
            continue
        stgs = exp.get("levelingStages") or []
        if len(stgs) != n_stages:
            continue

        points: list[dict[str, Any]] = []
        overall_vals: list[float] = []
        spikes: list[str] = []

        for i, s in enumerate(stgs):
            d_val = max(1.0, float(s.get("pobDps") or 1.0))
            e_val = max(1.0, float(s.get("pobEhp") or 1.0))
            off_par = round(_clamp((d_val / par_dps[i]) ** 0.42, 0.25, 2.75), 2)
            def_par = round(_clamp((e_val / par_ehp[i]) ** 0.52, 0.25, 2.75), 2)
            ov_par = round(0.62 * off_par + 0.38 * def_par, 2)
            s["offPar"] = off_par
            s["defPar"] = def_par
            s["overallPar"] = ov_par
            is_carry = str(s.get("skill") or "") != str(b_rec.get("mainSkill") or "")
            note = ""
            if i > 0:
                delta = ov_par - overall_vals[-1]
                if s.get("pivotedFrom"):
                    note = f"★ Pivot to {s['skill']}"
                    spikes.append(f"Lv {s['level']} ({short_labels[i]}): Pivots to {s['skill']} ({ov_par:.2f}× Par)")
                elif delta >= 0.35:
                    if i == 5 and b_rec.get("uniques"):
                        u_nm = b_rec["uniques"][0]["name"]
                        note = f"⚡ +{int(round(delta * 100))}% Spike ({u_nm} + 6L)"
                    elif i == 6 and b_rec.get("uniques"):
                        note = f"⚡ +{int(round(delta * 100))}% BiS Spike"
                    elif i in (1, 2, 3) and s.get("ascPoints", 0) > stgs[i - 1].get("ascPoints", 0):
                        note = f"⚡ +{int(round(delta * 100))}% Ascendancy Spike"
                    else:
                        note = f"⚡ +{int(round(delta * 100))}% Power Spike"
                    spikes.append(f"{short_labels[i]} (Lv {s['level']}): {note} → {ov_par:.2f}× Par")
            if not note and ov_par < 0.72:
                note = "⚠ Pre-spike trough"
            s["curveNote"] = note
            overall_vals.append(ov_par)
            points.append({
                "stage": i + 1,
                "level": int(s["level"]),
                "short": short_labels[i],
                "skill": str(s.get("skill") or b_rec["mainSkill"]),
                "isCarry": is_carry,
                "dps": round(d_val, 0),
                "ehp": round(e_val, 0),
                "off": off_par,
                "def": def_par,
                "par": ov_par,
                "note": note,
            })

        min_par = min(overall_vals) if overall_vals else 1.0
        early_avg = sum(overall_vals[:5]) / 5.0 if len(overall_vals) >= 5 else 1.0
        late_jump = overall_vals[-1] - overall_vals[4] if len(overall_vals) >= 7 else 0.0

        if min_par >= 0.92 and b_rec.get("starterViable", True):
            curve_tag = "Smooth Lv 1→95"
            curve_summary = f"Smooth progression — stays ≥{min_par:.2f}× Par from Act 1 straight through Endgame BiS with zero dead zones."
        elif not b_rec.get("starterViable", True) or late_jump >= 0.55:
            spike_lbl = "Mid-Game (≤25 Div)" if (len(overall_vals) >= 6 and overall_vals[5] - overall_vals[4] >= 0.30) else "Endgame BiS"
            curve_tag = "Gear / Spike Scaler"
            curve_summary = f"Late-blooming scaler — modest on 0-unique gear ({overall_vals[4]:.2f}× Par), then spikes sharply to {overall_vals[-1]:.2f}× Par at {spike_lbl}."
        elif early_avg >= 1.08:
            curve_tag = "Strong Early & Starter"
            curve_summary = f"Fast campaign & Day-1 starter ({early_avg:.2f}× avg early Par) that transitions cleanly into Endgame ({overall_vals[-1]:.2f}× Par)."
        else:
            curve_tag = "Steady Progression"
            curve_summary = f"Balanced progression curve ({early_avg:.2f}× early Par → {overall_vals[-1]:.2f}× Endgame Par)."

        curve_obj = {
            "tag": curve_tag,
            "summary": curve_summary,
            "minPar": round(min_par, 2),
            "earlyPar": round(early_avg, 2),
            "endPar": round(overall_vals[-1], 2),
            "spikes": spikes[:3],
            "points": points,
        }
        b_rec["powerCurve"] = curve_obj
        exp["powerCurve"] = curve_obj
