"""Single-build PoB2 optimizer & side-by-side comparison engine (External & Generated builds).

Supports two modes on any Path of Building 2 share code or XML:
1. `keep_gear`: Preserves 100% of the build's exact items, jewels, flasks, charms, and config,
   then runs live Headless PoB2 support-gem optimization + simulated annealing passive tree
   optimization at the exact same passive point budget (stateless and cloud-API ready).
2. `full_upgrade`: Runs focused M.E.T.A. optimization for the detected Ascendancy + Main Skill
   at the chosen budget tier and playstyle (optimizing tree, supports, spirit gems & gear).
"""

from __future__ import annotations

import copy
import tempfile
import time
import xml.etree.ElementTree as ET
from functools import wraps
from types import SimpleNamespace
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Callable, Generator, Iterable

from poe2_engine.config import BUDGET_TIERS, CACHE_DIR, HONEST_BOSS_CONFIG
from poe2_engine.combat_mechanics import last_skeleton_offerings
from poe2_engine.data_extractor import ClassInfo, GameData, GemInfo, load_game_data, requires_mana_fuel_spending, support_family_keys
from poe2_engine.economy import EconomySnapshot, load_economy_snapshot
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.lifecycle_curve import _ev_with_paid_dps
from poe2_engine.mark_search import SNIPER, measure_socket_setup
from poe2_engine.milp_tree_solver import _scalarize_node_vectors, is_mechanical_qol_notable
from poe2_engine.partner_screen import payment_failure, payment_pressure, repair_finalists, repair_priority, weakest_slot
from poe2_engine.optimizer import (
    SPIRIT_SUPPORT_MAP,
    _build_spec_dict,
    _compute_main_skill_count,
    is_usable_detonator,
    _pick_spirit_gems,
    _pick_utility_skill_groups,
    _solve_exact_minion_count,
    _spirit_gem_zero_official_credit,
    infer_earned_config,
    is_lineage_allowed_for_tier,
    leaves_spirit_to_an_army,
)
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness, PoBWorker
from poe2_engine.pob_xml import encode_pob_code, load_xml_or_code
from poe2_engine.rage_pricing import ContactPrice, RageCurve, has_rage
from poe2_engine.rotation_optimizer import (
    candidate_partner_sustain_supports,
    requires_crystal_break,
    requires_wall_shatter,
    evaluate_paid_boss_cycle,
)
from poe2_engine.scoring import joint_fitness, normalize_playstyle, score_evaluation
from poe2_engine.site_exporter import _reconstruct_spec_and_gear
from poe2_engine.synergy import get_synergy_graph
from poe2_engine.trainer import (
    PROMOTION_SEED,
    STANDARD_PROMOTION_TRIALS,
    ArchiveEntry,
    _resolve_tier_with_level,
    _paid_partner,
    _partner_sample_summary,
    _partner_seeds,
    fit_off_attribute_gem_levels,
    resolve_totem_limit,
    set_main_skill_count,
    solve_companion_minion_army_count,
    sync_main_skill_stat_set,
    train_on_simulator,
)
from poe2_engine.verifier import (
    ACTIVATION_BUFF_MARKS,
    compute_freeze_duty_cycle,
    restore_earned_mark_buffs,
    suspend_mark_buffs,
)
from poe2_engine.tree_optimizer import (
    TreeSolution,
    _asc_point_cost,
    _keywords_for_skill,
    optimize_passive_tree,
    repair_attribute_choices,
    score_node_relevance,
)
from poe2_engine.uniques import format_unique_for_pob, rank_candidate_uniques
from poe2_engine.uniques import rebalance_spec_for_uniques


_WEAPON_SET_SUFFIX = {1: "", 2: " Swap", 3: " Set 3"}


def _main_weapon_set(items: ET.Element | None, group: ET.Element | None) -> int:
    """Follow PoB's GetSocketGroupWeaponSet, including source-locked attacks."""
    active = 1
    if items is not None:
        sets = items.findall("ItemSet")
        selected = next((s for s in sets if s.get("id") == items.get("activeItemSet", "1")),
                        sets[0] if sets else items)
        raw = selected.get("weaponSet")
        if raw in ("1", "2", "3"):
            active = int(raw)
        elif selected.get("useSecondWeaponSet", "").lower() == "true":
            active = 2
    if group is None:
        return active
    source = group.get("source", "")
    if source == "Default Attack" or source.startswith("Item:"):
        for idx, suffix in _WEAPON_SET_SUFFIX.items():
            if group.get("slot") in ("Weapon 1" + suffix, "Weapon 2" + suffix):
                return idx
    allowed = [i for i in _WEAPON_SET_SUFFIX if group.get(f"set{i}", "true").lower() != "false"]
    return active if not allowed or active in allowed else allowed[0]


def _parse_xml_tree_and_skills(xml_text: str, gd: GameData) -> dict[str, Any]:
    """Extract passive nodes, main socket group, supports, and metadata from PoB2 XML."""
    root = ET.fromstring(xml_text)
    build_el = root.find("Build")
    main_group_idx = 1
    if build_el is not None:
        try:
            main_group_idx = max(1, int(build_el.attrib.get("mainSocketGroup", "1")))
        except ValueError:
            main_group_idx = 1

    # Active Spec
    tree_el = root.find("Tree")
    active_spec_idx = 1
    specs: list[ET.Element] = []
    if tree_el is not None:
        try:
            active_spec_idx = max(1, int(tree_el.attrib.get("activeSpec", "1")))
        except ValueError:
            active_spec_idx = 1
        specs = tree_el.findall("Spec")
    spec_el = specs[active_spec_idx - 1] if 1 <= active_spec_idx <= len(specs) else (specs[0] if specs else None)

    all_nodes: list[int] = []
    ws1_nodes: set[int] = set()
    ws2_nodes: set[int] = set()
    ws3_nodes: set[int] = set()
    attribute_choices: dict[str, int] = {}
    jewel_socket_nodes: list[int] = []
    if spec_el is not None:
        raw_nodes = (spec_el.attrib.get("nodes") or "").strip()
        if raw_nodes:
            for tok in raw_nodes.split(","):
                tok = tok.strip()
                if tok.isdigit():
                    all_nodes.append(int(tok))
        for ws_tag, ws_target in (("WeaponSet1", ws1_nodes), ("WeaponSet2", ws2_nodes), ("WeaponSet3", ws3_nodes)):
            ws_el = spec_el.find(ws_tag)
            if ws_el is not None:
                for tok in (ws_el.attrib.get("nodes") or "").split(","):
                    tok = tok.strip()
                    if tok.isdigit():
                        ws_target.add(int(tok))
        ov_el = spec_el.find("Overrides")
        if ov_el is not None:
            attr_ov = ov_el.find("AttributeOverride")
            if attr_ov is not None:
                for attr_key, attr_idx in (("strNodes", 1), ("dexNodes", 2), ("intNodes", 3)):
                    raw_attr = (attr_ov.attrib.get(attr_key) or "").strip()
                    for tok in raw_attr.split(","):
                        tok = tok.strip()
                        if tok.isdigit():
                            attribute_choices[tok] = attr_idx
            for var_ov in ov_el.findall("VariantOverride"):
                nid_s = str(var_ov.attrib.get("nodeId", "") or "").strip()
                eff_s = str(var_ov.attrib.get("effectId", "") or "").strip()
                if nid_s.isdigit() and eff_s.isdigit():
                    nid_i, eff_i = int(nid_s), int(eff_s)
                    nd_v = gd.nodes.get(nid_i) or {}
                    v_opts = nd_v.get("variantOptions") or []
                    matched_idx = next(
                        (int(o.get("index", idx_v + 1)) for idx_v, o in enumerate(v_opts) if int(o.get("effectId", -1)) == eff_i),
                        eff_i,
                    )
                    attribute_choices[nid_s] = matched_idx
        sock_el = spec_el.find("Sockets")
        if sock_el is not None:
            for sk in sock_el.findall("Socket"):
                snid = str(sk.attrib.get("nodeId", "") or "").strip()
                siid = str(sk.attrib.get("itemId", "") or "").strip()
                if snid.isdigit() and siid and siid != "0":
                    jewel_socket_nodes.append(int(snid))

    # Skills (parsed before active_main_nodes so we detect if main skill uses Weapon Set 2!)
    skills_el = root.find("Skills")
    skill_groups: list[ET.Element] = []
    if skills_el is not None:
        active_set_id = skills_el.attrib.get("activeSkillSet", "1")
        skill_sets = skills_el.findall("SkillSet")
        chosen_set = None
        if skill_sets:
            chosen_set = next((ss for ss in skill_sets if ss.attrib.get("id") == active_set_id), skill_sets[0])
            skill_groups = chosen_set.findall("Skill")
        else:
            skill_groups = skills_el.findall("Skill")

    main_group = skill_groups[main_group_idx - 1] if 1 <= main_group_idx <= len(skill_groups) else None
    active_weapon_set = _main_weapon_set(root.find("Items"), main_group)
    ws_sets_by_idx = {1: ws1_nodes, 2: ws2_nodes, 3: ws3_nodes}
    inactive_ws_nodes: set[int] = set()
    inactive_ws_map: dict[int, int] = {}
    for ws_i, ws_set in ws_sets_by_idx.items():
        if ws_i != active_weapon_set:
            inactive_ws_nodes.update(ws_set)
            for nid in ws_set:
                inactive_ws_map[nid] = ws_i

    class_start_ids = {c.start_node_id for c in gd.classes.values()}
    main_nodes: list[int] = []
    active_main_nodes: list[int] = []
    quest_reward_nodes: list[int] = []
    unknown_nodes: list[int] = []
    asc_nodes: list[int] = []
    spent_asc_points = 0
    notables: list[str] = []
    keystones: list[str] = []
    keystone_node_ids: list[int] = []
    quest_reward_ids = getattr(gd, "quest_reward_node_ids", frozenset())
    for nid in all_nodes:
        if nid in quest_reward_ids:
            # PoE2 1.0+ detached Campaign Quest Reward nodes (e.g. Gemrot Skull +30 Spirit,
            # Head of the Winter Wolf +10% Cold Res, Venom Draught, Tattoos): intentionally omitted
            # from gd.nodes planning graph; cost 0 passive points and must never be treated as
            # outdated pre-1.0 unknown_nodes or spent main passives!
            quest_reward_nodes.append(nid)
            continue
        nd = gd.nodes.get(nid)
        if not nd:
            # Skip removed/outdated passive node IDs from pre-1.0 trees (e.g. PoE2 0.5 node 13823)
            # so they never enter tree optimization or trigger KeyError in _prune_leaves!
            if nid not in class_start_ids and nid not in inactive_ws_nodes:
                unknown_nodes.append(nid)
            continue
        if nd.get("ascendancyName"):
            if nid not in inactive_ws_nodes:
                asc_nodes.append(nid)
                if not nd.get("isAscendancyStart") and not nd.get("isFreeAllocate"):
                    spent_asc_points += 1
        elif nd.get("isQuestReward") or (nd.get("isFreeAllocate") and not (nd.get("linked") or ())):
            # PoE2 1.0+ detached Campaign Quest Reward nodes (e.g. Gemrot Skull +30 Spirit,
            # Head of the Winter Wolf +10% Cold Res, Venom Draught, Tattoos): cost 0 passive points
            # and must stay preserved without inflating main passive counts or entering graph search.
            quest_reward_nodes.append(nid)
            continue
        else:
            main_nodes.append(nid)
            # Exclude 0-cost class start root and inactive Weapon Set branches from spent passive count
            if nid not in class_start_ids and not nd.get("classStartIndex") and nid not in inactive_ws_nodes:
                active_main_nodes.append(nid)
        name = str(nd.get("name", "") or "").strip()
        if name and nid not in inactive_ws_nodes:
            if nd.get("isKeystone"):
                keystones.append(name)
                keystone_node_ids.append(nid)
            elif nd.get("isNotable"):
                notables.append(name)

    enabled_skill_count = 0
    for grp in skill_groups:
        if str(grp.attrib.get("enabled", "true")).lower() == "false":
            continue
        if any(
            str(g.attrib.get("enabled", "true")).lower() != "false" and str(g.attrib.get("nameSpec", "") or "").strip()
            for g in grp.findall("Gem")
        ):
            enabled_skill_count += 1

    # Count equipped combat gear slots in active ItemSet
    equipped_item_count = 0
    items_el = root.find("Items")
    if items_el is not None:
        active_iset = items_el.attrib.get("activeItemSet", "1")
        item_sets = items_el.findall("ItemSet")
        chosen_iset = next((s for s in item_sets if s.attrib.get("id") == active_iset), item_sets[0] if item_sets else None)
        slot_els = chosen_iset.findall("Slot") if chosen_iset is not None else items_el.findall("Slot")
        combat_slots = {
            "Weapon 1", "Weapon 2", "Weapon 1 Swap", "Weapon 2 Swap",
            "Weapon 1 Set 3", "Weapon 2 Set 3",
            "Helmet", "Body Armour", "Gloves", "Boots", "Amulet", "Ring 1", "Ring 2", "Belt",
        }
        for sl in slot_els:
            sname = str(sl.attrib.get("name", "") or "")
            iid = str(sl.attrib.get("itemId", "") or "").strip()
            if sname in combat_slots and iid and iid != "0":
                equipped_item_count += 1

    spec_title = str(spec_el.attrib.get("title", "") or "").strip() if spec_el is not None else ""

    return {
        "root": root,
        "main_group_idx": main_group_idx,
        "spec_el": spec_el,
        "spec_title": spec_title,
        "all_nodes": all_nodes,
        "main_nodes": main_nodes,
        "active_main_nodes": active_main_nodes,
        "quest_reward_nodes": quest_reward_nodes,
        "unknown_nodes": unknown_nodes,
        "ws1_nodes": sorted(ws1_nodes),
        "ws2_nodes": sorted(ws2_nodes),
        "ws3_nodes": sorted(ws3_nodes),
        "inactive_ws_nodes": sorted(inactive_ws_nodes),
        "inactive_ws_map": dict(inactive_ws_map),
        "active_weapon_set": active_weapon_set,
        "jewel_socket_nodes": sorted(set(jewel_socket_nodes)),
        "keystone_node_ids": sorted(set(keystone_node_ids)),
        "asc_nodes": asc_nodes,
        "spent_asc_points": spent_asc_points,
        "attribute_choices": attribute_choices,
        "notables": sorted(set(notables)),
        "keystones": sorted(set(keystones)),
        "skill_groups": skill_groups,
        "enabled_skill_count": enabled_skill_count,
        "equipped_item_count": equipped_item_count,
    }


def _suggest_skill_from_title(title: str, gd: GameData) -> str:
    """Best-effort guess of a PoE2 active skill gem from a PoB2 spec title (e.g. 'Moba Permafrost 85')."""
    import re as _re

    t_low = (title or "").strip().lower()
    if not t_low:
        return ""
    # 1. Exact full gem name substring (longest wins)
    full_hits = [g.name for g in gd.active_gems if g.name.lower() in t_low]
    if full_hits:
        return max(full_hits, key=len)
    # 2. Distinctive word match (>= 5 chars, ignoring generic guide words)
    stop = {"moba", "mobalytics", "pohx", "build", "level", "leveling", "early", "endgame", "starter", "respec", "final", "guide", "setup", "shatter"}
    tokens = [w for w in _re.findall(r"[a-z]{5,}", t_low) if w not in stop]
    best_name = ""
    best_score = 0
    for g in gd.active_gems:
        g_low = g.name.lower()
        sc = sum(len(tok) for tok in tokens if tok in g_low)
        if sc > best_score:
            best_score = sc
            best_name = g.name
    return best_name


def _find_main_skill_group(
    skill_groups: list[ET.Element],
    main_group_idx: int,
    main_skill_name: str,
    gd: GameData,
) -> tuple[int, ET.Element | None, ET.Element | None, list[ET.Element]]:
    """Locate the main Skill element, active Gem element, and support Gem elements."""
    target_low = main_skill_name.strip().lower()
    ordered_indices: list[int] = []
    if 1 <= main_group_idx <= len(skill_groups):
        ordered_indices.append(main_group_idx - 1)
    for i in range(len(skill_groups)):
        if i not in ordered_indices:
            ordered_indices.append(i)

    for idx in ordered_indices:
        grp = skill_groups[idx]
        if str(grp.attrib.get("enabled", "true")).lower() == "false":
            continue
        gems = [g for g in grp.findall("Gem") if str(g.attrib.get("enabled", "true")).lower() != "false"]
        if not gems:
            continue
        active_el = None
        for g in gems:
            ns = str(g.attrib.get("nameSpec", "") or "").strip()
            if ns.lower() == target_low:
                active_el = g
                break
        if active_el is None and idx == main_group_idx - 1:
            for g in gems:
                ns = str(g.attrib.get("nameSpec", "") or "").strip()
                gi = gd.gems_by_name.get(ns)
                if gi and not gi.is_support:
                    active_el = g
                    break
        if active_el is not None:
            supports: list[ET.Element] = []
            for g in gems:
                if g is active_el:
                    continue
                ns = str(g.attrib.get("nameSpec", "") or "").strip()
                gi = gd.support_gems_by_name.get(ns) or gd.gems_by_name.get(ns)
                if gi is None or gi.is_support:
                    supports.append(g)
            return idx, grp, active_el, supports
    return -1, None, None, []


def _extract_inspection_lists(insp_raw: dict[str, Any], gd: GameData) -> dict[str, list[str]]:
    insp = insp_raw.get("inspection") or {}
    uniques: list[str] = []
    weapon_base = ""
    for sl in insp.get("equippedSlots") or []:
        slot_name = str(sl.get("slot", ""))
        rarity = str(sl.get("rarity", "")).upper()
        name = str(sl.get("name", "") or "").strip()
        base = str(sl.get("baseName", "") or sl.get("type", "") or "").strip()
        if rarity == "UNIQUE" and name:
            uniques.append(name)
        if slot_name == "Weapon 1" and not weapon_base:
            weapon_base = base or name

    spirit_gems: list[str] = []
    main_name_low = str(insp_raw.get("mainSkillName", "") or "").strip().lower()
    for grp in insp.get("socketGroups") or []:
        if grp.get("enabled") is False:
            continue
        for g in grp.get("gems") or []:
            gname = str(g.get("name", "") or "").strip()
            if not gname or gname.lower() == main_name_low:
                continue
            gi = gd.gems_by_name.get(gname)
            if (gi and not gi.is_support and gi.spirit_cost > 0) or gname.lower() == "blasphemy":
                spirit_gems.append(gname)

    return {
        "uniques": sorted(set(uniques)),
        "spirit_gems": sorted(set(spirit_gems)),
        "weapon_base": [weapon_base] if weapon_base else [],
    }


def _infer_defense_profile(ev: EvaluationResult, keystones: list[str]) -> str:
    ks_low = {k.lower() for k in keystones}
    st = ev.stats
    if "chaos inoculation" in ks_low or st.life <= 10:
        return "ci_evasion_es" if st.evade_chance >= 25 else "ci_es"
    if st.energy_shield >= max(500.0, st.life * 0.7):
        return "evasion_es" if st.evade_chance >= 25 else "es_hybrid"
    if st.evade_chance >= 30:
        return "life_evasion"
    return "life_armour"


def _infer_weapon_type(insp_raw: dict[str, Any], main_gem: GemInfo | None, active_weapon_set: int = 1) -> str:
    insp = insp_raw.get("inspection") or {}
    preferred_slot = "Weapon 1" + _WEAPON_SET_SUFFIX.get(active_weapon_set, "")
    for target_slot in (preferred_slot, "Weapon 1", "Weapon 1 Swap", "Weapon 1 Set 3"):
        for sl in insp.get("equippedSlots") or []:
            if str(sl.get("slot", "")) == target_slot:
                wtype = str(sl.get("type", "") or sl.get("baseName", "") or "").strip()
                if wtype:
                    return wtype
    if main_gem and getattr(main_gem, "weapon_types", None):
        return str(main_gem.weapon_types[0])
    return "Any"


def _fight_share(ev: EvaluationResult) -> float:
    """Share of the time that the fights still have to charge. A replayed payment holds it already."""
    if getattr(ev, "_has_payment", False):
        return 1.0
    return min(1.0, float(getattr(ev, "_paid_duty_mult", 1.0) or 1.0))


def _before_duty(ev: EvaluationResult) -> EvaluationResult:
    """The damage before the duty cycle, as in training. The fights multiply by the share themselves, only once."""
    share = _fight_share(ev)
    if share >= 1.0:
        return ev
    raw = copy.copy(ev)
    raw.stats = replace(ev.stats, effective_dps=ev.stats.effective_dps / share)
    return raw


def _serialize_build_snapshot(
    *,
    label: str,
    xml_text: str,
    ev: EvaluationResult,
    sim_dict: dict[str, Any],
    score_overall: float,
    parsed: dict[str, Any],
    insp_lists: dict[str, list[str]],
    supports: list[str],
    has_build_json: bool = False,
) -> dict[str, Any]:
    st = ev.stats
    boss = sim_dict.get("pinnacle_boss") or {}
    wmap = sim_dict.get("t15_map") or sim_dict.get("waystone_t15") or {}
    warnings: list[str] = []
    missing_attrs: list[str] = []
    if st.req_str > st.str_val + 0.5:
        missing_attrs.append(f"STR {int(round(st.str_val))}/{int(round(st.req_str))}")
    if st.req_dex > st.dex_val + 0.5:
        missing_attrs.append(f"DEX {int(round(st.dex_val))}/{int(round(st.req_dex))}")
    if st.req_int > st.int_val + 0.5:
        missing_attrs.append(f"INT {int(round(st.int_val))}/{int(round(st.req_int))}")
    if missing_attrs:
        warnings.append("Unmet " + ", ".join(missing_attrs))
    if st.spirit_unreserved < -0.5:
        warnings.append(f"Spirit overflow ({int(round(st.spirit_unreserved))})")
    if min(st.fire_res, st.cold_res, st.lightning_res) < 70:
        warnings.append("Uncapped ele resists")
    return {
        "label": label,
        "class_name": ev.class_name,
        "ascendancy_name": ev.ascendancy_name,
        "main_skill": ev.main_skill_name,
        "level": ev.character_level,
        "pob_code": encode_pob_code(xml_text),
        "has_build_json": has_build_json,
        # The Engine Score of the build list: the calculation and the fights together, never one part alone.
        "score": round(joint_fitness(float(score_overall), float(sim_dict["combined_sim_score"])), 1),
        "calculation_score": round(float(score_overall), 1),
        "warnings": warnings,
        "passives_used": len(parsed["active_main_nodes"]),
        "asc_nodes_used": int(parsed.get("spent_asc_points", len(parsed["asc_nodes"]))),
        "ws2_nodes_used": len(parsed.get("ws2_nodes") or ()),
        "stats": {
            "dps": round(st.effective_dps, 0),
            "ehp": round(st.total_ehp, 0),
            "life": round(st.life, 0),
            "es": round(st.energy_shield, 0),
            "phys_max_hit": round(st.phys_max_hit, 0),
            "ele_max_hit": round(st.min_ele_max_hit, 0),
            "chaos_max_hit": round(st.chaos_max_hit, 0),
            "evade": round(st.evade_chance, 1),
            "deflect": round(st.deflect_chance, 1),
            "block": round(st.block_chance, 1),
            "fire_res": round(st.fire_res, 0),
            "cold_res": round(st.cold_res, 0),
            "lightning_res": round(st.lightning_res, 0),
            "chaos_res": round(st.chaos_res, 0),
            "spirit": round(st.spirit, 0),
            "mana_cost": round(st.mana_cost, 1),
            "boss_kill_pct": round(float(boss.get("kill_rate", 0.0)) * 100.0, 0),
            "boss_first_attempt_pct": round(float(boss.get("first_attempt_rate", boss.get("kill_rate", 0.0))) * 100.0, 0),
            "boss_deathless_pct": round(float(boss.get("deathless_rate", boss.get("kill_rate", 0.0))) * 100.0, 0),
            "boss_ttk": round(float(boss.get("kill_ttk_s", boss.get("avg_ttk_s", boss.get("avg_ttk", 0.0)))), 1),
            "maps_per_hour": round(float(wmap.get("maps_per_hour", 0.0)), 1),
            "map_deathless_pct": round(float(wmap.get("deathless_rate", wmap.get("survival_rate", 0.0))) * 100.0, 1),
            "hc_stress_passed": bool((sim_dict.get("hc_stress") or {}).get("passed", False)),
            "hc_stress_margin": round(float((sim_dict.get("hc_stress") or {}).get("margin_score", 0.0)), 1),
        },
        "supports": list(supports),
        "spirit_gems": list(insp_lists["spirit_gems"]),
        "uniques": list(insp_lists["uniques"]),
        "keystones": list(parsed["keystones"]),
        "notables": list(parsed["notables"]),
    }


def _compute_deltas(orig_snap: dict[str, Any], opt_snap: dict[str, Any]) -> dict[str, dict[str, float]]:
    os_ = orig_snap["stats"]
    ns_ = opt_snap["stats"]
    out: dict[str, dict[str, float]] = {}
    keys = [
        "dps", "ehp", "life", "es", "phys_max_hit", "ele_max_hit",
        "boss_kill_pct", "boss_first_attempt_pct", "boss_ttk", "maps_per_hour", "map_deathless_pct",
    ]
    for k in keys:
        a = float(os_.get(k, 0.0) or 0.0)
        b = float(ns_.get(k, 0.0) or 0.0)
        diff = b - a
        pct = (diff / a * 100.0) if abs(a) > 1e-6 else (100.0 if b > 0 else 0.0)
        out[k] = {"before": round(a, 1), "after": round(b, 1), "diff": round(diff, 1), "pct": round(pct, 1)}
    sa = float(orig_snap.get("score", 0.0) or 0.0)
    sb = float(opt_snap.get("score", 0.0) or 0.0)
    out["score"] = {
        "before": round(sa, 1),
        "after": round(sb, 1),
        "diff": round(sb - sa, 1),
        "pct": round(((sb - sa) / abs(sa) * 100.0) if abs(sa) > 1e-6 else 0.0, 1),
    }
    return out


def _xml_skills_to_payload(skill_groups: list[ET.Element], gd=None) -> list[dict[str, Any]]:
    """Convert XML `<Skill>` elements to the compact dict list accepted by `ENGINE_EVAL_SKILLS_FAST`."""
    out: list[dict[str, Any]] = []
    for grp in skill_groups:
        gems: list[dict[str, Any]] = []
        for g in grp.findall("Gem"):
            gname = str(g.attrib.get("nameSpec", "") or "").strip()
            gid = str(g.attrib.get("gemId", "") or "").strip()
            if not gname and not gid:
                continue
            try:
                lvl = int(g.attrib.get("level", "20"))
            except ValueError:
                lvl = 20
            try:
                qual = int(g.attrib.get("quality", "20"))
            except ValueError:
                qual = 20
            try:
                cnt = int(g.attrib.get("count", "1"))
            except ValueError:
                cnt = 1
            g_dict: dict[str, Any] = {
                "name": gname,
                "id": gid or None,
                "skillId": str(g.attrib.get("skillId", "") or "").strip() or None,
                "level": lvl,
                "quality": qual,
                "enabled": str(g.attrib.get("enabled", "true")).lower() != "false",
                "enableGlobal1": str(g.attrib.get("enableGlobal1", "true")).lower() != "false",
                "enableGlobal2": str(g.attrib.get("enableGlobal2", "true")).lower() != "false",
                "count": max(1, cnt),
            }
            # Dynamic display names can describe a captured monster rather than its gem.
            minion = g.get("skillMinion", "").strip()
            if minion:
                if gd is not None and gid:
                    canonical = gd.gems_by_id.get(gid)
                    if canonical is not None:
                        g_dict["name"] = canonical.name
                g_dict["skillMinion"] = minion
                action = g.get("skillMinionSkill", "")
                if action.isdigit() and int(action) > 0:
                    g_dict["skillMinionSkill"] = int(action)
                    for lookup in g.findall("MinionSkillIndexLookup"):
                        if lookup.get("grantedEffect") != g_dict["skillId"]:
                            continue
                        for mapping in lookup.findall("MinionSkillIndexMap"):
                            index = mapping.get("statSetIndex", "")
                            if mapping.get("skillIndex") == action and index.isdigit() and int(index) > 0:
                                g_dict["skillMinionSkillStatSet"] = int(index)
            if str(g.attrib.get("corrupted", "false")).lower() == "true":
                g_dict["corrupted"] = True
            cl_raw = str(g.attrib.get("corruptLevel", "") or "").strip()
            if cl_raw.lstrip("-").isdigit():
                g_dict["corruptLevel"] = int(cl_raw)
            ss_raw = g.attrib.get("statSetIndex") or g.attrib.get("statSet")
            if not ss_raw or not str(ss_raw).strip().isdigit():
                for tag_nm in ("StatSetIndex", "StatSetCalcsIndex", "StatSet"):
                    ss_el = g.find(tag_nm)
                    if ss_el is not None and str(ss_el.attrib.get("index", "")).strip().isdigit():
                        ss_raw = ss_el.attrib.get("index")
                        break
            if ss_raw and str(ss_raw).strip().isdigit():
                g_dict["statSet"] = int(str(ss_raw).strip())
            gems.append(g_dict)
        grp_dict: dict[str, Any] = {
            "label": str(grp.attrib.get("label", "") or ""),
            "slot": str(grp.attrib.get("slot", "") or "") or None,
            "enabled": str(grp.attrib.get("enabled", "true")).lower() != "false",
            "set1": str(grp.attrib.get("set1", "true")).lower() != "false",
            "set2": str(grp.attrib.get("set2", "true")).lower() != "false",
            "set3": str(grp.attrib.get("set3", "true")).lower() != "false",
            "includeInFullDPS": str(grp.attrib.get("includeInFullDPS", "false")).lower() == "true",
            "gems": gems,
        }
        mas_raw = str(grp.attrib.get("mainActiveSkill", "") or "").strip()
        if mas_raw.isdigit():
            grp_dict["mainActiveSkill"] = int(mas_raw)
        sp_raw = grp.attrib.get("mainActiveSkillPart") or grp.attrib.get("skillPart")
        if sp_raw and str(sp_raw).strip().isdigit():
            grp_dict["skillPart"] = int(str(sp_raw).strip())
        out.append(grp_dict)
    return out


_GEAR_UPGRADE_SLOTS: tuple[str, ...] = (
    "Weapon 1", "Weapon 2", "Body Armour", "Helmet", "Gloves", "Boots", "Belt", "Amulet", "Ring 1", "Ring 2",
)


def _parse_raw_item_header(raw_text: str) -> tuple[str, str, str]:
    """Return `(rarity, name, base)` from a PoB2 raw item text block."""
    lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
    rarity = "RARE"
    idx = 0
    if lines and lines[0].upper().startswith("RARITY:"):
        rarity = lines[0].split(":", 1)[1].strip().upper() or "RARE"
        idx = 1
    name = lines[idx] if idx < len(lines) else ""
    base = lines[idx + 1] if (rarity in ("RARE", "UNIQUE", "RELIC") and idx + 1 < len(lines)) else name
    if base.startswith(("Unique ID:", "Item Level:", "Quality:", "Sockets:", "LevelReq:", "Implicits:", "Variant:")):
        base = name
    return rarity, name, base


def _extract_equipped_items_summary(xml_text: str) -> dict[str, dict[str, str]]:
    """Return equipped item info keyed by slot name for the active `<ItemSet>`."""
    out: dict[str, dict[str, str]] = {}
    try:
        root = ET.fromstring(xml_text)
        items_el = root.find("Items")
        if items_el is None:
            return out
        active_set_id = items_el.attrib.get("activeItemSet", "1")
        item_sets = items_el.findall("ItemSet")
        chosen_set = next((s for s in item_sets if s.attrib.get("id") == active_set_id), item_sets[0] if item_sets else None)
        slot_els = chosen_set.findall("Slot") if chosen_set is not None else items_el.findall("Slot")
        items_by_id = {str(el.attrib.get("id", "")): (el.text or "") for el in items_el.findall("Item")}
        for sl in slot_els:
            sname = str(sl.attrib.get("name", "") or "").strip()
            iid = str(sl.attrib.get("itemId", "") or "").strip()
            if not sname or not iid or iid == "0" or sname not in _GEAR_UPGRADE_SLOTS:
                continue
            raw = items_by_id.get(iid, "")
            if not raw.strip():
                continue
            rarity, name, base = _parse_raw_item_header(raw)
            label = name if rarity in ("UNIQUE", "RELIC") else (f"{name} ({base})" if (name and base and name != base) else (base or name))
            out[sname] = {
                "item_id": iid,
                "rarity": rarity,
                "name": name,
                "base": base,
                "label": label,
                "raw": raw,
            }
    except Exception:
        pass
    return out


def _replace_xml_slot_item(xml_text: str, slot_name: str, new_raw_text: str) -> str:
    """Insert a new `<Item>` into `<Items>` and assign it to `slot_name` in the active `<ItemSet>`."""
    if not slot_name or not (new_raw_text or "").strip():
        return xml_text
    try:
        prev_anoint = ""
        if slot_name == "Amulet":
            _, prev_anoint = _extract_amulet_anoint(xml_text)
        root = ET.fromstring(xml_text)
        items_el = root.find("Items")
        if items_el is None:
            items_el = ET.SubElement(root, "Items", {"activeItemSet": "1"})
        max_id = 0
        for el in items_el.findall("Item"):
            try:
                max_id = max(max_id, int(el.attrib.get("id", "0") or 0))
            except Exception:
                pass
        new_id = str(max_id + 1)
        new_item_el = ET.SubElement(items_el, "Item", {"id": new_id})
        new_item_el.text = "\n" + new_raw_text.strip() + "\n"

        active_set_id = items_el.attrib.get("activeItemSet", "1")
        item_sets = items_el.findall("ItemSet")
        chosen_set = next((s for s in item_sets if s.attrib.get("id") == active_set_id), item_sets[0] if item_sets else None)
        target_parent = chosen_set if chosen_set is not None else items_el
        slot_el = next((sl for sl in target_parent.findall("Slot") if sl.attrib.get("name") == slot_name), None)
        if slot_el is None:
            slot_el = ET.SubElement(target_parent, "Slot", {"name": slot_name, "itemId": new_id})
        else:
            slot_el.attrib["itemId"] = new_id
        updated_xml = ET.tostring(root, encoding="unicode")
        # Preserve existing Amulet anoint on slot swaps if the replacement doesn't already allocate a notable
        if slot_name == "Amulet" and prev_anoint and "allocates " not in new_raw_text.lower():
            updated_xml = _replace_amulet_anoint_in_xml(updated_xml, new_id, prev_anoint)
        return updated_xml
    except Exception:
        return xml_text


def _extract_amulet_anoint(xml_text: str) -> tuple[str | None, str]:
    """Return `(amulet_item_id, current_anoint_notable)` for the active ItemSet's equipped Amulet."""
    import re as _re

    root = ET.fromstring(xml_text)
    items_el = root.find("Items")
    if items_el is None:
        return None, ""
    active_set_id = items_el.attrib.get("activeItemSet", "1")
    item_sets = items_el.findall("ItemSet")
    chosen_set = next((s for s in item_sets if s.attrib.get("id") == active_set_id), item_sets[0] if item_sets else None)
    slot_els = chosen_set.findall("Slot") if chosen_set is not None else items_el.findall("Slot")
    amulet_id = None
    for sl in slot_els:
        if sl.attrib.get("name") == "Amulet":
            iid = str(sl.attrib.get("itemId", "") or "").strip()
            if iid and iid != "0":
                amulet_id = iid
            break
    if not amulet_id:
        return None, ""
    for item_el in items_el.findall("Item"):
        if item_el.attrib.get("id") == amulet_id:
            txt = item_el.text or ""
            m = _re.search(r"(?im)^\s*(?:\{[^}]*\})*\s*Allocates\s+([^\r\n]+?)\s*$", txt)
            return amulet_id, (m.group(1).strip() if m else "")
    return amulet_id, ""


def _is_amulet_corrupted(xml_text: str, amulet_id: str | None) -> bool:
    """Return True if the equipped Amulet item is Corrupted (cannot be re-anointed in PoE2)."""
    if not amulet_id:
        return False
    try:
        root = ET.fromstring(xml_text)
        items_el = root.find("Items")
        if items_el is None:
            return False
        for item_el in items_el.findall("Item"):
            if item_el.attrib.get("id") == amulet_id:
                txt = item_el.text or ""
                return any(ln.strip().lower() == "corrupted" for ln in txt.splitlines())
    except Exception:
        return False
    return False


_UTILITY_OR_PRIMER_ONLY_SKILLS: frozenset[str] = frozenset({
    "punch", "default attack",
    "orb of storms", "flame wall", "frost bomb", "solar orb", "frost wall", "contagion",
    "sigil of power", "mana tempest", "tempest bell", "lightning rod", "vine arrow",
    "blink", "convalescence", "wind dancer", "ghost dance", "grim feast", "archmage",
    "blasphemy", "pain offering", "bone offering", "siphon elements", "lingering illusion",
    "flammability", "conductivity", "elemental weakness", "despair", "enfeeble",
    "temporal chains", "vulnerability", "hypothermia", "sniper's mark", "voltaic mark",
    "freezing mark", "hand of chayula", "infernal cry", "seismic cry", "enduring cry",
    "fortifying cry", "herald of ice", "herald of thunder", "herald of ash",
    "herald of blood", "herald of plague", "mana remnants", "arctic armour",
    "elemental conflux", "withering presence", "raging spirits", "skeletal cleric",
    "escape shot", "disengage",
})


def _set_xml_main_socket_group(xml_text: str, new_group_idx: int) -> str:
    """Return a copy of `xml_text` with `<Build mainSocketGroup='...'>` updated."""
    try:
        root = ET.fromstring(xml_text)
        build_el = root.find("Build")
        if build_el is not None:
            build_el.attrib["mainSocketGroup"] = str(max(1, int(new_group_idx)))
            return ET.tostring(root, encoding="unicode")
    except Exception:
        pass
    return xml_text


def _switch_xml_to_target_skill(
    xml_text: str,
    target_skill_name: str,
    gd: GameData,
) -> tuple[str, str, int]:
    """Switch `<Build mainSocketGroup>` to the socket group containing `target_skill_name` (if present).

    Returns `(updated_xml, matched_gem_name, group_idx_1based)`. If not found, returns `(xml_text, '', 0)`.
    """
    target_low = (target_skill_name or "").strip().lower()
    if not target_low:
        return xml_text, "", 0
    try:
        parsed = _parse_xml_tree_and_skills(xml_text, gd)
        groups: list[ET.Element] = parsed["skill_groups"]
        best_match: tuple[int, int, str, ET.Element, ET.Element] | None = None
        for idx, grp in enumerate(groups):
            grp_enabled = str(grp.attrib.get("enabled", "true")).lower() != "false"
            for g_el in grp.findall("Gem"):
                ns = str(g_el.attrib.get("nameSpec", "") or "").strip()
                if not ns:
                    continue
                gi = gd.gems_by_name.get(ns) or gd.support_gems_by_name.get(ns)
                if gi is not None and gi.is_support:
                    continue
                ns_low = ns.lower()
                if ns_low == target_low:
                    prio = 0 if grp_enabled else 1
                elif ns_low.startswith(target_low) or target_low in ns_low:
                    prio = 2 if grp_enabled else 3
                else:
                    continue
                if best_match is None or prio < best_match[0]:
                    best_match = (prio, idx + 1, ns, grp, g_el)
        if best_match is None:
            return xml_text, "", 0
        _, grp_idx, matched_name, grp_el, gem_el = best_match
        grp_el.attrib["enabled"] = "true"
        grp_el.attrib["includeInFullDPS"] = "true"
        gem_el.attrib["enabled"] = "true"
        for other_grp in groups:
            if other_grp is not grp_el and str(other_grp.attrib.get("includeInFullDPS", "")).lower() == "true":
                other_grp.attrib["includeInFullDPS"] = "false"
        root = parsed["root"]
        build_el = root.find("Build")
        if build_el is not None:
            build_el.attrib["mainSocketGroup"] = str(grp_idx)
        return ET.tostring(root, encoding="unicode"), matched_name, grp_idx
    except Exception:
        return xml_text, "", 0


