"""Stage C: Multi-checkpoint Act 1 -> Maps Leveling Progression Solver."""

from __future__ import annotations

import json
import shutil
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import networkx as nx

import poe2_engine.config as _cfg_mod
from poe2_engine.config import (
    BUDGET_TIERS,
    HONEST_BOSS_CONFIG,
    HONEST_CAMPAIGN_CONFIG,
    LEVELING_CHECKPOINTS,
    OUTPUT_DIR,
    LevelingCheckpoint,
)
from poe2_engine.data_extractor import AscendancyInfo, ClassInfo, GameData, GemInfo
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import GearPlan, synthesize_gear_plan
from poe2_engine.optimizer import (
    DEFAULT_SKILL_SEEDS,
    _build_spec_dict,
    _compute_main_skill_count,
    _pick_spirit_gems,
    _pick_utility_skill_groups,
    infer_earned_config,
    is_viable_main_skill,
    optimize_support_gems,
)
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.pob_xml import encode_pob_code
from poe2_engine.scoring import BuildScore, score_evaluation
from poe2_engine.synergy import get_synergy_graph
from poe2_engine.tree_optimizer import _asc_point_cost, auto_attribute_choices, optimize_passive_tree
from poe2_engine.uniques import _replace_slot_item, format_unique_for_pob


def default_poe2_build_planner_dir() -> Path:
    """Return GGG's official Path of Exile 2 in-game BuildPlanner directory on Windows/Unix."""
    return Path.home() / "Documents" / "My Games" / "Path of Exile 2" / "BuildPlanner"


def _strip_poe2_braces(text: str) -> str:
    """Strip stray curly braces so PoE2 BuildPlanner custom markup parser never breaks."""
    return text.replace("{", "(").replace("}", ")")


def _slice_ascendancy_by_points(game_data: GameData, asc_nodes: list[int], max_points: int) -> list[int]:
    """Slice an ordered ascendancy node list up to `max_points`, counting `isMultipleChoiceOption` nodes as 0 pts.

    Never severs a 0-cost `isMultipleChoiceOption` child from its already-allocated `isMultipleChoice` parent!
    """
    if max_points <= 0 or not asc_nodes:
        return []
    picked: list[int] = []
    picked_set: set[int] = set()
    cost = 0
    for nid in asc_nodes:
        meta = game_data.nodes.get(nid, {})
        if meta.get("isMultipleChoiceOption"):
            # Costs 0 points: include only if its parent choice node is already picked
            linked = {int(x) for x in (meta.get("linked") or ())}
            if linked & picked_set:
                picked.append(nid)
                picked_set.add(nid)
            continue
        if cost + 1 > max_points:
            continue
        picked.append(nid)
        picked_set.add(nid)
        cost += 1
    # Ensure any 0-cost option child in `asc_nodes` whose parent was picked at the last point is attached
    for nid in asc_nodes:
        if nid in picked_set:
            continue
        meta = game_data.nodes.get(nid, {})
        if meta.get("isMultipleChoiceOption"):
            linked = {int(x) for x in (meta.get("linked") or ())}
            if linked & picked_set:
                picked.append(nid)
                picked_set.add(nid)
    return picked


def _bfs_connected_prefix(g: nx.Graph, root: int, target_nodes: list[int], limit: int) -> list[int]:
    """Return up to `limit` connected nodes from `target_nodes` expanding outward from `root`."""
    if root not in g or not target_nodes or limit <= 0:
        return []
    allowed = {root} | {n for n in target_nodes if n in g}
    sub = g.subgraph(allowed)
    if root not in sub:
        return []
    ordered: list[int] = []
    visited = {root}
    queue = [root]
    while queue and len(ordered) < limit:
        u = queue.pop(0)
        for v in sub.neighbors(u):
            if v not in visited:
                visited.add(v)
                ordered.append(v)
                queue.append(v)
                if len(ordered) >= limit:
                    break
    return ordered


@dataclass
class CheckpointResult:
    checkpoint: LevelingCheckpoint
    active_gem: GemInfo
    support_gems: list[GemInfo]
    spirit_gems: list[GemInfo]
    gear_plan: GearPlan
    main_nodes: list[int]
    ascendancy_nodes: list[int]
    respecced_nodes: int
    pivoted_from: str | None
    evaluation: EvaluationResult
    score: BuildScore
    pob_code: str = ""
    weapon_set1_nodes: list[int] = field(default_factory=list)
    weapon_set2_nodes: list[int] = field(default_factory=list)
    utility_skills: list[str] = field(default_factory=list)
    keystones: list[str] = field(default_factory=list)


_CLASS_PRIMARY_ATTRS: dict[str, set[str]] = {
    "Warrior": {"str"},
    "Marauder": {"str"},
    "Templar": {"str", "int"},
    "Druid": {"str", "int"},
    "Ranger": {"dex"},
    "Huntress": {"dex"},
    "Mercenary": {"str", "dex"},
    "Duelist": {"str", "dex"},
    "Monk": {"dex", "int"},
    "Shadow": {"dex", "int"},
    "Witch": {"int"},
    "Sorceress": {"int"},
}

# Setup, primer, cooldown-utility, or combo-detonator skills that should never be chosen
# as a standalone campaign leveling carry when the build's target skill is still locked.
_NON_CARRY_SETUP_SKILLS: frozenset[str] = frozenset({
    "volcano",
    "entangle",
    "thunderstorm",
    "frost bomb",
    "solar orb",
    "orb of storms",
    "living bomb",
    "snap",
    "falling thunder",
    "frozen locus",
    "whirling slash",
    "bloodied blade",
    "shield wall",
    "lightning rod",
    "vine arrow",
    "raise zombie",
    "tempest bell",
})


