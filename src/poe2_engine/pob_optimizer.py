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
from pathlib import Path
from typing import Any, Callable

from poe2_engine.config import BUDGET_TIERS, CACHE_DIR, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import ClassInfo, GameData, GemInfo, load_game_data
from poe2_engine.economy import EconomySnapshot, load_economy_snapshot
from poe2_engine.optimizer import (
    _solve_exact_minion_count,
    infer_earned_config,
    is_lineage_allowed_for_tier,
)
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.pob_xml import encode_pob_code, load_xml_or_code
from poe2_engine.scoring import normalize_playstyle, score_evaluation
from poe2_engine.sim import simulate_build_suite
from poe2_engine.site_exporter import _reconstruct_spec_and_gear
from poe2_engine.synergy import get_synergy_graph
from poe2_engine.trainer import (
    ArchiveEntry,
    MAPElitesArchive,
    _resolve_tier_with_level,
    archive_path_for_budget,
    fit_off_attribute_gem_levels,
    resolve_totem_limit,
    set_main_skill_count,
    solve_companion_minion_army_count,
    sync_main_skill_stat_set,
    train_on_simulator,
)
from poe2_engine.tree_optimizer import (
    _asc_point_cost,
    optimize_passive_tree,
    repair_attribute_choices,
)
from poe2_engine.uniques import rebalance_spec_for_uniques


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
    if spec_el is not None:
        raw_nodes = (spec_el.attrib.get("nodes") or "").strip()
        if raw_nodes:
            for tok in raw_nodes.split(","):
                tok = tok.strip()
                if tok.isdigit():
                    all_nodes.append(int(tok))

    main_nodes: list[int] = []
    asc_nodes: list[int] = []
    notables: list[str] = []
    keystones: list[str] = []
    for nid in all_nodes:
        nd = gd.nodes.get(nid)
        if not nd:
            main_nodes.append(nid)
            continue
        if nd.get("ascendancyName"):
            asc_nodes.append(nid)
        else:
            main_nodes.append(nid)
        name = str(nd.get("name", "") or "").strip()
        if name:
            if nd.get("isKeystone"):
                keystones.append(name)
            elif nd.get("isNotable"):
                notables.append(name)

    # Skills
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

    return {
        "root": root,
        "main_group_idx": main_group_idx,
        "spec_el": spec_el,
        "all_nodes": all_nodes,
        "main_nodes": main_nodes,
        "asc_nodes": asc_nodes,
        "notables": sorted(set(notables)),
        "keystones": sorted(set(keystones)),
        "skill_groups": skill_groups,
    }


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
            if gi and not gi.is_support and gi.spirit_cost > 0:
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


