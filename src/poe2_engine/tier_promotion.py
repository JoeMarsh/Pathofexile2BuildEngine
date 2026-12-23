"""Monotonic Upward Budget-Tier Promotion (`SSF -> League Start -> Mid-Game -> Endgame`).

Enforces the strict budget feasibility hierarchy across MAP-Elites archives:
    SSF (0 Uniques) ⊆ League Start (2D) ⊆ Mid-Game (25D) ⊆ Endgame (150D {SC, Balanced, HC})

Any valid build in a cheaper tier is deterministically upgraded to each higher tier's
rare gear tier, gem level/quality, 5L->6L support socket, passive point cap, and ascendancy
point cap, verified directly in Headless PoB2 + the Boss/Map Combat Simulator, and adopted
whenever the higher tier has not yet sampled that archetype or holds a weaker version.
Expensive Unique / Lineage builds are NEVER copied downward.
"""

from __future__ import annotations

import concurrent.futures
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

import networkx as nx

from poe2_engine.config import BUDGET_TIERS, CACHE_DIR, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import (
    AscendancyInfo,
    ClassInfo,
    GameData,
    GemInfo,
    load_game_data,
    support_family_keys,
)
from poe2_engine.economy import (
    EconomySnapshot,
    is_lineage_allowed_for_tier,
    load_economy_snapshot,
)
from poe2_engine.leveling import _bfs_connected_prefix
from poe2_engine.optimizer import (
    _solve_exact_minion_count,
    infer_earned_config,
    leaves_spirit_to_an_army,
    strip_rakiata_conflicting_utilities,
)
from poe2_engine.scoring import normalize_playstyle, score_evaluation
from poe2_engine.sim import simulate_build_suite
from poe2_engine.site_exporter import (
    _get_process_worker,
    _get_worker_game_data,
    _reconstruct_spec_and_gear,
    _resolve_tier_with_level,
)
from poe2_engine.synergy import (
    get_synergy_graph,
    is_one_button_skill,
    required_ascendancy_node_for_skill,
)
from poe2_engine.trainer import (
    ArchiveEntry,
    MAPElitesArchive,
    _behavior_cell,
    fit_off_attribute_gem_levels,
    resolve_main_gem_index,
    resolve_totem_limit,
    score_entry_for_playstyle,
    set_main_skill_count,
    solve_companion_minion_army_count,
    sync_main_skill_stat_set,
)
from poe2_engine.tree_optimizer import (
    _asc_node_meta_for,
    _asc_point_cost,
    _excluded_node_phrases,
    _keywords_for_skill,
    _violates_asc_exclusivity,
    auto_attribute_choices,
    choose_ascendancy_nodes,
    repair_attribute_choices,
    score_node_relevance,
)
from poe2_engine.uniques import rebalance_spec_for_uniques

_ROMAN_RE = re.compile(r"\s+(I|II|III|IV|V)$", re.IGNORECASE)


def _passive_points_for_level(char_level: int) -> int:
    return max(1, (int(char_level) - 1) + 24)