def _candidate_leveling_skills(
    game_data: GameData,
    cls: ClassInfo,
    target_gem: GemInfo,
    checkpoint: LevelingCheckpoint,
    prev_skill_name: str | None = None,
    ascendancy_name: str = "",
    allocated_asc_nodes: list[int] | set[int] | None = None,
    skill_minion_id: str = "",
    skill_minion_name: str = "",
) -> list[GemInfo]:
    """Return skills legally unlocked at this checkpoint (target if unlocked + best early weapon/tag & class skills).

    100% patch-agnostic for PoE2 1.0: filters out off-attribute gems, combo-only primers/payoffs/orbs, and
    weapon-mismatched attacks, then prioritizes unlocked core campaign carries so late-unlocking skills
    (e.g. Flameblast, Comet, Lightning Conduit, Gathering Storm, Summon Spectre) level smoothly.
    """
    cands: list[GemInfo] = []
    seen: set[str] = set()

    target_weapons = set(target_gem.weapon_types)
    if "Quarterstaff" in target_weapons:
        target_weapons.add("Staff")
    target_tags = {t.lower() for t in target_gem.tags}
    is_target_minion = "minion" in target_tags
    is_target_shapeshift = "shapeshift" in target_tags
    is_target_trap = "trap" in target_tags or bool({"Trap", "TrapTool"} & target_weapons)
    is_target_spell = "spell" in target_tags and "attack" not in target_tags and not is_target_minion

    allowed_attrs: set[str] = set(_CLASS_PRIMARY_ATTRS.get(cls.name, set()))
    if int(getattr(target_gem, "req_str", 0) or 0) >= 30:
        allowed_attrs.add("str")
    if int(getattr(target_gem, "req_dex", 0) or 0) >= 30:
        allowed_attrs.add("dex")
    if int(getattr(target_gem, "req_int", 0) or 0) >= 30:
        allowed_attrs.add("int")
    if not allowed_attrs:
        allowed_attrs = {"str", "dex", "int"}

    def _is_unlocked(g: GemInfo) -> bool:
        is_tgt = g.name == target_gem.name
        return game_data.is_skill_unlocked(
            g,
            checkpoint.max_gem_req_level,
            ascendancy_name=ascendancy_name,
            allocated_asc_nodes=allocated_asc_nodes,
            max_asc_points=checkpoint.ascendancy_points,
            skill_minion_id=(skill_minion_id if is_tgt else ""),
            skill_minion_name=(skill_minion_name if is_tgt else ""),
        )

    def _is_valid_campaign_carry(g: GemInfo) -> bool:
        if g.name == target_gem.name:
            return True
        g_low = g.name.strip().lower()
        if g_low in _NON_CARRY_SETUP_SKILLS:
            return False
        if not is_viable_main_skill(g):
            return False
        g_tags = {t.lower() for t in g.tags}
        # Only allow spirit-reserving starters (e.g. Skeletal Frost Mage/Arsonist/Sniper) for minion builds
        if g.spirit_cost > 0 and not (is_target_minion and "minion" in g_tags and g.spirit_cost <= 130):
            return False
        # Never pick non-innate tier-0 or shapeshift skills as campaign starters for unrelated archetypes
        if g.tier <= 0:
            if not (is_target_shapeshift and "shapeshift" in g_tags):
                return False
        if "shapeshift" in g_tags and not is_target_shapeshift:
            return False
        # Exclude primer/cooldown/payoff/orb/travel utilities from solo campaign carry duty
        blocked_carry_tags = {"orb", "remnant", "travel", "mark", "meta", "conditional"}
        if not is_target_trap:
            blocked_carry_tags.add("payoff")
        if g_tags & blocked_carry_tags:
            return False
        if float(getattr(g, "cooldown", 0.0) or 0.0) >= 2.5 and not is_target_trap:
            return False
        # Reject off-attribute carries that starve for Str/Dex/Int on a 0-respec connected passive prefix
        if int(getattr(g, "req_str", 0) or 0) >= 40 and "str" not in allowed_attrs:
            return False
        if int(getattr(g, "req_dex", 0) or 0) >= 40 and "dex" not in allowed_attrs:
            return False
        if int(getattr(g, "req_int", 0) or 0) >= 40 and "int" not in allowed_attrs:
            return False
        # Enforce weapon compatibility for trap and weapon-bound attack archetypes
        g_weapons = set(g.weapon_types)
        if "Quarterstaff" in g_weapons:
            g_weapons.add("Staff")
        if is_target_trap:
            if "trap" not in g_tags:
                return False
        elif target_weapons and not is_target_spell and not is_target_minion:
            if not g_weapons or not (g_weapons & target_weapons):
                return False
        elif is_target_spell and g_weapons:
            return False
        return True

    def _add(g: GemInfo | None) -> None:
        if g and g.name not in seen and _is_unlocked(g) and _is_valid_campaign_carry(g):
            cands.append(g)
            seen.add(g.name)

    # 1. Target endgame skill ONLY if its Uncut Gem tier / bound / ascendancy / item source is legally unlocked!
    _add(target_gem)

    # 2. Keep previous checkpoint's leveling skill in contention so transitions are smooth and never forced early
    if prev_skill_name and prev_skill_name != target_gem.name and checkpoint.level < 80:
        _add(game_data.gems_by_name.get(prev_skill_name))

    # 3. Patch-agnostic early weapon/tag-matched skills (ideal for cross-class builds & brand-new PoE2 1.0 skills!)
    if checkpoint.level < 80:
        early_scored: list[tuple[int, int, int, str, GemInfo]] = []
        for g in game_data.active_gems:
            if g.name in seen or not _is_unlocked(g) or not _is_valid_campaign_carry(g):
                continue
            g_tags = {t.lower() for t in g.tags}
            g_weapons = set(g.weapon_types)
            if "Quarterstaff" in g_weapons:
                g_weapons.add("Staff")
            compat = 0
            if is_target_minion and "minion" in g_tags:
                compat += 5
            elif is_target_trap and "trap" in g_tags:
                compat += 5
            elif target_weapons and (g_weapons & target_weapons):
                compat += 4
            elif is_target_spell and ("spell" in g_tags and "attack" not in g_tags):
                compat += 3
            elif (not is_target_spell) and (not is_target_minion) and ("attack" in g_tags):
                compat += 2
            # Give extra weight to matching damage element so Fire spells prefer Fireball/Ember Fusillade over off-element spells
            elem_tags = {"fire", "cold", "lightning", "chaos", "physical"}
            compat += 2 * len((target_tags & g_tags) & elem_tags)
            compat += len(
                (target_tags & g_tags)
                & {
                    "projectile", "area", "melee", "minion", "totem",
                    "persistent", "undead", "companion", "trap",
                }
            )
            # Prefer core Tier 3-7 workhorse carries (e.g. Ember Fusillade, Fireball, Frostbolt, Arc, Essence Drain,
            # Ice Strike, Tempest Flurry, Rapid Shot, Skeletal Frost Mage) once unlocked over Tier 1 beach starters.
            tier_pref = 2 if 3 <= g.tier <= 7 else (1 if 1 <= g.tier <= 2 else 0)
            if compat >= 2:
                early_scored.append((compat, tier_pref, -abs(g.tier - 5), g.name, g))
        early_scored.sort(key=lambda x: (-x[0], -x[1], -x[2], x[3]))
        for _, _, _, _, g in early_scored[:4]:
            _add(g)

    # 4. Also consider 2 fast class-native early skills (in case leveling with a class starter & pivoting is faster)
    if checkpoint.level < 65:
        added_cls = 0
        for name in DEFAULT_SKILL_SEEDS.get(cls.name, []):
            g = game_data.gems_by_name.get(name)
            if g and g.name not in seen and _is_unlocked(g) and _is_valid_campaign_carry(g):
                _add(g)
                added_cls += 1
                if added_cls >= 2:
                    break

    return cands[:6] if cands else [target_gem]