def _extract_non_spirit_active_skills(xml_text: str, main_skill_name: str, gd: GameData) -> list[str]:
    """Return sorted non-support, non-Spirit active skill names (excluding the locked Main Skill & item-granted skills)."""
    out: set[str] = set()
    main_low = (main_skill_name or "").strip().lower()
    try:
        parsed = _parse_xml_tree_and_skills(xml_text, gd)
        for grp in parsed["skill_groups"]:
            if str(grp.attrib.get("enabled", "true")).lower() == "false":
                continue
            if str(grp.attrib.get("source", "") or "").strip():
                continue
            for g_el in grp.findall("Gem"):
                if str(g_el.attrib.get("enabled", "true")).lower() == "false":
                    continue
                ns = str(g_el.attrib.get("nameSpec", "") or "").strip()
                if not ns or ns.lower() == main_low:
                    continue
                gi = gd.gems_by_name.get(ns) or gd.support_gems_by_name.get(ns)
                if gi is not None and (gi.is_support or gi.spirit_cost > 0 or ns.lower() == "blasphemy"):
                    continue
                if gi is None and ns.lower() in ("blasphemy",):
                    continue
                out.add(ns)
    except Exception:
        pass
    return sorted(out)


def _infer_offense_profile_from_eval(ev: EvaluationResult, main_gem: GemInfo) -> str:
    """Infer offense scaling profile from live PoB2 damage shares and gem tags."""
    tags = {str(t).lower() for t in (main_gem.tags or ())}
    if "minion" in tags or "companion" in tags:
        return "minion_spirit"
    st = ev.stats
    eff = max(1.0, float(st.effective_dps or st.combined_dps or 1.0))
    if float(st.bleed_dps or 0.0) >= eff * 0.35:
        return "bleed"
    if float(st.poison_dps or 0.0) >= eff * 0.35:
        return "poison"
    if float(st.ignite_dps or 0.0) >= eff * 0.40:
        return "ignite"
    if float(st.chaos_dps or 0.0) >= eff * 0.55 and float(st.total_dot_dps or 0.0) >= eff * 0.35:
        return "chaos_dot"
    ele_dps = float(st.fire_dps or 0.0) + float(st.cold_dps or 0.0) + float(st.lightning_dps or 0.0)
    if "attack" in tags and ele_dps >= eff * 0.55:
        return "elemental_hit"
    return "hit_crit"


def _cap_gem_level_for_attrs(
    gem: GemInfo,
    max_lvl: int,
    cur_str: float,
    cur_dex: float,
    cur_int: float,
) -> int:
    """Choose the highest gem level `1..max_lvl` whose attribute requirements fit comfortably in current attributes."""
    cap = max(1, min(20, int(max_lvl)))
    for lvl in range(cap, 0, -1):
        # PoE2 gem attribute scaling is approximately linear with level (req_* stored at natural_max_level ~20)
        frac = lvl / max(1.0, float(gem.natural_max_level or 20))
        r_str = int(round((gem.req_str or 0) * frac))
        r_dex = int(round((gem.req_dex or 0) * frac))
        r_int = int(round((gem.req_int or 0) * frac))
        if (r_str <= cur_str + 2) and (r_dex <= cur_dex + 2) and (r_int <= cur_int + 2):
            return lvl
    return 1


def _build_xml_skill_el(
    label: str,
    gems_spec: list[dict[str, Any]],
    gd: GameData,
    *,
    include_in_full_dps: bool = False,
    enabled: bool = True,
) -> ET.Element:
    """Create a valid PoB2 `<Skill>` XML element from a list of `{name, level, quality}` dicts."""
    sk_el = ET.Element("Skill", {
        "enabled": "true" if enabled else "false",
        "includeInFullDPS": "true" if include_in_full_dps else "false",
        "label": label,
        "mainActiveSkill": "1",
        "mainActiveSkillCalcs": "1",
        "slot": "",
    })
    for g in gems_spec:
        gname = str(g.get("name", "") or "").strip()
        if not gname:
            continue
        gi = gd.gems_by_name.get(gname) or gd.support_gems_by_name.get(gname)
        attrs: dict[str, str] = {
            "nameSpec": gi.name if gi is not None else gname,
            "level": str(max(1, min(20, int(g.get("level", 20) or 20)))),
            "quality": str(max(0, min(20, int(g.get("quality", 0) or 0)))),
            "enabled": "true",
            "enableGlobal1": "true",
            "enableGlobal2": "true",
            "count": str(max(1, int(g.get("count", 1) or 1))),
        }
        if gi is not None:
            if gi.id:
                attrs["gemId"] = gi.id
            if gi.granted_effect_id:
                attrs["skillId"] = gi.granted_effect_id
        ET.SubElement(sk_el, "Gem", attrs)
    return sk_el


def _replace_xml_skill_groups(
    xml_text: str,
    new_skill_els: list[ET.Element],
    main_group_idx: int = 1,
) -> str:
    """Replace the `<Skill>` list in the active `<SkillSet>` (or `<Skills>`) and update `mainSocketGroup`."""
    root = ET.fromstring(xml_text)
    skills_el = root.find("Skills")
    if skills_el is None:
        skills_el = ET.SubElement(root, "Skills", {"activeSkillSet": "1"})
    active_set_id = skills_el.attrib.get("activeSkillSet", "1")
    skill_sets = skills_el.findall("SkillSet")
    container = (
        next((ss for ss in skill_sets if ss.attrib.get("id") == active_set_id), skill_sets[0])
        if skill_sets
        else skills_el
    )
    for old_sk in list(container.findall("Skill")):
        container.remove(old_sk)
    for sk_el in new_skill_els:
        container.append(copy.deepcopy(sk_el))
    build_el = root.find("Build")
    if build_el is not None:
        build_el.attrib["mainSocketGroup"] = str(max(1, int(main_group_idx)))
    return ET.tostring(root, encoding="unicode")


def _is_spirit_minion_gem(gem: GemInfo | None) -> bool:
    """True for Spirit-reserving minion skills whose DPS scales with summoned `count`."""
    if gem is None or gem.is_support:
        return False
    if gem.name.strip().lower() == "tamed companion":
        return False
    tags_low = {str(t).lower() for t in (getattr(gem, "tags", None) or ())}
    return "minion" in tags_low and int(getattr(gem, "spirit_cost", 0) or 0) > 0


def _set_xml_build_level(xml_text: str, new_level: int) -> str:
    """Update `<Build level="...">` in a PoB2 XML document."""
    try:
        root = ET.fromstring(xml_text)
        build_el = root.find("Build")
        if build_el is None:
            return xml_text
        lvl = str(max(1, min(100, int(new_level))))
        if build_el.attrib.get("level") == lvl:
            return xml_text
        build_el.attrib["level"] = lvl
        return ET.tostring(root, encoding="unicode")
    except Exception:
        return xml_text


def _set_xml_main_minion_count(
    xml_text: str,
    main_gem_name: str,
    gd: GameData,
    count: int | None = None,
    *,
    enable_full_dps: bool = True,
) -> str:
    """Enable `includeInFullDPS="true"` on the main `<Skill>` group and optionally update its active gem `count`."""
    try:
        parsed = _parse_xml_tree_and_skills(xml_text, gd)
        g_idx, grp_el, main_ge, _ = _find_main_skill_group(
            parsed["skill_groups"], parsed["main_group_idx"], main_gem_name, gd
        )
        if g_idx < 0 or grp_el is None or main_ge is None:
            return xml_text
        changed = False
        if enable_full_dps and str(grp_el.attrib.get("includeInFullDPS", "false")).lower() != "true":
            grp_el.attrib["includeInFullDPS"] = "true"
            changed = True
        if count is not None:
            cnt_s = str(max(1, int(count)))
            if main_ge.attrib.get("count") != cnt_s:
                main_ge.attrib["count"] = cnt_s
                changed = True
        if not changed:
            return xml_text
        return ET.tostring(parsed["root"], encoding="unicode")
    except Exception:
        return xml_text