def _adapt_ascendancy_nodes(
    gd: GameData,
    asc: AscendancyInfo,
    src_asc_nodes: list[int],
    src_main_nodes: list[int],
    target_asc_pts: int,
    kws: list[tuple[str, float]],
    excl: tuple[str, ...],
    main_gem: GemInfo,
) -> list[int]:
    """Trim or extend connected ascendancy nodes to `target_asc_pts` while preserving required unlocks."""
    if target_asc_pts <= 0 or not asc.start_node_id or asc.name not in gd.ascendancy_graphs:
        return []
    g_asc = gd.ascendancy_graphs[asc.name]
    root = asc.start_node_id
    if root not in g_asc:
        return []

    uses_oracle_unseen = asc.name == "Oracle" and any(
        isinstance(gd.nodes.get(n, {}).get("unlockConstraint"), dict)
        and str(gd.nodes[n]["unlockConstraint"].get("ascendancy") or "") == "Oracle"
        for n in src_main_nodes
    )
    req_nid = required_ascendancy_node_for_skill(gd, asc.name, main_gem.name)
    if req_nid is None and uses_oracle_unseen:
        req_nid = 5571

    cur_nodes = [n for n in src_asc_nodes if n in g_asc and n != root]
    cur_pts = _asc_point_cost(gd, cur_nodes)

    if cur_pts == target_asc_pts and not _violates_asc_exclusivity(gd, g_asc, {root}, cur_nodes):
        return cur_nodes

    if cur_pts > target_asc_pts:
        # SSF (8 asc pts) -> League Start (6 asc pts): strictly trim leaf nodes from existing verified notables first
        # so we never introduce an incompatible downside notable (e.g. Abyssal Lich Umbral Souls killing minions)!
        trim_set = {root} | set(cur_nodes)
        while _asc_point_cost(gd, [n for n in cur_nodes if n in trim_set]) > target_asc_pts:
            leaves = [
                n
                for n in cur_nodes
                if n in trim_set
                and n != req_nid
                and sum(1 for nb in g_asc.neighbors(n) if nb in trim_set) <= 1
            ]
            if not leaves:
                break
            leaves.sort(key=lambda x: score_node_relevance(_asc_node_meta_for(gd, x, asc.name), kws, excl))
            trim_set.remove(leaves[0])
        trimmed = [n for n in cur_nodes if n in trim_set]
        if (
            _asc_point_cost(gd, trimmed) <= target_asc_pts
            and _asc_point_cost(gd, trimmed) >= max(2, target_asc_pts - 2)
            and not _violates_asc_exclusivity(gd, g_asc, {root}, trimmed)
        ):
            return trimmed
        pref = choose_ascendancy_nodes(
            gd, asc, target_asc_pts, kws, required_node_id=req_nid, exclude_phrases=excl
        )
        return pref

    # cur_pts < target_asc_pts (e.g. League Start 6 -> Mid-Game 8): preserve existing nodes & add best connected branch!
    allocated = {root} | set(cur_nodes)
    chosen = list(cur_nodes)
    if req_nid is not None and req_nid in g_asc and req_nid not in allocated and nx.has_path(g_asc, root, req_nid):
        rpath = [x for x in nx.shortest_path(g_asc, root, req_nid) if x not in allocated and x != root]
        if cur_pts + _asc_point_cost(gd, rpath) <= target_asc_pts and not _violates_asc_exclusivity(gd, g_asc, allocated, rpath):
            for x in rpath:
                allocated.add(x)
                chosen.append(x)

    notables = [
        n
        for n in g_asc.nodes
        if n != root
        and not _asc_node_meta_for(gd, n, asc.name).get("isMultipleChoice")
        and (
            _asc_node_meta_for(gd, n, asc.name).get("isNotable")
            or _asc_node_meta_for(gd, n, asc.name).get("isMultipleChoiceOption")
        )
    ]
    for _ in range(4):
        pts_now = _asc_point_cost(gd, chosen)
        if pts_now >= target_asc_pts:
            break
        rem = target_asc_pts - pts_now
        best_add: list[int] | None = None
        best_val = -1e9
        for cand_pool in (notables, list(g_asc.nodes)):
            for tid in cand_pool:
                if tid in allocated or tid == root:
                    continue
                meta = _asc_node_meta_for(gd, tid, asc.name)
                if meta.get("isMultipleChoice"):
                    continue
                stats_low = " ".join(str(s) for s in (meta.get("stats") or [])).lower()
                if "select a warband to reveal new passive skills" in stats_low:
                    continue
                if "minion" in set(main_gem.tags) and (
                    "cannot have" in stats_low
                    or "have no undead" in stats_low
                    or "instead of summoning" in stats_low
                    or "sacrifice your" in stats_low
                    or int(tid) == 26085
                ):
                    continue
                paths = [nx.shortest_path(g_asc, s, tid) for s in allocated if nx.has_path(g_asc, s, tid)]
                if not paths:
                    continue
                new_n = [x for x in min(paths, key=len) if x not in allocated]
                if not new_n:
                    continue
                c = _asc_point_cost(gd, new_n)
                if c <= 0 or c > rem or _violates_asc_exclusivity(gd, g_asc, allocated, new_n):
                    continue
                v = sum(
                    score_node_relevance(_asc_node_meta_for(gd, x, asc.name), kws, excl)
                    + (4.5 if _asc_node_meta_for(gd, x, asc.name).get("isNotable") else 0.5)
                    for x in new_n
                ) / max(1, c)
                if v > best_val:
                    best_val = v
                    best_add = new_n
            if best_add:
                break
        if not best_add:
            break
        for x in best_add:
            allocated.add(x)
            chosen.append(x)
    return chosen


