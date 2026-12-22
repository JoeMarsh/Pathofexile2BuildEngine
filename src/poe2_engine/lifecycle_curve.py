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
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.mark_search import select_mark_herald, sync_stage_loadout
from poe2_engine.pob_xml import encode_pob_code
from poe2_engine.rage_pricing import paid_spec, snapshot_stacks
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
from poe2_engine.scoring import score_evaluation
from poe2_engine.sim import simulate_build_suite
from poe2_engine.skill_geometry import get_skill_geometry_index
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
from poe2_engine.verifier import ACTIVATION_BUFF_MARKS, restore_earned_mark_buffs, suspend_mark_buffs, witness_earned_config

CI_NODE_ID = 56349


def recheck_site_conditions(
    worker: PoBWorker,
    gd: GameData,
    spec: dict[str, Any],
    ev: EvaluationResult,
    gem: GemInfo,
    supports: list[GemInfo],
    one_button: bool,
) -> EvaluationResult:
    """Recheck the final kit without letting a Mark's reward enable its own trigger."""
    cfg = spec["config"]
    if ev.ok and cfg.get("purpleFlameStacks", 0) != 0:
        # Re-evaluate stale snapshots before the fast path can return their XML.
        cfg["purpleFlameStacks"] = 0
        ev = worker.evaluate_spec(spec)
    if not ev.ok:
        return ev

    def sync_rage(result: EvaluationResult) -> EvaluationResult:
        # Equipment repairs, pruning and stat-set changes can alter the final
        # action rate. Keep XML at the same representative snapshot as verification.
        if not result.ok or cfg.get("enemyIsBoss", "Pinnacle") != "Pinnacle":
            return result
        stacks = snapshot_stacks(
            gem, result.stats, result.group_witnesses, gd, supports=supports,
            one_button=one_button, weapon_set=result.active_weapon_set,
        )
        if cfg.get("multiplierRage", 0) == stacks:
            return result
        cfg["multiplierRage"] = stacks
        return worker.evaluate_spec(spec)

    skills = copy.deepcopy(spec["skills"])
    suspended = suspend_mark_buffs(skills)
    if not suspended and not cfg.get("conditionEnemyShocked"):
        return sync_rage(ev)
    environment = {k: v for k, v in cfg.items() if k in (
        "enemyIsBoss", "enemyLevel", "purpleFlameStacks", "enemyPhysicalReduction", "resistancePenalty"
    ) or k.startswith("quest")}
    neutral_cfg = dict(HONEST_BOSS_CONFIG, **environment)
    probe = dict(spec, skills=skills, config=neutral_cfg, includeExports=False, includeGroupWitness=True)
    sync_main_skill_stat_set(probe, gem, "", game_data=gd)
    neutral = worker.evaluate_spec(probe)
    if not neutral.ok:
        return neutral
    spirit = [gd.gems_by_name[g["gems"][0]["name"]] for g in skills[1:]
              if gd and g.get("gems") and g.get("enabled", True)
              and g["gems"][0].get("name") in gd.gems_by_name
              and gd.gems_by_name[g["gems"][0]["name"]].spirit_cost > 0]
    earned, freeze = witness_earned_config(
        neutral_cfg, gem, spirit, skills[1:], neutral.stats, group_witnesses=neutral.group_witnesses,
        one_button=one_button, supports=supports, game_data=gd,
    )
    if suspended:
        restore_earned_mark_buffs(suspend_mark_buffs(spec["skills"]), freeze, neutral, one_button)
        spec["config"] = cfg = dict(earned, **environment)
        sync_main_skill_stat_set(spec, gem, "", game_data=gd)
    if not earned.get("conditionEnemyShocked"):
        cfg.pop("conditionEnemyShocked", None)
        cfg.pop("ShockStacks", None)
    # Restore the configured build in the warm worker for passive-node scoring.
    return sync_rage(worker.evaluate_spec(spec))


def _paid_loadout_dps(
    worker: PoBWorker, gd: GameData, spec: dict[str, Any], ev: EvaluationResult,
    gem: GemInfo, supports: list[GemInfo], one_button: bool, selection: dict[str, Any],
) -> float:
    """A selected socket setup already weights its intermittent states and Rage."""
    if selection:
        return selection["dps"]
    return paid_spec(worker, gd, gem, supports, spec, ev, one_button=one_button).realized_paid_dps


# 9 Unified PoE2 1.0 Lifecycle & Budget Milestones:
# Stages 1-6 = Six PoE2 1.0 Act Bosses (A1 Geonor -> A6 The Beast, 0-Respec Connected Prefix)
# Stages 7-9 = Starter/SSF (0 Uniques) -> Mid-Game (<=25 Div) -> Endgame BiS (Lv 82 Pinnacle / Xesht)
UNIFIED_LIFECYCLE_CHECKPOINTS: tuple[LevelingCheckpoint, ...] = (
    LevelingCheckpoint(15, "Act 1 · Geonor", 14, 5, 2, 18, 0, "campaign_early", 15),
    LevelingCheckpoint(31, "Act 2 · Jamanra", 26, 9, 3, 36, 2, "campaign_early", 31),
    LevelingCheckpoint(45, "Act 3 · Doryani", 41, 11, 3, 56, 4, "campaign_mid", 45),
    LevelingCheckpoint(53, "Act 4 · Tavakai", 52, 13, 3, 68, 4, "campaign_mid", 53),
    LevelingCheckpoint(60, "Act 5 · Lumerius", 58, 14, 4, 79, 6, "starter", 60),
    LevelingCheckpoint(64, "Act 6 · The Beast", 58, 15, 4, 87, 6, "starter", 64),
    LevelingCheckpoint(88, "Starter / SSF (0 Uniques)", 78, 19, 4, 111, 6, "ssf", 74),
    LevelingCheckpoint(92, "Mid-Game (≤25 Div)", 88, 20, 5, 115, 8, "mid", 79),
    LevelingCheckpoint(95, "Endgame BiS", 95, 20, 5, 118, 8, "endgame", 82),
)

# Encounter-anchored Par targets (Acts 1-6 anchored to 70%-busy Act Boss pace; Stage 9 anchored to Lv 82 Pinnacle/Xesht pace)
STAGE_PAR_DPS_ANCHORS: tuple[float, ...] = (
    300.0,      # Stage 1: A1 Geonor (Lv 15, ~275 req @ 70% busy)
    1_150.0,    # Stage 2: A2 Jamanra (Lv 31, ~1,040 req @ 70% busy)
    4_600.0,    # Stage 3: A3 Doryani (Lv 45, ~4,400 req @ 70% busy)
    8_800.0,    # Stage 4: A4 Tavakai (Lv 53, ~8,500 req @ 70% busy)
    20_000.0,   # Stage 5: A5 Lumerius (Lv 60, ~19,500 req @ 70% busy)
    22_000.0,   # Stage 6: A6 The Beast (Lv 64, 3-pool marathon)
    75_000.0,   # Stage 7: Lv 88 Starter / SSF (0 Uniques, T10 Waystones)
    220_000.0,  # Stage 8: Lv 92 Mid-Game (<=25 Div, T15 Waystones / Lv 79 Quest Xesht)
    420_000.0,  # Stage 9: Lv 95 Endgame BiS (Juiced T15 / Lv 82 Pinnacle & Xesht ~391k pace)
)