def _solve_xml_minion_count(
    worker: PoBWorker,
    xml_text: str,
    main_gem: GemInfo,
    gd: GameData,
    max_cap: int = 16,
) -> tuple[str, EvaluationResult, int]:
    """Measure exact per-minion Spirit reservation in PoB2 XML and return `(xml, ev, count)` with `includeInFullDPS="true"`."""
    base_xml = _set_xml_main_minion_count(xml_text, main_gem.name, gd, count=1, enable_full_dps=True)
    ev1 = worker.evaluate_xml(base_xml)
    if not ev1.ok:
        return xml_text, ev1, 1
    u1 = float(ev1.stats.spirit_unreserved or 0.0)
    if u1 <= 0.0:
        return base_xml, ev1, 1

    xml2 = _set_xml_main_minion_count(base_xml, main_gem.name, gd, count=2, enable_full_dps=True)
    ev2 = worker.evaluate_xml(xml2)
    if not ev2.ok:
        return base_xml, ev1, 1
    cost_each = u1 - float(ev2.stats.spirit_unreserved or 0.0)
    if cost_each <= 1.0:
        return base_xml, ev1, 1

    best_c = max(1, min(int(max_cap), 1 + int(u1 // cost_each)))
    while best_c >= 1:
        cand_xml = (
            base_xml
            if best_c == 1
            else (xml2 if best_c == 2 else _set_xml_main_minion_count(base_xml, main_gem.name, gd, count=best_c, enable_full_dps=True))
        )
        ev_c = ev1 if best_c == 1 else (ev2 if best_c == 2 else worker.evaluate_xml(cand_xml))
        if ev_c.ok and (best_c == 1 or float(ev_c.stats.spirit_unreserved or 0.0) >= -0.5):
            return cand_xml, ev_c, best_c
        best_c -= 1
    return base_xml, ev1, 1


def _upsert_xml_config_inputs(xml_text: str, cfg_updates: dict[str, Any]) -> str:
    """Set or update earned `<Input>` flags/numbers inside the active `<ConfigSet>` of `xml_text`."""
    if not cfg_updates:
        return xml_text
    try:
        root = ET.fromstring(xml_text)
        cfg_el = root.find("Config")
        if cfg_el is None:
            cfg_el = ET.SubElement(root, "Config", {"activeConfigSet": "1"})
        active_id = cfg_el.attrib.get("activeConfigSet", "1")
        csets = cfg_el.findall("ConfigSet")
        cset = next((cs for cs in csets if cs.attrib.get("id") == active_id), csets[0] if csets else cfg_el)
        by_name = {inp.attrib.get("name", ""): inp for inp in cset.findall("Input")}
        for k, v in cfg_updates.items():
            if v is None:
                continue
            inp = by_name.get(k)
            if inp is None:
                inp = ET.SubElement(cset, "Input", {"name": str(k)})
                by_name[k] = inp
            for attr_k in ("boolean", "number", "string"):
                inp.attrib.pop(attr_k, None)
            if isinstance(v, bool):
                inp.attrib["boolean"] = "true" if v else "false"
            elif isinstance(v, (int, float)):
                inp.attrib["number"] = str(v)
            else:
                inp.attrib["string"] = str(v)
        return ET.tostring(root, encoding="unicode")
    except Exception:
        return xml_text


def _auto_select_primary_dps_group(
    xml_text: str,
    parsed: dict[str, Any],
    ev_cur: EvaluationResult,
    insp_raw: dict[str, Any],
    gd: GameData,
) -> tuple[str, str]:
    """Detect when an imported PoB2 XML was saved with `mainSocketGroup` pointing to a utility/curse/herald/Punch
    group instead of the build's real primary DPS link group, and return `(updated_xml, notice)`."""
    s_groups: list[ET.Element] = parsed.get("skill_groups") or []
    if len(s_groups) <= 1:
        return xml_text, ""
    raw_gws = insp_raw.get("groupWitnesses") or []
    if not raw_gws:
        return xml_text, ""
    gws = [GroupWitness.from_dict(w) for w in raw_gws if isinstance(w, dict)]
    if not gws:
        return xml_text, ""

    cur_idx = int(parsed.get("main_group_idx", 1) or 1)
    cur_sk_low = (ev_cur.main_skill_name or "").strip().lower()
    cur_gw = next((gw for gw in gws if gw.index == cur_idx), None)
    cur_gem_nm = (cur_gw.gem_name if cur_gw else ev_cur.main_skill_name or "").strip()
    cur_gem_low = cur_gem_nm.lower()
    cur_gi = gd.gems_by_name.get(cur_gem_nm)
    cur_tags = {t.lower() for t in (cur_gi.tags if cur_gi else ())}
    cur_own_dps = float(cur_gw.own_dps if cur_gw is not None else ev_cur.stats.combined_dps or 0.0)
    cur_sup_cnt = max(0, len(cur_gw.gems) - 1) if cur_gw is not None else 0

    _basic_weapon_strikes = frozenset({
        "", "punch", "default attack", "unarmed",
        "mace strike", "bow shot", "quarterstaff strike", "crossbow shot",
        "spear stab", "staff strike", "sceptre strike", "axe strike",
        "sword strike", "dagger strike", "flail strike", "claw strike",
    })
    non_main_tags = {"curse", "mark", "warcry", "guard", "banner", "aura", "herald", "travel", "offering"}
    cur_grp_el = s_groups[cur_idx - 1] if 1 <= cur_idx <= len(s_groups) else None
    cur_has_active = False
    if cur_grp_el is not None:
        for _ge in cur_grp_el.findall("Gem"):
            if str(_ge.attrib.get("enabled", "true")).lower() == "false":
                continue
            _gn = str(_ge.attrib.get("nameSpec", "") or "").strip()
            if not _gn:
                continue
            _gi = gd.gems_by_name.get(_gn)
            if gd.support_gems_by_name.get(_gn) is None and not (_gi is not None and _gi.is_support):
                cur_has_active = True
                break
    cur_is_utility = bool(
        cur_sk_low in _basic_weapon_strikes
        or cur_gem_low in _UTILITY_OR_PRIMER_ONLY_SKILLS
        or not cur_has_active
        or (cur_gi is not None and cur_gi.is_support)
        or "offering" in cur_gem_low
        or bool(cur_tags & non_main_tags)
        or (cur_gi is not None and cur_gi.spirit_cost > 0 and "minion" not in cur_tags and "meta" not in cur_tags)
    )

    # Score every XML <Skill> group by matching its active gem to PoB2 groupWitnesses
    best_xml_idx = cur_idx
    best_rank: tuple[int, float, int] = (-1, -1.0, -1)
    best_gem_label = ""
    for xml_i, sg_el in enumerate(s_groups, start=1):
        if (str(sg_el.attrib.get("enabled", "true")).lower() == "false"
                or sg_el.get("label", "").lower().startswith(("clear", "set-2 clear"))):
            continue
        en_gem_els = [
            ge
            for ge in sg_el.findall("Gem")
            if str(ge.attrib.get("enabled", "true")).lower() != "false"
            and str(ge.attrib.get("nameSpec", "") or "").strip()
        ]
        if not en_gem_els:
            continue
        en_gems = [str(ge.attrib.get("nameSpec", "") or "").strip() for ge in en_gem_els]
        act_nm = next(
            (
                gn
                for gn in en_gems
                if gd.support_gems_by_name.get(gn) is None
                and not (gd.gems_by_name.get(gn) is not None and gd.gems_by_name[gn].is_support)
            ),
            "",
        )
        if not act_nm:
            continue
        act_low = act_nm.lower()
        act_gi = gd.gems_by_name.get(act_nm)
        act_tags = {t.lower() for t in (act_gi.tags if act_gi else ())}
        if (
            act_low in _UTILITY_OR_PRIMER_ONLY_SKILLS
            or "offering" in act_low
            or bool(act_tags & non_main_tags)
        ):
            continue
        if act_gi is not None and act_gi.spirit_cost > 0 and "minion" not in act_tags and "meta" not in act_tags:
            continue
        sup_cnt = sum(1 for gn in en_gems if gn != act_nm)
        # Match witness by exact index first, then by active gem name
        gw_match = next(
            (gw for gw in gws if gw.index == xml_i and gw.gem_name.strip().lower() == act_low),
            next((gw for gw in gws if gw.gem_name.strip().lower() == act_low), None),
        )
        g_dps = float(gw_match.own_dps if gw_match is not None else 0.0)
        if _is_spirit_minion_gem(act_gi) and str(sg_el.attrib.get("includeInFullDPS", "false")).lower() != "true":
            act_el = next(
                (ge for ge in en_gem_els if str(ge.attrib.get("nameSpec", "") or "").strip().lower() == act_low),
                None,
            )
            m_cnt = max(1, int((act_el.attrib.get("count", "1") if act_el is not None else "1") or 1))
            if m_cnt > 1:
                g_dps *= float(m_cnt)
        if g_dps <= 1.0 and sup_cnt == 0:
            continue
        is_direct_combat = 0 if ("meta" in act_tags and g_dps <= 1.0) else 1
        rank = (is_direct_combat, g_dps, sup_cnt)
        if rank > best_rank:
            best_rank = rank
            best_xml_idx = xml_i
            best_gem_label = act_nm

    if best_xml_idx == cur_idx or best_rank[0] < 0:
        return xml_text, ""
    best_dps_val = best_rank[1]
    best_sup_cnt = best_rank[2]
    min_switch_dps = 50.0 if (cur_sup_cnt == 0 and best_sup_cnt >= 2) else (100.0 if cur_own_dps < 250.0 else 500.0)
    leaps = "travel" in cur_tags and cur_own_dps > best_dps_val  # Molten Crash moves the player and is still the main skill
    should_switch = bool(
        (cur_is_utility and not leaps)
        or (best_dps_val >= max(min_switch_dps, cur_own_dps * 3.0) and best_sup_cnt >= cur_sup_cnt)
        or (cur_sup_cnt == 0 and best_sup_cnt >= 2 and cur_own_dps < 500.0 and best_dps_val > cur_own_dps * 1.5)
    )
    if not should_switch:
        return xml_text, ""
    new_xml = _set_xml_main_socket_group(xml_text, best_xml_idx)
    if new_xml == xml_text:
        return xml_text, ""
    old_lbl = cur_gem_nm or ev_cur.main_skill_name or f"Group {cur_idx}"
    return (
        new_xml,
        f"Auto-selected primary DPS skill '{best_gem_label}' (Group {best_xml_idx}) instead of utility selection '{old_lbl}'",
    )


def _normalize_witnesses_for_main(raw_gws: list[dict[str, Any]], main_group_idx: int) -> list[GroupWitness]:
    """Parse `groupWitnesses` and remap `main_group_idx` -> `index=1` for `evaluate_paid_boss_cycle`."""
    out: list[GroupWitness] = []
    for raw in raw_gws or ():
        if not isinstance(raw, dict):
            continue
        gw = GroupWitness.from_dict(raw)
        if gw.index == main_group_idx:
            gw.index = 1
        elif gw.index == 1 and main_group_idx != 1:
            gw.index = main_group_idx
        out.append(gw)
    return out


class _PartnerRetry(ValueError):
    """Resource failure with a known partner. Never a score or fallback payment."""

    def __init__(self, partner, mana, life):
        super().__init__("No sustainable placement and detonation sequence")
        self.partner, self.mana, self.life = partner, mana, life


def _check_partner_payment(payment, name, dps, *, valid=True):
    """Share the trainer's finalist gate and only retry an identified spender."""
    failure = payment_failure(payment, name)
    if not valid or failure in ("missing_schedule", "different_partner"):
        raise ValueError("Missing or different paid partner")
    if failure:
        _, mana, life = payment_pressure(payment)
        raise _PartnerRetry(name, mana or not life, life)
    report = SimpleNamespace(valid=valid, witnessed_effective_dps=dps, rage_price={"payment": payment})
    if not _paid_partner(report, name):
        raise ValueError("Incomplete paid partner witness")


def _partner_comparison(simulate, calculation, *, paid, seed):
    """Use matched trials for selection only. Final reporting has its own replay."""
    if not paid:
        sample = simulate(boss_runs=8, map_runs=7, seed=202601)
        return round(0.45 * calculation + 0.55 * sample.combined_sim_score, 3)
    samples = [simulate(boss_runs=10, map_runs=14, seed=n) for n in _partner_seeds(seed, paid=True)]
    return _partner_sample_summary(samples, calculation, valid=True)[0]


def _prefer_partner(candidate, previous, paid):
    if previous is None:
        return True
    margin = 0.15 if paid else 0.05
    return (candidate["joint"] > previous["joint"] + margin or (
        abs(candidate["joint"] - previous["joint"]) <= margin and candidate["dps"] > previous["dps"] * 1.02
    ))


def _pack_without_elemental_weakness(worker, gd, gem, xml_text):
    """Price a manual utility separately from the paid boss/rare rotation.

    Only a directly socketed, witnessed manual curse is eligible. Covers all 5 active PoE2 1.0.1 curses
    (Elemental Weakness, Despair, Vulnerability, Enfeeble, Temporal Chains) regardless of support links.
    """
    from .trainer import ACTIVE_MANUAL_CURSES, _manual_curse_pack_spec

    if not any(c in xml_text for c in ACTIVE_MANUAL_CURSES) or gem.name in ACTIVE_MANUAL_CURSES:
        return None
    parsed = _parse_xml_tree_and_skills(xml_text, gd)
    active = parsed["main_group_idx"]
    groups = parsed["skill_groups"]

    specs = [dict(group.attrib, enabled=group.get("enabled", "true").lower() != "false", gems=[
        dict(name=g.get("nameSpec", "").strip(), enabled=g.get("enabled", "true").lower() != "false")
        for g in group.findall("Gem")
    ]) for group in groups]
    trial_spec = _manual_curse_pack_spec(dict(skills=specs, mainSocketGroup=active), imported=True)
    if trial_spec is None:
        return None
    targets = [i for i, (src, dst) in enumerate(zip(specs, trial_spec["skills"]), 1)
               if src["enabled"] and not dst["enabled"]]
    if not targets:
        return None

    before = worker.inspect_xml(xml_text)
    if not before.get("ok"):
        raise ValueError("Could not inspect the manual curse group")
    witnesses = [GroupWitness.from_dict(row) for row in before.get("groupWitnesses") or ()]
    target_set = set(targets)
    curses = [g for g in witnesses if g.is_curse and g.index in target_set]
    if (len(curses) != len(targets)
            or any(c.gem_name not in ACTIVE_MANUAL_CURSES or c.is_meta or c.is_reservation or c.trigger_rate
                   for c in curses)):
        return None
    stripped_names = {c.gem_name for c in curses}

    _, _, _, links = _find_main_skill_group(groups, active, gem.name, gd)
    supports = [gd.support_gems_by_name.get(g.get("nameSpec")) or gd.gems_by_name.get(g.get("nameSpec"))
                for g in links]
    for target in targets:
        groups[target - 1].set("enabled", "false")
    trial = _replace_xml_skill_groups(xml_text, groups, main_group_idx=active)
    has_other_blasp = any(g.is_curse and g.is_reservation and g.index not in target_set for g in witnesses)
    if not has_other_blasp:
        trial = _upsert_xml_config_inputs(trial, {"conditionEnemyCursed": False, "conditionCursedEnemyRecently": False})
    try:
        _, raw, dps, duty, summary = _price_xml_rotation(
            worker, gd, gem, [s for s in supports if s and s.is_support], trial, active, pack=True,
        )
        if (not raw.ok or raw.main_skill_name != before.get("mainSkillName")
                or raw.active_weapon_set != int(before.get("activeWeaponSet", 1))
                or any(name in raw.stats.active_buffs for name in stripped_names)
                or any(g.is_curse and g.index in target_set for g in raw.group_witnesses)):
            raise ValueError("Could not isolate a curse-free pack rotation")
        return raw, dps, duty, summary
    finally:
        worker.evaluate_xml(xml_text)





def _granted_pack(worker, gd, gem, xml_text, boss_pays):
    """Packs of a build with a paid grant: training's pack enemies and its shorter contact. Others keep the boss price."""
    parsed = _parse_xml_tree_and_skills(xml_text, gd)
    groups, active = parsed["skill_groups"], parsed["main_group_idx"]
    if not any(_pays_with(gd, gem, g) for g in groups):
        return None
    _, _, _, links = _find_main_skill_group(groups, active, gem.name, gd)
    supports = [gd.support_gems_by_name.get(g.get("nameSpec")) for g in links]
    _, raw, *paid = _price_xml_rotation(worker, gd, gem, [s for s in supports if s], xml_text, active, pack=True)
    worker.evaluate_xml(xml_text)
    return (raw, *paid) if boss_pays or raw.stats.skill_flags.get("granted_rotation") else None


# The fights behind every score that is shown. The build list runs the same ones, so its builds score the same here.
LIST_FIGHTS = dict(seed=PROMOTION_SEED, boss_runs=STANDARD_PROMOTION_TRIALS["boss"], map_runs=STANDARD_PROMOTION_TRIALS["map"])


class _ImportedLoadout:
    """A finished PoB file that `trainer.price_encounter` can price like a loadout of its own, so both fight by the same rules."""

    def __init__(self, worker, gd, gem, xml_text):
        parsed = _parse_xml_tree_and_skills(xml_text, gd)
        groups = _xml_skills_to_payload(parsed["skill_groups"], gd)
        for number, (group, element) in enumerate(zip(groups, parsed["skill_groups"]), 1):
            group.update(xmlGroup=number, source=element.get("source"))
        main, _, _, links = _find_main_skill_group(parsed["skill_groups"], parsed["main_group_idx"], gem.name, gd)
        lead = groups.pop(main if main >= 0 else parsed["main_group_idx"] - 1)
        config = parsed["root"].find("Config")
        sets = config.findall("ConfigSet") if config is not None else []
        chosen = next((s for s in sets if s.get("id") == config.get("activeConfigSet", "1")), sets[0] if sets else config)
        self.worker, self.gd, self.xml, self.gem = worker, gd, xml_text, gem
        self.supports = [s for g in links if (s := gd.support_gems_by_name.get(g.get("nameSpec")))]
        self.level = int(parsed["root"].find("Build").get("level") or 1)
        self.second_tree = bool(parsed["ws2_nodes"])
        self.spec = dict(
            skills=[lead, *(g for g in groups if g["gems"])], mainSocketGroup=1,
            activeWeaponSet=parsed["active_weapon_set"], config={
                i.get("name"): i.get("boolean") == "true" if i.get("boolean") is not None else
                float(i.get("number")) if i.get("number") is not None else i.get("string")
                for i in (chosen.findall("Input") if chosen is not None else ())})

    def alone(self, gem, supports, config):
        """This skill with its own links, the auras, the granted skills and what triggers the main skill."""
        groups = copy.deepcopy(self.spec["skills"])
        lead = groups[0] if gem.name == self.gem.name else next(
            g for g in groups[1:] if g["enabled"] and g["gems"][0]["name"] == gem.name)
        kept = {s.name for s in supports}
        for group in groups:  # PoB counts what a skill triggers, such as an explosion, only in its Full DPS
            group["includeInFullDPS"] = group is lead
        lead["gems"] = [g for g in lead["gems"] if g["name"] not in self.gd.support_gems_by_name or g["name"] in kept]
        if gem.name != self.gem.name:
            lead["gems"][0]["enableGlobal1"] = True  # `PricedEncounter.published` holds its debuff back from the boss

        def stays(group):
            if not group.get("enabled", True):
                return False
            src = group.get("source")
            if src == "Default Attack":
                return False
            head = self.gd.gems_by_name.get(group["gems"][0]["name"])
            return (bool(src) or group["label"].startswith("Trigger Activator")
                    or (head is not None and head.spirit_cost > 0))
        return dict(self.spec, skills=[lead, *(g for g in groups if g is not lead and stays(g))], config=dict(config))

    def evaluate_spec(self, spec):
        """Price exactly these gem groups under exactly this configuration."""
        from .rotation_optimizer import main_weapon_set
        from .trainer import resolve_main_gem_index

        parsed = _parse_xml_tree_and_skills(self.xml, self.gd)
        kept = {g["xmlGroup"]: g for g in spec["skills"] if g.get("enabled", True)}
        for number, element in enumerate(parsed["skill_groups"], 1):
            group = kept.get(number)
            element.set("enabled", "true" if group else "false")
            if group:
                element.set("includeInFullDPS", str(group["includeInFullDPS"]).lower())
                linked = {g["name"]: g for g in group["gems"] if g.get("enabled", True)}
                for link in element.findall("Gem"):
                    name = link.get("nameSpec", "").strip()
                    if name in linked:
                        link.set("enableGlobal1", str(linked[name].get("enableGlobal1", True)).lower())
                    elif name in self.gd.support_gems_by_name:
                        link.set("enabled", "false")
        lead = spec["skills"][int(spec.get("mainSocketGroup") or 1) - 1]
        root, main = parsed["root"], lead["xmlGroup"]
        root.find("Build").set("mainSocketGroup", str(main))
        _wear(root.find("Items"), main_weapon_set(spec))
        for node in root.iter("ConfigSet"):
            for old in node.findall("Input"):
                node.remove(old)
        config = spec["config"]
        if config.get("enemyIsBoss") == "None":  # the file names the resistances of its boss
            config = {k: v for k, v in config.items() if not (k.startswith("enemy") and k.endswith("Resist"))}
        text = _upsert_xml_config_inputs(ET.tostring(root, encoding="unicode"), config)
        lead_gems = lead.get("gems") or []
        part = lead_gems[resolve_main_gem_index(dict(skills=[lead]), self.gd)].get("statSet") if lead_gems else None
        if part:
            text = _set_main_gem_stat_set_index(text, main, part)
        raw = self.worker.inspect_xml(text)
        ev = EvaluationResult.from_raw(raw)
        ev.group_witnesses = _normalize_witnesses_for_main(raw.get("groupWitnesses") or [], main)
        return ev

    def report(self, ev, dps, rage):
        """What `verify_build_spec` reports about this file, whose rotation `_price_xml_rotation` has already paid."""
        paid = evaluate_paid_boss_cycle(self.gem, self.supports, ev.stats, ev.group_witnesses, game_data=self.gd)
        plan, share = paid.charge_cycle, dps / max(1., paid.realized_paid_dps)
        return SimpleNamespace(
            valid=True, witnessed_effective_dps=dps, freeze_duty_cycle=paid, detonation_cycle=None,
            charge_payment=asdict(plan) if plan and not plan.error else {},
            rage_price=dict(rage, factor=share) if rage else {}, share=1. if rage else share)

    def without_curse(self, trial, witness):
        """The report about `trial`, this file without the curse that the player casts by hand."""
        priced = _pack_without_elemental_weakness(self.worker, self.gd, self.gem, self.xml)
        if priced is None:
            return SimpleNamespace(valid=False)
        ev, dps, _, rage = priced
        witness.update(evaluation=ev, spec=dict(trial, config=dict(
            self.spec["config"], conditionEnemyCursed=False, conditionCursedEnemyRecently=False)))
        return self.report(ev, dps, rage)


def _imported_fights(worker, gd, gem, tier, xml_text, ev, dps, rage, pair, playstyle, budget):
    """The boss and map fights of a finished file, priced by training's own steps."""
    from .archive_reprice import Rejected, _set_two_clear
    from .trainer import _build_pack_clear_options, _resolve_geo, price_encounter

    build = _ImportedLoadout(worker, gd, gem, xml_text)
    config, report, army = build.spec["config"], build.report(ev, dps, rage), None
    detonator = next((g.name for s in build.spec["skills"][1:] if s["enabled"]
                      and (g := gd.gems_by_name.get(s["gems"][0]["name"])) and "detonator" in g.tags), "")
    try:
        if "minion" in gem.tags and build.second_tree:
            try:
                army = _set_two_clear(build, build.spec)
            except Rejected:
                pass
        fights = price_encounter(
            build, gd, None, None, replace(tier, character_level=build.level), gem, build.supports, [],
            SimpleNamespace(offense_profile=_infer_offense_profile_from_eval(ev, gem)),
            TreeSolution([], [], {}, ev, None, ws2_evaluation=army), config, one_button=False, enable_weapon_sets=False,
            combo_pair=pair, pruned_partner_name=detonator, ver_rep=report, final_spec=build.spec,
            has_melee_setup=bool(config.get("conditionUsedSkillFromReadyStanceRecently")
                                 or config.get("conditionEnemySunderedArmour")),
            eff_combo_mult=report.freeze_duty_cycle.duty_cycle_mult * report.share, playstyle=playstyle, budget_name=budget, imported=build)
        granted = _granted_pack(worker, gd, gem, xml_text, ev.stats.skill_flags.get("granted_rotation"))
        if granted:  # what the main skill feeds counts on packs as well
            pack = replace(granted[0], stats=replace(granted[0].stats, effective_dps=granted[1]))
            fights.active_clear_gem, fights.map_eval_for_sim = None, pack
            fights.pack_clear_options = _build_pack_clear_options(
                gem, None, pack, game_data=gd, geometry_resolver=_resolve_geo)
        return fights
    finally:
        worker.evaluate_xml(xml_text)


def _swaps_weapons(gd, gem):
    """Skills whose paid cycle may need a skill of the other weapon set. The cycle itself pays for the swap."""
    from .charge_cycle import may_spend_frenzy, needs_frenzy, takes_one_charge

    return (requires_mana_fuel_spending(gem) or requires_crystal_break(gem)
            or needs_frenzy(gd, gem) or may_spend_frenzy(gd, gem) or takes_one_charge(gem))


def _worn_items(xml_text):
    from .guide_progression import _active

    items = ET.fromstring(xml_text).find("Items")
    raws = {i.get("id"): i.text for i in items.findall("Item") if i.text}
    return [dict(slot=s.get("name"), raw=raws[s.get("itemId")])
            for s in _active(items, "ItemSet", "activeItemSet").findall("Slot") if s.get("itemId") in raws]


def _full_charge_xml(xml: str, gd: GameData) -> tuple[str, list[str]]:
    """Preview counts one stage while the field is empty, as on poe.ninja. A skill that charges while it is held is
    priced at its full charge like in training. Stages from other sources, as of Sigil of Power, stay as imported."""
    from .optimizer import _default_stage_count_for_gem

    root, charged = ET.fromstring(xml), []
    for gem in root.iter("Gem"):
        info = gd.gems_by_name.get(gem.get("nameSpec", ""))
        stages = _default_stage_count_for_gem(info) if info and {"channelling", "stages"} <= set(info.tags) else None
        if stages and not gem.get("skillStageCount", "").isdigit():
            gem.set("skillStageCount", str(stages))
            gem.set("skillStageCountCalcs", str(stages))
            charged.append(f"{info.name} at {stages} stages")
    return (ET.tostring(root, encoding="unicode") if charged else xml), charged


def _bind_worn_pair_xml(xml_text, gd):
    """Players leave the skill that refills Frenzy Charges enabled in every weapon set. Without this it is measured in
    the set of the main skill, where its pair of weapons is missing, and the spender seems to have no charges at all."""
    from .charge_cycle import may_spend_frenzy, needs_frenzy, takes_one_charge
    from .charge_discovery import bind_worn_pair

    parsed = _parse_xml_tree_and_skills(xml_text, gd)
    groups, main = parsed["skill_groups"], parsed["main_group_idx"]
    head = groups[main - 1].find("Gem") if 0 < main <= len(groups) else None
    gem = gd.find_gem(head.get("nameSpec", "")) if head is not None else None
    if not (needs_frenzy(gd, gem) or may_spend_frenzy(gd, gem) or takes_one_charge(gem)):
        return xml_text
    worn = _worn_items(xml_text)
    skills = _xml_skills_to_payload(groups, gd)
    before = [[s[f"set{k}"] for k in (1, 2, 3)] for s in skills]
    bind_worn_pair(gd, dict(items=worn, skills=skills), gem)
    changed = False
    for group, old, skill in zip(groups, before, skills):
        for k, was in enumerate(old, 1):
            if skill[f"set{k}"] != was:
                group.set(f"set{k}", str(skill[f"set{k}"]).lower())
                changed = True
    return _replace_xml_skill_groups(xml_text, groups, main_group_idx=main) if changed else xml_text


# A granted or triggered partner earns damage only through a rule the registry has verified for this main skill.
# `blade_vortex_herald_of_chayula_decay`, `herald_of_chayula_decay_any_attack` (Ethereal Knives), and
# `dart_traps_on_hazards` are verified; `blazing_vortex_copies` stays unverified and earns nothing on imports.
_GRANT_RULES = {
    ("Blade Vortex", "decay"): "blade_vortex_herald_of_chayula_decay",
    ("Ethereal Knives", "decay"): "herald_of_chayula_decay_any_attack",
}


def _pays_with(gd, gem, group):
    """Is this group a granted skill that the main skill feeds, with a verified rule?"""
    from .combat_mechanics import training_verified
    from .granted_synergies import _role

    head = group.find("Gem")
    if (not group.get("source", "").startswith(("Tree:", "Item:")) or group.get("enabled") == "false"
            or head is None or head.get("enabled") == "false"):
        return False
    grant = gd.gems_by_name.get(head.get("nameSpec", ""))
    role = _role(gem, grant) if grant else ""
    rule = "dart_traps_on_hazards" if role == "hazard trigger" else _GRANT_RULES.get((gem.name, role))
    return bool(rule and training_verified(rule))


def _join_granted_xml(xml_text, gd):
    """Character sites write a granted skill twice: with its supports and bound to its source. PoB joins the two while it
    loads, which moves the groups behind them, so the price then belonged to another skill. Join them first, and select
    the damage part and the weapon set that training uses."""
    parsed = _parse_xml_tree_and_skills(xml_text, gd)
    groups, main = parsed["skill_groups"], parsed["main_group_idx"]
    group = groups[main - 1] if 0 < main <= len(groups) else None
    head = group.find("Gem") if group is not None else None
    gem = gd.gems_by_name.get(head.get("nameSpec", "")) if head is not None else None
    if gem is None or gem.is_support:
        return xml_text
    changed = False
    for bound in [g for g in groups if g.get("source")]:
        lead = bound.find("Gem")
        if lead is None or not lead.get("skillId") or not (lead.get("skillId") == head.get("skillId")
                                                           or _pays_with(gd, gem, bound)):
            continue
        same = [g for g in groups if g.find("Gem") is not None and g.find("Gem").get("skillId") == lead.get("skillId")]
        other = [g for g in same if g is not bound]
        if len(other) != 1 or other[0].get("source") or min(len(g.findall("Gem")) for g in same) > 1:
            continue
        kept, dropped = (bound, other[0]) if len(bound.findall("Gem")) > 1 else (other[0], bound)
        for key in ("source", "slot", "set1", "set2", "set3"):
            if key in bound.attrib:
                kept.set(key, bound.get(key))
        kept.find("Gem").set("level", lead.get("level", "20"))
        groups.remove(dropped)
        if dropped is group:
            group = kept
        changed = True
    if changed:
        xml_text = _replace_xml_skill_groups(xml_text, groups, main_group_idx=groups.index(group) + 1)
    if not any(_pays_with(gd, gem, g) for g in groups):
        return xml_text
    root = _parse_xml_tree_and_skills(xml_text, gd)["root"]
    items = root.find("Items")
    _wear(items, _main_weapon_set(items, group))
    from .optimizer import _default_stat_set_for_gem, resolve_stat_set_conditions_from_groups

    others = _xml_skills_to_payload([g for g in groups if g is not group], gd)
    part = _default_stat_set_for_gem(gem, **resolve_stat_set_conditions_from_groups({}, others, game_data=gd))
    text = ET.tostring(root, encoding="unicode")
    parts = {n: 2 for n, g in enumerate(groups, 1) if _pays_with(gd, gem, g)}  # The explosion, as in training.
    if part:
        parts[groups.index(group) + 1] = part
    for n, choice in parts.items():
        text = _set_main_gem_stat_set_index(text, n, choice)
    return text


def _training_part_xml(xml_text, gd):
    """The text with the damage part that the conditions of the build support, as training selects it, and a note."""
    from .optimizer import _default_stat_set_for_gem, resolve_stat_set_conditions_from_groups

    parsed = _parse_xml_tree_and_skills(xml_text, gd)
    groups, main = parsed["skill_groups"], parsed["main_group_idx"]
    if not 0 < main <= len(groups) or groups[main - 1].get("mainActiveSkill", "1") not in ("", "nil", "1"):
        return xml_text, ""
    lead = next(iter(_xml_skills_to_payload([groups[main - 1]], gd)[0]["gems"]), {})
    gem = gd.gems_by_name.get(lead.get("name", ""))
    if gem is None or gem.is_support or len(gem.stat_sets or ()) < 2:
        return xml_text, ""
    config = parsed["root"].find("Config")
    sets = config.findall("ConfigSet") if config is not None else []
    chosen = next((s for s in sets if s.get("id") == config.get("activeConfigSet", "1")), sets[0] if sets else config)
    inputs = chosen.findall("Input") if chosen is not None else ()
    ticked = {i.get("name"): i.get("number") or i.get("boolean") == "true" for i in inputs}
    others = _xml_skills_to_payload([g for g in groups if g is not groups[main - 1]], gd)
    part = _default_stat_set_for_gem(gem, **resolve_stat_set_conditions_from_groups(ticked, others, game_data=gd)) or 1
    if part == int(lead.get("statSet") or 1):
        return xml_text, ""
    label = next((str(s.get("label")) for n, s in enumerate(gem.stat_sets, 1) if int(s.get("index", n)) == part), "")
    return _set_main_gem_stat_set_index(xml_text, main, part), f"Priced the part of {gem.name} that this build earns ({label})"


def _earned_part(worker, gd, xml_text, ev):
    """A PoB file names the damage part its author looked at, such as the explosion of a gas cloud nobody sets off.
    Price the part training would use when it pays less. A better part is never assumed."""
    trial, note = _training_part_xml(xml_text, gd)
    if note:
        earned = worker.evaluate_xml(trial)
        if earned.ok and 1. < earned.stats.effective_dps < ev.stats.effective_dps:
            return trial, earned, note
        worker.evaluate_xml(xml_text)
    return xml_text, ev, ""


def _loud_warcries(groups):
    """The warcry gems in these socket groups whose bonus PoB counts."""
    heads = [g.find("Gem") for g in groups if str(g.get("enabled", "true")).lower() != "false"]
    return [h for h in heads if h is not None and str(h.get("nameSpec", "")).strip().endswith(" Cry")
            and str(h.get("enabled", "true")).lower() != "false" and str(h.get("enableGlobal1", "true")).lower() != "false"]


def _without_idle_warcries(xml_text, gd, main_index, witnesses, payment):
    """Switch off the bonus of cries that the paid wall rotation never shouts, by the verifier's rule. None if all are used."""
    from .verifier import idle_warcries

    groups = _parse_xml_tree_and_skills(xml_text, gd)["skill_groups"]
    loud = _loud_warcries(groups)
    idle = idle_warcries(witnesses, payment) & {h.get("nameSpec").strip() for h in loud}
    if not idle:
        return None
    for head in loud:
        if head.get("nameSpec").strip() in idle:
            head.set("enableGlobal1", "false")
    xml_text = _replace_xml_skill_groups(xml_text, groups, main_group_idx=main_index)
    if not _loud_warcries(groups):
        xml_text = _upsert_xml_config_inputs(
            xml_text, {"conditionUsedWarcryRecently": False, "conditionUsedWarcryInPast8Seconds": False})
    return xml_text


def _wear(items, weapon_set):
    if items is not None:
        for node in (items, *(s for s in items.findall("ItemSet") if s.get("id") == items.get("activeItemSet", "1"))):
            node.set("weaponSet", str(weapon_set))


def _silenced_marks(xml_text):
    """The Marks whose bonus is switched off in this file."""
    return {g.get("nameSpec") for g in ET.fromstring(xml_text).iter("Gem")
            if g.get("nameSpec") in ACTIVATION_BUFF_MARKS and g.get("enableGlobal1") == "false"}


def _without_unearned_marks(worker, gd, gem, supports, xml_text, main_index):
    """PoB counts the bonus of an activated Mark at all times. Keep it only where the verifier would."""
    def silence(names):
        groups = _parse_xml_tree_and_skills(xml_text, gd)["skill_groups"]
        for link in (g for group in groups for g in group.findall("Gem") if g.get("nameSpec", "").strip() in names):
            link.set("enableGlobal1", "false")
        return _replace_xml_skill_groups(xml_text, groups, main_group_idx=main_index)

    marks = suspend_mark_buffs(
        _xml_skills_to_payload(_parse_xml_tree_and_skills(xml_text, gd)["skill_groups"], gd),
        include_sniper=False,
    )
    if not marks:
        return xml_text
    raw = worker.inspect_xml(silence({m["name"] for m in marks}))
    neutral = EvaluationResult.from_raw(raw)
    if not neutral.ok:
        return xml_text
    neutral.group_witnesses = _normalize_witnesses_for_main(raw.get("groupWitnesses") or [], main_index)
    restore_earned_mark_buffs(marks, compute_freeze_duty_cycle(
        gem, supports, neutral.stats, neutral.group_witnesses, game_data=gd), neutral, False)
    unearned = {m["name"] for m in marks if not m["enableGlobal1"]}
    return silence(unearned) if unearned else xml_text


def _with_sniper_states(worker, gd, gem, supports, priced):
    """PoB counts Sniper's Mark on every hit. Training weighs the time until the Mark is back, so an import does too.

    Covers standalone Sniper's Mark, hosted Sniper's Mark (Called Shots, Hand of Chayula), AND Rage-priced builds!
    """
    xml_text, ev, dps, duty, rage = priced
    if dps <= 0 or not any(
            (g.gem_name == SNIPER or SNIPER in (g.gems or ())) and g.index != 1
            for g in ev.group_witnesses):
        return priced
    measured = measure_socket_setup(worker, gd, _ImportedLoadout(worker, gd, gem, xml_text).spec, gem, supports, False,
                                    ev.main_skill_name, SNIPER)
    worker.evaluate_xml(xml_text)
    share = min(1., measured[1] / dps * ev.stats.effective_dps / max(1e-9, measured[0].stats.effective_dps)) if measured else 1.
    return xml_text, ev, dps * share, duty * share, dict(rage, dps=dps * share) if rage else rage


def _price_xml_rotation(worker, gd, gem, supports, xml_text, main_index, inspection=None, *, pack=False):
    """Price the build's own rotation, then any granted/hazard/Spark/energy-trigger rotation training prices."""
    quiet = _without_unearned_marks(worker, gd, gem, supports, xml_text, main_index)
    if quiet != xml_text:
        xml_text, inspection = quiet, None
    parsed = _parse_xml_tree_and_skills(xml_text, gd)
    has_grant = any(_pays_with(gd, gem, g) for g in parsed["skill_groups"])
    mtags_l = {str(t).lower() for t in (getattr(gem, "tags", ()) or ())}
    is_hazard_or_trap = bool(
        {"hazard", "trap"} & mtags_l
        or str(gem.name or "").strip().lower() in ("spearfield", "bonespear field")
    )
    is_spark_boss = (not pack) and str(gem.name or "").strip().lower() == "spark"
    from .energy_trigger import HOSTS as _ET_HOSTS
    has_energy_meta = (not pack) and any(
        str(g.get("enabled", "true")).lower() != "false"
        and (h := g.find("Gem")) is not None
        and str(h.get("nameSpec", "")).strip() in _ET_HOSTS
        for g in parsed["skill_groups"]
    )
    if not (has_grant or is_hazard_or_trap or is_spark_boss or has_energy_meta):
        return _with_sniper_states(worker, gd, gem, supports, _price_own_rotation(
            worker, gd, gem, supports, xml_text, main_index, inspection))
    if pack and has_grant:
        from .rotation_optimizer import _solo_pack_config

        level = int(parsed["root"].find("Build").get("level") or 1)
        xml_text, inspection = _upsert_xml_config_inputs(xml_text, _solo_pack_config({}, level, gem.name)), None
    priced = _price_own_rotation(worker, gd, gem, supports, xml_text, main_index, inspection)
    xml_text, ev, dps, duty, rage = priced
    if rage and rage.get("payment"):
        return priced
    from .blade_rotation import alternate_payoffs
    from .trigger_rotation import triggered_stats

    def evaluate(extra, active, *, weapon=None, payoff=None):
        trial = _parse_xml_tree_and_skills(_upsert_xml_config_inputs(xml_text, extra), gd)
        if weapon:
            _wear(trial["root"].find("Items"), weapon)
            trial["root"].find("Build").set("mainSocketGroup", str(payoff))
        for group in trial["skill_groups"]:
            if active and group.find("Gem") is not None and group.find("Gem").get("nameSpec") == active:
                group.set("mainActiveSkill", "2")
                group.set("mainActiveSkillCalcs", "2")
        return EvaluationResult.from_raw(worker.inspect_xml(ET.tostring(trial["root"], encoding="unicode")))

    spec = dict(items=_worn_items(xml_text), skills=_xml_skills_to_payload(parsed["skill_groups"], gd))
    probes = alternate_payoffs(gd, gem, ev, spec, evaluate) if has_grant else None
    stats, note = triggered_stats(gd, gem, ev, evaluate, pack=pack, payoff_probes=probes)
    worker.evaluate_xml(xml_text)
    if not note and stats.effective_dps == ev.stats.effective_dps:
        return priced
    factor = stats.effective_dps / max(1e-9, ev.stats.effective_dps) if ev.stats.effective_dps > 0 else 1.0
    stats = replace(stats, skill_flags=dict(stats.skill_flags, granted_rotation=True))
    return (xml_text, replace(ev, stats=stats), dps * factor, duty,
            dict(rage, dps=rage["dps"] * factor) if rage else rage)


_SUPPORTING_CASTS = ("curse (", "mark (", "warcry (", "empower (", "exposure (", "buff (", "combo (", "pain offering")


def _cast_from_the_other_set(group: GroupWitness) -> bool:
    """A skill that only supports the main one. The exports keep these in the other weapon set, where PoB still counts
    what they do, so the rotation has to pay for their casts as it does in training."""
    return (group.is_curse or group.is_mark or group.warcry_cast_time > 0
            or str(group.label or "").strip().lower().startswith(_SUPPORTING_CASTS))


def _price_own_rotation(worker, gd, gem, supports, xml_text, main_index, inspection=None):
    """Reopen the concrete build and price its own active rotation, including Rage.

    Preserve unrelated config settings. The share code stores representative
    Rage, while damage integrates pre-use states across the paid rotation.
    """
    both_sets = _swaps_weapons(gd, gem)
    from .combat_mechanics import training_verified as _tr_verified
    from .official_credit import allowed as _oc_allowed
    if (
        "incendiaryShotConsumedHeat" in xml_text
        and not (_tr_verified("incendiary_shot_heat_supply") or _oc_allowed("incendiary_shot_heat_supply", "supply"))
    ):
        xml_text = _upsert_xml_config_inputs(xml_text, {"incendiaryShotConsumedHeat": False})
        inspection = None

    def inspect(text, raw=None):
        raw = worker.inspect_xml(text) if raw is None else raw
        ev = EvaluationResult.from_raw(raw)
        if not ev.ok:
            raise ValueError(ev.error or "Could not inspect PoB XML")
        groups = _normalize_witnesses_for_main(raw.get("groupWitnesses") or [], main_index)
        ev.group_witnesses = [g for g in groups if g.weapon_set in (0, ev.active_weapon_set) or both_sets
                              or _cast_from_the_other_set(g)]
        return ev

    base = inspect(xml_text, inspection)
    from .charge_cycle import independent_source, may_spend_frenzy, needs_frenzy
    if (needs_frenzy(gd, gem) or may_spend_frenzy(gd, gem)) and not base.stats.resonance_keystone:
        source = independent_source(base.group_witnesses)
        charges = min(base.stats.frenzy_capacity, source.frenzy_on_parried_consumption) if source else 0
        if charges > 0 and base.stats.removable_frenzy != charges:
            # The verifier's rule: one refill per use, never more. Exports leave the switch off or show a full stock.
            xml_text = _upsert_xml_config_inputs(xml_text, {"useFrenzyCharges": True, "overrideFrenzyCharges": charges})
            base = inspect(xml_text)
    spent = last_skeleton_offerings(base.group_witnesses)
    if spent:
        groups = _parse_xml_tree_and_skills(xml_text, gd)["skill_groups"]
        for group in spent:  # witnesses give the main skill index 1
            index = {1: main_index, main_index: 1}.get(group.index, group.index)
            groups[index - 1].set("enabled", "false")
        xml_text = _replace_xml_skill_groups(xml_text, groups, main_group_idx=main_index)
        base = inspect(xml_text)
    payment = None
    if base.stats.wall_limit:
        from .rotation_payments import REPLAY_CONDITIONS, UnaffordableAction, replay_samples

        paid = evaluate_paid_boss_cycle(gem, supports, base.stats, base.group_witnesses, game_data=gd)
        if paid.shatter_group_index:
            # Keep the actual gear, active weapon set and socket groups. A
            # permanent checkbox cannot stand in for time spent fully broken.
            xml_text = _upsert_xml_config_inputs(xml_text, {k: False for k in REPLAY_CONDITIONS})

            def sample(n, broken):
                return inspect(_upsert_xml_config_inputs(xml_text, {
                    "multiplierRage": n, "conditionEnemyArmourBroken": broken,
                }))

            base = sample(0, False)
            name = next((g.gem_name for g in base.group_witnesses if g.index == paid.shatter_group_index), "")
            from .partner_screen import _eligible
            from .mechanic_primitives import load_verified_interactions

            other = gd.gems_by_name.get(name)
            if other is None or not _eligible(gem, other, load_verified_interactions()):
                raise ValueError("Missing verified wall detonation partner")
            try:
                payment = replay_samples(gd, gem, supports, base, sample)
            except UnaffordableAction as exc:
                raise _PartnerRetry(name, True, True) from exc
            _check_partner_payment(payment, name, payment.get("dps") if payment else None)
            quiet = _without_idle_warcries(xml_text, gd, main_index, base.group_witnesses, payment)
            if quiet:
                return _price_own_rotation(worker, gd, gem, supports, quiet, main_index)

    if not payment and not has_rage(base.stats, base.group_witnesses):
        paid = evaluate_paid_boss_cycle(gem, supports, base.stats, base.group_witnesses, game_data=gd)
        return xml_text, base, paid.realized_paid_dps, paid.duty_cycle_mult, None

    def at_stacks(stacks):
        return _upsert_xml_config_inputs(xml_text, {"multiplierRage": stacks})

    def probe(stacks):
        return inspect(at_stacks(stacks))

    # Do not let an imported maximum set the attack speed, mana throttle
    # or partner selection that anchors the schedule.
    minimum = int(base.stats.minimum_rage)
    curve = RageCurve(gd, gem, supports, base, probe)
    if not payment and int(base.stats.current_rage) != minimum:
        neutral, _ = curve.point(minimum)
        curve = RageCurve(gd, gem, supports, neutral, probe)
    if payment:
        stacks = int(payment["mean_rage"] + 1e-8)
    else:
        result = curve.price()
        stacks = int(result.trace.mean + 1e-8) if result else minimum
    ev, paid = curve.point(stacks)
    if payment:
        if (not paid.shatter_group_index or paid.realized_paid_dps <= 0
                or not any(g.index == paid.shatter_group_index and g.gem_name == payment["partner"]
                           for g in ev.group_witnesses)):
            raise ValueError("Missing linked action at representative Rage")
        result = ContactPrice(payment["dps"] / paid.realized_paid_dps, payment["dps"],
                              payment, paid.shatter_group_index)
    adjusted = at_stacks(stacks)
    # Native inspections change the active build. Restore it for the next
    # fast support/tree pass, even when the representative was cached.
    restored = worker.evaluate_xml(adjusted)
    if (not restored.ok or restored.main_skill_name != base.main_skill_name
            or restored.active_weapon_set != base.active_weapon_set or int(restored.stats.current_rage) != stacks):
        raise ValueError("Could not verify the representative Rage configuration")
    dps = result.dps if result else paid.realized_paid_dps
    duty = paid.duty_cycle_mult * dps / paid.realized_paid_dps if paid.realized_paid_dps else 1.0
    summary = result.summary() if result else {"mean": minimum, "dps": dps}
    # The internal rotation always uses index 1. Report the XML's actual
    # socket groups so each spender is identified correctly on an import.
    if main_index != 1 and result:
        original = {"1": str(main_index), str(main_index): "1"}
        summary["bonus_by_group"] = {
            original.get(index, index): uptime for index, uptime in summary["bonus_by_group"].items()
        }
    return adjusted, ev, dps, duty, summary


def _classify_opt_skill_role(
    label: str,
    lead_name: str,
    *,
    is_main: bool,
    spirit_names_low: set[str],
    include_in_full_dps: bool = False,
    partner_names_low: set[str] | None = None,
) -> str:
    """Classify an optimized PoB2 skill group into canonical leveling-roadmap roles."""
    lbl_low = (label or "").strip().lower()
    lead_low = (lead_name or "").strip().lower()
    if is_main:
        return "main"
    if lead_low and lead_low in spirit_names_low:
        return "spirit"
    if lbl_low.startswith(("set-2 clear", "clear")):
        return "clear"
    if lbl_low.startswith("co-dps"):
        return "co_dps"
    if lbl_low.startswith(("combo", "charge generator")):
        return "combo"
    if include_in_full_dps:
        return "co_dps"
    if ("[" in lbl_low and "]" in lbl_low) or (partner_names_low and lead_low in partner_names_low):
        return "combo"
    if lbl_low.startswith(("curse", "passive aura (blasphemy")):
        return "curse"
    if lbl_low.startswith("mark"):
        return "mark"
    if lbl_low.startswith(("empower", "amplifier", "warcry", "buff", "boss payoff", "exposure", "pain offering")):
        return "empower"
    if lbl_low.startswith("trigger activator"):
        return "trigger"
    return "utility"


def _set_main_gem_stat_set_index(xml_text: str, main_group_idx: int, stat_set_idx: int) -> str:
    """Return a copy of `xml_text` with the main socket group's active gem statSetIndex updated."""
    try:
        root = ET.fromstring(xml_text)
        skills_el = root.find("Skills")
        if skills_el is None:
            return xml_text
        active_set = skills_el.attrib.get("activeSkillSet", "1")
        skill_sets = skills_el.findall("SkillSet")
        chosen = next((s for s in skill_sets if s.attrib.get("id") == active_set), skill_sets[0] if skill_sets else skills_el)
        groups = chosen.findall("Skill")
        if not (1 <= main_group_idx <= len(groups)):
            return xml_text
        grp = groups[main_group_idx - 1]
        mas = int(grp.attrib.get("mainActiveSkill", "1") or "1")
        active_gems = [
            g for g in grp.findall("Gem")
            if str(g.attrib.get("enabled", "true")).lower() != "false"
            and not str(g.attrib.get("skillId", "")).startswith("Support")
            and "SupportGem" not in str(g.attrib.get("gemId", ""))
        ]
        if not active_gems:
            return xml_text
        target = active_gems[min(max(0, mas - 1), len(active_gems) - 1)]
        target.attrib["statSetIndex"] = str(stat_set_idx)
        target.attrib["statSetIndexCalcs"] = str(stat_set_idx)
        found_ss = False
        found_ssc = False
        for ch in list(target):
            if ch.tag == "StatSetIndex":
                ch.attrib["index"] = str(stat_set_idx)
                found_ss = True
            elif ch.tag == "StatSetCalcsIndex":
                ch.attrib["index"] = str(stat_set_idx)
                found_ssc = True
        sk_id = str(target.attrib.get("skillId", "") or "").strip()
        if sk_id:
            if not found_ss:
                ET.SubElement(target, "StatSetIndex", {"grantedEffect": sk_id, "index": str(stat_set_idx)})
            if not found_ssc:
                ET.SubElement(target, "StatSetCalcsIndex", {"grantedEffect": sk_id, "index": str(stat_set_idx)})
        return ET.tostring(root, encoding="unicode")
    except Exception:
        return xml_text


def _replace_amulet_anoint_in_xml(xml_text: str, amulet_id: str, notable_name: str) -> str:
    """Return a copy of `xml_text` with the equipped Amulet's anoint set to `Allocates notable_name`."""
    import re as _re

    root = ET.fromstring(xml_text)
    items_el = root.find("Items")
    if items_el is None:
        return xml_text
    for item_el in items_el.findall("Item"):
        if item_el.attrib.get("id") == amulet_id:
            txt = item_el.text or ""
            alloc_pat = _re.compile(r"(?im)^([ \t]*(?:\{[^}]*\})*[ \t]*)Allocates[ \t]+[^\r\n]+$")
            if alloc_pat.search(txt):
                item_el.text = alloc_pat.sub(rf"\g<1>Allocates {notable_name}", txt, count=1)
            else:
                imp_pat = _re.compile(r"(?im)^([ \t]*Implicits:[ \t]*)(\d+)[ \t]*$")
                m_imp = imp_pat.search(txt)
                if m_imp:
                    new_n = int(m_imp.group(2)) + 1
                    item_el.text = imp_pat.sub(
                        f"{m_imp.group(1)}{new_n}\nAllocates {notable_name}",
                        txt,
                        count=1,
                    )
                else:
                    item_el.text = txt.rstrip() + f"\nAllocates {notable_name}\n"
            break
    return ET.tostring(root, encoding="unicode")


def _replace_support_in_xml(
    xml_text: str,
    group_idx: int,
    support_pos: int,
    new_gem: GemInfo,
    main_skill_name: str,
    gd: GameData,
) -> str:
    """Return a copy of `xml_text` with one support gem replaced cleanly by `new_gem`."""
    parsed = _parse_xml_tree_and_skills(xml_text, gd)
    groups = parsed["skill_groups"]
    if not (0 <= group_idx < len(groups)):
        return xml_text
    _, _, _, supports = _find_main_skill_group(groups, group_idx + 1, main_skill_name, gd)
    if not (0 <= support_pos < len(supports)):
        return xml_text
    sup_el = supports[support_pos]
    sup_el.attrib["nameSpec"] = new_gem.name
    if new_gem.id:
        sup_el.attrib["gemId"] = new_gem.id
    else:
        sup_el.attrib.pop("gemId", None)
    if new_gem.granted_effect_id:
        sup_el.attrib["skillId"] = new_gem.granted_effect_id
    else:
        sup_el.attrib.pop("skillId", None)
    sup_el.attrib.pop("variantId", None)
    return ET.tostring(parsed["root"], encoding="unicode")


def _export_entry_to_xml(
    worker: PoBWorker,
    gd: GameData,
    econ: EconomySnapshot,
    entry: ArchiveEntry,
    budget_name: str,
    one_button: bool,
) -> tuple[str, str]:
    """Reconstruct full Desktop-parity PoB2 XML + `.build` JSON from an `ArchiveEntry`."""
    tier_cfg = _resolve_tier_with_level(
        BUDGET_TIERS.get(budget_name, BUDGET_TIERS["endgame"]),
        entry.character_level or None,
    )
    cls = gd.find_class(entry.class_id)
    asc = gd.find_ascendancy(cls, entry.ascendancy_name)
    gem = gd.find_gem(entry.main_skill)
    sup_gems = [gd.gems_by_name[n] for n in entry.supports if n in gd.gems_by_name]
    sp_gems = [gd.gems_by_name[n] for n in entry.spirit_gems if n in gd.gems_by_name]
    is_1b = bool(one_button or entry.one_button)
    combo_pair = get_synergy_graph(gd).resolve_combo_partner(gem, one_button=is_1b)
    init_spirit = 150 if tier_cfg.rare_tier in ("super_budget", "ssf", "starter") else 190
    spec, gear, _rs, _gs = _reconstruct_spec_and_gear(
        gd, econ, entry, budget_name, is_1b,
        eval_stats=None, include_exports=False, max_spirit=init_spirit,
    )
    all_nodes = list(dict.fromkeys([*entry.main_nodes, *entry.weapon_set2_nodes, *entry.ascendancy_nodes]))
    mc = int(spec["skills"][0]["gems"][0].get("count", 1)) if spec.get("skills") and spec["skills"][0].get("gems") else 1
    ev1 = worker.evaluate_spec(spec)
    if gear.equipped_uniques and ev1.ok:
        u_slots = {str(u.get("slot", "")) for u in gear.equipped_uniques}
        spec, ev1 = rebalance_spec_for_uniques(worker, spec, ev1, u_slots, tier_cfg.target_min_ele_res)
        gear.items = list(spec.get("items") or gear.items)

    if ev1.ok and ev1.stats.spirit > 0:
        live_spirit = int(round(ev1.stats.spirit))
        if live_spirit != init_spirit:
            spec_sp, _g_sp, _rs_sp, _gs_sp = _reconstruct_spec_and_gear(
                gd, econ, entry, budget_name, is_1b,
                eval_stats=ev1.stats, include_exports=False, max_spirit=live_spirit,
            )
            old_lbls = [str(g.get("label", "")) for g in spec.get("skills", [])]
            new_lbls = [str(g.get("label", "")) for g in spec_sp.get("skills", [])]
            if new_lbls != old_lbls:
                spec["skills"] = spec_sp["skills"]
                ev_sp = worker.evaluate_spec(spec)
                if ev_sp.ok:
                    ev1 = ev_sp

    if ev1.ok:
        if "totem" in gem.tags:
            tot_lim = resolve_totem_limit(gd, gem, ev1.stats, all_nodes, sp_gems, spec.get("skills", [])[1:], items=spec.get("items"))
            if tot_lim != mc and spec.get("skills") and spec["skills"][0].get("gems"):
                mc = tot_lim
                set_main_skill_count(spec, mc, game_data=gd)
                ev_tot = worker.evaluate_spec(spec)
                if ev_tot.ok:
                    ev1 = ev_tot
        if "minion" in gem.tags and gem.spirit_cost > 0:
            mc = _solve_exact_minion_count(worker, spec)
            set_main_skill_count(spec, mc, game_data=gd)
            ev_min = worker.evaluate_spec(spec)
            if ev_min.ok:
                ev1 = ev_min
        if leaves_spirit_to_an_army(gem):
            _army_cnt, ev_army = solve_companion_minion_army_count(worker, spec)
            if ev_army is not None and ev_army.ok:
                ev1 = ev_army

    if ev1.ok:
        ws_map_p1 = spec.get("weaponSets") or None
        rep_attr, rep_ev = repair_attribute_choices(
            worker, gd, cls, asc, gem, list(entry.main_nodes), list(entry.ascendancy_nodes),
            current_choices=spec.get("attributeChoices"), eval_result=ev1,
            weapon_sets=ws_map_p1, active_weapon_set=1,
            stat_axis=str(getattr(entry, "stat_axis", "") or ""),
        )
        if rep_ev.ok:
            spec["attributeChoices"] = rep_attr
            ev1 = rep_ev
        spec, ev1, _ = fit_off_attribute_gem_levels(worker, gd, spec, ev1)

    spec["config"] = infer_earned_config(
        HONEST_BOSS_CONFIG, gem, sp_gems, spec.get("skills", [])[1:],
        eval_stats=ev1.stats if ev1.ok else None, main_count=mc,
        one_button=is_1b, combo_pair=combo_pair, supports=sup_gems, gear=gear,
    )
    if is_1b:
        for grp in spec.get("skills") or ():
            if isinstance(grp, dict):
                grp["oneButton"] = True
    sync_main_skill_stat_set(spec, gem, gear.offense_profile, game_data=gd)
    spec["includeExports"] = True
    ev_final = worker.evaluate_spec(spec)
    if not ev_final.ok or not ev_final.pob_xml:
        raise RuntimeError(ev_final.error or "Failed to export optimized PoB2 XML.")
    return ev_final.pob_xml, (ev_final.poe2_build_json or "")


def _focused_candidate(worker, gd, econ, cache_dir, cls, asc, gem, budget, playstyle,
                       level, iterations, episodes, workers, seed, emit, cancelled, *, experimental=False):
    """Run the trainer against one host without inheriting scores or publishing results.

    A single optimizer probe uses the package lane of hybrid discovery. Longer
    native searches allocate time across the normal hybrid lanes.
    """
    from .discovery_scheduler import isolated_cache

    best = None
    completed = 0

    def selection_fitness(entry):
        if experimental and getattr(entry, "experimental_rules", ()) and entry.experimental_fitness is not None:
            return entry.experimental_fitness
        return entry.fitness

    def capture(entry, spec):
        nonlocal best, completed
        completed += 1
        if not spec or not entry.verified or (playstyle == "hardcore" and not entry.hc_stress_passed):
            return
        if (entry.main_skill, entry.ascendancy_name) != (gem.name, asc.name):
            return
        if best is None or selection_fitness(entry) > selection_fitness(best[0]):
            best = entry, spec

    class Stop:
        def is_set(self):
            return bool(cancelled and cancelled())

    policy = "packages" if episodes == 1 else "hybrid"
    with tempfile.TemporaryDirectory(prefix="meta_focused_") as tmp:
        root = Path(tmp)
        local = isolated_cache(Path(cache_dir), root / "cache")
        train_on_simulator(
            gd, econ, episodes=episodes, top_n=0, tree_iterations=iterations,
            budget_name=budget, class_filter=cls.name, ascendancy_filter=asc.name,
            skill_filter=gem.name, all_skills=True, workers=workers, playstyle=playstyle,
            char_level_override=level, cache_dir=local, archive_path=root / "focused.json",
            experience_path=root / "experience.jsonl", out_dir=root / "output",
            search_policy=policy, rng_seed=seed, candidate_cb=capture, cancel_event=Stop(),
            **({"experimental_search": True} if experimental else {}),
            progress_cb=lambda i, total, msg: emit(f"Trainer {i}/{total} · {msg}"),
        )
    info = dict(episodes=completed, policy=policy, selected=False)
    if Stop().is_set() or best is None:
        return None, dict(info, status="cancelled" if Stop().is_set() else "unverified")
    entry, spec = best
    # Export the exact paid loadout. Reconstructing from the archive summary
    # could replace its partner, skill links or equipped items.
    ev = worker.evaluate_spec(dict(spec, includeExports=True))
    if not ev.ok or not ev.pob_xml or ev.stats.disabled_item_slots:
        return None, dict(info, status="unverified")
    return ev.pob_xml, dict(info, status="experimental" if experimental else "verified", fitness=entry.fitness,
                            partner=entry.combo_partner, dps=entry.effective_dps)


def _research_comparison(simulate, finalists, *, trainer_status):
    """Replay the same encounters under explicit hypotheses, without mutating official scores."""
    from .research_search import ASSUMPTIONS, experiment

    rows = []
    for source, evaluation, calculation, official in finalists:
        if official is None:
            official = simulate(evaluation, **LIST_FIGHTS).combined_sim_score
        verified = joint_fitness(calculation, official)
        with experiment() as applied:
            trial = simulate(evaluation, **LIST_FIGHTS)
        rules = sorted(applied)
        estimate = joint_fitness(calculation, trial.combined_sim_score) if rules else verified
        rows.append(dict(source=source, verified_fitness=verified, experimental_fitness=estimate, rules=rules))
    # Prefer the official result on an exact tie. A separate candidate never
    # replaces the XML used by Save, Optimize Deeper or the verified score.
    selected = max(rows, key=lambda row: (row["experimental_fitness"], row["source"] == "optimized"))
    applied_ids = sorted({rule for row in rows for rule in row["rules"]})
    return dict(status="compared" if applied_ids else "no_assumptions", rows=rows,
                assumptions={rule: ASSUMPTIONS[rule] for rule in applied_ids},
                selected=selected["source"] if applied_ids else None, trainer_status=trainer_status)


def optimizer_probe(worker, gd, job):
    """Run a single independent XML evaluation on a separate PoB instance."""
    if job["kind"] == "anoint":
        if not worker.evaluate_xml(job["xml"]).ok:
            return None
        return _anoint_scores(worker, job)
    if job["kind"] == "eval":
        return {"ev": asdict(worker.evaluate_xml(job["xml"]))}
    if job["kind"] != "price":
        raise ValueError("Unknown optimizer probe")
    gem = gd.gems_by_name[job["skill"]]
    supports = [gd.support_gems_by_name.get(name) or gd.gems_by_name.get(name)
                for name in job["supports"]]
    xml, ev, dps, duty, summary = _price_xml_rotation(
        worker, gd, gem, [g for g in supports if g and g.is_support], job["xml"], 1)
    return dict(xml=xml, ev=asdict(ev), dps=dps, duty=duty, summary=summary)


def _anoint_scores(worker, job):
    return worker.score_passive_nodes(node_ids=job["ids"], include_allocated=False,
                                      include_keystones=False, fast=True)


def _anoint_scan(worker, xml, ids, lanes):
    def local(job):
        return _anoint_scores(worker, job)

    full = dict(kind="anoint", xml=xml, ids=ids)
    if lanes < 2 or len(ids) < 60:
        return local(full)
    size = (len(ids) + lanes - 1) // lanes
    jobs = [dict(full, ids=ids[i:i + size]) for i in range(0, len(ids), size)]
    parts = yield from _ordered_probes(jobs, local, True)
    if not all(part.get("ok") for part in parts):
        return local(full)
    return {"ok": True, "scores": {k: v for part in parts for k, v in part["scores"].items()}}


def _probe_evaluation(data):
    def witness(row):
        return GroupWitness(**{**row, "nested_hazards": [witness(x) for x in row["nested_hazards"]]})

    stats = BuildStats(**data["stats"])
    stats.augment_limit_warnings = tuple(stats.augment_limit_warnings)
    return EvaluationResult(**{**data, "stats": stats,
                               "group_witnesses": [witness(x) for x in data["group_witnesses"]]})


def _ordered_probes(jobs, local, parallel):
    """Schedule a prefix remotely, run the rest locally, then restore input order.

    Each job is a standalone XML snapshot. A failed remote item runs locally.
    No dependent choices are made until every candidate has been resolved.
    """
    count = 0
    if parallel and len(jobs) > 1:
        count = (yield {"batch": jobs}) or 0
    tail = [local(job) for job in jobs[count:]]
    if not count:
        return tail
    replies = (yield {"collect": True}) or []
    head = []
    for index, job in enumerate(jobs[:count]):
        try:
            item = replies[index]
            if job["kind"] == "anoint":
                if not item or not item.get("ok") or not isinstance(item.get("scores"), dict):
                    raise ValueError("Incomplete anoint scan")
                head.append(item)
                continue
            ev = _probe_evaluation(item["ev"])
            value = ev if job["kind"] == "eval" else (
                item["xml"], ev, item["dps"], item["duty"], item["summary"])
        except (IndexError, TypeError, KeyError, ValueError):
            value = local(job)
        head.append(value)
    return head + tail


def _synchronous_optimizer(steps):
    """Keep the normal API synchronous. Decline any offer to offload a job."""
    @wraps(steps)
    def run(*args, **kwargs):
        iterator = steps(*args, **kwargs)
        try:
            while True:
                next(iterator)
        except StopIteration as done:
            return done.value
    return run


@_synchronous_optimizer
def optimize_pob_xml(
    source: str,
    *,
    mode: str = "keep_gear",
    playstyle: str = "softcore",
    budget_name: str = "endgame",
    tree_iterations: int = 30,
    optimize_supports: bool = True,
    optimize_tree: bool = True,
    optimize_anoint: bool = True,
    optimize_skill_kit: bool = False,
    optimize_gear: bool = False,
    build_leveling: bool = False,
    unlock_keystones_ascendancy: bool = False,
    use_node_power: bool = False,
    two_round: bool = False,
    respec_penalty: float = 0.0,
    rng_seed: int | None = None,
    override_main_skill: str | None = None,
    override_ascendancy: str | None = None,
    auto_fill_missing: bool = True,
    full_episodes: int = 60,
    search_policy: str = "current",
    compare_experimental: bool = False,
    workers: int = 4,
    game_data: GameData | None = None,
    economy: EconomySnapshot | None = None,
    cache_dir: Path = CACHE_DIR,
    progress_cb: Callable[[str], None] | None = None,
    step_cb: Callable[[dict[str, Any]], None] | None = None,
    cancel_fn: Callable[[], bool] | None = None,
    worker: PoBWorker | None = None,
    backend: str = "auto",
) -> dict[str, Any]:
    """Optimize an external or generated PoB2 build and return a side-by-side comparison."""
    t0 = time.perf_counter()
    eff_mode = "full_upgrade" if str(mode).strip().lower() == "full_upgrade" else "keep_gear"
    eff_ps = normalize_playstyle(playstyle)
    eff_budget = budget_name if budget_name in BUDGET_TIERS else "endgame"
    tier = BUDGET_TIERS[eff_budget]
    gd = game_data or load_game_data(cache_dir, auto_extract=True)
    econ = economy or load_economy_snapshot(allow_network=False)

    def _emit(msg: str) -> None:
        if progress_cb:
            progress_cb(msg)

    _emit("Decoding & evaluating original PoB2 build...")
    # Neutralize stale inputs and implicit PoB2 defaults before scoring either side.
    orig_xml = _upsert_xml_config_inputs(
        load_xml_or_code(source),
        {
            "purpleFlameStacks": 0,
            "multiplierDarkWhisper": 0,
            "demonFormStacks": 0,
            "inDemonForm": False,
            "Unbound": False,
            "conditionInfusionConsumedRecently": False,
            "conditionHaveFireInfusion": False,
            "conditionCollectedFireInfusionInPast8Sec": False,
            "firestormFireInfused": False,
            "conditionEnemyAlwaysDecayed": False,
            "decayInflictedPerSecond": 0,
            "decayConsumed": 0,
            "heraldOfChayulaDecay": 0,
            "pustuleDamageTaken": 0,
        },
    )
    auto_filled_notes: list[str] = []

    # poe.ninja exports set all 9 permanent endgame campaign quest flags (Spirit +100, Ele Res +10%,
    # Life/Mana) to boolean="false". For Lv 65+ endgame characters where EVERY campaign quest flag is
    # explicitly false (0 true), restore the 9 permanent campaign quest rewards so Spirit & Resists are accurate.
    try:
        _q_root = ET.fromstring(orig_xml)
        _q_build = _q_root.find("Build")
        _q_lvl = int((_q_build.attrib.get("level") or "1") if _q_build is not None else "1")
        if _q_lvl >= 65:
            _q_cfg = _q_root.find("Config")
            if _q_cfg is not None:
                _q_active_id = _q_cfg.attrib.get("activeConfigSet", "1")
                _q_sets = _q_cfg.findall("ConfigSet")
                _q_cset = next((cs for cs in _q_sets if cs.attrib.get("id") == _q_active_id), _q_sets[0] if _q_sets else _q_cfg)
                _q_inputs = [
                    inp for inp in _q_cset.findall("Input")
                    if str(inp.attrib.get("name", "")).startswith("quest") and "boolean" in inp.attrib
                ]
                _q_false = [inp for inp in _q_inputs if str(inp.attrib.get("boolean", "")).lower() == "false"]
                _q_true = [inp for inp in _q_inputs if str(inp.attrib.get("boolean", "")).lower() == "true"]
                if len(_q_false) >= 6 and len(_q_true) == 0:
                    for inp in _q_false:
                        inp.attrib["boolean"] = "true"
                    orig_xml = ET.tostring(_q_root, encoding="unicode")
                    auto_filled_notes.append("Enabled standard Endgame Campaign Quest Rewards (+100 Spirit, +10% Ele Resists) omitted by character export")
    except Exception:
        pass

    orig_xml, charged = _full_charge_xml(orig_xml, gd)
    if charged:
        auto_filled_notes.append(f"Priced {', '.join(dict.fromkeys(charged))}, because the import leaves the number empty")
    orig_parsed = _parse_xml_tree_and_skills(orig_xml, gd)

    # If the user explicitly locked a Target Main Skill that exists in the imported PoB2 XML,
    # switch `<Build mainSocketGroup>` to that exact group BEFORE baseline evaluation!
    if eff_mode == "keep_gear" and (override_main_skill or "").strip() and orig_parsed["enabled_skill_count"] > 0:
        sw_xml_ov, sw_gem_ov, sw_idx_ov = _switch_xml_to_target_skill(orig_xml, override_main_skill.strip(), gd)
        if sw_idx_ov > 0 and sw_xml_ov != orig_xml:
            orig_xml = sw_xml_ov
            orig_parsed = _parse_xml_tree_and_skills(orig_xml, gd)
            auto_filled_notes.append(f"Locked target skill: {sw_gem_ov} (Group #{sw_idx_ov})")

    bound_xml = _bind_worn_pair_xml(orig_xml, gd) if orig_parsed["enabled_skill_count"] > 0 else orig_xml
    bound_xml = _join_granted_xml(bound_xml, gd)
    if bound_xml != orig_xml:
        orig_xml = bound_xml
        orig_parsed = _parse_xml_tree_and_skills(orig_xml, gd)

    # Auto-enable `conditionHaveTotem` when a build runs a paid active Totem skill (e.g. Shockwave Totem,
    # Ballista, Dark Effigy, or Spirit-funded Ancestral Bond conditional totem) alongside "while you have a Totem"
    # notables or Warbringer totem ascendancies. Never grant from unpaid secondary Spell Totem / AWT.
    try:
        from . import totem_placement as _tp
        _alloc_node_names = {
            str(gd.nodes.get(nid, {}).get("name", "")).strip().lower()
            for nid in (*orig_parsed["active_main_nodes"], *orig_parsed["asc_nodes"])
        }
        _has_ancestral_bond = "ancestral bond" in _alloc_node_names

        def _is_paid_xml_totem_gem(ge: ET.Element) -> bool:
            raw_n = str(ge.attrib.get("nameSpec", "") or "").strip()
            low_n = raw_n.lower()
            if not any(tk in low_n for tk in ("totem", "ballista", "dark effigy")):
                return False
            gobj = gd.gems_by_name.get(raw_n) or next((g for k, g in gd.gems_by_name.items() if k.lower() == low_n), None)
            if gobj is not None and gobj.is_support:
                return False
            cond_part = _tp.conditional_totem_part(low_n)
            if cond_part is not None:
                return _has_ancestral_bond and _tp.allowed(_tp.RULE, cond_part, actor=raw_n)
            return True

        _has_totem_skill = any(
            _is_paid_xml_totem_gem(ge)
            for sg in orig_parsed["skill_groups"]
            if str(sg.attrib.get("enabled", "true")).lower() != "false"
            for ge in sg.findall("Gem")
            if str(ge.attrib.get("enabled", "true")).lower() != "false"
        )
        if _has_totem_skill:
            _has_totem_node = any(
                "while you have a totem" in " ".join(str(s) for s in (gd.nodes.get(nid, {}).get("stats") or ())).lower()
                or str(gd.nodes.get(nid, {}).get("name", "")).lower() in ("answered call", "wooden wall")
                for nid in (*orig_parsed["active_main_nodes"], *orig_parsed["asc_nodes"])
            )
            if _has_totem_node:
                _t_root = ET.fromstring(orig_xml)
                _t_cfg = _t_root.find("Config")
                if _t_cfg is not None:
                    _t_aid = _t_cfg.attrib.get("activeConfigSet", "1")
                    _t_sets = _t_cfg.findall("ConfigSet")
                    _t_cset = next((cs for cs in _t_sets if cs.attrib.get("id") == _t_aid), _t_sets[0] if _t_sets else _t_cfg)
                    if not any(inp.attrib.get("name") == "conditionHaveTotem" for inp in _t_cset.findall("Input")):
                        ET.SubElement(_t_cset, "Input", {"name": "conditionHaveTotem", "boolean": "true"})
                        orig_xml = ET.tostring(_t_root, encoding="unicode")
                        auto_filled_notes.append("Enabled 'Have a Totem' config (active Totem skill + Totem notables detected)")
    except Exception:
        pass

    owns_worker = worker is None
    w = worker if worker is not None else PoBWorker()
    try:
        if hasattr(w, "inspect_xml"):
            insp_orig = w.inspect_xml(orig_xml)
            ev_orig = EvaluationResult.from_raw(insp_orig)
        else:
            ev_orig = w.evaluate_xml(orig_xml)
            insp_orig = {}
        if not ev_orig.ok:
            return {"ok": False, "error": f"Original PoB2 evaluation failed: {ev_orig.error}"}
        # Auto-correct streamer PoB2 exports saved while viewing a Curse / Herald / Travel / Orb / Punch group!
        if eff_mode == "keep_gear" and not (override_main_skill or "").strip() and orig_parsed["enabled_skill_count"] > 1:
            sw_xml, sw_note = _auto_select_primary_dps_group(orig_xml, orig_parsed, ev_orig, insp_orig, gd)
            if sw_xml != orig_xml:
                sw_xml = _join_granted_xml(sw_xml, gd)
                insp_sw = w.inspect_xml(sw_xml)
                ev_sw = EvaluationResult.from_raw(insp_sw)
                if ev_sw.ok:
                    orig_xml = sw_xml
                    ev_orig = ev_sw
                    orig_parsed = _parse_xml_tree_and_skills(orig_xml, gd)
                    insp_orig = insp_sw
                    if sw_note:
                        auto_filled_notes.append(sw_note)
        # Resolve multi-statSet skills whose default statSet 1 has `base_deal_no_damage` (e.g. Tempest Bell Impact = statSet 2),
        # while NEVER auto-flipping conditional Shockwave / Ice-Crystal reservation spawners (`Hollow Focus`, `Midnight Zenith`, `Molten Forge`).
        _main_name_ss_low = str(ev_orig.main_skill_name or "").strip().lower()
        if (
            eff_mode == "keep_gear"
            and ev_orig.stats.effective_dps <= 1.0
            and orig_parsed["enabled_skill_count"] > 0
            and _main_name_ss_low not in ("hollow focus", "midnight zenith", "molten forge")
        ):
            best_ss_xml = None
            best_ss_ev = ev_orig
            for _ss_idx in (2, 3):
                _cand_ss_xml = _set_main_gem_stat_set_index(orig_xml, orig_parsed["main_group_idx"], _ss_idx)
                if _cand_ss_xml == orig_xml:
                    continue
                _ev_ss = w.evaluate_xml(_cand_ss_xml)
                if _ev_ss.ok and _ev_ss.stats.effective_dps > best_ss_ev.stats.effective_dps + 1.0:
                    best_ss_xml = _cand_ss_xml
                    best_ss_ev = _ev_ss
            if best_ss_xml is not None:
                orig_xml = best_ss_xml
                ev_orig = best_ss_ev
                orig_parsed = _parse_xml_tree_and_skills(orig_xml, gd)
                insp_orig = w.inspect_xml(orig_xml)
                auto_filled_notes.append(f"Switched main skill to its damaging calculation part ({ev_orig.main_skill_name})")
            else:
                # Re-sync worker back to orig_xml after probing
                ev_orig = w.evaluate_xml(orig_xml)
        if eff_mode == "keep_gear" and orig_parsed["enabled_skill_count"] > 0:
            part_xml, ev_orig, part_note = _earned_part(w, gd, orig_xml, ev_orig)
            if part_note:
                orig_xml = part_xml
                orig_parsed = _parse_xml_tree_and_skills(orig_xml, gd)
                insp_orig = w.inspect_xml(orig_xml)
                ev_orig = EvaluationResult.from_raw(insp_orig)
                auto_filled_notes.append(part_note)
        orig_lists = _extract_inspection_lists(insp_orig, gd)

        # Resolve Class, Ascendancy, and detect missing skills / gear / ascendancy
        cls = next((c for c in gd.classes.values() if c.name.lower() == ev_orig.class_name.lower()), None)
        if cls is None:
            return {"ok": False, "error": f"Unknown PoE2 class '{ev_orig.class_name}' in imported PoB2."}

        missing_skills = orig_parsed["enabled_skill_count"] == 0
        missing_gear = orig_parsed["equipped_item_count"] == 0
        missing_asc = orig_parsed["spent_asc_points"] == 0 or ev_orig.ascendancy_name.strip().lower() in ("", "none")

        if eff_mode == "keep_gear" and missing_skills and not (override_main_skill or "").strip():
            asc_names = [a.name for a in cls.ascendancies]
            suggested_skill = _suggest_skill_from_title(orig_parsed.get("spec_title", ""), gd)
            suggested_asc = (
                ev_orig.ascendancy_name
                if ev_orig.ascendancy_name and ev_orig.ascendancy_name.strip().lower() != "none"
                else (asc_names[0] if asc_names else "")
            )
            parts_txt = "0 skill gems and 0 equipped items" if missing_gear else "0 skill gems"
            return {
                "ok": False,
                "needs_setup": True,
                "missing": {"skills": True, "gear": missing_gear, "ascendancy": missing_asc},
                "class_name": cls.name,
                "level": int(ev_orig.character_level or 85),
                "spec_title": orig_parsed.get("spec_title", ""),
                "ascendancies": asc_names,
                "suggested_skill": suggested_skill,
                "suggested_ascendancy": suggested_asc,
                "error": (
                    f"This PoB2 export only contains a passive tree ({parts_txt}). "
                    f"Pick a Main Skill & Ascendancy below and M.E.T.A. will auto-fill budget gear, supports, Spirit gems & ascendancy for you!"
                ),
            }

        asc = None
        if override_ascendancy:
            asc = next((a for a in cls.ascendancies if a.name.lower() == override_ascendancy.strip().lower()), None)
        if asc is None:
            asc = next((a for a in cls.ascendancies if a.name.lower() == ev_orig.ascendancy_name.lower()), None)
        if asc is None and cls.ascendancies:
            asc = cls.ascendancies[0]
        if asc is None:
            return {"ok": False, "error": f"Could not resolve ascendancy for class '{cls.name}'."}

        main_gem = None
        if override_main_skill:
            ov_s = override_main_skill.strip()
            main_gem = gd.gems_by_name.get(ov_s) or next((g for g in gd.active_gems if g.name.lower() == ov_s.lower()), None)
        if main_gem is None:
            main_gem = gd.gems_by_name.get(ev_orig.main_skill_name)
        if main_gem is None:
            low = ev_orig.main_skill_name.strip().lower()
            main_gem = next((g for g in gd.active_gems if g.name.lower() == low), None)
        if main_gem is None:
            # Resolve directly from the active main socket group FIRST (by nameSpec OR gemId, e.g. SkillGemSummonBeast).
            # In keep_gear mode, do NOT hijack main_gem to another socket group if main_group_idx already has an active gem!
            s_groups = orig_parsed["skill_groups"]
            m_idx = orig_parsed["main_group_idx"]
            gems_by_id = {g.id: g for g in gd.active_gems if g.id}
            main_grp_has_active = False
            if 1 <= m_idx <= len(s_groups):
                m_grp = s_groups[m_idx - 1]
                for g_el in m_grp.findall("Gem"):
                    if str(g_el.attrib.get("enabled", "true")).lower() == "false":
                        continue
                    ns = str(g_el.attrib.get("nameSpec", "") or "").strip()
                    gid = str(g_el.attrib.get("gemId", "") or "").strip()
                    gi = (
                        gd.gems_by_name.get(ns)
                        or next((g for g in gd.active_gems if g.name.lower() == ns.lower()), None)
                        or (gems_by_id.get(gid) if gid else None)
                    )
                    if gi is not None and not gi.is_support:
                        main_gem = gi
                        break
                    if ns and (gd.support_gems_by_name.get(ns) is None):
                        main_grp_has_active = True
            if main_gem is None and not (eff_mode == "keep_gear" and main_grp_has_active):
                for idx, grp in enumerate(s_groups):
                    if idx == m_idx - 1 or str(grp.attrib.get("enabled", "true")).lower() == "false":
                        continue
                    for g_el in grp.findall("Gem"):
                        if str(g_el.attrib.get("enabled", "true")).lower() == "false":
                            continue
                        ns = str(g_el.attrib.get("nameSpec", "") or "").strip()
                        gi = gd.gems_by_name.get(ns) or next((g for g in gd.active_gems if g.name.lower() == ns.lower()), None)
                        if gi is not None and not gi.is_support:
                            main_gem = gi
                            break
                    if main_gem is not None:
                        break
        if main_gem is None:
            # Final prefix fallback (e.g. "Skeletal Sniper Minion" -> "Skeletal Sniper")
            low = ev_orig.main_skill_name.strip().lower()
            prefix_hits = [g for g in gd.active_gems if low.startswith(g.name.lower() + " ")]
            if prefix_hits:
                main_gem = max(prefix_hits, key=lambda g: len(g.name))
        if main_gem is None and eff_mode == "keep_gear":
            # Support item-granted, weapon-default, unarmed (e.g. "Punch" / Hollow Palm),
            # and ascendancy-granted skills directly in keep_gear mode via a synthetic GemInfo.
            sk_name = (ev_orig.main_skill_name or "").strip() or "Main Skill"
            sk_low = sk_name.lower()
            inferred_tags: list[str] = []
            if any(k in sk_low for k in ("minion", "skeletal", "zombie", "spectre", "hound", "companion", "spirit")):
                inferred_tags.extend(["minion", "spell"])
            elif any(k in sk_low for k in ("bolt", "nova", "blast", "storm", "curse", "mark", "orb", "flame", "fire", "ice", "cold", "lightning", "chaos", "spark", "arc", "comet")):
                inferred_tags.extend(["spell", "projectile"])
            else:
                inferred_tags.extend(["attack", "melee"])
            if "fire" in sk_low or "flame" in sk_low or "ignite" in sk_low:
                inferred_tags.append("fire")
            if "cold" in sk_low or "ice" in sk_low or "frost" in sk_low:
                inferred_tags.append("cold")
            if "lightning" in sk_low or "shock" in sk_low or "storm" in sk_low:
                inferred_tags.append("lightning")
            if "chaos" in sk_low or "poison" in sk_low:
                inferred_tags.append("chaos")
            main_gem = GemInfo(
                id="",
                game_id="",
                name=sk_name,
                granted_effect_id="",
                gem_type="Active",
                tier=1,
                req_level=1,
                req_str=0,
                req_dex=0,
                req_int=0,
                natural_max_level=20,
                tags=inferred_tags,
                weapon_types=[],
                cast_time=max(0.2, 1.0 / max(0.5, float(ev_orig.stats.speed or 1.5))),
                is_support=False,
                is_spirit=False,
                spirit_cost=0,
            )
        if main_gem is None:
            return {"ok": False, "error": f"Main skill '{ev_orig.main_skill_name}' was not found in extracted PoB2 gems."}

        # Auto-fill missing skills / gear / ascendancy on incomplete (e.g. tree-only Mobalytics) PoB2 exports
        hydrated_baseline = False
        _raw_orig_lvl = int(ev_orig.character_level or 0)
        _blank_lvl_promote = bool(
            auto_fill_missing
            and _raw_orig_lvl <= 5
            and (missing_gear or missing_skills or len(orig_parsed["active_main_nodes"]) < 5)
        )
        if eff_mode == "keep_gear" and auto_fill_missing and (missing_skills or missing_gear):
            char_lvl = max(20, min(100, int(tier.character_level if _blank_lvl_promote else (ev_orig.character_level or tier.character_level))))
            eff_tier = _resolve_tier_with_level(tier, char_lvl)
            _emit(f"Auto-filling missing {'skills & ' if missing_skills else ''}gear ({eff_tier.name}, Lv {char_lvl}) for {asc.name} — {main_gem.name}…")
            gear_plan = synthesize_gear_plan(
                gd,
                main_gem,
                tier_name=eff_tier.rare_tier,
                char_level=char_lvl,
                economy=econ,
                max_divines=eff_tier.max_divines,
                ascendancy_name=asc.name,
            )
            spirit_cap = 100
            spirit_gems = _pick_spirit_gems(
                gd, main_gem, max_spirit=spirit_cap, defense_profile=gear_plan.defense_profile,
                weapon_type=gear_plan.weapon_type, offense_profile=gear_plan.offense_profile, gear=gear_plan,
            )
            combo_pair = get_synergy_graph(gd).resolve_combo_partner(main_gem, one_button=False)
            utility_groups = _pick_utility_skill_groups(
                gd, main_gem, gem_level=eff_tier.gem_level, gem_quality=eff_tier.gem_quality,
                combo_pair=combo_pair, spirit_gems=spirit_gems, max_spirit=spirit_cap,
                weapon_type=gear_plan.weapon_type, offense_profile=gear_plan.offense_profile,
                ascendancy_name=asc.name,
            )
            main_count = _compute_main_skill_count(
                main_gem, spirit_gems, estimated_spirit=spirit_cap,
                ascendancy_name=asc.name, tree_version=gd.tree_version,
            )
            if not missing_skills:
                _, _, _, ex_sup_els = _find_main_skill_group(
                    orig_parsed["skill_groups"], orig_parsed["main_group_idx"], main_gem.name, gd
                )
                init_sups = [
                    gd.gems_by_name[str(g.attrib.get("nameSpec", "")).strip()]
                    for g in ex_sup_els
                    if str(g.attrib.get("nameSpec", "")).strip() in gd.gems_by_name
                ]
                if not init_sups:
                    init_sups = gd.get_compatible_supports(main_gem, limit=8)[: eff_tier.support_slots]
            else:
                init_sups = gd.get_compatible_supports(main_gem, limit=8)[: eff_tier.support_slots]

            earned_cfg = infer_earned_config(
                HONEST_BOSS_CONFIG, main_gem, spirit_gems, utility_groups, main_count=main_count,
                combo_pair=combo_pair, supports=init_sups, gear=gear_plan,
            )
            hyd_nodes = list(dict.fromkeys([*orig_parsed["active_main_nodes"], *orig_parsed["asc_nodes"]]))
            hyd_spec = _build_spec_dict(
                cls, asc, char_lvl, main_gem, init_sups, spirit_gems, gear_plan,
                hyd_nodes, dict(orig_parsed["attribute_choices"]),
                eff_tier.gem_level, eff_tier.gem_quality, earned_cfg,
                utility_groups=utility_groups, game_data=gd, main_count=main_count,
            )
            ev_hyd_probe = w.evaluate_spec(hyd_spec)
            if ev_hyd_probe.ok:
                live_sp = max(60, int(round(ev_hyd_probe.stats.spirit or 100)))
                if live_sp != spirit_cap:
                    spirit_gems = _pick_spirit_gems(
                        gd, main_gem, max_spirit=live_sp, defense_profile=gear_plan.defense_profile,
                        weapon_type=gear_plan.weapon_type, offense_profile=gear_plan.offense_profile, gear=gear_plan,
                    )
                    earned_cfg = infer_earned_config(
                        HONEST_BOSS_CONFIG, main_gem, spirit_gems, utility_groups, main_count=main_count,
                        combo_pair=combo_pair, supports=init_sups, gear=gear_plan,
                    )
                    hyd_spec = _build_spec_dict(
                        cls, asc, char_lvl, main_gem, init_sups, spirit_gems, gear_plan,
                        hyd_nodes, dict(orig_parsed["attribute_choices"]),
                        eff_tier.gem_level, eff_tier.gem_quality, earned_cfg,
                        utility_groups=utility_groups, game_data=gd, main_count=main_count,
                    )
                    ev_hyd_probe = w.evaluate_spec(hyd_spec)
                if ev_hyd_probe.ok:
                    rep_h_attr, rep_h_ev = repair_attribute_choices(
                        w, gd, cls, asc, main_gem,
                        list(orig_parsed["active_main_nodes"]), list(orig_parsed["asc_nodes"]),
                        current_choices=hyd_spec.get("attributeChoices"),
                        eval_result=ev_hyd_probe,
                    )
                    if rep_h_ev.ok:
                        hyd_spec["attributeChoices"] = rep_h_attr
                        ev_hyd_probe = rep_h_ev
                    hyd_spec, ev_hyd_probe, _ = fit_off_attribute_gem_levels(w, gd, hyd_spec, ev_hyd_probe)
            sync_main_skill_stat_set(hyd_spec, main_gem, gear_plan.offense_profile, game_data=gd)
            hyd_spec["includeExports"] = True
            ev_hyd = w.evaluate_spec(hyd_spec)
            if ev_hyd.ok and ev_hyd.pob_xml:
                orig_xml = ev_hyd.pob_xml
                ev_orig = w.evaluate_xml(orig_xml)
                insp_orig = w.inspect_xml(orig_xml)
                orig_lists = _extract_inspection_lists(insp_orig, gd)
                orig_parsed = _parse_xml_tree_and_skills(orig_xml, gd)
                hydrated_baseline = True
                if missing_skills:
                    partner_txt = f" + {combo_pair.partner_skill}" if combo_pair and combo_pair.partner_skill else ""
                    auto_filled_notes.append(f"Added {main_gem.name}{partner_txt} + supports & Spirit gems")
                if missing_gear:
                    auto_filled_notes.append(f"Auto-equipped {eff_tier.name} rare gear (Lv {char_lvl})")
        if eff_mode == "keep_gear" and auto_fill_missing and missing_asc:
            auto_filled_notes.append(f"Auto-optimizing {asc.name} ascendancy (8 pts)")

        # Ensure imported Spirit-reserving minion builds with count > 1 enable includeInFullDPS
        # so baseline DPS isn't falsely under-reported as 1 single minion.
        if _is_spirit_minion_gem(main_gem):
            _mg_i, _mg_el, _mg_ge, _ = _find_main_skill_group(
                orig_parsed["skill_groups"], orig_parsed["main_group_idx"], main_gem.name, gd
            )
            if _mg_i >= 0 and _mg_el is not None and _mg_ge is not None:
                _imp_cnt = max(1, int((_mg_ge.attrib.get("count", "1") or 1)))
                if _imp_cnt > 1 and str(_mg_el.attrib.get("includeInFullDPS", "false")).lower() != "true":
                    _fixed_min_xml = _set_xml_main_minion_count(orig_xml, main_gem.name, gd, count=_imp_cnt, enable_full_dps=True)
                    if _fixed_min_xml != orig_xml:
                        _ev_fix_m = w.evaluate_xml(_fixed_min_xml)
                        if _ev_fix_m.ok:
                            orig_xml = _fixed_min_xml
                            ev_orig = _ev_fix_m
                            insp_orig = w.inspect_xml(orig_xml)
                            orig_lists = _extract_inspection_lists(insp_orig, gd)
                            orig_parsed = _parse_xml_tree_and_skills(orig_xml, gd)

        g_idx, _, _, orig_sup_els = _find_main_skill_group(
            orig_parsed["skill_groups"], orig_parsed["main_group_idx"], main_gem.name, gd
        )
        orig_supports = [str(g.attrib.get("nameSpec", "")).strip() for g in orig_sup_els if g.attrib.get("nameSpec")]

        def _sup_objs_from_names(s_names: list[str]) -> list[GemInfo]:
            out_s: list[GemInfo] = []
            for sn in s_names:
                so = gd.support_gems_by_name.get(sn) or gd.gems_by_name.get(sn)
                if so is not None and so.is_support:
                    out_s.append(so)
            return out_s

        def _paid_view(ev_in, dps, duty, summary=None):
            ev_w = _ev_with_paid_dps(ev_in, dps)
            if summary and summary.get("payment"):
                from .rotation_payments import _encounter_stats
                ev_w.stats = _encounter_stats(ev_w.stats, summary["payment"])
            if dps <= 0:
                ev_w.stats.effective_dps = 0.0
            setattr(ev_w, "_is_paid_wrapped", True)
            setattr(ev_w, "_paid_duty_mult", duty)
            setattr(ev_w, "_has_payment", bool(summary and summary.get("payment")))
            return ev_w

        def _encounter_view(ev_in, dps, duty, summary, xml, pair=None):
            result = _paid_view(ev_in, dps, duty, summary)
            result._fights = _imported_fights(w, gd, main_gem, tier, xml, ev_in, dps, summary,
                                              pair or _detect_active_partner(ev_in.group_witnesses), eff_ps, eff_budget)
            return result

        def _calc_score(ev_in):
            """The calculation score, which has to know the measured share. Without it some skills pay for time twice."""
            return score_evaluation(_before_duty(ev_in), tier, main_gem, est_div,
                                    combo_rotation_mult=_fight_share(ev_in), playstyle=eff_ps).overall

        active_sup_names_ref: list[list[str]] = [list(orig_supports)]
        est_div = float(tier.max_divines or 0.0) * 0.5
        paid_scale_ref: list[float] = [1.0]
        verified_cache: dict[str, tuple[str, EvaluationResult, float, float, dict[str, Any] | None]] = {}
        verified_checkpoints: list[str] = []

        def _update_paid_scale(
            ev_raw_s: EvaluationResult,
            s_names_s: list[str],
            wits_s: list[GroupWitness],
            true_dps_s: float,
        ) -> None:
            if not ev_raw_s.ok or true_dps_s <= 0.0:
                return
            fast_m = evaluate_paid_boss_cycle(
                main_gem,
                _sup_objs_from_names(s_names_s),
                ev_raw_s.stats,
                wits_s,
                game_data=gd,
                one_button=False,
            )
            if fast_m.realized_paid_dps > 1.0:
                paid_scale_ref[0] = max(0.05, min(1.5, float(true_dps_s) / float(fast_m.realized_paid_dps)))

        def _wrap_paid_ev(
            ev_in: EvaluationResult,
            s_names: list[str] | None = None,
            wits: list[GroupWitness] | None = None,
        ) -> tuple[EvaluationResult, float]:
            if not ev_in.ok:
                return ev_in, 1.0
            if getattr(ev_in, "_is_paid_wrapped", False) and wits is None:
                return ev_in, float(getattr(ev_in, "_paid_duty_mult", 1.0) or 1.0)
            s_objs = _sup_objs_from_names(s_names if s_names is not None else active_sup_names_ref[0])
            eff_wits = norm_witnesses if wits is None else wits
            paid_m = evaluate_paid_boss_cycle(
                main_gem, s_objs, ev_in.stats, eff_wits, game_data=gd, one_button=False
            )
            scale = paid_scale_ref[0]
            est_dps = float(paid_m.realized_paid_dps) * scale
            duty_m = min(1.0, max(0.02, float(paid_m.duty_cycle_mult or 1.0) * scale))
            return _paid_view(ev_in, est_dps, duty_m), duty_m

        def _score_opt(
            ev_in: EvaluationResult,
            s_names: list[str] | None = None,
            wits: list[GroupWitness] | None = None,
        ) -> tuple[EvaluationResult, float]:
            ev_p, _ = _wrap_paid_ev(ev_in, s_names, wits=wits)
            sc_v = _calc_score(ev_p) if ev_p.ok else -1e9
            return ev_p, sc_v

        def _detect_active_partner(wits_in: list[GroupWitness] | None) -> Any | None:
            wits_list = list(wits_in or ())
            if not wits_list:
                return None
            sg = get_synergy_graph(gd)
            cand_pairs = list(sg.candidate_combo_partners(main_gem, one_button=False, limit=12))
            by_partner_low = {c.partner_skill.strip().lower(): c for c in cand_pairs}
            for gw in wits_list:
                if (gw.index == 1 or gw.is_reservation or gw.is_curse or gw.is_mark
                        or gw.label.lower().startswith(("clear", "set-2 clear"))):
                    continue
                gl = (gw.gem_name or "").strip().lower()
                if gl in by_partner_low:
                    return by_partner_low[gl]
            return None

        def _sim_with_geometry(ev_sim: EvaluationResult, **fights: int) -> Any:
            return ev_sim._fights.simulate(**(fights or LIST_FIGHTS))

        def _price_and_cache_xml(
            cand_xml_p: str,
            sup_names_p: list[str] | None = None,
            main_group_idx_p: int | None = None,
        ) -> tuple[str, EvaluationResult, float, float, dict[str, Any] | None]:
            cached = verified_cache.get(cand_xml_p)
            if cached is not None:
                return cached
            if sup_names_p is None or main_group_idx_p is None:
                p_tmp = _parse_xml_tree_and_skills(cand_xml_p, gd)
                gi_tmp, _, _, links_tmp = _find_main_skill_group(
                    p_tmp["skill_groups"], p_tmp["main_group_idx"], main_gem.name, gd
                )
                if sup_names_p is None:
                    sup_names_p = [g.attrib["nameSpec"].strip() for g in links_tmp if g.attrib.get("nameSpec")]
                if main_group_idx_p is None:
                    main_group_idx_p = gi_tmp + 1 if gi_tmp >= 0 else p_tmp["main_group_idx"]
            priced = _price_xml_rotation(
                w, gd, main_gem, _sup_objs_from_names(sup_names_p), cand_xml_p, main_group_idx_p,
            )
            verified_cache[cand_xml_p] = priced
            if priced[0] != cand_xml_p:
                verified_cache[priced[0]] = priced
            return priced

        _emit(f"Benchmarking original {asc.name} — {main_gem.name}...")
        imported_xml = orig_xml
        offerings = sum(g.skewered > 0 for g in _normalize_witnesses_for_main(
            insp_orig.get("groupWitnesses") or [], g_idx + 1 if g_idx >= 0 else orig_parsed["main_group_idx"]))
        try:
            orig_xml, ev_orig_raw, original_dps, base_duty_mult, original_rage = _price_xml_rotation(
                w, gd, main_gem, _sup_objs_from_names(orig_supports), orig_xml,
                g_idx + 1 if g_idx >= 0 else orig_parsed["main_group_idx"], insp_orig,
            )
        except ValueError as exc:
            return {"ok": False, "error": f"Original PoB rotation could not be verified: {exc}"}
        norm_witnesses = ev_orig_raw.group_witnesses
        if offerings and not any(g.skewered for g in norm_witnesses):
            auto_filled_notes.append("Your Offering is priced as switched off. "
                                     "Its casts would keep more than half of your Skeletons out of the fight.")
        if len(_loud_warcries(_parse_xml_tree_and_skills(orig_xml, gd)["skill_groups"])) < len(
                _loud_warcries(orig_parsed["skill_groups"])):
            auto_filled_notes.append("Your warcry is priced without its bonus. Your wall rotation has no use for it.")
        for mark in sorted(_silenced_marks(orig_xml) - _silenced_marks(imported_xml)):
            auto_filled_notes.append(f"{mark} is priced without its bonus. Your hits do not activate it often enough.")
        _update_paid_scale(ev_orig_raw, orig_supports, norm_witnesses, original_dps)
        try:
            ev_orig = _encounter_view(ev_orig_raw, original_dps, base_duty_mult, original_rage, orig_xml)
        except ValueError as exc:
            return {"ok": False, "error": f"Original pack rotation could not be verified: {exc}"}
        if original_rage and original_rage.get("payment"):
            p = original_rage["payment"]
            auto_filled_notes.append(
                f"Your imported rotation spent {p['waiting']:.1f}s waiting for mana or life in a "
                f"{p['seconds']}s boss simulation. Damage includes Armour Break timing and one hit per shattered wall."
            )
        if original_rage:
            auto_filled_notes.append(
                f"Boss DPS uses simulated Rage from a cold start ({original_rage['mean']:.1f} average). "
                "The optimized PoB stores a representative whole number."
            )
        sim_orig = _sim_with_geometry(ev_orig).to_dict()
        score_orig = _calc_score(ev_orig)

        orig_snap = _serialize_build_snapshot(
            label="Your Tree + Auto-Filled Gear" if hydrated_baseline else "Original Build",
            xml_text=imported_xml,
            ev=ev_orig,
            sim_dict=sim_orig,
            score_overall=score_orig,
            parsed=orig_parsed,
            insp_lists=orig_lists,
            supports=orig_supports,
        )
        if original_rage:
            orig_snap["rage"] = original_rage
        if step_cb is not None:
            step_cb({
                "phase": "baseline",
                "step": 0,
                "total": int(tree_iterations),
                "cand_score": round(float(score_orig), 1),
                "best_score": round(float(score_orig), 1),
                "dps": round(float(ev_orig.stats.effective_dps), 0),
                "ehp": round(float(ev_orig.stats.total_ehp), 0),
                "improved": False,
                "message": f"Baseline: {asc.name} — {ev_orig.main_skill_name or main_gem.name}",
                "original": orig_snap,
            })

        opt_xml = orig_xml
        opt_build_json = ""
        working_xml = orig_xml
        best_score = score_orig
        best_ev = ev_orig
        rust_funnel_opt_meta: dict[str, Any] | None = None
        _tier_c_t0_opt: float | None = None

        orig_char_lvl = max(
            1,
            min(
                100,
                int(
                    tier.character_level
                    if (_blank_lvl_promote and int(ev_orig.character_level or 0) <= 5)
                    else (ev_orig.character_level or tier.character_level or 90)
                ),
            ),
        )
        orig_tree_pts = len(orig_parsed["active_main_nodes"]) + len(orig_parsed.get("unknown_nodes") or ())
        missing_tree = len(orig_parsed["active_main_nodes"]) < 5
        sparse_tree = bool(auto_fill_missing and (missing_tree or orig_tree_pts < max(5, int(orig_char_lvl * 0.65))))
        was_hydrated = bool(auto_fill_missing and (missing_gear or missing_skills or sparse_tree))
        if _blank_lvl_promote and int(ev_orig.character_level or 0) <= 5:
            working_xml = _set_xml_build_level(working_xml, orig_char_lvl)
            auto_filled_notes.append(f"Promoted blank Lv {int(ev_orig.character_level or 1)} character to Lv {orig_char_lvl} for {tier.name} optimization")
        full_overhaul_mode = bool(
            optimize_gear
            or optimize_skill_kit
            or unlock_keystones_ascendancy
            or float(respec_penalty) <= 0.0
        )
        orig_warn_cnt = len(orig_snap.get("warnings") or [])

        def _lineage_supports(names: Iterable[str]) -> list[str]:
            out = []
            for name in names:
                sup = gd.support_gems_by_name.get(name)
                if sup is not None and ("lineage" in {str(t).lower() for t in (sup.tags or ())} or int(sup.tier or 0) == 0):
                    out.append(name)
            return out

        # A budget that excludes Lineage supports also excludes the imported build that uses them. Its damage
        # is then no baseline: every affordable version may be weaker, and that is still the right answer.
        budget_bans_lineage = bool(
            (optimize_gear or optimize_skill_kit) and optimize_supports and eff_mode == "keep_gear"
            and not is_lineage_allowed_for_tier(tier.name, ev_orig.character_level or 90))
        _over_g, _, _, _over_links = _find_main_skill_group(
            orig_parsed["skill_groups"], orig_parsed["main_group_idx"], main_gem.name, gd)
        over_budget_supports = _lineage_supports(
            str(g.attrib.get("nameSpec", "")).strip() for g in (_over_links if _over_g >= 0 else ())
        ) if budget_bans_lineage else []

        def _passes_regression_guardrails(cand_ev: EvaluationResult, _cand_score: float = 0.0,
                                          *, compare_damage: bool = True) -> bool:
            if not cand_ev.ok:
                return False
            if was_hydrated or ev_orig.stats.effective_dps < 5000.0:
                return True
            cand_paid_ev, _ = _wrap_paid_ev(cand_ev)
            c_dps = float(cand_paid_ev.stats.effective_dps or 0.0)
            o_dps = float(ev_orig.stats.effective_dps or 0.0)
            c_ehp = float(cand_ev.stats.total_ehp or 0.0)
            o_ehp = float(ev_orig.stats.total_ehp or 0.0)
            # Never accept a candidate that regresses BOTH DPS and EHP!
            if compare_damage and c_dps < o_dps * 0.995 and c_ehp < o_ehp * 0.995:
                return False
            # Count remaining warnings on candidate
            st_c = cand_ev.stats
            c_warns = 0
            if st_c.req_str > st_c.str_val + 0.5 or st_c.req_dex > st_c.dex_val + 0.5 or st_c.req_int > st_c.int_val + 0.5:
                c_warns += 1
            if st_c.spirit_unreserved < -0.5:
                c_warns += 1
            if min(st_c.fire_res, st_c.cold_res, st_c.lightning_res) < 70.0:
                c_warns += 1
            cured_warning = c_warns < orig_warn_cnt
            # Protect Movement Speed feel in conservative Tune mode; relax in Full Overhaul / Max Out Skill
            # when unlocking meaningful DPS/EHP upgrades.
            o_ms = float(getattr(ev_orig.stats, "move_speed_mod", 1.0) or 1.0)
            c_ms = float(getattr(st_c, "move_speed_mod", 1.0) or 1.0)
            if not cured_warning:
                if full_overhaul_mode:
                    if c_ms < o_ms - 0.12 and c_dps < o_dps * 1.10 and c_ehp < o_ehp * 1.15:
                        return False
                elif c_ms < o_ms - 0.055:
                    return False
            # Any >3% DPS drop requires either curing a real warning OR a major >=20% EHP upgrade (max 15% DPS trade-off)
            if compare_damage and c_dps < o_dps * 0.97:
                if c_dps < o_dps * 0.85:
                    return False
                if not cured_warning and c_ehp < o_ehp * 1.20:
                    return False
            # Never worsen an existing Spirit overflow warning by >5 Spirit (e.g. dropping reservation efficiency)
            if ev_orig.stats.spirit_unreserved < -0.5 and st_c.spirit_unreserved < ev_orig.stats.spirit_unreserved - 5.0:
                return False
            # EHP / Max-Hit floors: strict in Hardcore and Tune My Build; in Softcore Full Overhaul allow
            # trading surplus defense (down to 0.78x) when still comfortably above SC tier survival floors
            # and delivering >= +8% DPS lift.
            st_o = ev_orig.stats
            o_ele = float(min(st_o.fire_max_hit, st_o.cold_max_hit, st_o.lightning_max_hit) or 0.0)
            c_ele = float(min(st_c.fire_max_hit, st_c.cold_max_hit, st_c.lightning_max_hit) or 0.0)
            o_phy = float(st_o.phys_max_hit or 0.0)
            c_phy = float(st_c.phys_max_hit or 0.0)
            sc_surplus_ok = bool(
                full_overhaul_mode
                and eff_ps != "hardcore"
                and c_dps >= o_dps * 1.08
                and c_phy >= float(tier.target_min_phys_max_hit) * 0.55
                and c_ele >= float(tier.target_min_ele_max_hit) * 0.55
            )
            ehp_rel_floor = 0.78 if sc_surplus_ok else (0.86 if cured_warning else 0.90)
            mh_rel_floor = 0.78 if sc_surplus_ok else (0.84 if cured_warning else 0.88)
            if o_ehp > 1000.0 and c_ehp < o_ehp * ehp_rel_floor:
                return False
            if (o_ele > 1000.0 and c_ele < o_ele * mh_rel_floor) or (
                o_phy > 1000.0 and c_phy < o_phy * mh_rel_floor
            ):
                return False
            return True

        def _is_acceptable_upgrade(cand_ev: EvaluationResult, cand_score: float) -> bool:
            if not cand_ev.ok or cand_score < score_orig + 0.05:
                return False
            return _passes_regression_guardrails(cand_ev, cand_score)

        zero_dps_unmodeled = bool(eff_mode == "keep_gear" and not hydrated_baseline and ev_orig.stats.effective_dps <= 1.0)
        # A browser can start an isolated trainer while the import search runs.
        # Only the resolved host and search settings cross the worker boundary.
        native_full = eff_mode == "full_upgrade"
        compare_trainer = native_full or (
            search_policy == "hybrid" and optimize_gear and optimize_skill_kit
            and optimize_supports and optimize_tree and optimize_anoint
            and unlock_keystones_ascendancy and respec_penalty <= 0 and not zero_dps_unmodeled
        )
        pending = False
        if compare_trainer and not native_full and not (cancel_fn and cancel_fn()):
            pending = yield dict(class_name=cls.name, ascendancy=asc.name, skill=main_gem.name,
                                 budget=eff_budget, playstyle=eff_ps, level=orig_char_lvl,
                                 iterations=max(1, int(tree_iterations)), seed=rng_seed)
        if zero_dps_unmodeled:
            auto_filled_notes.append(
                f"Main skill '{ev_orig.main_skill_name or main_gem.name}' reports 0 DPS in PoB2 (unmodeled mechanic) — skipped destructive optimization to preserve your build"
            )

        parallel = bool(pending and pending > 1)

        def evaluate_batch(xmls):
            return (yield from _ordered_probes(
                [dict(kind="eval", xml=x) for x in xmls], lambda job: w.evaluate_xml(job["xml"]), parallel))

        if eff_mode == "keep_gear" and not zero_dps_unmodeled:
            def _is_lineage_sup(sup: GemInfo) -> bool:
                stags = {str(t).lower() for t in (getattr(sup, "tags", None) or ())}
                return "lineage" in stags or int(getattr(sup, "tier", 1) or 0) == 0

            def _sup_fams(sup_name: str) -> set[str]:
                import re as _re_f
                stem = _re_f.sub(r"\s+(?:i|ii|iii|iv|v)$", "", sup_name.strip().lower())
                so = gd.support_gems_by_name.get(sup_name) or gd.gems_by_name.get(sup_name)
                if so is not None:
                    return {str(k).lower() for k in support_family_keys(so)} | {stem}
                return {stem} if stem else set()

            def _run_skill_kit_pass(
                cur_xml: str,
                cur_ev: EvaluationResult,
                cur_score: float,
            ) -> Generator[dict, Any, tuple[str, EvaluationResult, float, list[GroupWitness]]]:
                """Rebuild Spirit buffs & utility/debuff/combo groups around the locked Main Skill while keeping exact gear."""
                _emit(f"Optimizing full skill kit (Spirit buffs + debuffs/combos) around {main_gem.name}…")
                p_kit = _parse_xml_tree_and_skills(cur_xml, gd)
                g_m_idx, _, _, cur_sup_els = _find_main_skill_group(
                    p_kit["skill_groups"], p_kit["main_group_idx"], main_gem.name, gd
                )
                if g_m_idx < 0:
                    return cur_xml, cur_ev, cur_score, norm_witnesses

                # Preserve exact locked Main Skill group & item-granted groups (empty support slots padded greedily below)
                main_grp_el = copy.deepcopy(p_kit["skill_groups"][g_m_idx])
                main_grp_el.attrib["enabled"] = "true"
                main_grp_el.attrib["includeInFullDPS"] = "true"
                target_sup_slots = min(5, max(len(cur_sup_els), int(getattr(tier, "support_slots", 5) or 5)))

                item_granted_els = [
                    copy.deepcopy(sk)
                    for idx_sk, sk in enumerate(p_kit["skill_groups"])
                    if idx_sk != g_m_idx and str(sk.attrib.get("source", "") or "").strip()
                ]

                weapon_type_k = _infer_weapon_type(insp_orig, main_gem, active_weapon_set=int(p_kit.get("active_weapon_set", 1)))
                def_prof_k = _infer_defense_profile(cur_ev, p_kit["keystones"])
                off_prof_k = _infer_offense_profile_from_eval(cur_ev, main_gem)
                char_lvl_k = max(20, min(100, int(tier.character_level if (_blank_lvl_promote and int(cur_ev.character_level or 0) <= 5) else (cur_ev.character_level or tier.character_level))))
                gem_lvl_k = min(20, max(1, (char_lvl_k // 4) - 2)) if char_lvl_k < 90 else 20
                total_spirit_k = max(0, int(round(float(cur_ev.stats.spirit or 0.0))))
                if total_spirit_k <= 0:
                    total_spirit_k = 100
                cur_str_k = float(cur_ev.stats.str_val or 0.0)
                cur_dex_k = float(cur_ev.stats.dex_val or 0.0)
                cur_int_k = float(cur_ev.stats.int_val or 0.0)
                cur_evasion_k = float(cur_ev.stats.evasion or 0.0)
                orig_enabled_all_cnt = sum(
                    1
                    for sk in p_kit["skill_groups"]
                    if str(sk.attrib.get("enabled", "true")).lower() != "false"
                )
                is_spirit_minion_k = _is_spirit_minion_gem(main_gem)
                has_whispers_k = any("whispers of doom" in k.lower() for k in (p_kit.get("keystones") or ()))

                # Candidate Spirit gems: existing (preserving linked supports!) + archetype picker + strong meta buffs
                existing_spirit_objs: list[GemInfo] = []
                existing_spirit_els_by_name: dict[str, ET.Element] = {}
                for idx_sk, sk in enumerate(p_kit["skill_groups"]):
                    if idx_sk == g_m_idx or str(sk.attrib.get("source", "") or "").strip():
                        continue
                    if str(sk.attrib.get("enabled", "true")).lower() == "false":
                        continue
                    g_list = [g for g in sk.findall("Gem") if str(g.attrib.get("enabled", "true")).lower() != "false"]
                    if not g_list:
                        continue
                    gi0 = None
                    for _ge in g_list:
                        _gn = str(_ge.attrib.get("nameSpec", "") or "").strip()
                        _cand_g = gd.active_gems_by_name.get(_gn) or gd.gems_by_name.get(_gn)
                        if _cand_g is not None and not _cand_g.is_support:
                            gi0 = _cand_g
                            break
                    if gi0 is not None and not gi0.is_support and (
                        gi0.spirit_cost > 0 or "persistent" in {t.lower() for t in gi0.tags}
                    ):
                        existing_spirit_els_by_name[gi0.name.lower()] = copy.deepcopy(sk)
                        existing_spirit_objs.append(gi0)
                for sp_nm in orig_lists.get("spirit_gems", []):
                    sp_o = gd.gems_by_name.get(sp_nm)
                    if sp_o is not None and not sp_o.is_support and sp_o.name.lower() not in {x.name.lower() for x in existing_spirit_objs}:
                        existing_spirit_objs.append(sp_o)
                picked_spirits = _pick_spirit_gems(
                    gd,
                    main_gem,
                    max_spirit=total_spirit_k,
                    defense_profile=def_prof_k,
                    weapon_type=weapon_type_k,
                    offense_profile=off_prof_k,
                    playstyle=eff_ps,
                    max_gem_level=char_lvl_k,
                )
                picked_spirit_names_low = {sp_o.name.lower() for sp_o in picked_spirits}
                _UTILITY_CLEAR_SPIRITS_LOW = frozenset({
                    "herald of blood", "herald of ice", "herald of thunder", "herald of ash",
                    "herald of plague", "time of need", "magma barrier", "iron ward",
                    "convalescence", "scavenged plating", "eternal rage", "combat frenzy",
                    "overwhelming presence", "blink", "lingering illusion",
                })
                extra_spirit_names = (
                    "Herald of Thunder", "Herald of Ice", "Herald of Ash", "Herald of Blood",
                    "Trinity", "Combat Frenzy", "Wind Dancer", "Ghost Dance", "Charge Regulation",
                    "Berserk", "Eternal Rage", "Scavenged Plating", "Archmage", "Convalescence",
                    "Lingering Illusion", "Overwhelming Presence", "Cast on Critical",
                )
                cand_spirit_list: list[GemInfo] = []
                seen_sp: set[str] = set()
                for sp_o in [*picked_spirits, *existing_spirit_objs]:
                    if sp_o.name.lower() not in seen_sp and sp_o.name.lower() != main_gem.name.lower():
                        seen_sp.add(sp_o.name.lower())
                        cand_spirit_list.append(sp_o)
                for sp_nm in extra_spirit_names:
                    sp_o = gd.gems_by_name.get(sp_nm)
                    if sp_o is None or sp_o.is_support or sp_o.name.lower() in seen_sp or sp_o.name.lower() == main_gem.name.lower():
                        continue
                    if _spirit_gem_zero_official_credit(
                        sp_nm, main_gem, eval_stats=cur_ev.stats if cur_ev.ok else None, offense_profile=off_prof_k
                    ):
                        continue
                    if sp_nm.lower() == "ghost dance" and cur_evasion_k < 400.0:
                        continue
                    if sp_nm.lower() == "archmage" and "spell" not in {t.lower() for t in main_gem.tags}:
                        continue
                    if sp_nm.lower() == "herald of blood" and off_prof_k != "bleed" and "physical" not in {t.lower() for t in main_gem.tags}:
                        continue
                    seen_sp.add(sp_o.name.lower())
                    cand_spirit_list.append(sp_o)

                # Candidate Utility / Debuff / Combo groups (Curse, Mark, Combo partner, Warcry, Buff)
                combo_pair_k = get_synergy_graph(gd).resolve_combo_partner(main_gem, one_button=False)
                cand_util_groups = list(
                    _pick_utility_skill_groups(
                        gd,
                        main_gem,
                        gem_level=gem_lvl_k,
                        gem_quality=20,
                        combo_pair=combo_pair_k,
                        spirit_gems=picked_spirits,
                        max_spirit=total_spirit_k,
                        weapon_type=weapon_type_k,
                        offense_profile=off_prof_k,
                        ascendancy_name=asc.name,
                        one_button=False,
                    )
                )
                # Preserve existing enabled non-Spirit, non-item-granted active groups (e.g. Stampede/Sunder/Fortifying Cry
                # wall_shatter detonators, Vulnerability, mobility/defense links) as candidates before stripping them from the base kit.
                _existing_util_groups: list[dict[str, Any]] = []
                existing_util_els_by_name: dict[str, ET.Element] = {}
                _cand_util_leads = {
                    str((ug.get("gems") or [{}])[0].get("name", "") or "").strip().lower()
                    for ug in cand_util_groups
                    if ug.get("gems")
                }
                for idx_sk, sk in enumerate(p_kit["skill_groups"]):
                    if idx_sk == g_m_idx or str(sk.attrib.get("source", "") or "").strip():
                        continue
                    if str(sk.attrib.get("enabled", "true")).lower() == "false":
                        continue
                    g_list = [g for g in sk.findall("Gem") if str(g.attrib.get("enabled", "true")).lower() != "false"]
                    if not g_list:
                        continue
                    lead_i = -1
                    gi0 = None
                    gn0 = ""
                    for _gi_idx, _ge in enumerate(g_list):
                        _gn_try = str(_ge.attrib.get("nameSpec", "") or "").strip()
                        if not _gn_try:
                            continue
                        _g_try = gd.active_gems_by_name.get(_gn_try) or gd.gems_by_name.get(_gn_try)
                        if _g_try is not None and not _g_try.is_support:
                            lead_i = _gi_idx
                            gi0 = _g_try
                            gn0 = _gn_try
                            break
                    if lead_i < 0 or gi0 is None or not gn0 or gn0.lower() == main_gem.name.lower():
                        continue
                    if gi0.spirit_cost > 0 or "persistent" in {t.lower() for t in gi0.tags}:
                        continue
                    ordered_g_list = [g_list[lead_i], *(g for _i, g in enumerate(g_list) if _i != lead_i)]
                    sk_copy = copy.deepcopy(sk)
                    if lead_i > 0:
                        for _old_g in list(sk_copy.findall("Gem")):
                            sk_copy.remove(_old_g)
                        for _new_g in ordered_g_list:
                            sk_copy.append(copy.deepcopy(_new_g))
                    existing_util_els_by_name[gn0.lower()] = sk_copy
                    if gn0.lower() in _cand_util_leads:
                        continue
                    _cand_util_leads.add(gn0.lower())
                    _existing_util_groups.append({
                        "label": str(sk.attrib.get("label") or gn0),
                        "gems": [
                            {
                                "name": str(g.attrib.get("nameSpec", "") or "").strip(),
                                "level": int(g.attrib.get("level", gem_lvl_k) or gem_lvl_k),
                                "quality": int(g.attrib.get("quality", 0) or 0),
                            }
                            for g in ordered_g_list
                            if str(g.attrib.get("nameSpec", "") or "").strip()
                        ],
                    })
                if _existing_util_groups:
                    cand_util_groups = [*_existing_util_groups, *cand_util_groups]

                def _is_wall_shatter_detonator(lead_name: str, grp_label: str = "") -> bool:
                    ln_low = lead_name.strip().lower()
                    if not ln_low:
                        return False
                    if "wall_shatter" in grp_label.lower() or "warcry_shatter" in grp_label.lower():
                        return True
                    if ln_low == "shield charge" or ln_low.endswith(" cry"):
                        return True
                    if combo_pair_k is not None and combo_pair_k.mechanic in ("wall_shatter", "warcry_shatter"):
                        if ln_low == combo_pair_k.partner_skill.strip().lower():
                            return True
                    g_obj = gd.gems_by_name.get(lead_name)
                    if g_obj is not None:
                        gt = {t.lower() for t in g_obj.tags}
                        if "slam" in gt or "warcry" in gt:
                            return True
                    return False

                needs_wall_shatter = requires_wall_shatter(main_gem)

                # Start from clean pruned base: [Main Skill + item-granted skills]
                kit_skill_els: list[ET.Element] = [main_grp_el, *item_granted_els]
                kit_xml = _replace_xml_skill_groups(cur_xml, kit_skill_els, main_group_idx=1)
                if needs_wall_shatter:
                    # Clear stale conditionShieldWallSlammed so base DPS doesn't assume wall explosions with 0 detonator.
                    kit_xml = _upsert_xml_config_inputs(kit_xml, {"conditionShieldWallSlammed": False})
                if is_spirit_minion_k:
                    kit_xml, ev_kit_base, _mc_kb = _solve_xml_minion_count(w, kit_xml, main_gem, gd)
                    _pk_b = _parse_xml_tree_and_skills(kit_xml, gd)
                    _mgi_b, _mgel_b, _, _ = _find_main_skill_group(_pk_b["skill_groups"], 1, main_gem.name, gd)
                    if _mgi_b >= 0 and _mgel_b is not None:
                        main_grp_el = copy.deepcopy(_mgel_b)
                        kit_skill_els[0] = main_grp_el
                else:
                    ev_kit_base = w.evaluate_xml(kit_xml)
                if not ev_kit_base.ok:
                    return cur_xml, cur_ev, cur_score, norm_witnesses
                base_kit_spirit_unres = float(ev_kit_base.stats.spirit_unreserved or 0.0)
                insp_kit_base = w.inspect_xml(kit_xml)
                kit_wits = _normalize_witnesses_for_main(insp_kit_base.get("groupWitnesses") or [], 1)
                cur_main_sups_k = [
                    str(ge.attrib.get("nameSpec", "") or "").strip()
                    for ge in main_grp_el.findall("Gem")
                    if str(ge.attrib.get("nameSpec", "") or "").strip().lower() != main_gem.name.lower()
                ]
                ev_kit_best, kit_best_score = _score_opt(ev_kit_base, cur_main_sups_k, wits=kit_wits)
                kit_best_dps = float(ev_kit_best.stats.effective_dps or 0.0)
                kit_best_ehp = float(ev_kit_best.stats.total_ehp or 0.0)
                base_req_str = float(ev_kit_base.stats.req_str or 0.0)
                base_req_dex = float(ev_kit_base.stats.req_dex or 0.0)
                base_req_int = float(ev_kit_base.stats.req_int or 0.0)

                # Greedily pad under-linked Main Skill up to target_sup_slots (only keeping slots that improve DPS/score)
                if len(cur_main_sups_k) < target_sup_slots:
                    existing_low = {s.lower() for s in cur_main_sups_k}
                    allow_lin_k = is_lineage_allowed_for_tier(tier.name, char_lvl_k)
                    pad_cands = gd.get_compatible_supports(
                        main_gem, max_level=char_lvl_k, limit=24, allow_lineage=allow_lin_k
                    )
                    for ps in pad_cands:
                        if len(cur_main_sups_k) >= target_sup_slots:
                            break
                        if ps.name.lower() in existing_low or ps.name.lower() in ("hourglass", "atziri's allure"):
                            continue
                        if ps.name.lower().startswith(("lifetap", "atalui", "extraction", "elemental focus", "elemental confluence", "elemental armament iii", "brutality", "planned fuse")):
                            continue
                        pad_lvl = _cap_gem_level_for_attrs(ps, min(20, char_lvl_k), cur_str_k, cur_dex_k, cur_int_k)
                        g_attrs: dict[str, str] = {
                            "nameSpec": ps.name,
                            "level": str(pad_lvl),
                            "quality": "0",
                            "enabled": "true",
                            "enableGlobal1": "true",
                            "enableGlobal2": "true",
                            "count": "1",
                        }
                        if ps.id:
                            g_attrs["gemId"] = ps.id
                        if ps.granted_effect_id:
                            g_attrs["skillId"] = ps.granted_effect_id
                        cand_main_el = copy.deepcopy(main_grp_el)
                        ET.SubElement(cand_main_el, "Gem", g_attrs)
                        trial_pad_els = [cand_main_el, *item_granted_els]
                        trial_pad_xml = _replace_xml_skill_groups(cur_xml, trial_pad_els, main_group_idx=1)
                        ev_pad0 = w.evaluate_xml(trial_pad_xml)
                        if not ev_pad0.ok:
                            continue
                        if (
                            ev_pad0.stats.req_str > max(ev_pad0.stats.str_val, base_req_str) + 0.5
                            or ev_pad0.stats.req_dex > max(ev_pad0.stats.dex_val, base_req_dex) + 0.5
                            or ev_pad0.stats.req_int > max(ev_pad0.stats.int_val, base_req_int) + 0.5
                        ):
                            continue
                        trial_sups = [*cur_main_sups_k, ps.name]
                        ev_pad, sc_pad = _score_opt(ev_pad0, trial_sups, wits=kit_wits)
                        pad_dps = float(ev_pad.stats.effective_dps or 0.0)
                        if sc_pad >= kit_best_score - 0.1 and pad_dps >= kit_best_dps * 1.015:
                            main_grp_el = cand_main_el
                            kit_skill_els = trial_pad_els
                            kit_xml = trial_pad_xml
                            cur_main_sups_k = trial_sups
                            existing_low.add(ps.name.lower())
                            ev_kit_best = ev_pad
                            kit_best_score = sc_pad
                            kit_best_dps = pad_dps
                            kit_best_ehp = float(ev_pad.stats.total_ehp or 0.0)

                chosen_spirits: list[GemInfo] = []
                chosen_util_dicts: list[dict[str, Any]] = []

                def _earned_cfg_delta(sp_list: list[GemInfo], ut_list: list[dict[str, Any]], eval_st: BuildStats) -> dict[str, Any]:
                    ut_lead_names = {
                        str((u.get("gems") or [{}])[0].get("name", "") or "").strip().lower()
                        for u in ut_list
                        if u.get("gems")
                    }
                    eff_combo_k = (
                        combo_pair_k
                        if (combo_pair_k is not None and combo_pair_k.partner_skill.strip().lower() in ut_lead_names)
                        else None
                    )
                    inferred = infer_earned_config(
                        HONEST_BOSS_CONFIG,
                        main_gem,
                        sp_list,
                        ut_list,
                        combo_pair=eff_combo_k,
                        eval_stats=eval_st,
                    )
                    # Only propagate newly earned active-buff/debuff keys (never overwrite user boss/res/quest config)
                    allow_keys = {
                        "useFrenzyCharges", "usePowerCharges", "useEnduranceCharges",
                        "multiplierRage", "conditionEnemyShocked", "conditionEnemyChilled", "conditionEnemyFrozen",
                        "conditionEnemyIgnited", "conditionEnemyArmourBroken", "multiplierUruksSmeltingStacks",
                        "conditionEnemyFireExposure", "conditionEnemyColdExposure", "conditionEnemyLightningExposure",
                        "conditionEnemyCriticalWeakness", "conditionEnemyBleeding", "conditionEnemyPoisoned",
                        "sigilOfPowerStages", "parryActive", "conditionInStealth", "conditionAmbushing",
                        "conditionShieldWallSlammed", "configResonanceCount",
                    }
                    return {
                        k: v for k, v in inferred.items()
                        if k in allow_keys and v not in (None, False, 0, 0.0, "")
                    }

                _max_non_item_groups = 8
                _non_item_count = lambda: len(kit_skill_els) - len(item_granted_els)
                spirit_scan = list(cand_spirit_list[:16])
                _seen_sp_scan = {s.name.lower() for s in spirit_scan}
                for _ex_sp in existing_spirit_objs:
                    if _ex_sp.name.lower() not in _seen_sp_scan and _ex_sp.name.lower() != main_gem.name.lower():
                        spirit_scan.append(_ex_sp)
                        _seen_sp_scan.add(_ex_sp.name.lower())
                util_scan = list(cand_util_groups[:14])
                total_steps_k = len(spirit_scan) + len(util_scan)
                step_k = 0
                allow_lin_k = is_lineage_allowed_for_tier(tier.name, char_lvl_k)

                # Greedy live PoB2 screening of Spirit buffs (strict Spirit + attribute budget).
                # Preserves valid existing/archetype utility Spirit buffs (e.g. Herald of Blood,
                # Time of Need, Magma Barrier, Iron Ward) whose clear/cleanse/trigger value PoB2
                # doesn't reflect in raw single-target boss DPS!
                for sp_g in spirit_scan:
                    if cancel_fn and cancel_fn():
                        break
                    if _non_item_count() >= _max_non_item_groups:
                        break
                    step_k += 1
                    sp_low = sp_g.name.lower()
                    if sp_low in ("ghost dance", "wind dancer") and cur_evasion_k < 400.0:
                        continue
                    if sp_low in existing_spirit_els_by_name:
                        sp_el = copy.deepcopy(existing_spirit_els_by_name[sp_low])
                    else:
                        sp_lvl = _cap_gem_level_for_attrs(sp_g, gem_lvl_k, cur_str_k, cur_dex_k, cur_int_k)
                        sp_gems_spec: list[dict[str, Any]] = [{"name": sp_g.name, "level": sp_lvl, "quality": 0}]
                        sp_fams_used: set[str] = set()
                        for raw_sp_sup, raw_sp_cost in SPIRIT_SUPPORT_MAP.get(sp_low, []):
                            if int(raw_sp_cost or 0) != 0:
                                continue
                            sup_o = gd.support_gems_by_name.get(raw_sp_sup) or gd.gems_by_name.get(raw_sp_sup)
                            if sup_o is None or not sup_o.is_support:
                                continue
                            if (sup_o.spirit_cost or 0) > 0:
                                continue
                            if not allow_lin_k and _is_lineage_sup(sup_o):
                                continue
                            if not gd.can_support_gem(sp_g, sup_o):
                                continue
                            sfams = _sup_fams(sup_o.name)
                            if sfams & sp_fams_used:
                                continue
                            slvl = _cap_gem_level_for_attrs(sup_o, min(20, char_lvl_k), cur_str_k, cur_dex_k, cur_int_k)
                            sp_gems_spec.append({"name": sup_o.name, "level": slvl, "quality": 0})
                            sp_fams_used.update(sfams)
                        sp_el = _build_xml_skill_el(f"Spirit ({sp_g.name})", sp_gems_spec, gd)
                    trial_els = [*kit_skill_els, sp_el]
                    trial_xml = _replace_xml_skill_groups(kit_xml, trial_els, main_group_idx=1)
                    trial_spirits = [*chosen_spirits, sp_g]
                    if is_spirit_minion_k:
                        trial_xml, ev_tr0, _ = _solve_xml_minion_count(w, trial_xml, main_gem, gd)
                    else:
                        ev_tr0 = w.evaluate_xml(trial_xml)
                    if not ev_tr0.ok:
                        continue
                    cfg_d = _earned_cfg_delta(trial_spirits, chosen_util_dicts, ev_tr0.stats)
                    if cfg_d:
                        trial_xml = _upsert_xml_config_inputs(trial_xml, cfg_d)
                        ev_tr0 = w.evaluate_xml(trial_xml)
                    if not ev_tr0.ok:
                        continue
                    # Reject Spirit overflow or newly introduced attribute requirement deficits
                    if float(ev_tr0.stats.spirit_unreserved or 0.0) < -0.5:
                        continue
                    if (
                        ev_tr0.stats.req_str > max(ev_tr0.stats.str_val, base_req_str) + 0.5
                        or ev_tr0.stats.req_dex > max(ev_tr0.stats.dex_val, base_req_dex) + 0.5
                        or ev_tr0.stats.req_int > max(ev_tr0.stats.int_val, base_req_int) + 0.5
                    ):
                        continue
                    ev_tr, sc_tr = _score_opt(ev_tr0, cur_main_sups_k, wits=kit_wits)
                    tr_dps = float(ev_tr.stats.effective_dps or 0.0)
                    tr_ehp = float(ev_tr.stats.total_ehp or 0.0)
                    keep_utility_sp = bool(
                        (sp_low in existing_spirit_els_by_name or (sp_low in picked_spirit_names_low and sp_low in _UTILITY_CLEAR_SPIRITS_LOW))
                        and tr_dps >= kit_best_dps * 0.995
                        and tr_ehp >= kit_best_ehp * 0.995
                        and sc_tr >= kit_best_score - 0.15
                    )
                    improved_sp = bool(
                        sc_tr > kit_best_score + 0.08
                        or (sc_tr >= kit_best_score - 1.0 and tr_dps >= kit_best_dps * 1.015 and tr_ehp >= kit_best_ehp * 0.98)
                        or (sc_tr >= kit_best_score - 1.0 and tr_ehp >= kit_best_ehp * 1.04 and tr_dps >= kit_best_dps * 0.98)
                        or keep_utility_sp
                    )
                    if improved_sp:
                        if is_spirit_minion_k:
                            _pt_s = _parse_xml_tree_and_skills(trial_xml, gd)
                            _mgi_s, _mgel_s, _, _ = _find_main_skill_group(_pt_s["skill_groups"], 1, main_gem.name, gd)
                            if _mgi_s >= 0 and _mgel_s is not None:
                                main_grp_el = copy.deepcopy(_mgel_s)
                                trial_els[0] = main_grp_el
                        kit_skill_els = trial_els
                        kit_xml = trial_xml
                        chosen_spirits = trial_spirits
                        ev_kit_best = ev_tr
                        kit_best_score = sc_tr
                        kit_best_dps = tr_dps
                        kit_best_ehp = tr_ehp
                    if step_cb is not None:
                        step_cb({
                            "phase": "skill_kit",
                            "step": step_k,
                            "total": max(1, total_steps_k),
                            "cand_score": round(float(sc_tr), 1),
                            "best_score": round(float(kit_best_score), 1),
                            "cand_dps": round(tr_dps, 0),
                            "cand_ehp": round(tr_ehp, 0),
                            "dps": round(kit_best_dps, 0),
                            "ehp": round(kit_best_ehp, 0),
                            "improved": improved_sp,
                            "message": f"Added Spirit buff: {sp_g.name}" if improved_sp else "",
                        })

                # Greedy live PoB2 screening of Utility / Debuff / Mobility / Defense groups.
                # Sibling combo partners (e.g. wall_shatter detonators like Stampede/Sunder/Earthquake)
                # are deferred to a mutually-exclusive partner tournament below so the imported partner
                # never locks out stronger sibling partners.
                sg_kit = get_synergy_graph(gd)
                sibling_combo_cands = list(
                    sg_kit.candidate_combo_partners(
                        main_gem, one_button=False, limit=6, weapon_type=weapon_type_k,
                    )
                )
                combo_partner_names_low = {c.partner_skill.strip().lower() for c in sibling_combo_cands}
                if combo_pair_k is not None:
                    combo_partner_names_low.add(combo_pair_k.partner_skill.strip().lower())
                # Detect any existing combo partner group in the user's build so it enters the tournament
                # with its real linked supports and fair support inheritance for challengers.
                incumbent_partner_name = ""
                incumbent_partner_el: ET.Element | None = None
                incumbent_partner_mech = combo_pair_k.mechanic if combo_pair_k is not None else (
                    sibling_combo_cands[0].mechanic if sibling_combo_cands else ""
                )
                for _ex_nm_low, _ex_el in existing_util_els_by_name.items():
                    _ex_lbl = str(_ex_el.attrib.get("label") or "")
                    if _ex_nm_low in combo_partner_names_low or (
                        needs_wall_shatter and _is_wall_shatter_detonator(_ex_nm_low, _ex_lbl)
                    ):
                        incumbent_partner_name = str(
                            (_ex_el.find("Gem").attrib.get("nameSpec", "") if _ex_el.find("Gem") is not None else _ex_nm_low)
                        ).strip()
                        incumbent_partner_el = _ex_el
                        combo_partner_names_low.add(_ex_nm_low)
                        break

                run_partner_tournament = bool(sibling_combo_cands or incumbent_partner_el is not None)
                has_wall_shatter_chosen = False
                chosen_mobility_cnt = 0
                chosen_mark_cnt = 0
                chosen_curse_cnt = 0
                chosen_defense_cnt = 0
                _max_curses_k = 2 if has_whispers_k else 1
                _practical_role_prefixes = (
                    "mobility", "defense", "clear", "curse", "mark", "warcry",
                    "offering", "pain offering", "muster", "empower", "exposure",
                    "utility", "buff", "detonator", "combo", "amplifier", "sigil",
                    "trigger", "boss payoff", "charge generator",
                )
                for ug in util_scan:
                    if cancel_fn and cancel_fn():
                        break
                    if _non_item_count() >= _max_non_item_groups:
                        break
                    step_k += 1
                    ug_gems_raw = list(ug.get("gems") or [])
                    if not ug_gems_raw:
                        continue
                    lead_nm = str(ug_gems_raw[0].get("name", "") or "").strip()
                    lead_low = lead_nm.lower()
                    if not lead_nm or lead_low == main_gem.name.lower():
                        continue
                    ug_lead_obj = gd.active_gems_by_name.get(lead_nm) or gd.gems_by_name.get(lead_nm)
                    if ug_lead_obj is None or ug_lead_obj.is_support:
                        continue
                    ug_label = str(ug.get("label") or lead_nm)
                    ug_label_low = ug_label.strip().lower()
                    if run_partner_tournament and (
                        lead_low in combo_partner_names_low
                        or (needs_wall_shatter and _is_wall_shatter_detonator(lead_nm, ug_label))
                    ):
                        continue
                    ug_tags_low = {t.lower() for t in (ug_lead_obj.tags or ())}
                    is_mob_ug = ug_label_low.startswith("mobility") or "travel" in ug_tags_low
                    is_mark_ug = ug_label_low.startswith("mark") or "mark" in ug_tags_low
                    is_curse_ug = ug_label_low.startswith("curse") or "curse" in ug_tags_low
                    is_def_ug = ug_label_low.startswith("defense") or bool(ug_tags_low & {"guard"})
                    is_existing_ug = lead_low in existing_util_els_by_name
                    if not is_existing_ug:
                        if is_mob_ug and chosen_mobility_cnt >= 1:
                            continue
                        if is_mark_ug and chosen_mark_cnt >= 1:
                            continue
                        if is_curse_ug and chosen_curse_cnt >= _max_curses_k:
                            continue
                        if is_def_ug and chosen_defense_cnt >= 1:
                            continue
                    is_shatter_ug = needs_wall_shatter and _is_wall_shatter_detonator(lead_nm, ug_label)
                    # Cap gem levels against character attributes so new curses/marks never trigger req warnings
                    capped_gems: list[dict[str, Any]] = []
                    for gdict in ug_gems_raw:
                        gn = str(gdict.get("name", "") or "").strip()
                        gi_u = gd.gems_by_name.get(gn) or gd.support_gems_by_name.get(gn)
                        gl = int(gdict.get("level", gem_lvl_k) or gem_lvl_k)
                        if gi_u is not None:
                            gl = _cap_gem_level_for_attrs(gi_u, gl, cur_str_k, cur_dex_k, cur_int_k)
                        capped_gems.append({"name": gn, "level": gl, "quality": int(gdict.get("quality", 0) or 0)})
                    if is_existing_ug:
                        ug_el = copy.deepcopy(existing_util_els_by_name[lead_low])
                        for _ge_ex in ug_el.findall("Gem"):
                            _gn_ex = str(_ge_ex.attrib.get("nameSpec", "") or "").strip()
                            _gi_ex = gd.gems_by_name.get(_gn_ex) or gd.support_gems_by_name.get(_gn_ex)
                            if _gi_ex is not None:
                                _cur_gl = int(_ge_ex.attrib.get("level", gem_lvl_k) or gem_lvl_k)
                                _ge_ex.attrib["level"] = str(_cap_gem_level_for_attrs(_gi_ex, _cur_gl, cur_str_k, cur_dex_k, cur_int_k))
                    else:
                        ug_el = _build_xml_skill_el(ug_label, capped_gems, gd)
                    trial_els = [*kit_skill_els, ug_el]
                    trial_xml = _replace_xml_skill_groups(kit_xml, trial_els, main_group_idx=1)
                    trial_utils = [*chosen_util_dicts, {**ug, "gems": capped_gems}]
                    ev_tr0 = w.evaluate_xml(trial_xml)
                    if not ev_tr0.ok:
                        continue
                    cfg_d = _earned_cfg_delta(chosen_spirits, trial_utils, ev_tr0.stats)
                    if cfg_d:
                        trial_xml = _upsert_xml_config_inputs(trial_xml, cfg_d)
                        ev_tr0 = w.evaluate_xml(trial_xml)
                    if not ev_tr0.ok:
                        continue
                    if float(ev_tr0.stats.spirit_unreserved or 0.0) < min(0.0, base_kit_spirit_unres) - 0.5:
                        continue
                    if (
                        ev_tr0.stats.req_str > max(ev_tr0.stats.str_val, base_req_str) + 0.5
                        or ev_tr0.stats.req_dex > max(ev_tr0.stats.dex_val, base_req_dex) + 0.5
                        or ev_tr0.stats.req_int > max(ev_tr0.stats.int_val, base_req_int) + 0.5
                    ):
                        continue
                    insp_tr = w.inspect_xml(trial_xml)
                    trial_wits = _normalize_witnesses_for_main(insp_tr.get("groupWitnesses") or [], 1)
                    ev_tr, sc_tr = _score_opt(ev_tr0, cur_main_sups_k, wits=trial_wits)
                    tr_dps = float(ev_tr.stats.effective_dps or 0.0)
                    tr_ehp = float(ev_tr.stats.total_ehp or 0.0)
                    keep_mandatory_shatter = bool(
                        is_shatter_ug
                        and not has_wall_shatter_chosen
                        and tr_dps >= kit_best_dps * 0.90
                        and tr_ehp >= kit_best_ehp * 0.95
                    )
                    keep_practical_ug = bool(
                        (is_existing_ug or ug_label_low.startswith(_practical_role_prefixes))
                        and tr_dps >= kit_best_dps * 0.995
                        and tr_ehp >= kit_best_ehp * 0.995
                        and sc_tr >= kit_best_score - 0.15
                    )
                    improved_ug = bool(
                        keep_mandatory_shatter
                        or keep_practical_ug
                        or sc_tr > kit_best_score + 0.08
                        or (sc_tr >= kit_best_score - 1.0 and tr_dps >= kit_best_dps * 1.015 and tr_ehp >= kit_best_ehp * 0.98)
                        or (sc_tr >= kit_best_score - 1.0 and tr_ehp >= kit_best_ehp * 1.04 and tr_dps >= kit_best_dps * 0.98)
                    )
                    if improved_ug:
                        kit_skill_els = trial_els
                        kit_xml = trial_xml
                        kit_wits = trial_wits
                        chosen_util_dicts = trial_utils
                        ev_kit_best = ev_tr
                        kit_best_score = sc_tr
                        kit_best_dps = tr_dps
                        kit_best_ehp = tr_ehp
                        if is_shatter_ug:
                            has_wall_shatter_chosen = True
                        if is_mob_ug:
                            chosen_mobility_cnt += 1
                        if is_mark_ug:
                            chosen_mark_cnt += 1
                        if is_curse_ug:
                            chosen_curse_cnt += 1
                        if is_def_ug:
                            chosen_defense_cnt += 1
                    if step_cb is not None:
                        step_cb({
                            "phase": "skill_kit",
                            "step": step_k,
                            "total": max(1, total_steps_k),
                            "cand_score": round(float(sc_tr), 1),
                            "best_score": round(float(kit_best_score), 1),
                            "cand_dps": round(tr_dps, 0),
                            "cand_ehp": round(tr_ehp, 0),
                            "dps": round(kit_best_dps, 0),
                            "ehp": round(kit_best_ehp, 0),
                            "improved": improved_ug,
                            "message": f"Added skill synergy: {lead_nm}" if improved_ug else "",
                        })

                # Mutually-exclusive Combo Partner Tournament:
                # Compare incumbent partner vs legal sibling partners of the same mechanic on an
                # apples-to-apples support link budget using real rotation pricing, ResolvedSkillGeometry,
                # PackClearOption (best of main / partner_standalone / combo), and HC/SC boss safety.
                if run_partner_tournament and _non_item_count() < _max_non_item_groups and not (cancel_fn and cancel_fn()):
                    tourn_pairs: list[Any] = []
                    seen_tp: set[str] = set()
                    if incumbent_partner_name:
                        inc_low_t = incumbent_partner_name.lower()
                        inc_cp = next(
                            (c for c in sibling_combo_cands if c.partner_skill.strip().lower() == inc_low_t),
                            None,
                        )
                        if inc_cp is None:
                            from poe2_engine.boss_states import shield_wall_shatter_allowed
                            from poe2_engine.synergy import ComboPair
                            inc_gem_obj = gd.find_gem(incumbent_partner_name) if gd is not None else None
                            inc_tags_w = tuple(inc_gem_obj.tags) if inc_gem_obj is not None else ()
                            allow_inc_slammed = needs_wall_shatter and shield_wall_shatter_allowed(
                                incumbent_partner_name, inc_tags_w, source="pob_optimizer"
                            )
                            inc_cp = ComboPair(
                                main_skill=main_gem.name,
                                partner_skill=incumbent_partner_name,
                                mechanic=incumbent_partner_mech or ("wall_shatter" if needs_wall_shatter else "combo"),
                                role="co_dps_payoff",
                                include_partner_in_full_dps=True,
                                rotation_dps_mult=0.55,
                                earned_config={"conditionShieldWallSlammed": True} if allow_inc_slammed else {},
                            )
                        tourn_pairs.append(inc_cp)
                        seen_tp.add(inc_low_t)
                    for sc_cp in sibling_combo_cands:
                        sl_cp = sc_cp.partner_skill.strip().lower()
                        if sl_cp in seen_tp:
                            continue
                        if incumbent_partner_mech and sc_cp.mechanic != incumbent_partner_mech:
                            continue
                        tourn_pairs.append(sc_cp)
                        seen_tp.add(sl_cp)
                        if len(tourn_pairs) >= (5 if needs_wall_shatter and incumbent_partner_name else 4):
                            break

                    # Extract incumbent partner's supports & link count so challengers compete fairly
                    inc_sup_names: list[str] = []
                    if incumbent_partner_el is not None:
                        for _ge_i in incumbent_partner_el.findall("Gem")[1:]:
                            _sn_i = str(_ge_i.attrib.get("nameSpec", "") or "").strip()
                            if _sn_i and _ge_i.get("enabled", "true").lower() != "false":
                                inc_sup_names.append(_sn_i)
                    main_lineage_low = {
                        sn.lower()
                        for sn in cur_main_sups_k
                        if (so_m := (gd.support_gems_by_name.get(sn) or gd.gems_by_name.get(sn))) is not None
                        and _is_lineage_sup(so_m)
                    }
                    target_p_sups = (min(5, len(inc_sup_names)) if needs_wall_shatter and incumbent_partner_el is not None
                                     else max(3, min(5, len(inc_sup_names))))

                    best_tp: dict[str, Any] | None = None
                    starved_queue: list[dict[str, Any]] = []
                    def resolve_partners(probes):
                        # Prime each generator through the attribute/Spirit checks.
                        results = [None] * len(probes)
                        waiting, jobs = [], []
                        for i, probe in enumerate(probes):
                            try:
                                xml = next(probe)
                            except StopIteration as done:
                                results[i] = done.value
                                continue
                            waiting.append((i, probe))
                            jobs.append(dict(kind="price", skill=main_gem.name, supports=cur_main_sups_k, xml=xml))

                        def price(job):
                            try:
                                return _price_and_cache_xml(job["xml"], cur_main_sups_k, 1)
                            except _PartnerRetry as retry:
                                return retry
                            except ValueError:
                                return None

                        prices = yield from _ordered_probes(jobs, price, parallel)
                        for (i, probe), priced in zip(waiting, prices):
                            try:
                                probe.send(priced)
                            except StopIteration as done:
                                results[i] = done.value
                        return results

                    from .partner_screen import _eligible
                    from .mechanic_primitives import load_verified_interactions
                    from .progression_skills import _fits

                    registry = load_verified_interactions() if needs_wall_shatter else None
                    partners = []
                    for cand_cp in tourn_pairs:
                        if cancel_fn and cancel_fn():
                            break
                        p_name_t = cand_cp.partner_skill.strip()
                        p_gem_t = gd.active_gems_by_name.get(p_name_t) or gd.gems_by_name.get(p_name_t)
                        if p_gem_t is None or p_gem_t.is_support:
                            continue
                        if needs_wall_shatter and (
                            p_gem_t.unlock_level > char_lvl_k or not _eligible(main_gem, p_gem_t, registry)
                        ):
                            continue
                        p_low_t = p_name_t.lower()
                        p_lbl_t = f"Co-DPS ({p_gem_t.name} [{cand_cp.mechanic}])"
                        if incumbent_partner_el is not None and p_low_t == incumbent_partner_name.lower():
                            cand_p_el = copy.deepcopy(incumbent_partner_el)
                            cand_p_gems_spec = [
                                {
                                    "name": str(g.attrib.get("nameSpec", "") or "").strip(),
                                    "level": int(g.attrib.get("level", gem_lvl_k) or gem_lvl_k),
                                    "quality": int(g.attrib.get("quality", 0) or 0),
                                    "enabled": g.get("enabled", "true").lower() != "false",
                                }
                                for g in cand_p_el.findall("Gem")
                                if str(g.attrib.get("nameSpec", "") or "").strip()
                            ]
                        else:
                            p_lvl_t = _cap_gem_level_for_attrs(p_gem_t, gem_lvl_k, cur_str_k, cur_dex_k, cur_int_k)
                            cand_p_gems_spec = [{"name": p_gem_t.name, "level": p_lvl_t, "quality": 20}]
                            used_pfams: set[str] = set()
                            # 1. Inherit compatible supports from incumbent partner group first
                            for sn_in in inc_sup_names:
                                if len(cand_p_gems_spec) - 1 >= target_p_sups:
                                    break
                                so_in = gd.support_gems_by_name.get(sn_in) or gd.gems_by_name.get(sn_in)
                                if so_in is None or not so_in.is_support:
                                    continue
                                if not allow_lin_k and _is_lineage_sup(so_in):
                                    continue
                                if so_in.name.lower() in main_lineage_low:
                                    continue
                                if not gd.can_support_gem(p_gem_t, so_in):
                                    continue
                                fams_in = _sup_fams(so_in.name)
                                if fams_in & used_pfams:
                                    continue
                                sl_in = _cap_gem_level_for_attrs(so_in, min(20, char_lvl_k), cur_str_k, cur_dex_k, cur_int_k)
                                cand_p_gems_spec.append({"name": so_in.name, "level": sl_in, "quality": 0})
                                used_pfams.update(fams_in)
                            # 2. Pad any remaining slots with legal compatible supports for this partner
                            if len(cand_p_gems_spec) - 1 < target_p_sups:
                                for so_pad in gd.get_compatible_supports(
                                    p_gem_t, max_level=char_lvl_k, limit=18, allow_lineage=False,
                                ):
                                    if len(cand_p_gems_spec) - 1 >= target_p_sups:
                                        break
                                    if so_pad.name.lower().startswith(("lifetap", "atalui", "extraction", "elemental focus", "elemental confluence", "elemental armament iii", "planned fuse")):
                                        continue
                                    if not gd.can_support_gem(p_gem_t, so_pad):
                                        continue
                                    fams_p = _sup_fams(so_pad.name)
                                    if fams_p & used_pfams:
                                        continue
                                    sl_p = _cap_gem_level_for_attrs(so_pad, min(20, char_lvl_k), cur_str_k, cur_dex_k, cur_int_k)
                                    cand_p_gems_spec.append({"name": so_pad.name, "level": sl_p, "quality": 0})
                                    used_pfams.update(fams_p)
                            cand_p_el = _build_xml_skill_el(
                                p_lbl_t,
                                cand_p_gems_spec,
                                gd,
                                include_in_full_dps=bool(cand_cp.include_partner_in_full_dps),
                            )

                        def _eval_partner_spec(
                            p_gems_in: list[dict[str, Any]],
                            p_el_in: ET.Element,
                            *,
                            _cand_cp: Any = cand_cp,
                            _p_gem_t: GemInfo = p_gem_t,
                            _p_lbl_t: str = p_lbl_t,
                        ):
                            trial_p_els = [*kit_skill_els, p_el_in]
                            trial_p_xml = _replace_xml_skill_groups(kit_xml, trial_p_els, main_group_idx=1)
                            trial_p_utils = [*chosen_util_dicts, {"label": _p_lbl_t, "gems": p_gems_in}]
                            ev_p0 = w.evaluate_xml(trial_p_xml)
                            if not ev_p0.ok:
                                return None, None, False
                            from .combat_mechanics import restrict_unproven_config
                            # Never leak raw unverified elemental/infusion config flags from synergy pairs into XMLs!
                            _RAW_ELE_OR_INF_SKIP = {
                                "conditionEnemyIgnited",
                                "conditionEnemyShocked",
                                "conditionEnemyChilled",
                                "conditionEnemyHeavyStunned",
                                "conditionInfusionConsumedRecently",
                                "conditionHaveFireInfusion",
                                "conditionCollectedFireInfusionInPast8Sec",
                                "firestormFireInfused",
                                "arcLightningInfused",
                                "usePowerCharges",
                                "useFrenzyCharges",
                            }
                            cfg_p = {
                                k: v for k, v in dict(_cand_cp.earned_config or {}).items()
                                if k not in _RAW_ELE_OR_INF_SKIP
                            }
                            cfg_p.update(_earned_cfg_delta(chosen_spirits, trial_p_utils, ev_p0.stats))
                            restrict_unproven_config(cfg_p, main_gem)
                            if cfg_p:
                                trial_p_xml = _upsert_xml_config_inputs(trial_p_xml, cfg_p)
                                ev_p0 = w.evaluate_xml(trial_p_xml)
                            if not ev_p0.ok:
                                return None, None, False
                            if float(ev_p0.stats.spirit_unreserved or 0.0) < min(0.0, base_kit_spirit_unres) - 0.5:
                                return None, ev_p0, False
                            if (
                                ev_p0.stats.req_str > max(ev_p0.stats.str_val, base_req_str) + 0.5
                                or ev_p0.stats.req_dex > max(ev_p0.stats.dex_val, base_req_dex) + 0.5
                                or ev_p0.stats.req_int > max(ev_p0.stats.int_val, base_req_int) + 0.5
                            ):
                                return None, ev_p0, False
                            priced = yield trial_p_xml
                            if isinstance(priced, _PartnerRetry):
                                retry = priced if priced.partner == _p_gem_t.name else None
                                return None, ev_p0, retry
                            if priced is None:
                                return None, ev_p0, False
                            conf_p_xml, raw_p_ev, dps_p, duty_p, rage_p = priced
                            if needs_wall_shatter:
                                st = raw_p_ev.stats
                                valid = (raw_p_ev.ok and raw_p_ev.main_skill_name == main_gem.name
                                         and st.spirit_unreserved >= 0 and not st.disabled_item_slots
                                         and st.req_str <= st.str_val and st.req_dex <= st.dex_val
                                         and st.req_int <= st.int_val)
                                try:
                                    _check_partner_payment((rage_p or {}).get("payment"), _p_gem_t.name, dps_p, valid=valid)
                                except ValueError:
                                    return None, ev_p0, False
                            verified_cache[trial_p_xml] = verified_cache[priced[0]] = priced
                            try:
                                paid_p_ev = _encounter_view(raw_p_ev, dps_p, duty_p, rage_p, conf_p_xml, _cand_cp)
                            except ValueError:
                                return None, ev_p0, False
                            pob_sc_p = _calc_score(paid_p_ev)
                            comparison = (_calc_score(raw_p_ev)
                                          if needs_wall_shatter else pob_sc_p)
                            joint_p = _partner_comparison(
                                lambda **runs: _sim_with_geometry(paid_p_ev, **runs),
                                comparison, paid=needs_wall_shatter, seed=70_000 + int(rng_seed or 0),
                            )
                            return (
                                {
                                    "name": _p_gem_t.name,
                                    "cp": _cand_cp,
                                    "el": p_el_in,
                                    "xml": conf_p_xml,
                                    "raw_ev": raw_p_ev,
                                    "paid_ev": paid_p_ev,
                                    "dps": dps_p,
                                    "duty": duty_p,
                                    "rage": rage_p,
                                    "pob_score": pob_sc_p,
                                    "joint": joint_p,
                                    "util_dict": {"label": _p_lbl_t, "gems": p_gems_in},
                                },
                                ev_p0,
                                False,
                            )

                        partners.append((cand_cp, p_gem_t, p_lbl_t, cand_p_gems_spec, cand_p_el, _eval_partner_spec,
                                         _eval_partner_spec(cand_p_gems_spec, cand_p_el)))

                    outcomes = yield from resolve_partners([item[-1] for item in partners])
                    for partner, outcome in zip(partners, outcomes):
                        cand_cp, p_gem_t, p_lbl_t, cand_p_gems_spec, cand_p_el, _eval_partner_spec, _ = partner
                        cand_res, ev_p0_base, stalled_base = outcome

                        # Check whether this partner's paid rotation is resource-starved; defer sustain tuning
                        # to Phase B below after ranking the measured candidates.
                        starved_p = bool(stalled_base)
                        mana_starved_p = bool(stalled_base and stalled_base.mana)
                        life_starved_p = bool(stalled_base and stalled_base.life)
                        wait_s_p = 0.0
                        if cand_res is not None:
                            pay_p = (cand_res.get("rage") or {}).get("payment") if isinstance(cand_res.get("rage"), dict) else None
                            if isinstance(pay_p, dict):
                                wait_s_p, needs_mana, needs_life = payment_pressure(pay_p)
                                if needs_mana or needs_life:
                                    starved_p = True
                                    mana_starved_p = needs_mana
                                    life_starved_p = needs_life
                            else:
                                paid_chk_p = evaluate_paid_boss_cycle(
                                    main_gem,
                                    _sup_objs_from_names(cur_main_sups_k),
                                    cand_res["raw_ev"].stats,
                                    cand_res["raw_ev"].group_witnesses,
                                    game_data=gd,
                                )
                                m_thr_p = float(paid_chk_p.mana_throttle_mult or 1.0)
                                if m_thr_p < 0.90:
                                    starved_p = True
                                    mana_starved_p = True
                                    wait_s_p = 60.0 * (1.0 - m_thr_p)

                        if starved_p and len(cand_p_gems_spec) >= 2 and len(cand_p_el.findall("Gem")) == len(cand_p_gems_spec):
                            base_dps_q = float(cand_res["dps"]) if cand_res is not None else 0.0
                            priority = (repair_priority(base_dps_q, wait_s_p, base_dps_q if needs_wall_shatter else cand_res["joint"])
                                        if cand_res is not None else (0.0, 0.0))
                            starved_queue.append({
                                "p_gem_t": p_gem_t,
                                "p_lbl_t": p_lbl_t,
                                "cand_p_gems_spec": cand_p_gems_spec,
                                "partner_group": cand_p_el,
                                "cand_res": cand_res,
                                "ev_p0_base": ev_p0_base,
                                "mana_starved": mana_starved_p,
                                "life_starved": life_starved_p,
                                "priority": priority,
                                "eval_fn": _eval_partner_spec,
                            })

                        if cand_res is None:
                            continue
                        if _prefer_partner(cand_res, best_tp, needs_wall_shatter):
                            best_tp = cand_res

                    for sq in repair_finalists(starved_queue, key=lambda q: q["priority"]):
                        if cancel_fn and cancel_fn():
                            break
                        p_gem_s = sq["p_gem_t"]
                        p_lbl_s = sq["p_lbl_t"]
                        p_gems_s = sq["cand_p_gems_spec"]
                        cand_res_s = sq["cand_res"]
                        ev_p0_s = sq["ev_p0_base"]
                        eval_fn_s = sq["eval_fn"]
                        stats_guard_s = (
                            cand_res_s["raw_ev"].stats
                            if cand_res_s is not None
                            else (ev_p0_s.stats if ev_p0_s is not None else None)
                        )
                        existing_pfams: set[str] = set()
                        for _pg_s in p_gems_s[1:]:
                            existing_pfams.update(_sup_fams(str(_pg_s.get("name", "") or "")))
                        sustain_cands_p = candidate_partner_sustain_supports(
                            p_gem_s,
                            gd,
                            max_level=char_lvl_k,
                            stats=stats_guard_s,
                            exclude_families=existing_pfams,
                            mana_starved=sq["mana_starved"],
                            life_starved=sq["life_starved"],
                            limit=2 if needs_wall_shatter else 3,
                        )
                        if not sustain_cands_p:
                            continue
                        # Pick the weakest damage support slot via live PoB2 leave-one-out on the partner group
                        p_sup_specs = p_gems_s[1:]
                        attached = [gd.gems_by_name.get(g["name"]) or gd.support_gems_by_name.get(g["name"])
                                    for g in p_sup_specs]
                        if needs_wall_shatter and not all(attached):
                            continue
                        drop_slot = None if needs_wall_shatter else len(p_sup_specs) - 1
                        if needs_wall_shatter or len(p_sup_specs) > 1:
                            removal_probes = []
                            removals = []
                            p_grp_idx_loo = len(kit_skill_els) + 1
                            for _si_loo in range(len(p_sup_specs)):
                                _sn_loo = str(p_sup_specs[_si_loo].get("name", "") or "")
                                _so_loo = gd.support_gems_by_name.get(_sn_loo) or gd.gems_by_name.get(_sn_loo)
                                _is_nonlin_loo = not (_so_loo is not None and _is_lineage_sup(_so_loo))
                                if needs_wall_shatter and (not _is_nonlin_loo or not p_sup_specs[_si_loo].get("enabled", True)):
                                    continue
                                _loo_el = copy.deepcopy(sq["partner_group"])
                                _loo_el.remove(_loo_el.findall("Gem")[_si_loo + 1])
                                _loo_xml = _replace_xml_skill_groups(
                                    kit_xml, [*kit_skill_els, _loo_el], main_group_idx=p_grp_idx_loo,
                                )
                                removals.append((_si_loo, _is_nonlin_loo, _loo_xml))
                            removal_evs = yield from evaluate_batch([row[2] for row in removals])
                            for (_si_loo, _is_nonlin_loo, _), _ev_loo in zip(removals, removal_evs):
                                if needs_wall_shatter and (not _ev_loo.ok or _ev_loo.main_skill_name != p_gem_s.name):
                                    continue
                                _rem_dps = float(_ev_loo.stats.effective_dps or 0.0) if _ev_loo.ok else -1.0
                                removal_probes.append((_si_loo, _rem_dps, _is_nonlin_loo))
                            drop_slot = weakest_slot(removal_probes, drop_slot)

                        if drop_slot is None:
                            continue
                        low_wait_hits = 0
                        swaps = []
                        for sust_g in sustain_cands_p:
                            if cancel_fn and cancel_fn():
                                break
                            if needs_wall_shatter and not _fits(gd, p_gem_s, sust_g, attached, char_lvl_k):
                                continue
                            sust_lvl = _cap_gem_level_for_attrs(
                                sust_g, min(20, char_lvl_k), cur_str_k, cur_dex_k, cur_int_k,
                            )
                            swapped_p_gems = [
                                p_gems_s[0],
                                *[
                                    ({"name": sust_g.name, "level": sust_lvl, "quality": 0} if _j == drop_slot else _s_sp)
                                    for _j, _s_sp in enumerate(p_sup_specs)
                                ],
                            ]
                            # Leave set bindings, other links and their enabled states intact.
                            swapped_p_el = copy.deepcopy(sq["partner_group"])
                            old_link = swapped_p_el.findall("Gem")[drop_slot + 1]
                            new_link = _build_xml_skill_el(p_lbl_s, [swapped_p_gems[drop_slot + 1]], gd)[0]
                            swapped_p_el[list(swapped_p_el).index(old_link)] = new_link
                            swaps.append(eval_fn_s(swapped_p_gems, swapped_p_el))

                        # The first two always run. Keep the third conditional.
                        first = yield from resolve_partners(swaps[:2])
                        for swap_idx in range(len(swaps)):
                            if low_wait_hits >= 2 or (cancel_fn and cancel_fn()):
                                break
                            if swap_idx < len(first):
                                swapped_res, _, _ = first[swap_idx]
                            else:
                                swapped_res, _, _ = (yield from resolve_partners([swaps[swap_idx]]))[0]
                            if swapped_res is None:
                                continue
                            sw_pay = (swapped_res.get("rage") or {}).get("payment") if isinstance(swapped_res.get("rage"), dict) else None
                            if isinstance(sw_pay, dict) and float(sw_pay.get("waiting", 0.0) or 0.0) <= 2.0:
                                low_wait_hits += 1
                            if _prefer_partner(swapped_res, cand_res_s, needs_wall_shatter):
                                cand_res_s = swapped_res

                        if cand_res_s is not None and _prefer_partner(cand_res_s, best_tp, needs_wall_shatter):
                            best_tp = cand_res_s

                    if best_tp is not None:
                        kit_skill_els = [*kit_skill_els, best_tp["el"]]
                        kit_xml = best_tp["xml"]
                        kit_wits = best_tp["raw_ev"].group_witnesses
                        chosen_util_dicts = [*chosen_util_dicts, best_tp["util_dict"]]
                        ev_kit_best = best_tp["paid_ev"]
                        kit_best_score = best_tp["pob_score"]
                        kit_best_dps = float(best_tp["dps"])
                        kit_best_ehp = float(best_tp["paid_ev"].stats.total_ehp or 0.0)
                        _update_paid_scale(best_tp["raw_ev"], cur_main_sups_k, kit_wits, best_tp["dps"])
                        if step_cb is not None:
                            swapped_msg = (
                                f"Swapped combo partner: {incumbent_partner_name} → {best_tp['name']}"
                                if incumbent_partner_name and best_tp["name"].lower() != incumbent_partner_name.lower()
                                else f"Verified combo partner: {best_tp['name']}"
                            )
                            step_cb({
                                "phase": "skill_kit",
                                "step": max(1, total_steps_k),
                                "total": max(1, total_steps_k),
                                "cand_score": round(float(kit_best_score), 1),
                                "best_score": round(float(kit_best_score), 1),
                                "cand_dps": round(kit_best_dps, 0),
                                "cand_ehp": round(kit_best_ehp, 0),
                                "dps": round(kit_best_dps, 0),
                                "ehp": round(kit_best_ehp, 0),
                                "improved": True,
                                "message": swapped_msg,
                            })

                # Verify rebuilt kit with real `_price_xml_rotation` before adopting into working_xml
                if is_spirit_minion_k:
                    kit_xml, _, _ = _solve_xml_minion_count(w, kit_xml, main_gem, gd)
                try:
                    kit_conf_xml, ev_kit_raw, kit_dps, kit_duty, kit_rage = _price_and_cache_xml(
                        kit_xml, cur_main_sups_k, 1,
                    )
                    new_wits = ev_kit_raw.group_witnesses
                    ev_kit_ver = _paid_view(ev_kit_raw, kit_dps, kit_duty, kit_rage)
                    kit_ver_score = _calc_score(ev_kit_ver)
                except ValueError:
                    ev_kit_raw = None
                    ev_kit_ver = None
                    kit_ver_score = -1e9
                    new_wits = norm_witnesses
                    kit_conf_xml = kit_xml
                if ev_kit_ver is not None and ev_kit_ver.ok:
                    ver_dps = float(ev_kit_ver.stats.effective_dps or 0.0)
                    ver_ehp = float(ev_kit_ver.stats.total_ehp or 0.0)
                    cur_dps_k = float(cur_ev.stats.effective_dps or 0.0)
                    cur_ehp_k = float(cur_ev.stats.total_ehp or 0.0)
                    added_practical_non_regressing = bool(
                        len(kit_skill_els) > orig_enabled_all_cnt
                        and ver_dps >= cur_dps_k * 0.995
                        and ver_ehp >= cur_ehp_k * 0.995
                    )
                    if kit_ver_score >= cur_score - 0.5 and (
                        kit_ver_score > cur_score + 0.05
                        or ver_dps >= cur_dps_k * 1.01
                        or ver_ehp >= cur_ehp_k * 1.03
                        or added_practical_non_regressing
                    ):
                        active_sup_names_ref[0] = list(cur_main_sups_k)
                        _update_paid_scale(ev_kit_raw, cur_main_sups_k, new_wits, kit_dps)
                        if kit_conf_xml != orig_xml:
                            verified_checkpoints.append(kit_conf_xml)
                        return kit_conf_xml, ev_kit_ver, kit_ver_score, new_wits
                w.evaluate_xml(cur_xml)
                return cur_xml, cur_ev, cur_score, norm_witnesses

            def _run_support_pass(cur_xml: str, cur_ev: EvaluationResult, cur_score: float, round_label: str) -> tuple[str, EvaluationResult, float]:
                nonlocal norm_witnesses
                p_cur = _parse_xml_tree_and_skills(cur_xml, gd)
                g_i, _, _, sup_els = _find_main_skill_group(
                    p_cur["skill_groups"], p_cur["main_group_idx"], main_gem.name, gd
                )
                if g_i < 0 or not sup_els:
                    return cur_xml, cur_ev, cur_score
                _emit(f"Screening support gems ({round_label}, {len(sup_els)} slots)...")
                allow_lin = is_lineage_allowed_for_tier(tier.name, cur_ev.character_level or 90)
                is_ci = _infer_defense_profile(cur_ev, p_cur["keystones"]).startswith("ci_")
                # Detect builds that depend on Elemental Ailments (CoEA, Heralds, Combat Frenzy, Biting Frost, Blackflame, Embitter)
                # so we never slot "Elemental Focus" ("cannot inflict Elemental Ailments")!
                all_gem_names_low = {
                    str(ge.attrib.get("nameSpec", "") or "").strip().lower()
                    for sg in p_cur["skill_groups"]
                    if str(sg.attrib.get("enabled", "true")).lower() != "false"
                    for ge in sg.findall("Gem")
                    if str(ge.attrib.get("enabled", "true")).lower() != "false"
                }
                all_not_low = {n.lower() for n in p_cur["notables"]} | {k.lower() for k in p_cur["keystones"]}
                all_uni_low = {u.lower() for u in orig_lists.get("uniques", [])}
                _, cur_anoint_chk = _extract_amulet_anoint(cur_xml)
                if cur_anoint_chk:
                    all_not_low.add(cur_anoint_chk.lower())
                ailment_dependent = bool(
                    any(k in all_gem_names_low for k in (
                        "cast on elemental ailment", "cast on freeze", "cast on shock", "cast on ignite",
                        "herald of ice", "herald of thunder", "herald of ash", "combat frenzy",
                        "embitter", "ice bite", "ice bite ii", "innervate", "wildfire",
                        "lightning conduit", "snap",
                    ))
                    or any(
                        u_kw in u
                        for u in all_uni_low
                        for u_kw in (
                            "blackflame", "call of the brotherhood", "blueflame",
                            "yoke of suffering", "the taming", "the flame of hope",
                            "beira's anguish", "birth of fury",
                        )
                    )
                    or any(k in all_not_low for k in (
                        "biting frost", "heart of ice", "flamekeeper", "burn away",
                        "strike twice", "shocking limit", "breath of lightning",
                        "harness the elements",
                    ))
                    or float(getattr(cur_ev.stats, "shock_chance", 0.0) or 0.0) >= 25.0
                    or cur_ev.stats.total_dot_dps > cur_ev.stats.effective_dps * 0.25
                )
                has_yoke = any("yoke of suffering" in u for u in all_uni_low)
                has_original_sin = any("original sin" in u for u in all_uni_low)
                chaos_heavy = float(getattr(cur_ev.stats, "chaos_dps", 0.0) or 0.0) > float(cur_ev.stats.effective_dps or 0.0) * 0.20
                is_eternal_life_es = bool(getattr(cur_ev.stats, "eternal_life", False) and cur_ev.stats.energy_shield > 100.0)
                low_life_recovery = bool(
                    not is_ci
                    and (asc.name.strip().lower() != "blood mage")
                    and (
                        is_eternal_life_es
                        or (
                            float(getattr(cur_ev.stats, "life_cost", 0.0) or 0.0) <= 0.5
                            and (
                                max(0.0, cur_ev.stats.life_regen)
                                + max(0.0, cur_ev.stats.life_leech_rate)
                                + max(0.0, cur_ev.stats.life_on_hit_rate)
                            ) < max(40.0, cur_ev.stats.life * 0.03)
                        )
                    )
                )
                mg_tags_low = {str(t).lower() for t in (getattr(main_gem, "tags", None) or ())}
                is_ranged_main = bool(
                    ("bow" in mg_tags_low or "crossbow" in mg_tags_low or "spell" in mg_tags_low or "projectile" in mg_tags_low)
                    and "melee" not in mg_tags_low
                )
                is_minion_main = "minion" in mg_tags_low

                def _is_ci_banned_support(sup: GemInfo) -> bool:
                    sn = sup.name.lower()
                    fams = {str(f).lower() for f in (getattr(sup, "gem_families", None) or ())}
                    return sn in ("lifetap", "extraction", "atalui's bloodletting") or "lifetap" in fams or "atalui" in sn

                existing_sup_low = {str(ge.attrib.get("nameSpec", "") or "").strip().lower() for ge in sup_els}
                already_has_conc = any(sn.startswith("concentrated area") for sn in existing_sup_low)
                is_totem_main = "totem" in mg_tags_low
                cannot_keep_full_mana = bool(
                    getattr(cur_ev.stats, "has_infernal_flame", False)
                    or getattr(cur_ev.stats, "blood_magic", False)
                    or float(cur_ev.stats.mana or 0.0) <= 0.0
                    or (float(cur_ev.stats.mana_cost or 0.0) * max(0.5, float(cur_ev.stats.speed or 1.0)))
                    > max(15.0, float(cur_ev.stats.mana_regen or 0.0) * 1.05)
                )

                cand_sups = [
                    s for s in gd.get_compatible_supports(
                        main_gem,
                        max_level=cur_ev.character_level or 90,
                        limit=32,
                        allow_lineage=allow_lin,
                    )
                    if s.name.lower() not in ("hourglass", "atziri's allure")
                    and not (_is_lineage_sup(s) and s.name.lower() not in existing_sup_low and not (was_hydrated or optimize_gear or optimize_skill_kit))
                    and not (s.name.lower().startswith("concentrated area") and not already_has_conc and not was_hydrated)
                    and not ((is_totem_main or cannot_keep_full_mana) and s.name.lower().startswith("zenith"))
                    and not ((is_ci or low_life_recovery) and _is_ci_banned_support(s))
                    and not (ailment_dependent and s.name.lower() in ("elemental focus", "elemental confluence", "elemental armament iii", "excoriate"))
                    and not (s.name.lower() == "planned fuse" and not any(
                        sg_i != g_i and sg_other.get("enabled", True)
                        and any(
                            is_usable_detonator(gd.gems_by_name.get(str(ge.attrib.get("nameSpec", "") or "").strip()))
                            for ge in sg_other.get("gems", ())
                            if str(ge.attrib.get("enabled", "true")).lower() != "false"
                        )
                        for sg_i, sg_other in enumerate(p_cur["skill_groups"])
                    ))
                    and not (has_yoke and s.name.lower() == "immolate")
                    and not (is_ranged_main and s.name.lower().startswith("close combat"))
                    and not ((is_minion_main or has_original_sin or chaos_heavy or ailment_dependent) and s.name.lower().startswith("brutality"))
                ]
                skills_payload = _xml_skills_to_payload(p_cur["skill_groups"], gd)
                main_grp_gems = skills_payload[g_i]["gems"] if g_i < len(skills_payload) else []
                sup_gem_indices: list[int] = []
                low_main = main_gem.name.lower()
                for gi_idx, gdict in enumerate(main_grp_gems):
                    if not gdict.get("enabled", True):
                        continue
                    gn = str(gdict.get("name", "")).strip()
                    if gn.lower() == low_main:
                        continue
                    gi_obj = gd.support_gems_by_name.get(gn) or gd.gems_by_name.get(gn)
                    if gi_obj is None or gi_obj.is_support:
                        sup_gem_indices.append(gi_idx)
                if not sup_gem_indices:
                    return cur_xml, cur_ev, cur_score

                # Use in-place single-group gem replacement so ALL other socket groups (Leylines, Spear Throw,
                # Sigil of Power, Unleash, tree/item-granted skills) stay 100% untouched with 0.00% parity drift!
                group_gems_live: list[dict[str, Any]] = [
                    {"keepOriginalIndex": gi_idx + 1} for gi_idx in range(len(main_grp_gems))
                ]
                cur_sup_names = [str(main_grp_gems[idx]["name"]) for idx in sup_gem_indices]
                # The fast pass uses one snapshot. Compare its baseline to the
                # same snapshot, never to the integrated Rage result.
                reference, reference_score = cur_ev, cur_score
                if has_rage(cur_ev.stats, norm_witnesses):
                    ref_raw = w.evaluate_xml(cur_xml)
                    if not ref_raw.ok:
                        return cur_xml, cur_ev, cur_score
                    reference, reference_score = _score_opt(ref_raw, cur_sup_names)
                base_fast_raw = w.evaluate_group_gems_fast(g_i + 1, group_gems_live, main_skill_name=main_gem.name)
                base_fast_ev, fast_base_score = _score_opt(base_fast_raw, cur_sup_names) if base_fast_raw.ok else (base_fast_raw, -1e9)
                ref_dps = float(reference.stats.effective_dps or 0.0)
                fast_dps = float(base_fast_ev.stats.effective_dps or 0.0) if base_fast_ev.ok else 0.0
                fast_parity_ok = bool(
                    base_fast_ev.ok
                    and (ref_dps <= 1.0 or abs(fast_dps - ref_dps) <= max(200.0, ref_dps * 0.04))
                    and abs(fast_base_score - reference_score) <= 3.0
                )
                if not fast_parity_ok:
                    w.evaluate_xml(cur_xml)
                    return cur_xml, cur_ev, cur_score

                fast_best_score = fast_base_score
                best_fast_dps = float(base_fast_ev.stats.effective_dps or 0.0)
                best_fast_ehp = float(base_fast_ev.stats.total_ehp or 0.0)

                # Measure each current support's marginal DPS contribution so we:
                #   1. Preserve intentional QoL / clear / sustain / mechanical supports (matching base name without
                #      trailing Roman tier I/II/III/IV!) when PoB2 single-target reports <= 0.5% DPS contribution.
                #   2. Optimize weakest non-QoL slots FIRST (fixes greedy slot-0 locking out dead +0% slots!).
                import re as _re_sup
                _mech_unmodeled_bases = {
                    "window of opportunity", "burgeon", "momentum", "aftershock",
                    "ahn's citadel", "kaom's madness", "salvo", "fork", "ricochet",
                    "nova projectiles", "chain", "multishot", "kurgal's leash",
                    "escalating poison", "excision", "muster", "armour explosion",
                    "armour demolisher", "overabundance", "durability", "zenith",
                    "trickster's shard", "vorana's siege", "arakaali's lust",
                    "tacati's ire", "spectral twinshot", "mobility", "prolonged duration",
                    "projectile acceleration", "searing flame", "rapid clip",
                    "elemental confluence", "dominus' grasp", "rising tempest",
                    "uruk's smelting", "living lightning", "frost nexus",
                    "encroaching ground", "imminent doom", "rakiata's flow",
                    "defy", "abundant remnants", "perpetual charge",
                    "fist of war", "sione's temper", "compressed duration", "ice bite",
                    "accelerated growth", "malignant growth", "branching fissures",
                    "poison spores", "crater",
                    # Streamer clear / geometry / mana-sustain / minion-AI QoL supports
                    "magnified area", "pierce", "scattershot", "unleash", "spell echo",
                    "inspiration", "efficiency", "conservation", "lifetap",
                    "clarity", "vitality", "cannibalism",
                    "feeding frenzy", "meat shield", "minion mastery", "last gasp",
                    "astral projection", "hex bloom", "cursed ground",
                    "font of mana", "font of rage", "second wind", "cooldown recovery", "ingenuity",
                }
                enforce_lineage_budget = bool(not allow_lin and (optimize_gear or optimize_skill_kit))
                disallowed_lineage_positions: set[int] = set()
                if enforce_lineage_budget:
                    for pos_i in range(len(sup_gem_indices)):
                        sg_obj = gd.support_gems_by_name.get(cur_sup_names[pos_i])
                        if sg_obj is not None and _is_lineage_sup(sg_obj):
                            disallowed_lineage_positions.add(pos_i)

                slot_contrib: list[tuple[int, float, int, int]] = []
                for pos_i, g_pos in enumerate(sup_gem_indices):
                    is_bad_lin = pos_i in disallowed_lineage_positions
                    sn_base = _re_sup.sub(r"\s+(?:i|ii|iii|iv|v)$", "", cur_sup_names[pos_i].strip().lower())
                    without_gems = [g for k_i, g in enumerate(group_gems_live) if k_i != g_pos]
                    wo_names = [cur_sup_names[j] for j in range(len(cur_sup_names)) if j != pos_i]
                    ev_wo_raw = w.evaluate_group_gems_fast(g_i + 1, without_gems, main_skill_name=main_gem.name)
                    ev_wo, _ = _wrap_paid_ev(ev_wo_raw, wo_names) if ev_wo_raw.ok else (ev_wo_raw, 1.0)
                    wo_dps = float(ev_wo.stats.effective_dps or 0.0) if ev_wo.ok else best_fast_dps
                    contrib_pct = (best_fast_dps - wo_dps) / max(1.0, best_fast_dps)
                    if not was_hydrated and not is_bad_lin and sn_base in _mech_unmodeled_bases and contrib_pct <= 0.005:
                        continue
                    slot_contrib.append((0 if is_bad_lin else 1, contrib_pct, pos_i, g_pos))
                # Restore original group after leave-one-out probe
                w.evaluate_group_gems_fast(g_i + 1, group_gems_live, main_skill_name=main_gem.name)
                if not slot_contrib:
                    return cur_xml, cur_ev, cur_score
                slot_contrib.sort(key=lambda x: (x[0], x[1]))  # budget-disallowed lineage first, then weakest slot!

                probe_pos_i = slot_contrib[0][2]
                probe_g_pos = slot_contrib[0][3]
                ranked_cands: list[tuple[float, GemInfo]] = []
                orig_slot0_live = dict(group_gems_live[probe_g_pos])
                orig_slot0 = dict(main_grp_gems[probe_g_pos])
                used_all_low = {n.lower() for n in cur_sup_names}
                other_fams_probe = set().union(*(_sup_fams(cur_sup_names[j]) for j in range(len(cur_sup_names)) if j != probe_pos_i)) if len(cur_sup_names) > 1 else set()
                for cand in cand_sups:
                    if cand.name.lower() in used_all_low:
                        continue
                    if _sup_fams(cand.name) & other_fams_probe:
                        continue
                    probe_names = [cand.name if j == probe_pos_i else cur_sup_names[j] for j in range(len(cur_sup_names))]
                    group_gems_live[probe_g_pos] = {**orig_slot0, "name": cand.name, "id": cand.id or None, "isSupport": True}
                    ev_c_raw = w.evaluate_group_gems_fast(g_i + 1, group_gems_live, main_skill_name=main_gem.name)
                    if ev_c_raw.ok:
                        _, sc_c = _score_opt(ev_c_raw, probe_names)
                        ranked_cands.append((sc_c, cand))
                group_gems_live[probe_g_pos] = orig_slot0_live
                ranked_cands.sort(key=lambda x: x[0], reverse=True)
                top_cands = [c for _, c in ranked_cands[:12]]

                changed_slots: dict[int, GemInfo] = {}
                replaced_disallowed_lineage = False
                for step_num, (_, _, pos_i, g_pos) in enumerate(slot_contrib, start=1):
                    force_replace_lineage = pos_i in disallowed_lineage_positions
                    orig_slot_live = dict(group_gems_live[g_pos])
                    orig_slot = dict(main_grp_gems[g_pos])
                    best_slot_gem: GemInfo | None = None
                    best_slot_dps = best_fast_dps
                    best_slot_ehp = best_fast_ehp
                    best_forced_sc = -1e18
                    used_other = {cur_sup_names[j].lower() for j in range(len(cur_sup_names)) if j != pos_i}
                    used_other_fams: set[str] = set()
                    for j in range(len(cur_sup_names)):
                        if j != pos_i:
                            used_other_fams |= _sup_fams(cur_sup_names[j])
                    for cand in top_cands:
                        cand_low = cand.name.lower()
                        if cand_low in used_other or cand_low == cur_sup_names[pos_i].lower():
                            continue
                        if _is_lineage_sup(cand) and not allow_lin:
                            continue
                        if _sup_fams(cand.name) & used_other_fams:
                            continue
                        # Never pair Elemental Focus / Elemental Confluence ("cannot inflict ailments") with Immolate ("vs Ignited")!
                        _no_ail_pair = ("elemental focus", "elemental confluence", "elemental armament iii", "excoriate")
                        if (cand_low == "immolate" and any(x in used_other for x in _no_ail_pair)) or (cand_low in _no_ail_pair and "immolate" in used_other):
                            continue
                        trial_names = [cand.name if j == pos_i else cur_sup_names[j] for j in range(len(cur_sup_names))]
                        group_gems_live[g_pos] = {**orig_slot, "name": cand.name, "id": cand.id or None, "isSupport": True}
                        ev_c_raw = w.evaluate_group_gems_fast(g_i + 1, group_gems_live, main_skill_name=main_gem.name)
                        if ev_c_raw.ok:
                            ev_c, sc_c = _score_opt(ev_c_raw, trial_names)
                            c_dps = float(ev_c.stats.effective_dps or 0.0)
                            c_ehp = float(ev_c.stats.total_ehp or 0.0)
                            if force_replace_lineage:
                                if sc_c > best_forced_sc:
                                    best_forced_sc = sc_c
                                    best_slot_gem = cand
                                    best_slot_dps = c_dps
                                    best_slot_ehp = c_ehp
                                continue
                            min_dps_gain = 1.005 if was_hydrated else 1.015
                            min_sc_gain = 0.15 if was_hydrated else 0.25
                            real_gain = (
                                c_dps > best_fast_dps * min_dps_gain
                                or c_ehp > best_fast_ehp * 1.02
                                or any(ck in cand_low for ck in ("efficiency", "inspiration", "lifetap", "conservation"))
                            )
                            if (
                                real_gain
                                and sc_c > fast_best_score + min_sc_gain
                                and (c_dps >= best_fast_dps * 0.985 or c_ehp >= best_fast_ehp * 1.05)
                            ):
                                fast_best_score = sc_c
                                best_slot_gem = cand
                                best_slot_dps = c_dps
                                best_slot_ehp = c_ehp
                    if best_slot_gem is not None:
                        old_name = cur_sup_names[pos_i]
                        group_gems_live[g_pos] = {**orig_slot, "name": best_slot_gem.name, "id": best_slot_gem.id or None, "isSupport": True}
                        cur_sup_names[pos_i] = best_slot_gem.name
                        best_fast_dps = best_slot_dps
                        best_fast_ehp = best_slot_ehp
                        changed_slots[pos_i] = best_slot_gem
                        if force_replace_lineage:
                            fast_best_score = best_forced_sc
                            replaced_disallowed_lineage = True
                        if step_cb is not None:
                            step_cb({
                                "phase": "supports",
                                "step": step_num,
                                "total": len(slot_contrib),
                                "cand_score": round(float(fast_best_score), 1),
                                "best_score": round(float(fast_best_score), 1),
                                "dps": round(float(best_fast_dps), 0),
                                "ehp": round(float(best_fast_ehp), 0),
                                "improved": True,
                                "message": f"Swapped {old_name} → {best_slot_gem.name}",
                            })
                    else:
                        group_gems_live[g_pos] = orig_slot_live
                    if cancel_fn is not None and cancel_fn():
                        break

                if changed_slots:
                    cand_working = cur_xml
                    for pos_i, new_gem in changed_slots.items():
                        cand_working = _replace_support_in_xml(cand_working, g_i, pos_i, new_gem, main_gem.name, gd)
                    try:
                        cand_working, ev_ver_raw, dps, duty, summary = _price_and_cache_xml(
                            cand_working, cur_sup_names, g_i + 1,
                        )
                    except ValueError:
                        w.evaluate_xml(cur_xml)
                        return cur_xml, cur_ev, cur_score
                    if ev_ver_raw.main_skill_name == cur_ev.main_skill_name:
                        ev_ver_sup = _paid_view(ev_ver_raw, dps, duty, summary)
                        sc_ver_sup = _calc_score(ev_ver_sup)
                        if replaced_disallowed_lineage or (
                            sc_ver_sup > cur_score + 0.15
                            and (
                                ev_ver_sup.stats.effective_dps >= cur_ev.stats.effective_dps * 0.985
                                or ev_ver_sup.stats.total_ehp >= cur_ev.stats.total_ehp * 1.05
                            )
                        ):
                            active_sup_names_ref[0] = list(cur_sup_names)
                            norm_witnesses = ev_ver_raw.group_witnesses
                            _update_paid_scale(ev_ver_raw, cur_sup_names, norm_witnesses, dps)
                            if cand_working != orig_xml:
                                verified_checkpoints.append(cand_working)
                            return cand_working, ev_ver_sup, sc_ver_sup
                w.evaluate_xml(cur_xml)
                return cur_xml, cur_ev, cur_score

            # 0. Optional Full Skill Kit Pass (keeps exact gear + locked Main Skill, optimizes Spirit buffs & utility/debuff gems)
            if optimize_skill_kit and not (cancel_fn and cancel_fn()):
                working_xml, best_ev, best_score, norm_witnesses = yield from _run_skill_kit_pass(
                    working_xml, best_ev, best_score)
            elif _is_spirit_minion_gem(main_gem) and not (cancel_fn and cancel_fn()):
                _m_xml0, _m_ev0, _ = _solve_xml_minion_count(w, working_xml, main_gem, gd)
                if _m_ev0.ok and _m_xml0 != working_xml:
                    working_xml = _m_xml0
                    best_ev, best_score = _score_opt(_m_ev0)

            # 0b. Stage 2.3 Desktop 3-Tier Rust/GPU Funnel Fast Path
            # Active when POE2_USE_RUST_ACCEL != "0", poe2_accel + poe2_patch_data.bin loaded,
            # NOT on Pyodide/Emscripten, and backend in ("auto", "rust-native", "gpu-megabatch").
            _req_backend_opt = str(backend or "auto").strip().lower()
            _ran_rust_funnel_fast_path = False
            _allow_auto_fast_path = (
                _req_backend_opt in ("rust-native", "gpu-megabatch")
                or (_req_backend_opt == "auto" and not optimize_gear and not optimize_skill_kit)
            )
            if (
                _allow_auto_fast_path
                and not parallel
                and not over_budget_supports
                and not sparse_tree
                and (optimize_supports or optimize_tree or optimize_anoint or optimize_gear)
                and not (cancel_fn and cancel_fn())
            ):
                from poe2_engine import native_funnel as _nf_opt

                if _nf_opt.is_funnel_available():
                    pd_opt = _nf_opt.get_shared_patch_data()
                    if pd_opt is not None:
                        _emit("Screening coupled tree/support/anoint/gear upgrades via Rust/GPU 3-Tier Funnel…")
                        cur_p_opt = _parse_xml_tree_and_skills(working_xml, gd)
                        wtype_opt = _infer_weapon_type(
                            insp_orig, main_gem, active_weapon_set=int(cur_p_opt.get("active_weapon_set", 1))
                        )
                        def_opt = _infer_defense_profile(best_ev, cur_p_opt["keystones"])
                        off_opt = _infer_offense_profile_from_eval(best_ev, main_gem)
                        active_main_set_opt = set(cur_p_opt["active_main_nodes"])
                        locked_keep_opt = [
                            nid
                            for nid in (
                                list(cur_p_opt.get("jewel_socket_nodes") or [])
                                + ([] if unlock_keystones_ascendancy else list(cur_p_opt.get("keystone_node_ids") or []))
                            )
                            if nid in active_main_set_opt
                        ]
                        legal_lvl_cap_opt = max(10, orig_char_lvl + 23)
                        max_pass_opt = min(
                            legal_lvl_cap_opt,
                            max(10, len(cur_p_opt["active_main_nodes"]) + len(cur_p_opt.get("unknown_nodes") or ())),
                        )
                        am_id_opt, cur_an_opt = _extract_amulet_anoint(working_xml)
                        allow_an_opt = bool(optimize_anoint and am_id_opt and not _is_amulet_corrupted(working_xml, am_id_opt))
                        if allow_an_opt and cur_an_opt:
                            cur_an_low = cur_an_opt.strip().lower()
                            tree_nots_opt_low = {n.lower() for n in cur_p_opt["notables"]}
                            cur_an_nd = next(
                                (
                                    nd
                                    for nd in gd.nodes.values()
                                    if nd.get("isNotable") and str(nd.get("name", "")).strip().lower() == cur_an_low
                                ),
                                None,
                            )
                            if cur_an_nd is not None and cur_an_low not in tree_nots_opt_low and is_mechanical_qol_notable(cur_an_nd):
                                allow_an_opt = False

                        cur_items_opt = _extract_equipped_items_summary(working_xml)
                        eq_u_proxy = [
                            {"slot": sl, "name": v.get("name", ""), "divines": 0.0}
                            for sl, v in cur_items_opt.items()
                            if v.get("rarity") in ("UNIQUE", "RELIC")
                        ]
                        gear_proxy_opt = SimpleNamespace(
                            weapon_type=wtype_opt,
                            defense_profile=def_opt,
                            offense_profile=off_opt,
                            empty_offhand=("Weapon 2" not in cur_items_opt),
                            giants_blood_shield=("Giant's Blood" in cur_p_opt["keystones"]),
                            dual_wield=False,
                            equipped_uniques=eq_u_proxy,
                        )
                        funnel_spec_opt = _nf_opt.xml_to_funnel_spec(
                            working_xml, cur_p_opt, gd, cls, asc, main_gem, orig_char_lvl
                        )
                        space_opt = _nf_opt.build_coupled_search_space(
                            pd_opt,
                            gd,
                            econ,
                            funnel_spec_opt,
                            cls=cls,
                            asc=asc,
                            gem=main_gem,
                            gear=gear_proxy_opt,
                            tier=tier,
                            playstyle=eff_ps,
                            max_passives=max_pass_opt,
                            remaining_divines=float(tier.max_divines or 0.0),
                            enable_uniques=bool(optimize_gear),
                            enable_tree=bool(optimize_tree),
                            enable_supports=bool(optimize_supports),
                            enable_affixes=bool(optimize_gear),
                            enable_runes=bool(optimize_gear),
                            enable_anoints=allow_an_opt,
                            enable_defense_profiles=False,
                            allow_steiner=(float(respec_penalty) <= 0.0),
                            locked_nodes=locked_keep_opt,
                            baseline_stats=best_ev.stats,
                            frozen_exotic_dps=float(best_ev.stats.effective_dps or 0.0),
                            max_candidates=160 if not two_round else 224,
                            rng_seed=int(rng_seed) if rng_seed is not None else 42,
                        )
                        eff_f_backend = "rust-native" if _req_backend_opt == "auto" else _req_backend_opt
                        f_res_opt = _nf_opt.run_three_tier_funnel(
                            pd_opt,
                            space_opt,
                            backend=eff_f_backend,
                            playstyle=eff_ps,
                            top_k_tier_b=16,
                            tier_b_boss_runs=12,
                            tier_b_map_runs=16,
                            seed=int(rng_seed) if rng_seed is not None else 2026,
                            force_certify=True,
                        )
                        opt_xml = working_xml
                        # Screen live-calibrated tree/anoint deltas via poe2_moddb when available AND
                        # combine with the zero-Lua 3-Tier Funnel winner so builds with secondary
                        # curses/buffs (Archmage, Elemental Weakness, Mana Tempest) still discover true live gains!
                        best_cand_opt = f_res_opt.winner_candidate
                        if (
                            best_cand_opt.edit_id != 0
                            and "elemental penetration" in best_cand_opt.label.lower()
                            and any(
                                str((g.get("gems") or [{}])[0].get("name", "")).strip().lower()
                                in ("elemental weakness", "conductivity", "flammability", "hypothermia")
                                for g in (funnel_spec_opt.get("skills") or ())
                                if g.get("enabled", True) and g.get("gems")
                            )
                        ):
                            alt_r = next(
                                (
                                    space_opt.by_edit_id.get(int(r["edit_id"]))
                                    for r in f_res_opt.ranked_top_k
                                    if int(r.get("edit_id", 0)) != 0
                                    and "elemental penetration"
                                    not in str((space_opt.by_edit_id.get(int(r["edit_id"])) or best_cand_opt).label).lower()
                                ),
                                None,
                            )
                            if alt_r is not None:
                                best_cand_opt = alt_r

                        if best_cand_opt.edit_id != 0:
                            top1_xml = _nf_opt.apply_funnel_winner_to_xml(
                                working_xml,
                                space_opt,
                                best_cand_opt,
                                game_data=gd,
                                cls=cls,
                                asc=asc,
                                main_gem=main_gem,
                                parsed=cur_p_opt,
                                max_passives=max_pass_opt,
                            )
                            if top1_xml != working_xml:
                                opt_xml = top1_xml
                        # When an under-geared / campaign build (best_score < 0) yields no Tier-B combat-sim winner,
                        # allow the live PoB2 passes to optimize resists/DPS instead of stopping early at 0 changes.
                        _ran_rust_funnel_fast_path = bool(opt_xml != working_xml or best_score >= 0.0)
                        _tier_c_t0_opt = time.perf_counter()
                        rust_funnel_opt_meta = {
                            **f_res_opt.telemetry_dict(),
                            "winner_edit_id": int(best_cand_opt.edit_id),
                            "winner_label": str(best_cand_opt.label),
                            "fast_path": True,
                        }

            # 1. Support Gem Swap Pass (Round 1)
            if optimize_supports and not _ran_rust_funnel_fast_path:
                working_xml, best_ev, best_score = _run_support_pass(working_xml, best_ev, best_score, "Round 1")

            # 1b. Optional Slot-by-Slot Gear & Unique Upgrade Pass (keeps your item whenever yours is stronger!)
            if optimize_gear and not _ran_rust_funnel_fast_path and not (cancel_fn and cancel_fn()):
                _emit(f"Screening slot-by-slot gear & unique upgrades ({tier.name} budget)…")
                cur_g_items = _extract_equipped_items_summary(working_xml)
                p_gear = _parse_xml_tree_and_skills(working_xml, gd)
                wtype_g = _infer_weapon_type(insp_orig, main_gem, active_weapon_set=int(p_gear.get("active_weapon_set", 1)))
                def_g = _infer_defense_profile(best_ev, p_gear["keystones"])
                off_g = _infer_offense_profile_from_eval(best_ev, main_gem)
                char_lvl_g = max(20, min(100, int(tier.character_level if (_blank_lvl_promote and int(best_ev.character_level or 0) <= 5) else (best_ev.character_level or tier.character_level))))
                max_div_g = float(tier.max_divines or 0.0)
                is_spirit_minion_g = _is_spirit_minion_gem(main_gem)
                synth_plan = synthesize_gear_plan(
                    gd,
                    main_gem,
                    tier_name=tier.rare_tier,
                    char_level=char_lvl_g,
                    economy=econ,
                    max_divines=max_div_g,
                    ascendancy_name=asc.name,
                    defense_profile_override=def_g,
                    offense_profile_override=off_g,
                    weapon_type_override=wtype_g,
                )
                rare_cands: list[tuple[str, str]] = [
                    (str(it["slot"]), str(it["raw"]))
                    for it in (synth_plan.items or [])
                    if str(it.get("slot", "")) in _GEAR_UPGRADE_SLOTS and str(it.get("raw", "")).strip()
                ]
                allow_u_g = bool(not tier.is_ssf and tier.allow_uniques and tier.max_uniques > 0 and max_div_g > 0.0)
                uniq_cands = (
                    rank_candidate_uniques(
                        gd,
                        econ,
                        main_gem,
                        wtype_g,
                        def_g,
                        tier,
                        remaining_divines=max_div_g,
                        limit=10,
                        offense_profile=off_g,
                        ascendancy_name=asc.name,
                    )
                    if allow_u_g
                    else []
                )
                total_g_steps = len(rare_cands) + len(uniq_cands)
                g_step = 0
                ev_g_raw0 = w.evaluate_xml(working_xml)
                base_g_req_str = float(ev_g_raw0.stats.req_str or 0.0) if ev_g_raw0.ok else 0.0
                base_g_req_dex = float(ev_g_raw0.stats.req_dex or 0.0) if ev_g_raw0.ok else 0.0
                base_g_req_int = float(ev_g_raw0.stats.req_int or 0.0) if ev_g_raw0.ok else 0.0
                base_g_min_res = (
                    min(float(ev_g_raw0.stats.fire_res or 0.0), float(ev_g_raw0.stats.cold_res or 0.0), float(ev_g_raw0.stats.lightning_res or 0.0))
                    if ev_g_raw0.ok
                    else 0.0
                )
                res_floor_g = min(70.0, base_g_min_res - 2.0) if base_g_min_res >= 65.0 else -100.0
                best_g_dps = float(best_ev.stats.effective_dps or 0.0)
                best_g_ehp = float(best_ev.stats.total_ehp or 0.0)
                cur_g_spirit_unres = float(ev_g_raw0.stats.spirit_unreserved or 0.0) if ev_g_raw0.ok else 0.0
                needs_gear_witness_refresh = bool(
                    float(getattr(ev_orig_raw.stats, "wall_limit", 0.0) or 0.0) > 0.0
                    or any(
                        gw.index != 1 and not gw.is_reservation and float(gw.own_dps or 0.0) > 0.0
                        for gw in (norm_witnesses or ())
                    )
                )
                g_main_idx = int(p_gear.get("main_group_idx", 1) or 1)

                def _confirm_gear_candidate(
                    cand_xml_g: str,
                    ev_tr0_g: EvaluationResult,
                    min_sc_g: float,
                    dps_mult_g: float,
                    ehp_mult_g: float,
                    dps_tol_cg: float,
                    ehp_tol_cg: float,
                    cured_sp_g: bool,
                ) -> tuple[bool, str, EvaluationResult, float, list[GroupWitness] | None]:
                    """Re-evaluate gear/unique swap with live partner witnesses & real rotation pricing."""
                    if not needs_gear_witness_refresh:
                        ev_fast, sc_fast = _score_opt(ev_tr0_g)
                        return True, cand_xml_g, ev_fast, sc_fast, None
                    insp_cg = w.inspect_xml(cand_xml_g)
                    fresh_wits = _normalize_witnesses_for_main(insp_cg.get("groupWitnesses") or [], g_main_idx)
                    ev_fw, sc_fw = _score_opt(ev_tr0_g, wits=fresh_wits)
                    fw_dps = float(ev_fw.stats.effective_dps or 0.0)
                    fw_ehp = float(ev_fw.stats.total_ehp or 0.0)
                    still_ok = bool(
                        cured_sp_g
                        or (
                            sc_fw > best_score + min_sc_g
                            and (
                                (fw_dps >= best_g_dps * dps_mult_g and fw_ehp >= best_g_ehp * ehp_tol_cg)
                                or (fw_ehp >= best_g_ehp * ehp_mult_g and fw_dps >= best_g_dps * dps_tol_cg)
                            )
                        )
                    )
                    if not still_ok:
                        return False, cand_xml_g, ev_fw, sc_fw, fresh_wits
                    try:
                        conf_g_xml, raw_g_ev, g_dps, g_duty, g_rage = _price_and_cache_xml(
                            cand_xml_g, active_sup_names_ref[0], g_main_idx,
                        )
                    except ValueError:
                        return False, cand_xml_g, ev_fw, sc_fw, fresh_wits
                    paid_g_ev = _paid_view(raw_g_ev, g_dps, g_duty, g_rage)
                    sc_g_real = _calc_score(paid_g_ev)
                    r_dps = float(paid_g_ev.stats.effective_dps or 0.0)
                    r_ehp = float(paid_g_ev.stats.total_ehp or 0.0)
                    verified_ok = bool(
                        (
                            cured_sp_g
                            and r_dps >= best_g_dps * 0.95
                            and r_ehp >= best_g_ehp * 0.95
                        )
                        or (
                            sc_g_real > best_score + min_sc_g
                            and (
                                (r_dps >= best_g_dps * dps_mult_g and r_ehp >= best_g_ehp * ehp_tol_cg)
                                or (r_ehp >= best_g_ehp * ehp_mult_g and r_dps >= best_g_dps * dps_tol_cg)
                            )
                        )
                    )
                    if verified_ok:
                        _update_paid_scale(raw_g_ev, active_sup_names_ref[0], raw_g_ev.group_witnesses, g_dps)
                        return True, conf_g_xml, paid_g_ev, sc_g_real, raw_g_ev.group_witnesses
                    return False, cand_xml_g, paid_g_ev, sc_g_real, raw_g_ev.group_witnesses

                def _gear_trial_legal(ev_t: EvaluationResult) -> bool:
                    if not ev_t.ok:
                        return False
                    st_t = ev_t.stats
                    sp_unres_t = float(st_t.spirit_unreserved or 0.0)
                    if sp_unres_t < -0.5:
                        if not (cur_g_spirit_unres < -0.5 and sp_unres_t > cur_g_spirit_unres + 0.5):
                            return False
                    if (
                        st_t.req_str > max(st_t.str_val, base_g_req_str) + 0.5
                        or st_t.req_dex > max(st_t.dex_val, base_g_req_dex) + 0.5
                        or st_t.req_int > max(st_t.int_val, base_g_req_int) + 0.5
                    ):
                        return False
                    if res_floor_g > -50.0:
                        min_r = min(float(st_t.fire_res or 0.0), float(st_t.cold_res or 0.0), float(st_t.lightning_res or 0.0))
                        if min_r < res_floor_g:
                            return False
                    return True

                # Stage A: Tier-matched Rare slot upgrades (only replaces slots where upgrade genuinely beats equipped item)
                for sl_nm, cand_raw in rare_cands:
                    if cancel_fn and cancel_fn():
                        break
                    g_step += 1
                    cur_sl = cur_g_items.get(sl_nm)
                    if sl_nm == "Weapon 2" and not cur_sl and cur_g_items.get("Weapon 1"):
                        w1_b = str(cur_g_items["Weapon 1"].get("base", "")).lower()
                        if any(k in w1_b for k in ("bow", "crossbow", "staff", "quarterstaff", "two hand", "great", "maul", "talisman")):
                            continue
                    cand_xml = _replace_xml_slot_item(working_xml, sl_nm, cand_raw)
                    if is_spirit_minion_g:
                        cand_xml, ev_tr0, _ = _solve_xml_minion_count(w, cand_xml, main_gem, gd)
                    else:
                        ev_tr0 = w.evaluate_xml(cand_xml)
                    if not _gear_trial_legal(ev_tr0):
                        continue
                    ev_tr, sc_tr = _score_opt(ev_tr0)
                    tr_dps = float(ev_tr.stats.effective_dps or 0.0)
                    tr_ehp = float(ev_tr.stats.total_ehp or 0.0)
                    sp_unres_t = float(ev_tr0.stats.spirit_unreserved or 0.0)
                    is_cur_unique = bool(cur_sl and cur_sl.get("rarity") in ("UNIQUE", "RELIC"))
                    min_sc_gain = 2.0 if is_cur_unique else 0.25
                    ehp_tol_g = 0.98 if eff_ps == "hardcore" else 0.88
                    dps_tol_g = 0.975 if eff_ps == "hardcore" else 0.96
                    cured_spirit_g = bool(
                        cur_g_spirit_unres < -0.5
                        and sp_unres_t > cur_g_spirit_unres + 0.5
                        and tr_dps >= best_g_dps * 0.95
                        and tr_ehp >= best_g_ehp * 0.95
                    )
                    improved_g = bool(
                        cured_spirit_g
                        or (
                            sc_tr > best_score + min_sc_gain
                            and (
                                (tr_dps >= best_g_dps * 1.02 and tr_ehp >= best_g_ehp * ehp_tol_g)
                                or (tr_ehp >= best_g_ehp * 1.04 and tr_dps >= best_g_dps * dps_tol_g)
                            )
                        )
                    )
                    if improved_g:
                        ok_cg, conf_g_xml, ev_cg, sc_cg, cg_wits = _confirm_gear_candidate(
                            cand_xml, ev_tr0, min_sc_gain, 1.02, 1.04, dps_tol_g, ehp_tol_g, cured_spirit_g,
                        )
                        improved_g = ok_cg
                        if ok_cg:
                            ev_tr, sc_tr = ev_cg, sc_cg
                            tr_dps = float(ev_tr.stats.effective_dps or 0.0)
                            tr_ehp = float(ev_tr.stats.total_ehp or 0.0)
                            working_xml = conf_g_xml
                            best_ev = ev_tr
                            best_score = sc_tr
                            best_g_dps = tr_dps
                            best_g_ehp = tr_ehp
                            cur_g_spirit_unres = sp_unres_t
                            if cg_wits is not None:
                                norm_witnesses = cg_wits
                            if working_xml != orig_xml:
                                verified_checkpoints.append(working_xml)
                            cur_g_items = _extract_equipped_items_summary(working_xml)
                        else:
                            ev_tr, sc_tr = ev_cg, sc_cg
                            tr_dps = float(ev_tr.stats.effective_dps or 0.0)
                            tr_ehp = float(ev_tr.stats.total_ehp or 0.0)
                    if step_cb is not None:
                        _, c_nm, c_bs = _parse_raw_item_header(cand_raw)
                        step_cb({
                            "phase": "gear",
                            "step": g_step,
                            "total": max(1, total_g_steps),
                            "cand_score": round(float(sc_tr), 1),
                            "best_score": round(float(best_score), 1),
                            "cand_dps": round(tr_dps, 0),
                            "cand_ehp": round(tr_ehp, 0),
                            "dps": round(best_g_dps, 0),
                            "ehp": round(best_g_ehp, 0),
                            "improved": improved_g,
                            "message": f"Upgraded {sl_nm}: {c_bs or c_nm}" if improved_g else "",
                        })

                # Stage B: Budget-capped Synergistic Unique screening
                spent_div_g = 0.0
                equipped_u_names = {
                    str(v.get("name", "")).strip().lower()
                    for v in cur_g_items.values()
                    if v.get("rarity") in ("UNIQUE", "RELIC")
                }
                equipped_u_slots = {
                    sl for sl, v in cur_g_items.items() if v.get("rarity") in ("UNIQUE", "RELIC")
                }
                for uc in uniq_cands:
                    if cancel_fn and cancel_fn():
                        break
                    g_step += 1
                    if uc.name.strip().lower() in equipped_u_names:
                        continue
                    if len(equipped_u_slots) >= int(tier.max_uniques):
                        break
                    if spent_div_g + float(uc.divine_price or 0.0) > max_div_g + 1e-6:
                        continue
                    if uc.slot == "Ring":
                        target_sl = "Ring 1" if "Ring 1" not in equipped_u_slots else ("Ring 2" if "Ring 2" not in equipped_u_slots else "")
                    else:
                        target_sl = uc.slot if uc.slot in _GEAR_UPGRADE_SLOTS else ""
                    if not target_sl or target_sl in equipped_u_slots:
                        continue
                    old_raw_u = str((cur_g_items.get(target_sl) or {}).get("raw", ""))
                    from poe2_engine.gear import _element_for_skill
                    fmt_u_raw = format_unique_for_pob(
                        uc.pob_raw,
                        replaced_rare_raw=old_raw_u,
                        main_gem_name=main_gem.name,
                        slot=target_sl,
                        tier_name=eff_budget,
                        offense_profile=off_g,
                        defense_profile=def_g,
                        element=_element_for_skill(main_gem, gd),
                    )
                    if not fmt_u_raw.strip():
                        continue
                    cand_xml = _replace_xml_slot_item(working_xml, target_sl, fmt_u_raw)
                    if is_spirit_minion_g:
                        cand_xml, ev_tr0, _ = _solve_xml_minion_count(w, cand_xml, main_gem, gd)
                    else:
                        ev_tr0 = w.evaluate_xml(cand_xml)
                    if not _gear_trial_legal(ev_tr0):
                        continue
                    ev_tr, sc_tr = _score_opt(ev_tr0)
                    tr_dps = float(ev_tr.stats.effective_dps or 0.0)
                    tr_ehp = float(ev_tr.stats.total_ehp or 0.0)
                    sp_unres_u = float(ev_tr0.stats.spirit_unreserved or 0.0)
                    ehp_tol_u = 0.98 if eff_ps == "hardcore" else 0.86
                    dps_tol_u = 0.97 if eff_ps == "hardcore" else 0.95
                    cured_spirit_u = bool(
                        cur_g_spirit_unres < -0.5
                        and sp_unres_u > cur_g_spirit_unres + 0.5
                        and tr_dps >= best_g_dps * 0.95
                        and tr_ehp >= best_g_ehp * 0.95
                    )
                    improved_u = bool(
                        cured_spirit_u
                        or (
                            sc_tr > best_score + 0.35
                            and (
                                (tr_dps >= best_g_dps * 1.03 and tr_ehp >= best_g_ehp * ehp_tol_u)
                                or (tr_ehp >= best_g_ehp * 1.06 and tr_dps >= best_g_dps * dps_tol_u)
                            )
                        )
                    )
                    if improved_u:
                        ok_cu, conf_u_xml, ev_cu, sc_cu, cu_wits = _confirm_gear_candidate(
                            cand_xml, ev_tr0, 0.35, 1.03, 1.06, dps_tol_u, ehp_tol_u, cured_spirit_u,
                        )
                        improved_u = ok_cu
                        if ok_cu:
                            ev_tr, sc_tr = ev_cu, sc_cu
                            tr_dps = float(ev_tr.stats.effective_dps or 0.0)
                            tr_ehp = float(ev_tr.stats.total_ehp or 0.0)
                            working_xml = conf_u_xml
                            best_ev = ev_tr
                            best_score = sc_tr
                            best_g_dps = tr_dps
                            best_g_ehp = tr_ehp
                            cur_g_spirit_unres = sp_unres_u
                            if cu_wits is not None:
                                norm_witnesses = cu_wits
                            if working_xml != orig_xml:
                                verified_checkpoints.append(working_xml)
                            spent_div_g += float(uc.divine_price or 0.0)
                            equipped_u_names.add(uc.name.strip().lower())
                            equipped_u_slots.add(target_sl)
                            cur_g_items = _extract_equipped_items_summary(working_xml)
                        else:
                            ev_tr, sc_tr = ev_cu, sc_cu
                            tr_dps = float(ev_tr.stats.effective_dps or 0.0)
                            tr_ehp = float(ev_tr.stats.total_ehp or 0.0)
                    if step_cb is not None:
                        step_cb({
                            "phase": "gear",
                            "step": g_step,
                            "total": max(1, total_g_steps),
                            "cand_score": round(float(sc_tr), 1),
                            "best_score": round(float(best_score), 1),
                            "cand_dps": round(tr_dps, 0),
                            "cand_ehp": round(tr_ehp, 0),
                            "dps": round(best_g_dps, 0),
                            "ehp": round(best_g_ehp, 0),
                            "improved": improved_u,
                            "message": f"Unique upgrade ({target_sl}): {uc.name}" if improved_u else "",
                        })
                w.evaluate_xml(working_xml)

            # 2. Passive Tree Optimization (with optional 3,500-node Global Node-Power + Steiner 2-Opt!)
            if not _ran_rust_funnel_fast_path:
                opt_xml = working_xml
            tree_changed = False
            weapon_type = _infer_weapon_type(insp_orig, main_gem, active_weapon_set=int(orig_parsed.get("active_weapon_set", 1)))
            def_prof = _infer_defense_profile(best_ev, orig_parsed["keystones"])
            if optimize_tree and not _ran_rust_funnel_fast_path and not (cancel_fn and cancel_fn()):
                if use_node_power:
                    _emit(f"Max Out: Scoring all ~3,500 passive nodes in Headless PoB2…")
                else:
                    _emit(f"Running Headless PoB2 passive tree optimization ({tree_iterations} SA steps)…")
                ev_pre_tree_raw = w.evaluate_xml(working_xml)
                if ev_pre_tree_raw.ok:
                    ev_pre_tree, pre_tree_duty = _wrap_paid_ev(ev_pre_tree_raw)
                    pre_tree_score = _calc_score(ev_pre_tree)
                    def_prof = _infer_defense_profile(ev_pre_tree_raw, orig_parsed["keystones"])
                    char_lvl_t = max(
                        1,
                        min(
                            100,
                            int(
                                tier.character_level
                                if (_blank_lvl_promote and int(ev_pre_tree_raw.character_level or 0) <= 5)
                                else (ev_pre_tree_raw.character_level or ev_orig.character_level or tier.character_level or 90)
                            ),
                        ),
                    )
                    raw_asc_cost = _asc_point_cost(gd, orig_parsed["asc_nodes"])
                    lvl_asc_cap = 8 if char_lvl_t >= 75 else (6 if char_lvl_t >= 60 else (4 if char_lvl_t >= 45 else 2))
                    if (auto_fill_missing and missing_asc) or (sparse_tree and raw_asc_cost == 0):
                        asc_pts = lvl_asc_cap
                    elif unlock_keystones_ascendancy and char_lvl_t >= 75:
                        asc_pts = 8
                    elif raw_asc_cost > 0:
                        # Round odd spent points up to the next even PoE2 Trial grant (2/4/6/8)
                        asc_pts = max(2, min(8, ((raw_asc_cost + 1) // 2) * 2))
                    else:
                        asc_pts = lvl_asc_cap
                    # Exact legal spent passive point budget (or full level budget when building a scratch/sparse tree!)
                    unknown_cnt = len(orig_parsed.get("unknown_nodes") or ())
                    legal_lvl_cap = max(10, char_lvl_t + 23)
                    if sparse_tree:
                        scratch_quest_pts = 22 if char_lvl_t >= 65 else (12 if char_lvl_t >= 40 else 4)
                        max_passives = min(legal_lvl_cap, max(15, char_lvl_t + scratch_quest_pts))
                        if missing_tree:
                            auto_filled_notes.append(
                                f"Built Lv {char_lvl_t} passive tree from scratch ({max_passives} pts, {asc_pts} asc)"
                            )
                        else:
                            auto_filled_notes.append(
                                f"Expanded sparse Lv {char_lvl_t} passive tree ({len(orig_parsed['active_main_nodes'])} → {max_passives} pts, {asc_pts} asc)"
                            )
                    else:
                        max_passives = min(legal_lvl_cap, max(10, len(orig_parsed["active_main_nodes"]) + unknown_cnt))
                    if unknown_cnt > 0:
                        auto_filled_notes.append(
                            f"Dropped {unknown_cnt} outdated pre-1.0 passive node(s) removed in PoE2 1.0 (re-allocating on the 1.0 tree)"
                        )
                    orig_not_set_live = set(orig_parsed["notables"]) | set(orig_parsed["keystones"])

                    def _on_tree_step(info: dict[str, Any]) -> None:
                        if step_cb is None:
                            return
                        msg = ""
                        if info.get("improved") and info.get("best_nodes"):
                            cur_nots = {
                                str(gd.nodes[n].get("name", ""))
                                for n in info["best_nodes"]
                                if n in gd.nodes and (gd.nodes[n].get("isNotable") or gd.nodes[n].get("isKeystone"))
                            }
                            added = sorted(cur_nots - orig_not_set_live)[:2]
                            if info.get("phase") == "pareto":
                                msg = f"Global Scan {info['step']}/{info['total']}: new best" + (f" (+{', '.join(added)})" if added else "")
                            else:
                                msg = f"Tree step {info['step']}/{info['total']}: new best" + (f" (+{', '.join(added)})" if added else "")
                        step_cb({**info, "message": msg})

                    active_main_set = set(orig_parsed["active_main_nodes"])
                    # Protect connected occupied jewel sockets (and user-allocated Keystones unless unlocked!)
                    # (never break Giant's Blood, Lord of the Wilds, CI, Blood Magic, Eldritch Battery, Whispers of Doom, Timeless Keystones unless explicitly unlocked!)
                    locked_keep_nodes = [
                        nid for nid in (
                            list(orig_parsed.get("jewel_socket_nodes") or [])
                            + ([] if unlock_keystones_ascendancy else list(orig_parsed.get("keystone_node_ids") or []))
                        )
                        if nid in active_main_set
                    ]
                    was_hydrated_pre = bool(auto_fill_missing and (missing_gear or missing_skills or sparse_tree))
                    tree_dps_floor = (
                        0.0
                        if (was_hydrated_pre or ev_orig_raw.stats.effective_dps < 5000.0)
                        else float(ev_orig_raw.stats.effective_dps) * (0.86 if (score_orig < 0.0 or eff_ps == "hardcore") else 0.95)
                    )
                    eff_respec_pen = (
                        0.0
                        if sparse_tree
                        else (
                            max(0.0, float(respec_penalty))
                            if (
                                was_hydrated_pre
                                or ev_orig.stats.effective_dps < 5000.0
                                or float(respec_penalty) <= 0.0
                                or optimize_skill_kit
                                or unlock_keystones_ascendancy
                            )
                            else max(0.08, float(respec_penalty))
                        )
                    )
                    inactive_ws_list = list(orig_parsed.get("inactive_ws_nodes") or [])
                    inactive_ws_map = dict(orig_parsed.get("inactive_ws_map") or {})
                    tree_off_prof = _infer_offense_profile_from_eval(ev_pre_tree_raw, main_gem)

                    tree_sol = optimize_passive_tree(
                        worker=w,
                        game_data=gd,
                        cls=cls,
                        asc=asc,
                        main_gem=main_gem,
                        weapon_type=weapon_type,
                        defense_profile=def_prof,
                        tier=tier,
                        estimated_divines=est_div,
                        max_passives=max_passives,
                        ascendancy_points=asc_pts,
                        iterations=max(8, min(80, int(tree_iterations))),
                        seed_nodes=None if missing_tree else list(orig_parsed["active_main_nodes"]),
                        seed_asc_nodes=(
                            None
                            if ((auto_fill_missing and missing_asc) or unlock_keystones_ascendancy or missing_tree)
                            else (list(orig_parsed["asc_nodes"]) if orig_parsed["asc_nodes"] else None)
                        ),
                        seed_attr_choices=(
                            None
                            if missing_tree
                            else (dict(orig_parsed["attribute_choices"]) if orig_parsed["attribute_choices"] else None)
                        ),
                        preserve_seed_start=not missing_tree,
                        extra_protected_nodes=locked_keep_nodes,
                        min_dps_floor=tree_dps_floor,
                        extra_ws_nodes=inactive_ws_list,
                        extra_ws_map=inactive_ws_map,
                        accept_fn=_passes_regression_guardrails,
                        respec_penalty_per_node=eff_respec_pen,
                        rng_seed=int(rng_seed) if rng_seed is not None else 42,
                        combo_rotation_mult=pre_tree_duty,
                        offense_profile=tree_off_prof,
                        playstyle=eff_ps,
                        use_node_power=bool(use_node_power),
                        progress_cb=_emit,
                        step_cb=_on_tree_step,
                        cancel_fn=cancel_fn,
                    )
                    _emit("Finalizing passive tree & repairing attribute nodes…")
                    # Enforce exact passive point cap (never spend more than the original build's legal passive points)
                    sol_main = [n for n in tree_sol.main_nodes if n != cls.start_node_id][:max_passives]
                    sol_set = set(sol_main) | set(tree_sol.ascendancy_nodes)
                    cand_nodes = list(dict.fromkeys([
                        *sol_main,
                        *tree_sol.ascendancy_nodes,
                        *(orig_parsed.get("quest_reward_nodes") or ()),
                    ]))
                    export_ws_payload: dict[str, int] | None = None
                    if inactive_ws_list and inactive_ws_map:
                        active_ws_idx = int(orig_parsed.get("active_weapon_set", 1))
                        orig_active_ws_set = set(orig_parsed.get(f"ws{active_ws_idx}_nodes") or [])
                        # Keep only inactive WS nodes still reachable from sol_main via the tree graph
                        g_exp = gd.main_graph_for(asc.name, tree_sol.ascendancy_nodes, extra_nodes=sol_main)
                        sol_global_core = {cls.start_node_id} | set(sol_main)
                        inact_candidates = [wn for wn in inactive_ws_list if wn not in sol_set and wn in inactive_ws_map]
                        # Iteratively keep inactive WS nodes connected to global core (or another kept inactive WS node)
                        kept_inact: set[int] = set()
                        changed_k = True
                        while changed_k:
                            changed_k = False
                            for wn in inact_candidates:
                                if wn in kept_inact:
                                    continue
                                nbs = gd.nodes.get(wn, {}).get("linked") or []
                                if any(int(nb) in sol_global_core or int(nb) in kept_inact for nb in nbs):
                                    kept_inact.add(wn)
                                    changed_k = True
                        if kept_inact:
                            # Peel leaf-side non-keystone/non-socket nodes from sol_main into active_ws_idx
                            # so total legal points = global + max(ws1, ws2, ws3) <= max_passives!
                            max_ws_inact = max(
                                sum(1 for wn in kept_inact if inactive_ws_map.get(wn) == wsi)
                                for wsi in (1, 2, 3)
                                if wsi != active_ws_idx
                            )
                            # Anchor nodes that directly bridge to kept_inact must remain global (allocMode=0)
                            bridge_anchors: set[int] = set()
                            for wn in kept_inact:
                                for nb in (gd.nodes.get(wn, {}).get("linked") or []):
                                    if int(nb) in sol_global_core:
                                        bridge_anchors.add(int(nb))
                            peeled_active_ws: set[int] = set()
                            rem_global = set(sol_global_core)
                            for _ in range(max_ws_inact):
                                leaves = [
                                    n for n in rem_global
                                    if n != cls.start_node_id
                                    and n not in bridge_anchors
                                    and not (gd.nodes.get(n) or {}).get("isKeystone")
                                    and not (gd.nodes.get(n) or {}).get("isJewelSocket")
                                    and not (gd.nodes.get(n) or {}).get("containJewelSocket")
                                    and (n not in g_exp or sum(1 for nb in g_exp.neighbors(n) if nb in rem_global) <= 1)
                                ]
                                if not leaves:
                                    break
                                # Prefer peeling nodes that were originally in active_ws_set
                                leaves.sort(key=lambda n: (0 if n in orig_active_ws_set else 1, n))
                                pick = leaves[0]
                                rem_global.remove(pick)
                                peeled_active_ws.add(pick)
                            # Only re-attach up to len(peeled_active_ws) inactive WS nodes per inactive set so budget is 100% legal!
                            ws_budget_cap = len(peeled_active_ws)
                            if ws_budget_cap > 0:
                                export_ws_payload = {str(n): active_ws_idx for n in peeled_active_ws}
                                counts_by_ws: dict[int, int] = {}
                                for wn in inactive_ws_list:
                                    if wn in kept_inact:
                                        wsi = inactive_ws_map[wn]
                                        if counts_by_ws.get(wsi, 0) < ws_budget_cap:
                                            counts_by_ws[wsi] = counts_by_ws.get(wsi, 0) + 1
                                            cand_nodes.append(wn)
                                            export_ws_payload[str(wn)] = wsi
                    rep_attr, rep_ev = repair_attribute_choices(
                        w, gd, cls, asc, main_gem,
                        list(sol_main), list(tree_sol.ascendancy_nodes),
                        current_choices=tree_sol.attribute_choices,
                        eval_result=tree_sol.evaluation,
                    )
                    final_tree_raw = rep_ev if rep_ev.ok else tree_sol.evaluation
                    final_attrs = rep_attr if rep_ev.ok else tree_sol.attribute_choices
                    final_tree_ev, tree_score = _score_opt(final_tree_raw)
                    tree_dps_ok = (tree_dps_floor <= 0.0) or (final_tree_raw.stats.effective_dps >= tree_dps_floor)
                    if final_tree_raw.ok and tree_dps_ok and tree_score > pre_tree_score + 0.15:
                        exp_ev = w.evaluate_tree_fast(
                            cls.id,
                            asc.id,
                            cand_nodes,
                            attribute_choices=final_attrs,
                            weapon_sets=export_ws_payload,
                            include_exports=True,
                            export_name=f"{asc.name} {main_gem.name} (M.E.T.A. Optimized)",
                        )
                        if exp_ev.ok and exp_ev.pob_xml:
                            cand_tree_xml = exp_ev.pob_xml
                            if _is_spirit_minion_gem(main_gem):
                                _tm_xml, _tm_ev, _ = _solve_xml_minion_count(w, cand_tree_xml, main_gem, gd)
                                if _tm_ev.ok:
                                    cand_tree_xml = _tm_xml
                            try:
                                tr_conf_xml, tr_raw_ev, tr_dps_v, tr_duty_v, tr_rage_v = _price_and_cache_xml(cand_tree_xml)
                                tr_paid_ev = _paid_view(tr_raw_ev, tr_dps_v, tr_duty_v, tr_rage_v)
                                tr_real_sc = _calc_score(tr_paid_ev)
                                if tr_real_sc > best_score + 0.10 and _passes_regression_guardrails(tr_paid_ev, tr_real_sc):
                                    opt_xml = tr_conf_xml
                                    opt_build_json = exp_ev.poe2_build_json or ""
                                    best_score = tr_real_sc
                                    best_ev = tr_paid_ev
                                    norm_witnesses = tr_raw_ev.group_witnesses
                                    _update_paid_scale(tr_raw_ev, active_sup_names_ref[0], norm_witnesses, tr_dps_v)
                                    verified_checkpoints.append(opt_xml)
                                    tree_changed = True
                                else:
                                    w.evaluate_xml(working_xml)
                            except ValueError:
                                w.evaluate_xml(working_xml)

            # 3. Round 2 Support Gem Re-check (catches Support <-> Tree cross-synergies in Deep / Max Out!)
            if two_round and optimize_supports and tree_changed and not _ran_rust_funnel_fast_path and not (cancel_fn and cancel_fn()):
                ev_r2_raw = w.evaluate_xml(opt_xml)
                if ev_r2_raw.ok:
                    ev_r2, sc_r2 = _score_opt(ev_r2_raw)
                    opt_xml, best_ev, best_score = _run_support_pass(opt_xml, ev_r2, sc_r2, "Round 2")

            # 4. Amulet Anoint Optimizer (live PoB2 marginal scoring across all anointable notables on your exact Amulet!)
            pre_anoint_xml = opt_xml
            if optimize_anoint and not _ran_rust_funnel_fast_path and not (cancel_fn and cancel_fn()):
                amulet_id, cur_anoint = _extract_amulet_anoint(opt_xml)
                if amulet_id and not _is_amulet_corrupted(opt_xml, amulet_id):
                    p_an = _parse_xml_tree_and_skills(opt_xml, gd)
                    tree_nots_low = {n.lower() for n in p_an["notables"]}
                    cur_anoint_low = (cur_anoint or "").strip().lower()
                    cur_anoint_node = next(
                        (
                            nd for nd in gd.nodes.values()
                            if nd.get("isNotable") and str(nd.get("name", "")).strip().lower() == cur_anoint_low
                        ),
                        None,
                    ) if cur_anoint_low else None
                    was_hyd_an = bool(auto_fill_missing and (missing_gear or missing_skills or sparse_tree))
                    # Preserve intentional mechanical/QoL anoints (Reservation, Cooldown, Move Speed, Extra Curse,
                    # Charge/Energy/Freeze Buildup) unless the player also allocated that exact notable on the tree!
                    preserve_mech_anoint = bool(
                        not was_hyd_an
                        and cur_anoint_node is not None
                        and cur_anoint_low not in tree_nots_low
                        and is_mechanical_qol_notable(cur_anoint_node)
                    )
                    if not preserve_mech_anoint:
                        _emit("Screening top Amulet Anoint notables in Headless PoB2…")
                        ev_pre_an_raw = w.evaluate_xml(opt_xml)
                        if ev_pre_an_raw.ok:
                            ev_pre_an, an_best_score = _score_opt(ev_pre_an_raw)
                            alloc_nots_low = set(tree_nots_low)
                            if cur_anoint_low:
                                alloc_nots_low.add(cur_anoint_low)
                            is_ci_an = _infer_defense_profile(ev_pre_an_raw, p_an["keystones"]).startswith("ci_")
                            anoint_nid_to_name: dict[int, str] = {}
                            seen_nm: set[str] = set()
                            for nid, nd in gd.nodes.items():
                                if (
                                    not nd.get("isNotable")
                                    or nd.get("ascendancyName")
                                    or nd.get("isKeystone")
                                    or nd.get("unlockConstraint")
                                    or nd.get("isSwitchable")
                                    or not nd.get("recipe")
                                ):
                                    continue
                                if is_ci_an and any("bypasses energy shield" in str(st).lower() for st in (nd.get("stats") or ())):
                                    continue
                                nm = str(nd.get("name", "") or "").strip()
                                if not nm or nm.lower() in alloc_nots_low or nm.lower() in seen_nm:
                                    continue
                                seen_nm.add(nm.lower())
                                anoint_nid_to_name[int(nid)] = nm

                            cand_nots: list[tuple[float, str]] = []
                            an_raw_res = yield from _anoint_scan(
                                w, opt_xml, list(anoint_nid_to_name), int(pending or 1))
                            if an_raw_res.get("ok") and an_raw_res.get("scores"):
                                an_weights = _scalarize_node_vectors(
                                    an_raw_res["scores"], ev_pre_an, tier, eff_ps, gd, def_scale=1.0
                                )
                                for nid_a, nm_a in anoint_nid_to_name.items():
                                    w_a = float(an_weights.get(nid_a, 0.0) or 0.0)
                                    if w_a > 0.002:
                                        cand_nots.append((w_a, nm_a))
                            if not cand_nots:
                                kw = _keywords_for_skill(main_gem, weapon_type, def_prof)
                                for nid_a, nm_a in anoint_nid_to_name.items():
                                    rel_sc = score_node_relevance(gd.nodes[nid_a], kw)
                                    if rel_sc > 0:
                                        cand_nots.append((rel_sc, nm_a))
                            cand_nots.sort(key=lambda x: x[0], reverse=True)

                            an_best_dps = float(ev_pre_an.stats.effective_dps or 0.0)
                            an_best_ehp = float(ev_pre_an.stats.total_ehp or 0.0)
                            an_best_xml = opt_xml
                            an_dps_floor = (
                                0.0
                                if (was_hyd_an or ev_orig.stats.effective_dps < 5000.0)
                                else float(ev_orig.stats.effective_dps) * (0.86 if (score_orig < 0.0 or eff_ps == "hardcore") else 0.97)
                            )
                            has_existing_valid_anoint = bool(cur_anoint_low and cur_anoint_low not in tree_nots_low and not was_hyd_an)
                            min_an_sc_gain = 0.35 if has_existing_valid_anoint else 0.15
                            an_limit = 8 if (use_node_power or two_round) else 6
                            anoints = [(nm, _replace_amulet_anoint_in_xml(opt_xml, amulet_id, nm))
                                       for _, nm in cand_nots[:an_limit]]
                            anoint_evs = yield from evaluate_batch([xml for _, xml in anoints])
                            for idx_a, ((nm, cand_axml), ev_a_raw) in enumerate(zip(anoints, anoint_evs), start=1):
                                if cancel_fn and cancel_fn():
                                    break
                                if not ev_a_raw.ok:
                                    continue
                                ev_a, sc_a = _score_opt(ev_a_raw)
                                a_dps = float(ev_a.stats.effective_dps or 0.0)
                                a_ehp = float(ev_a.stats.total_ehp or 0.0)
                                real_an_lift = (
                                    (not has_existing_valid_anoint)
                                    or a_dps >= an_best_dps * 1.02
                                    or a_ehp >= an_best_ehp * 1.04
                                )
                                improved_an = bool(
                                    real_an_lift
                                    and sc_a > an_best_score + min_an_sc_gain
                                    and (an_dps_floor <= 0.0 or a_dps >= an_dps_floor)
                                    and (a_dps >= an_best_dps * 0.985 or a_ehp >= an_best_ehp * 1.08)
                                )
                                if improved_an:
                                    an_best_score = sc_a
                                    an_best_dps = a_dps
                                    an_best_ehp = a_ehp
                                    an_best_xml = cand_axml
                                if step_cb is not None:
                                    step_cb({
                                        "phase": "anoint",
                                        "step": idx_a,
                                        "total": min(an_limit, len(cand_nots)),
                                        "cand_score": round(float(sc_a), 1),
                                        "best_score": round(float(an_best_score), 1),
                                        "cand_dps": round(a_dps, 0),
                                        "cand_ehp": round(a_ehp, 0),
                                        "dps": round(an_best_dps, 0),
                                        "ehp": round(an_best_ehp, 0),
                                        "improved": improved_an,
                                        "message": f"Anoint upgrade: Allocates {nm}" if improved_an else "",
                                    })
                            if an_best_xml != opt_xml:
                                try:
                                    an_conf_xml, an_raw_ev, an_dps, an_duty, an_rage = _price_and_cache_xml(an_best_xml)
                                    an_paid_ev = _paid_view(an_raw_ev, an_dps, an_duty, an_rage)
                                    an_real_sc = _calc_score(an_paid_ev)
                                    if an_real_sc > best_score + 0.05:
                                        opt_xml = an_conf_xml
                                        best_score = an_real_sc
                                        best_ev = an_paid_ev
                                        norm_witnesses = an_raw_ev.group_witnesses
                                        _update_paid_scale(an_raw_ev, active_sup_names_ref[0], norm_witnesses, an_dps)
                                        verified_checkpoints.append(opt_xml)
                                except ValueError:
                                    pass
        trainer_xml = None
        trainer_search = None
        if compare_trainer and not (cancel_fn and cancel_fn()):
            _emit(f"Testing trainer packages for {asc.name} — {main_gem.name}…")
            try:
                # None means the remote runtime failed. Retry locally in that case.
                reply = (yield None) if pending else None
                trainer_xml, trainer_search = reply if reply is not None else _focused_candidate(
                    w, gd, econ, cache_dir, cls, asc, main_gem, eff_budget, eff_ps,
                    tier.character_level if native_full else orig_char_lvl,
                    max(1, int(tree_iterations)), max(1, min(400, int(full_episodes))) if native_full else 1,
                    max(1, min(12, int(workers))) if native_full else 1, rng_seed, _emit, cancel_fn,
                )
            except Exception as exc:
                if native_full:
                    raise
                trainer_search = dict(status="unavailable", selected=False, episodes=0)
                auto_filled_notes.append(f"Trainer comparison unavailable ({exc}). Kept import search active.")

        # Final apples-to-apples evaluation of Optimized XML + strict no-regression guarantee
        _emit("Running final Boss & T15 Map benchmark on optimized build...")
        # Search estimates can use fast partial probes. Accept upgrades only
        # after evaluating each final or fallback XML with its own witnesses.
        candidates = [opt_xml]
        if eff_mode == "keep_gear":
            candidates.extend((locals().get("pre_anoint_xml"), working_xml, *reversed(verified_checkpoints)))
        # Select the best eligible imported checkpoint as before, then compare
        # that finalist and the trainer XML with a common seed and encounter budget.
        if trainer_xml:
            candidates.append(trainer_xml)
        chosen = None
        # Affordable builds first. Only when none verifies does the usual comparison with the import apply.
        replaced_note = ""
        attempts = [(c, True) for c in dict.fromkeys(candidates)] if over_budget_supports else []
        attempts += [(c, False) for c in dict.fromkeys(candidates)]
        for candidate, affordable in attempts:
            if chosen and (candidate != trainer_xml or (over_budget_supports and not affordable)):
                continue
            if not candidate or candidate == orig_xml:
                continue
            parsed = _parse_xml_tree_and_skills(candidate, gd)
            group, _, _, links = _find_main_skill_group(
                parsed["skill_groups"], parsed["main_group_idx"], main_gem.name, gd
            )
            names = [g.attrib["nameSpec"].strip() for g in links if g.attrib.get("nameSpec")]
            if affordable and _lineage_supports(names):
                continue
            try:
                confirmed, raw, dps, duty, rage = _price_and_cache_xml(
                    candidate, names, group + 1 if group >= 0 else parsed["main_group_idx"],
                )
            except ValueError as exc:
                auto_filled_notes.append(f"Skipped an unverified upgrade ({exc}).")
                continue
            if eff_mode == "keep_gear" and raw.main_skill_name != ev_orig.main_skill_name:
                continue
            try:
                verified = _encounter_view(raw, dps, duty, rage, confirmed)
            except ValueError as exc:
                auto_filled_notes.append(f"Skipped a build without a verified pack rotation ({exc}).")
                continue
            score = _calc_score(verified)
            if not (_passes_regression_guardrails(verified, score, compare_damage=False) if affordable
                    else _is_acceptable_upgrade(verified, score)):
                continue
            rank = score
            if trainer_xml:
                report = _sim_with_geometry(verified)
                rank = joint_fitness(score, report.combined_sim_score)
                if not affordable and rank < joint_fitness(score_orig, sim_orig["combined_sim_score"]):
                    continue
            if chosen is None or rank > chosen[0]:
                chosen = rank, confirmed, verified, score, rage, candidate == trainer_xml
                if affordable:
                    replaced_note = (
                        f"{', '.join(over_budget_supports)} cannot be bought at this budget, so your main skill now uses "
                        "supports you can afford. Compare the damage below before switching.")
        if over_budget_supports:
            auto_filled_notes.append(replaced_note if replaced_note else (
                f"{', '.join(over_budget_supports)} cannot be bought at this budget, and no affordable replacement "
                "passed the checks."))
        if chosen:
            _, confirmed, ev_opt, score_opt, opt_rage, from_trainer = chosen
            if confirmed != opt_xml:
                opt_build_json = ""
            opt_xml = confirmed
            if trainer_search:
                trainer_search["selected"] = from_trainer
        else:
            opt_xml, ev_opt, score_opt, opt_rage = orig_xml, ev_orig, score_orig, original_rage
            opt_build_json = ""
            if not zero_dps_unmodeled:
                auto_filled_notes.append(
                    "No strictly stronger verified upgrade was found under current settings — kept your original build."
                )
        insp_opt = insp_orig if opt_xml == orig_xml else w.inspect_xml(opt_xml)
        if rust_funnel_opt_meta is not None:
            _xml_drift = 0.0
            _insp_st = BuildStats.from_dict((insp_opt.get("stats") or {})) if insp_opt.get("ok") else None
            if _insp_st is not None:
                if float(ev_opt.stats.total_ehp or 0.0) > 1.0:
                    _xml_drift = max(
                        _xml_drift,
                        abs(float(_insp_st.total_ehp) - float(ev_opt.stats.total_ehp))
                        / max(1.0, abs(float(ev_opt.stats.total_ehp)))
                        * 100.0,
                    )
            rust_funnel_opt_meta["certified"] = True
            rust_funnel_opt_meta["xml_roundtrip_ok"] = bool(insp_opt.get("ok"))
            rust_funnel_opt_meta["max_xml_drift_pct"] = round(float(_xml_drift), 6)
            if _tier_c_t0_opt is not None:
                rust_funnel_opt_meta["tier_c_ms"] = round((time.perf_counter() - _tier_c_t0_opt) * 1000.0, 2)
        opt_parsed = _parse_xml_tree_and_skills(opt_xml, gd)
        opt_lists = _extract_inspection_lists(insp_opt, gd)
        opt_g_idx, _, _, opt_sup_els = _find_main_skill_group(
            opt_parsed["skill_groups"], opt_parsed["main_group_idx"], main_gem.name, gd
        )
        opt_supports = [str(g.attrib.get("nameSpec", "")).strip() for g in opt_sup_els if g.attrib.get("nameSpec")]
        sim_opt = sim_orig if opt_xml == orig_xml else _sim_with_geometry(ev_opt).to_dict()

        orig_items_map = _extract_equipped_items_summary(orig_xml)
        opt_items_map = _extract_equipped_items_summary(opt_xml)
        gear_changes: list[dict[str, str]] = []
        for sl_nm in _GEAR_UPGRADE_SLOTS:
            o_it = orig_items_map.get(sl_nm)
            n_it = opt_items_map.get(sl_nm)
            if n_it and (not o_it or o_it.get("item_id") != n_it.get("item_id")):
                gear_changes.append({
                    "slot": sl_nm,
                    "before": o_it["label"] if o_it else "Empty",
                    "after": n_it["label"],
                    "rarity": n_it.get("rarity", "RARE"),
                })

        opt_snap = _serialize_build_snapshot(
            label=(
                "M.E.T.A. Optimized"
                if eff_mode == "full_upgrade"
                else ("Optimized (Upgraded Gear)" if gear_changes else "Optimized (Your Gear)")
            ),
            xml_text=opt_xml,
            ev=ev_opt,
            sim_dict=sim_opt,
            score_overall=score_opt,
            parsed=opt_parsed,
            insp_lists=opt_lists,
            supports=opt_supports,
            has_build_json=bool(opt_build_json),
        )

        if opt_rage:
            opt_snap["rage"] = opt_rage
        opt_snap["has_weapon_set_split"] = bool(opt_parsed.get("ws2_nodes"))
        opt_snap["fallback_to_original"] = bool(opt_xml == orig_xml)
        opt_snap["current_level"] = int(ev_opt.character_level or tier.character_level)

        # Optional: rebuild a zero-respec Act 1 -> 95 leveling roadmap anchored directly to the optimized tree
        if build_leveling and not (cancel_fn and cancel_fn()):
            try:
                _emit("Building Act 1→95 leveling roadmap anchored to optimized tree…")
                from poe2_engine.site_exporter import _build_leveling_roadmap
                from poe2_engine.trainer import ArchiveEntry

                opt_cls = gd.find_class(ev_opt.class_name) or cls
                opt_asc = gd.find_ascendancy(opt_cls, ev_opt.ascendancy_name) or asc
                opt_wt = _infer_weapon_type(insp_opt, main_gem, active_weapon_set=int(opt_parsed.get("active_weapon_set", 1)))
                opt_def = _infer_defense_profile(ev_opt, opt_parsed["keystones"])
                opt_off = _infer_offense_profile_from_eval(ev_opt, main_gem)
                opt_anoint_n = ""
                _, _oa = _extract_amulet_anoint(opt_xml)
                if _oa:
                    opt_anoint_n = _oa

                # If the imported character is still leveling (e.g. Lv 56 with ~73 passives), extend a
                # Lv 95 Endgame roadmap tree onward from the optimized current-level tree so post-level stages
                # (Act 5 -> Act 6 -> Starter -> Mid -> BiS) show full passive & ascendancy pathing beyond current level!
                anchor_main_nodes = list(opt_parsed["active_main_nodes"])
                anchor_asc_nodes = list(opt_parsed["asc_nodes"])
                anchor_char_lvl = int(ev_opt.character_level or tier.character_level)
                roadmap_main_nodes = list(anchor_main_nodes)
                roadmap_asc_nodes = list(anchor_asc_nodes)
                roadmap_attr_choices = dict(opt_parsed.get("attribute_choices") or {})
                roadmap_char_lvl = anchor_char_lvl
                target_endgame_pts = min(117, max(95, int(tier.character_level or 95) + 22))
                cur_asc_cost_rm = _asc_point_cost(gd, roadmap_asc_nodes)
                projected_endgame = False
                if (
                    (len(roadmap_main_nodes) < 95 or cur_asc_cost_rm < 8)
                    and eff_budget in ("endgame", "endgame_ssf", "mid_game")
                    and not (cancel_fn and cancel_fn())
                ):
                    try:
                        _emit(f"Extending optimized Lv {roadmap_char_lvl} tree onward to Lv 95 ({target_endgame_pts} pts)…")
                        # Load opt_xml in worker so tree extension evaluates against the optimized character
                        w.evaluate_xml(opt_xml)
                        proj_sol = optimize_passive_tree(
                            worker=w,
                            game_data=gd,
                            cls=opt_cls,
                            asc=opt_asc,
                            main_gem=main_gem,
                            weapon_type=opt_wt,
                            defense_profile=opt_def,
                            tier=tier,
                            estimated_divines=est_div,
                            max_passives=target_endgame_pts,
                            ascendancy_points=8,
                            iterations=12,
                            seed_nodes=list(roadmap_main_nodes) if roadmap_main_nodes else None,
                            seed_asc_nodes=None,
                            locked_asc_nodes=list(roadmap_asc_nodes) if cur_asc_cost_rm > 0 else None,
                            seed_attr_choices=dict(roadmap_attr_choices) if roadmap_attr_choices else None,
                            preserve_seed_start=False,
                            extra_protected_nodes=list(roadmap_main_nodes),
                            min_dps_floor=0.0,
                            respec_penalty_per_node=0.0,
                            rng_seed=(int(rng_seed) if rng_seed is not None else 42) + 17,
                            offense_profile=opt_off,
                            playstyle=eff_ps,
                            use_node_power=False,
                            cancel_fn=cancel_fn,
                        )
                        proj_main = [n for n in proj_sol.main_nodes if n != opt_cls.start_node_id][:target_endgame_pts]
                        if len(proj_main) > len(roadmap_main_nodes):
                            roadmap_main_nodes = proj_main
                            if proj_sol.ascendancy_nodes:
                                roadmap_asc_nodes = list(proj_sol.ascendancy_nodes)
                            if proj_sol.attribute_choices:
                                roadmap_attr_choices = dict(proj_sol.attribute_choices)
                            roadmap_char_lvl = max(roadmap_char_lvl, int(tier.character_level or 95))
                            projected_endgame = True
                            auto_filled_notes.append(
                                f"Stats reflect your current Lv {int(ev_opt.character_level or 55)} build; leveling roadmap projects onward to Lv {roadmap_char_lvl} ({len(roadmap_main_nodes)} pts, {_asc_point_cost(gd, roadmap_asc_nodes)} asc)."
                            )
                    except Exception:
                        pass

                roadmap_node_set = set(roadmap_main_nodes)
                opt_ws2_raw = [int(n) for n in (opt_parsed.get("ws2_nodes") or ()) if int(n) in roadmap_node_set]
                opt_ws1_raw = [int(n) for n in (opt_parsed.get("ws1_nodes") or ()) if int(n) in roadmap_node_set]
                use_ws_split = bool(opt_ws2_raw and not projected_endgame)

                opt_sp_low = {s.lower() for s in opt_lists["spirit_gems"]}
                opt_cand_partners = list(
                    get_synergy_graph(gd).candidate_combo_partners(
                        main_gem, one_button=False, limit=6, weapon_type=opt_wt,
                    )
                )
                opt_partner_by_low = {
                    cp_o.partner_skill.strip().lower(): cp_o for cp_o in opt_cand_partners
                }
                opt_partner_names_low = set(opt_partner_by_low.keys())
                opt_final_skills: list[dict[str, Any]] = []
                opt_partner_name = ""
                opt_partner_mech = ""
                opt_partner_sups: list[str] = []
                for sk_i, sk_el in enumerate(opt_parsed["skill_groups"]):
                    if str(sk_el.attrib.get("enabled", "true")).lower() == "false":
                        continue
                    is_m = (sk_i + 1) == int(opt_parsed["main_group_idx"] or 1)
                    if not is_m and str(sk_el.attrib.get("source", "") or "").strip():
                        continue
                    gs_l = [
                        {
                            "n": str(ge.attrib.get("nameSpec", "") or "").strip(),
                            "l": int(ge.attrib.get("level", 20) or 20),
                            "q": int(ge.attrib.get("quality", 0) or 0),
                        }
                        for ge in sk_el.findall("Gem")
                        if str(ge.attrib.get("enabled", "true")).lower() != "false"
                        and str(ge.attrib.get("nameSpec", "") or "").strip()
                    ]
                    if not gs_l:
                        continue
                    lead_idx = -1
                    for _gi_i, _g_d in enumerate(gs_l):
                        _gn_l = _g_d["n"]
                        _g_act = gd.active_gems_by_name.get(_gn_l)
                        if _g_act is not None and not _g_act.is_support:
                            lead_idx = _gi_i
                            break
                        if gd.support_gems_by_name.get(_gn_l) is not None:
                            continue
                        _g_any = gd.gems_by_name.get(_gn_l)
                        if _g_any is not None and _g_any.is_support:
                            continue
                        lead_idx = _gi_i
                        break
                    if lead_idx < 0:
                        continue
                    if lead_idx > 0:
                        gs_l = [gs_l[lead_idx], *(g for _i, g in enumerate(gs_l) if _i != lead_idx)]
                    lbl_l = str(sk_el.attrib.get("label") or gs_l[0]["n"])
                    inc_full_l = str(sk_el.attrib.get("includeInFullDPS", "") or "").strip().lower() == "true"
                    role_l = _classify_opt_skill_role(
                        lbl_l,
                        gs_l[0]["n"],
                        is_main=is_m,
                        spirit_names_low=opt_sp_low,
                        include_in_full_dps=inc_full_l,
                        partner_names_low=opt_partner_names_low,
                    )
                    if not opt_partner_name and role_l in ("co_dps", "combo"):
                        opt_partner_name = gs_l[0]["n"]
                        cp_matched = opt_partner_by_low.get(opt_partner_name.strip().lower())
                        opt_partner_mech = cp_matched.mechanic if cp_matched is not None else ""
                        opt_partner_sups = [g["n"] for g in gs_l[1:] if g.get("n")]
                    opt_final_skills.append({
                        "label": lbl_l,
                        "role": role_l,
                        "gems": gs_l,
                    })

                opt_entry = ArchiveEntry(
                    archetype_key=f"{opt_cls.name}/{opt_asc.name}/{main_gem.name}",
                    behavior_cell="browser_opt",
                    class_id=opt_cls.id,
                    class_name=opt_cls.name,
                    ascendancy_id=opt_asc.id,
                    ascendancy_name=opt_asc.name,
                    main_skill=main_gem.name,
                    supports=list(opt_supports),
                    spirit_gems=list(opt_lists["spirit_gems"]),
                    main_nodes=roadmap_main_nodes,
                    ascendancy_nodes=roadmap_asc_nodes,
                    attribute_choices=roadmap_attr_choices,
                    budget_tier=eff_budget,
                    estimated_divines=0.0,
                    pob_score=float(score_opt),
                    sim_combined=float(score_opt),
                    sim_bosser=float(score_opt),
                    sim_mapper=float(score_opt),
                    sim_tank=float(score_opt),
                    effective_dps=float(ev_opt.stats.effective_dps or 0.0),
                    total_ehp=float(ev_opt.stats.total_ehp or 0.0),
                    pinnacle_ttk=float(opt_snap["stats"].get("boss_ttk", 0.0) or 0.0),
                    pinnacle_kill_rate=float(opt_snap["stats"].get("boss_kill_pct", 0.0) or 0.0) / 100.0,
                    maps_per_hour=float(opt_snap["stats"].get("maps_per_hour", 0.0) or 0.0),
                    map_survival_rate=float(opt_snap["stats"].get("map_deathless_pct", 0.0) or 0.0) / 100.0,
                    fitness=float(score_opt),
                    updated_at=time.time(),
                    weapon_set1_nodes=opt_ws1_raw if use_ws_split else [],
                    weapon_set2_nodes=opt_ws2_raw if use_ws_split else [],
                    anoint_notable=opt_anoint_n,
                    defense_profile=opt_def,
                    offense_profile=opt_off,
                    combo_partner=opt_partner_name,
                    combo_mechanic=opt_partner_mech,
                    partner_supports=opt_partner_sups,
                    character_level=roadmap_char_lvl,
                    playstyle=eff_ps,
                )
                rebuilt_stgs = _build_leveling_roadmap(
                    gd,
                    opt_cls,
                    opt_asc,
                    main_gem,
                    opt_entry,
                    eff_budget,
                    opt_final_skills,
                    econ=econ,
                    anchor_main_nodes=anchor_main_nodes if projected_endgame else None,
                    anchor_asc_nodes=anchor_asc_nodes if projected_endgame else None,
                    anchor_level=anchor_char_lvl if projected_endgame else None,
                )
                for stg_r in rebuilt_stgs:
                    st_asc_ids = [
                        int(n) for n in (stg_r.get("nodes") or ())
                        if gd.nodes.get(int(n), {}).get("ascendancyName")
                        and not gd.nodes.get(int(n), {}).get("isAscendancyStart")
                    ]
                    stg_r["ascPoints"] = _asc_point_cost(gd, st_asc_ids)
                opt_snap["leveling_stages"] = rebuilt_stgs
                opt_snap["leveling_projected_endgame"] = bool(projected_endgame)
                opt_snap["projected_level"] = int(roadmap_char_lvl)
                opt_snap["projected_passives"] = len(roadmap_main_nodes)
                opt_snap["has_weapon_set_split"] = bool(opt_parsed.get("ws2_nodes"))
            except Exception as _lvl_err:
                notices.append(f"Leveling roadmap skipped: {_lvl_err}")

        # Diff lists (compare active legal trees, excluding class start root and inactive WS2)
        orig_nodes_set = set(orig_parsed["active_main_nodes"]) | set(orig_parsed["asc_nodes"])
        opt_nodes_set = set(opt_parsed["active_main_nodes"]) | set(opt_parsed["asc_nodes"])
        added_nodes = opt_nodes_set - orig_nodes_set
        removed_nodes = orig_nodes_set - opt_nodes_set

        orig_sup_set = set(orig_supports)
        opt_sup_set = set(opt_supports)
        orig_sp_set = set(orig_lists["spirit_gems"])
        opt_sp_set = set(opt_lists["spirit_gems"])
        orig_act_set = set(_extract_non_spirit_active_skills(orig_xml, main_gem.name, gd))
        opt_act_set = set(_extract_non_spirit_active_skills(opt_xml, main_gem.name, gd))
        orig_u_set = set(orig_lists["uniques"])
        opt_u_set = set(opt_lists["uniques"])
        orig_ks_set = set(orig_parsed["keystones"])
        opt_ks_set = set(opt_parsed["keystones"])
        orig_not_set = set(orig_parsed["notables"])
        opt_not_set = set(opt_parsed["notables"])

        _, orig_anoint_val = _extract_amulet_anoint(orig_xml)
        _, opt_anoint_val = _extract_amulet_anoint(opt_xml)

        deltas = _compute_deltas(orig_snap, opt_snap)
        improved = bool(
            (opt_xml != orig_xml)
            and (
                deltas["score"]["diff"] > 0.05
                or deltas["dps"]["pct"] > 0.5
                or deltas["ehp"]["pct"] > 0.5
            )
        )

        def compare_research():
            # Only run after the official search, replay, exports and diffs are
            # complete. Constrained modes may not introduce a new loadout.
            finalists = [
                ("original", ev_orig, score_orig, sim_orig["combined_sim_score"]),
                ("optimized", ev_opt, score_opt, sim_opt["combined_sim_score"]),
            ]
            trainer_status = "constrained"
            research_xml = None
            if compare_trainer and not (cancel_fn and cancel_fn()):
                _emit("Searching separately for an experimental build…")
                try:
                    trial_xml, info = _focused_candidate(
                        w, gd, econ, cache_dir, cls, asc, main_gem, eff_budget, eff_ps,
                        tier.character_level if native_full else orig_char_lvl,
                        max(1, int(tree_iterations)), max(1, min(400, int(full_episodes))) if native_full else 1,
                        max(1, min(12, int(workers))) if native_full else 1,
                        None if rng_seed is None else int(rng_seed) + 1,
                        lambda msg: _emit(f"Experimental · {msg}"), cancel_fn, experimental=True,
                    )
                    trainer_status = info["status"]
                    if trial_xml:
                        parsed = _parse_xml_tree_and_skills(trial_xml, gd)
                        group, _, _, links = _find_main_skill_group(
                            parsed["skill_groups"], parsed["main_group_idx"], main_gem.name, gd,
                        )
                        names = [g.get("nameSpec").strip() for g in links if g.get("nameSpec")]
                        confirmed, raw, dps, duty, rage = _price_xml_rotation(
                            w, gd, main_gem, _sup_objs_from_names(names), trial_xml,
                            group + 1 if group >= 0 else parsed["main_group_idx"],
                        )
                        paid = _encounter_view(raw, dps, duty, rage, confirmed)
                        st = paid.stats
                        if confirmed in (orig_xml, opt_xml):
                            trainer_status = "duplicate"
                        elif (not raw.ok or raw.main_skill_name != main_gem.name or raw.ascendancy_name != asc.name
                              or st.disabled_item_slots or st.spirit_unreserved < 0
                              or st.req_str > st.str_val or st.req_dex > st.dex_val or st.req_int > st.int_val):
                            trainer_status = "rejected"
                        elif not _passes_regression_guardrails(paid):
                            trainer_status = "guardrails"
                        else:
                            calc = _calc_score(paid)
                            finalists.append(("experimental", paid, calc, None))
                            research_xml = confirmed
                except Exception as exc:
                    # A failed optional search cannot invalidate the completed
                    # official build. The two official snapshots still compare.
                    trainer_status = "unavailable"
                    _emit(f"Experimental trainer unavailable ({type(exc).__name__}). Comparing official builds only.")
            if cancel_fn and cancel_fn():
                return {"status": "cancelled"}
            _emit("Comparing verified and experimental encounters…")
            comparison = _research_comparison(_sim_with_geometry, finalists, trainer_status=trainer_status)
            if research_xml and comparison["selected"] == "experimental":
                comparison["pob_code"] = encode_pob_code(research_xml)
            return comparison

        extra = {}
        if compare_experimental is True:
            try:
                extra["experimental"] = compare_research()
            except Exception as exc:
                extra["experimental"] = {"status": "unavailable", "reason": type(exc).__name__}
        return {
            "ok": True,
            "mode": eff_mode,
            **extra,
            **({"trainer_search": trainer_search} if trainer_search else {}),
            **({"rust_funnel": rust_funnel_opt_meta} if rust_funnel_opt_meta is not None else {}),
            "playstyle": eff_ps,
            "budget": eff_budget,
            "improved": improved,
            "elapsed_seconds": round(time.perf_counter() - t0, 1),
            "notices": auto_filled_notes,
            "original": orig_snap,
            "optimized": opt_snap,
            "deltas": deltas,
            "changes": {
                "supports_added": sorted(opt_sup_set - orig_sup_set),
                "supports_removed": sorted(orig_sup_set - opt_sup_set),
                "spirit_added": sorted(opt_sp_set - orig_sp_set),
                "spirit_removed": sorted(orig_sp_set - opt_sp_set),
                "skills_added": sorted(opt_act_set - orig_act_set),
                "skills_removed": sorted(orig_act_set - opt_act_set),
                "uniques_added": sorted(opt_u_set - orig_u_set),
                "uniques_removed": sorted(orig_u_set - opt_u_set),
                "gear_changes": gear_changes,
                "keystones_added": sorted(opt_ks_set - orig_ks_set),
                "keystones_removed": sorted(orig_ks_set - opt_ks_set),
                "notables_added": sorted(opt_not_set - orig_not_set),
                "notables_removed": sorted(orig_not_set - opt_not_set),
                "anoint_before": orig_anoint_val,
                "anoint_after": opt_anoint_val,
                "nodes_added_count": len(added_nodes),
                "nodes_removed_count": len(removed_nodes),
                "respec_points": len(removed_nodes),
            },
        }
    finally:
        if owns_worker:
            w.close()


# The first yield offers a trainer job. Send True to accept it, then send
# (XML, metadata) at the join point. Closing the iterator releases PoB.
optimize_pob_steps = optimize_pob_xml.__wrapped__