def _adapt_main_tree(
    gd: GameData,
    cls: ClassInfo,
    asc_name: str,
    asc_nodes: list[int],
    src_main: list[int],
    src_ws1: list[int],
    src_ws2: list[int],
    target_passives: int,
    kws: list[tuple[str, float]],
    excl: tuple[str, ...],
) -> tuple[list[int], list[int], list[int]]:
    """Trim or top up `src_main` to `target_passives` on the legal passive graph, preserving connectivity."""
    g = gd.main_graph_for(asc_name, asc_nodes)
    root = cls.start_node_id
    if root not in g:
        return list(src_main[:target_passives]), [], []

    # Include any legally unlocked non-Oracle multi-notable capstones present in src_main
    alloc_union = {root} | set(src_main) | set(asc_nodes)
    g_work = g
    extra_legal = [
        n
        for n in src_main
        if n != root and n not in g and gd.is_node_unlocked(n, asc_name, alloc_union)
    ]
    if extra_legal:
        g_work = g.copy()
        for n in extra_legal:
            g_work.add_node(n)
            for lid in gd.nodes.get(n, {}).get("linked", []):
                lid_i = int(lid)
                if lid_i in g_work:
                    g_work.add_edge(n, lid_i)

    kept = {root} | {n for n in src_main if n in g_work and gd.is_node_unlocked(n, asc_name, alloc_union)}
    sub = g_work.subgraph(kept)
    cur_set = set(nx.node_connected_component(sub, root)) if root in sub else {root}
    protected = {n for n in cur_set if gd.nodes.get(n, {}).get("isKeystone")}

    # Trim excess leaves if target_passives < current count (e.g. SSF 113 -> League Start 111)
    while len(cur_set) - 1 > target_passives:
        leaves = [
            n
            for n in cur_set
            if n != root and n not in protected and sum(1 for nb in g_work.neighbors(n) if nb in cur_set) <= 1
        ]
        if not leaves:
            break
        leaves.sort(key=lambda n: score_node_relevance(gd.nodes.get(n, {}), kws, excl))
        cur_set.remove(leaves[0])

    # Top up freed / newly unlocked passive points (e.g. League Start 111 -> Mid-Game 115 -> Endgame 118)
    if len(cur_set) - 1 < target_passives:
        dist_root = nx.single_source_shortest_path_length(g_work, root, cutoff=42)
        notables = [
            nid
            for nid in dist_root
            if nid not in cur_set
            and (gd.nodes.get(nid, {}).get("isNotable") or gd.nodes.get(nid, {}).get("isJewelSocket"))
            and score_node_relevance(gd.nodes.get(nid, {}), kws, excl) > 0.5
        ]
        while len(cur_set) - 1 < target_passives and notables:
            rem = target_passives - (len(cur_set) - 1)
            max_h = min(8, rem)
            dists = {u: 0 for u in cur_set}
            parent: dict[int, int] = {}
            frontier = list(cur_set)
            for depth in range(1, max_h + 1):
                nxt: list[int] = []
                for u in frontier:
                    for v in g_work.neighbors(u):
                        if v not in dists and not gd.nodes.get(v, {}).get("isKeystone"):
                            dists[v] = depth
                            parent[v] = u
                            nxt.append(v)
                if not nxt:
                    break
                frontier = nxt
            best_path: list[int] | None = None
            best_eff = -1.0
            for tid in notables:
                if tid in cur_set or tid not in dists:
                    continue
                d = dists[tid]
                if d <= 0 or d > rem:
                    continue
                path: list[int] = []
                c = tid
                while c not in cur_set:
                    path.append(c)
                    c = parent[c]
                path.reverse()
                eff = sum(score_node_relevance(gd.nodes.get(x, {}), kws, excl) for x in path) / len(path)
                if eff > best_eff:
                    best_eff = eff
                    best_path = path
            if not best_path:
                break
            for nid in best_path:
                if len(cur_set) - 1 < target_passives:
                    cur_set.add(nid)
            notables = [t for t in notables if t not in cur_set]

        while len(cur_set) - 1 < target_passives:
            best_nb: int | None = None
            best_sc = -1.0
            for u in list(cur_set):
                for v in g_work.neighbors(u):
                    if v in cur_set:
                        continue
                    meta = gd.nodes.get(v, {})
                    if meta.get("isKeystone") or meta.get("isClassStart") or meta.get("ascendancyName"):
                        continue
                    sc = score_node_relevance(meta, kws, excl)
                    if sc > best_sc:
                        best_sc = sc
                        best_nb = v
            if best_nb is None:
                break
            cur_set.add(best_nb)

    # Order in BFS sequence from root
    ordered: list[int] = []
    visited = {root}
    queue = [root]
    while queue and len(ordered) < target_passives:
        u = queue.pop(0)
        for v in g_work.neighbors(u):
            if v in cur_set and v not in visited:
                visited.add(v)
                ordered.append(v)
                queue.append(v)
                if len(ordered) >= target_passives:
                    break

    ws1_out: list[int] = []
    ws2_out: list[int] = []
    if src_ws1 or src_ws2:
        ws1_s = set(src_ws1)
        ws2_s = set(src_ws2)
        main_s = set(ordered)
        if (
            ws1_s <= main_s
            and not (ws1_s & ws2_s)
            and all(n in g_work and gd.is_node_unlocked(n, asc_name, main_s | ws2_s | set(asc_nodes)) for n in ws2_s)
        ):
            ws2_tree = ({root} | (main_s - ws1_s) | ws2_s)
            sub_ws2 = g_work.subgraph(ws2_tree)
            if root in sub_ws2 and len(nx.node_connected_component(sub_ws2, root)) == len(ws2_tree):
                ws1_out = list(src_ws1)
                ws2_out = list(src_ws2)

    return ordered, ws1_out, ws2_out