STAGE_PAR_EHP_ANCHORS: tuple[float, ...] = (
    500.0,
    1_500.0,
    3_800.0,
    5_400.0,
    7_500.0,
    9_500.0,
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


def _swap_leaf_passives_for_offense(
    worker: PoBWorker,
    gd: GameData,
    cls: ClassInfo,
    spec: dict[str, Any],
    node_impacts: dict[str, list[float | int]],
    max_swaps: int = 6,
) -> list[int]:
    """Swap pure-defensive excess leaf passives for high-DPS neighbor passives on Softcore variants."""
    cur_nodes = [int(n) for n in (spec.get("nodes") or ())]
    if not cur_nodes:
        return cur_nodes
    g_main = gd.main_graph
    start_id = int(cls.start_node_id)
    asc_set = {n for n in cur_nodes if gd.nodes.get(n, {}).get("ascendancyName")}
    ws_keys = {int(k) for k in (spec.get("weaponSets") or {}) if str(k).isdigit()}
    main_set = {n for n in cur_nodes if n not in asc_set}
    if len(main_set) < 25:
        return cur_nodes
    sub = g_main.subgraph(main_set | {start_id})

    removable_def_leaves: list[tuple[float, int]] = []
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
        if dps_pct <= 0.25 and 0.0 <= ehp_pct <= 6.5:
            removable_def_leaves.append((dps_pct * 2.0 + ehp_pct * 0.25, nid))
    removable_def_leaves.sort(key=lambda r: r[0])
    if not removable_def_leaves:
        return cur_nodes

    off_kws = (
        "damage", "attack speed", "cast speed", "critical", "penetrates", "exposure",
        "minion", "totem", "projectile", "area of effect", "movement speed", "skill speed",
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
            if any(kw in st_low for kw in off_kws):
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
    best_off_adds: list[tuple[float, int]] = []
    for nb in cand_neighbors[:40]:
        vec = scores_map.get(str(nb))
        if not isinstance(vec, list) or len(vec) < 2:
            continue
        dps_gain_pct = (math.exp(float(vec[0] or 0.0)) - 1.0) * 100.0
        ehp_gain_pct = (math.exp(float(vec[1] or 0.0)) - 1.0) * 100.0
        if dps_gain_pct >= 1.5 and ehp_gain_pct >= -1.5:
            best_off_adds.append((dps_gain_pct + 0.15 * max(0.0, ehp_gain_pct), nb))
    best_off_adds.sort(reverse=True)
    if not best_off_adds:
        return cur_nodes

    n_swaps = min(max_swaps, len(removable_def_leaves), len(best_off_adds))
    drop_ids = {removable_def_leaves[i][1] for i in range(n_swaps)}
    add_ids = [best_off_adds[i][1] for i in range(n_swaps)]
    return [n for n in cur_nodes if n not in drop_ids] + add_ids


def is_hardcore_viable_stats(
    stats_map: dict[str, Any],
    *,
    stage: str = "endgame",
    fallback_stats: dict[str, Any] | None = None,
) -> bool:
    """Strict zero-death Hardcore validation across Endgame, Mid-Game (<=25D), and Starter/SSF (0-Uniq).

    Hardcore requires 100% map & boss survival (0 one-shots, 0 map attrition deaths), capped elemental
    resistances, substantial Chaos mitigation (CI or >=60% Chaos Res & >=12k Chaos Max Hit at Endgame),
    real raw Life+ES pool (no pure-evasion paper pools), and strict un-deflected Max-Hit & EHP floors.
    """
    from .hc_requirements import assess

    return assess(stats_map, stage=stage, fallback_stats=fallback_stats)[0]


def _stat_num(src: Any, *keys: str, default: float = 0.0) -> float:
    """Safely extract a finite float from either a `BuildStats` instance or an `ev_stats` dict."""
    if src is None:
        return default
    is_dict = isinstance(src, dict)
    for k in keys:
        val = src.get(k) if is_dict else getattr(src, k, None)
        if val is not None and not isinstance(val, bool):
            try:
                f = float(val)
                if math.isfinite(f):
                    return f
            except (TypeError, ValueError):
                pass
    return default


def build_combat_sim_bundle(
    stats_src: Any,
    *,
    sim_report: Any = None,
    group_witnesses: Any = None,
    paid_dps: float | None = None,
    pob_dps: float | None = None,
) -> dict[str, Any]:
    """Build the compact per-variant `combatSim` sustain/cost bundle for the Combat Lab."""
    is_dict = isinstance(stats_src, dict)
    mana_unres = _stat_num(stats_src, "mana_unreserved", "manaUnreserved", default=0.0)
    mana_tot = _stat_num(stats_src, "mana", default=0.0)
    mana_pool = mana_unres if mana_unres > 0.0 else mana_tot

    if stats_src is not None and not is_dict and hasattr(stats_src, "effective_mana_drain_per_sec"):
        blood_magic = bool(getattr(stats_src, "blood_magic", False))
        mana_spend = 0.0 if blood_magic else float(stats_src.effective_mana_drain_per_sec())
        life_spend = float(stats_src.effective_life_drain_per_sec())
        life_leech = _stat_num(stats_src, "life_leech_rate") + _stat_num(stats_src, "life_on_hit_rate")
        mana_leech = _stat_num(stats_src, "mana_leech_rate") + _stat_num(stats_src, "mana_on_hit_rate")
        es_regen = _stat_num(stats_src, "es_regen")
        es_recharge = _stat_num(stats_src, "es_recharge_rate")
        es_delay = _stat_num(stats_src, "es_recharge_delay", default=4.0)
        mana_shield = max(0.0, min(1.0, _stat_num(stats_src, "mind_over_matter_pct") / 100.0))
        aoe_mod = _stat_num(stats_src, "area_of_effect_mod", default=1.0)
        proj_cnt = _stat_num(stats_src, "projectile_count", default=1.0)
        eff_pob_dps = _stat_num(stats_src, "effective_dps", default=0.0)
    else:
        mana_spend = _stat_num(stats_src, "mana_spend", "manaSpend", default=0.0)
        life_spend = _stat_num(stats_src, "life_spend", "lifeSpend", default=0.0)
        life_leech = _stat_num(stats_src, "life_leech", "lifeLeech", default=0.0) + _stat_num(
            stats_src, "life_on_hit", "lifeOnHit", default=0.0
        )
        mana_leech = _stat_num(stats_src, "mana_leech", "manaLeech", default=0.0) + _stat_num(
            stats_src, "mana_on_hit", "manaOnHit", default=0.0
        )
        es_regen = _stat_num(stats_src, "es_regen", "esRegen", default=0.0)
        es_recharge = _stat_num(stats_src, "es_recharge", "esRecharge", default=0.0)
        es_delay = _stat_num(stats_src, "es_delay", "esDelay", default=4.0)
        raw_ms = _stat_num(stats_src, "mana_shield", "manaShield", default=0.0)
        mana_shield = max(0.0, min(1.0, raw_ms / 100.0 if raw_ms > 1.0 else raw_ms))
        aoe_mod = _stat_num(stats_src, "aoe_mod", "aoeMod", "area_of_effect_mod", default=1.0)
        proj_cnt = _stat_num(stats_src, "projectiles", "projectile_count", default=1.0)
        eff_pob_dps = _stat_num(stats_src, "pob_configured_dps", "effective_dps", default=0.0)

    if es_delay <= 0.0:
        es_delay = 4.0
    if aoe_mod <= 0.0:
        aoe_mod = 1.0

    # Pack DPS: prefer selected standalone pack-clear skill's witnessed DPS when active
    pack_dps_val = 0.0
    t15 = getattr(sim_report, "t15_map", None) if sim_report is not None else None
    from .map_device import compatibility
    map_risk = compatibility(getattr(t15, "per_scenario", None) or {})
    flasks = getattr(stats_src, "recovery_flasks", None)
    sel_mode = str(getattr(t15, "selected_pack_mode", "") or "")
    sel_skill = str(getattr(t15, "selected_pack_skill", "") or "").strip().lower()
    if sel_mode in ("partner", "partner_standalone", "clear") and sel_skill and group_witnesses:
        for gw in group_witnesses:
            gname = str(getattr(gw, "gem_name", "") or getattr(gw, "active_skill_name", "") or "").strip().lower()
            if gname == sel_skill:
                gw_dps = float(getattr(gw, "terminal_dps", 0.0) or 0.0) or float(getattr(gw, "own_dps", 0.0) or 0.0)
                if gw_dps > 0.0:
                    pack_dps_val = gw_dps
                    break
    if pack_dps_val <= 0.0:
        cand_pob = float(pob_dps) if (pob_dps is not None and float(pob_dps) > 0.0) else eff_pob_dps
        cand_paid = float(paid_dps) if (paid_dps is not None and float(paid_dps) > 0.0) else 0.0
        pack_dps_val = cand_pob if cand_pob > 0.0 else cand_paid

    return {
        "mana": round(max(0.0, mana_pool), 0),
        "manaSpend": round(max(0.0, mana_spend), 1),
        "lifeSpend": round(max(0.0, life_spend), 1),
        "lifeLeech": round(max(0.0, life_leech), 1),
        "manaLeech": round(max(0.0, mana_leech), 1),
        "esRegen": round(max(0.0, es_regen), 1),
        "esRecharge": round(max(0.0, es_recharge), 1),
        "esDelay": round(es_delay, 2),
        "manaShield": round(mana_shield, 3),
        "packDps": round(max(0.0, pack_dps_val), 0),
        **({"mapCompatibility": map_risk} if map_risk else {}),
        **({"flasks": flasks} if flasks is not None else {}),
        "aoeMod": round(aoe_mod, 3),
        "projectiles": max(1, int(round(proj_cnt))),
    }


def build_skill_geometry_preview(
    main_skill: str,
    *,
    include_pattern: bool = False,
    skill_id: str = "",
    eval_stats: Any = None,
    group_witnesses: Any = None,
    combo_partner: str = "",
    combo_mechanic: str = "",
    weapon_type: str = "",
    one_button: bool = False,
    speed: float | None = None,
    aoe_mod: float | None = None,
    projectiles: int | None = None,
    move_speed_mod: float | None = None,
    summon_count: int | None = None,
    db_path: Any = None,
) -> dict[str, Any] | None:
    """Resolve compact camelCase `skillGeometry` JSON (plus nested `partner` if active)."""
    if not main_skill and not skill_id:
        return None
    try:
        idx = get_skill_geometry_index(db_path=db_path)
    except (FileNotFoundError, ValueError):
        return None

    base = idx.base_geometry(main_skill) if main_skill else None
    if base is None and skill_id:
        base = idx.base_geometry(skill_id)
    if base is None:
        return None

    eff_summon_count = (
        int(summon_count)
        if (summon_count is not None and int(summon_count) > 0 and base.archetype in ("totem_summon", "minion_pack"))
        else None
    )
    main_eval_stats = eval_stats
    if aoe_mod is not None and eval_stats is not None:
        src_aoe = _stat_num(eval_stats, "aoe_mod", "aoeMod", "area_of_effect_mod", default=0.0)
        aoe_differs = src_aoe <= 0.0 or abs(float(aoe_mod) - src_aoe) >= 0.01
        if isinstance(eval_stats, dict) and ("area_radius" in eval_stats or "areaRadius" in eval_stats):
            main_eval_stats = {
                k: v for k, v in eval_stats.items() if k not in ("area_radius", "areaRadius")
            }
        elif (
            aoe_differs
            and hasattr(eval_stats, "area_radius")
            and float(getattr(eval_stats, "area_radius", 0.0) or 0.0) > 0.0
        ):
            main_eval_stats = copy.copy(eval_stats)
            main_eval_stats.area_radius = 0.0

    main_geo = base.resolve(
        eval_stats=main_eval_stats,
        speed=speed,
        aoe_mod=aoe_mod,
        projectile_count=projectiles,
        move_speed_mod=move_speed_mod,
        weapon_type=weapon_type or None,
        summon_count=eff_summon_count,
    )

    partner_geo = None
    p_name = str(combo_partner or "").strip()
    if p_name and not one_button:
        partner_gw = None
        if group_witnesses:
            p_low = p_name.lower()
            for gw in group_witnesses:
                gname = str(getattr(gw, "gem_name", "") or getattr(gw, "active_skill_name", "") or "").strip().lower()
                if gname == p_low:
                    partner_gw = gw
                    break
        # Never bleed main-skill eval_stats (area_radius, speed, *_dps, cooldown, duration) into partner geometry.
        eff_partner_ms = move_speed_mod
        if eff_partner_ms is None and eval_stats is not None:
            if isinstance(eval_stats, dict) and eval_stats.get("move_speed_pct") is not None:
                eff_partner_ms = 1.0 + float(eval_stats["move_speed_pct"]) / 100.0
            else:
                ms_raw = _stat_num(eval_stats, "move_speed_mod", "moveSpeedMod", default=0.0)
                if ms_raw > 0.0:
                    eff_partner_ms = ms_raw
        partner_geo = idx.resolve(
            p_name,
            witness=partner_gw,
            eval_stats=None,
            move_speed_mod=eff_partner_ms,
            weapon_type=weapon_type or None,
        )

    return main_geo.to_preview_dict(
        include_pattern=include_pattern,
        partner=partner_geo,
        partner_mech=(str(combo_mechanic or "").strip() or None) if partner_geo is not None else None,
    )


def _ev_with_paid_dps(ev: Any, paid_dps: float) -> Any:
    """Return a shallow EvaluationResult copy whose `stats.effective_dps` reflects honest paid-rotation DPS.

    Clears `can_shotgun` / `skill_flags['merging']` on the copy because `evaluate_paid_boss_cycle`
    already multiplied `paid_dps` by `shotgun_overlap_factor`, preventing double-multiplication in
    `sim.py` and `scoring.py`.
    """
    if ev is None or not getattr(ev, "ok", False):
        return ev
    ev_c = copy.copy(ev)
    st_c = copy.copy(ev.stats)
    st_c.effective_dps = max(1.0, float(paid_dps))
    st_c.can_shotgun = False
    cur_flags = dict(st_c.skill_flags) if isinstance(getattr(st_c, "skill_flags", None), dict) else {}
    cur_flags["merging"] = False
    cur_flags["barricade_overlap_applied"] = True
    st_c.skill_flags = cur_flags
    ev_c.stats = st_c
    return ev_c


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
    base_search: dict[str, Any] | None = None,
    base_is_priced: bool = False,
    priced_fn: Any = None,
) -> dict[str, Any]:
    """Evaluate canonical Softcore and Hardcore Endgame variants + honest hcViable status (v3.0).

    A role trained for its own entry is published as that entry was priced (`base_is_priced` for the base,
    `priced_fn` for the alternates). Only a role without such a build is derived here by re-tuning another one.
    """
    st_bal = base_ev.stats
    base_ev_paid = _ev_with_paid_dps(base_ev, base_paid_dps)
    clear_gem_bal = gd.gems_by_name.get(base_entry.clear_skill) if (base_entry.clear_skill and not s1b) else None
    sim_bal = simulate_build_suite(
        base_ev_paid, main_gem=gem, boss_runs=24, map_runs=21, playstyle="softcore", tier_name="endgame", clear_gem=clear_gem_bal
    )
    sc_bal = score_evaluation(
        base_ev_paid, BUDGET_TIERS["endgame"], gem, estimated_divines=base_entry.estimated_divines, playstyle="softcore"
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
        cand_e: ArchiveEntry | None = None,
        raw_items_v: list[dict[str, Any]] | None = None,
        variant_spec: dict[str, Any] | None = None,
        search: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        stv = ev_v.stats
        src_e = cand_e or base_entry
        final_spec = variant_spec or base_spec
        final_cfg = final_spec.get("config") or {}
        ws_map_v = final_spec.get("weaponSets") or {}
        ws1_nids = [int(k) for k, ws_i in ws_map_v.items() if str(k).isdigit() and int(ws_i) == 1]
        ws2_nids = [int(k) for k, ws_i in ws_map_v.items() if str(k).isdigit() and int(ws_i) == 2]
        if s1b or getattr(src_e, "one_button", False) or not ws1_nids or not ws2_nids:
            ws1_nids = []
            ws2_nids = []
        ws2_set_v = set(ws2_nids)
        asc_nids = [int(n) for n in nodes_v if gd.nodes.get(int(n), {}).get("ascendancyName")]
        asc_set_v = set(asc_nids)
        main_nids = [int(n) for n in nodes_v if int(n) not in asc_set_v and int(n) not in ws2_set_v]
        uniq_list = list(getattr(src_e, "equipped_uniques", None) or ())
        anoint_name_v = str(getattr(src_e, "anoint_name", "") or "").strip()
        anoint_nid_v = next(
            (
                int(nid)
                for nid, nd in gd.nodes.items()
                if str(nd.get("name") or "").strip().lower() == anoint_name_v.lower()
                and not nd.get("ascendancyName")
            ),
            None,
        ) if anoint_name_v else None
        rotation = evaluate_paid_boss_cycle(
            gem, src_e.supports, stv, ev_v.group_witnesses, game_data=gd, one_button=s1b,
        )
        v_one_btn = bool(s1b or getattr(src_e, "one_button", False))
        v_partner_name = "" if v_one_btn else str(getattr(src_e, "combo_partner", "") or "").strip()
        v_partner_mech = "" if v_one_btn else str(getattr(src_e, "combo_mechanic", "") or "").strip()
        if not v_partner_name and not v_one_btn:
            for grp_u in skills_ui_v:
                if grp_u.get("role") == "combo" and grp_u.get("gems"):
                    v_partner_name = str(grp_u["gems"][0].get("n") or "").strip()
                    break
        v_main_cnt: int | None = None
        if skills_ui_v and skills_ui_v[0].get("gems"):
            raw_mc = skills_ui_v[0]["gems"][0].get("c")
            if isinstance(raw_mc, (int, float)) and int(raw_mc) > 0:
                v_main_cnt = int(raw_mc)
        v_combat_sim = build_combat_sim_bundle(
            stv,
            sim_report=sim_v,
            group_witnesses=ev_v.group_witnesses,
            paid_dps=paid_dps_v,
            pob_dps=stv.effective_dps,
        )
        v_skill_geo = build_skill_geometry_preview(
            gem.name,
            skill_id=str(getattr(gem, "granted_effect_id", "") or ""),
            eval_stats=stv,
            group_witnesses=ev_v.group_witnesses,
            combo_partner=v_partner_name,
            combo_mechanic=v_partner_mech,
            weapon_type=str(stv.equipped_weapon1_type or getattr(src_e, "weapon_family", "") or ""),
            one_button=v_one_btn,
            summon_count=v_main_cnt,
        )
        out_v: dict[str, Any] = {
            "mechanicEvidence": {
                "suppressedMarks": [
                    g["gems"][0]["name"] for g in final_spec.get("skills", [])
                    if g.get("gems") and g["gems"][0].get("name") in ACTIVATION_BUFF_MARKS
                    and g["gems"][0].get("enableGlobal1") is False
                ],
                "freeze": bool(final_cfg.get("conditionEnemyFrozen") and rotation.can_freeze_pinnacle),
                "freezeSource": rotation.primer_skill_name,
                "freezeRate": rotation.primer_buildup_rate_pct_per_sec,
                "consumesFreeze": rotation.is_consume_payoff,
                "shock": bool(final_cfg.get("conditionEnemyShocked")),
                "ignite": bool(final_cfg.get("conditionEnemyIgnited")),
                "igniteDps": round(stv.ignite_dps),
                "coldDps": round(stv.cold_dps),
                "lightningDps": round(stv.lightning_dps),
                "coldCanIgnite": stv.cold_can_ignite and stv.cold_cannot_freeze and not stv.cannot_ignite,
                "lightningCanFreeze": stv.lightning_can_freeze,
                "disabledSlots": stv.disabled_item_slots,
            },
            "dps": round(paid_dps_v, 0),
            "pobDps": round(stv.effective_dps, 0),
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
            "evadePct": round(stv.evade_chance, 1),
            "blockPct": round(stv.block_chance, 1),
            "deflectPct": round(stv.deflect_chance, 0),
            "critChance": round(stv.crit_chance, 1),
            "critMult": round(stv.crit_multiplier, 2),
            "speed": round(stv.speed, 2),
            "moveSpeedPct": round((stv.move_speed_mod - 1.0) * 100.0, 0),
            "lifeRegen": round(stv.life_regen, 0),
            "manaRegen": round(stv.mana_regen, 0),
            "spirit": round(stv.spirit, 0),
            "spiritUnreserved": round(stv.spirit_unreserved, 0),
            "bossKillPct": round(sim_v.pinnacle_boss.kill_rate * 100.0, 0),
            "bossFirstAttemptPct": round(sim_v.pinnacle_boss.first_attempt_rate * 100.0, 0),
            "bossDeathlessPct": round(sim_v.pinnacle_boss.deathless_rate * 100.0, 0),
            "bossTtk": round(sim_v.pinnacle_boss.kill_ttk_seconds, 1),
            "bossKillTtk": round(sim_v.pinnacle_boss.kill_ttk_seconds, 1),
            "bossKillsPerHour": round(sim_v.pinnacle_boss.kills_per_hour, 1),
            "oneShotDeaths": int(sim_v.pinnacle_boss.one_shot_deaths),
            "mapsPerHour": round(sim_v.t15_map.maps_per_hour, 1),
            "mapSurvivalPct": round(sim_v.t15_map.deathless_rate * 100.0, 1),
            "mapDeathlessPct": round(sim_v.t15_map.deathless_rate * 100.0, 1),
            "xpEfficiencyPct": round(sim_v.t15_map.xp_efficiency_factor * 100.0, 0),
            "allHcScenariosPassed": bool(sim_v.t15_map.all_hc_scenarios_passed),
            "hcStressPassed": bool(sim_v.hc_stress.passed) if sim_v.hc_stress is not None else False,
            "hcStressMargin": round(float(sim_v.hc_stress.margin_score), 1) if sim_v.hc_stress is not None else 0.0,
            "manaPct": round(sim_v.pinnacle_boss.mana_uptime * 100.0, 0),
            "score": round(0.45 * score_v + 0.55 * sim_v.combined_sim_score, 2),
            "simBosser": round(sim_v.bosser_sim_score, 1),
            "simMapper": round(sim_v.mapper_sim_score, 1),
            "simTank": round(sim_v.tank_sim_score, 1),
            "divines": round(float(getattr(src_e, "estimated_divines", 0.0) or 0.0), 1),
            "uniquesCount": len(uniq_list),
            "pobCode": pob_code_v,
            "skillGroups": skills_ui_v,
            "mainNodes": main_nids,
            "ascNodes": asc_nids,
            "ws1Nodes": ws1_nids,
            "ws2Nodes": ws2_nids,
            "anoint": anoint_name_v,
            "anointNodeId": anoint_nid_v,
            "combatSim": v_combat_sim,
        }
        if v_skill_geo is not None:
            out_v["skillGeometry"] = v_skill_geo
        selected = base_search if variant_spec is None else search
        if selected:
            out_v["markSearch"] = selected
        if cand_e is not None and cand_e is not base_entry and raw_items_v:
            out_v["rawGearItems"] = list(raw_items_v)
            out_v["uniques"] = [
                {"name": str(u.get("name", "")), "slot": str(u.get("slot", ""))}
                for u in uniq_list
                if isinstance(u, dict) and u.get("name")
            ]
        return out_v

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
            c_spec["nodes"] = _swap_leaf_passives_for_defense(worker, gd, cls, c_spec, node_impacts, max_swaps=8)
        elif ps == "softcore" and cand_entry.archetype_key == base_entry.archetype_key and float(st_bal.total_ehp or 0.0) >= 38_000.0:
            c_spec["nodes"] = _swap_leaf_passives_for_offense(worker, gd, cls, c_spec, node_impacts, max_swaps=6)

        c_spec["config"] = dict(HONEST_BOSS_CONFIG)
        sync_main_skill_stat_set(c_spec, gem, c_gear.offense_profile, game_data=gd)
        c_spec["includeGroupWitness"] = True
        c_spec["includeExports"] = False
        ev0 = worker.evaluate_spec(c_spec)
        if not ev0.ok:
            return bal_variant
        if "totem" in set(gem.tags):
            tlim = resolve_totem_limit(gd, gem, ev0.stats, list(c_spec.get("nodes") or ()), [], c_spec.get("skills", [])[1:], items=c_spec.get("items"))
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
        # Repair attribute shortfalls caused by leaf swaps or support-gem attribute requirements
        # before falling back to bal_variant (matches budget checkpoint & trainer repair pipeline).
        if (
            ev_fin.stats.str_val < ev_fin.stats.req_str
            or ev_fin.stats.dex_val < ev_fin.stats.req_dex
            or ev_fin.stats.int_val < ev_fin.stats.req_int
        ):
            c_nodes_all = [int(n) for n in (c_spec.get("nodes") or ())]
            c_asc_n = [n for n in c_nodes_all if gd.nodes.get(n, {}).get("ascendancyName")]
            c_main_n = [n for n in c_nodes_all if n not in set(c_asc_n)]
            rep_attr_c, rep_ev_c = repair_attribute_choices(
                worker,
                gd,
                cls,
                asc,
                gem,
                c_main_n,
                c_asc_n,
                current_choices=c_spec.get("attributeChoices"),
                eval_result=ev_fin,
                weapon_sets=c_spec.get("weaponSets"),
                active_weapon_set=int(c_spec.get("activeWeaponSet") or 1),
                stat_axis=getattr(cand_entry, "stat_axis", ""),
            )
            if rep_ev_c.ok:
                c_spec["attributeChoices"] = rep_attr_c
                ev_fin = rep_ev_c
            if (
                ev_fin.stats.str_val < ev_fin.stats.req_str
                or ev_fin.stats.dex_val < ev_fin.stats.req_dex
                or ev_fin.stats.int_val < ev_fin.stats.req_int
            ):
                c_spec, ev_fin, _ = repair_rare_item_attributes(
                    worker, gd, c_spec, ev_fin, rare_tier="endgame", target_ele_res=75.0
                )
            if (
                ev_fin.stats.str_val < ev_fin.stats.req_str
                or ev_fin.stats.dex_val < ev_fin.stats.req_dex
                or ev_fin.stats.int_val < ev_fin.stats.req_int
            ):
                c_spec, ev_fin, _ = fit_off_attribute_gem_levels(worker, gd, c_spec, ev_fin)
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
        # Reject candidate variant if attribute requirements are still unmet after repair
        if (
            ev_fin.stats.str_val < ev_fin.stats.req_str
            or ev_fin.stats.dex_val < ev_fin.stats.req_dex
            or ev_fin.stats.int_val < ev_fin.stats.req_int
        ):
            return bal_variant

        ev_fin = recheck_site_conditions(worker, gd, c_spec, ev_fin, gem, sup_objs, s1b)
        if not (ev_fin.ok and ev_fin.pob_xml):
            return bal_variant
        ev_fin, search = select_mark_herald(worker, gd, c_spec, ev_fin, gem, sup_objs, s1b)
        if not (ev_fin.ok and ev_fin.pob_xml):
            return bal_variant
        paid_v = _paid_loadout_dps(worker, gd, c_spec, ev_fin, gem, sup_objs, s1b, search)
        ev_fin_paid = _ev_with_paid_dps(ev_fin, paid_v)
        sim_v = simulate_build_suite(
            ev_fin_paid, main_gem=gem, boss_runs=24, map_runs=21, playstyle=ps, tier_name="endgame", clear_gem=clear_gem_bal
        )
        sc_v = score_evaluation(
            ev_fin_paid, BUDGET_TIERS["endgame"], gem, estimated_divines=cand_entry.estimated_divines, playstyle=ps
        )
        return _pack_variant(
            ev_fin,
            paid_v,
            sim_v,
            sc_v.overall,
            encode_pob_code(ev_fin.pob_xml),
            format_skills_fn(gd, c_spec.get("skills") or [], cand_entry),
            [int(n) for n in (c_spec.get("nodes") or ())],
            cand_e=cand_entry,
            raw_items_v=list(c_spec.get("items") or c_gear.items or ()),
            variant_spec=c_spec,
            search=search,
        )

    base_role = "hardcore" if base_entry.playstyle == "hardcore" else "softcore"

    def _priced_variant(role: str) -> dict[str, Any] | None:
        """This role's own trained build, exactly as it was priced, or None when no entry saves one."""
        own = base_is_priced and role == base_role
        alt = None if own else (alt_entries or {}).get(role)
        if own:
            entry, spec_p, ev_p, paid_p = base_entry, base_spec, base_ev, base_paid_dps
        elif alt is not None and priced_fn is not None and alt.playstyle == role:
            build = priced_fn(worker, gd, econ, alt, alt.budget_tier, s1b)
            if build is None:
                return None
            entry, spec_p, ev_p = alt, build.spec, build.evaluation
            paid_p = build.report.witnessed_effective_dps or ev_p.stats.effective_dps
        else:
            return None
        ev_paid = _ev_with_paid_dps(ev_p, paid_p)
        clear = gd.gems_by_name.get(entry.clear_skill) if (entry.clear_skill and not s1b) else None
        sim_p = simulate_build_suite(ev_paid, main_gem=gem, boss_runs=24, map_runs=21, playstyle=role,
                                     tier_name="endgame", clear_gem=clear)
        score_p = score_evaluation(ev_paid, BUDGET_TIERS["endgame"], gem,
                                   estimated_divines=entry.estimated_divines, playstyle=role)
        return _pack_variant(
            ev_p, paid_p, sim_p, score_p.overall, encode_pob_code(ev_p.pob_xml),
            format_skills_fn(gd, spec_p.get("skills") or [], entry), [int(n) for n in (spec_p.get("nodes") or ())],
            cand_e=entry, raw_items_v=list(spec_p.get("items") or ()), variant_spec=spec_p,
        )

    # Canonical Softcore (Balanced merged into Softcore in v3.0)
    best_sc = _priced_variant("softcore")
    if best_sc is None:
        best_sc = bal_variant
        sc_adapted = _eval_candidate_for_playstyle(base_entry, "softcore", try_def_tree_swap=False)
        if (sc_adapted["score"], sc_adapted["dps"]) > (best_sc["score"], best_sc["dps"]):
            best_sc = sc_adapted
        alt_sc = (alt_entries or {}).get("softcore")
        if alt_sc is not None and alt_sc.main_nodes != base_entry.main_nodes:
            sc_ded = _eval_candidate_for_playstyle(alt_sc, "softcore", try_def_tree_swap=False)
            if (sc_ded["score"], sc_ded["dps"]) > (best_sc["score"], best_sc["dps"]):
                best_sc = sc_ded

    best_hc = _priced_variant("hardcore")
    if best_hc is None:
        # Hardcore: evaluate base under HC rules, defensively re-tuned base, and optional dedicated HC fork entry
        sim_bal_hc = simulate_build_suite(
            base_ev_paid, main_gem=gem, boss_runs=24, map_runs=21, playstyle="hardcore", tier_name="endgame", clear_gem=clear_gem_bal
        )
        sc_bal_hc = score_evaluation(
            base_ev_paid, BUDGET_TIERS["endgame"], gem, estimated_divines=base_entry.estimated_divines, playstyle="hardcore"
        )
        best_hc = _pack_variant(
            base_ev, base_paid_dps, sim_bal_hc, sc_bal_hc.overall, bal_pob_code, bal_skills_ui,
            [int(n) for n in (base_spec.get("nodes") or ())],
        )
        hc_adapted = _eval_candidate_for_playstyle(base_entry, "hardcore", try_def_tree_swap=True)
        if (
            is_hardcore_viable_stats(hc_adapted, stage="endgame"),
            hc_adapted["hcStressPassed"],
            hc_adapted["oneShotDeaths"] == 0,
            hc_adapted["mapSurvivalPct"] >= 100.0,
            hc_adapted["score"],
            hc_adapted["ehp"],
        ) > (
            is_hardcore_viable_stats(best_hc, stage="endgame"),
            best_hc["hcStressPassed"],
            best_hc["oneShotDeaths"] == 0,
            best_hc["mapSurvivalPct"] >= 100.0,
            best_hc["score"],
            best_hc["ehp"],
        ):
            best_hc = hc_adapted
        alt_hc = (alt_entries or {}).get("hardcore")
        if alt_hc is not None and (alt_hc.main_nodes != base_entry.main_nodes or alt_hc.equipped_uniques != base_entry.equipped_uniques):
            hc_ded = _eval_candidate_for_playstyle(alt_hc, "hardcore", try_def_tree_swap=False)
            if (
                is_hardcore_viable_stats(hc_ded, stage="endgame"),
                hc_ded["hcStressPassed"],
                hc_ded["oneShotDeaths"] == 0,
                hc_ded["mapSurvivalPct"] >= 100.0,
                hc_ded["score"],
                hc_ded["ehp"],
            ) > (
                is_hardcore_viable_stats(best_hc, stage="endgame"),
                best_hc["hcStressPassed"],
                best_hc["oneShotDeaths"] == 0,
                best_hc["mapSurvivalPct"] >= 100.0,
                best_hc["score"],
                best_hc["ehp"],
            ):
                best_hc = hc_ded

    hc_viable = is_hardcore_viable_stats(best_hc, stage="endgame")

    return {
        "softcore": best_sc,
        "balanced": best_sc,  # Legacy alias -> canonical Softcore
        "hardcore": best_hc,
        "hc_viable": hc_viable,
    }


def _campaign_paid_dps(ev, gem, supports, gd, one_button):
    """Compare usable attacks after resource and setup costs at the current stage."""
    if not ev.ok:
        return 0.0
    st = ev.stats
    if (st.str_val < st.req_str or st.dex_val < st.req_dex or st.int_val < st.req_int
            or st.spirit_unreserved < -1e-4):
        return 0.0
    return evaluate_paid_boss_cycle(
        gem, supports, st, ev.group_witnesses, game_data=gd, one_button=one_button,
    ).realized_paid_dps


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
    endgame_spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate all 9 lifecycle checkpoints (Acts 1-6 -> Starter/SSF -> Mid-Game -> Endgame BiS) in Headless PoB2."""
    from poe2_engine.campaign_boss_benchmark import (
        evaluate_act_stage_on_existing_spec,
        evaluate_xesht_stage_check,
    )
    from poe2_engine.sim import _skill_coverage_factor
    from poe2_engine.waystone_map_benchmark import evaluate_waystone_stage_summary

    synergy_graph = get_synergy_graph(gd)
    stage_metrics: list[dict[str, Any]] = []
    starter_summary: dict[str, Any] = {}
    mid_summary: dict[str, Any] = {}
    n_total = len(stages)
    starter_idx = max(0, n_total - 3)  # Stage 7 (idx 6) = Starter / SSF (0 Uniques)
    mid_idx = max(0, n_total - 2)      # Stage 8 (idx 7) = Mid-Game (<=25 Div)

    delayed_carry_gem: GemInfo | None = None

    for idx, stg in enumerate(stages):
        is_final = idx == n_total - 1
        lvl = int(stg.get("level", 15))
        if is_final:
            if endgame_variant.get("markSearch"):
                sync_stage_loadout(stg, endgame_variant["skillGroups"])
            stg["shortCode"] = "BiS"
            stg["budgetKey"] = "endgame"
            stg["pobDps"] = float(endgame_variant["dps"])
            stg["pobEhp"] = float(endgame_variant["ehp"])
            stg["physMaxHit"] = float(endgame_variant["physMaxHit"])
            stg["eleMaxHit"] = float(endgame_variant["eleMaxHit"])
            stg["bossKillPct"] = float(endgame_variant["bossKillPct"])
            stg["mapSurvivalPct"] = float(endgame_variant["mapSurvivalPct"])
            stg["mapsPerHour"] = float(endgame_variant["mapsPerHour"])
            stg["pobCode"] = str(endgame_variant.get("pobCode") or "")
            stg["divines"] = round(float(entry.estimated_divines or 0.0), 1)
            stg["benchmarkLabel"] = "Juiced T15 & Lv 82 Pinnacle (+ Xesht Lv 82 Check)"
            x82_chk = evaluate_xesht_stage_check(worker, endgame_spec, stg["pobDps"], scenario_level=82)
            if x82_chk is not None:
                stg["bossCheck"] = x82_chk
            try:
                cov_fin = _skill_coverage_factor(target_gem)
                stg["waystoneCheck"] = evaluate_waystone_stage_summary(
                    "t15_juiced",
                    clear_dps=stg["pobDps"],
                    boss_dps=stg["pobDps"],
                    move_speed_mod=max(0.8, 1.0 + float(endgame_variant.get("moveSpeedPct", 25.0)) / 100.0),
                    coverage_factor=cov_fin,
                    phys_max_hit=stg["physMaxHit"],
                    ele_max_hit=stg["eleMaxHit"],
                    pool=max(1200.0, float(endgame_variant.get("life", 0.0)) + float(endgame_variant.get("energyShield", 0.0))),
                )
            except Exception:
                pass
            stage_metrics.append({
                "stage": idx + 1,
                "level": lvl,
                "dps": stg["pobDps"],
                "ehp": stg["pobEhp"],
                "skill": stg["skill"],
            })
            continue

        # Clean internal stage carry candidate list; on Stage 1 (Act 1), live-verify top carry candidates in Headless PoB2!
        raw_carry_cands = [str(cn) for cn in (stg.pop("_carryCandidates", None) or ()) if cn]
        for _later_stg in stages[idx + 1:]:
            if idx == 0:
                break

        # If previous stage delayed a premature pivot, propagate carry candidate forward for testing
        if delayed_carry_gem is not None and stg.get("skill") == target_gem.name and not stg.get("pivotedFrom"):
            stg["pivotedFrom"] = delayed_carry_gem.name

        sk_name = str(stg.get("skill") or target_gem.name)
        active_gem = gd.gems_by_name.get(sk_name) or target_gem
        is_starter_stage = idx == starter_idx
        is_mid_stage = idx == mid_idx
        is_budget_checkpoint = is_starter_stage or is_mid_stage
        stg["shortCode"] = "0-Uniq" if is_starter_stage else ("≤25D" if is_mid_stage else f"A{idx + 1}")
        if is_starter_stage:
            stg["budgetKey"] = "starter"
        elif is_mid_stage:
            stg["budgetKey"] = "mid_game"
        g_tier = "ssf" if is_starter_stage else ("mid" if is_mid_stage else str(stg.get("gearTier") or "campaign_early"))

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

        # Stage 1 Live PoB2 Carry Verification: when target_gem unlocks later, test top 3 unlocked carry candidates
        # on the build's actual Act 1 passive prefix & gear and propagate the strongest carry across pre-unlock stages!
        if idx == 0 and active_gem.name != target_gem.name and len(raw_carry_cands) >= 2:
            best_c_gem = active_gem
            best_c_dps = 0.0
            cp0 = UNIFIED_LIFECYCLE_CHECKPOINTS[0]
            for c_nm in raw_carry_cands[:3]:
                c_obj = gd.gems_by_name.get(c_nm)
                if c_obj is None:
                    continue
                c_gear = synthesize_gear_plan(
                    gd, c_obj, tier_name=g_tier, char_level=lvl, economy=econ, max_divines=0.0,
                    ascendancy_name=asc.name, defense_profile_override=def_prof_stg, excluded_notables=alloc_notables,
                )
                c_sups = gd.get_compatible_supports(c_obj, max_level=lvl, limit=cp0.support_slots, allow_lineage=False)
                c_spec = _build_spec_dict(
                    cls, asc, lvl, c_obj, c_sups, [], c_gear, stg_nodes, entry.attribute_choices,
                    cp0.gem_level, 0, campaign_config_for_level(lvl), include_exports=False, game_data=gd, one_button=s1b,
                )
                c_spec["includeGroupWitness"] = True
                c_ev = worker.evaluate_spec(c_spec)
                if c_ev.ok:
                    if (
                        c_ev.stats.str_val < c_ev.stats.req_str
                        or c_ev.stats.dex_val < c_ev.stats.req_dex
                        or c_ev.stats.int_val < c_ev.stats.req_int
                    ):
                        c_spec, c_ev, _ = fit_off_attribute_gem_levels(worker, gd, c_spec, c_ev)
                    if c_ev.ok and "minion" in set(c_obj.tags) and c_obj.spirit_cost > 0:
                        c_mc = _solve_exact_minion_count(worker, c_spec)
                        set_main_skill_count(c_spec, c_mc, game_data=gd)
                        c_ev = worker.evaluate_spec(c_spec)
                c_dps = _campaign_paid_dps(c_ev, c_obj, c_sups, gd, s1b)
                if c_dps > best_c_dps:
                    best_c_dps = c_dps
                    best_c_gem = c_obj
            if best_c_gem.name != active_gem.name:
                old_carry_nm = active_gem.name
                active_gem = best_c_gem
                c_unlock_meta = gd.skill_unlock_info(best_c_gem, ascendancy_name=asc.name)
                for j_idx, j_stg in enumerate(stages[:-1]):
                    j_stg.pop("_carryCandidates", None)
                    j_sk = str(j_stg.get("skill") or "")
                    if j_sk == old_carry_nm and j_sk != target_gem.name:
                        j_cp = UNIFIED_LIFECYCLE_CHECKPOINTS[min(j_idx, len(UNIFIED_LIFECYCLE_CHECKPOINTS) - 1)]
                        j_sups = [
                            s.name for s in gd.get_compatible_supports(
                                best_c_gem, max_level=int(j_stg.get("level", j_cp.level)), limit=j_cp.support_slots, allow_lineage=False
                            )
                        ]
                        j_stg["skill"] = best_c_gem.name
                        j_stg["uncutTier"] = best_c_gem.tier
                        j_stg["unlockLabel"] = c_unlock_meta.label
                        j_stg["supports"] = j_sups
                        if j_stg.get("skillGroups"):
                            j_stg["skillGroups"][0]["name"] = best_c_gem.name
                            j_stg["skillGroups"][0]["supports"] = j_sups
                            j_stg["skillGroups"][0]["unlockLevel"] = c_unlock_meta.min_level
                        old_tip = str(j_stg.get("playTip") or "")
                        if old_carry_nm in old_tip:
                            j_stg["playTip"] = old_tip.replace(old_carry_nm, best_c_gem.name)
                    elif j_stg.get("pivotedFrom") == old_carry_nm:
                        j_stg["pivotedFrom"] = best_c_gem.name
                        old_tip = str(j_stg.get("playTip") or "")
                        if old_carry_nm in old_tip:
                            j_stg["playTip"] = old_tip.replace(old_carry_nm, best_c_gem.name)
            else:
                for j_stg in stages[1:]:
                    j_stg.pop("_carryCandidates", None)
        gear_stg = synthesize_gear_plan(
            gd,
            active_gem,
            tier_name=g_tier,
            char_level=lvl,
            economy=econ,
            max_divines=(0.0 if not is_mid_stage else 25.0),
            ascendancy_name=asc.name,
            defense_profile_override=def_prof_stg,
            offense_profile_override=(entry.offense_profile if active_gem.name == target_gem.name else None),
            excluded_notables=alloc_notables,
            empty_offhand=bool(getattr(entry, "empty_offhand", False)) if is_budget_checkpoint else False,
            giants_blood_shield=bool(getattr(entry, "giants_blood_shield", False)) if is_mid_stage else False,
            dual_wield=bool(getattr(entry, "dual_wield", False)) if is_mid_stage else False,
            stat_axis=str(getattr(entry, "stat_axis", "") or "").strip().lower() if is_mid_stage else "",
        )
        applied_uniques_div = 0.0
        if is_mid_stage and entry.equipped_uniques:
            # Mid-Game (<=25 Div): include affordable uniques (<=16 Div each, <=22 Div total)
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
        gear_stg.items = cap_charms_to_belt(gear_stg.items, lvl)
        if active_gem.name == target_gem.name:
            sm_id_stg = gd.resolve_captured_minion_id(str(getattr(entry, "skill_minion_id", "") or ""))
            if sm_id_stg:
                gear_stg.skill_minion_id = sm_id_stg

        sup_objs = [gd.gems_by_name[sn] for sn in (stg.get("supports") or []) if sn in gd.gems_by_name and gd.gems_by_name[sn].is_support]
        sp_objs = [gd.gems_by_name[sn] for sn in (stg.get("spiritGems") or []) if sn in gd.gems_by_name]
        if idx < 4 and "minion" in set(active_gem.tags) and active_gem.spirit_cost > 0:
            sp_objs = [sp_g for sp_g in sp_objs if sp_g.spirit_cost <= 30]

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
        gem_lvl_stg = 19 if is_starter_stage else (20 if is_mid_stage else int(UNIFIED_LIFECYCLE_CHECKPOINTS[min(idx, len(UNIFIED_LIFECYCLE_CHECKPOINTS) - 1)].gem_level))
        gem_qual_stg = 10 if is_starter_stage else (20 if is_mid_stage else 0)
        stg_ws1_list = [int(n) for n in (stg.get("ws1") or ())]
        stg_ws2_list = [int(n) for n in (stg.get("ws2") or ())]
        stg_ws_map: dict[str, int] = {}
        if stg_ws1_list and stg_ws2_list and not s1b:
            for wn1 in stg_ws1_list:
                stg_ws_map[str(wn1)] = 1
            for wn2 in stg_ws2_list:
                stg_ws_map[str(wn2)] = 2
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
            weapon_sets=(stg_ws_map or None),
            active_weapon_set=1,
            utility_groups=u_grps_stg,
            game_data=gd,
            main_count=1,
            one_button=s1b,
        )
        # A predicted Shock must not help a stage earn its own Shock.
        spec_stg["config"].pop("conditionEnemyShocked", None)
        spec_stg["config"].pop("ShockStacks", None)
        spec_stg["includeGroupWitness"] = True
        ev_stg = worker.evaluate_spec(spec_stg)
        if ev_stg.ok:
            if (
                ev_stg.stats.str_val < ev_stg.stats.req_str
                or ev_stg.stats.dex_val < ev_stg.stats.req_dex
                or ev_stg.stats.int_val < ev_stg.stats.req_int
            ):
                if is_budget_checkpoint or idx < 6:
                    stg_asc_n = [n for n in stg_nodes if gd.nodes.get(int(n), {}).get("ascendancyName")]
                    stg_main_n = [n for n in stg_nodes if n not in set(stg_asc_n)]
                    rep_attr_s, rep_ev_s = repair_attribute_choices(
                        worker, gd, cls, asc, active_gem, stg_main_n, stg_asc_n,
                        current_choices=spec_stg.get("attributeChoices"), eval_result=ev_stg,
                    )
                    if rep_ev_s.ok:
                        spec_stg["attributeChoices"] = rep_attr_s
                        ev_stg = worker.evaluate_spec(spec_stg)
                        spec_stg, ev_stg, _ = repair_rare_item_attributes(
                            worker, gd, spec_stg, ev_stg, rare_tier=g_tier, target_ele_res=75.0
                        )
                spec_stg, ev_stg, _ = fit_off_attribute_gem_levels(worker, gd, spec_stg, ev_stg)
                spec_stg["includeGroupWitness"] = True
                ev_stg = worker.evaluate_spec(spec_stg)
            w_cfg_stg, _ = witness_earned_config(
                HONEST_BOSS_CONFIG if is_budget_checkpoint else base_cfg_stg,
                active_gem,
                sp_objs,
                spec_stg["skills"][1:],
                ev_stg.stats,
                group_witnesses=ev_stg.group_witnesses,
                one_button=s1b,
                supports=sup_objs,
                game_data=gd,
            )
            if not is_budget_checkpoint:
                for ck_k, ck_v in base_cfg_stg.items():
                    if ck_k == "resistancePenalty" or ck_k.startswith("quest"):
                        w_cfg_stg[ck_k] = ck_v
            spec_stg["config"] = w_cfg_stg
            sync_main_skill_stat_set(spec_stg, active_gem, gear_stg.offense_profile, game_data=gd)
            spec_stg["includeExports"] = bool(is_budget_checkpoint)
            ev_stg = worker.evaluate_spec(spec_stg)

        # Starter/SSF 0-Unique CI fallback: if 0-unique ES < 2,800, revert CI to Life+ES for starter smoothness!
        if is_starter_stage and CI_NODE_ID in stg_nodes and ev_stg.ok and (ev_stg.stats.energy_shield < 2_800 or ev_stg.stats.total_ehp < 8_500):
            stg_nodes_noci = [n for n in stg_nodes if n != CI_NODE_ID]
            gear_noci = synthesize_gear_plan(
                gd, active_gem, tier_name="ssf", char_level=lvl, economy=econ, max_divines=0.0,
                ascendancy_name=asc.name, defense_profile_override="es_hybrid",
                offense_profile_override=entry.offense_profile or None, excluded_notables=alloc_notables,
            )
            # A rejected fallback must not replace the gear sampled by later Rage probes.
            spec_noci = dict(spec_stg, nodes=stg_nodes_noci, items=gear_noci.items)
            ev_noci = worker.evaluate_spec(spec_noci)
            if ev_noci.ok and ev_noci.stats.total_ehp > ev_stg.stats.total_ehp:
                spec_stg, ev_stg, stg_nodes = spec_noci, ev_noci, stg_nodes_noci
                stg["nodes"] = stg_nodes_noci
                stg["keystones"] = [k for k in (stg.get("keystones") or []) if k.lower() != "chaos inoculation"]
                stg["ciDeferredNote"] = "Run Life + Energy Shield at Starter/SSF; spec Chaos Inoculation once ES ≥ 4,000 in Mid-Game."
            else:
                # Fast socket trials operate on the worker's currently loaded gear.
                ev_stg = worker.evaluate_spec(spec_stg)

        if ev_stg.ok:
            if "minion" in set(active_gem.tags) and active_gem.spirit_cost > 0:
                mc_s = _solve_exact_minion_count(worker, spec_stg)
                set_main_skill_count(spec_stg, mc_s, game_data=gd)
                ev_stg = worker.evaluate_spec(spec_stg)
            elif "totem" in set(active_gem.tags):
                tl_s = resolve_totem_limit(gd, active_gem, ev_stg.stats, stg_nodes, sp_objs, u_grps_stg, items=spec_stg.get("items"))
                set_main_skill_count(spec_stg, tl_s, game_data=gd)
                ev_stg = worker.evaluate_spec(spec_stg)
            if ev_stg.ok and ev_stg.stats.spirit_unreserved < -1e-4:
                spec_stg["includeExports"] = False
                ev_stg = enforce_spirit_fn(worker, spec_stg, ev_stg, gd)
                if is_budget_checkpoint:
                    spec_stg["includeExports"] = True
                    ev_stg = worker.evaluate_spec(spec_stg)

        ev_stg = recheck_site_conditions(worker, gd, spec_stg, ev_stg, active_gem, sup_objs, s1b)
        stage_search = {}
        if is_budget_checkpoint and ev_stg.ok:
            ev_stg, stage_search = select_mark_herald(worker, gd, spec_stg, ev_stg, active_gem, sup_objs, s1b)
            if stage_search:
                from poe2_engine.site_exporter import _format_skill_groups

                sync_stage_loadout(stg, _format_skill_groups(gd, spec_stg["skills"], entry))

        # Smart Pivot Check: if pivoting from carry_skill -> target_gem during Campaign Acts 1..6, verify target_gem >= 55% of carry_skill!
        piv_from = str(stg.get("pivotedFrom") or "")
        if not is_budget_checkpoint and piv_from and active_gem.name == target_gem.name and ev_stg.ok:
            carry_g = gd.gems_by_name.get(piv_from)
            if carry_g is not None and carry_g.name != target_gem.name:
                carry_sups = gd.get_compatible_supports(
                    carry_g,
                    max_level=lvl,
                    limit=int(UNIFIED_LIFECYCLE_CHECKPOINTS[min(idx, len(UNIFIED_LIFECYCLE_CHECKPOINTS) - 1)].support_slots),
                    allow_lineage=False,
                )
                carry_spec = _build_spec_dict(
                    cls, asc, lvl, carry_g, carry_sups, sp_objs, gear_stg, stg_nodes, entry.attribute_choices,
                    gem_lvl_stg, gem_qual_stg, campaign_config_for_level(lvl), include_exports=False, game_data=gd, one_button=s1b,
                )
                carry_spec["includeGroupWitness"] = True
                ev_carry = worker.evaluate_spec(carry_spec)
                carry_dps = _campaign_paid_dps(ev_carry, carry_g, carry_sups, gd, s1b)
                target_dps = _campaign_paid_dps(ev_stg, active_gem, sup_objs, gd, s1b)
                if carry_dps > 50.0 and target_dps < carry_dps * 0.55:
                    # Target skill is premature without later gear/ascendancy -> keep carry skill through this stage!
                    ev_stg = ev_carry
                    spec_stg = carry_spec
                    active_gem = carry_g
                    sup_objs = list(carry_sups)
                    delayed_carry_gem = carry_g
                    stg["skill"] = carry_g.name
                    stg["supports"] = [s.name for s in carry_sups]
                    stg["pivotedFrom"] = None
                    if stg.get("skillGroups"):
                        stg["skillGroups"][0]["name"] = carry_g.name
                        stg["skillGroups"][0]["supports"] = [s.name for s in carry_sups]
                    stg["playTip"] = (
                        f"Stay on {carry_g.name} through Lv {lvl} — {target_gem.name} unlocks on paper, "
                        f"but {carry_g.name} deals ~{carry_dps / max(1.0, target_dps):.1f}× as much sustained damage at this stage."
                    )
                else:
                    delayed_carry_gem = None

        dps_s = round(float(ev_stg.stats.effective_dps if ev_stg.ok else 100.0), 0)
        if is_budget_checkpoint and ev_stg.ok:
            dps_s = round(_paid_loadout_dps(worker, gd, spec_stg, ev_stg, active_gem, sup_objs, s1b, stage_search), 0)
        if not is_budget_checkpoint and idx < 6 and ev_stg.ok:
            act_res = evaluate_act_stage_on_existing_spec(
                worker,
                gd,
                spec_stg,
                active_gem,
                sup_objs,
                gear_stg.offense_profile,
                s1b,
                act=idx + 1,
            )
            # A carry can inherit a setup whose attack time outweighs its benefit.
            # Re-witness the solo alternative on the same gear and boss forms.
            partners = {g["name"] for g in stg.get("skillGroups", []) if g.get("role") == "combo"}
            if act_res and partners and active_gem.name != target_gem.name and not s1b:
                solo = copy.deepcopy(spec_stg)
                solo["skills"] = solo["skills"][:1] + [
                    group for group in solo["skills"][1:]
                    if not group.get("gems") or group["gems"][0].get("name") not in partners
                ]
                solo_res = evaluate_act_stage_on_existing_spec(
                    worker, gd, solo, active_gem, sup_objs, gear_stg.offense_profile, s1b, act=idx + 1,
                )
                if solo_res and solo_res[0] > act_res[0]:
                    act_res = solo_res
                    stg["skillGroups"] = [g for g in stg["skillGroups"] if g.get("role") != "combo"]
                    stg["playTip"] = f"Use {active_gem.name} on its own for sustained boss damage once unlocked."
            if act_res is not None:
                act_dps, act_ev, act_bc = act_res
                dps_s = round(float(act_dps), 0)
                ev_stg = act_ev
                stg["bossCheck"] = act_bc
                stg["benchmarkLabel"] = f"Act {idx + 1} · {act_bc['boss']} (Area Lv {act_bc['areaLvl']}, Provisional)"
            else:
                paid_early = evaluate_paid_boss_cycle(
                    active_gem, sup_objs, ev_stg.stats, ev_stg.group_witnesses, game_data=gd, one_button=s1b
                )
                if paid_early.realized_paid_dps > 0:
                    dps_s = round(paid_early.realized_paid_dps, 0)
        ehp_s = round(float(ev_stg.stats.total_ehp if ev_stg.ok else 500.0), 0)
        pmh_s = round(float(ev_stg.stats.phys_max_hit if ev_stg.ok else 200.0), 0)
        emh_s = round(float(ev_stg.stats.min_ele_max_hit if ev_stg.ok else 400.0), 0)
        cmh_s = round(float(ev_stg.stats.chaos_max_hit if ev_stg.ok else 200.0), 0)
        stg["pobDps"] = dps_s
        stg["pobEhp"] = ehp_s
        stg["physMaxHit"] = pmh_s
        stg["eleMaxHit"] = emh_s
        stg["chaosMaxHit"] = cmh_s
        if ev_stg.ok:
            sts = ev_stg.stats
            stg["rawPobDps"] = round(float(sts.effective_dps), 0)
            stg["life"] = round(float(sts.life), 0)
            stg["es"] = round(float(sts.energy_shield), 0)
            stg["fireRes"] = round(float(sts.fire_res), 0)
            stg["coldRes"] = round(float(sts.cold_res), 0)
            stg["lightningRes"] = round(float(sts.lightning_res), 0)
            stg["chaosRes"] = round(float(sts.chaos_res), 0)
            stg["evadePct"] = round(float(sts.evade_chance), 1)
            stg["blockPct"] = round(float(sts.block_chance), 1)
            stg["deflectPct"] = round(float(sts.deflect_chance), 0)
            stg["critChance"] = round(float(sts.crit_chance), 1)
            stg["critMult"] = round(float(sts.crit_multiplier), 2)
            stg["speed"] = round(float(sts.speed), 2)
            stg["moveSpeedPct"] = round(float((sts.move_speed_mod - 1.0) * 100.0), 0)
            stg["lifeRegen"] = round(float(sts.life_regen), 0)
            stg["manaRegen"] = round(float(sts.mana_regen), 0)
            stg["spirit"] = round(float(sts.spirit), 0)
            stg["spiritUnreserved"] = round(float(sts.spirit_unreserved), 0)

        if is_starter_stage:
            # Stage 5: Starter / SSF (0 Uniques) -> T10 Mid Waystone benchmark
            stg["pobCode"] = encode_pob_code(ev_stg.pob_xml) if (ev_stg.ok and ev_stg.pob_xml) else ""
            stg["divines"] = 0.0
            stg["benchmarkLabel"] = "T10 Mid Waystone & Boss (0 Uniques)"
            if ev_stg.ok:
                ev_s5_paid = _ev_with_paid_dps(ev_stg, dps_s)
                sim_s5 = simulate_build_suite(ev_s5_paid, main_gem=active_gem, boss_runs=6, map_runs=4, playstyle="balanced", tier_name="starter")
                sc_s5 = score_evaluation(ev_s5_paid, BUDGET_TIERS["ssf"], active_gem, estimated_divines=0.0, playstyle="balanced")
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
                stg["bossTtk"] = round(sim_s5.pinnacle_boss.avg_ttk_seconds, 1)
                stg["manaPct"] = round(sim_s5.pinnacle_boss.mana_uptime * 100.0, 0)
                stg["oneShotDeaths"] = int(sim_s5.pinnacle_boss.one_shot_deaths)
                stg["mapSurvivalPct"] = round(sim_s5.t15_map.survival_rate * 100.0, 0)
                stg["mapsPerHour"] = round(sim_s5.t15_map.maps_per_hour, 1)
                stg["uniquesCount"] = 0
                try:
                    shares_s5 = ev_stg.stats.damage_shares()
                    e_sh5 = float(shares_s5.get("fire", 0.0)) + float(shares_s5.get("cold", 0.0)) + float(shares_s5.get("lightning", 0.0))
                    stg["waystoneCheck"] = evaluate_waystone_stage_summary(
                        "t10",
                        clear_dps=dps_s,
                        boss_dps=dps_s,
                        move_speed_mod=ev_stg.stats.move_speed_mod,
                        coverage_factor=sim_s5.t15_map.coverage_factor,
                        phys_max_hit=pmh_s,
                        ele_max_hit=emh_s,
                        chaos_max_hit=ev_stg.stats.chaos_max_hit,
                        pool=max(1.0, ev_stg.stats.life + ev_stg.stats.energy_shield),
                        armour=ev_stg.stats.armour,
                        ele_res=min(ev_stg.stats.fire_res, ev_stg.stats.cold_res, ev_stg.stats.lightning_res),
                        chaos_immune=ev_stg.stats.chaos_immune,
                        elemental_damage_share=e_sh5,
                    )
                except Exception:
                    pass
                if not starter_viable:
                    req_uniques = ", ".join(u["name"] for u in (entry.equipped_uniques or ())[:2]) or "Mid-Game stats"
                    stg["gateNote"] = f"Item/Threshold-Gated Setup: reaches full stride once {req_uniques} come online in Mid-Game/Endgame."
                starter_summary = {
                    "viable": starter_viable,
                    "dps": dps_s,
                    "ehp": ehp_s,
                    "physMaxHit": pmh_s,
                    "eleMaxHit": emh_s,
                    "chaosMaxHit": cmh_s,
                    "bossKillPct": stg["bossKillPct"],
                    "bossTtk": stg["bossTtk"],
                    "oneShotDeaths": stg["oneShotDeaths"],
                    "mapsPerHour": stg["mapsPerHour"],
                    "mapSurvivalPct": stg["mapSurvivalPct"],
                    "manaPct": stg["manaPct"],
                    "score": round(0.55 * sc_s5.overall + 0.45 * sim_s5.combined_sim_score, 2),
                    "divines": 0.0,
                    "uniquesCount": 0,
                }
                starter_summary["hcViable"] = is_hardcore_viable_stats(starter_summary, stage="starter")
        elif is_mid_stage:
            # Mid-Game (<=25 Div) -> T15 Waystone + Lv 79 Quest Xesht control check
            stg["pobCode"] = encode_pob_code(ev_stg.pob_xml) if (ev_stg.ok and ev_stg.pob_xml) else ""
            stg["divines"] = round(max(3.0, applied_uniques_div + 4.0), 1)
            stg["benchmarkLabel"] = "T15 Waystone & Boss (≤25 Div · + Lv 79 Xesht Check)"
            if ev_stg.ok:
                x79_chk = evaluate_xesht_stage_check(worker, spec_stg, dps_s, scenario_level=79)
                if x79_chk is not None:
                    stg["bossCheck"] = x79_chk
                ev_s6_paid = _ev_with_paid_dps(ev_stg, dps_s)
                sim_s6 = simulate_build_suite(ev_s6_paid, main_gem=active_gem, boss_runs=6, map_runs=4, playstyle="balanced", tier_name="mid_game")
                sc_s6 = score_evaluation(ev_s6_paid, BUDGET_TIERS["mid_game"], active_gem, estimated_divines=stg["divines"], playstyle="balanced")
                stg["bossKillPct"] = round(sim_s6.pinnacle_boss.kill_rate * 100.0, 0)
                stg["bossTtk"] = round(sim_s6.pinnacle_boss.avg_ttk_seconds, 1)
                stg["manaPct"] = round(sim_s6.pinnacle_boss.mana_uptime * 100.0, 0)
                stg["oneShotDeaths"] = int(sim_s6.pinnacle_boss.one_shot_deaths)
                stg["mapSurvivalPct"] = round(sim_s6.t15_map.survival_rate * 100.0, 0)
                stg["mapsPerHour"] = round(sim_s6.t15_map.maps_per_hour, 1)
                mid_uniq_cnt = sum(1 for gi in (stg.get("gearSlots") or ()) if str(gi.get("rarity") or "").lower() == "unique")
                stg["uniquesCount"] = mid_uniq_cnt
                try:
                    shares_s6 = ev_stg.stats.damage_shares()
                    e_sh6 = float(shares_s6.get("fire", 0.0)) + float(shares_s6.get("cold", 0.0)) + float(shares_s6.get("lightning", 0.0))
                    stg["waystoneCheck"] = evaluate_waystone_stage_summary(
                        "t15",
                        clear_dps=dps_s,
                        boss_dps=dps_s,
                        move_speed_mod=ev_stg.stats.move_speed_mod,
                        coverage_factor=sim_s6.t15_map.coverage_factor,
                        phys_max_hit=pmh_s,
                        ele_max_hit=emh_s,
                        chaos_max_hit=ev_stg.stats.chaos_max_hit,
                        pool=max(1.0, ev_stg.stats.life + ev_stg.stats.energy_shield),
                        armour=ev_stg.stats.armour,
                        ele_res=min(ev_stg.stats.fire_res, ev_stg.stats.cold_res, ev_stg.stats.lightning_res),
                        chaos_immune=ev_stg.stats.chaos_immune,
                        elemental_damage_share=e_sh6,
                    )
                except Exception:
                    pass
                mid_summary = {
                    "viable": bool(dps_s >= 65_000.0 and ehp_s >= 14_000.0),
                    "dps": dps_s,
                    "ehp": ehp_s,
                    "physMaxHit": pmh_s,
                    "eleMaxHit": emh_s,
                    "chaosMaxHit": cmh_s,
                    "bossKillPct": stg["bossKillPct"],
                    "bossTtk": stg["bossTtk"],
                    "oneShotDeaths": stg["oneShotDeaths"],
                    "mapsPerHour": stg["mapsPerHour"],
                    "mapSurvivalPct": stg["mapSurvivalPct"],
                    "manaPct": stg["manaPct"],
                    "score": round(0.55 * sc_s6.overall + 0.45 * sim_s6.combined_sim_score, 2),
                    "divines": stg["divines"],
                    "uniquesCount": stg["uniquesCount"],
                }
                mid_summary["hcViable"] = is_hardcore_viable_stats(mid_summary, stage="mid_game")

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

    short_labels = (
        ("Act 1", "Act 2", "Act 3", "Act 4", "Act 5", "Act 6", "Starter 0-Uniq", "Mid-Game ≤25D", "Endgame BiS")
        if n_stages == 9
        else ("Act 1", "Act 2–3", "Act 4–6", "T1 Maps", "Starter 0-Uniq", "Mid-Game ≤25D", "Endgame BiS")
    )
    x_codes = (
        ("A1", "A2", "A3", "A4", "A5", "A6", "0-Uniq", "≤25D", "BiS")
        if n_stages == 9
        else ("Lv14", "Lv28", "Lv45", "Lv65", "0-Uniq", "≤25D", "BiS")
    )
    n_camp = max(1, n_stages - 3)
    starter_idx = max(0, n_stages - 3)
    mid_idx = max(0, n_stages - 2)
    end_idx = max(0, n_stages - 1)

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
        acts_cleared_100 = 0
        acts_cleared_60 = 0

        for i, s in enumerate(stgs):
            d_val = max(1.0, float(s.get("pobDps") or 1.0))
            e_val = max(1.0, float(s.get("pobEhp") or 1.0))
            bc = s.get("bossCheck") if isinstance(s.get("bossCheck"), dict) else None
            cat_off = (d_val / par_dps[i]) ** 0.42
            ehp_def = (e_val / par_ehp[i]) ** 0.52

            if i < n_camp and bc is not None:
                if bc.get("pass100"):
                    acts_cleared_100 += 1
                if bc.get("pass60"):
                    acts_cleared_60 += 1
                req_pace = max(1.0, float(bc.get("reqDps70") or bc.get("reqDps100") or STAGE_PAR_DPS_ANCHORS[i]))
                boss_off = (d_val / req_pace) ** 0.42
                off_par = round(_clamp(0.65 * boss_off + 0.35 * cat_off, 0.25, 2.75), 2)
                if bc.get("worstPoolPct") is not None:
                    if not bc.get("survivesAllSampled", True):
                        slam_def = 0.45
                    else:
                        headroom = max(0.05, 1.0 - float(bc["worstPoolPct"]) / 100.0)
                        slam_def = (headroom / 0.30) ** 0.40
                    def_par = round(_clamp(0.65 * ehp_def + 0.35 * slam_def, 0.25, 2.75), 2)
                else:
                    def_par = round(_clamp(ehp_def, 0.25, 2.75), 2)
            else:
                off_par = round(_clamp(cat_off, 0.25, 2.75), 2)
                def_par = round(_clamp(ehp_def, 0.25, 2.75), 2)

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
                    if i == mid_idx and b_rec.get("uniques"):
                        u_nm = b_rec["uniques"][0]["name"]
                        note = f"⚡ +{int(round(delta * 100))}% Spike ({u_nm} + 6L)"
                    elif i == end_idx and b_rec.get("uniques"):
                        note = f"⚡ +{int(round(delta * 100))}% BiS Spike"
                    elif i < n_camp and s.get("ascPoints", 0) > stgs[i - 1].get("ascPoints", 0):
                        note = f"⚡ +{int(round(delta * 100))}% Ascendancy Spike"
                    else:
                        note = f"⚡ +{int(round(delta * 100))}% Power Spike"
                    spikes.append(f"{short_labels[i]} (Lv {s['level']}): {note} → {ov_par:.2f}× Par")
            if not note and i < n_stages - 1 and ov_par < 0.72:
                note = "⚠ Pre-spike trough"
            s["curveNote"] = note
            overall_vals.append(ov_par)
            pt_obj: dict[str, Any] = {
                "stage": i + 1,
                "level": int(s["level"]),
                "code": x_codes[i],
                "short": short_labels[i],
                "skill": str(s.get("skill") or b_rec["mainSkill"]),
                "isCarry": is_carry,
                "dps": round(d_val, 0),
                "ehp": round(e_val, 0),
                "off": off_par,
                "def": def_par,
                "par": ov_par,
                "note": note,
            }
            if bc is not None:
                pt_obj["boss"] = {
                    "name": bc.get("boss"),
                    "lvl": bc.get("areaLvl"),
                    "reqDps": bc.get("reqDps70") or bc.get("reqDps60") or bc.get("reqDps100"),
                    "pace": bc.get("paceMult"),
                    "pass100": bc.get("pass100"),
                    "pass60": bc.get("pass60"),
                    "slam": bc.get("worstSkill"),
                    "slamMit": bc.get("worstMit"),
                    "slamPct": bc.get("worstPoolPct"),
                    "survives": bc.get("survivesAllSampled"),
                    "unk": bc.get("unknownForms") or [],
                }
            wc = s.get("waystoneCheck") if isinstance(s.get("waystoneCheck"), dict) else None
            if wc is not None:
                pt_obj["waystone"] = {
                    "label": wc.get("label"),
                    "lvl": wc.get("areaLvl"),
                    "objSec": wc.get("objectiveSec"),
                    "rawMph": wc.get("completedMapsPerHour"),
                    "juicedPct": wc.get("juicedSlowdownPct"),
                    "boss": wc.get("worstBoss"),
                    "skill": wc.get("worstSkill"),
                    "mit": wc.get("worstMit"),
                    "poolPct": wc.get("worstPoolPct"),
                    "survives": wc.get("survivesAllSampled"),
                }
            points.append(pt_obj)

        # Clear any "Pre-spike trough" note whose subsequent stages never actually recover by >= +0.15x Par
        for i, pt in enumerate(points):
            if pt["note"] == "⚠ Pre-spike trough":
                later_max = max(overall_vals[i + 1 :]) if i + 1 < len(overall_vals) else overall_vals[i]
                if later_max < overall_vals[i] + 0.15:
                    pt["note"] = "⚠ Mid-curve dip" if i < len(points) - 1 else ""
                    stgs[i]["curveNote"] = pt["note"]

        min_par = min(overall_vals) if overall_vals else 1.0
        camp_avg = sum(overall_vals[:n_camp]) / float(n_camp) if len(overall_vals) >= n_camp else 1.0
        early_avg = sum(overall_vals[: starter_idx + 1]) / float(starter_idx + 1) if len(overall_vals) > starter_idx else 1.0
        s5_par = overall_vals[starter_idx] if len(overall_vals) > starter_idx else 1.0
        s6_par = overall_vals[mid_idx] if len(overall_vals) > mid_idx else s5_par
        end_par = overall_vals[-1] if overall_vals else 1.0
        late_jump = end_par - s5_par
        mid_jump = s6_par - s5_par

        if min_par >= 0.90 and end_par >= 0.90 and b_rec.get("starterViable", True):
            curve_tag = "Smooth Lv 1→95"
            curve_summary = (
                f"Smooth progression — stays ≥{min_par:.2f}× Par from Act 1 Geonor straight through Endgame BiS ({acts_cleared_100}/6 Act Bosses on pace)."
            )
        elif late_jump >= 0.22 or (mid_jump >= 0.25 and end_par >= s5_par + 0.12):
            use_mid = mid_jump >= 0.25 and s6_par >= end_par - 0.05
            spike_lbl = "Mid-Game (≤25 Div)" if use_mid else "Endgame BiS"
            target_par = s6_par if use_mid else end_par
            curve_tag = "Gear / Spike Scaler"
            curve_summary = (
                f"Late-blooming scaler — {s5_par:.2f}× Par on 0-unique gear, then climbs to {target_par:.2f}× Par at {spike_lbl}."
            )
        elif camp_avg >= 1.08 and end_par >= 0.88:
            curve_tag = "Strong Early & Starter"
            curve_summary = (
                f"Fast campaign & Day-1 starter ({acts_cleared_100}/6 Act Bosses on pace · {camp_avg:.2f}× avg Act Par) holding {end_par:.2f}× Par at BiS."
            )
        elif camp_avg >= 1.05 and end_par < 0.88:
            curve_tag = "Early Cruiser · Soft Ceiling"
            curve_summary = (
                f"Cruises through Acts 1–6 ({acts_cleared_100}/6 Act Bosses on pace · {camp_avg:.2f}× Par), then tapers to {end_par:.2f}× Par at Lv 82 Pinnacle."
            )
        elif camp_avg < 0.86 and end_par >= 0.92 and (end_par - camp_avg) >= 0.16:
            curve_tag = "Late Bloomer"
            curve_summary = (
                f"Modest early campaign ({camp_avg:.2f}× Act Par) that comes online at higher levels & gear ({end_par:.2f}× Endgame Par)."
            )
        else:
            curve_tag = "Steady Progression"
            curve_summary = (
                f"Balanced progression ({acts_cleared_100}/6 Act Bosses on pace · {camp_avg:.2f}× Act Par → {s5_par:.2f}× 0-Unique → {end_par:.2f}× BiS)."
            )

        curve_obj = {
            "tag": curve_tag,
            "summary": curve_summary,
            "minPar": round(min_par, 2),
            "earlyPar": round(early_avg, 2),
            "endPar": round(overall_vals[-1], 2),
            "actsCleared100": acts_cleared_100,
            "actsCleared60": acts_cleared_60,
            "provisionalBosses": True,
            "steamBuild": "27379638",
            "spikes": spikes[:3],
            "points": points,
        }
        b_rec["powerCurve"] = curve_obj
        exp["powerCurve"] = curve_obj


def compute_milestone_respecs(stages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute exact passive `respecs` count between consecutive stages.

    Acts 1->6 stay 0-respec connected prefixes; big milestone jumps (A6 -> SSF, SSF -> <=25D,
    <=25D -> BiS) accurately report the number of unallocated nodes when a fork pivots (e.g. CI/HoWA).
    """
    prev_nodes: set[int] = set()
    for idx, stg in enumerate(stages):
        cur_nodes = {int(n) for n in (stg.get("nodes") or ()) if str(n).isdigit()}
        if idx == 0:
            stg["respecs"] = 0
        else:
            dropped = len(prev_nodes - cur_nodes)
            stg["respecs"] = int(dropped)
        prev_nodes = cur_nodes
    return stages


def annotate_early_trade_unique_swaps(
    gd: GameData,
    econ: EconomySnapshot,
    entry: ArchiveEntry,
    stages: list[dict[str, Any]],
    *,
    max_early_divines: float = 2.0,
) -> list[dict[str, Any]]:
    """Annotate Trade campaign stages (`Acts 1-6`) when a cheap enabling unique (`<= 2 Div`,
    `req_level <= stage.level`) can be equipped early instead of waiting until Endgame maps.

    SSF progression always ignores `tradeEarlyUniques` and stays strictly 0-Unique from Act 1 -> Lv 95.
    """
    equipped = list(getattr(entry, "equipped_uniques", None) or ())
    if not equipped or not stages:
        return stages

    cheap_candidates: list[dict[str, Any]] = []
    for u in equipped:
        if not isinstance(u, dict):
            continue
        uname = str(u.get("name") or "").strip()
        uslot = str(u.get("slot") or "").strip()
        if not uname:
            continue
        uobj = gd.uniques_by_name.get(uname)
        req_lvl = int(getattr(uobj, "level_req", 0) or u.get("req_level", 0) or 0)
        price = float(econ.unique_price(uname)) if hasattr(econ, "unique_price") else float(u.get("divines", 99.0) or 99.0)
        if price <= max_early_divines and req_lvl <= 64:
            cheap_candidates.append({
                "name": uname,
                "slot": uslot,
                "reqLevel": req_lvl,
                "divines": round(price, 2),
            })

    if not cheap_candidates:
        return stages

    # Only annotate Acts 1-6 (stages 0..5); stages 6..8 handle SSF / <=25D / BiS explicitly
    n_camp = min(6, len(stages))
    announced: set[str] = set()
    for idx in range(n_camp):
        stg = stages[idx]
        lvl = int(stg.get("level", 15))
        unlocked_here = [c for c in cheap_candidates if c["reqLevel"] <= lvl and c["name"] not in announced]
        if unlocked_here:
            stg["tradeEarlyUniques"] = unlocked_here
            for c in unlocked_here:
                announced.add(c["name"])
    return stages