def _apply_entry_uniques(game_data: GameData, gear: GearPlan, saved_uniques: list[dict[str, Any]]) -> GearPlan:
    if not saved_uniques:
        return gear
    items = list(gear.items)
    unique_jewel_raw = gear.unique_jewel_raw
    applied: list[dict[str, Any]] = []
    extra_div = 0.0
    slot_savings = gear.estimated_divines * 0.12
    for u in saved_uniques:
        uname = str(u.get("name", ""))
        slot = str(u.get("slot", ""))
        meta = game_data.uniques_by_name.get(uname)
        if not meta or not slot:
            continue
        pob_raw = format_unique_for_pob(str(meta.get("raw", "")))
        if not pob_raw:
            continue
        if slot == "Unique Jewel":
            unique_jewel_raw = pob_raw
        else:
            items = _replace_slot_item(items, slot, pob_raw)
        applied.append(dict(u))
        extra_div += float(u.get("divines", 0.0)) - slot_savings
    return GearPlan(
        items=items,
        estimated_divines=round(max(0.0, gear.estimated_divines + extra_div), 2),
        weapon_type=gear.weapon_type,
        defense_profile=gear.defense_profile,
        equipped_uniques=applied,
        jewel_raw=gear.jewel_raw,
        unique_jewel_raw=unique_jewel_raw,
        anoint_notable=gear.anoint_notable,
        character_runes=dict(gear.character_runes),
        offense_profile=gear.offense_profile,
        empty_offhand=gear.empty_offhand,
        jewel_pool=list(gear.jewel_pool),
        giants_blood_shield=gear.giants_blood_shield,
        dual_wield=gear.dual_wield,
        stat_axis=gear.stat_axis,
        skill_minion_id=gear.skill_minion_id,
    )