def _upgrade_supports_for_tier(
    gd: GameData,
    main_gem: GemInfo,
    src_supports: list[str],
    target_tier_name: str,
    char_level: int,
    support_slots: int,
    offense_profile: str,
) -> list[str]:
    """Upgrade Roman-tier supports and fill newly unlocked 6L support slots legally."""
    allow_lin = is_lineage_allowed_for_tier(target_tier_name, char_level)
    is_minion = "minion" in set(main_gem.tags)
    compat_pool = gd.get_compatible_supports(
        main_gem, limit=36, offense_profile=offense_profile, allow_lineage=allow_lin
    )
    best_tier_by_base: dict[str, GemInfo] = {}
    for sg in compat_pool:
        if sg.is_lineage:
            continue
        base_nm = _ROMAN_RE.sub("", sg.name.strip()).strip().lower()
        prev = best_tier_by_base.get(base_nm)
        if prev is None or sg.tier > prev.tier:
            best_tier_by_base[base_nm] = sg

    chosen: list[GemInfo] = []
    used_fams: set[str] = set()
    for sname in src_supports:
        sg = gd.gems_by_name.get(sname)
        if sg is None or not sg.is_support:
            continue
        if sg.is_lineage and not allow_lin:
            continue
        if is_minion and sg.name.lower() == "minion instability":
            continue
        if not sg.is_lineage:
            base_nm = _ROMAN_RE.sub("", sg.name.strip()).strip().lower()
            upg = best_tier_by_base.get(base_nm)
            if upg is not None and upg.unlock_level <= char_level and upg.tier > sg.tier:
                sg = upg
        fams = set(support_family_keys(sg))
        if fams & used_fams:
            continue
        used_fams.update(fams)
        chosen.append(sg)
        if len(chosen) >= support_slots:
            break

    if len(chosen) < support_slots:
        for sg in compat_pool:
            if is_minion and sg.name.lower() == "minion instability":
                continue
            if sg.unlock_level > char_level:
                continue
            fams = set(support_family_keys(sg))
            if fams & used_fams:
                continue
            used_fams.update(fams)
            chosen.append(sg)
            if len(chosen) >= support_slots:
                break

    return [g.name for g in chosen[:support_slots]]