def _infer_weapon_type(insp_raw: dict[str, Any], main_gem: GemInfo | None) -> str:
    insp = insp_raw.get("inspection") or {}
    for sl in insp.get("equippedSlots") or []:
        if str(sl.get("slot", "")) == "Weapon 1":
            wtype = str(sl.get("type", "") or sl.get("baseName", "") or "").strip()
            if wtype:
                return wtype
    if main_gem and getattr(main_gem, "weapon_types", None):
        return str(main_gem.weapon_types[0])
    return "Any"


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
    wmap = sim_dict.get("waystone_t15") or {}
    return {
        "label": label,
        "class_name": ev.class_name,
        "ascendancy_name": ev.ascendancy_name,
        "main_skill": ev.main_skill_name,
        "level": ev.character_level,
        "pob_code": encode_pob_code(xml_text),
        "has_build_json": has_build_json,
        "score": round(float(score_overall), 1),
        "passives_used": len(parsed["main_nodes"]),
        "asc_nodes_used": len(parsed["asc_nodes"]),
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
            "boss_ttk": round(float(boss.get("avg_ttk", 0.0)), 1),
            "maps_per_hour": round(float(wmap.get("maps_per_hour", 0.0)), 1),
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
    keys = ["dps", "ehp", "life", "es", "phys_max_hit", "ele_max_hit", "boss_kill_pct", "boss_ttk", "maps_per_hour"]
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


def _xml_skills_to_payload(skill_groups: list[ET.Element]) -> list[dict[str, Any]]:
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
            gems.append({
                "name": gname,
                "id": gid or None,
                "level": lvl,
                "quality": qual,
                "enabled": str(g.attrib.get("enabled", "true")).lower() != "false",
                "count": max(1, cnt),
            })
        out.append({
            "label": str(grp.attrib.get("label", "") or ""),
            "slot": str(grp.attrib.get("slot", "") or "") or None,
            "enabled": str(grp.attrib.get("enabled", "true")).lower() != "false",
            "includeInFullDPS": str(grp.attrib.get("includeInFullDPS", "false")).lower() == "true",
            "gems": gems,
        })
    return out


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
            tot_lim = resolve_totem_limit(gd, gem, ev1.stats, all_nodes, sp_gems, spec.get("skills", [])[1:])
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
        elif "minion" in gem.tags and gem.spirit_cost == 0:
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
    sync_main_skill_stat_set(spec, gem, gear.offense_profile, game_data=gd)
    spec["includeExports"] = True
    ev_final = worker.evaluate_spec(spec)
    if not ev_final.ok or not ev_final.pob_xml:
        raise RuntimeError(ev_final.error or "Failed to export optimized PoB2 XML.")
    return ev_final.pob_xml, (ev_final.poe2_build_json or "")


def optimize_pob_xml(
    source: str,
    *,
    mode: str = "keep_gear",
    playstyle: str = "balanced",
    budget_name: str = "endgame",
    tree_iterations: int = 30,
    optimize_supports: bool = True,
    optimize_tree: bool = True,
    respec_penalty: float = 0.0,
    full_episodes: int = 60,
    workers: int = 4,
    game_data: GameData | None = None,
    economy: EconomySnapshot | None = None,
    cache_dir: Path = CACHE_DIR,
    progress_cb: Callable[[str], None] | None = None,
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
    orig_xml = load_xml_or_code(source)
    orig_parsed = _parse_xml_tree_and_skills(orig_xml, gd)

    w = PoBWorker()
    try:
        ev_orig = w.evaluate_xml(orig_xml)
        if not ev_orig.ok:
            return {"ok": False, "error": f"Original PoB2 evaluation failed: {ev_orig.error}"}
        insp_orig = w.inspect_xml(orig_xml)
        orig_lists = _extract_inspection_lists(insp_orig, gd)

        # Resolve Class, Ascendancy, and Main Gem
        cls = next((c for c in gd.classes.values() if c.name.lower() == ev_orig.class_name.lower()), None)
        if cls is None:
            return {"ok": False, "error": f"Unknown PoE2 class '{ev_orig.class_name}' in imported PoB2."}
        asc = next((a for a in cls.ascendancies if a.name.lower() == ev_orig.ascendancy_name.lower()), None)
        if asc is None and cls.ascendancies:
            asc = cls.ascendancies[0]
        if asc is None:
            return {"ok": False, "error": f"Could not resolve ascendancy for class '{cls.name}'."}
        main_gem = gd.gems_by_name.get(ev_orig.main_skill_name)
        if main_gem is None:
            # Try case-insensitive lookup
            low = ev_orig.main_skill_name.strip().lower()
            main_gem = next((g for g in gd.active_gems if g.name.lower() == low), None)
        if main_gem is None:
            return {"ok": False, "error": f"Main skill '{ev_orig.main_skill_name}' was not found in extracted PoB2 gems."}

        g_idx, _, _, orig_sup_els = _find_main_skill_group(
            orig_parsed["skill_groups"], orig_parsed["main_group_idx"], main_gem.name, gd
        )
        orig_supports = [str(g.attrib.get("nameSpec", "")).strip() for g in orig_sup_els if g.attrib.get("nameSpec")]

        _emit(f"Benchmarking original {asc.name} — {main_gem.name}...")
        sim_orig = simulate_build_suite(ev_orig, main_gem=main_gem, boss_runs=10, map_runs=6, playstyle=eff_ps).to_dict()
        est_div = float(tier.max_divines or 0.0) * 0.5
        score_orig = score_evaluation(ev_orig, tier, main_gem, est_div, playstyle=eff_ps).overall

        orig_snap = _serialize_build_snapshot(
            label="Original Build",
            xml_text=orig_xml,
            ev=ev_orig,
            sim_dict=sim_orig,
            score_overall=score_orig,
            parsed=orig_parsed,
            insp_lists=orig_lists,
            supports=orig_supports,
        )

        opt_xml = orig_xml
        opt_build_json = ""
        working_xml = orig_xml
        best_score = score_orig
        best_ev = ev_orig

        if eff_mode == "keep_gear":
            # 1. Fast Support Gem Swap Optimization via ENGINE_EVAL_SKILLS_FAST (~5ms/eval!)
            if optimize_supports and g_idx >= 0 and orig_sup_els:
                _emit(f"Screening support gems on your exact gear ({len(orig_sup_els)} slots)...")
                allow_lin = is_lineage_allowed_for_tier(tier.name, ev_orig.character_level or 90)
                is_ci = _infer_defense_profile(ev_orig, orig_parsed["keystones"]).startswith("ci_")
                cand_sups = [
                    s for s in gd.get_compatible_supports(
                        main_gem,
                        max_level=ev_orig.character_level or 90,
                        limit=28,
                        allow_lineage=allow_lin,
                    )
                    if s.name.lower() != "hourglass"
                    and not (is_ci and s.name.lower() in ("lifetap", "extraction"))
                ]
                skills_payload = _xml_skills_to_payload(orig_parsed["skill_groups"])
                main_grp_gems = skills_payload[g_idx]["gems"] if g_idx < len(skills_payload) else []
                # Map each current support index in `orig_supports` to its index inside `main_grp_gems`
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

                if sup_gem_indices:
                    # Rank current supports by leave-one-out drop so we optimize weakest slots first
                    cur_sup_names = [str(main_grp_gems[idx]["name"]) for idx in sup_gem_indices]
                    base_fast_ev = w.evaluate_skills_fast(skills_payload, main_socket_group=g_idx + 1)
                    if base_fast_ev.ok:
                        fast_best_score = score_evaluation(base_fast_ev, tier, main_gem, est_div, playstyle=eff_ps).overall
                        # Single fast ranking pass: test each candidate in the first support slot to pick top 10 finalists
                        ranked_cands: list[tuple[float, GemInfo]] = []
                        orig_slot0 = dict(main_grp_gems[sup_gem_indices[0]])
                        used_all_low = {n.lower() for n in cur_sup_names}
                        for cand in cand_sups:
                            if cand.name.lower() in used_all_low:
                                continue
                            main_grp_gems[sup_gem_indices[0]] = {
                                **orig_slot0,
                                "name": cand.name,
                                "id": cand.id or None,
                            }
                            ev_c = w.evaluate_skills_fast(skills_payload, main_socket_group=g_idx + 1)
                            if ev_c.ok:
                                sc_c = score_evaluation(ev_c, tier, main_gem, est_div, playstyle=eff_ps).overall
                                ranked_cands.append((sc_c, cand))
                        main_grp_gems[sup_gem_indices[0]] = orig_slot0
                        ranked_cands.sort(key=lambda x: x[0], reverse=True)
                        top_cands = [c for _, c in ranked_cands[:10]]

                        # Greedy swap across all support slots using top 10 finalists
                        changed_slots: dict[int, GemInfo] = {}
                        best_fast_dps = float(base_fast_ev.stats.effective_dps or 0.0)
                        best_fast_ehp = float(base_fast_ev.stats.total_ehp or 0.0)
                        for pos_i, g_pos in enumerate(sup_gem_indices):
                            orig_slot = dict(main_grp_gems[g_pos])
                            best_slot_gem: GemInfo | None = None
                            best_slot_dps = best_fast_dps
                            best_slot_ehp = best_fast_ehp
                            used_other = {cur_sup_names[j].lower() for j in range(len(cur_sup_names)) if j != pos_i}
                            for cand in top_cands:
                                if cand.name.lower() in used_other or cand.name.lower() == cur_sup_names[pos_i].lower():
                                    continue
                                main_grp_gems[g_pos] = {**orig_slot, "name": cand.name, "id": cand.id or None}
                                ev_c = w.evaluate_skills_fast(skills_payload, main_socket_group=g_idx + 1)
                                if ev_c.ok:
                                    sc_c = score_evaluation(ev_c, tier, main_gem, est_div, playstyle=eff_ps).overall
                                    c_dps = float(ev_c.stats.effective_dps or 0.0)
                                    c_ehp = float(ev_c.stats.total_ehp or 0.0)
                                    # Guard against trading meaningful DPS away for tiny non-combat score noise
                                    if sc_c > fast_best_score + 0.15 and (c_dps >= best_fast_dps * 0.98 or c_ehp >= best_fast_ehp * 1.05):
                                        fast_best_score = sc_c
                                        best_slot_gem = cand
                                        best_slot_dps = c_dps
                                        best_slot_ehp = c_ehp
                            if best_slot_gem is not None:
                                main_grp_gems[g_pos] = {**orig_slot, "name": best_slot_gem.name, "id": best_slot_gem.id or None}
                                cur_sup_names[pos_i] = best_slot_gem.name
                                best_fast_dps = best_slot_dps
                                best_fast_ehp = best_slot_ehp
                                changed_slots[pos_i] = best_slot_gem
                            else:
                                main_grp_gems[g_pos] = orig_slot

                        for pos_i, new_gem in changed_slots.items():
                            working_xml = _replace_support_in_xml(working_xml, g_idx, pos_i, new_gem, main_gem.name, gd)

            # 2. Passive Tree Simulated Annealing on exact loaded gear + supports
            opt_xml = working_xml
            if optimize_tree and len(orig_parsed["main_nodes"]) >= 5:
                _emit(f"Running Headless PoB2 passive tree optimization ({tree_iterations} SA steps)...")
                ev_pre_tree = w.evaluate_xml(working_xml)
                if ev_pre_tree.ok:
                    pre_tree_score = score_evaluation(ev_pre_tree, tier, main_gem, est_div, playstyle=eff_ps).overall
                    weapon_type = _infer_weapon_type(insp_orig, main_gem)
                    def_prof = _infer_defense_profile(ev_pre_tree, orig_parsed["keystones"])
                    asc_pts = max(2, min(8, _asc_point_cost(gd, orig_parsed["asc_nodes"]) or 8))
                    max_passives = max(10, len(orig_parsed["main_nodes"]))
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
                        seed_nodes=list(orig_parsed["main_nodes"]),
                        respec_penalty_per_node=max(0.0, float(respec_penalty)),
                        playstyle=eff_ps,
                        use_node_power=False,
                    )
                    # Repair attributes so no original gear/gems become disabled
                    cand_nodes = list(dict.fromkeys([*tree_sol.main_nodes, *tree_sol.ascendancy_nodes]))
                    rep_attr, rep_ev = repair_attribute_choices(
                        w, gd, cls, asc, main_gem,
                        list(tree_sol.main_nodes), list(tree_sol.ascendancy_nodes),
                        current_choices=tree_sol.attribute_choices,
                        eval_result=tree_sol.evaluation,
                    )
                    final_tree_ev = rep_ev if rep_ev.ok else tree_sol.evaluation
                    final_attrs = rep_attr if rep_ev.ok else tree_sol.attribute_choices
                    tree_score = score_evaluation(final_tree_ev, tier, main_gem, est_div, playstyle=eff_ps).overall
                    if final_tree_ev.ok and tree_score > pre_tree_score + 0.1:
                        exp_ev = w.evaluate_tree_fast(
                            cls.class_id,
                            asc.ascendancy_id,
                            cand_nodes,
                            attribute_choices=final_attrs,
                            include_exports=True,
                            export_name=f"{asc.name} {main_gem.name} (M.E.T.A. Optimized)",
                        )
                        if exp_ev.ok and exp_ev.pob_xml:
                            opt_xml = exp_ev.pob_xml
                            opt_build_json = exp_ev.poe2_build_json or ""
                            best_score = tree_score
        else:
            # Mode B: Full M.E.T.A. Upgrade (Tree + Supports + Spirit + Gear/Uniques)
            w.close()
            _emit(f"Running Full M.E.T.A. Upgrade for {asc.name} — {main_gem.name} ({eff_budget}, {eff_ps})...")
            with tempfile.TemporaryDirectory(prefix="meta_opt_") as tmp_dir:
                tmp_arch_path = Path(tmp_dir) / "focused_opt.json"
                # Seed from any existing elite for this archetype if present
                existing_ap = archive_path_for_budget(eff_budget, cache_dir, one_button=False, playstyle=eff_ps)
                best_entry: ArchiveEntry | None = None
                if existing_ap.exists():
                    ex_arch = MAPElitesArchive(path=existing_ap)
                    best_entry = next(
                        (
                            e for e in ex_arch.archetypes.values()
                            if e.ascendancy_name.lower() == asc.name.lower() and e.main_skill.lower() == main_gem.name.lower()
                        ),
                        None,
                    )

                summary = train_on_simulator(
                    game_data=gd,
                    economy=econ,
                    episodes=max(12, min(400, int(full_episodes))),
                    budget_name=eff_budget,
                    top_n=3,
                    tree_iterations=max(15, min(60, int(tree_iterations))),
                    mode="seeded",
                    class_filter=cls.name,
                    ascendancy_filter=asc.name,
                    skill_filter=main_gem.name,
                    all_skills=True,
                    reset_archive=True,
                    workers=max(1, min(12, int(workers))),
                    enable_uniques=eff_budget != "ssf",
                    enable_weapon_sets=True,
                    enable_crossover=True,
                    one_button=False,
                    playstyle=eff_ps,
                    archive_path=tmp_arch_path,
                    use_discovered_combos=True,
                )
                trained_entry = summary.top_elites[0][1] if summary.top_elites else None
                chosen_entry = trained_entry
                if best_entry is not None and (chosen_entry is None or best_entry.fitness > chosen_entry.fitness):
                    chosen_entry = best_entry

            w = PoBWorker()
            if chosen_entry is not None:
                _emit("Exporting Desktop-parity PoB2 XML for optimized build...")
                opt_xml, opt_build_json = _export_entry_to_xml(w, gd, econ, chosen_entry, eff_budget, False)

        # Final apples-to-apples evaluation of Optimized XML
        _emit("Running final Boss & T15 Map benchmark on optimized build...")
        ev_opt = w.evaluate_xml(opt_xml)
        if not ev_opt.ok:
            opt_xml = orig_xml
            ev_opt = ev_orig
        insp_opt = w.inspect_xml(opt_xml)
        opt_parsed = _parse_xml_tree_and_skills(opt_xml, gd)
        opt_lists = _extract_inspection_lists(insp_opt, gd)
        _, _, _, opt_sup_els = _find_main_skill_group(
            opt_parsed["skill_groups"], opt_parsed["main_group_idx"], main_gem.name, gd
        )
        opt_supports = [str(g.attrib.get("nameSpec", "")).strip() for g in opt_sup_els if g.attrib.get("nameSpec")]
        sim_opt = simulate_build_suite(ev_opt, main_gem=main_gem, boss_runs=10, map_runs=6, playstyle=eff_ps).to_dict()
        score_opt = score_evaluation(ev_opt, tier, main_gem, est_div, playstyle=eff_ps).overall

        opt_snap = _serialize_build_snapshot(
            label="M.E.T.A. Optimized" if eff_mode == "full_upgrade" else "Optimized (Your Gear)",
            xml_text=opt_xml,
            ev=ev_opt,
            sim_dict=sim_opt,
            score_overall=score_opt,
            parsed=opt_parsed,
            insp_lists=opt_lists,
            supports=opt_supports,
            has_build_json=bool(opt_build_json),
        )

        # Diff lists
        orig_nodes_set = set(orig_parsed["main_nodes"]) | set(orig_parsed["asc_nodes"])
        opt_nodes_set = set(opt_parsed["main_nodes"]) | set(opt_parsed["asc_nodes"])
        added_nodes = opt_nodes_set - orig_nodes_set
        removed_nodes = orig_nodes_set - opt_nodes_set

        orig_sup_set = set(orig_supports)
        opt_sup_set = set(opt_supports)
        orig_sp_set = set(orig_lists["spirit_gems"])
        opt_sp_set = set(opt_lists["spirit_gems"])
        orig_u_set = set(orig_lists["uniques"])
        opt_u_set = set(opt_lists["uniques"])
        orig_ks_set = set(orig_parsed["keystones"])
        opt_ks_set = set(opt_parsed["keystones"])
        orig_not_set = set(orig_parsed["notables"])
        opt_not_set = set(opt_parsed["notables"])

        deltas = _compute_deltas(orig_snap, opt_snap)
        improved = bool(
            (opt_xml != orig_xml)
            and (
                deltas["score"]["diff"] > 0.05
                or deltas["dps"]["pct"] > 0.5
                or deltas["ehp"]["pct"] > 0.5
            )
        )

        return {
            "ok": True,
            "mode": eff_mode,
            "playstyle": eff_ps,
            "budget": eff_budget,
            "improved": improved,
            "elapsed_seconds": round(time.perf_counter() - t0, 1),
            "original": orig_snap,
            "optimized": opt_snap,
            "deltas": deltas,
            "changes": {
                "supports_added": sorted(opt_sup_set - orig_sup_set),
                "supports_removed": sorted(orig_sup_set - opt_sup_set),
                "spirit_added": sorted(opt_sp_set - orig_sp_set),
                "spirit_removed": sorted(orig_sp_set - opt_sp_set),
                "uniques_added": sorted(opt_u_set - orig_u_set),
                "uniques_removed": sorted(orig_u_set - opt_u_set),
                "keystones_added": sorted(opt_ks_set - orig_ks_set),
                "keystones_removed": sorted(orig_ks_set - opt_ks_set),
                "notables_added": sorted(opt_not_set - orig_not_set),
                "notables_removed": sorted(orig_not_set - opt_not_set),
                "nodes_added_count": len(added_nodes),
                "nodes_removed_count": len(removed_nodes),
                "respec_points": len(removed_nodes),
            },
        }
    finally:
        w.close()