def solve_leveling_progression(
    game_data: GameData,
    economy: EconomySnapshot,
    class_name: str,
    ascendancy_name: str,
    target_skill_name: str,
    tree_iterations: int = 12,
    respec_penalty: float = 0.35,
    endgame_entry: Any | None = None,
    budget_name: str = "endgame",
    one_button: bool = False,
    progress_cb: Any = None,
) -> list[CheckpointResult]:
    """Solve Act 1 -> Endgame checkpoints with gem unlock tiers, gold respec minimization, and optional endgame anchor.

    When `endgame_entry` (an ArchiveEntry from a trained MAP-Elites archive) is supplied:
      - Campaign & early-map checkpoints (Lv 14..80) path smoothly toward the endgame elite's tree
        and defense profile to minimize gold respecs.
      - The final checkpoint reproduces the EXACT winning endgame build (nodes, ascendancy, weapon sets,
        supports, spirit buffs, curses/debuffs, uniques, anoints, runes, and jewels).
    """
    cls = game_data.find_class(class_name)
    asc = game_data.find_ascendancy(cls, ascendancy_name)
    target_gem = game_data.find_gem(target_skill_name)
    target_def_profile = (getattr(endgame_entry, "defense_profile", "") or None) if endgame_entry is not None else None
    target_endgame_nodes: list[int] = list(getattr(endgame_entry, "main_nodes", []) or []) if endgame_entry is not None else []
    endgame_support_names: set[str] = set(getattr(endgame_entry, "supports", []) or []) if endgame_entry is not None else set()

    worker = PoBWorker()
    results: list[CheckpointResult] = []
    prev_nodes: list[int] | None = None
    prev_skill_name: str | None = None
    prev_support_names: set[str] = set()

    try:
        for idx, cp in enumerate(LEVELING_CHECKPOINTS):
            is_final = idx == len(LEVELING_CHECKPOINTS) - 1
            if progress_cb:
                progress_cb(idx + 1, len(LEVELING_CHECKPOINTS), f"Lv {cp.level} ({cp.label})")

            # If anchored to a trained endgame elite, reproduce that exact winning build on the final stage!
            if is_final and endgame_entry is not None:
                eg_tier = BUDGET_TIERS.get(endgame_entry.budget_tier or budget_name, BUDGET_TIERS["endgame"])
                eg_cp = LevelingCheckpoint(
                    level=eg_tier.character_level,
                    label=f"Endgame ({eg_tier.name})",
                    max_gem_req_level=90,
                    gem_level=eg_tier.gem_level,
                    support_slots=eg_tier.support_slots,
                    passive_points=len(endgame_entry.main_nodes),
                    ascendancy_points=_asc_point_cost(game_data, list(endgame_entry.ascendancy_nodes)),
                    gear_tier=eg_tier.rare_tier,
                    enemy_level=82,
                )
                sup_gems = [game_data.gems_by_name[n] for n in endgame_entry.supports if n in game_data.gems_by_name]
                sp_gems = [game_data.gems_by_name[n] for n in endgame_entry.spirit_gems if n in game_data.gems_by_name]
                base_gear = synthesize_gear_plan(
                    game_data, target_gem, tier_name=eg_tier.rare_tier, char_level=eg_tier.character_level,
                    economy=economy, max_divines=eg_tier.max_divines, ascendancy_name=asc.name,
                    defense_profile_override=target_def_profile,
                    offense_profile_override=(getattr(endgame_entry, "offense_profile", "") or None),
                )
                gear = _apply_entry_uniques(game_data, base_gear, list(endgame_entry.equipped_uniques or []))
                ws_map: dict[str, int] = {}
                for nid in endgame_entry.weapon_set1_nodes:
                    ws_map[str(nid)] = 1
                for nid in endgame_entry.weapon_set2_nodes:
                    ws_map[str(nid)] = 2
                all_nodes = list(dict.fromkeys([
                    *endgame_entry.main_nodes,
                    *endgame_entry.weapon_set2_nodes,
                    *endgame_entry.ascendancy_nodes,
                ]))
                is_1b = bool(one_button or getattr(endgame_entry, "one_button", False))
                combo_pair = get_synergy_graph(game_data).resolve_combo_partner(target_gem, one_button=is_1b)
                u_groups = _pick_utility_skill_groups(
                    game_data, target_gem, gem_level=eg_tier.gem_level, gem_quality=eg_tier.gem_quality,
                    one_button=is_1b, combo_pair=combo_pair, spirit_gems=sp_gems, max_spirit=190,
                )
                main_count = _compute_main_skill_count(
                    target_gem, sp_gems, estimated_spirit=240, ascendancy_name=asc.name,
                    tree_version=game_data.tree_version, one_button=is_1b,
                )
                earned_cfg = infer_earned_config(
                    HONEST_BOSS_CONFIG, target_gem, sp_gems, u_groups,
                    main_count=main_count, one_button=is_1b, combo_pair=combo_pair,
                )
                spec = _build_spec_dict(
                    cls, asc, eg_tier.character_level, target_gem, sup_gems, sp_gems, gear,
                    all_nodes, dict(endgame_entry.attribute_choices),
                    eg_tier.gem_level, eg_tier.gem_quality, earned_cfg,
                    include_exports=True,
                    export_name=f"06 Endgame Lv{eg_tier.character_level} - {asc.name} {target_gem.name}",
                    weapon_sets=ws_map or None,
                    active_weapon_set=1,
                    utility_groups=u_groups,
                    game_data=game_data,
                    main_count=main_count,
                )
                ev = worker.evaluate_spec(spec)
                sc = score_evaluation(ev, eg_tier, target_gem, gear.estimated_divines)
                respecced = len(set(prev_nodes) - set(endgame_entry.main_nodes)) if prev_nodes else 0
                pivoted_from = prev_skill_name if (prev_skill_name and prev_skill_name != target_gem.name) else None
                ks_names = [
                    str(game_data.nodes[nid]["name"])
                    for nid in endgame_entry.main_nodes
                    if game_data.nodes.get(nid, {}).get("isKeystone")
                ]
                results.append(
                    CheckpointResult(
                        checkpoint=eg_cp,
                        active_gem=target_gem,
                        support_gems=sup_gems,
                        spirit_gems=sp_gems,
                        gear_plan=gear,
                        main_nodes=list(endgame_entry.main_nodes),
                        ascendancy_nodes=list(endgame_entry.ascendancy_nodes),
                        respecced_nodes=respecced,
                        pivoted_from=pivoted_from,
                        evaluation=ev,
                        score=sc,
                        pob_code=encode_pob_code(ev.pob_xml) if ev.pob_xml else "",
                        weapon_set1_nodes=list(endgame_entry.weapon_set1_nodes),
                        weapon_set2_nodes=list(endgame_entry.weapon_set2_nodes),
                        utility_skills=[g["label"] for g in u_groups],
                        keystones=ks_names,
                    )
                )
                break

            campaign_mode = cp.level < 65
            budget_tier = BUDGET_TIERS["league_start"] if cp.level < 88 else BUDGET_TIERS["mid_game"]
            _cc_fn = getattr(_cfg_mod, "campaign_config_for_level", None)
            if callable(_cc_fn) and cp.level < 75:
                _cp_cfg = _cc_fn(cp.level)
                base_cp_cfg = (
                    _cp_cfg
                    if campaign_mode
                    else {**HONEST_BOSS_CONFIG, "resistancePenalty": _cp_cfg.get("resistancePenalty", -60)}
                )
            else:
                base_cp_cfg = HONEST_CAMPAIGN_CONFIG if campaign_mode else HONEST_BOSS_CONFIG
            cfg = {**base_cp_cfg, "enemyLevel": cp.enemy_level}

            # If anchored to an endgame tree, seed campaign checkpoints along a connected prefix of that endgame tree!
            eg_prefix = (
                _bfs_connected_prefix(game_data.main_graph, cls.start_node_id, target_endgame_nodes, cp.passive_points)
                if target_endgame_nodes
                else []
            )
            seed_for_cp = prev_nodes if prev_nodes else (eg_prefix or None)

            candidates = _candidate_leveling_skills(
                game_data, cls, target_gem, cp, prev_skill_name=prev_skill_name, ascendancy_name=asc.name
            )
            best_cp_res: CheckpointResult | None = None
            best_adj_score = -1e9

            for cand_gem in candidates:
                gear = synthesize_gear_plan(
                    game_data, cand_gem, tier_name=cp.gear_tier, char_level=cp.level, economy=economy,
                    ascendancy_name=asc.name,
                    defense_profile_override=target_def_profile if cp.level >= 45 else None,
                )
                # PoE2 0.5 campaign Spirit progression: A1=30 (Lv11), A2=30, A3/A4=60 (Lv36), Interludes=100 (Lv61), Maps=150
                if cp.level < 11:
                    max_spirit = 0
                elif cp.level < 36:
                    max_spirit = 30
                elif cp.level < 61:
                    max_spirit = 60
                elif cp.level < 80:
                    max_spirit = 100
                else:
                    max_spirit = 150
                spirit_gems = (
                    _pick_spirit_gems(
                        game_data, cand_gem, max_spirit=max_spirit,
                        defense_profile=gear.defense_profile, max_gem_level=cp.max_gem_req_level,
                    )
                    if max_spirit >= 30
                    else []
                )
                u_groups = (
                    _pick_utility_skill_groups(
                        game_data, cand_gem, gem_level=cp.gem_level, gem_quality=0 if campaign_mode else 20,
                        campaign_mode=campaign_mode,
                    )
                    if not campaign_mode
                    else []
                )
                main_count = _compute_main_skill_count(
                    cand_gem, spirit_gems, estimated_spirit=max_spirit + 40,
                    ascendancy_name=asc.name, tree_version=game_data.tree_version,
                ) if not campaign_mode else 1
                earned_cfg = infer_earned_config(cfg, cand_gem, spirit_gems, u_groups, main_count=main_count) if not campaign_mode else cfg

                # Quick support selection restricted to supports unlocked at this checkpoint,
                # with a gentle continuity tie-breaker for already-cut or endgame-keeper supports!
                supports, _ = optimize_support_gems(
                    worker, game_data, cls, asc, cp.level, cand_gem, spirit_gems, gear,
                    seed_for_cp or [], {}, budget_tier,
                    max_supports=cp.support_slots,
                    max_gem_level=cp.max_gem_req_level,
                    candidate_limit=10,
                    config=earned_cfg,
                    utility_groups=u_groups,
                    preferred_supports=prev_support_names | endgame_support_names,
                    continuity_bonus=0.08,
                )

                # Load build and optimize connected passive tree anchored to previous checkpoint / endgame prefix
                base_spec = _build_spec_dict(
                    cls, asc, cp.level, cand_gem, supports, spirit_gems, gear,
                    seed_for_cp or [], {}, cp.gem_level, 0 if campaign_mode else 20, earned_cfg,
                    utility_groups=u_groups, game_data=game_data, main_count=main_count,
                )
                worker.evaluate_spec(base_spec)

                tree_sol = optimize_passive_tree(
                    worker, game_data, cls, asc, cand_gem, gear.weapon_type, gear.defense_profile,
                    budget_tier, gear.estimated_divines,
                    max_passives=cp.passive_points,
                    ascendancy_points=cp.ascendancy_points,
                    iterations=tree_iterations,
                    campaign_mode=campaign_mode,
                    seed_nodes=seed_for_cp,
                    respec_penalty_per_node=respec_penalty,
                    rng_seed=500 + idx * 17,
                )

                # Also test direct connected prefix of the winning endgame tree (often saves 10-20 gold respecs!)
                if eg_prefix and len(eg_prefix) >= min(10, cp.passive_points // 2):
                    eg_asc = (
                        _slice_ascendancy_by_points(game_data, list(endgame_entry.ascendancy_nodes), cp.ascendancy_points)
                        if (endgame_entry is not None and cp.ascendancy_points > 0)
                        else tree_sol.ascendancy_nodes
                    )
                    eg_attr = auto_attribute_choices(game_data, eg_prefix, cand_gem)
                    ev_pre = worker.evaluate_tree_fast(cls.id, asc.id, eg_prefix + eg_asc, eg_attr)
                    sc_pre = score_evaluation(ev_pre, budget_tier, cand_gem, gear.estimated_divines, campaign_mode=campaign_mode)
                    # Prefer endgame-aligned prefix if within 6% of greedy tree score (saves future respecs!)
                    if ev_pre.ok and sc_pre.overall >= tree_sol.score.overall - 3.0:
                        tree_sol.main_nodes = list(eg_prefix)
                        tree_sol.ascendancy_nodes = list(eg_asc)
                        tree_sol.attribute_choices = eg_attr
                        tree_sol.evaluation = ev_pre
                        tree_sol.score = sc_pre

                respecced = len(set(prev_nodes) - set(tree_sol.main_nodes)) if prev_nodes else 0
                # Reward staying aligned with endgame destination nodes so respecs stay tiny
                endgame_overlap_bonus = 0.0
                if target_endgame_nodes:
                    overlap = len(set(tree_sol.main_nodes) & set(target_endgame_nodes))
                    endgame_overlap_bonus = 4.0 * (overlap / max(1, len(tree_sol.main_nodes)))
                target_bonus = 2.5 if cand_gem.name == target_gem.name else 0.0
                weapon_swap_penalty = 0.0
                if prev_skill_name and prev_skill_name != cand_gem.name and cand_gem.name != target_gem.name:
                    weapon_swap_penalty = 3.5

                adj = tree_sol.score.overall + target_bonus + endgame_overlap_bonus - respecced * respec_penalty - weapon_swap_penalty
                if adj > best_adj_score:
                    best_adj_score = adj
                    pivoted_from = prev_skill_name if (prev_skill_name and prev_skill_name != cand_gem.name) else None
                    exp_spec = _build_spec_dict(
                        cls, asc, cp.level, cand_gem, supports, spirit_gems, gear,
                        tree_sol.all_nodes, tree_sol.attribute_choices,
                        cp.gem_level, 0 if campaign_mode else 20, earned_cfg,
                        include_exports=True,
                        export_name=f"{idx + 1:02d} {cp.label} Lv{cp.level} - {asc.name} {cand_gem.name}",
                        utility_groups=u_groups,
                        game_data=game_data,
                        main_count=main_count,
                    )
                    exp_eval = worker.evaluate_spec(exp_spec)
                    ks_names = [
                        str(game_data.nodes[nid]["name"])
                        for nid in tree_sol.main_nodes
                        if game_data.nodes.get(nid, {}).get("isKeystone")
                    ]
                    best_cp_res = CheckpointResult(
                        checkpoint=cp,
                        active_gem=cand_gem,
                        support_gems=supports,
                        spirit_gems=spirit_gems,
                        gear_plan=gear,
                        main_nodes=tree_sol.main_nodes,
                        ascendancy_nodes=tree_sol.ascendancy_nodes,
                        respecced_nodes=respecced,
                        pivoted_from=pivoted_from,
                        evaluation=exp_eval,
                        score=tree_sol.score,
                        pob_code=encode_pob_code(exp_eval.pob_xml) if exp_eval.pob_xml else "",
                        utility_skills=[g["label"] for g in u_groups],
                        keystones=ks_names,
                    )

            assert best_cp_res is not None
            results.append(best_cp_res)
            prev_nodes = best_cp_res.main_nodes
            prev_skill_name = best_cp_res.active_gem.name
            prev_support_names = {g.name for g in best_cp_res.support_gems}

        return results
    finally:
        worker.close()


def _safe_filename(name: str) -> str:
    return "".join("-" if c in '\\/:*?"<>|' else c for c in name).strip()


def _build_guide_notes_text(
    class_name: str,
    ascendancy_name: str,
    target_skill_name: str,
    checkpoints: list[CheckpointResult],
) -> str:
    """Create clean plain-text Act 1 -> Endgame notes for PoB2 <Notes> and PoE2 .build description."""
    total_respecs = sum(r.respecced_nodes for r in checkpoints)
    lines = [
        f"PoE2 Build Engine — Optimized Leveling Guide",
        f"Build: {class_name} / {ascendancy_name} -> {target_skill_name}",
        f"Total Estimated Gold Respecs (Act 1 -> Endgame): {total_respecs} passive nodes",
        "",
    ]
    for idx, r in enumerate(checkpoints, start=1):
        cp = r.checkpoint
        s = r.evaluation.stats
        sups = ", ".join(g.name for g in r.support_gems) or "None"
        sps = ", ".join(g.name for g in r.spirit_gems) or "None"
        piv = f" [PIVOT from {r.pivoted_from}]" if r.pivoted_from else ""
        ks = f" | Keystones: {', '.join(r.keystones)}" if r.keystones else ""
        ws = f" | Weapon Sets: {len(r.weapon_set1_nodes)}/{len(r.weapon_set2_nodes)}" if r.weapon_set2_nodes else ""
        lines.append(
            f"Stage {idx} — Lv {cp.level} ({cp.label}): {r.active_gem.name}{piv} (Uncut Tier {r.active_gem.tier})"
        )
        lines.append(f"  Links: {r.active_gem.name} + {sups}")
        lines.append(f"  Spirit: {sps} | Weapon: {r.gear_plan.weapon_type} | Defense: {r.gear_plan.defense_profile}")
        lines.append(
            f"  Targets: DPS {s.effective_dps:,.0f} | Life {s.life:,.0f} / ES {s.energy_shield:,.0f} | "
            f"Res {s.fire_res:.0f}/{s.cold_res:.0f}/{s.lightning_res:.0f}% | Passives {len(r.main_nodes)} (Respec {r.respecced_nodes}){ks}{ws}"
        )
        if r.gear_plan.anoint_notable:
            lines.append(f"  Amulet Anoint: {r.gear_plan.anoint_notable}")
        if r.gear_plan.equipped_uniques:
            lines.append("  Uniques: " + ", ".join(u["name"] for u in r.gear_plan.equipped_uniques))
        lines.append("")
    return "\n".join(lines).strip()


def _annotate_poe2_build_json(
    raw_json: str,
    stage_idx: int,
    total_stages: int,
    r: CheckpointResult,
    class_name: str,
    ascendancy_name: str,
    target_skill_name: str,
    pivot_level: int | None,
    first_seen_stage: dict[str, tuple[int, str, int]],
) -> str:
    """Enrich PoB2-exported .build JSON with stage titles, per-node allocation milestones, and gem swap notes."""
    try:
        data = json.loads(raw_json)
    except Exception:
        return raw_json

    cp = r.checkpoint
    s = r.evaluation.stats
    data["name"] = _strip_poe2_braces(
        f"{ascendancy_name} {target_skill_name} - {stage_idx:02d} {cp.label} (Lv {cp.level})"
    )
    data["author"] = "PoE2 Build Engine"

    sups = ", ".join(g.name for g in r.support_gems) or "None"
    sps = ", ".join(g.name for g in r.spirit_gems) or "None"
    desc_lines = [
        f"Stage {stage_idx}/{total_stages}: {cp.label} (Level {cp.level})",
        f"Main Skill: {r.active_gem.name} (Uncut Gem Tier {r.active_gem.tier})",
        f"Supports: {sups}",
        f"Spirit Buffs: {sps}",
        f"Gear Profile: {r.gear_plan.weapon_type} / {r.gear_plan.defense_profile}",
        f"Target Stats: DPS {s.effective_dps:,.0f} | Life {s.life:,.0f} / ES {s.energy_shield:,.0f} | Res {s.fire_res:.0f}/{s.cold_res:.0f}/{s.lightning_res:.0f}%",
        f"Respecs from previous stage: {r.respecced_nodes} passive nodes",
    ]
    if r.pivoted_from:
        desc_lines.append(f"SKILL PIVOT: Swap from {r.pivoted_from} to {r.active_gem.name} here!")
    elif r.active_gem.name != target_skill_name and pivot_level:
        desc_lines.append(f"Leveling Skill: Keep using {r.active_gem.name} until pivoting to {target_skill_name} at Lv {pivot_level}.")
    if r.gear_plan.anoint_notable:
        desc_lines.append(f"Amulet Anoint: {r.gear_plan.anoint_notable}")
    if r.keystones:
        desc_lines.append(f"Keystones: {', '.join(r.keystones)}")
    data["description"] = _strip_poe2_braces("\n".join(desc_lines))

    # Stamp every passive node with the stage it was first allocated + Weapon Set role!
    for p in data.get("passives", []):
        pid = str(p.get("id", ""))
        ws = int(p.get("weapon_set", 0) or 0)
        ws_tag = " | Weapon Set 1 (Boss)" if ws == 1 else (" | Weapon Set 2 (Map Clear)" if ws == 2 else "")
        if pid not in first_seen_stage:
            first_seen_stage[pid] = (stage_idx, cp.label, cp.level)
            note = f"NEW in Stage {stage_idx} ({cp.label}, Lv {cp.level}){ws_tag}"
        else:
            s_num, s_lbl, s_lv = first_seen_stage[pid]
            if s_num == stage_idx:
                note = f"NEW in Stage {stage_idx} ({cp.label}, Lv {cp.level}){ws_tag}"
            else:
                note = f"Keep from Stage {s_num} ({s_lbl}, Lv {s_lv}){ws_tag}"
        p["additional_text"] = _strip_poe2_braces(note)

    # Stamp main active skill with exact gem unlock / pivot instructions
    skills = data.get("skills", [])
    if skills:
        main_sk = skills[0]
        base_txt = str(main_sk.get("additional_text") or f"Level {cp.gem_level}")
        if r.pivoted_from:
            sk_note = f"{base_txt} | Uncut Tier {r.active_gem.tier} — PIVOT from {r.pivoted_from} here!"
        elif r.active_gem.name != target_skill_name and pivot_level:
            sk_note = f"{base_txt} | Uncut Tier {r.active_gem.tier} — Leveling skill (pivot to {target_skill_name} at Lv {pivot_level})"
        else:
            sk_note = f"{base_txt} | Uncut Tier {r.active_gem.tier} — Main Endgame Skill"
        main_sk["additional_text"] = _strip_poe2_braces(sk_note)

    return json.dumps(data, indent=2)


def build_unified_pob_xml(
    class_name: str,
    ascendancy_name: str,
    target_skill_name: str,
    checkpoints: list[CheckpointResult],
) -> str:
    """Merge all leveling checkpoints into ONE multi-stage PoB2 XML (Trees + SkillSets + ItemSets + Notes)."""
    valid = [r for r in checkpoints if r.evaluation.pob_xml]
    if not valid:
        return ""

    base_root = ET.fromstring(valid[-1].evaluation.pob_xml or "")
    tree_el = base_root.find("Tree")
    skills_el = base_root.find("Skills")
    items_el = base_root.find("Items")

    if tree_el is not None:
        for child in list(tree_el):
            if child.tag == "Spec":
                tree_el.remove(child)

    if skills_el is not None:
        for child in list(skills_el):
            if child.tag == "SkillSet":
                skills_el.remove(child)

    if items_el is not None:
        for child in list(items_el):
            if child.tag in ("Item", "ItemSet"):
                items_el.remove(child)

    next_item_id = 1
    for idx, r in enumerate(valid, start=1):
        cp = r.checkpoint
        stage_title = f"{idx}. Lv{cp.level} {cp.label} ({r.active_gem.name})"
        doc = ET.fromstring(r.evaluation.pob_xml or "")

        # 1. Append Spec (passive tree)
        if tree_el is not None:
            src_spec = doc.find("./Tree/Spec")
            if src_spec is not None:
                src_spec.set("title", stage_title)
                tree_el.append(src_spec)

        # 2. Append SkillSet
        if skills_el is not None:
            src_ss = doc.find("./Skills/SkillSet")
            if src_ss is not None:
                src_ss.set("id", str(idx))
                src_ss.set("title", stage_title)
                skills_el.append(src_ss)

        # 3. Append Items + ItemSet with non-colliding Item IDs
        if items_el is not None:
            id_map: dict[str, str] = {}
            for src_item in doc.findall("./Items/Item"):
                old_id = src_item.attrib.get("id", "")
                new_id = str(next_item_id)
                next_item_id += 1
                id_map[old_id] = new_id
                src_item.set("id", new_id)
                items_el.append(src_item)
            src_iset = doc.find("./Items/ItemSet")
            if src_iset is not None:
                src_iset.set("id", str(idx))
                src_iset.set("title", stage_title)
                for slot_el in src_iset.findall("Slot"):
                    old_iid = slot_el.attrib.get("itemId", "0")
                    if old_iid in id_map:
                        slot_el.set("itemId", id_map[old_iid])
                items_el.append(src_iset)

    if tree_el is not None:
        tree_el.set("activeSpec", str(len(valid)))
    if skills_el is not None:
        skills_el.set("activeSkillSet", str(len(valid)))
    if items_el is not None:
        items_el.set("activeItemSet", str(len(valid)))

    # Add/replace <Notes> with full Act 1 -> Endgame guide
    notes_el = base_root.find("Notes")
    if notes_el is None:
        notes_el = ET.SubElement(base_root, "Notes")
    notes_el.text = "\n" + _build_guide_notes_text(class_name, ascendancy_name, target_skill_name, checkpoints) + "\n"

    return ET.tostring(base_root, encoding="unicode")


def save_leveling_report(
    class_name: str,
    ascendancy_name: str,
    target_skill_name: str,
    checkpoints: list[CheckpointResult],
    out_dir: Path = OUTPUT_DIR,
    tree_version: str = "0_5",
    install_to_poe2: bool = False,
    poe2_planner_dir: Path | None = None,
) -> Path:
    """Save full Act 1 -> Endgame guide, annotated PoE2 .build loadout pack, and unified multi-stage PoB2 code."""
    stamp = time.strftime("%Y%m%d_%H%M%S")
    slug = f"leveling_{ascendancy_name}_{target_skill_name}_{stamp}".replace(" ", "_").lower()
    run_dir = out_dir / slug
    run_dir.mkdir(parents=True, exist_ok=True)
    planner_out = run_dir / "poe2_build_planner"
    planner_out.mkdir(parents=True, exist_ok=True)

    ver_suffix = f" [{tree_version.replace('_', '.')}]"
    base_title = _safe_filename(f"{ascendancy_name} {target_skill_name}")
    pivot_level = next((r.checkpoint.level for r in checkpoints if r.pivoted_from), None)
    first_seen_stage: dict[str, tuple[int, str, int]] = {}
    installed_files: list[str] = []

    lines = [
        f"# PoE2 Importable Leveling Guide: {class_name} / {ascendancy_name} → {target_skill_name}",
        "",
        f"- **PoE2 In-Game BuildPlanner Pack:** `poe2_build_planner/` (copy `.build` files into `Documents\\My Games\\Path of Exile 2\\BuildPlanner\\`)",
        f"- **Unified Multi-Stage PoB2 Share Code:** `unified_leveling_guide.pob.txt` (all {len(checkpoints)} stages in one PoB2 dropdown!)",
        f"- **Total Estimated Gold Respecs:** `{sum(r.respecced_nodes for r in checkpoints)}` passive nodes",
        "",
        "| Stage | Lv | Milestone | Active Skill | Supports | Passives (Respec) | DPS | Life / ES | EHP | Res (F/C/L) |",
        "|---:|---:|---|---|---|---:|---:|---:|---:|---|",
    ]
    json_out: list[dict[str, Any]] = []

    target_install_dir = (poe2_planner_dir or default_poe2_build_planner_dir()) if install_to_poe2 else None
    if target_install_dir is not None:
        target_install_dir.mkdir(parents=True, exist_ok=True)

    for idx, r in enumerate(checkpoints, start=1):
        cp = r.checkpoint
        s = r.evaluation.stats
        cp_slug = f"lv{cp.level}_{r.active_gem.name}".replace(" ", "_").lower()
        if r.evaluation.pob_xml:
            (run_dir / f"{cp_slug}.xml").write_text(r.evaluation.pob_xml, encoding="utf-8")
        if r.pob_code:
            (run_dir / f"{cp_slug}.pob.txt").write_text(r.pob_code, encoding="utf-8")

        planner_filename = _safe_filename(f"{base_title} - {idx:02d} {cp.label} Lv{cp.level}") + ver_suffix + ".build"
        if r.evaluation.poe2_build_json:
            annotated = _annotate_poe2_build_json(
                r.evaluation.poe2_build_json,
                stage_idx=idx,
                total_stages=len(checkpoints),
                r=r,
                class_name=class_name,
                ascendancy_name=ascendancy_name,
                target_skill_name=target_skill_name,
                pivot_level=pivot_level,
                first_seen_stage=first_seen_stage,
            )
            (run_dir / f"{cp_slug}.build").write_text(annotated, encoding="utf-8")
            planner_path = planner_out / planner_filename
            planner_path.write_text(annotated, encoding="utf-8")
            if target_install_dir is not None:
                dest = target_install_dir / planner_filename
                shutil.copy2(planner_path, dest)
                installed_files.append(str(dest))

        pivot_note = f" *(pivot from {r.pivoted_from})*" if r.pivoted_from else ""
        sup_str = ", ".join(g.name for g in r.support_gems) or "—"
        lines.append(
            f"| {idx} | {cp.level} | {cp.label} | **{r.active_gem.name}**{pivot_note} | {sup_str} "
            f"| {len(r.main_nodes)} ({r.respecced_nodes}) | {s.effective_dps:,.0f} "
            f"| {s.life:,.0f} / {s.energy_shield:,.0f} | {s.total_ehp:,.0f} "
            f"| {s.fire_res:.0f}/{s.cold_res:.0f}/{s.lightning_res:.0f}% |"
        )
        json_out.append({
            "stage_index": idx,
            "level": cp.level,
            "stage": cp.label,
            "active_skill": r.active_gem.name,
            "uncut_gem_tier": r.active_gem.tier,
            "pivoted_from": r.pivoted_from,
            "supports": [g.name for g in r.support_gems],
            "spirit_gems": [g.name for g in r.spirit_gems],
            "utility_skills": list(r.utility_skills),
            "keystones": list(r.keystones),
            "weapon_type": r.gear_plan.weapon_type,
            "defense_profile": r.gear_plan.defense_profile,
            "anoint_notable": r.gear_plan.anoint_notable,
            "passives": len(r.main_nodes),
            "ascendancy_points": (
                r.evaluation.used_ascendancy
                if (r.evaluation and r.evaluation.ok and r.evaluation.used_ascendancy > 0)
                else len(r.ascendancy_nodes)
            ),
            "weapon_set1_nodes": len(r.weapon_set1_nodes),
            "weapon_set2_nodes": len(r.weapon_set2_nodes),
            "respecced_nodes": r.respecced_nodes,
            "dps": s.effective_dps,
            "life": s.life,
            "energy_shield": s.energy_shield,
            "ehp": s.total_ehp,
            "pob_code_file": f"{cp_slug}.pob.txt",
            "poe2_build_file": f"poe2_build_planner/{planner_filename}",
        })

    # Write detailed per-stage breakdown
    lines.append("")
    lines.append("## Act-by-Act Progression Notes")
    lines.append("")
    lines.append("```text")
    lines.append(_build_guide_notes_text(class_name, ascendancy_name, target_skill_name, checkpoints))
    lines.append("```")
    if installed_files:
        lines.append("")
        lines.append("## Installed to PoE2 In-Game BuildPlanner")
        for fpath in installed_files:
            lines.append(f"- `{fpath}`")

    # Build & save unified single multi-stage PoB2 XML + share code
    unified_xml = build_unified_pob_xml(class_name, ascendancy_name, target_skill_name, checkpoints)
    if unified_xml:
        (run_dir / "unified_leveling_guide.xml").write_text(unified_xml, encoding="utf-8")
        (run_dir / "unified_leveling_guide.pob.txt").write_text(encode_pob_code(unified_xml), encoding="utf-8")

    (run_dir / "leveling_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (run_dir / "leveling_summary.json").write_text(json.dumps(json_out, indent=2), encoding="utf-8")
    return run_dir