def _promote_single_entry_worker(
    task: tuple[dict[str, Any], str, str, bool, str, dict[str, Any]],
) -> tuple[str, dict[str, Any] | None]:
    """Subprocess worker: deterministically upgrade `src_dict` to `(target_tier, target_ps, target_1b)` in Headless PoB2."""
    src_dict, target_tier, target_ps, target_1b, cache_dir_str, econ_dict = task
    try:
        gd = _get_worker_game_data(cache_dir_str)
        econ = EconomySnapshot.from_dict(econ_dict)
        worker = _get_process_worker()

        e = ArchiveEntry.from_dict(src_dict)
        cls = gd.find_class(e.class_id)
        asc = gd.find_ascendancy(cls, e.ascendancy_name)
        gem = gd.find_gem(e.main_skill)
        ps = normalize_playstyle(target_ps)
        tier_cfg = BUDGET_TIERS[target_tier]

        if target_1b:
            ok_1b, _ = is_one_button_skill(gem)
            if not ok_1b or gem.name.lower() == "twister":
                return e.archetype_key, None

        # Filter any uniques that exceed target_tier rules (upward promotion satisfies this automatically,
        # but guard strictly so SSF / 2D caps are never violated)
        if not tier_cfg.allow_uniques:
            e.equipped_uniques = []
        elif e.equipped_uniques:
            kept_u = [
                u
                for u in e.equipped_uniques
                if float(u.get("divines", 0.0) or 0.0) <= tier_cfg.max_unique_divines
            ]
            if sum(float(u.get("divines", 0.0) or 0.0) for u in kept_u) <= tier_cfg.max_divines:
                e.equipped_uniques = kept_u
            else:
                e.equipped_uniques = []

        # When moving UP to a higher budget tier, clear lower-tier custom rare overrides so
        # synthesize_gear_plan upgrades every rare slot to the higher tier's affix rolls & skill levels!
        same_budget_tier = (e.budget_tier == target_tier)
        if not same_budget_tier:
            e.custom_rare_items = {}
            if e.budget_tier == "ssf":
                e.custom_jewel_raw = ""

        w_type = gem.weapon_types[0] if gem.weapon_types else ("Sceptre" if "minion" in gem.tags else "Wand")
        kws = _keywords_for_skill(
            gem,
            w_type,
            e.defense_profile or "es_hybrid",
            offense_profile=e.offense_profile or "hit_crit",
            giants_blood_shield=bool(e.giants_blood_shield),
            dual_wield=bool(getattr(e, "dual_wield", False)),
            stat_axis=e.stat_axis or "",
        )
        excl = _excluded_node_phrases(
            gem,
            w_type,
            offense_profile=e.offense_profile or "hit_crit",
            defense_profile=e.defense_profile or "",
            dual_wield=bool(getattr(e, "dual_wield", False)),
        )

        new_asc = _adapt_ascendancy_nodes(
            gd, asc, list(e.ascendancy_nodes), list(e.main_nodes), tier_cfg.ascendancy_points, kws, excl, gem
        )
        target_passives = _passive_points_for_level(tier_cfg.character_level)
        new_main, new_ws1, new_ws2 = _adapt_main_tree(
            gd,
            cls,
            asc.name,
            new_asc,
            list(e.main_nodes),
            list(e.weapon_set1_nodes),
            list(e.weapon_set2_nodes),
            target_passives,
            kws,
            excl,
        )
        new_supports = _upgrade_supports_for_tier(
            gd,
            gem,
            list(e.supports),
            target_tier,
            tier_cfg.character_level,
            tier_cfg.support_slots,
            e.offense_profile or "hit_crit",
        )

        e.budget_tier = target_tier
        e.character_level = tier_cfg.character_level
        e.playstyle = ps
        e.one_button = bool(target_1b)
        e.ascendancy_nodes = new_asc
        e.main_nodes = new_main
        e.weapon_set1_nodes = new_ws1
        e.weapon_set2_nodes = new_ws2
        e.supports = new_supports
        e.keystones = [
            str(gd.nodes[n]["name"])
            for n in (*new_main, *new_ws2)
            if gd.nodes.get(n, {}).get("isKeystone") and gd.nodes[n].get("name")
        ]
        e.attribute_choices = auto_attribute_choices(
            gd, new_main, gem, existing_choices=e.attribute_choices, stat_axis=e.stat_axis or ""
        )

        spec, gear, _raw_skills, _ = _reconstruct_spec_and_gear(
            gd, econ, e, target_tier, bool(target_1b), eval_stats=None, include_exports=False
        )
        sup_gems = [gd.gems_by_name[n] for n in e.supports if n in gd.gems_by_name]
        sp_gems = [gd.gems_by_name[n] for n in e.spirit_gems if n in gd.gems_by_name]
        if any(s.name.lower() == "rakiata's flow" for s in sup_gems) and spec.get("skills"):
            spec["skills"] = [spec["skills"][0], *strip_rakiata_conflicting_utilities(spec["skills"][1:])]

        ev = worker.evaluate_spec(spec)
        if not ev.ok:
            return e.archetype_key, None

        if gear.equipped_uniques:
            u_slots = {str(u.get("slot", "")) for u in gear.equipped_uniques}
            spec, ev = rebalance_spec_for_uniques(worker, spec, ev, u_slots, tier_cfg.target_min_ele_res)
            gear.items = list(spec.get("items") or gear.items)

        ws_map = spec.get("weaponSets") or None
        rep_attr, rep_ev = repair_attribute_choices(
            worker,
            gd,
            cls,
            asc,
            gem,
            list(e.main_nodes),
            list(e.ascendancy_nodes),
            current_choices=spec.get("attributeChoices"),
            eval_result=ev,
            weapon_sets=ws_map,
            active_weapon_set=1,
            stat_axis=e.stat_axis or "",
        )
        if rep_ev.ok:
            e.attribute_choices = dict(rep_attr)
            spec["attributeChoices"] = rep_attr
            ev = rep_ev

        spec, ev, _ = fit_off_attribute_gem_levels(worker, gd, spec, ev)

        tags = set(gem.tags)
        mc = 1
        if "minion" in tags and gem.spirit_cost > 0:
            mc = _solve_exact_minion_count(worker, spec)
            set_main_skill_count(spec, mc, game_data=gd)
            ev_m = worker.evaluate_spec(spec)
            if ev_m.ok:
                ev = ev_m
        if leaves_spirit_to_an_army(gem):
            _army_cnt, ev_army = solve_companion_minion_army_count(worker, spec)
            if ev_army is not None and ev_army.ok:
                ev = ev_army
                ma_idx = resolve_main_gem_index(spec, gd)
                mc = int(spec["skills"][0]["gems"][ma_idx].get("count", 1))
        elif "totem" in tags:
            all_n = list(dict.fromkeys([*e.main_nodes, *e.weapon_set2_nodes, *e.ascendancy_nodes]))
            mc = resolve_totem_limit(gd, gem, ev.stats, all_n, sp_gems, spec.get("skills", [])[1:], items=spec.get("items"))
            set_main_skill_count(spec, mc, game_data=gd)
            ev_t = worker.evaluate_spec(spec)
            if ev_t.ok:
                ev = ev_t

        combo_pair = get_synergy_graph(gd).resolve_combo_partner(gem, one_button=bool(target_1b))
        combo_mult = combo_pair.rotation_dps_mult if combo_pair is not None else 1.0
        spec["config"] = infer_earned_config(
            HONEST_BOSS_CONFIG,
            gem,
            sp_gems,
            spec.get("skills", [])[1:],
            eval_stats=ev.stats,
            main_count=mc,
            one_button=bool(target_1b),
            combo_pair=combo_pair,
            supports=sup_gems,
            gear=gear,
        )
        sync_main_skill_stat_set(spec, gem, gear.offense_profile, game_data=gd)
        ev2 = worker.evaluate_spec(spec)
        if ev2.ok:
            ev = ev2
        if not ev.ok or ev.stats.effective_dps <= 1.0:
            return e.archetype_key, None

        sc = score_evaluation(
            ev, tier_cfg, gem, gear.estimated_divines, combo_rotation_mult=combo_mult, playstyle=ps
        )
        sim_rep = simulate_build_suite(
            ev,
            main_gem=gem,
            boss_runs=10,
            map_runs=6,
            seed=2000 + (abs(hash((target_tier, ps, target_1b, e.archetype_key))) % 50000),
            combo_rotation_mult=combo_mult,
            playstyle=ps,
        )
        fit = round(0.45 * sc.overall + 0.55 * sim_rep.combined_sim_score, 2)
        st = ev.stats

        e.estimated_divines = round(gear.estimated_divines, 2)
        e.anoint_notable = gear.anoint_notable
        e.defense_profile = gear.defense_profile
        e.offense_profile = gear.offense_profile
        e.combo_partner = combo_pair.partner_skill if combo_pair is not None else ""
        e.combo_mechanic = combo_pair.mechanic if combo_pair is not None else ""
        e.button_count = 1 if target_1b else (2 if combo_pair is not None else 2)
        e.behavior_cell = _behavior_cell(sim_rep)
        e.pob_score = round(sc.overall, 2)
        e.sim_combined = round(sim_rep.combined_sim_score, 2)
        e.sim_bosser = round(sim_rep.bosser_sim_score, 2)
        e.sim_mapper = round(sim_rep.mapper_sim_score, 2)
        e.sim_tank = round(sim_rep.tank_sim_score, 2)
        e.effective_dps = round(st.effective_dps, 1)
        e.total_ehp = round(st.total_ehp, 1)
        e.pinnacle_ttk = round(sim_rep.pinnacle_boss.avg_ttk_seconds, 2)
        e.pinnacle_kill_rate = round(sim_rep.pinnacle_boss.kill_rate, 3)
        e.maps_per_hour = round(sim_rep.t15_map.maps_per_hour, 2)
        e.map_survival_rate = round(sim_rep.t15_map.survival_rate, 3)
        e.mana_uptime = round(sim_rep.pinnacle_boss.mana_uptime, 3)
        e.deflect_chance = round(st.deflect_chance, 1)
        e.fitness = fit
        e.updated_at = time.time()
        return e.archetype_key, e.to_dict()
    except Exception:
        return str(src_dict.get("archetype_key") or ""), None


def _run_promotion_stage(
    pool: concurrent.futures.ProcessPoolExecutor | None,
    donors: dict[str, ArchiveEntry],
    target_arch: MAPElitesArchive,
    target_tier: str,
    target_ps: str,
    target_1b: bool,
    cache_dir_str: str,
    econ_dict: dict[str, Any],
    margin: float = 0.15,
) -> tuple[int, int]:
    """Promote/upgrade `donors` into `target_arch`. Returns `(added_missing, improved_existing)`."""
    if not donors:
        return 0, 0
    tasks = [
        (d.to_dict(), target_tier, target_ps, target_1b, cache_dir_str, econ_dict)
        for d in donors.values()
    ]
    results: list[tuple[str, dict[str, Any] | None]] = []
    if pool is not None and len(tasks) > 2:
        futs = [pool.submit(_promote_single_entry_worker, t) for t in tasks]
        for fut in concurrent.futures.as_completed(futs):
            results.append(fut.result())
    else:
        for t in tasks:
            results.append(_promote_single_entry_worker(t))

    added = 0
    improved = 0
    for akey, new_dict in results:
        if not akey or new_dict is None:
            continue
        cand = ArchiveEntry.from_dict(new_dict)
        existing = target_arch.archetypes.get(akey)
        if existing is None:
            target_arch.archetypes[akey] = cand
            cell_prev = target_arch.cells.get(cand.behavior_cell)
            if cell_prev is None or cand.fitness > cell_prev.fitness:
                target_arch.cells[cand.behavior_cell] = cand
            added += 1
        elif cand.fitness > existing.fitness + margin:
            target_arch.archetypes[akey] = cand
            cell_prev = target_arch.cells.get(cand.behavior_cell)
            if cell_prev is None or cand.fitness > cell_prev.fitness:
                target_arch.cells[cand.behavior_cell] = cand
            improved += 1

    if added > 0 or improved > 0:
        target_arch.save()
    return added, improved


def promote_archives_upward(
    cache_dir: Path = CACHE_DIR,
    data_cache_dir: Path | None = None,
    workers: int = 24,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Cascade monotonic upward promotions across `SSF -> League Start -> Mid-Game -> Endgame {Bal, SC, HC, 1B}`."""
    t0 = time.perf_counter()
    gd_dir = data_cache_dir or cache_dir
    gd = load_game_data(gd_dir, auto_extract=False)
    econ = load_economy_snapshot(cache_dir=gd_dir)
    econ_dict = econ.to_dict()
    gd_dir_str = str(gd_dir)

    eff_workers = workers if workers > 0 else min(24, max(1, (os.cpu_count() or 8) - 4))
    summary: dict[str, dict[str, int]] = {}

    def _log(msg: str) -> None:
        if progress_cb:
            progress_cb(msg)

    arch_ssf = MAPElitesArchive(path=cache_dir / "map_elites_ssf.json")
    arch_ls = MAPElitesArchive(path=cache_dir / "map_elites_league_start.json")
    arch_mg = MAPElitesArchive(path=cache_dir / "map_elites_mid_game.json")
    arch_eg = MAPElitesArchive(path=cache_dir / "map_elites_endgame.json")
    arch_eg_sc = MAPElitesArchive(path=cache_dir / "map_elites_endgame_sc.json")
    arch_eg_hc = MAPElitesArchive(path=cache_dir / "map_elites_endgame_hc.json")
    arch_eg_1b = MAPElitesArchive(path=cache_dir / "map_elites_endgame_one_button.json")
    arch_ls_1b_path = cache_dir / "map_elites_league_start_one_button.json"
    arch_ls_1b = MAPElitesArchive(path=arch_ls_1b_path) if arch_ls_1b_path.exists() else None

    with concurrent.futures.ProcessPoolExecutor(max_workers=eff_workers) as pool:
        # 1. SSF -> League Start (2D)
        if arch_ssf.archetypes:
            _log(f"Stage 1/5: Promoting SSF ({len(arch_ssf.archetypes)}) -> League Start...")
            add1, imp1 = _run_promotion_stage(
                pool, arch_ssf.archetypes, arch_ls, "league_start", "balanced", False, gd_dir_str, econ_dict
            )
            summary["ssf_to_league_start"] = {"added": add1, "improved": imp1, "total": len(arch_ls.archetypes)}
            _log(f"  League Start now {len(arch_ls.archetypes)} archetypes (+{add1} missing, +{imp1} upgraded)")

        # 2. League Start -> Mid-Game (25D)  [now includes promoted SSF builds!]
        if arch_ls.archetypes:
            _log(f"Stage 2/5: Promoting League Start ({len(arch_ls.archetypes)}) -> Mid-Game...")
            add2, imp2 = _run_promotion_stage(
                pool, arch_ls.archetypes, arch_mg, "mid_game", "balanced", False, gd_dir_str, econ_dict
            )
            summary["league_start_to_mid_game"] = {"added": add2, "improved": imp2, "total": len(arch_mg.archetypes)}
            _log(f"  Mid-Game now {len(arch_mg.archetypes)} archetypes (+{add2} missing, +{imp2} upgraded)")

        # 3. Mid-Game -> Endgame Balanced (150D)
        if arch_mg.archetypes:
            _log(f"Stage 3/5: Promoting Mid-Game ({len(arch_mg.archetypes)}) -> Endgame Balanced...")
            add3, imp3 = _run_promotion_stage(
                pool, arch_mg.archetypes, arch_eg, "endgame", "balanced", False, gd_dir_str, econ_dict
            )
            summary["mid_game_to_endgame_bal"] = {"added": add3, "improved": imp3, "total": len(arch_eg.archetypes)}
            _log(f"  Endgame Balanced now {len(arch_eg.archetypes)} archetypes (+{add3} missing, +{imp3} upgraded)")

        # 4. Cross-pollinate across all 150D Endgame pools (Balanced <-> Softcore <-> Hardcore + 1-Button donor!)
        all_eg_keys: set[str] = (
            set(arch_eg.archetypes)
            | set(arch_eg_sc.archetypes)
            | set(arch_eg_hc.archetypes)
            | set(arch_eg_1b.archetypes)
        )
        eg_targets = [
            ("endgame_bal", arch_eg, "balanced"),
            ("endgame_sc", arch_eg_sc, "softcore"),
            ("endgame_hc", arch_eg_hc, "hardcore"),
        ]
        all_eg_sources = [arch_eg, arch_eg_sc, arch_eg_hc, arch_eg_1b]
        for label, tgt_arch, tgt_ps in eg_targets:
            donors: dict[str, ArchiveEntry] = {}
            for akey in all_eg_keys:
                cur_e = tgt_arch.archetypes.get(akey)
                best_donor: ArchiveEntry | None = None
                best_est = -1e9
                for src_arch in all_eg_sources:
                    if src_arch is tgt_arch:
                        continue
                    de = src_arch.archetypes.get(akey)
                    if de is None:
                        continue
                    est = score_entry_for_playstyle(de, tgt_ps)
                    if est > best_est:
                        best_est = est
                        best_donor = de
                if best_donor is None:
                    continue
                if cur_e is None or best_est > cur_e.fitness + 1.0:
                    donors[akey] = best_donor
            _log(f"Stage 4/5 ({label}): Evaluating {len(donors)} cross-Endgame 150D candidates for {tgt_ps}...")
            add_e, imp_e = _run_promotion_stage(
                pool, donors, tgt_arch, "endgame", tgt_ps, False, gd_dir_str, econ_dict
            )
            summary[f"cross_{label}"] = {"added": add_e, "improved": imp_e, "total": len(tgt_arch.archetypes)}
            _log(f"  {label} now {len(tgt_arch.archetypes)} archetypes (+{add_e} missing, +{imp_e} upgraded)")

        # 5. Upward 1-Button promotion into Endgame 1-Button (from League Start 1B + any 1B-eligible Endgame builds)
        donors_1b: dict[str, ArchiveEntry] = {}
        if arch_ls_1b is not None:
            donors_1b.update(arch_ls_1b.archetypes)
        for akey, e_bal in arch_eg.archetypes.items():
            if akey in arch_eg_1b.archetypes:
                continue
            g_obj = gd.gems_by_name.get(e_bal.main_skill)
            if g_obj is not None and is_one_button_skill(g_obj)[0] and g_obj.name.lower() != "twister":
                donors_1b.setdefault(akey, e_bal)
        if donors_1b:
            _log(f"Stage 5/5 (endgame_1b): Promoting {len(donors_1b)} 1-button candidates -> Endgame 1-Button...")
            add_1b, imp_1b = _run_promotion_stage(
                pool, donors_1b, arch_eg_1b, "endgame", "balanced", True, gd_dir_str, econ_dict
            )
            summary["to_endgame_1b"] = {"added": add_1b, "improved": imp_1b, "total": len(arch_eg_1b.archetypes)}
            _log(f"  Endgame 1-Button now {len(arch_eg_1b.archetypes)} archetypes (+{add_1b} missing, +{imp_1b} upgraded)")

    return {
        "ok": True,
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
        "stages": summary,
    }
