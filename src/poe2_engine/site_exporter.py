"""Static Data & Passive Tree Topology Exporter for the PoE2 Build Engine Showcase Site."""

from __future__ import annotations

import base64
import concurrent.futures
import copy
import hashlib
import json
import math
import os
import re
import time
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Any, Callable

import networkx as nx

from poe2_engine.archive_store import atomic_write_json, load_derived_cache
from poe2_engine.config import (
    BUDGET_TIERS,
    CACHE_DIR,
    HONEST_BOSS_CONFIG,
    LEVELING_CHECKPOINTS,
    POB_SRC,
    PROJECT_ROOT,
)
from poe2_engine.data_extractor import (
    AscendancyInfo,
    ClassInfo,
    GameData,
    GemInfo,
    RENAMED_GEMS_1_0,
    is_unmodeled_dead_support,
    items_grant_runic_ward,
    load_game_data,
    requires_mana_fuel_spending,
    requires_runic_ward_pool,
    support_family_keys,
)
from poe2_engine.economy import EconomySnapshot, is_lineage_allowed_for_tier, load_economy_snapshot
from poe2_engine.gear import GearPlan, cap_charms_to_belt, prune_dead_gear_slots, synthesize_gear_plan
from poe2_engine.herald_chains import HERALD, probe_boss_mark, probe_herald
from poe2_engine.mark_search import restore_sockets, select_mark_herald
from poe2_engine.verifier import ACTIVATION_BUFF_MARKS
from poe2_engine.lifecycle_curve import (
    UNIFIED_LIFECYCLE_CHECKPOINTS,
    annotate_early_trade_unique_swaps,
    build_combat_sim_bundle,
    build_skill_geometry_preview,
    compute_milestone_respecs,
    evaluate_lifecycle_stages_in_pob,
    evaluate_playstyle_variants,
    is_hardcore_viable_stats,
    normalize_catalog_power_curves,
    recheck_site_conditions,
)
from poe2_engine.leveling import _bfs_connected_prefix, _candidate_leveling_skills
from poe2_engine.optimizer import (
    SPIRIT_SUPPORT_MAP,
    _ALL_SECONDARY_ELE_AILMENT_ENABLERS,
    _NO_ELE_AILMENT_SUPPORTS,
    _SECONDARY_FREEZE_ENABLERS,
    _SECONDARY_IGNITE_ENABLERS,
    _SECONDARY_SHOCK_ENABLERS,
    _build_spec_dict,
    _compute_main_skill_count,
    _pick_utility_skill_groups,
    _solve_exact_minion_count,
    default_captured_minion,
    infer_earned_config,
    leaves_spirit_to_an_army,
    prune_unwitnessed_utility_groups,
    strip_rakiata_conflicting_utilities,
)
from poe2_engine.skill_geometry import get_skill_geometry_index
from poe2_engine.skill_profiles import get_skill_profile
from poe2_engine.pob_runtime import PoBWorker, _get_process_worker
from poe2_engine.pob_xml import encode_pob_code
from poe2_engine.scoring import PLAYSTYLE_INFO, normalize_playstyle
from poe2_engine.site_mechanics import apply_variant_mechanics
from poe2_engine.synergy import extract_ascendancy_granted_skills, get_synergy_graph, is_one_button_skill
from poe2_engine.trainer import (
    ArchiveEntry,
    MAPElitesArchive,
    _alloc_notable_names,
    _apply_saved_uniques,
    _get_worker_game_data,
    _infer_weapon_type_for_unique,
    _resolve_tier_with_level,
    archive_path_for_budget,
    fit_off_attribute_gem_levels,
    resolve_main_gem_index,
    resolve_totem_limit,
    saved_priced_spec,
    score_entry_for_playstyle,
    set_main_skill_count,
    solve_companion_minion_army_count,
    sync_main_skill_stat_set,
)
from poe2_engine.tree_optimizer import (
    classify_weapon_set2_candidates,
    is_trunk_protected_node,
    max_weapon_set_points_for_level,
    repair_attribute_choices,
    sanitize_ci_es_bypass_nodes,
)
from poe2_engine.trade_links import build_item_trade_spec, fetch_poe2_trade_leagues
from poe2_engine.uniques import (
    filter_unique_mod_line,
    rebalance_spec_for_uniques,
    repair_rare_item_attributes,
    resolve_selected_version,
)


CLASS_COLORS: dict[str, str] = {
    "Ranger": "#3ddc97",
    "Huntress": "#2dd4bf",
    "Monk": "#38bdf8",
    "Shadow": "#22d3ee",
    "Sorceress": "#818cf8",
    "Witch": "#c084fc",
    "Warrior": "#f97316",
    "Duelist": "#ef4444",
    "Mercenary": "#facc15",
    "Druid": "#a3e635",
}

SITE_EXPORT_TIERS: tuple[str, ...] = ("league_start", "mid_game", "endgame", "ssf")
PAGE_SEED = 1225  # fights of the published pages, not used in training
BUDGET_PAGES = 100  # best builds of each smaller budget that get a page of their own

TIER_META: dict[str, dict[str, Any]] = {
    "league_start": {"label": "League Start", "short": "First maps", "order": 1, "mode": "trade"},
    "mid_game": {"label": "Mid-Game", "short": "Atlas progression", "order": 2, "mode": "trade"},
    "endgame": {"label": "Endgame", "short": "Pinnacle bosses", "order": 3, "mode": "trade"},
    "ssf": {"label": "SSF", "short": "No trade or uniques", "order": 4, "mode": "ssf"},
}


def _write_text_resilient(path: Path, content: str, retries: int = 5) -> None:
    """Write text resiliently on Windows / Google Drive mounts (unlinks on Errno 22 truncate locks)."""
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            if attempt > 0 and path.exists():
                try:
                    path.unlink()
                except OSError:
                    pass
            path.write_text(content, encoding="utf-8")
            return
        except OSError as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(0.08 * (attempt + 1))
    if last_err is not None:
        raise last_err


def _safe_read_json(path: Path, retries: int = 3) -> dict[str, Any]:
    """Read a JSON file resiliently even if an external training run is writing to it."""
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(0.06)
    raise RuntimeError(f"Failed to read JSON {path}: {last_err}")


def _load_archive_resilient(path: Path) -> MAPElitesArchive:
    """Load an archive for export. A damaged archive stops the export instead of exporting nothing."""
    arch = MAPElitesArchive(path=path)
    arch.require_loaded()
    return arch


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")


def _gem_color(gem: GemInfo) -> str:
    tags = set(gem.tags)
    if "lineage" in tags or (gem.is_support and gem.tier == 0):
        return "lineage"
    if gem.spirit_cost > 0 or gem.is_spirit:
        return "spirit"
    attrs = [("str", gem.req_str), ("dex", gem.req_dex), ("int", gem.req_int)]
    attrs.sort(key=lambda x: x[1], reverse=True)
    if attrs[0][1] <= 0:
        if "strength" in tags:
            return "str"
        if "dexterity" in tags:
            return "dex"
        if "intelligence" in tags:
            return "int"
        return "white"
    return attrs[0][0]


def _clean_unique_stats(raw: str) -> tuple[str, list[str], list[str]]:
    """Parse PoB2 unique item raw text into (base_type, implicits, explicits) for active/current version & variant."""
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return "", [], []

    sel_ver, _ = resolve_selected_version(lines)
    variant_count = 0
    current_idx = 0
    selected_vars: set[str] = set()
    for ln in lines:
        if ln.startswith("Variant:"):
            variant_count += 1
            if "current" in ln.lower():
                current_idx = variant_count
        elif ln.startswith(("Selected Variant:", "Selected Alt Variant")):
            m_sv = re.search(r":\s*(\d+)", ln)
            if m_sv:
                selected_vars.add(m_sv.group(1))

    allowed_vars: set[str] = set(selected_vars)
    if not allowed_vars and variant_count > 0:
        allowed_vars.add(str(current_idx if current_idx > 0 else variant_count))

    skip_prefixes = (
        "Rarity:",
        "Variant:",
        "Version:",
        "Base Variant:",
        "League:",
        "Source:",
        "Has Alt",
        "Selected ",
        "Sockets:",
        "Radius:",
        "Limited to:",
    )

    # First non-Rarity line is the item name; next non-metadata line is the base item type
    seen_name = False
    base_name = ""
    implicit_count = 0
    implicits: list[str] = []
    explicits: list[str] = []
    seen_implicits_hdr = False
    raw_implicits_seen = 0

    for ln in lines:
        if ln.startswith(skip_prefixes):
            continue
        if not seen_name:
            seen_name = True
            continue
        if ln.startswith("Implicits:"):
            seen_implicits_hdr = True
            try:
                implicit_count = int(ln.split(":", 1)[1].strip())
            except ValueError:
                implicit_count = 0
            continue
        if not base_name:
            base_name = ln
            continue

        is_implicit_slot = seen_implicits_hdr and raw_implicits_seen < implicit_count
        if is_implicit_slot:
            raw_implicits_seen += 1

        cleaned = filter_unique_mod_line(
            ln,
            selected_version=sel_ver,
            allowed_variants=allowed_vars or None,
            strip_inline_tags=True,
        )
        if not cleaned:
            continue
        if is_implicit_slot:
            implicits.append(cleaned)
        else:
            explicits.append(cleaned)

    return base_name, implicits, explicits


def _parse_item_summary(raw_item: str, fallback_slot: str) -> dict[str, Any]:
    """Extract clean item name, base, rarity, and mods from a PoB2 raw item text block (respecting Selected Version & Variant)."""
    lines = [ln.strip() for ln in raw_item.splitlines() if ln.strip()]
    rarity = "RARE"
    sel_ver, _ = resolve_selected_version(lines)
    selected_vars: set[str] = set()
    for ln in lines:
        if ln.startswith(("Selected Variant:", "Selected Alt Variant")):
            m_sv = re.search(r":\s*(\d+)", ln)
            if m_sv:
                selected_vars.add(m_sv.group(1))
    body: list[str] = []
    for ln in lines:
        if ln.startswith("Rarity:"):
            rarity = ln.split(":", 1)[1].strip().upper()
            continue
        if ln.startswith(("Item Level:", "Quality:", "Sockets:", "Catalyst:", "CatalystQuality:", "Implicits:", "Variant:", "Version:", "Base Variant:", "Selected ", "Has Alt", "Source:", "League:", "Radius:", "Limited to:", "Charm Slots:", "LevelReq:")):
            continue
        cleaned = filter_unique_mod_line(
            ln,
            selected_version=sel_ver,
            allowed_variants=selected_vars or None,
            strip_inline_tags=True,
        )
        if cleaned:
            body.append(cleaned)
    if rarity == "NORMAL":
        base = body[0] if len(body) >= 1 else fallback_slot
        name = base
        mods = [m for m in body[1:] if m]
    else:
        name = body[0] if len(body) >= 1 else fallback_slot
        base = body[1] if len(body) >= 2 else ""
        mods = [m for m in body[2:] if m]
    return {
        "slot": fallback_slot,
        "name": name,
        "base": base,
        "rarity": rarity,
        "mods": mods[:12],
    }


def _attach_trade_links(
    items: list[dict[str, Any]],
    *,
    gd: GameData,
    max_level: int | None,
    stage_tier: str,
    drop_swaps: bool = False,
) -> list[dict[str, Any]]:
    """Return a copy of gear slot dicts enriched with PoE2 Trade2 B64Gzip search slugs."""
    def _item_identity_key(d: dict[str, Any] | None) -> tuple[Any, ...] | None:
        if not isinstance(d, dict):
            return None
        return (
            str(d.get("name") or "").strip(),
            str(d.get("base") or "").strip(),
            str(d.get("rarity") or "").strip().upper(),
            tuple(str(m).strip() for m in (d.get("mods") or ()) if str(m).strip()),
        )

    primary_by_slot: dict[str, tuple[Any, ...] | None] = {}
    for raw_it in items:
        sl_p = str(raw_it.get("slot") or "")
        if sl_p in ("Weapon 1", "Weapon 2"):
            primary_by_slot[sl_p] = _item_identity_key(raw_it)

    out: list[dict[str, Any]] = []
    for raw_it in items:
        slot = str(raw_it.get("slot") or "")
        if slot in ("Weapon 1 Swap", "Weapon 2 Swap"):
            if drop_swaps:
                continue
            # PoB2 mirrors Weapon 1/2 into Weapon 1/2 Swap so Set-2 passive evals don't go Unarmed;
            # in PoE2 players simply lock their single weapon/offhand across both sets (never show duplicate gear cards!).
            base_sl = "Weapon 1" if slot == "Weapon 1 Swap" else "Weapon 2"
            if primary_by_slot.get(base_sl) is not None and _item_identity_key(raw_it) == primary_by_slot[base_sl]:
                continue
        it = dict(raw_it)
        spec = build_item_trade_spec(it, gd=gd, max_level=max_level, stage_tier=stage_tier)
        if spec:
            it["tradeSlug"] = spec["slug"]
            it["tradeSummary"] = spec["summary"]
        out.append(it)
    return out


def _compute_new_in_1_0(gd: GameData) -> dict[str, list[str]]:
    """Compute exact 1.0 new classes, ascendancies, gems, bases, and uniques against baseline_0_5.json."""
    empty = {"classes": [], "ascendancies": [], "gems": [], "bases": [], "uniques": []}
    if str(gd.tree_version) == "0_5":
        return empty
    b_path = Path(__file__).resolve().parent / "baseline_0_5.json"
    if not b_path.exists():
        return empty
    try:
        b05 = json.loads(b_path.read_text(encoding="utf-8"))
    except Exception:
        return empty

    cls_05 = set(b05.get("classes") or [])
    asc_05 = set(b05.get("ascendancies") or [])
    gems_05 = set(b05.get("gems") or []) | set(RENAMED_GEMS_1_0.values())
    bases_05 = set(b05.get("bases") or [])
    uniques_05 = set(b05.get("uniques") or [])

    new_classes = sorted({c.name for c in gd.classes.values() if c.name not in cls_05})
    new_ascs = sorted({a.name for c in gd.classes.values() for a in c.ascendancies if a.name not in asc_05})
    new_gems = sorted(
        {
            g.name
            for g in gd.active_gems
            if not g.is_support and not g.is_spirit and g.tier > 0 and g.name not in gems_05
        }
    )
    new_bases: set[str] = set()
    for btype, blist in gd.bases_by_type.items():
        if btype in ("Claw", "Flail", "One Hand Axe", "Two Hand Axe", "TrapTool", "Fishing Rod"):
            continue
        for b in blist:
            nm = str(b.get("name", "")).strip()
            if not nm:
                continue
            if btype in ("One Hand Sword", "Two Hand Sword", "Dagger") or nm not in bases_05:
                new_bases.add(nm)
    new_uniques = sorted({str(u.get("name", "")).strip() for u in gd.uniques if str(u.get("name", "")).strip() and str(u.get("name", "")).strip() not in uniques_05})
    return {
        "classes": new_classes,
        "ascendancies": new_ascs,
        "gems": new_gems,
        "bases": sorted(new_bases),
        "uniques": new_uniques,
    }


def build_tree_topology(
    cache_dir: Path = CACHE_DIR,
    raw_tree_path: Path | None = None,
) -> dict[str, Any]:
    """Extract compact PoE2 passive tree geometry (x, y, edges, orbital arcs, clusters, stats)."""
    cache_tree = _safe_read_json(cache_dir / "tree.json")
    tree_ver = str(cache_tree.get("treeVersion", "0_5"))
    raw_tree: dict[str, Any] | None = None
    if raw_tree_path is not None and raw_tree_path.exists():
        raw_tree = _safe_read_json(raw_tree_path)
    else:
        cand = POB_SRC / "TreeData" / tree_ver / "tree.json"
        if cand.exists():
            raw_tree = _safe_read_json(cand)

    cache_nodes = cache_tree["nodes"]
    groups = raw_tree["groups"] if raw_tree and "groups" in raw_tree else None
    if raw_tree and "constants" in raw_tree:
        orbit_radii = [float(r) for r in raw_tree["constants"]["orbitRadii"]]
        angles_by_orbit = raw_tree["constants"]["orbitAnglesByOrbit"]
    else:
        orbit_radii = [float(r) for r in (cache_tree.get("orbitRadii") or [0, 82, 162, 335, 493, 662, 846, 251, 1080, 1322])]
        angles_by_orbit = []
    raw_nodes = raw_tree["nodes"] if raw_tree and "nodes" in raw_tree else cache_nodes

    # Map ascendancy internalId & background coords from raw_tree["classes"] or self-contained cache_tree["classes"]
    asc_meta_by_name: dict[str, dict[str, Any]] = {}
    if raw_tree:
        for rc in raw_tree.get("classes", []):
            for ra in rc.get("ascendancies", []):
                aname = str(ra.get("name", ""))
                bg = ra.get("background") or {}
                asc_meta_by_name[aname] = {
                    "internalId": str(ra.get("internalId") or ""),
                    "bgX": round(float(bg.get("x", 0.0)), 1) if bg else None,
                    "bgY": round(float(bg.get("y", 0.0)), 1) if bg else None,
                }
    for cc in cache_tree.get("classes", []):
        for ca in cc.get("ascendancies", []):
            aname = str(ca.get("name", ""))
            if aname and aname not in asc_meta_by_name:
                asc_meta_by_name[aname] = {
                    "internalId": str(ca.get("internalId") or ""),
                    "bgX": round(float(ca["bgX"]), 1) if ca.get("bgX") is not None else None,
                    "bgY": round(float(ca["bgY"]), 1) if ca.get("bgY") is not None else None,
                }

    nodes_out: dict[str, dict[str, Any]] = {}
    asc_pts: dict[str, list[tuple[float, float, int]]] = {}
    all_xs: list[float] = []
    all_ys: list[float] = []
    main_xs: list[float] = []
    main_ys: list[float] = []
    notables_by_name: dict[str, int] = {}

    for nid_str, cnode in cache_nodes.items():
        if cnode.get("type") == "OnlyImage":
            continue
        rnode = raw_nodes.get(nid_str) if raw_tree else cnode
        if not rnode:
            continue
        if cnode.get("x") is not None and cnode.get("y") is not None and not raw_tree:
            x = round(float(cnode["x"]), 1)
            y = round(float(cnode["y"]), 1)
        elif groups is not None:
            gidx = rnode.get("group")
            if gidx is None or gidx < 1 or gidx > len(groups) or groups[gidx - 1] is None:
                continue
            g = groups[gidx - 1]
            orb = int(rnode.get("orbit", 0) or 0)
            oidx = int(rnode.get("orbitIndex", 0) or 0)
            r = orbit_radii[orb] if orb < len(orbit_radii) else 0.0
            angs = angles_by_orbit[orb] if orb < len(angles_by_orbit) else [0.0]
            ang = float(angs[oidx]) if oidx < len(angs) else 0.0
            x = round(float(g["x"]) + math.sin(ang) * r, 1)
            y = round(float(g["y"]) - math.cos(ang) * r, 1)
        else:
            continue

        if cnode.get("isKeystone"):
            t_code = "k"
        elif cnode.get("isNotable"):
            t_code = "n"
        elif cnode.get("isJewelSocket") or cnode.get("containJewelSocket"):
            t_code = "j"
        elif cnode.get("isClassStart"):
            t_code = "c"
        elif cnode.get("isAscendancyStart"):
            t_code = "a"
        else:
            t_code = "s"

        asc_name = cnode.get("ascendancyName")
        entry: dict[str, Any] = {
            "x": x,
            "y": y,
            "t": t_code,
            "n": str(cnode.get("name") or ""),
            "sid": str(rnode.get("stringId") or cnode.get("stringId") or ""),
        }
        if cnode.get("isMultipleChoice"):
            entry["mc"] = 1
        if asc_name:
            entry["a"] = asc_name
            if cnode.get("isMultipleChoiceOption") or cnode.get("isFreeAllocate") or cnode.get("isAscendancyStart"):
                entry["free"] = 1
            asc_pts.setdefault(asc_name, []).append((x, y, int(nid_str)))
        elif cnode.get("isQuestReward") or rnode.get("isQuestReward") or (
            cnode.get("isFreeAllocate") and not (cnode.get("linked") or ())
        ):
            entry["free"] = 1
            entry["quest"] = 1
        else:
            main_xs.append(x)
            main_ys.append(y)
            if t_code in ("n", "k") and entry["n"]:
                notables_by_name.setdefault(entry["n"].lower(), int(nid_str))
        all_xs.append(x)
        all_ys.append(y)

        stats = [str(s) for s in (cnode.get("stats") or []) if s]
        if stats:
            entry["s"] = stats
        if rnode.get("classesStart"):
            entry["cs"] = list(rnode["classesStart"])
        ao_raw = cnode.get("options")
        if cnode.get("isAttribute") and isinstance(ao_raw, list) and ao_raw:
            entry["ao"] = [
                {
                    "i": int(opt.get("index", idx + 1)),
                    "n": str(opt.get("name") or ""),
                    "s": [str(st) for st in (opt.get("sd") or []) if st],
                }
                for idx, opt in enumerate(ao_raw)
                if isinstance(opt, dict)
            ]
        vo_raw = cnode.get("variantOptions")
        if isinstance(vo_raw, list) and vo_raw:
            entry["vo"] = [
                {
                    "i": int(v.get("index", idx + 1)),
                    "e": int(v.get("effectId") or v.get("index") or (idx + 1)),
                    "n": str(v.get("name") or ""),
                    "s": [str(st) for st in (v.get("stats") or []) if st],
                }
                for idx, v in enumerate(vo_raw)
                if isinstance(v, dict)
            ]
        sw = cnode.get("switchOptions")
        if sw:
            entry["sw"] = {
                k: {
                    "n": str(v.get("name") or ""),
                    "s": [str(st) for st in (v.get("stats") or []) if st],
                    "isNotable": bool(v.get("isNotable", False)),
                }
                for k, v in sw.items()
            }
        uc = cnode.get("unlockConstraint") or (rnode.get("unlockConstraint") if isinstance(rnode, dict) else None)
        if isinstance(uc, dict) and uc.get("nodes"):
            entry["uc"] = [int(x) for x in uc["nodes"]]
            uc_asc = str(uc.get("ascendancy") or "").strip()
            if uc_asc:
                entry["uca"] = uc_asc
        vr = cnode.get("variantRequirement") or (rnode.get("variantRequirement") if isinstance(rnode, dict) else None)
        if isinstance(vr, dict) and vr.get("nodeId"):
            entry["vr"] = [int(vr["nodeId"]), int(vr.get("effectId") or 0)]
        nodes_out[nid_str] = entry

    # Deduplicated edges matching PoB2 PassiveTree.lua (skip OnlyImage & cross-ascendancy edges)
    edges_out: list[list[int]] = []
    seen_edges: set[tuple[int, int]] = set()
    for nid_str in nodes_out:
        nid = int(nid_str)
        rnode = raw_nodes.get(nid_str) or {}
        a1 = rnode.get("ascendancyName")
        for conn in rnode.get("connections", []) or []:
            oid = int(conn["id"])
            oid_str = str(oid)
            if oid == nid or oid_str not in nodes_out:
                continue
            other = raw_nodes.get(oid_str) or {}
            if a1 != other.get("ascendancyName"):
                continue
            ek = (min(nid, oid), max(nid, oid))
            if ek in seen_edges:
                continue
            seen_edges.add(ek)
            orb = int(conn.get("orbit", 0) or 0)
            if orb != 0:
                # Preserve exact node1 -> node2 direction because orbit sign defines perpendicular arc center
                edges_out.append([nid, oid, orb])
            else:
                edges_out.append([nid, oid])

    classes_out: list[dict[str, Any]] = []
    asc_clusters: dict[str, dict[str, Any]] = {}
    for c in cache_tree.get("classes", []):
        cname = str(c["name"])
        ascs_list: list[dict[str, Any]] = []
        for a in c.get("ascendancies", []):
            aname = str(a["name"])
            meta = asc_meta_by_name.get(aname, {})
            cluster_src = str(a.get("replace") or aname)
            pts = asc_pts.get(cluster_src, [])
            if pts:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                cx = round((min(xs) + max(xs)) / 2.0, 1)
                cy = round((min(ys) + max(ys)) / 2.0, 1)
                bounds = [round(min(xs), 1), round(max(xs), 1), round(min(ys), 1), round(max(ys), 1)]
                node_ids = [p[2] for p in pts]
            else:
                cx, cy, bounds, node_ids = 0.0, 0.0, [0, 0, 0, 0], []
            asc_clusters[aname] = {
                "className": cname,
                "startNodeId": a.get("startNodeId"),
                "internalId": meta.get("internalId", ""),
                "replace": a.get("replace"),
                "center": [cx, cy],
                "bounds": bounds,
                "nodeIds": node_ids,
            }
            ascs_list.append({
                "id": int(a["id"]),
                "name": aname,
                "internalId": meta.get("internalId", ""),
                "startNodeId": a.get("startNodeId"),
                "replace": a.get("replace"),
            })
        classes_out.append({
            "id": int(c["id"]),
            "name": cname,
            "color": CLASS_COLORS.get(cname, "#e5b962"),
            "startNodeId": int(c["startNodeId"]),
            "baseStr": int(c.get("baseStr", 0)),
            "baseDex": int(c.get("baseDex", 0)),
            "baseInt": int(c.get("baseInt", 0)),
            "ascendancies": ascs_list,
        })

    return {
        "treeVersion": tree_ver,
        "orbitRadii": orbit_radii,
        "bounds": [min(all_xs), max(all_xs), min(all_ys), max(all_ys)] if all_xs else [-15000, 15000, -15000, 15000],
        "mainBounds": [min(main_xs), max(main_xs), min(main_ys), max(main_ys)] if main_xs else [-13000, 13000, -13000, 13000],
        "classes": classes_out,
        "ascendancyClusters": asc_clusters,
        "nodes": nodes_out,
        "edges": edges_out,
        "notablesByName": notables_by_name,
    }


def _reconstruct_spec_and_gear(
    gd: GameData,
    econ: EconomySnapshot,
    entry: ArchiveEntry,
    budget_name: str,
    is_1b: bool,
    eval_stats: Any = None,
    include_exports: bool = True,
    max_spirit: int | None = None,
    preserve_saved_split: bool = False,
) -> tuple[dict[str, Any], GearPlan, list[dict[str, Any]], list[dict[str, Any]]]:
    """Reconstruct exact PoB2 spec, GearPlan, resolved skill groups, and item summaries."""
    tier_cfg = _resolve_tier_with_level(
        BUDGET_TIERS.get(budget_name, BUDGET_TIERS["endgame"]),
        entry.character_level or None,
    )
    cls = gd.find_class(entry.class_id)
    asc = gd.find_ascendancy(cls, entry.ascendancy_name)
    gem = gd.find_gem(entry.main_skill)
    sup_gems = [gd.gems_by_name[n] for n in entry.supports if n in gd.gems_by_name]
    sp_gems = [gd.gems_by_name[n] for n in entry.spirit_gems if n in gd.gems_by_name]

    single_set = (is_1b or entry.one_button) and not preserve_saved_split
    ws_clean_m, ws_clean_w1, ws_clean_w2 = sanitize_ci_es_bypass_nodes(
        gd,
        cls.start_node_id,
        asc.name,
        entry.ascendancy_nodes,
        entry.main_nodes,
        [] if single_set else entry.weapon_set1_nodes,
        [] if single_set else entry.weapon_set2_nodes,
    )
    # Strip Wildsurge Incantation leaf keystone on sustained duration storms (75% less duration collapses multi-storm overlap)
    if "storm" in gem.tags and "duration" in gem.tags:
        alloc_union = set(ws_clean_m) | set(ws_clean_w1) | set(ws_clean_w2)
        ws_ks_drop: set[int] = set()
        for nid_ws in list(alloc_union):
            nd_ws = gd.nodes.get(int(nid_ws)) or {}
            if nd_ws.get("isKeystone") and str(nd_ws.get("name", "")).strip().lower() == "wildsurge incantation":
                nbrs_alloc = [nb for nb in gd.main_graph.neighbors(int(nid_ws)) if nb in alloc_union]
                if len(nbrs_alloc) <= 1:
                    ws_ks_drop.add(int(nid_ws))
        if ws_ks_drop:
            ws_clean_m = [n for n in ws_clean_m if int(n) not in ws_ks_drop]
            ws_clean_w1 = [n for n in ws_clean_w1 if int(n) not in ws_ks_drop]
            ws_clean_w2 = [n for n in ws_clean_w2 if int(n) not in ws_ks_drop]
    ws_map = {str(n): 1 for n in ws_clean_w1}
    ws_map.update({str(n): 2 for n in ws_clean_w2})
    all_nodes = list(dict.fromkeys([*ws_clean_m, *ws_clean_w1, *ws_clean_w2, *entry.ascendancy_nodes]))
    alloc_notables = _alloc_notable_names(gd, all_nodes)

    stat_axis = str(getattr(entry, "stat_axis", "") or "").strip().lower()
    wtype_override: str | None = None
    for u in entry.equipped_uniques:
        if str(u.get("slot", "")) == "Weapon 1" and u.get("name"):
            umeta = gd.uniques_by_name.get(str(u["name"]))
            if umeta:
                _cand_wt = _infer_weapon_type_for_unique(umeta)
                if _cand_wt and not (
                    _cand_wt == "One Hand Mace"
                    and "minion" in set(gem.tags)
                    and (getattr(entry, "weapon_family", "") == "Sceptre" or not getattr(entry, "weapon_family", ""))
                ):
                    wtype_override = _cand_wt
                    break

    base_gear = synthesize_gear_plan(
        gd,
        gem,
        tier_name=getattr(entry, "rare_tier", "") or tier_cfg.rare_tier,
        char_level=tier_cfg.character_level,
        economy=econ,
        max_divines=tier_cfg.max_divines,
        ascendancy_name=asc.name,
        defense_profile_override=entry.defense_profile or None,
        offense_profile_override=entry.offense_profile or None,
        excluded_notables=alloc_notables,
        empty_offhand=bool(getattr(entry, "empty_offhand", False)),
        giants_blood_shield=bool(getattr(entry, "giants_blood_shield", False)),
        dual_wield=bool(getattr(entry, "dual_wield", False)),
        weapon_type_override=wtype_override or getattr(entry, 'weapon_family', '') or None,
        explore_offhand=getattr(entry, "synthesis_offhand", "") or None,
        stat_axis=stat_axis,
    )
    gear = _apply_saved_uniques(
        gd,
        base_gear,
        entry.equipped_uniques,
        main_skill=gem.name,
        tier_name=tier_cfg.name,
    )
    # Apply saved live-optimized rare affixes & Endgame spatial radius jewel (0.00% export parity!)
    c_jewel = str(getattr(entry, "custom_jewel_raw", "") or "")
    if c_jewel:
        gear.jewel_raw = c_jewel
    c_rares = getattr(entry, "custom_rare_items", None) or {}
    if isinstance(c_rares, dict) and c_rares:
        for it in gear.items:
            sl = str(it.get("slot", ""))
            if sl in c_rares and c_rares[sl]:
                it["raw"] = str(c_rares[sl])
    s_jewel = str(getattr(entry, "spatial_jewel_raw", "") or "")
    if s_jewel and not gear.unique_jewel_raw:
        gear.unique_jewel_raw = s_jewel
    gear.items = cap_charms_to_belt(gear.items)
    _has_bm_state = bool(eval_stats and getattr(eval_stats, "blood_magic", False)) or (
        eval_stats is None
        and any(
            str((gd.nodes.get(int(n)) or {}).get("name", "")).strip().lower() == "blood magic"
            for n in all_nodes
        )
    )
    if not _has_bm_state and eval_stats is None:
        import re as _re_bm

        for it in gear.items:
            raw_it = str(it.get("raw", ""))
            if "blood magic" not in raw_it.lower():
                continue
            it_lines = raw_it.splitlines()
            sel_ver_bm, _ = resolve_selected_version(it_lines)
            sel_vars: set[str] = set()
            for ln in it_lines:
                mv = _re_bm.match(r"Selected(?: Alt(?: Two| Three)?)? Variant:\s*(\d+)", ln.strip())
                if mv:
                    sel_vars.add(mv.group(1))
            for ln in it_lines:
                cleaned_bm = filter_unique_mod_line(
                    ln,
                    selected_version=sel_ver_bm,
                    allowed_variants=sel_vars or None,
                    strip_inline_tags=True,
                )
                if cleaned_bm and cleaned_bm.lower() == "blood magic":
                    _has_bm_state = True
                    break
            if _has_bm_state:
                break
    gear.items = prune_dead_gear_slots(
        gear.items,
        allocated_node_ids=all_nodes,
        blood_magic=_has_bm_state,
        chaos_immune=bool(eval_stats and getattr(eval_stats, "chaos_immune", False)),
        defense_profile=gear.defense_profile,
    )
    from poe2_engine.data_extractor import has_pyromantic_pact
    from poe2_engine.optimizer import _meta_totem_payload_gem, _pick_spirit_gems, _spirit_buff_compatible

    has_infernal_flame = has_pyromantic_pact(gd, all_nodes) or bool(
        eval_stats and getattr(eval_stats, "has_infernal_flame", False)
    )
    is_totem_gem = "totem" in gem.tags
    has_ward_gear = items_grant_runic_ward(gear.items, game_data=gd, allocated_nodes=all_nodes)
    # Replace any unpayable 0-Runic-Ward support (e.g. Scouring Flame), 1.00x dead support (Burgeon I/II), or dead Zenith on Totems
    def _is_illegal_sup(s_obj: GemInfo) -> bool:
        if is_unmodeled_dead_support(s_obj) or (not has_ward_gear and requires_runic_ward_pool(s_obj)):
            return True
        if is_totem_gem and s_obj.name.strip().lower() in ("zenith i", "zenith ii"):
            return True
        return False

    if any(_is_illegal_sup(s) for s in sup_gems):
        kept_sups: list[GemInfo] = [s for s in sup_gems if not _is_illegal_sup(s)]
        need_sups = len(sup_gems) - len(kept_sups)
        used_fams: set[str] = set()
        for ks in kept_sups:
            used_fams.update(support_family_keys(ks))
        has_lin_kept = any(ks.is_lineage for ks in kept_sups)
        sup_target_gem = (_meta_totem_payload_gem(gd, gem) or gem) if is_totem_gem else gem
        cand_repl = gd.get_compatible_supports(
            sup_target_gem,
            max_level=tier_cfg.character_level,
            limit=35,
            offense_profile=gear.offense_profile,
            allow_lineage=(not tier_cfg.is_ssf) and not has_lin_kept,
            allow_runic_ward=has_ward_gear,
        )
        for cs in cand_repl:
            if need_sups <= 0:
                break
            if _is_illegal_sup(cs):
                continue
            if cs.is_lineage and has_lin_kept:
                continue
            cfams = support_family_keys(cs)
            if cfams & used_fams:
                continue
            kept_sups.append(cs)
            used_fams.update(cfams)
            if cs.is_lineage:
                has_lin_kept = True
            need_sups -= 1
        sup_gems = kept_sups
    from poe2_engine.data_extractor import is_unviable_sustained_captured_minion

    sm_id = gd.resolve_captured_minion_id(str(getattr(entry, "skill_minion_id", "") or ""))
    if sm_id and is_unviable_sustained_captured_minion(gd.captured_minions_by_id.get(sm_id)):
        def_cm_fb = default_captured_minion(gd, gem, asc.name)
        sm_id = def_cm_fb.id if def_cm_fb is not None else ""
    if sm_id:
        gear.skill_minion_id = sm_id
    live_sp = int(round(getattr(eval_stats, "spirit", 0) or 0)) if eval_stats is not None else 0
    live_unres_sp = (
        max(0, int(math.floor(float(getattr(eval_stats, "spirit_unreserved", 0.0) or 0.0))))
        if eval_stats is not None
        else 0
    )
    eff_spirit = (
        live_sp
        if live_sp > 0
        else (
            int(max_spirit)
            if max_spirit is not None and int(max_spirit) > 0
            else (150 if tier_cfg.rare_tier in ("super_budget", "ssf", "starter") else 190)
        )
    )
    # Strip dead/anti-synergistic Spirit buffs (e.g. Archmage on Channelling/Totem/Infernal Flame; Mana Remnants on Infernal Flame or non-elemental spells; Wind Dancer on Wands)
    # and backfill compatible Spirit buffs within eff_spirit so freed Spirit is put to productive use!
    from poe2_engine.optimizer import _spirit_weapon_compatible

    is_chan_or_tot_sp = ("channelling" in gem.tags) or ("totem" in gem.tags)
    has_ele_for_mr_exp = bool(set(gem.tags) & {"fire", "cold", "lightning"}) or gear.offense_profile in ("elemental_hit", "ignite")
    cleaned_sp = [
        sg for sg in sp_gems
        if not (sg.name.lower() == "archmage" and (is_chan_or_tot_sp or has_infernal_flame))
        and not (has_infernal_flame and sg.name.lower() in ("mana remnants", "clarity i", "clarity ii"))
        and not (sg.name.lower() == "mana remnants" and (gear.offense_profile == "chaos_dot" or not has_ele_for_mr_exp))
        and _spirit_weapon_compatible(sg, gear.weapon_type)
    ]
    if len(cleaned_sp) != len(sp_gems):
        used_sp_clean = sum(max(0, sg.spirit_cost) for sg in cleaned_sp)
        existing_sp_names = {sg.name.lower() for sg in cleaned_sp}
        backfill_cands = _pick_spirit_gems(
            gd,
            gem,
            max_spirit=eff_spirit,
            defense_profile=gear.defense_profile,
            playstyle="balanced",
            weapon_type=gear.weapon_type,
            max_gem_level=tier_cfg.character_level,
            offense_profile=gear.offense_profile,
            gear=gear,
            one_button=is_1b,
            has_infernal_flame=has_infernal_flame,
        )
        for cand_sg in backfill_cands:
            if cand_sg.name.lower() in existing_sp_names:
                continue
            c_cost = max(0, cand_sg.spirit_cost)
            if used_sp_clean + c_cost <= eff_spirit:
                cleaned_sp.append(cand_sg)
                existing_sp_names.add(cand_sg.name.lower())
                used_sp_clean += c_cost
        sp_gems = cleaned_sp

    was_partner_pruned = entry.partner_was_pruned
    combo_pair = (
        None
        if was_partner_pruned
        else get_synergy_graph(gd).resolve_combo_partner(
            gem, one_button=is_1b, preferred_partner=entry.combo_partner or None, weapon_type=gear.weapon_type,
        )
    )
    alloc_ks_names = {
        str((gd.nodes.get(int(nid)) or {}).get("name", "")).strip().lower()
        for nid in all_nodes
        if (gd.nodes.get(int(nid)) or {}).get("isKeystone")
    } | {str(k).strip().lower() for k in (getattr(entry, "keystones", None) or ())}
    allow_util_lineage = (not tier_cfg.is_ssf) and not any(s.is_lineage for s in sup_gems)
    u_groups = _pick_utility_skill_groups(
        gd,
        gem,
        gem_level=tier_cfg.gem_level,
        gem_quality=tier_cfg.gem_quality,
        one_button=is_1b,
        combo_pair=combo_pair,
        spirit_gems=sp_gems,
        max_spirit=eff_spirit,
        partner_supports_override=entry.partner_supports or None,
        weapon_type=gear.weapon_type,
        offense_profile=gear.offense_profile,
        ascendancy_name=asc.name,
        allow_auto_combo=not was_partner_pruned,
        exact_unreserved_spirit=live_unres_sp,
        allocated_keystones=alloc_ks_names,
        allow_lineage=allow_util_lineage,
        gear=gear,
        has_infernal_flame=has_infernal_flame,
    )
    if any(s.name.lower() == "rakiata's flow" for s in sup_gems):
        u_groups = strip_rakiata_conflicting_utilities(u_groups)
    saved_mc = int(getattr(entry, "main_count", 0) or 0)
    if saved_mc > 0:
        main_count = saved_mc
    else:
        main_count = _compute_main_skill_count(
            gem,
            sp_gems,
            estimated_spirit=max(eff_spirit, 150) + 50,
            ascendancy_name=asc.name,
            tree_version=gd.tree_version,
            one_button=is_1b,
        )
        if gem.name.lower() == "summon spectre" and sm_id and sm_id in gd.captured_minions_by_id:
            sp_each = max(20.0, float(gd.captured_minions_by_id[sm_id].spectre_reservation or 50.0))
            used_sp_est = sum(max(0, sg.spirit_cost) for sg in sp_gems)
            main_count = max(1, min(16, int((max(eff_spirit, 150) + 50 - used_sp_est) // sp_each)))
    earned_cfg = infer_earned_config(
        HONEST_BOSS_CONFIG,
        gem,
        sp_gems,
        u_groups,
        eval_stats=eval_stats,
        main_count=main_count,
        one_button=is_1b,
        combo_pair=combo_pair,
        supports=sup_gems,
        gear=gear,
    )
    spec = _build_spec_dict(
        cls,
        asc,
        tier_cfg.character_level,
        gem,
        sup_gems,
        sp_gems,
        gear,
        all_nodes,
        entry.attribute_choices,
        tier_cfg.gem_level,
        tier_cfg.gem_quality,
        earned_cfg,
        include_exports=include_exports,
        export_name=f"{asc.name} {gem.name} ({budget_name})",
        weapon_sets=ws_map or None,
        active_weapon_set=1,
        utility_groups=u_groups,
        game_data=gd,
        main_count=main_count,
        one_button=is_1b,
        clear_skill="" if is_1b else str(entry.clear_skill or ""),
    )
    restore_sockets(spec, entry.mark_herald_groups, is_1b)
    from .charge_discovery import equip_charge_setup
    if equip_charge_setup(gd, spec, getattr(entry, "charge_setup", None)):
        gear.items = spec["items"]
    # For exact restores, keep verified links including intentionally empty slots.
    # A changed budget, control scheme or Spirit allowance still requires a fresh selection.
    saved = getattr(entry, "verified_utilities", None)
    if (saved and entry.verified and not entry.charge_setup and max_spirit is None
            and spec.get("mainSocketGroup", 1) == 1
            and saved["tier"] == budget_name and saved["level"] == spec["level"]
            and saved["one_button"] == is_1b and saved["skill"] == entry.main_skill):
        spec["skills"][1:] = copy.deepcopy(saved["groups"])
    exact = (saved_priced_spec(entry) if max_spirit is None and budget_name == getattr(entry, "budget_tier", None)
             and is_1b == bool(entry.one_button) and isinstance(entry, ArchiveEntry) else None)
    if exact is not None:
        # Training stored the loadout it priced. Rebuilding above only supplies the plan's descriptive fields.
        spec = {**exact, "includeExports": include_exports, "exportMeta": spec["exportMeta"]}
        gear.items = copy.deepcopy(spec["items"])
        gear.jewel_raw = spec.get("jewelTemplate") or ""
        gear.unique_jewel_raw = spec.get("uniqueJewel") or ""
    else:
        from .rare_affix_optimizer import RARE_ROLLS
        spec["rareRolls"] = RARE_ROLLS  # built just now with today's tables
    from .rotation_optimizer import share_partner_time
    share_partner_time(gem, spec["skills"])
    from .offering import fit_offerings
    spec["skills"] = fit_offerings(gd, spec["skills"], spec.get("activeWeaponSet", 1), spec["items"])
    s_sock = getattr(entry, "spatial_jewel_socket", None)
    if exact is None and getattr(entry, "socket_jewels", None):
        spec["socketJewels"] = dict(entry.socket_jewels)
    if exact is None and s_jewel and s_sock is not None:
        spec["uniqueJewelSocketNodeId"] = int(s_sock)
    gear_slots = [_parse_item_summary(str(it.get("raw", "")), str(it.get("slot", ""))) for it in gear.items]
    for node, raw in spec.get("socketJewels", {}).items():
        gear_slots.append(_parse_item_summary(raw, f"Jewel {node}"))
    if gear.unique_jewel_raw:
        gear_slots.append(_parse_item_summary(gear.unique_jewel_raw, "Unique Jewel"))
    elif gear.jewel_raw:
        gear_slots.append(_parse_item_summary(gear.jewel_raw, "Jewel"))

    return spec, gear, spec.get("skills", []), gear_slots


def _index_uniques(
    equipped: list[dict[str, Any]], gear_slots: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    items = [
        {
            "name": str(u["name"]),
            "slot": str(u.get("slot", "")),
            "divines": round(float(u.get("divines", 0.0)), 1),
        }
        for u in equipped
        if u.get("name")
    ]
    # Spatial jewels are saved separately and added during gear reconstruction.
    for gear in gear_slots:
        if gear.get("slot") != "Unique Jewel" or not gear.get("name"):
            continue
        if not any(item["slot"] == "Unique Jewel" for item in items):
            items.append({"name": gear["name"], "slot": "Unique Jewel", "tradeSlug": gear.get("tradeSlug", "")})
    return items


def _validate_combo_mechanic(
    gd: GameData,
    main_skill_name: str,
    partner_skill_name: str,
    candidate_mechanic: str,
    live_pair_mechanic: str = "",
) -> str:
    """Ensure comboMechanic always matches a real mechanic actually shared by partnerSkill and mainSkill."""
    if not partner_skill_name:
        return ""
    sg = get_synergy_graph(gd)
    m_sm = sg.mechanics.get(main_skill_name)
    p_sm = sg.mechanics.get(partner_skill_name)
    if m_sm is None or p_sm is None:
        return candidate_mechanic or live_pair_mechanic
    shared = set((p_sm.produces & m_sm.consumes) | (m_sm.produces & p_sm.consumes))
    mg_obj = gd.gems_by_name.get(main_skill_name)
    if mg_obj is not None:
        lp = sg.resolve_combo_partner(mg_obj, one_button=False)
        if lp is not None and lp.partner_skill.strip().lower() == partner_skill_name.strip().lower() and lp.mechanic:
            shared.add(lp.mechanic)
            if not live_pair_mechanic:
                live_pair_mechanic = lp.mechanic
    if not shared:
        return live_pair_mechanic or ""
    if candidate_mechanic and candidate_mechanic in shared:
        return candidate_mechanic
    if live_pair_mechanic and live_pair_mechanic in shared:
        return live_pair_mechanic
    for pref_m in (
        "shock", "freeze", "ignite", "detonator", "poison_gas", "tempest_bell",
        "lightning_rod", "fire_infusion", "cold_infusion", "lightning_infusion",
        "power_charge", "frenzy_charge", "armour_break", "chaos_dot", "whirlwind",
    ):
        if pref_m in shared:
            return pref_m
    return sorted(shared)[0]


def _format_skill_groups(
    gd: GameData,
    raw_groups: list[dict[str, Any]],
    entry: ArchiveEntry,
) -> list[dict[str, Any]]:
    """Convert spec['skills'] groups into compact UI-ready skill link structures."""
    groups_out: list[dict[str, Any]] = []
    for idx, grp in enumerate(raw_groups):
        lbl = str(grp.get("label") or f"Skill {idx + 1}")
        m_combo_lbl = re.match(r"^(Combo|Co-DPS) \(([^\[\]]+?) \[([^\]]+)\]\)$", lbl)
        if m_combo_lbl:
            role_pfx, p_nm_lbl, mech_lbl = m_combo_lbl.group(1), m_combo_lbl.group(2).strip(), m_combo_lbl.group(3).strip()
            valid_mech = _validate_combo_mechanic(gd, entry.main_skill, p_nm_lbl, mech_lbl)
            lbl = f"{role_pfx} ({p_nm_lbl} [{valid_mech}])" if valid_mech else f"{role_pfx} ({p_nm_lbl})"
        gems: list[dict[str, Any]] = []
        raw_gems_list = list(grp.get("gems", []))
        grp_max_cnt = max((int(gx.get("count", 1)) for gx in raw_gems_list), default=1)
        for g_idx, g in enumerate(raw_gems_list):
            gname = str(g.get("name", ""))
            cnt = grp_max_cnt if g_idx == 0 else 1
            gem_rec: dict[str, Any] = {
                "n": gname,
                "l": int(g.get("level", 20)),
                "q": int(g.get("quality", 0)),
            }
            if cnt > 1:
                gem_rec["c"] = cnt
            gems.append(gem_rec)
        if idx == 0:
            role = "main"
        elif lbl.startswith("Set-2 Clear"):
            role = "clear"
        elif lbl.startswith(("Co-DPS", "Combo", "Charge Generator")):
            role = "combo"
        elif grp.get("includeInFullDPS"):
            role = "co_dps"
        elif lbl.startswith(("Curse", "Passive Aura (Blasphemy")):
            role = "curse"
        elif lbl.startswith("Mark"):
            role = "mark"
        elif lbl.startswith(("Empower", "Amplifier", "Warcry", "Buff", "Boss Payoff", "Exposure", "Pain Offering")):
            role = "empower"
        elif lbl.startswith("Trigger Activator"):
            role = "trigger"
        elif gems and gd.gems_by_name.get(gems[0]["n"]) and gd.gems_by_name[gems[0]["n"]].spirit_cost > 0:
            role = "spirit"
        else:
            role = "utility"
        s1_flag = grp.get("set1")
        s2_flag = grp.get("set2")
        ws_idx = 1 if (s1_flag is True and s2_flag is False) else (2 if (s1_flag is False and s2_flag is True) else 0)
        g_rec_out: dict[str, Any] = {
            "label": lbl,
            "role": role,
            "fullDps": bool(grp.get("includeInFullDPS", False)),
            "gems": gems,
        }
        if ws_idx in (1, 2):
            g_rec_out["ws"] = ws_idx
        groups_out.append(g_rec_out)
    return groups_out


def _weapon_matches_gem(wt: str, gem_wtypes: list[str] | tuple[str, ...]) -> bool:
    """Check weapon compatibility accounting for PoB2 naming Quarterstaves 'Staff' in gem.weapon_types."""
    if not gem_wtypes or not wt:
        return True
    if wt in ("TrapTool", "Trap"):
        return bool({"TrapTool", "Trap"}.intersection(gem_wtypes))
    if wt in gem_wtypes:
        return True
    if wt == "Quarterstaff" and "Staff" in gem_wtypes:
        return True
    return False


def _resolve_stage_innate_skill(
    gd: GameData,
    active_gem: GemInfo,
    weapon_type: str,
    stage_gear_plan: GearPlan | None = None,
) -> GemInfo | None:
    """Return the free Tier-0 innate weapon skill available during early campaign leveling."""
    tags = {t.lower() for t in active_gem.tags} | get_skill_profile(gd, active_gem).effective_element_tags(active_gem)
    wt = (weapon_type or "").strip()

    # Check actual Grants Skill implicit on the stage's equipped Weapon 1 (mandatory for Wands & Staves!)
    if stage_gear_plan is not None:
        w1_raw = next(
            (str(it.get("raw", "")) for it in (stage_gear_plan.items or ()) if str(it.get("slot", "")) == "Weapon 1"),
            "",
        )
        m_grant = re.search(r"Grants Skill:\s*(?:Level\s*\(?[0-9-]+\)?\s+)?([^\r\n]+)", w1_raw, re.I)
        if m_grant:
            granted_nm = m_grant.group(1).strip()
            g_granted = gd.gems_by_name.get(granted_nm)
            if g_granted is not None and g_granted.name.lower() != active_gem.name.lower():
                return g_granted
        if wt in ("Wand", "Staff") or ("spell" in tags and "attack" not in tags and wt not in ("Sceptre", "Quarterstaff", "Talisman")):
            # Wands and Staves only grant the specific spell encoded on their base implicit
            return None

    cand_names: list[str] = []
    if wt in ("TrapTool", "Trap") or "trap" in tags:
        cand_names = ["Shrapnel Trap"]
    elif wt == "Bow":
        cand_names = ["Bow Shot"]
    elif wt == "Crossbow":
        cand_names = ["Crossbow Shot"]
    elif wt == "Spear":
        cand_names = ["Spear Stab", "Spear Throw"] if "melee" in tags else ["Spear Throw", "Spear Stab"]
    elif "Mace" in wt:
        cand_names = ["Mace Strike"]
    elif "Sword" in wt:
        cand_names = ["Sword Slash"]
    elif wt == "Dagger":
        cand_names = ["Dagger Stab"]
    elif wt == "Sceptre" and "minion" in tags:
        cand_names = ["Skeletal Warrior"]
    elif wt == "Talisman" or "shapeshift" in tags:
        if "bear" in tags:
            cand_names = ["Maul"]
        elif "wyvern" in tags:
            cand_names = ["Rend"]
        else:
            cand_names = ["Shred", "Maul"]
    elif wt == "Quarterstaff" or (wt == "Staff" and "attack" in tags):
        cand_names = ["Quarterstaff Strike"]

    for nm in cand_names:
        g = gd.gems_by_name.get(nm)
        if g is not None and g.name.lower() != active_gem.name.lower():
            return g
    return None


def _resolve_early_stage_companions(
    gd: GameData,
    active_gem: GemInfo,
    weapon_type: str,
    max_level: int,
) -> list[GemInfo]:
    """Return 1-2 weapon-compatible Act 1/2 companion/payoff skills so early stages reflect a real skill bar."""
    tags = {t.lower() for t in active_gem.tags} | get_skill_profile(gd, active_gem).effective_element_tags(active_gem)
    desc_low = (active_gem.description or "").lower()
    wt = (weapon_type or "").strip()
    is_trap = wt in ("TrapTool", "Trap") or "trap" in tags
    is_minion_stage = "minion" in tags
    needs_jagged_ground = "jagged ground" in desc_low and "cannot create jagged ground" in desc_low
    max_picks = 2 if (is_trap or (is_minion_stage and max_level <= 16) or (needs_jagged_ground and max_level <= 32)) else 1

    cand_names: list[str] = []
    if needs_jagged_ground:
        cand_names = ["Earthquake", "Boneshatter", "Rolling Slam"]
    elif is_trap:
        cand_names = ["Concussive Trap", "Fire Trap"]
    elif wt == "Quarterstaff" or (wt == "Staff" and "attack" in tags):
        cand_names = ["Tempest Bell", "Killing Palm"]
    elif wt == "Bow":
        if "lightning" in tags:
            cand_names = ["Lightning Rod", "Escape Shot"]
        elif "chaos" in tags:
            cand_names = ["Vine Arrow", "Escape Shot"]
        else:
            cand_names = ["Escape Shot", "Lightning Rod"]
    elif wt == "Crossbow":
        cand_names = ["Explosive Grenade", "Fragmentation Rounds"]
    elif "Mace" in wt:
        cand_names = ["Earthquake", "Boneshatter", "Shockwave Totem", "Rolling Slam"]
    elif "Sword" in wt:
        for sg in sorted(gd.active_gems, key=lambda x: (x.tier, x.name)):
            if 1 <= sg.tier <= 5 and sg.unlock_level <= max_level and sg.spirit_cost == 0 and wt in sg.weapon_types:
                cand_names.append(sg.name)
        cand_names.append("Shockwave Totem")
    elif wt == "Dagger":
        cand_names = ["Shroud", "Viper Strike"]
    elif wt == "Spear":
        cand_names = ["Explosive Spear", "Disengage"]
    elif wt == "Talisman" or "shapeshift" in tags:
        cand_names = ["Furious Slam", "Pounce", "Lunar Assault"]
    elif "minion" in tags:
        if active_gem.name.strip().lower() == "skeletal sniper":
            cand_names = ["Flame Wall", "Unearth", "Contagion"]
        else:
            cand_names = ["Unearth", "Contagion", "Flame Wall"]
    elif "spell" in tags:
        if "chaos" in tags:
            cand_names = ["Contagion", "Essence Drain"]
        elif "cold" in tags:
            cand_names = ["Frost Bomb", "Flame Wall"]
        elif "lightning" in tags:
            cand_names = ["Flame Wall", "Orb of Storms", "Frost Bomb"]
        elif "fire" in tags:
            cand_names = ["Flame Wall", "Frost Bomb"]
        else:
            cand_names = ["Unearth", "Contagion", "Frost Bomb"]

    picked: list[GemInfo] = []
    seen_low = {active_gem.name.lower()}
    for nm in cand_names:
        if len(picked) >= max_picks:
            break
        g = gd.gems_by_name.get(nm)
        if g is None or g.name.lower() in seen_low or g.is_support or g.spirit_cost > 0:
            continue
        if g.unlock_level > max_level:
            continue
        if not _weapon_matches_gem(wt, g.weapon_types):
            continue
        picked.append(g)
        seen_low.add(g.name.lower())
    return picked


def _build_stage_play_tip(
    gd: GameData,
    active_gem: GemInfo,
    skill_groups: list[dict[str, Any]],
    pivoted_from: str | None,
    stage_lvl: int,
    target_gem: GemInfo | None = None,
    cap_minion: Any = None,
) -> str:
    """Generate a concise, mechanically accurate per-stage gameplay & trigger explanation."""
    desc_low = (active_gem.description or "").lower()
    tags = {t.lower() for t in active_gem.tags}
    main_grp = skill_groups[0] if skill_groups else {"name": active_gem.name, "supports": []}
    main_sups = [str(s) for s in (main_grp.get("supports") or [])]
    payload_actives = [
        sn
        for sn in main_sups
        if gd.gems_by_name.get(sn) is not None and not gd.gems_by_name[sn].is_support
    ]
    sec_groups = skill_groups[1:]
    sec_names = [str(g.get("name") or "") for g in sec_groups if g.get("role") != "spirit" and g.get("name")]
    sec_low_set = {n.lower() for n in sec_names}
    spirit_names = [str(g.get("name") or "") for g in sec_groups if g.get("role") == "spirit" and g.get("name")]
    spirit_low_set = {n.lower() for n in spirit_names}
    early_lead = ""
    if not pivoted_from and stage_lvl <= 15 and active_gem.unlock_level >= 6:
        ul = int(active_gem.unlock_level)
        if "minion" in tags:
            beach = "Unearth + Rattling Sceptre Skeletal Warriors"
        elif "trap" in tags:
            beach = "Shrapnel Trap + Freezing Trap"
        elif "spell" in tags and "attack" not in tags:
            if "fire" in tags:
                beach = "Spark + Flame Wall" if ul <= 6 else "Spark + Flame Wall (Fireball at Lv 6)"
            elif "cold" in tags:
                beach = "Ice Nova + Frost Bomb"
            elif "chaos" in tags:
                beach = "Unearth + Contagion"
            else:
                beach = "Spark + Flame Wall"
        elif any(inn.get("role") == "innate" and inn.get("name") for inn in sec_groups):
            inn_nm = next(str(inn["name"]) for inn in sec_groups if inn.get("role") == "innate" and inn.get("name"))
            beach = inn_nm
        else:
            beach = "your Tier-1 weapon starter"
        early_lead = f"Lv 1–{ul - 1}: start with {beach}, then cut {active_gem.name} at Lv {ul}. "
    pivot_prefix = (f"Pivot from {pivoted_from} to {active_gem.name}: " if pivoted_from else early_lead)

    # Captured Spectre / Beast Act-spawn-aware tips
    if cap_minion is not None and target_gem is not None:
        cm_lvl = int(getattr(cap_minion, "min_spawn_level", 0) or 0)
        cm_zone = str(getattr(cap_minion, "min_spawn_zone", "") or "")
        cm_name = str(getattr(cap_minion, "name", "") or "")
        cm_kind = str(getattr(cap_minion, "kind", "") or "")
        if pivoted_from and active_gem.name == target_gem.name and cm_name:
            verb = "Capture" if cm_kind == "beast" else "Bind"
            gem_tool = "Tame Beast" if cm_kind == "beast" else "Bind Spectre"
            where_clause = f" in {cm_zone}" if cm_zone else ""
            return (
                f"{pivot_prefix}{verb} {cm_name}{where_clause} using {gem_tool}, "
                f"then sustain {active_gem.name} through packs and bosses."
            )
        if active_gem.name != target_gem.name and cm_lvl > stage_lvl and stage_lvl >= 22 and cm_name:
            where_txt = f"{cm_zone} (Lv {cm_lvl})" if cm_zone else f"Lv {cm_lvl}"
            det_hint = (
                " (detonate Sniper Gas Arrow clouds with Flame Wall)"
                if "flame wall" in sec_low_set
                else (" (detonate Sniper Gas Arrow clouds with Rolling Magma)" if "rolling magma" in sec_low_set else "")
            )
            return (
                f"Stay on {active_gem.name}{det_hint} through Lv {stage_lvl} — "
                f"{cm_name} first spawns in {where_txt}."
            )

    if "jagged ground" in desc_low and "cannot create jagged ground" in desc_low:
        has_eq = "earthquake" in sec_low_set
        if stage_lvl <= 14 and active_gem.unlock_level > 1:
            eq_lead = "Lv 1–5: clear with Earthquake + Mace Strike. " if has_eq else "Lv 1–5: clear with your innate weapon strike. "
            return (
                f"{eq_lead}At Lv {active_gem.unlock_level}+, drop {active_gem.name} onto "
                f"{'Earthquake\'s ' if has_eq else ''}Jagged Ground — every totem slam violently detonates "
                f"Jagged Ground for heavy AoE damage ({active_gem.name} cannot create Jagged Ground by itself)."
            )
        return (
            f"{pivot_prefix}Drop {active_gem.name} and slam {'Earthquake' if has_eq else 'Jagged Ground'} under enemies — "
            f"{active_gem.name}'s slams repeatedly detonate Jagged Ground eruptions while {'Earthquake\'s aftershock' if has_eq else 'your attacks'} finish packs."
        )

    if payload_actives:
        p_skill = payload_actives[0]
        if "consume" in desc_low and "endurance charge" in desc_low:
            charge_ways: list[str] = []
            if "boneshatter" in sec_low_set:
                charge_ways.append("Heavy Stun primed enemies with Boneshatter + Enduring Impact")
            if "magma barrier" in spirit_low_set:
                charge_ways.append("block with Magma Barrier")
            charge_txt = " or ".join(charge_ways) if charge_ways else "generate Endurance Charges via Heavy Stun / Armour Break"
            return (
                f"{pivot_prefix}Socket {p_skill} directly inside {active_gem.name}'s link group. "
                f"Build 3 Endurance Charges ({charge_txt}) to raise totems whose spirit warriors slam with {p_skill}."
            )
        if "consume" in desc_low and ("power" in desc_low or "endurance" in desc_low):
            charge_txt = "dodge-roll with Lingering Illusion or use your charge generator" if "lingering illusion" in spirit_low_set else "build 3 Power/Endurance Charges"
            return (
                f"{pivot_prefix}Socket {p_skill} directly inside {active_gem.name}'s links, then {charge_txt} to summon totems that auto-cast {p_skill}."
            )
        return f"{pivot_prefix}Socket {p_skill} directly inside {active_gem.name}'s link group so your totems automatically fire {p_skill}."

    if active_gem.name.strip().lower() == "skeletal sniper":
        det_skill = (
            "Flame Wall"
            if "flame wall" in sec_low_set
            else (
                "Rolling Magma"
                if "rolling magma" in sec_low_set
                else ("Skeletal Arsonist" if "skeletal arsonist" in (sec_low_set | spirit_low_set) else "")
            )
        )
        if det_skill:
            unearth_txt = " and weave Unearth for extra Bone Constructs" if ("unearth" in sec_low_set and stage_lvl <= 28) else ""
            return (
                f"{pivot_prefix}Command Skeletal Snipers' Gas Arrow onto packs/bosses and detonate the gas clouds "
                f"with {det_skill} ([Detonator]){unearth_txt}."
            )

    if "minion" in tags and "unearth" in sec_low_set and stage_lvl <= 28:
        extra = (
            " + Rolling Magma"
            if "rolling magma" in sec_low_set
            else (" + Flame Wall" if "flame wall" in sec_low_set else (" + Contagion" if "contagion" in sec_low_set else ""))
        )
        return (
            f"{pivot_prefix}Cast Unearth{extra} into packs to deal immediate AoE damage and raise temporary Bone Construct minions alongside {active_gem.name}."
        )

    clear_name = next((str(g["name"]) for g in sec_groups if g.get("role") == "clear" and g.get("name")), "")
    combo_names = [
        str(g.get("name") or "")
        for g in sec_groups
        if g.get("role") in ("combo", "co_dps") and g.get("name")
    ]
    if clear_name and clear_name != active_gem.name:
        weave = f", weaving {combo_names[0]}" if combo_names else ""
        return f"{pivot_prefix}Clear packs with {clear_name}. Use {active_gem.name} on bosses and tanky rares{weave}."
    if combo_names:
        c0 = combo_names[0]
        if c0 == "Tempest Bell":
            return f"{pivot_prefix}Build combo strikes with {active_gem.name}, drop Tempest Bell on rares/bosses, and strike the bell to trigger shockwaves."
        if c0 == "Lightning Rod":
            return f"{pivot_prefix}Clear packs with {active_gem.name}; on rares/bosses drop Lightning Rods first so {active_gem.name} chains burst pulses through them."
        if c0 == "Contagion" and active_gem.name == "Essence Drain":
            return f"{pivot_prefix}Apply Contagion → hit the same target with Essence Drain so both Chaos DoTs spread across the entire pack on kill."
        if c0 == "Fire Trap" and "poison" in active_gem.name.lower():
            return f"{pivot_prefix}Throw {active_gem.name} to coat packs in Poison Gas; toss Fire Trap on bosses/rares to ignite and detonate the gas clouds."
        return f"{pivot_prefix}Clear packs with {active_gem.name}, weaving {c0} on tanky rares and bosses for extra burst."

    util_buttons = [
        str(g.get("name") or "")
        for g in sec_groups
        if g.get("role") in ("curse", "mark", "empower", "utility") and g.get("name")
    ]
    if util_buttons:
        return f"{pivot_prefix}Use {active_gem.name} for smooth 1-button pack clear; apply {' + '.join(util_buttons[:2])} on bosses and tanky rares."
    return f"{pivot_prefix}Smooth 1-button progression — sustain {active_gem.name} through packs and bosses while keeping Spirit buffs toggled on."


def _resolve_early_stage_spirit_fallback(
    gd: GameData,
    active_gem: GemInfo,
    weapon_type: str,
    max_level: int,
    avail_spirit: int,
    offense_profile: str = "",
) -> GemInfo | None:
    """Pick an authentic Act 1/2 30-Spirit buff (Freythorn King in the Mists) when endgame buffs unlock later."""
    if avail_spirit < 30:
        return None
    tags = {t.lower() for t in active_gem.tags} | get_skill_profile(gd, active_gem).effective_element_tags(active_gem)
    wt = (weapon_type or "").strip()
    off = (offense_profile or "").lower()
    cand_names: list[str] = []
    if wt in ("TrapTool", "Trap") or "trap" in tags:
        cand_names = ["Scrap Collector", "Ghost Dance", "Withering Presence"]
    elif "minion" in tags:
        cand_names = ["Raging Spirits", "Withering Presence", "Convalescence"]
    elif "attack" in tags:
        if "cold" in tags:
            cand_names = ["Herald of Ice", "Ghost Dance", "Wind Dancer"]
        elif "lightning" in tags:
            cand_names = ["Herald of Thunder", "Ghost Dance", "Wind Dancer"]
        elif "fire" in tags:
            cand_names = ["Herald of Ash", "Wind Dancer", "Scavenged Plating"]
        elif "chaos" in tags or "poison" in off:
            cand_names = ["Plague Bearer", "Withering Presence", "Ghost Dance", "Wind Dancer"]
        elif "physical" in tags or "bleed" in off:
            cand_names = ["Herald of Blood", "Wind Dancer", "Scavenged Plating"]
        else:
            cand_names = ["Wind Dancer", "Ghost Dance", "Herald of Ash"]
    else:
        if "chaos" in tags:
            cand_names = ["Withering Presence", "Arctic Armour", "Convalescence"]
        elif "cold" in tags:
            cand_names = ["Arctic Armour", "Mana Remnants", "Convalescence"]
        else:
            cand_names = ["Mana Remnants", "Arctic Armour", "Convalescence"]

    from poe2_engine.official_credit import allowed as _credit_allowed
    for nm in cand_names:
        g = gd.gems_by_name.get(nm)
        if g is None or g.is_support or g.spirit_cost <= 0 or g.spirit_cost > avail_spirit:
            continue
        if g.unlock_level > max_level:
            continue
        if not _weapon_matches_gem(wt, g.weapon_types):
            continue
        if nm.lower() == "wind dancer" and not _credit_allowed(
            "wind_dancer_stage_loss", "average_stages", actor="Wind Dancer", source="site_exporter"
        ):
            continue
        if nm.lower() == "convalescence" and not _credit_allowed(
            "convalescence_recharge_end", "cooldown_after_early_end", actor="Convalescence", source="site_exporter"
        ):
            continue
        if nm.lower() == "mana remnants" and (off == "chaos_dot" or not bool(set(tags) & {"fire", "cold", "lightning"})):
            continue
        return g
    return None


def _slice_stage_weapon_sets(
    gd: GameData,
    cls: ClassInfo,
    asc_name: str,
    asc_nodes: list[int],
    stage_main_nodes: list[int],
    target_ws1: list[int],
    target_ws2: list[int],
    stage_level: int,
    stage_skill_groups: list[dict[str, Any]],
    ws2_skill_names_low: set[str],
) -> tuple[list[int], list[int]]:
    """Progressively ramp `WS1/WS2` across campaign stages matching Book of Specialisation unlocks (4/Act -> 24)."""
    if not target_ws1 or not target_ws2 or not ws2_skill_names_low:
        return [], []
    ws_cap = max_weapon_set_points_for_level(stage_level, asc_nodes)
    if ws_cap < 2:
        return [], []
    # Activate WS split at this stage only once at least one Set-2 trigger skill is unlocked on the skill bar!
    stage_sk_low = {str(sg.get("name") or "").strip().lower() for sg in (stage_skill_groups or ())}
    if not (stage_sk_low & ws2_skill_names_low):
        return [], []

    g_stg = gd.main_graph_for(asc_name, asc_nodes)
    root = cls.start_node_id
    if root not in g_stg:
        return [], []

    target_w1_set = set(int(x) for x in target_ws1)
    target_w2_list = [int(x) for x in target_ws2]
    target_w2_set = set(target_w2_list)
    core_pool = {root} | {int(x) for x in stage_main_nodes}

    # Protect trunk bridge anchors from which target_ws2 branches so WS2 never hangs off WS1
    bridge_anchors: set[int] = set()
    for wn2 in target_w2_set:
        if wn2 in g_stg:
            for nb2 in g_stg.neighbors(wn2):
                if nb2 in core_pool:
                    bridge_anchors.add(nb2)

    # Peel up to `ws_cap` connected leaf nodes of `stage_main_nodes` that belong to `target_ws1`
    rem_core = set(core_pool)
    peeled_w1: list[int] = []
    for _ in range(min(ws_cap, len(target_ws1))):
        leaves = [
            n
            for n in rem_core
            if n != root
            and n in target_w1_set
            and n not in bridge_anchors
            and not is_trunk_protected_node(gd.nodes.get(n, {}), allow_attribute_bridge=False)
            and (n not in g_stg or sum(1 for nb in g_stg.neighbors(n) if nb in rem_core) <= 1)
        ]
        if not leaves:
            break
        leaves.sort(key=lambda n: target_ws1.index(n) if n in target_ws1 else 999)
        pick = leaves[0]
        rem_core.remove(pick)
        peeled_w1.append(pick)

    if len(peeled_w1) < 2:
        return [], []

    # Grow connected prefix of `target_ws2` anchored on `rem_core`, up to `len(peeled_w1)`
    grown_w2: list[int] = []
    occ_w2 = set(rem_core)
    progressed = True
    while progressed and len(grown_w2) < len(peeled_w1):
        progressed = False
        for wn2 in target_w2_list:
            if wn2 in occ_w2:
                continue
            if wn2 in g_stg and any(nb in occ_w2 for nb in g_stg.neighbors(wn2)):
                grown_w2.append(wn2)
                occ_w2.add(wn2)
                progressed = True
                if len(grown_w2) >= len(peeled_w1):
                    break

    # Trim any trailing +Attribute leaf tips on the stage WS2 prefix
    trimmed = True
    while trimmed and grown_w2:
        trimmed = False
        occ_chk = rem_core | set(grown_w2)
        for wn2 in list(grown_w2):
            if is_trunk_protected_node(gd.nodes.get(wn2, {}), allow_attribute_bridge=False):
                if wn2 not in g_stg or sum(1 for nb in g_stg.neighbors(wn2) if nb in occ_chk) <= 1:
                    grown_w2.remove(wn2)
                    occ_chk.remove(wn2)
                    trimmed = True

    if len(grown_w2) < 2:
        return [], []

    # Match |WS1| == |WS2| cleanly (un-peel most recently peeled WS1 nodes back into stage trunk)
    matched_w1 = peeled_w1[: len(grown_w2)]
    return matched_w1, grown_w2


def _extract_variant_pob_tree_meta(
    pob_code: str,
    notable_by_low: dict[str, int],
) -> tuple[list[int], list[int], str, int | None]:
    """Parse WeaponSet1/WeaponSet2 node IDs and Amulet anoint directly from a variant PoB2 share code."""
    if not pob_code:
        return [], [], "", None
    try:
        pad = "=" * ((4 - len(pob_code) % 4) % 4)
        xml_bytes = zlib.decompress(base64.urlsafe_b64decode(pob_code + pad))
        root = ET.fromstring(xml_bytes)
    except Exception:
        return [], [], "", None

    ws1_nodes: list[int] = []
    ws2_nodes: list[int] = []
    spec = root.find("./Tree/Spec")
    if spec is not None:
        ws1_el = spec.find("WeaponSet1")
        ws2_el = spec.find("WeaponSet2")
        if ws1_el is not None:
            ws1_nodes = [int(x) for x in (ws1_el.attrib.get("nodes") or "").split(",") if x.strip().isdigit()]
        if ws2_el is not None:
            ws2_nodes = [int(x) for x in (ws2_el.attrib.get("nodes") or "").split(",") if x.strip().isdigit()]

    anoint_name = ""
    anoint_nid: int | None = None
    for item_el in root.findall("./Items/Item"):
        txt = item_el.text or ""
        if "Allocates " not in txt:
            continue
        for raw_line in txt.splitlines():
            clean_line = re.sub(r"^(?:\{[^}]*\})+", "", raw_line.strip()).strip()
            if clean_line.startswith("Allocates "):
                cand_nm = clean_line[len("Allocates "):].strip()
                if cand_nm:
                    anoint_name = cand_nm
                    anoint_nid = notable_by_low.get(cand_nm.lower())
                    break
        if anoint_name:
            break

    return ws1_nodes, ws2_nodes, anoint_name, anoint_nid


def _build_variant_stage_trees(
    gd: GameData,
    cls: ClassInfo,
    asc: AscendancyInfo,
    v_main: list[int],
    v_asc: list[int],
    v_ws1: list[int],
    v_ws2: list[int],
    v_ws2_low_set: set[str],
    base_stages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build a 0-respec connected A1 -> Endgame BiS tree progression anchored to a variant's own tree."""
    if not base_stages or not v_main:
        return []
    asc_graph = gd.ascendancy_graphs.get(asc.name)
    asc_start = asc.start_node_id
    out: list[dict[str, Any]] = []
    prev_set: set[int] = set()
    n_stages = len(base_stages)

    for idx, base_stg in enumerate(base_stages):
        is_final = idx == n_stages - 1
        cp_def = UNIFIED_LIFECYCLE_CHECKPOINTS[min(idx, len(UNIFIED_LIFECYCLE_CHECKPOINTS) - 1)]
        stg_lvl = int(base_stg.get("level") or cp_def.level)
        if is_final:
            stg_asc = list(v_asc)
            stg_main = list(v_main)
            stg_w1 = list(v_ws1)
            stg_w2 = list(v_ws2)
            asc_pts = sum(1 for n in stg_asc if not gd.nodes.get(n, {}).get("isMultipleChoiceOption"))
        else:
            asc_cap = int(base_stg.get("ascPoints") if base_stg.get("ascPoints") is not None else cp_def.ascendancy_points)
            if asc_graph is not None and asc_start is not None and asc_cap > 0 and v_asc:
                stg_asc = _bfs_connected_prefix(asc_graph, asc_start, list(v_asc), asc_cap)
            else:
                stg_asc = []
            asc_pts = sum(1 for n in stg_asc if not gd.nodes.get(n, {}).get("isMultipleChoiceOption"))
            stage_main_graph = gd.main_graph_for(asc.name, stg_asc)
            cand_pool = [n for n in v_main if n != 56349] if stg_lvl <= 65 else list(v_main)
            pts_cap = int(cp_def.passive_points)
            stg_main = _bfs_connected_prefix(stage_main_graph, cls.start_node_id, cand_pool, pts_cap)
            stg_w1, stg_w2 = _slice_stage_weapon_sets(
                gd,
                cls,
                asc.name,
                stg_asc,
                stg_main,
                v_ws1,
                v_ws2,
                stg_lvl,
                base_stg.get("skillGroups") or [],
                v_ws2_low_set,
            )

        stg_nodes = list(dict.fromkeys([*stg_main, *stg_w2, *stg_asc]))
        cur_set = set(stg_nodes)
        new_cnt = len(cur_set - prev_set) if prev_set else len(cur_set)
        respecs = len(prev_set - cur_set) if prev_set else 0
        out.append({
            "nodes": stg_nodes,
            "ws1": stg_w1,
            "ws2": stg_w2,
            "ascPoints": asc_pts,
            "newNodesCount": new_cnt,
            "respecs": respecs,
        })
        prev_set = cur_set
    return out


def _build_leveling_roadmap(
    gd: GameData,
    cls: ClassInfo,
    asc: AscendancyInfo,
    target_gem: GemInfo,
    entry: ArchiveEntry,
    budget_name: str,
    final_skills: list[dict[str, Any]],
    endgame_gear_slots: list[dict[str, Any]] | None = None,
    checkpoints: tuple[Any, ...] | list[Any] = UNIFIED_LIFECYCLE_CHECKPOINTS,
    econ: EconomySnapshot | None = None,
    anchor_main_nodes: list[int] | None = None,
    anchor_asc_nodes: list[int] | None = None,
    anchor_level: int | None = None,
) -> list[dict[str, Any]]:
    """Construct a deterministic 0-respec 7-stage Act 1 -> Starter/SSF -> Mid-Game -> Endgame BiS roadmap."""
    tier_cfg = _resolve_tier_with_level(
        BUDGET_TIERS.get(budget_name, BUDGET_TIERS["endgame"]),
        entry.character_level or None,
    )
    asc_graph = gd.ascendancy_graphs.get(asc.name)
    asc_start = asc.start_node_id
    entry_sm_id = gd.resolve_captured_minion_id(str(getattr(entry, "skill_minion_id", "") or ""))
    entry_sm_name = str(getattr(entry, "skill_minion_name", "") or "")
    if not entry_sm_id and not entry_sm_name and target_gem.name in ("Summon Spectre", "Tamed Companion"):
        def_cm_rd = default_captured_minion(gd, target_gem, asc.name)
        if def_cm_rd is not None:
            entry_sm_id = def_cm_rd.id
            entry_sm_name = def_cm_rd.name
    entry_cap_minion = (
        gd.resolve_captured_minion(
            entry_sm_id,
            entry_sm_name,
            kind=("spectre" if target_gem.name == "Summon Spectre" else "beast"),
        )
        if target_gem.name in ("Summon Spectre", "Tamed Companion")
        else None
    )
    clean_target_m, clean_target_w1, clean_target_w2 = sanitize_ci_es_bypass_nodes(
        gd,
        cls.start_node_id,
        asc.name,
        entry.ascendancy_nodes,
        entry.main_nodes,
        [] if entry.one_button else entry.weapon_set1_nodes,
        [] if entry.one_button else entry.weapon_set2_nodes,
    )
    ws2_skill_names_low = {
        str(grp["gems"][0]["n"]).strip().lower()
        for grp in (final_skills or ())
        if grp.get("gems") and int(grp.get("ws") or 0) == 2
    }
    if not ws2_skill_names_low:
        clean_target_w1 = []
        clean_target_w2 = []

    stages: list[dict[str, Any]] = []
    prev_skill_name: str | None = None
    prev_nodes_set: set[int] = set()
    prev_stage_spirit_order: list[str] = []
    target_payload_actives: list[GemInfo] = []
    if final_skills and final_skills[0].get("gems"):
        for g_sub_d in final_skills[0]["gems"][1:]:
            g_sub_nm = str(g_sub_d.get("n") or "")
            g_sub_obj = gd.gems_by_name.get(g_sub_nm)
            if g_sub_obj is not None and not g_sub_obj.is_support:
                target_payload_actives.append(g_sub_obj)

    for idx, cp in enumerate(checkpoints):
        is_final = idx == len(checkpoints) - 1
        if is_final:
            stage_lvl = tier_cfg.character_level  # the level this build was priced at
            stage_label = cp.label if len(checkpoints) >= 7 else f"Endgame ({TIER_META.get(budget_name, {}).get('label', budget_name)})"
            stage_gear_tier = tier_cfg.rare_tier
            main_nodes = list(clean_target_m)
            asc_nodes = list(entry.ascendancy_nodes)
            ws1_nodes = list(clean_target_w1)
            ws2_nodes = list(clean_target_w2)
            active_gem = target_gem
            pivoted_from = prev_skill_name if (prev_skill_name and prev_skill_name != active_gem.name) else None
            supports = (
                [g["n"] for g in final_skills[0]["gems"][1:]]
                if (final_skills and final_skills[0].get("gems") and target_payload_actives)
                else list(entry.supports)
            )
            spirit_gems = [
                str(grp["gems"][0]["n"])
                for grp in final_skills[1:]
                if grp.get("gems") and grp.get("role") == "spirit"
            ]
            skill_groups = [
                {
                    "name": grp["gems"][0]["n"],
                    "supports": [g["n"] for g in grp["gems"][1:]],
                    "level": grp["gems"][0].get("l", tier_cfg.gem_level),
                    "quality": grp["gems"][0].get("q", tier_cfg.gem_quality),
                    "role": str(grp.get("role") or ("main" if gi == 0 else "utility")),
                    **({"ws": int(grp["ws"])} if grp.get("ws") in (1, 2) and ws2_nodes else {}),
                }
                for gi, grp in enumerate(final_skills)
                if grp.get("gems")
            ]
            has_ws_swap = bool(ws2_nodes or entry.clear_skill)
            stage_gear_slots = [
                dict(it)
                for it in (endgame_gear_slots or [])
                if has_ws_swap or str(it.get("slot") or "") not in ("Weapon 1 Swap", "Weapon 2 Swap")
            ]
        else:
            stage_lvl = cp.level
            stage_label = cp.label
            stage_gear_tier = cp.gear_tier
            t_unlock_meta = gd.skill_unlock_info(
                target_gem,
                ascendancy_name=asc.name,
                skill_minion_id=entry_sm_id,
                skill_minion_name=entry_sm_name,
            )
            use_anchor = bool(anchor_main_nodes and anchor_level is not None)
            if asc_graph is not None and asc_start is not None and cp.ascendancy_points > 0:
                # If the build's main skill is granted by an Ascendancy notable, route the first Ascendancy points
                # directly to that notable so it unlocks as early as legally possible!
                seed_asc: list[int] = []
                if t_unlock_meta.req_asc_node is not None and t_unlock_meta.req_asc_node in set(entry.ascendancy_nodes):
                    allowed_asc = {asc_start} | {n for n in entry.ascendancy_nodes if n in asc_graph}
                    sub_asc = asc_graph.subgraph(allowed_asc)
                    if asc_start in sub_asc and t_unlock_meta.req_asc_node in sub_asc:
                        try:
                            p_req = [x for x in nx.shortest_path(sub_asc, asc_start, t_unlock_meta.req_asc_node) if x != asc_start]
                            p_cost = sum(1 for x in p_req if not gd.nodes.get(x, {}).get("isMultipleChoiceOption"))
                            if p_cost <= cp.ascendancy_points:
                                seed_asc = p_req
                        except nx.NetworkXNoPath:
                            seed_asc = []
                if use_anchor and anchor_asc_nodes:
                    anc_asc_cost = sum(
                        1 for x in anchor_asc_nodes
                        if not gd.nodes.get(x, {}).get("isMultipleChoiceOption")
                        and not gd.nodes.get(x, {}).get("isAscendancyStart")
                        and not gd.nodes.get(x, {}).get("isFreeAllocate")
                    )
                    if cp.level <= int(anchor_level):
                        bfs_asc = _bfs_connected_prefix(asc_graph, asc_start, list(anchor_asc_nodes), cp.ascendancy_points)
                    else:
                        # Keep 100% of current-level ascendancy nodes and expand outward up to max(cp, current)
                        base_asc = _bfs_connected_prefix(asc_graph, asc_start, list(anchor_asc_nodes), max(cp.ascendancy_points, anc_asc_cost))
                        eff_asc_cap = max(cp.ascendancy_points, anc_asc_cost)
                        full_asc = _bfs_connected_prefix(asc_graph, asc_start, list(entry.ascendancy_nodes), max(8, eff_asc_cap))
                        bfs_asc = list(base_asc)
                        used_a = sum(
                            1 for x in bfs_asc
                            if not gd.nodes.get(x, {}).get("isMultipleChoiceOption")
                            and not gd.nodes.get(x, {}).get("isAscendancyStart")
                            and not gd.nodes.get(x, {}).get("isFreeAllocate")
                        )
                        for n_a in full_asc:
                            if n_a in bfs_asc:
                                continue
                            is_free_a = bool(
                                gd.nodes.get(n_a, {}).get("isMultipleChoiceOption")
                                or gd.nodes.get(n_a, {}).get("isFreeAllocate")
                            )
                            if is_free_a:
                                linked_a = {int(x) for x in (gd.nodes.get(n_a, {}).get("linked") or ())}
                                if linked_a & set(bfs_asc):
                                    bfs_asc.append(n_a)
                                continue
                            if used_a + 1 <= eff_asc_cap:
                                bfs_asc.append(n_a)
                                used_a += 1
                else:
                    bfs_asc = _bfs_connected_prefix(asc_graph, asc_start, list(entry.ascendancy_nodes), cp.ascendancy_points)
                if seed_asc:
                    merged_asc = list(seed_asc)
                    used_pts = sum(1 for x in merged_asc if not gd.nodes.get(x, {}).get("isMultipleChoiceOption"))
                    for n_cand in bfs_asc:
                        if n_cand in merged_asc:
                            continue
                        is_free_opt = bool(gd.nodes.get(n_cand, {}).get("isMultipleChoiceOption"))
                        if is_free_opt:
                            linked_ids = {int(x) for x in (gd.nodes.get(n_cand, {}).get("linked") or ())}
                            if linked_ids & set(merged_asc):
                                merged_asc.append(n_cand)
                            continue
                        if used_pts + 1 <= cp.ascendancy_points:
                            merged_asc.append(n_cand)
                            used_pts += 1
                    asc_nodes = merged_asc
                else:
                    asc_nodes = bfs_asc
            else:
                asc_nodes = []
            stage_main_graph = gd.main_graph_for(entry.ascendancy_name, asc_nodes)
            if use_anchor:
                anc_pool = [n for n in anchor_main_nodes if n != 56349] if cp.level <= 65 else list(anchor_main_nodes)
                if cp.level <= int(anchor_level):
                    main_nodes = _bfs_connected_prefix(stage_main_graph, cls.start_node_id, anc_pool, cp.passive_points)
                else:
                    # Keep 100% of current-level main nodes, then expand outward via BFS into projected Lv 95 nodes!
                    base_main = _bfs_connected_prefix(stage_main_graph, cls.start_node_id, anc_pool, len(anc_pool))
                    eff_pts_cap = max(cp.passive_points, len(base_main))
                    cand_main_pool = (
                        [n for n in clean_target_m if n != 56349]
                        if cp.level <= 65
                        else list(clean_target_m)
                    )
                    allowed_ext = {cls.start_node_id} | {n for n in base_main if n in stage_main_graph} | {n for n in cand_main_pool if n in stage_main_graph}
                    sub_ext = stage_main_graph.subgraph(allowed_ext)
                    main_nodes = list(base_main)
                    vis_ext = {cls.start_node_id} | set(main_nodes)
                    q_ext = [cls.start_node_id, *main_nodes]
                    while q_ext and len(main_nodes) < eff_pts_cap:
                        u_e = q_ext.pop(0)
                        if u_e not in sub_ext:
                            continue
                        for v_e in sub_ext.neighbors(u_e):
                            if v_e not in vis_ext and len(main_nodes) < eff_pts_cap:
                                vis_ext.add(v_e)
                                main_nodes.append(v_e)
                                q_ext.append(v_e)
            else:
                cand_main_pool = (
                    [n for n in clean_target_m if n != 56349]
                    if cp.level <= 65
                    else list(clean_target_m)
                )
                main_nodes = _bfs_connected_prefix(stage_main_graph, cls.start_node_id, cand_main_pool, cp.passive_points)
            ws1_nodes = []
            ws2_nodes = []
            if gd.is_skill_unlocked(
                target_gem,
                cp.max_gem_req_level,
                ascendancy_name=asc.name,
                allocated_asc_nodes=asc_nodes,
                max_asc_points=cp.ascendancy_points,
                skill_minion_id=entry_sm_id,
                skill_minion_name=entry_sm_name,
            ):
                active_gem = target_gem
                stage_carry_cands: list[str] = []
            else:
                cands = _candidate_leveling_skills(
                    gd,
                    cls,
                    target_gem,
                    cp,
                    prev_skill_name=prev_skill_name,
                    ascendancy_name=asc.name,
                    allocated_asc_nodes=asc_nodes,
                    skill_minion_id=entry_sm_id,
                    skill_minion_name=entry_sm_name,
                )
                active_gem = cands[0] if cands else target_gem
                stage_carry_cands = [g.name for g in cands if g.name != target_gem.name][:3]
            pivoted_from = prev_skill_name if (prev_skill_name and prev_skill_name != active_gem.name) else None

            allow_lineage = (
                False
                if cp.gear_tier in ("campaign_early", "campaign_mid", "starter", "ssf")
                else is_lineage_allowed_for_tier(budget_name, cp.level)
            )

            def _is_lineage_gem(gobj: GemInfo) -> bool:
                gtags = {t.lower() for t in gobj.tags}
                return "lineage" in gtags or (gobj.is_support and gobj.tier == 0)

            stage_offense = entry.offense_profile if active_gem.name == target_gem.name else ""
            # Legal supports: prefer endgame supports if compatible, unlocked & non-Lineage for campaign/mid maps
            compat = gd.get_compatible_supports(
                active_gem,
                max_level=cp.level,
                limit=16,
                offense_profile=stage_offense,
                allow_lineage=allow_lineage,
            )
            def _fam(sn: str) -> str:
                return re.sub(r"\s+(?:i|ii|iii|iv|v)$", "", sn.lower()).strip()

            def _fams_for(sobj: GemInfo) -> set[str]:
                return support_family_keys(sobj) | {_fam(sobj.name)}

            _TIER3_EVOLUTION_STEMS: dict[str, str] = {
                "elemental focus": "elemental armament",
                "elemental armament iii": "elemental armament",
                "pure brutality": "brutality",
                "brutality iii": "brutality",
            }
            _FLAT_SPIRIT_AURA_PREFIXES: tuple[str, ...] = (
                "vitality", "clarity", "precision", "cannibalism", "herbalism", "mysticism", "arise",
            )

            stage_lineage_used: set[str] = set()

            def _downtier_support_for_level(raw_name: str, max_lvl: int) -> GemInfo | None:
                resolved = RENAMED_GEMS_1_0.get(raw_name.strip().lower(), raw_name.strip()) if gd.tree_version != "0_5" else raw_name.strip()
                direct = gd.support_gems_by_name.get(resolved) or gd.gems_by_name.get(resolved)
                if (
                    direct is not None
                    and direct.is_support
                    and direct.unlock_level <= max_lvl
                    and (allow_lineage or not _is_lineage_gem(direct))
                ):
                    return direct
                low_r = resolved.lower()
                stem = _TIER3_EVOLUTION_STEMS.get(low_r, _fam(low_r))
                if not stem:
                    return None
                # Search highest unlocked tier down to I / base name
                best_cand: GemInfo | None = None
                for suffix in (" v", " iv", " iii", " ii", " i", ""):
                    probe = f"{stem}{suffix}"
                    for g_cand in gd.support_gems:
                        if g_cand.name.lower() == probe:
                            if g_cand.unlock_level <= max_lvl and (allow_lineage or not _is_lineage_gem(g_cand)):
                                if best_cand is None or (g_cand.unlock_level, g_cand.tier) > (best_cand.unlock_level, best_cand.tier):
                                    best_cand = g_cand
                            break
                return best_cand

            _rage_word_re = re.compile(r"\brage\b", re.IGNORECASE)
            active_tags_early = {t.lower() for t in active_gem.tags}
            stage_has_rage_source = bool(
                active_tags_early & {"melee", "bear"}
                or _rage_word_re.search(active_gem.description or "")
            )
            if not stage_has_rage_source:
                for grp_r in final_skills[1:]:
                    glist_r = grp_r.get("gems") or []
                    for gi_r in glist_r:
                        gn_r = str(gi_r.get("n") or "")
                        go_r = gd.gems_by_name.get(gn_r)
                        if go_r is not None and not go_r.is_support and gd.is_skill_unlocked(
                            go_r,
                            cp.level,
                            ascendancy_name=asc.name,
                            allocated_asc_nodes=asc_nodes,
                            max_asc_points=cp.ascendancy_points,
                        ):
                            if _rage_word_re.search(go_r.name) or _rage_word_re.search(go_r.description or ""):
                                stage_has_rage_source = True
                                break
                    if stage_has_rage_source:
                        break

            main_local_fams: set[str] = set()
            chosen_sups: list[str] = []
            compat_main_names = {s.name for s in compat}
            # Also check full-tier compatible names so down-tiered supports validate against active_gem
            compat_all_fams = {_fam(s.name) for s in gd.get_compatible_supports(
                active_gem, max_level=100, limit=80, offense_profile=stage_offense, allow_lineage=True
            )}

            if active_gem.name == target_gem.name:
                # Preserve required socketed active payload gem(s) on meta-totems (Ancestral Warrior Totem + Sunder,
                # Mortar Cannon + Explosive Grenade, Spell Totem + socketed spell) across intermediate stages too!
                for pay_gem in target_payload_actives:
                    if len(chosen_sups) >= cp.support_slots:
                        break
                    if gd.is_skill_unlocked(
                        pay_gem,
                        cp.level,
                        ascendancy_name=asc.name,
                        allocated_asc_nodes=asc_nodes,
                        max_asc_points=cp.ascendancy_points,
                    ):
                        chosen_sups.append(pay_gem.name)
                    elif "mace" in (active_gem.description or "").lower():
                        for fb_pay_nm in ("Earthquake", "Rolling Slam"):
                            fb_pay = gd.gems_by_name.get(fb_pay_nm)
                            if fb_pay is not None and fb_pay.unlock_level <= cp.level:
                                chosen_sups.append(fb_pay.name)
                                break
                for sname in entry.supports:
                    if len(chosen_sups) >= cp.support_slots:
                        break
                    sobj = _downtier_support_for_level(sname, cp.level)
                    if sobj is None:
                        continue
                    if "rageforged" in sobj.name.lower() and not stage_has_rage_source:
                        continue
                    if not gd.can_support_gem(active_gem, sobj):
                        continue
                    if sobj.name not in compat_main_names and _fam(sobj.name) not in compat_all_fams:
                        continue
                    if _is_lineage_gem(sobj) and sobj.name.lower() in stage_lineage_used:
                        continue
                    sfams = _fams_for(sobj)
                    if sfams & main_local_fams:
                        continue
                    chosen_sups.append(sobj.name)
                    main_local_fams.update(sfams)
                    if _is_lineage_gem(sobj):
                        stage_lineage_used.add(sobj.name.lower())
            active_desc_l = (active_gem.description or "").lower()
            is_dot_stage_skill = (
                stage_offense in ("chaos_dot", "poison")
                or bool(active_tags_early & {"ignite", "poison", "bleed", "chaos", "damageovertime"})
                or ("damage over time" in active_desc_l)
                or (stage_offense == "bleed" and ("bleed" in active_desc_l or "bleeding" in active_desc_l))
            )
            _pure_dot_sup_prefixes = ("swift affliction", "deadly poison", "bursting plague", "lacerate")
            for s in compat:
                if len(chosen_sups) >= cp.support_slots:
                    break
                if not is_dot_stage_skill and s.name.lower().startswith(_pure_dot_sup_prefixes):
                    continue
                if "rageforged" in s.name.lower() and not stage_has_rage_source:
                    continue
                if _is_lineage_gem(s) and s.name.lower() in stage_lineage_used:
                    continue
                sfams = _fams_for(s)
                if sfams & main_local_fams:
                    continue
                chosen_sups.append(s.name)
                main_local_fams.update(sfams)
                if _is_lineage_gem(s):
                    stage_lineage_used.add(s.name.lower())
            supports = chosen_sups

            # Synthesize level-appropriate stage gear & PoE2 Trade search links first so weapon_type drives innate/spirit skills
            stg_def_override = entry.defense_profile or None
            if 56349 not in main_nodes and stg_def_override in ("ci_es", "ci_evasion_es"):
                stg_def_override = "es_hybrid"
            stage_gear_plan = synthesize_gear_plan(
                gd,
                active_gem,
                tier_name=cp.gear_tier,
                char_level=cp.level,
                economy=econ,
                max_divines=(25.0 if cp.gear_tier == "mid" else 0.0),
                ascendancy_name=asc.name,
                defense_profile_override=stg_def_override,
                offense_profile_override=entry.offense_profile or None,
                empty_offhand=bool(getattr(entry, "empty_offhand", False)) if cp.level >= 88 else False,
                giants_blood_shield=bool(getattr(entry, "giants_blood_shield", False)) if cp.gear_tier == "mid" else False,
                dual_wield=bool(getattr(entry, "dual_wield", False)) if cp.gear_tier == "mid" else False,
                stat_axis=str(getattr(entry, "stat_axis", "") or "").strip().lower() if cp.gear_tier == "mid" else "",
                force_smith_masterwork=any(
                    "smith's masterwork" in str(gd.nodes.get(n, {}).get("name", "")).lower()
                    for n in asc_nodes
                ),
            )
            if cp.gear_tier == "mid" and entry.equipped_uniques:
                mid_uniques_stg: list[dict[str, Any]] = []
                run_div_stg = 0.0
                for u_rec_s in entry.equipped_uniques:
                    u_d = float(u_rec_s.get("divines", 0.0) or 0.0)
                    if u_d <= 16.0 and run_div_stg + u_d <= 22.0:
                        mid_uniques_stg.append(u_rec_s)
                        run_div_stg += u_d
                if mid_uniques_stg:
                    stage_gear_plan = _apply_saved_uniques(
                        gd, stage_gear_plan, mid_uniques_stg, main_skill=active_gem.name, tier_name="mid_game"
                    )
            stage_gear_plan.items = cap_charms_to_belt(stage_gear_plan.items, cp.level)
            stage_wtype = str(stage_gear_plan.weapon_type or "")

            # Progressively unlock Spirit (Freythorn +30 Spirit at Lv 11+, +100 on Sceptre), Innate, Combo & Utility groups
            sceptre_bonus = 100 if stage_wtype == "Sceptre" else 0
            stage_max_spirit = (
                (30 + sceptre_bonus)
                if cp.level < 35
                else ((60 + sceptre_bonus) if cp.level < 62 else (max(100, 100 + sceptre_bonus) if cp.level < 80 else 190))
            )
            used_spirit = active_gem.spirit_cost if active_gem.spirit_cost > 0 else 0
            # In PoE2, every Uncut Skill Gem and Uncut Spirit Gem has 2 support sockets (3-Link) natively from Act 1!
            active_tags_low = {t.lower() for t in active_gem.tags}
            is_trap_or_minion_stage = (
                stage_wtype in ("TrapTool", "Trap")
                or "trap" in active_tags_low
                or "minion" in active_tags_low
            )
            active_sec_sup_cap = 2 if cp.level < 45 else (3 if cp.level < 80 else 4)
            herald_spirit_sup_cap = 2 if cp.level < 45 else (3 if cp.level < 80 else 4)
            util_sup_cap = 1 if cp.level < 32 else (2 if cp.level < 65 else 3)
            max_non_spirit_sec = (3 if is_trap_or_minion_stage else 2) if cp.level < 32 else (3 if cp.level < 45 else 99)

            st_creates_minion = gd.skill_type_map.get("CreatesMinion")
            st_buff = gd.skill_type_map.get("Buff")
            st_offering = gd.skill_type_map.get("Offering")

            def _is_damaging_spirit_or_minion_army(g_obj: GemInfo | None) -> bool:
                if g_obj is None:
                    return False
                gt = {t.lower() for t in g_obj.tags}
                if "herald" in gt:
                    return True
                if "minion" in gt and g_obj.spirit_cost > 0:
                    if "buff" in gt:
                        return False
                    if st_buff and st_buff in g_obj.skill_types:
                        return False
                    if st_offering and st_offering in g_obj.skill_types:
                        return False
                    if st_creates_minion and st_creates_minion not in g_obj.skill_types:
                        return False
                    return True
                return False

            def _is_flat_spirit_aura_sup(sn: str) -> bool:
                sl = sn.strip().lower()
                return any(sl == p or sl.startswith(p + " ") for p in _FLAT_SPIRIT_AURA_PREFIXES)

            def _pick_sec_supports(
                sec_gem: GemInfo | None,
                cap: int,
                preferred: list[str] | None = None,
                role_hint: str = "utility",
                spare_spirit: int = 0,
            ) -> list[str]:
                if cap <= 0 or sec_gem is None or sec_gem.is_support:
                    return []
                nonlocal used_spirit
                sec_low = sec_gem.name.lower()
                sec_tags = {t.lower() for t in sec_gem.tags} | get_skill_profile(gd, sec_gem).effective_element_tags(sec_gem)
                is_herald_or_dmg_spirit = _is_damaging_spirit_or_minion_army(sec_gem)
                is_passive_buff_spirit = (role_hint == "spirit" or sec_gem.spirit_cost > 0) and not is_herald_or_dmg_spirit
                is_offering_skill = bool(st_offering and st_offering in sec_gem.skill_types) or "offering" in sec_low
                is_pure_util_button = (
                    role_hint in ("curse", "mark", "empower")
                    or is_offering_skill
                    or bool(sec_tags & {"curse", "mark", "guard", "banner"})
                    or ("buff" in sec_tags and "herald" not in sec_tags and not bool(sec_tags & {"attack"}))
                    or (role_hint == "utility" and not bool(sec_tags & {"attack", "spell", "minion", "totem", "trap"}))
                )
                is_ele_primer = sec_low in _ALL_SECONDARY_ELE_AILMENT_ENABLERS

                local_fams: set[str] = set()
                out_s: list[str] = []

                # Non-damaging Spirit buffs & pure utility buttons: ONLY attach authentic role-matched utility supports,
                # NEVER generic attack/spell hit DPS filler supports (Rapid Attacks I, Direstrike I, Concentrated Area)!
                if is_passive_buff_spirit or is_pure_util_button:
                    role_prefs: list[tuple[str, int]] = []
                    for pn in (preferred or []):
                        est_sp = 20 if _is_flat_spirit_aura_sup(pn) else 0
                        role_prefs.append((pn, est_sp))
                    if is_passive_buff_spirit:
                        for sp_sup_name, sp_extra in SPIRIT_SUPPORT_MAP.get(sec_low, []):
                            role_prefs.append((sp_sup_name, sp_extra))
                        if "duration" in sec_tags:
                            role_prefs.append(("Prolonged Duration II", 0))
                        if "area" in sec_tags or "aura" in sec_tags:
                            role_prefs.append(("Magnified Area II", 0))
                    elif "curse" in sec_tags or role_hint == "curse":
                        for cs_n in ("Heightened Curse", "Focused Curse", "Hex Bloom", "Cursed Ground", "Magnified Area II", "Prolonged Duration II"):
                            role_prefs.append((cs_n, 0))
                    elif "mark" in sec_tags or role_hint == "mark":
                        for mk_n in ("Prolonged Duration II", "Cooldown Recovery II", "Inspiration"):
                            role_prefs.append((mk_n, 0))
                    else:
                        for ut_n in ("Prolonged Duration II", "Magnified Area II", "Cooldown Recovery II", "Inspiration"):
                            role_prefs.append((ut_n, 0))

                    rem_sp = max(0, spare_spirit)
                    for raw_sn, extra_sp in role_prefs:
                        if len(out_s) >= cap:
                            break
                        sobj = _downtier_support_for_level(raw_sn, cp.level)
                        if sobj is None:
                            continue
                        if not gd.can_support_gem(sec_gem, sobj):
                            continue
                        if "concentrated area" in sobj.name.lower():
                            continue
                        # Scale down flat Spirit cost for Tier-I aura supports (~half of Tier-II)
                        eff_extra = (extra_sp // 2 if sobj.name.endswith(" I") and extra_sp >= 20 else extra_sp) if is_passive_buff_spirit else 0
                        if is_passive_buff_spirit and (_is_flat_spirit_aura_sup(sobj.name) or eff_extra > 0):
                            req_sp = max(10, eff_extra)
                            if req_sp > rem_sp:
                                continue
                        if _is_lineage_gem(sobj) and sobj.name.lower() in stage_lineage_used:
                            continue
                        sfams = _fams_for(sobj)
                        if sfams & local_fams:
                            continue
                        out_s.append(sobj.name)
                        local_fams.update(sfams)
                        if _is_lineage_gem(sobj):
                            stage_lineage_used.add(sobj.name.lower())
                        if is_passive_buff_spirit and (_is_flat_spirit_aura_sup(sobj.name) or eff_extra > 0):
                            req_sp = max(10, eff_extra)
                            rem_sp -= req_sp
                            used_spirit += req_sp
                    return out_s

                # Damaging Heralds, Combo primers, Co-DPS, and Innate weapon skills: full 3-Link+ support selection
                sec_off = entry.offense_profile if sec_gem.name == target_gem.name else ""
                sec_compat = gd.get_compatible_supports(
                    sec_gem,
                    max_level=cp.level,
                    limit=24,
                    offense_profile=sec_off,
                    allow_lineage=allow_lineage,
                )
                compat_names = {s.name for s in sec_compat}
                compat_fams = {_fam(s.name) for s in gd.get_compatible_supports(
                    sec_gem, max_level=100, limit=80, offense_profile=sec_off, allow_lineage=True
                )}

                from poe2_engine.official_credit import allowed as _oc_se_allowed
                _allow_ib_se = _oc_se_allowed("ice_bite_linked_freeze_buff", "", actor="Ice Bite II", source="site_exporter")
                seed_prefs: list[str] = list(preferred or [])
                if is_herald_or_dmg_spirit:
                    if sec_low == "herald of ice":
                        if _allow_ib_se:
                            seed_prefs.append("Ice Bite II")
                        seed_prefs.extend(["Elemental Armament II", "Cold Attunement", "Magnified Area II", "Culling Strike II"])
                    elif sec_low == "herald of thunder":
                        seed_prefs.extend(["Elemental Armament II", "Lightning Attunement", "Magnified Area II", "Culling Strike II"])
                    elif sec_low == "herald of ash":
                        seed_prefs.extend(["Magnified Area II", "Fire Attunement"])
                    elif sec_low == "herald of blood":
                        seed_prefs.extend(["Magnified Area II", "Brutality II", "Heft"])
                    else:
                        seed_prefs.extend([sn for sn, sp_c in SPIRIT_SUPPORT_MAP.get(sec_low, []) if sp_c == 0])
                elif is_ele_primer:
                    if sec_low in _SECONDARY_FREEZE_ENABLERS:
                        seed_prefs.extend(["Glaciation II", "Cold Attunement", "Elemental Armament II", "Double Barrel II", "Magnified Area II"])
                        if _allow_ib_se:
                            seed_prefs.insert(0, "Ice Bite II")
                    elif sec_low in _SECONDARY_SHOCK_ENABLERS:
                        seed_prefs.extend(["Lightning Exposure", "Conduction II", "Lightning Attunement", "Elemental Armament II", "Magnified Area II"])
                    elif sec_low in _SECONDARY_IGNITE_ENABLERS:
                        seed_prefs.extend(["Fire Exposure", "Ignite II", "Fire Attunement", "Magnified Area II"])

                for raw_sn in seed_prefs:
                    if len(out_s) >= cap:
                        break
                    sobj = _downtier_support_for_level(raw_sn, cp.level)
                    if sobj is None:
                        continue
                    slow = sobj.name.lower()
                    if "rageforged" in slow and not stage_has_rage_source:
                        continue
                    if not gd.can_support_gem(sec_gem, sobj):
                        continue
                    if (is_ele_primer or sec_low == "herald of ice") and slow in _NO_ELE_AILMENT_SUPPORTS:
                        continue
                    if is_herald_or_dmg_spirit and _is_flat_spirit_aura_sup(sobj.name):
                        continue
                    if sobj.name not in compat_names and _fam(sobj.name) not in compat_fams:
                        continue
                    if _is_lineage_gem(sobj) and slow in stage_lineage_used:
                        continue
                    sfams = _fams_for(sobj)
                    if sfams & local_fams:
                        continue
                    out_s.append(sobj.name)
                    local_fams.update(sfams)
                    if _is_lineage_gem(sobj):
                        stage_lineage_used.add(slow)

                for s in sec_compat:
                    if len(out_s) >= cap:
                        break
                    slow = s.name.lower()
                    if "rageforged" in slow and not stage_has_rage_source:
                        continue
                    if (is_ele_primer or sec_low == "herald of ice") and slow in _NO_ELE_AILMENT_SUPPORTS:
                        continue
                    if is_herald_or_dmg_spirit and _is_flat_spirit_aura_sup(s.name):
                        continue
                    if _is_lineage_gem(s) and slow in stage_lineage_used:
                        continue
                    sfams = _fams_for(s)
                    if sfams & local_fams:
                        continue
                    out_s.append(s.name)
                    local_fams.update(sfams)
                    if _is_lineage_gem(s):
                        stage_lineage_used.add(slow)
                return out_s

            skill_groups: list[dict[str, Any]] = [
                {
                    "name": active_gem.name,
                    "supports": supports,
                    "level": cp.gem_level,
                    "quality": 0,
                    "role": "main",
                    "unlockLevel": gd.skill_unlock_info(active_gem, ascendancy_name=asc.name).min_level,
                }
            ]
            spirit_gems: list[str] = []
            seen_group_names: set[str] = {active_gem.name.lower()}
            non_spirit_sec_cnt = 0
            early_clear_sec_cnt = 0

            # Attach free innate weapon skill during early campaign (Acts 1-2, plus Act 3 for Traps & Sceptre Warriors)
            keep_innate = cp.level <= 32 or (cp.level <= 45 and (stage_wtype in ("TrapTool", "Trap", "Sceptre") or "trap" in active_tags_low))
            if keep_innate:
                innate_gem = _resolve_stage_innate_skill(gd, active_gem, stage_wtype, stage_gear_plan=stage_gear_plan)
                if innate_gem is not None and innate_gem.name.lower() not in seen_group_names:
                    pref_in = ["Rearm I"] if "trap" in {t.lower() for t in innate_gem.tags} else None
                    innate_sups = _pick_sec_supports(
                        innate_gem,
                        1 if cp.level < 28 else min(2, active_sec_sup_cap),
                        preferred=pref_in,
                        role_hint="innate",
                    )
                    skill_groups.append({
                        "name": innate_gem.name,
                        "supports": innate_sups,
                        "level": cp.gem_level,
                        "quality": 0,
                        "role": "innate",
                        "innate": True,
                        "unlockLevel": 1,
                    })
                    seen_group_names.add(innate_gem.name.lower())

            # For Minion builds in Act 1 (Stage 1, Lv 1-14) or Jagged Ground totems (Shockwave Totem Stages 1-3),
            # seed mandatory setup/clear companion skills BEFORE utility/curses so warcries/offerings never crowd them out!
            active_desc_low = (active_gem.description or "").lower()
            needs_jagged_ground_partner = (
                "jagged ground" in active_desc_low and "cannot create jagged ground" in active_desc_low
            )
            needs_endurance_generator = (
                not bool(entry.one_button)
                and "consume" in active_desc_low
                and "endurance charge" in active_desc_low
                and any("mace" in w.lower() for w in (active_gem.weapon_types or ()))
            )
            is_trap_stage = stage_wtype in ("TrapTool", "Trap") or "trap" in active_tags_low
            is_minion_act1 = "minion" in active_tags_low and (
                cp.level <= 16
                or (active_gem.name.strip().lower() == "skeletal sniper" and not bool(entry.one_button) and cp.level <= 45)
            )
            if needs_jagged_ground_partner:
                eq_gem = gd.gems_by_name.get("Earthquake")
                if (
                    eq_gem is not None
                    and eq_gem.name.lower() not in seen_group_names
                    and eq_gem.unlock_level <= cp.level
                    and _weapon_matches_gem(stage_wtype, eq_gem.weapon_types)
                ):
                    eq_sups = _pick_sec_supports(
                        eq_gem,
                        active_sec_sup_cap,
                        preferred=["Magnified Area II", "Fist of War II"],
                        role_hint="combo",
                    )
                    skill_groups.append({
                        "name": eq_gem.name,
                        "supports": eq_sups,
                        "level": cp.gem_level,
                        "quality": 0,
                        "role": "combo",
                        "unlockLevel": gd.skill_unlock_info(eq_gem, ascendancy_name=asc.name).min_level,
                    })
                    seen_group_names.add(eq_gem.name.lower())
                    non_spirit_sec_cnt += 1
                    early_clear_sec_cnt += 1
            elif is_minion_act1:
                for comp_gem in _resolve_early_stage_companions(gd, active_gem, stage_wtype, cp.level):
                    if non_spirit_sec_cnt >= 2 or comp_gem.name.lower() in seen_group_names:
                        continue
                    pref_comp = (
                        ["Magnified Area I"]
                        if comp_gem.name in ("Flame Wall", "Contagion", "Rolling Magma")
                        else ["Concentrated Area", "Controlled Destruction"]
                    )
                    comp_sups = _pick_sec_supports(
                        comp_gem,
                        1 if comp_gem.name in ("Flame Wall", "Contagion") else active_sec_sup_cap,
                        preferred=pref_comp,
                        role_hint="combo",
                    )
                    skill_groups.append({
                        "name": comp_gem.name,
                        "supports": comp_sups,
                        "level": cp.gem_level,
                        "quality": 0,
                        "role": "combo",
                        "unlockLevel": gd.skill_unlock_info(comp_gem, ascendancy_name=asc.name).min_level,
                    })
                    seen_group_names.add(comp_gem.name.lower())
                    non_spirit_sec_cnt += 1
                    early_clear_sec_cnt += 1

            ordered_sec_groups = list(final_skills[1:])
            prev_stage_spirit_idx = {sn: si for si, sn in enumerate(prev_stage_spirit_order)}
            is_non_hc_early = cp.level < 45 and normalize_playstyle(getattr(entry, "playstyle", "balanced")) != "hardcore"

            def _stage_grp_priority(idx_g: tuple[int, dict[str, Any]]) -> tuple[int, int, int, int, int]:
                orig_i, g_d = idx_g
                gl = g_d.get("gems") or []
                gn = str(gl[0].get("n") or "") if gl else ""
                gn_low = gn.strip().lower()
                g_obj = gd.gems_by_name.get(gn)
                r_str = str(g_d.get("role") or "utility")
                is_sp = r_str == "spirit" or (g_obj is not None and g_obj.spirit_cost > 0)
                if not is_sp:
                    return (0 if r_str in ("combo", "co_dps") else 2, 0, 0, 0, orig_i)
                g_t = {t.lower() for t in g_obj.tags} if g_obj is not None else set()
                is_herald_or_min = ("herald" in g_t) or ("minion" in g_t)
                unlock_lvl = gd.skill_unlock_info(g_obj, ascendancy_name=asc.name).min_level if g_obj is not None else 1
                # Monotonic Spirit order: any Spirit buff already active in an earlier stage keeps priority
                # so a higher-level buff never temporarily evicts it at S6 only to re-add it at S7.
                return (
                    1 if (is_non_hc_early and is_herald_or_min) else (1 if gn_low in prev_stage_spirit_idx else 3),
                    0 if gn_low in prev_stage_spirit_idx else 1,
                    prev_stage_spirit_idx.get(gn_low, 999),
                    unlock_lvl,
                    orig_i,
                )

            ordered_sec_groups = [g_d for _, g_d in sorted(enumerate(ordered_sec_groups), key=_stage_grp_priority)]

            for grp in ordered_sec_groups:
                glist = grp.get("gems") or []
                if not glist:
                    continue
                role = str(grp.get("role") or "utility")
                # Weapon Set 2 clear skill activates progressively from Act 2+ once unlocked
                if role == "clear" and cp.level < 20:
                    continue
                pname = str(glist[0].get("n") or "")
                if not pname or pname.lower() in seen_group_names:
                    continue
                pg = gd.active_gems_by_name.get(pname) or gd.gems_by_name.get(pname)
                if (pg is not None and pg.is_support) or (pg is None and gd.support_gems_by_name.get(pname) is not None):
                    continue
                if pg is not None:
                    if not gd.is_skill_unlocked(
                        pg,
                        cp.level,
                        ascendancy_name=asc.name,
                        allocated_asc_nodes=asc_nodes,
                        max_asc_points=cp.ascendancy_points,
                    ):
                        continue
                    if pg.tier == 0:
                        if pname.strip().lower() == "sigil of power":
                            w1_stage_raw = next(
                                (str(it.get("raw", "")) for it in (stage_gear_plan.items or ()) if str(it.get("slot", "")) == "Weapon 1"),
                                "",
                            )
                            if "chiming staff" not in w1_stage_raw.lower():
                                continue
                        pg_info = gd.skill_unlock_info(pg, ascendancy_name=asc.name)
                        # Unmatched tier-0 triggered/item proc skills without an ascendancy/base/bound source wait for endgame
                        if pg_info.label == "Innate" and pg_info.min_level <= 1:
                            idx_t0 = gd._ensure_tier0_unlock_index()
                            if pname.strip().lower() not in idx_t0["base"]:
                                if cp.level < 65:
                                    continue
                if pg is not None and not _weapon_matches_gem(stage_wtype, pg.weapon_types):
                    continue
                is_spirit_grp = role == "spirit" or (pg is not None and pg.spirit_cost > 0)
                if is_spirit_grp:
                    sp_cost = pg.spirit_cost if pg is not None else 30
                    if used_spirit + sp_cost > stage_max_spirit:
                        continue
                    used_spirit += sp_cost
                    spirit_gems.append(pname)
                elif role == "combo":
                    if active_gem.name != target_gem.name or non_spirit_sec_cnt >= max_non_spirit_sec:
                        continue
                    non_spirit_sec_cnt += 1
                elif role == "trigger":
                    if cp.level < 45:
                        continue
                    non_spirit_sec_cnt += 1
                elif role == "clear":
                    pass
                else:
                    if non_spirit_sec_cnt >= max_non_spirit_sec:
                        continue
                    non_spirit_sec_cnt += 1

                payload_actives: list[str] = []
                pref_sups: list[str] = []
                for sg_item in glist[1:]:
                    sn_sub = str(sg_item.get("n") or "")
                    if not sn_sub:
                        continue
                    g_sub = gd.gems_by_name.get(sn_sub)
                    if g_sub is not None and not g_sub.is_support:
                        if gd.is_skill_unlocked(
                            g_sub,
                            cp.level,
                            ascendancy_name=asc.name,
                            allocated_asc_nodes=asc_nodes,
                            max_asc_points=cp.ascendancy_points,
                        ):
                            payload_actives.append(sn_sub)
                    else:
                        pref_sups.append(sn_sub)
                # Meta containers (Blasphemy, Hand of Chayula, Weaver's Trap) cannot run empty without an unlocked active payload gem!
                if pname.strip().lower() in ("blasphemy", "hand of chayula", "weaver's trap") and not payload_actives:
                    if is_spirit_grp:
                        used_spirit -= (pg.spirit_cost if pg is not None else 30)
                        if spirit_gems and spirit_gems[-1] == pname:
                            spirit_gems.pop()
                    else:
                        non_spirit_sec_cnt = max(0, non_spirit_sec_cnt - 1)
                    continue
                pg_unlock_lvl = gd.skill_unlock_info(pg, ascendancy_name=asc.name).min_level if pg is not None else 1
                if not is_spirit_grp and role in ("combo", "co_dps"):
                    early_clear_sec_cnt += 1
                if is_spirit_grp:
                    is_herald_sp = _is_damaging_spirit_or_minion_army(pg)
                    cap_here = herald_spirit_sup_cap if is_herald_sp else util_sup_cap
                elif role in ("combo", "co_dps", "trigger"):
                    cap_here = active_sec_sup_cap
                else:
                    cap_here = util_sup_cap
                sec_sups = [
                    *payload_actives,
                    *_pick_sec_supports(
                        pg,
                        max(0, cap_here - len(payload_actives)),
                        preferred=pref_sups,
                        role_hint="spirit" if is_spirit_grp else role,
                        spare_spirit=max(0, stage_max_spirit - used_spirit),
                    ),
                ]

                skill_groups.append({
                    "name": pname,
                    "supports": sec_sups,
                    "level": cp.gem_level,
                    "quality": 0,
                    "role": "spirit" if is_spirit_grp else role,
                    "unlockLevel": pg_unlock_lvl,
                })
                seen_group_names.add(pname.lower())

            # Fill early Act 1-3 companion/setup active skill(s) when endgame secondary skills unlock at higher levels
            min_early_companions = (
                2
                if ((is_trap_stage or is_minion_act1 or needs_jagged_ground_partner) and cp.level <= 32)
                else (
                    1
                    if (cp.level <= 32 or (cp.level <= 45 and (needs_jagged_ground_partner or active_gem.name != target_gem.name)))
                    else 0
                )
            )
            if early_clear_sec_cnt < min_early_companions and non_spirit_sec_cnt < max_non_spirit_sec:
                for comp_gem in _resolve_early_stage_companions(gd, active_gem, stage_wtype, cp.level):
                    if early_clear_sec_cnt >= min_early_companions or non_spirit_sec_cnt >= max_non_spirit_sec:
                        break
                    if comp_gem.name.lower() in seen_group_names:
                        continue
                    comp_sups = _pick_sec_supports(comp_gem, active_sec_sup_cap, role_hint="combo")
                    skill_groups.append({
                        "name": comp_gem.name,
                        "supports": comp_sups,
                        "level": cp.gem_level,
                        "quality": 0,
                        "role": "combo",
                        "unlockLevel": gd.skill_unlock_info(comp_gem, ascendancy_name=asc.name).min_level,
                    })
                    seen_group_names.add(comp_gem.name.lower())
                    non_spirit_sec_cnt += 1
                    early_clear_sec_cnt += 1

            # Ensure Endurance-charge-consuming Mace skills (e.g. Ancestral Warrior Totem at Lv 65/80) have an active
            # Endurance Charge generator (Boneshatter + Enduring Impact) even on archives trained prior to charge-gen wiring
            if needs_endurance_generator and "boneshatter" not in seen_group_names:
                bs_gem = gd.gems_by_name.get("Boneshatter")
                if bs_gem is not None and _weapon_matches_gem(stage_wtype, bs_gem.weapon_types):
                    bs_sups = _pick_sec_supports(
                        bs_gem,
                        active_sec_sup_cap,
                        preferred=["Enduring Impact II", "Overpower", "Impact Shockwave"],
                        role_hint="combo",
                    )
                    skill_groups.append({
                        "name": bs_gem.name,
                        "supports": bs_sups,
                        "level": cp.gem_level,
                        "quality": 0,
                        "role": "combo",
                        "unlockLevel": gd.skill_unlock_info(bs_gem, ascendancy_name=asc.name).min_level,
                    })
                    seen_group_names.add(bs_gem.name.lower())
                    non_spirit_sec_cnt += 1

            # Fill Freythorn Act 1/2 30-Spirit buff when endgame Spirit buffs haven't unlocked yet
            if not spirit_gems and stage_max_spirit - used_spirit >= 30:
                fb_sp = _resolve_early_stage_spirit_fallback(
                    gd,
                    active_gem,
                    stage_wtype,
                    cp.level,
                    stage_max_spirit - used_spirit,
                    offense_profile=entry.offense_profile or "",
                )
                if fb_sp is not None and fb_sp.name.lower() not in seen_group_names:
                    used_spirit += fb_sp.spirit_cost
                    spirit_gems.append(fb_sp.name)
                    fb_cap = herald_spirit_sup_cap if _is_damaging_spirit_or_minion_army(fb_sp) else util_sup_cap
                    skill_groups.append({
                        "name": fb_sp.name,
                        "supports": _pick_sec_supports(
                            fb_sp,
                            fb_cap,
                            role_hint="spirit",
                            spare_spirit=max(0, stage_max_spirit - used_spirit),
                        ),
                        "level": cp.gem_level,
                        "quality": 0,
                        "role": "spirit",
                        "unlockLevel": max(11, gd.skill_unlock_info(fb_sp, ascendancy_name=asc.name).min_level),
                    })
                    seen_group_names.add(fb_sp.name.lower())

            for sp_active in spirit_gems:
                sp_active_low = sp_active.strip().lower()
                if sp_active_low and sp_active_low not in prev_stage_spirit_order:
                    prev_stage_spirit_order.append(sp_active_low)

            raw_stage_slots = [
                _parse_item_summary(str(it.get("raw", "")), str(it.get("slot", "")))
                for it in stage_gear_plan.items
                if str(it.get("slot", "")) not in ("Weapon 1 Swap", "Weapon 2 Swap")
            ]
            if stage_gear_plan.jewel_raw:
                raw_stage_slots.append(_parse_item_summary(stage_gear_plan.jewel_raw, "Jewel"))
            stage_gear_slots = _attach_trade_links(
                raw_stage_slots,
                gd=gd,
                max_level=cp.level,
                stage_tier=cp.gear_tier,
                drop_swaps=True,
            )
            ws1_nodes, ws2_nodes = _slice_stage_weapon_sets(
                gd,
                cls,
                asc.name,
                asc_nodes,
                main_nodes,
                clean_target_w1,
                clean_target_w2,
                stage_lvl,
                skill_groups,
                ws2_skill_names_low,
            )
            if ws2_nodes:
                for sgi, sgrp in enumerate(skill_groups):
                    if sgi == 0:
                        sgrp["ws"] = 1
                    elif str(sgrp.get("name") or "").strip().lower() in ws2_skill_names_low:
                        sgrp["ws"] = 2

        all_stage_nodes = list(dict.fromkeys([*main_nodes, *ws2_nodes, *asc_nodes]))
        new_main_nodes = [n for n in main_nodes if n not in prev_nodes_set]
        respec_cnt = len(prev_nodes_set - set(main_nodes)) if prev_nodes_set else 0
        prev_nodes_set.update(main_nodes)
        prev_skill_name = active_gem.name

        keystones = [
            str(gd.nodes[nid]["name"])
            for nid in all_stage_nodes
            if gd.nodes.get(nid, {}).get("isKeystone")
        ]
        asc_notables = [
            str(gd.nodes[nid]["name"])
            for nid in asc_nodes
            if gd.nodes.get(nid, {}).get("isNotable")
        ]

        if is_final and not bool(entry.one_button):
            fin_desc_low = (active_gem.description or "").lower()
            if (
                "consume" in fin_desc_low
                and "endurance charge" in fin_desc_low
                and any("mace" in w.lower() for w in (active_gem.weapon_types or ()))
                and not any(str(g.get("name") or "").lower() == "boneshatter" for g in skill_groups)
            ):
                skill_groups.append({
                    "name": "Boneshatter",
                    "supports": ["Enduring Impact II", "Overpower", "Impact Shockwave"],
                    "level": tier_cfg.gem_level,
                    "quality": 0,
                    "role": "combo",
                })

        active_unlock_meta = gd.skill_unlock_info(
            active_gem,
            ascendancy_name=asc.name,
            skill_minion_id=(entry_sm_id if active_gem.name == target_gem.name else ""),
            skill_minion_name=(entry_sm_name if active_gem.name == target_gem.name else ""),
        )
        play_tip = _build_stage_play_tip(
            gd,
            active_gem,
            skill_groups,
            pivoted_from,
            stage_lvl,
            target_gem=target_gem,
            cap_minion=entry_cap_minion,
        )
        stages.append({
            "stage": idx + 1,
            "level": stage_lvl,
            "label": stage_label,
            "gearTier": stage_gear_tier,
            "skill": active_gem.name,
            "uncutTier": active_gem.tier,
            "unlockLabel": active_unlock_meta.label,
            "pivotedFrom": pivoted_from,
            "playTip": play_tip,
            "supports": supports,
            "spiritGems": spirit_gems,
            "passiveCount": len(main_nodes),
            "ascPoints": len(asc_nodes),
            "newNodesCount": len(new_main_nodes),
            "respecs": respec_cnt,
            "keystones": keystones,
            "ascNotables": asc_notables,
            "nodes": all_stage_nodes,
            "ws1": ws1_nodes,
            "ws2": ws2_nodes,
            "skillGroups": skill_groups,
            "gearSlots": stage_gear_slots,
            **(
                {"_carryCandidates": stage_carry_cands}
                if (not is_final and locals().get("stage_carry_cands"))
                else {}
            ),
        })
    return stages


def _radar_scores(entry: ArchiveEntry, eval_stats: dict[str, Any] | None) -> dict[str, float]:
    """Compute honest 0-100 5-axis radar ratings (Bossing, Map Clear, Tankiness, Sustain, Value)."""
    boss = min(100.0, max(0.0, float(entry.sim_bosser)))
    clear = min(100.0, max(0.0, float(entry.sim_mapper)))
    tank = min(100.0, max(0.0, float(entry.sim_tank)))

    mana_part = min(1.0, max(0.0, float(entry.mana_uptime))) * 55.0
    surv_part = min(1.0, max(0.0, float(entry.map_survival_rate))) * 25.0
    if eval_stats:
        rec = (
            max(0.0, float(eval_stats.get("life_regen", 0.0)))
            + max(0.0, float(eval_stats.get("es_regen", 0.0)))
            + max(0.0, float(eval_stats.get("life_leech", 0.0)))
            + max(0.0, float(eval_stats.get("mana_leech", 0.0)))
            + max(0.0, float(eval_stats.get("es_recharge", 0.0))) * 0.25
        )
        rec_part = min(20.0, math.log10(1.0 + rec / 80.0) * 14.0)
    else:
        rec_part = min(20.0, max(0.0, float(entry.pob_score) * 0.35))
    sustain = min(100.0, max(0.0, mana_part + surv_part + rec_part))

    raw_val = max(0.0, float(entry.fitness)) / math.log2(2.0 + max(0.0, float(entry.estimated_divines)))
    value = min(100.0, max(0.0, raw_val * 1.85))

    return {
        "bossing": round(boss, 1),
        "clear": round(clear, 1),
        "tank": round(tank, 1),
        "sustain": round(sustain, 1),
        "value": round(value, 1),
    }


def _assign_niche_badges(entries: list[tuple[str, ArchiveEntry, float]]) -> dict[str, list[str]]:
    """Assign category winner badges across the current view's entries."""
    if not entries:
        return {}
    badges: dict[str, list[str]] = {}
    metrics: list[tuple[str, Callable[[ArchiveEntry, float], float]]] = [
        ("Top All-Rounder", lambda e, vs: vs),
        ("Top Bosser", lambda e, _vs: e.sim_bosser),
        ("Top Mapper", lambda e, _vs: e.sim_mapper),
        ("Tankiest", lambda e, _vs: e.sim_tank),
        ("Best Value", lambda e, vs: vs / math.log2(2.0 + max(0.0, e.estimated_divines))),
    ]
    for label, fn in metrics:
        best_id = max(entries, key=lambda item: fn(item[1], item[2]))[0]
        badges.setdefault(best_id, []).append(label)
    return badges


def _enforce_non_negative_spirit(
    worker: PoBWorker,
    spec: dict[str, Any],
    ev_cur: Any,
    gd: GameData,
) -> Any:
    """Trim Spirit-inflating supports (and excess Spirit buffs if needed) so spirit_unreserved >= 0."""
    if not (ev_cur and ev_cur.ok) or ev_cur.stats.spirit_unreserved >= -1e-4:
        return ev_cur
    skills = spec.get("skills")
    if not isinstance(skills, list) or not skills:
        return ev_cur

    def _group_reserves_spirit(grp: dict[str, Any]) -> bool:
        gms = grp.get("gems") or []
        if not gms:
            return False
        lead_nm = str(gms[0].get("name", "")).strip()
        if lead_nm.lower() == "blasphemy":
            return True
        g_obj = gd.gems_by_name.get(lead_nm)
        return bool(g_obj is not None and g_obj.spirit_cost > 0)

    # Pass 1: trim cost-adding support gems on Spirit reservation groups (from last group/support backward)
    for grp_idx in range(len(skills) - 1, 0, -1):
        if ev_cur.stats.spirit_unreserved >= -1e-4:
            return ev_cur
        grp = skills[grp_idx]
        if not _group_reserves_spirit(grp):
            continue
        gms = list(grp.get("gems") or [])
        for g_idx in range(len(gms) - 1, 0, -1):
            if ev_cur.stats.spirit_unreserved >= -1e-4:
                return ev_cur
            g_nm = str(gms[g_idx].get("name", "")).strip()
            g_obj = gd.gems_by_name.get(g_nm)
            if g_obj is not None and not g_obj.is_support:
                continue
            trial_gms = gms[:g_idx] + gms[g_idx + 1 :]
            grp["gems"] = trial_gms
            ev_try = worker.evaluate_spec(spec)
            if ev_try.ok and ev_try.stats.spirit_unreserved > ev_cur.stats.spirit_unreserved + 1e-4:
                gms = trial_gms
                ev_cur = ev_try
            else:
                grp["gems"] = gms

    # Pass 2: if a multi-curse Blasphemy setup still overflows Spirit, trim its secondary socketed curse
    for grp_idx in range(len(skills) - 1, 0, -1):
        if ev_cur.stats.spirit_unreserved >= -1e-4:
            return ev_cur
        grp = skills[grp_idx]
        gms = list(grp.get("gems") or [])
        if len(gms) <= 2 or str(gms[0].get("name", "")).strip().lower() != "blasphemy":
            continue
        active_curse_idxs = [
            i for i in range(1, len(gms))
            if (gd.gems_by_name.get(str(gms[i].get("name", "")).strip()) is not None)
            and not gd.gems_by_name[str(gms[i].get("name", "")).strip()].is_support
        ]
        while len(active_curse_idxs) > 1 and ev_cur.stats.spirit_unreserved < -1e-4:
            drop_i = active_curse_idxs.pop()
            trial_gms = gms[:drop_i] + gms[drop_i + 1 :]
            grp["gems"] = trial_gms
            ev_try = worker.evaluate_spec(spec)
            if ev_try.ok and ev_try.stats.spirit_unreserved > ev_cur.stats.spirit_unreserved + 1e-4:
                gms = trial_gms
                ev_cur = ev_try
            else:
                grp["gems"] = gms
                break

    # Pass 3: drop trailing Spirit buff groups until reservation fits legally
    for grp_idx in range(len(skills) - 1, 0, -1):
        if ev_cur.stats.spirit_unreserved >= -1e-4:
            return ev_cur
        if not _group_reserves_spirit(skills[grp_idx]):
            continue
        removed_grp = skills.pop(grp_idx)
        ev_try = worker.evaluate_spec(spec)
        if ev_try.ok and ev_try.stats.spirit_unreserved > ev_cur.stats.spirit_unreserved + 1e-4:
            ev_cur = ev_try
        else:
            skills.insert(grp_idx, removed_grp)

    # Pass 4: if main skill group itself is a Spirit-reserving meta-gem (e.g. Cast on Critical / Cast on Dodge)
    # whose socketed supports inflate Spirit reservation past max Spirit, swap/trim Spirit-inflating supports on skills[0]
    if ev_cur.stats.spirit_unreserved < -1e-4 and _group_reserves_spirit(skills[0]):
        gms0 = list(skills[0].get("gems") or [])
        payload_gem = None
        for gx in gms0[1:]:
            go = gd.gems_by_name.get(str(gx.get("name", "")).strip())
            if go is not None and not go.is_support:
                payload_gem = go
                break
        if payload_gem is None and gms0:
            payload_gem = gd.gems_by_name.get(str(gms0[0].get("name", "")).strip())
        existing_low = {str(gx.get("name", "")).strip().lower() for gx in gms0}
        zero_cost_replacements = [
            s for s in (gd.get_compatible_supports(payload_gem, limit=25) if payload_gem else [])
            if s.name.lower() not in existing_low and getattr(s, "spirit_cost", 0) == 0
        ]
        for g_idx in range(len(gms0) - 1, 0, -1):
            if ev_cur.stats.spirit_unreserved >= -1e-4:
                break
            g_nm = str(gms0[g_idx].get("name", "")).strip()
            g_obj = gd.gems_by_name.get(g_nm)
            if g_obj is not None and not g_obj.is_support:
                continue
            trial_gms = gms0[:g_idx] + gms0[g_idx + 1 :]
            skills[0]["gems"] = trial_gms
            ev_try = worker.evaluate_spec(spec)
            if ev_try.ok and ev_try.stats.spirit_unreserved > ev_cur.stats.spirit_unreserved + 1e-4:
                gms0 = trial_gms
                ev_cur = ev_try
                # Try backfilling a 0-Spirit damage support so the main link keeps full socket count
                while zero_cost_replacements:
                    cand_sup = zero_cost_replacements.pop(0)
                    if cand_sup.name.lower() in {str(x.get("name", "")).strip().lower() for x in gms0}:
                        continue
                    fill_gms = [*gms0, {"name": cand_sup.name, "level": 1, "quality": 0, "enabled": True}]
                    skills[0]["gems"] = fill_gms
                    ev_fill = worker.evaluate_spec(spec)
                    if ev_fill.ok and ev_fill.stats.spirit_unreserved >= ev_cur.stats.spirit_unreserved - 1e-4:
                        gms0 = fill_gms
                        ev_cur = ev_fill
                        break
                    skills[0]["gems"] = gms0
            else:
                skills[0]["gems"] = gms0

    return ev_cur


# Bookkeeping that does not describe the saved build. Any other change to an entry makes a cached guide stale.
ENTRY_BOOKKEEPING = {"updated_at", "qualification", "inputs", "trial_account", "certified", "certification_stage"}


# A one-button page is worth pricing a second time when the general build leads the dedicated one by this much.
BORROW_LEAD = 2.0


def _one_button_copy(entry: ArchiveEntry) -> tuple[ArchiveEntry, bool]:
    """The build played with its main skill alone, and whether that makes it another build."""
    derived = (bool(entry.one_button), entry.clear_skill, entry.combo_partner) != (True, "", "")
    out = copy.copy(entry)
    out.one_button = True
    out.clear_skill = ""
    out.combo_partner = ""
    out.combo_mechanic = ""
    if derived:
        # It does not inherit the assessment of the build it came from.
        out.qualification = None
    return out, derived


def _page_score(record: dict[str, Any] | None) -> float:
    variant = ((record or {}).get("variants") or {}).get("balanced") or {}
    return float(variant.get("score") or 0.0)


def _settle_rivals(rivals: dict[str, str], builds: dict, alts: dict, record) -> dict[str, str]:
    """Drop the losing candidate of every page. Returns the pages that now show their rival, with its cache key.

    `record(key)` returns the current evaluation or None. A rival that could not be priced never wins, and a tie
    keeps the page's own build."""
    shown = {}
    for bid, rival in rivals.items():
        row, other_alts = builds.pop(rival), alts.pop(rival, {})
        if _page_score(record(rival)) > _page_score(record(bid)):
            builds[bid], alts[bid], shown[bid] = row, other_alts, rival
    return shown


def _drop_idle_pages(builds: dict, aliases: dict[str, str], record) -> list[str]:
    """Remove one-button pages whose build deals no damage without its second skill. Old links go to the general page."""
    idle = [bid for bid in builds if bid.startswith("1b_") and bid[3:] in builds and record(bid)
            and float(record(bid)["variants"]["balanced"].get("dps") or 0.0) <= 1.0]
    for bid in idle:
        del builds[bid]
        aliases[bid] = bid[3:]
        aliases.update({old: bid[3:] for old, new in list(aliases.items()) if new == bid})
    return idle


def _priced_site_build(worker, gd, econ, e, budget_name, one_button):
    """The exact build training priced, with its import file. None when the entry does not save one.

    A guide must describe the build that was tested. Re-tuning gems, Spirit or passives here would publish a
    build nobody priced. Older entries, another budget and another control scheme still need re-tuning.
    """
    from .archive_reprice import (
        PricedBuild, Rejected, _check_eval, restore_priced_build, saves_exact_loadout, simulate_restored,
    )

    if not saves_exact_loadout(e, budget_name, one_button):
        return None
    try:
        build: PricedBuild = simulate_restored(worker, gd, e, restore_priced_build(worker, gd, econ, e),
                                               seed=PAGE_SEED, boss_runs=60, map_runs=50)
        build.spec = dict(build.encounter.published(build.spec), includeExports=True)
        build.evaluation = worker.evaluate_spec(build.spec)
        _check_eval(build.evaluation)
    except Rejected as exc:
        print(f"[site-export] {e.archetype_key} ({e.playstyle}): the priced build no longer verifies: {exc}")
        return None
    return build if build.evaluation.pob_xml else None


def _retune_saved_build(worker, gd, econ, e, stier, s1b, cls, asc, gem, sup_gems):
    """Rebuild an entry that does not store its priced loadout. Returns (spec, gear, slots, evaluation, socket search)."""
    spec, gear, _raw_skills, _gear_slots = _reconstruct_spec_and_gear(
        gd, econ, e, stier, s1b, eval_stats=None, include_exports=False
    )
    sp_gems = [gd.gems_by_name[n] for n in e.spirit_gems if n in gd.gems_by_name]
    was_partner_pruned = e.partner_was_pruned
    combo_pair = (
        None
        if was_partner_pruned
        else get_synergy_graph(gd).resolve_combo_partner(
            gem, one_button=s1b, preferred_partner=e.combo_partner or None,
        )
    )
    all_nodes_p1 = list(dict.fromkeys([*e.main_nodes, *e.weapon_set1_nodes, *e.weapon_set2_nodes, *e.ascendancy_nodes]))
    tier_cfg = _resolve_tier_with_level(
        BUDGET_TIERS.get(stier, BUDGET_TIERS["endgame"]), e.character_level or None
    )
    init_spirit = 150 if tier_cfg.rare_tier in ("super_budget", "ssf", "starter") else 190
    ma_gem_idx = resolve_main_gem_index(spec, gd)
    mc = (
        int(spec["skills"][0]["gems"][ma_gem_idx].get("count", 1))
        if spec.get("skills") and spec["skills"][0].get("gems")
        else 1
    )

    ev1 = worker.evaluate_spec(spec)
    if gear.equipped_uniques and ev1.ok:
        u_slots = {str(u.get("slot", "")) for u in gear.equipped_uniques}
        spec, ev1 = rebalance_spec_for_uniques(worker, spec, ev1, u_slots, tier_cfg.target_min_ele_res)
        gear.items = list(spec.get("items") or gear.items)

    if ev1.ok and ev1.stats.spirit > 0:
        live_spirit = int(round(ev1.stats.spirit))
        if live_spirit != init_spirit or ev1.stats.spirit_unreserved >= 60.0:
            spec_sp, _g_sp, _rs_sp, _gs_sp = _reconstruct_spec_and_gear(
                gd, econ, e, stier, s1b, eval_stats=ev1.stats, include_exports=False, max_spirit=live_spirit
            )
            old_lbls = [str(g.get("label", "")) for g in spec.get("skills", [])]
            new_lbls = [str(g.get("label", "")) for g in spec_sp.get("skills", [])]
            if new_lbls != old_lbls:
                old_skills_bak = spec["skills"]
                spec["skills"] = spec_sp["skills"]
                ev_sp = worker.evaluate_spec(spec)
                if ev_sp.ok and ev_sp.stats.spirit_unreserved >= -1e-4:
                    ev1 = ev_sp
                else:
                    spec["skills"] = old_skills_bak

    if ev1.ok:
        if "totem" in gem.tags:
            tot_lim = resolve_totem_limit(
                gd, gem, ev1.stats, all_nodes_p1, sp_gems, spec.get("skills", [])[1:], items=spec.get("items")
            )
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
        if ev1.ok and ev1.stats.spirit_unreserved < -1e-4:
            ev1 = _enforce_non_negative_spirit(worker, spec, ev1, gd)

    if ev1.ok:
        ws_map_p1 = spec.get("weaponSets") or None
        all_non_asc_p1 = list(dict.fromkeys([*e.main_nodes, *e.weapon_set1_nodes, *e.weapon_set2_nodes]))
        rep_attr, rep_ev = repair_attribute_choices(
            worker, gd, cls, asc, gem, all_non_asc_p1, list(e.ascendancy_nodes),
            current_choices=spec.get("attributeChoices"), eval_result=ev1,
            weapon_sets=ws_map_p1, active_weapon_set=1,
            stat_axis=str(getattr(e, "stat_axis", "") or ""),
        )
        if rep_ev.ok:
            spec["attributeChoices"] = rep_attr
            ev1 = rep_ev
        spec, ev1, _ = repair_rare_item_attributes(
            worker, gd, spec, ev1, rare_tier=tier_cfg.rare_tier, target_ele_res=tier_cfg.target_min_ele_res
        )
        gear.items = list(spec.get("items") or gear.items)
        spec, ev1, _ = fit_off_attribute_gem_levels(worker, gd, spec, ev1)

    from poe2_engine.verifier import witness_earned_config

    if ev1.ok and ev1.stats.spirit_unreserved < -1e-4:
        ev1 = _enforce_non_negative_spirit(worker, spec, ev1, gd)
    sp_gems = [
        gd.gems_by_name[str(sgrp["gems"][0].get("name", ""))]
        for sgrp in (spec.get("skills") or [])[1:]
        if sgrp.get("gems")
        and str(sgrp["gems"][0].get("name", "")) in gd.gems_by_name
        and gd.gems_by_name[str(sgrp["gems"][0].get("name", ""))].spirit_cost > 0
    ]
    spec["config"] = dict(HONEST_BOSS_CONFIG)
    sync_main_skill_stat_set(spec, gem, gear.offense_profile, game_data=gd)
    spec["includeGroupWitness"] = True
    ev_gw = worker.evaluate_spec(spec)
    if not ev_gw.ok:
        return None
    ev1 = ev_gw
    earned_cfg_site, _ = witness_earned_config(
        HONEST_BOSS_CONFIG,
        gem,
        sp_gems,
        spec.get("skills", [])[1:],
        ev1.stats,
        group_witnesses=ev1.group_witnesses,
        one_button=s1b,
        supports=sup_gems,
        game_data=gd,
    )
    from poe2_engine.data_extractor import has_pyromantic_pact as _has_infernal_flame_node

    pruned_rest_site = prune_unwitnessed_utility_groups(
        spec.get("skills", [])[1:],
        earned_cfg_site,
        damage_shares=ev1.stats.damage_shares() if ev1.ok else None,
        game_data=gd,
        has_rakiatas_flow=any(s.name.lower() == "rakiata's flow" for s in sup_gems),
        has_infernal_flame=bool(ev1.ok and ev1.stats.has_infernal_flame) or _has_infernal_flame_node(gd, all_nodes_p1),
        main_gem=gem,
    )
    if spec.get("skills"):
        spec["skills"] = [spec["skills"][0], *pruned_rest_site]
    spec["config"] = earned_cfg_site
    sync_main_skill_stat_set(spec, gem, gear.offense_profile, game_data=gd)
    spec["includeGroupWitness"] = True
    spec["includeExports"] = True
    ev = worker.evaluate_spec(spec)
    if ev.ok and ev.stats.spirit_unreserved < -1e-4:
        spec["includeExports"] = False
        ev_trim_fin = _enforce_non_negative_spirit(worker, spec, ev, gd)
        sp_gems_fin = [
            gd.gems_by_name[str(sgrp["gems"][0].get("name", ""))]
            for sgrp in (spec.get("skills") or [])[1:]
            if sgrp.get("gems")
            and str(sgrp["gems"][0].get("name", "")) in gd.gems_by_name
            and gd.gems_by_name[str(sgrp["gems"][0].get("name", ""))].spirit_cost > 0
        ]
        spec["config"] = dict(HONEST_BOSS_CONFIG)
        ev_gw_fin = worker.evaluate_spec(spec)
        if ev_gw_fin.ok:
            ev_trim_fin = ev_gw_fin
        earned_cfg_fin, _ = witness_earned_config(
            HONEST_BOSS_CONFIG,
            gem,
            sp_gems_fin,
            spec.get("skills", [])[1:],
            ev_trim_fin.stats,
            group_witnesses=ev_trim_fin.group_witnesses,
            one_button=s1b,
            supports=sup_gems,
            game_data=gd,
        )
        spec["config"] = earned_cfg_fin
        sync_main_skill_stat_set(spec, gem, gear.offense_profile, game_data=gd)
        spec["includeGroupWitness"] = True
        spec["includeExports"] = True
        ev = worker.evaluate_spec(spec)
    ev = recheck_site_conditions(worker, gd, spec, ev, gem, sup_gems, s1b)
    if not (ev.ok and ev.pob_xml):
        return None
    ev, mark_search = select_mark_herald(worker, gd, spec, ev, gem, sup_gems, s1b)
    if not (ev.ok and ev.pob_xml):
        return None
    return spec, gear, _gear_slots, ev, mark_search


def _enrich_single_build_entry(
    worker: PoBWorker,
    gd: GameData,
    econ: EconomySnapshot,
    sig: str,
    e: ArchiveEntry,
    stier: str,
    s1b: bool,
    alt_entries: dict[str, ArchiveEntry] | None = None,
) -> dict[str, Any] | None:
    """Run 2-pass live PoB2 enrichment for a single exported site build entry."""
    from dataclasses import replace

    from .rage_pricing import paid_spec
    from .verifier import witness_earned_config

    cls = gd.find_class(e.class_id)
    asc = gd.find_ascendancy(cls, e.ascendancy_name)
    gem = gd.find_gem(e.main_skill)
    sup_gems = [gd.gems_by_name[n] for n in e.supports if n in gd.gems_by_name]
    tier_cfg = _resolve_tier_with_level(
        BUDGET_TIERS.get(stier, BUDGET_TIERS["endgame"]), e.character_level or None
    )
    priced = _priced_site_build(worker, gd, econ, e, stier, s1b)
    if priced is not None:
        spec, gear, _gear_slots, ev, mark_search = priced.spec, priced.gear, priced.gear_slots, priced.evaluation, {}
        paid_site = replace(
            paid_spec(worker, gd, gem, sup_gems, spec, ev, one_button=s1b),
            realized_paid_dps=priced.report.witnessed_effective_dps or ev.stats.effective_dps, duty_cycle_mult=priced.mult)
        ev = worker.evaluate_spec(spec)  # The pricing probes above must not stay loaded for the node scores below.
    else:
        tuned = _retune_saved_build(worker, gd, econ, e, stier, s1b, cls, asc, gem, sup_gems)
        if tuned is None:
            return None
        spec, gear, _gear_slots, ev, mark_search = tuned
        paid_site = paid_spec(worker, gd, gem, sup_gems, spec, ev, one_button=s1b)
        if mark_search:
            paid_site.duty_cycle_mult *= mark_search["dps"] / max(1.0, paid_site.realized_paid_dps)
            paid_site.realized_paid_dps = mark_search["dps"]
    st = ev.stats

    # Score per-node marginal PoB2 contributions (+% DPS, +% EHP, +Spirit, +Mana/s) across allocated tree & Ascendancy nodes
    node_impacts: dict[str, list[float | int]] = {}
    anoint_nid_score: int | None = None
    if gear.anoint_notable:
        an_low = gear.anoint_notable.strip().lower()
        for cand_nid, cand_nd in gd.nodes.items():
            if (
                cand_nd.get("isNotable")
                and not cand_nd.get("ascendancyName")
                and str(cand_nd.get("name", "")).strip().lower() == an_low
            ):
                anoint_nid_score = int(cand_nid)
                break
    score_nids = list(
        dict.fromkeys(
            [
                *(int(n) for n in (spec.get("nodes") or ())),
                *([anoint_nid_score] if anoint_nid_score is not None else []),
            ]
        )
    )
    if score_nids:
        try:
            np_res = worker.score_passive_nodes(
                node_ids=score_nids,
                include_allocated=True,
                include_keystones=True,
                fast=False,
                jewel_raw=str(gear.unique_jewel_raw or gear.jewel_raw or ""),
            )
            if np_res.get("ok") and isinstance(np_res.get("scores"), dict):
                for nid_s, vec in np_res["scores"].items():
                    if not isinstance(vec, list) or len(vec) < 2:
                        continue
                    v_dps = float(vec[0] or 0.0)
                    v_ehp = float(vec[1] or 0.0)
                    dps_pct = (
                        999.9
                        if v_dps >= 2.3026
                        else (-99.9 if v_dps <= -4.6 else round((math.exp(v_dps) - 1.0) * 100.0, 1))
                    )
                    ehp_pct = (
                        999.9
                        if v_ehp >= 2.3026
                        else (-99.9 if v_ehp <= -4.6 else round((math.exp(v_ehp) - 1.0) * 100.0, 1))
                    )
                    d_sp = int(round(float(vec[4] or 0.0))) if len(vec) > 4 else 0
                    d_mr = round(float(vec[5] or 0.0), 1) if len(vec) > 5 else 0.0
                    if abs(dps_pct) >= 0.1 or abs(ehp_pct) >= 0.1 or d_sp != 0 or abs(d_mr) >= 1.0:
                        if d_sp != 0 or abs(d_mr) >= 1.0:
                            node_impacts[str(nid_s)] = [dps_pct, ehp_pct, d_sp, d_mr]
                        else:
                            node_impacts[str(nid_s)] = [dps_pct, ehp_pct]
        except Exception:
            pass

    # Witness real per-build Headless PoB2 ablation for Engine-Discovered Combo badges (ZERO synthetic fallbacks!)
    combo_ablation: dict[str, Any] | None = None
    raw_dc_site = getattr(e, "discovered_combo", None)
    if isinstance(raw_dc_site, dict) and raw_dc_site.get("pieces"):
        mlow_ab = gem.name.strip().lower()
        non_main_p_lows: set[str] = set()
        asc_notable_p_lows: set[str] = set()
        for rp in (raw_dc_site.get("pieces") or ()):
            ps = str(rp or "").strip()
            if not ps:
                continue
            pl = ps.lower()
            if pl == mlow_ab:
                continue
            non_main_p_lows.add(pl)
            if "(" in pl and pl.endswith(")"):
                asc_notable_p_lows.add(pl.split("(", 1)[1][:-1].strip())
        if non_main_p_lows:
            ab_spec = copy.deepcopy(spec)
            ab_spec["includeExports"] = False
            ab_changed = False

            # 1. Ablate combo supports from main skill group & combo secondary skill/spirit groups
            if ab_spec.get("skills"):
                g0_gems_orig = list(ab_spec["skills"][0].get("gems") or [])
                g0_gems_ab = [
                    gx
                    for idx_g, gx in enumerate(g0_gems_orig)
                    if idx_g == 0 or str(gx.get("name", "")).strip().lower() not in non_main_p_lows
                ]
                if len(g0_gems_ab) != len(g0_gems_orig):
                    ab_spec["skills"][0]["gems"] = g0_gems_ab
                    ab_changed = True
                rest_ab: list[dict[str, Any]] = []
                for sgrp in ab_spec["skills"][1:]:
                    sg_gems = list(sgrp.get("gems") or [])
                    if not sg_gems:
                        continue
                    lead_low = str(sg_gems[0].get("name", "")).strip().lower()
                    if lead_low in non_main_p_lows:
                        ab_changed = True
                        continue
                    kept_inner = [sg_gems[0]] + [
                        gx for gx in sg_gems[1:] if str(gx.get("name", "")).strip().lower() not in non_main_p_lows
                    ]
                    if len(kept_inner) != len(sg_gems):
                        ab_changed = True
                        sgrp = dict(sgrp)
                        sgrp["gems"] = kept_inner
                    rest_ab.append(sgrp)
                ab_spec["skills"] = [ab_spec["skills"][0], *rest_ab]

            # 2. Ablate combo uniques back to baseline rare items for those slots
            u_slots_to_revert: set[str] = {
                str(u_rec.get("slot", ""))
                for u_rec in (e.equipped_uniques or ())
                if str(u_rec.get("name", "")).strip().lower() in non_main_p_lows and u_rec.get("slot")
            }
            if u_slots_to_revert:
                base_rare_gear = synthesize_gear_plan(
                    gd,
                    gem,
                    tier_name=getattr(e, "rare_tier", "") or tier_cfg.rare_tier,
                    char_level=tier_cfg.character_level,
                    economy=econ,
                    max_divines=tier_cfg.max_divines,
                    ascendancy_name=asc.name,
                    defense_profile_override=e.defense_profile or None,
                    offense_profile_override=e.offense_profile or None,
                    empty_offhand=bool(getattr(e, "empty_offhand", False)),
                    giants_blood_shield=bool(getattr(e, "giants_blood_shield", False)),
                    dual_wield=bool(getattr(e, "dual_wield", False)),
                    weapon_type_override=getattr(e, "weapon_family", "") or None,
                    stat_axis=str(getattr(e, "stat_axis", "") or "").strip().lower(),
                )
                rare_by_slot = {str(it.get("slot", "")): str(it.get("raw", "")) for it in (base_rare_gear.items or ())}
                new_ab_items = []
                for it_ab in (ab_spec.get("items") or ()):
                    sl_ab = str(it_ab.get("slot", ""))
                    if sl_ab in u_slots_to_revert and sl_ab in rare_by_slot:
                        new_ab_items.append({"slot": sl_ab, "raw": rare_by_slot[sl_ab]})
                        ab_changed = True
                    else:
                        new_ab_items.append(it_ab)
                ab_spec["items"] = new_ab_items

            # 3. Ablate combo keystones & ascendancy notables from allocated passive nodes
            target_node_names = non_main_p_lows | asc_notable_p_lows
            orig_ab_nodes = list(ab_spec.get("nodes") or ())
            kept_ab_nodes = [
                nid
                for nid in orig_ab_nodes
                if str((gd.nodes.get(int(nid)) or {}).get("name", "")).strip().lower() not in target_node_names
            ]
            if len(kept_ab_nodes) != len(orig_ab_nodes):
                ab_spec["nodes"] = kept_ab_nodes
                ab_changed = True

            if ab_changed:
                ab_spec["config"] = dict(HONEST_BOSS_CONFIG)
                ab_spec["includeGroupWitness"] = True
                ev_ab0 = worker.evaluate_spec(ab_spec)
                if ev_ab0.ok:
                    ab_sup_objs = [
                        gd.gems_by_name[str(gx.get("name", ""))]
                        for gx in (ab_spec["skills"][0].get("gems") or [])[1:]
                        if str(gx.get("name", "")) in gd.gems_by_name and gd.gems_by_name[str(gx.get("name", ""))].is_support
                    ] if ab_spec.get("skills") else []
                    ab_sp_objs = [
                        gd.gems_by_name[str(sgrp["gems"][0].get("name", ""))]
                        for sgrp in (ab_spec.get("skills") or [])[1:]
                        if sgrp.get("gems")
                        and str(sgrp["gems"][0].get("name", "")) in gd.gems_by_name
                        and gd.gems_by_name[str(sgrp["gems"][0].get("name", ""))].spirit_cost > 0
                    ]
                    w_cfg_ab, _ = witness_earned_config(
                        HONEST_BOSS_CONFIG,
                        gem,
                        ab_sp_objs,
                        (ab_spec.get("skills") or [])[1:],
                        ev_ab0.stats,
                        group_witnesses=ev_ab0.group_witnesses,
                        one_button=s1b,
                        supports=ab_sup_objs,
                        game_data=gd,
                    )
                    ab_spec["config"] = w_cfg_ab
                    sync_main_skill_stat_set(ab_spec, gem, gear.offense_profile, game_data=gd)
                    ev_ab = worker.evaluate_spec(ab_spec)
                    ev_ab = recheck_site_conditions(worker, gd, ab_spec, ev_ab, gem, ab_sup_objs, s1b)
                    if ev_ab.ok:
                        paid_ab = paid_spec(worker, gd, gem, ab_sup_objs, ab_spec, ev_ab, one_button=s1b)
                        base_ab_dps = max(1.0, float(paid_ab.realized_paid_dps))
                        base_ab_ehp = max(1.0, float(ev_ab.stats.total_ehp))
                        combo_ablation = {
                            "dps_lift": round(max(0.10, float(paid_site.realized_paid_dps) / base_ab_dps), 2),
                            "ehp_lift": round(max(0.10, float(st.total_ehp) / base_ab_ehp), 2),
                            "ablated_paid_dps": round(base_ab_dps, 1),
                            "ablated_ehp": round(base_ab_ehp, 1),
                        }
    pob_code = encode_pob_code(ev.pob_xml)
    build_json_obj = json.loads(ev.poe2_build_json) if ev.poe2_build_json else None
    gear_from_build = None
    if build_json_obj and build_json_obj.get("inventory_slots"):
        spec_items = spec.get("items") or gear.items
        gear_from_build = [_parse_item_summary(str(it.get("raw", "")), str(it.get("slot", ""))) for it in spec_items]

    # Evaluate Balanced / Softcore / Hardcore playstyle variants + 7-stage PoB2 lifecycle & power curve
    raw_endgame_slots_ev = list(gear_from_build) if gear_from_build else list(_gear_slots)
    if not any(str(it.get("slot", "")) in ("Jewel", "Unique Jewel") for it in raw_endgame_slots_ev):
        if gear.unique_jewel_raw:
            raw_endgame_slots_ev.append(_parse_item_summary(gear.unique_jewel_raw, "Unique Jewel"))
        elif gear.jewel_raw:
            raw_endgame_slots_ev.append(_parse_item_summary(gear.jewel_raw, "Jewel"))
    resolved_eg_slots_ev = _attach_trade_links(
        raw_endgame_slots_ev,
        gd=gd,
        max_level=e.character_level or tier_cfg.character_level,
        stage_tier=tier_cfg.rare_tier,
        drop_swaps=False,
    )
    final_skills_copy = copy.deepcopy(spec.get("skills") or [])
    final_skills_ui = _format_skill_groups(gd, final_skills_copy, e)
    stages_init = _build_leveling_roadmap(
        gd,
        cls,
        asc,
        gem,
        e,
        stier,
        final_skills_ui,
        endgame_gear_slots=resolved_eg_slots_ev,
        econ=econ,
    )
    variants_data = evaluate_playstyle_variants(
        worker,
        gd,
        econ,
        cls,
        asc,
        gem,
        e,
        spec,
        ev,
        paid_site.realized_paid_dps,
        node_impacts,
        s1b,
        _enforce_non_negative_spirit,
        _reconstruct_spec_and_gear,
        _format_skill_groups,
        alt_entries=alt_entries,
        base_search=mark_search,
        base_build=priced,
        priced_fn=_priced_site_build,
    )
    lifecycle_data = evaluate_lifecycle_stages_in_pob(
        worker,
        gd,
        econ,
        cls,
        asc,
        gem,
        e,
        stages_init,
        variants_data["softcore"],
        s1b,
        _enforce_non_negative_spirit,
        endgame_spec=spec,
    )
    if isinstance(lifecycle_data.get("stages"), list):
        compute_milestone_respecs(lifecycle_data["stages"])
        annotate_early_trade_unique_swaps(gd, econ, e, lifecycle_data["stages"])

    return {
        "sig": sig,
        "pob_verified": bool(st.spirit_unreserved >= -1e-4),
        "stats": {
            "effective_dps": round(paid_site.realized_paid_dps, 1),
            "pob_configured_dps": round(st.effective_dps, 1),
            "burst_payoff_hit": round(paid_site.burst_payoff_hit, 0),
            "duty_cycle_mult": round(paid_site.duty_cycle_mult, 4),
            "total_ehp": round(st.total_ehp, 1),
            "phys_max_hit": round(st.phys_max_hit, 0),
            "ele_max_hit": round(st.min_ele_max_hit, 0),
            "chaos_max_hit": round(st.chaos_max_hit, 0),
            "life": round(st.life, 0),
            "es": round(st.energy_shield, 0),
            "mana": round(st.mana, 0),
            "spirit": round(st.spirit, 0),
            "spirit_unreserved": round(st.spirit_unreserved, 0),
            "evade_pct": round(st.evade_chance, 1),
            "block_pct": round(st.block_chance, 1),
            "deflect_pct": round(st.deflect_chance, 1),
            "deflect_eff": round(st.deflect_effect, 1),
            "fire_res": round(st.fire_res, 0),
            "cold_res": round(st.cold_res, 0),
            "lightning_res": round(st.lightning_res, 0),
            "chaos_res": round(st.chaos_res, 0),
            "crit_chance": round(st.crit_chance, 1),
            "crit_mult": round(st.crit_multiplier, 2),
            "speed": round(st.speed, 2),
            "move_speed_pct": round((st.move_speed_mod - 1.0) * 100.0, 0),
            "life_regen": round(st.life_regen, 0),
            "mana_regen": round(st.mana_regen, 0),
            "es_regen": round(st.es_regen, 0),
            "life_leech": round(st.life_leech_rate, 0),
            "mana_leech": round(st.mana_leech_rate, 0),
            "life_on_hit": round(st.life_on_hit_rate, 1),
            "mana_on_hit": round(st.mana_on_hit_rate, 1),
            "es_recharge": round(st.es_recharge_rate, 0),
            "es_delay": round(st.es_recharge_delay, 2),
            "mana_unreserved": round(st.mana_unreserved, 0),
            "mana_spend": round(0.0 if st.blood_magic else st.effective_mana_drain_per_sec(), 1),
            "life_spend": round(st.effective_life_drain_per_sec(), 1),
            "mana_shield": round(max(0.0, min(1.0, st.mind_over_matter_pct / 100.0)), 3),
            "aoe_mod": round(st.area_of_effect_mod, 3),
            "projectiles": max(1, int(round(st.projectile_count or 1.0))),
            "moving_skill_speed": round(st.moving_skill_speed, 3),
            "area_radius": round(st.area_radius, 1),
            "skill_cooldown": round(st.skill_cooldown, 3),
            "skill_duration": round(st.skill_duration, 2),
            "physical_dps": round(st.physical_dps, 1),
            "fire_dps": round(st.fire_dps, 1),
            "cold_dps": round(st.cold_dps, 1),
            "lightning_dps": round(st.lightning_dps, 1),
            "chaos_dps": round(st.chaos_dps, 1),
            "bleed_dps": round(st.bleed_dps, 1),
        },
        "pob_code": pob_code,
        "poe2_build_json": build_json_obj,
        "gear_slots": gear_from_build,
        "anoint_notable": gear.anoint_notable,
        "main_count": int(
            spec["skills"][0]["gems"][resolve_main_gem_index(spec, gd)].get("count", 1)
        ) if spec.get("skills") and spec["skills"][0].get("gems") else 1,
        "main_active_idx": resolve_main_gem_index(spec, gd) if spec.get("skills") else 0,
        "group_counts": {
            str(grp.get("label", "")): int(grp["gems"][0].get("count", 1))
            for grp in spec.get("skills", [])[1:]
            if grp.get("gems") and int(grp["gems"][0].get("count", 1)) > 1
        },
        "combo_ablation": combo_ablation,
        "node_impacts": node_impacts,
        "final_skills": final_skills_copy,
        "variants": variants_data,
        "lifecycle": lifecycle_data,
    }


def _enrich_site_build_worker_task(
    task: tuple[str, str, dict[str, Any], str, bool, str, dict[str, Any], dict[str, dict[str, Any]]],
) -> tuple[str, dict[str, Any] | None]:
    """Subprocess worker entrypoint for parallel static-site PoB2 enrichment."""
    bid, sig, entry_dict, stier, s1b, cache_dir_str, econ_dict, alt_dicts = task
    try:
        gd = _get_worker_game_data(cache_dir_str)
        econ = EconomySnapshot.from_dict(econ_dict)
        e = ArchiveEntry.from_dict(entry_dict)
        alts = {k: ArchiveEntry.from_dict(v) for k, v in (alt_dicts or {}).items() if isinstance(v, dict)}
        worker = _get_process_worker()
        res = _enrich_single_build_entry(worker, gd, econ, sig, e, stier, s1b, alt_entries=alts)
        return bid, res
    except Exception as exc:
        import warnings
        warnings.warn(f"PoB guide evaluation failed for {bid}: {exc}", RuntimeWarning)
        return bid, None


def _fresh_site_evaluation(record: Any, signature: str) -> bool:
    """Do not reuse pre-verification variants, including on a cache-only refresh."""
    if not isinstance(record, dict) or record.get("sig") != signature or not record.get("lifecycle"):
        return False
    variants = record.get("variants") or {}
    for key in ("balanced", "softcore", "hardcore"):
        variant = variants.get(key) or {}
        evidence = variant.get("mechanicEvidence")
        if not evidence or not variant.get("pobCode"):
            return False
        choice = variant.get("markSearch")
        if choice:
            # Never mix a cached all-buffs-on PoB result with a different
            # rotation, or restore ground that failed the paid uptime check.
            if choice.get("dps") != variant.get("dps") or not choice.get("trials"):
                return False
            if "groundPct" in choice and (choice["groundPct"] >= 70) != bool(evidence.get("shock")):
                return False
            equipped = {g["gems"][0]["n"] for g in variant.get("skillGroups", []) if g.get("gems")}
            if any(name and name not in equipped for name in (choice.get("mark"), choice.get("herald"))):
                return False
        if "suppressedMarks" not in evidence and any(
            group.get("gems") and group["gems"][0]["n"] in ACTIVATION_BUFF_MARKS
            for group in variant.get("skillGroups", [])
        ):
            return False
    return True


def _mechanics_worker(task: tuple[str, str, bool, str]) -> dict[str, Any]:
    cache_dir, code, one_button, kind = task
    worker, gd = _get_process_worker(), _get_worker_game_data(cache_dir)
    if kind == "bossMark":
        return probe_boss_mark(worker, gd, code)
    return probe_herald(worker, gd, code, one_button)


def _add_mechanic_evidence(
    variants: list[tuple[dict[str, Any], bool]], cache_dir: Path, workers: int, progress_cb,
) -> bool:
    """Probe each eligible final export once, including variants from an earlier cache."""
    pending: dict[tuple[str, bool, str], list[dict[str, Any]]] = {}
    for variant, one_button in variants:
        evidence = variant["mechanicEvidence"]
        gems = {g["n"] for group in variant["skillGroups"] for g in group.get("gems", [])}
        if HERALD in gems and "heraldProbe" not in evidence:
            pending.setdefault((variant["pobCode"], one_button, "heraldProbe"), []).append(evidence)
        if "Charged Mark" in gems and not one_button and evidence["shock"] and "bossMark" not in evidence:
            pending.setdefault((variant["pobCode"], one_button, "bossMark"), []).append(evidence)
    if not pending:
        return False
    tasks = [(str(cache_dir), *key) for key in pending]
    with concurrent.futures.ProcessPoolExecutor(max_workers=min(len(tasks), workers or 8)) as pool:
        for i, ((key, records), probe) in enumerate(zip(pending.items(), pool.map(_mechanics_worker, tasks)), 1):
            for record in records:
                record[key[2]] = probe
            if progress_cb:
                progress_cb(i, len(tasks), "Testing Marks and Herald of Thunder against packs and lone bosses")
    return True


EXPERIMENT_GAIN = 1.0  # points an unproven rule must add. 107 of the 120 copies in release v3.17 only repeated a listed build


def _experimental_candidates(root: Path, limit: int):
    """Keep research winners in their trained lane, outside all official selection."""
    from .research_search import ASSUMPTIONS
    from .mechanic_primitives import load_verified_interactions

    registry = load_verified_interactions()
    if not root.is_dir():
        raise ValueError(f"Missing experimental archive directory: {root}")
    for tier in (*SITE_EXPORT_TIERS, "endgame_ssf"):
        for ps in ("softcore", "hardcore"):
            for one_button in (False, True):
                path = archive_path_for_budget(tier, root, one_button=one_button, playstyle=ps)
                if not path.exists():
                    continue
                archive = _load_archive_resilient(path)
                if archive.experimental_search is not True:
                    raise ValueError(f"Expected an experimental archive: {path}")
                rows = []
                for key, entry in archive.archetypes.items():
                    score = entry.experimental_fitness
                    if not entry.verified or entry.effective_dps <= 1 or score is None or not entry.experimental_rules:
                        continue
                    if (entry.budget_tier != tier or entry.playstyle != ps
                            or (one_button and not entry.one_button)):
                        raise ValueError(f"Experimental archive lane mismatch for {key}")
                    ids = sorted(set(entry.experimental_rules))
                    if (not math.isfinite(score) or not math.isfinite(entry.fitness)
                            or any(r not in ASSUMPTIONS or not (rule := registry.get(r))
                                   or rule.tier != 2 for r in ids)):
                        raise ValueError(f"Invalid or stale experimental score for {key}")
                    bid = _slugify(f"experiment_{tier}_{ps}_{'1b' if one_button else 'std'}_{key}")
                    evidence = {
                        "status": "experimental",
                        "officialScore": entry.fitness,
                        "experimentalScore": score,
                        "rules": [{"id": r, "reason": ASSUMPTIONS[r]} for r in ids],
                        "scope": f"Paired training results for the original {ps} {tier.replace('_', ' ')} build. "
                                 "Guide adjustments and other stages were not tested in this pair.",
                    }
                    rows.append((bid, (entry, tier, ps, one_button), evidence))
                rows.sort(key=lambda row: (-row[2]["experimentalScore"], row[0]))
                yield from (row for row in rows[:limit]
                            if row[2]["experimentalScore"] - row[2]["officialScore"] >= EXPERIMENT_GAIN)


def _attach_evidence(build, payload, evidence, playstyle):
    build["evidence"] = payload["evidence"] = evidence
    for ps, variant in payload["variants"].items():
        if not isinstance(variant, dict):
            continue
        scoped = evidence
        if evidence["status"] == "experimental" and ("softcore" if ps == "balanced" else ps) != playstyle:
            scoped = {"status": "experimental", "rules": [],
                      "scope": "Derived from an experimental build. No paired test for this playstyle."}
        variant["evidence"] = scoped
        if ps in build["variantsSummary"]:
            build["variantsSummary"][ps]["evidence"] = scoped
    for role, pmap in (payload.get("partnerVariants") or {}).items():
        if not isinstance(pmap, dict):
            continue
        scoped_p = evidence
        if evidence["status"] == "experimental" and role != playstyle:
            scoped_p = {"status": "experimental", "rules": [],
                        "scope": "Derived from an experimental build. No paired test for this playstyle."}
        for pv in pmap.values():
            if isinstance(pv, dict):
                pv["evidence"] = scoped_p


def _collect_alt_partner_entries(
    unique_builds: dict[str, tuple[ArchiveEntry, str, str, bool]],
    alt_entries_by_bid: dict[str, dict[str, ArchiveEntry]],
    bal_std_arch: MAPElitesArchive | None,
    sc_std_arch: MAPElitesArchive | None,
    hc_std_arch: MAPElitesArchive | None,
    *,
    raw_archives: dict[tuple[str, str, bool], MAPElitesArchive] | None = None,
    max_gap: float = 6.0,
    max_per_role: int = 2,
    min_fitness: float = 35.0,
) -> dict[str, list[tuple[str, str, ArchiveEntry]]]:
    """Select verified competitive alternate combo-partner elites per (bid, role).

    Returns ``bid -> [(role, partner_name, ArchiveEntry), ...]`` for standard (non-1B)
    builds where a distinct combo partner in the same budget tier's ``partner_elites``
    or ``cells`` scores within ``max_gap`` fitness points of that role's primary winner.
    Hardcore requires HC stress pass.
    """
    pools_by_tier_role: dict[tuple[str, str], dict[str, list[ArchiveEntry]]] = {}

    def _ingest_archive(tier_name: str, role: str, arch: MAPElitesArchive | None) -> None:
        if arch is None:
            return
        bucket = pools_by_tier_role.setdefault((tier_name, role), {})
        for src_map in (getattr(arch, "partner_elites", None) or {}, arch.cells):
            for c in src_map.values():
                if getattr(c, "verified", None) is not True or getattr(c, "verification_violations", None):
                    continue
                if getattr(c, "one_button", False) or float(getattr(c, "effective_dps", 0.0) or 0.0) <= 1.0:
                    continue
                cp = str(getattr(c, "combo_partner", "") or "").strip()
                if not cp:
                    continue
                if role == "hardcore" and not bool(getattr(c, "hc_stress_passed", False)):
                    continue
                bucket.setdefault(c.archetype_key, []).append(c)

    if raw_archives:
        seen_tiers = {t for (t, _ps, is_1b) in raw_archives.keys() if not is_1b}
        for tier_name in sorted(seen_tiers):
            _ingest_archive(tier_name, "softcore", raw_archives.get((tier_name, "softcore", False)))
            _ingest_archive(tier_name, "softcore", raw_archives.get((tier_name, "balanced", False)))
            _ingest_archive(tier_name, "hardcore", raw_archives.get((tier_name, "hardcore", False)))
    else:
        for role, archs in (("softcore", (sc_std_arch, bal_std_arch)), ("hardcore", (hc_std_arch,))):
            for arch in archs:
                if arch is None:
                    continue
                for src_map in (getattr(arch, "partner_elites", None) or {}, arch.cells):
                    for c in src_map.values():
                        if getattr(c, "verified", None) is not True or getattr(c, "verification_violations", None):
                            continue
                        if getattr(c, "one_button", False) or float(getattr(c, "effective_dps", 0.0) or 0.0) <= 1.0:
                            continue
                        cp = str(getattr(c, "combo_partner", "") or "").strip()
                        if not cp:
                            continue
                        if role == "hardcore" and not bool(getattr(c, "hc_stress_passed", False)):
                            continue
                        t_key = str(getattr(c, "budget_tier", "") or "endgame")
                        pools_by_tier_role.setdefault((t_key, role), {}).setdefault(c.archetype_key, []).append(c)

    out: dict[str, list[tuple[str, str, ArchiveEntry]]] = {}
    for bid, (e_base, stier, _sps, s1b) in unique_builds.items():
        if s1b or getattr(e_base, "one_button", False):
            continue
        akey = e_base.archetype_key
        alts_here = alt_entries_by_bid.get(bid) or {}
        selected: list[tuple[str, str, ArchiveEntry]] = []
        for role in ("softcore", "hardcore"):
            cands = (pools_by_tier_role.get((stier, role)) or {}).get(akey)
            if not cands:
                continue
            e_prim = alts_here.get(role) or e_base
            prim_cp = str(getattr(e_prim, "combo_partner", "") or "").strip().lower()
            prim_fit = float(getattr(e_prim, "fitness", 0.0) or 0.0)
            best_by_cp: dict[str, ArchiveEntry] = {}
            for c in cands:
                cp_low = str(c.combo_partner or "").strip().lower()
                if not cp_low or cp_low == prim_cp:
                    continue
                prev = best_by_cp.get(cp_low)
                if prev is None or float(c.fitness) > float(prev.fitness) + 1e-4:
                    best_by_cp[cp_low] = c
            floor = max(min_fitness, prim_fit - max_gap)
            winners = [c for c in best_by_cp.values() if float(c.fitness) >= floor]
            winners.sort(key=lambda x: (-float(x.fitness), -float(x.effective_dps), str(x.combo_partner)))
            for w_entry in winners[:max_per_role]:
                selected.append((role, str(w_entry.combo_partner).strip(), w_entry))
        if selected:
            out[bid] = selected
    return out


def _partner_variant_cache_key(bid: str, role: str, partner_name: str) -> str:
    return f"{bid}::pv::{role}::{_slugify(partner_name)}"


def _compute_entry_eval_sig(
    gd: GameData,
    runtime_pin_ck: int,
    bid: str,
    e: ArchiveEntry,
    s1b: bool,
    alts_for_sig: dict[str, ArchiveEntry] | None = None,
) -> str:
    tree_ck = zlib.adler32(
        ",".join(
            str(x)
            for x in (
                *sorted(e.main_nodes),
                -1,
                *sorted(e.ascendancy_nodes),
                -2,
                *sorted(e.weapon_set1_nodes),
                -3,
                *sorted(e.weapon_set2_nodes),
            )
        ).encode("ascii")
    )
    raw_sm_id = gd.resolve_captured_minion_id(str(getattr(e, "skill_minion_id", "") or ""))
    if not raw_sm_id and e.main_skill in ("Summon Spectre", "Tamed Companion"):
        def_cm_sig = default_captured_minion(gd, gd.find_gem(e.main_skill), e.ascendancy_name)
        if def_cm_sig is not None:
            raw_sm_id = def_cm_sig.id
    kit_ck = zlib.adler32(
        (
            ",".join(sorted(str(s) for s in (e.supports or ())))
            + "|"
            + ",".join(sorted(str(s) for s in (e.spirit_gems or ())))
            + "|"
            + str("" if s1b else (e.clear_skill or ""))
            + f"|{e.combo_partner}|{e.partner_was_pruned}"
            + "|"
            + ",".join(
                str(p)
                for p in (
                    (e.discovered_combo.get("pieces") or ())
                    if isinstance(getattr(e, "discovered_combo", None), dict)
                    else ()
                )
            )
        ).encode("utf-8", errors="replace")
    )
    items_ck = zlib.adler32(
        (
            json.dumps(getattr(e, "equipped_uniques", None) or [], sort_keys=True)
            + "|"
            + json.dumps(getattr(e, "custom_rare_items", None) or {}, sort_keys=True)
            + "|"
            + str(getattr(e, "custom_jewel_raw", "") or "")
            + "|"
            + str(getattr(e, "spatial_jewel_raw", "") or "")
        ).encode("utf-8", errors="replace")
    )
    alts_map = alts_for_sig or {}
    alt_ck = zlib.adler32(
        "|".join(
            f"{ak}:{len(av.main_nodes)}:{round(av.effective_dps, 0)}:{','.join(sorted(av.supports or ()))}"
            for ak, av in sorted(alts_map.items())
        ).encode("utf-8", errors="replace")
    )
    sig = (
        f"v21|{runtime_pin_ck}|{bid}|{tree_ck}|{kit_ck}|{items_ck}|{alt_ck}"
        f"|{round(e.effective_dps, 1)}|{round(e.total_ehp, 1)}"
        f"|{int(bool(getattr(e, 'empty_offhand', False)))}"
        f"|{int(bool(getattr(e, 'giants_blood_shield', False)))}"
        f"|{str(getattr(e, 'stat_axis', '') or '')}"
        f"|{raw_sm_id}"
    )
    for source in (e, *alts_map.values()):
        if source.mark_herald_groups is not None:
            sig += "|" + json.dumps(source.mark_herald_groups, sort_keys=True)
        if source.priced_spec:  # The guide is this saved loadout itself.
            saved = {k: v for k, v in source.to_dict().items() if k not in ENTRY_BOOKKEEPING}
            sig += "|priced-v1:" + hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).hexdigest()[:24]
    return sig


def export_static_site(
    out_dir: Path = PROJECT_ROOT / "site",
    cache_dir: Path = CACHE_DIR,
    top_per_view: int = 20,
    enrich_pob: bool = True,
    max_new_evals: int = 2500,
    progress_cb: Callable[[int, int, str], None] | None = None,
    workers: int = 0,
    loadout_depth: int = 1,
    experimental_cache_dir: Path | None = None,
    run: Any = None,
) -> dict[str, Any]:
    """Export all trained MAP-Elites archives & PoE2 0_5 tree topology to `site/data/`.

    `run` is a `run_context.RunContext`. With it, the export reads and writes only inside the run
    folder, leaves out archives written under other inputs, and may mark a role variant as qualified
    when its final file passes `finalist_qualification.export_claims`. Without it every variant is
    research output: the export still works, and nothing in it is called qualified.
    """
    t0 = time.perf_counter()
    if run is not None:
        from .run_context import check_private
        if Path(cache_dir) == CACHE_DIR:
            cache_dir = run.cache_dir
        if Path(out_dir) == PROJECT_ROOT / "site":
            out_dir = run.site_dir
        check_private({"cache_dir": cache_dir, "out_dir": out_dir}, root=run.root)
        if experimental_cache_dir is not None:
            check_private({"experimental_cache_dir": experimental_cache_dir}, root=run.root)
        run.lock()
    try:
        return _export_static_site(out_dir, cache_dir, top_per_view, enrich_pob, max_new_evals, progress_cb, workers,
                                   loadout_depth, experimental_cache_dir, run)
    finally:
        if run is not None:
            run.unlock()


def _export_static_site(
    out_dir: Path,
    cache_dir: Path,
    top_per_view: int,
    enrich_pob: bool,
    max_new_evals: int,
    progress_cb: Callable[[int, int, str], None] | None,
    workers: int,
    loadout_depth: int,
    experimental_cache_dir: Path | None,
    run: Any,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    out_dir = Path(out_dir).resolve()
    cache_dir = Path(cache_dir).resolve()
    gd = load_game_data(cache_dir, auto_extract=False)
    # A pinned export prices from its own folder. An unpinned one keeps the historical default.
    econ = load_economy_snapshot(cache_dir=cache_dir, allow_network=False) if run is not None else load_economy_snapshot(allow_network=False)
    run_manifest_id = run.manifest_id if run is not None else None
    unpinned_reason = ("no_current_manifest" if run is None else
                       "" if run.current_production() else "analysis_or_historical_run")
    fallback_bids: set[str] = set()
    derived_bids: set[str] = set()

    data_dir = out_dir / "data"
    exports_dir = data_dir / "exports"
    data_dir.mkdir(parents=True, exist_ok=True)
    exports_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")

    # 1. Tree topology + 1.0 new-content manifest
    topo = build_tree_topology(cache_dir=cache_dir)
    tree_filename = f"tree_{gd.tree_version}.json"
    (data_dir / tree_filename).write_text(json.dumps(topo, separators=(",", ":")), encoding="utf-8")
    new_in_1_0 = _compute_new_in_1_0(gd)
    new10_cls_set = set(new_in_1_0["classes"])
    new10_asc_set = set(new_in_1_0["ascendancies"])
    new10_gem_set = set(new_in_1_0["gems"])
    new10_base_set = set(new_in_1_0["bases"])
    new10_uniq_set = set(new_in_1_0["uniques"])

    # 2. Load all raw archives on disk resiliently (clean progression ladder + SSF)
    raw_archives: dict[tuple[str, str, bool], MAPElitesArchive] = {}
    archive_stats: dict[str, dict[str, Any]] = {}
    from .qualification import QualificationReport, partition

    qualification = QualificationReport()
    for tier_name in (*SITE_EXPORT_TIERS, "endgame_ssf"):
        if tier_name not in BUDGET_TIERS:
            continue
        for ps in ("softcore", "hardcore"):
            for is_1b in (False, True):
                ap = archive_path_for_budget(tier_name, cache_dir, one_button=is_1b, playstyle=ps)
                if ap.exists():
                    arch = _load_archive_resilient(ap)
                    if arch.experimental_search:
                        raise ValueError(f"Experimental archive in official cache: {ap}")
                    owner_id = (arch.inputs or {}).get("manifest_id")
                    if run is not None and owner_id != run_manifest_id:
                        # Results made under other inputs are not mixed into a pinned export.
                        from .qualification import UNKNOWN, EntryEvidence
                        why = "archive_from_other_inputs" if owner_id else "archive_without_manifest"
                        for k in arch.archetypes:
                            qualification.add(EntryEvidence(f"{ap.name}::{k}", ps, UNKNOWN, (why,)))
                        archive_stats[ap.name] = {
                            "tier": tier_name, "playstyle": ps, "oneButton": is_1b, "episodes": arch.total_episodes,
                            "archetypes": len(arch.archetypes), "qualified": 0, "cells": len(arch.cells), "quarantined": why,
                        }
                        continue
                    # Official lists only ever see entries with explicit, complete evidence for this role.
                    # The archive file keeps every row. Exclusions and reasons go to qualification.json.
                    stored_archetypes = len(arch.archetypes)
                    arch.archetypes, _ = partition(
                        ((f"{ap.name}::{k}", e) for k, e in arch.archetypes.items()), role=ps, report=qualification,
                    )
                    arch.archetypes = {k.split("::", 1)[1]: e for k, e in arch.archetypes.items()}
                    archive_stats[ap.name] = {
                        "tier": tier_name, "playstyle": ps, "oneButton": is_1b, "episodes": arch.total_episodes,
                        "archetypes": stored_archetypes, "qualified": len(arch.archetypes), "cells": len(arch.cells),
                    }
                    if arch.archetypes:
                        for _ak_s, _ent_s in arch.archetypes.items():
                            _cls_s = gd.classes_by_name.get(_ent_s.class_name)
                            if _cls_s is not None:
                                (
                                    _ent_s.main_nodes,
                                    _ent_s.weapon_set1_nodes,
                                    _ent_s.weapon_set2_nodes,
                                ) = sanitize_ci_es_bypass_nodes(
                                    gd,
                                    _cls_s.start_node_id,
                                    _ent_s.ascendancy_name,
                                    _ent_s.ascendancy_nodes,
                                    _ent_s.main_nodes,
                                    _ent_s.weapon_set1_nodes,
                                    _ent_s.weapon_set2_nodes,
                                )
                        raw_archives[(tier_name, ps, is_1b)] = arch
                        if ps == "softcore":
                            raw_archives[(tier_name, "balanced", is_1b)] = arch

    # 3. Assemble Unified Single-Build Pool across canonical Endgame discovery spine (plus SC/HC/1B variants)
    unique_builds: dict[str, tuple[ArchiveEntry, str, str, bool]] = {}
    alt_entries_by_bid: dict[str, dict[str, ArchiveEntry]] = {}
    legacy_aliases: dict[str, str] = {}
    views_out: dict[str, dict[str, Any]] = {}

    # Pick canonical discovery tier (Endgame first; fallback gracefully if only lower-tier archive exists)
    canonical_tier = "endgame"
    for cand_t in ("endgame", "mid_game", "league_start", "ssf"):
        if any(k[0] == cand_t for k in raw_archives):
            canonical_tier = cand_t
            break

    bal_std_arch = raw_archives.get((canonical_tier, "balanced", False))
    sc_std_arch = raw_archives.get((canonical_tier, "softcore", False))
    hc_std_arch = raw_archives.get((canonical_tier, "hardcore", False))

    bal_map: dict[str, ArchiveEntry] = dict(bal_std_arch.archetypes) if bal_std_arch else {}
    sc_map: dict[str, ArchiveEntry] = dict(sc_std_arch.archetypes) if sc_std_arch else {}
    hc_map: dict[str, ArchiveEntry] = dict(hc_std_arch.archetypes) if hc_std_arch else {}

    all_std_keys: set[str] = set(bal_map) | set(sc_map) | set(hc_map)
    per_asc_limit = min(13, max(1, (top_per_view * 13) // 20))

    selected_std_keys: set[str] = set()
    for ps_sel, primary_map in (("balanced", bal_map), ("softcore", sc_map), ("hardcore", hc_map)):
        scored_sel: list[tuple[float, float, str, ArchiveEntry]] = []
        for akey in all_std_keys:
            e_cand = primary_map.get(akey) or bal_map.get(akey) or sc_map.get(akey) or hc_map.get(akey)
            if e_cand is None or e_cand.effective_dps <= 1.0:
                continue
            g_cand = gd.gems_by_name.get(e_cand.main_skill)
            if g_cand is not None and requires_runic_ward_pool(g_cand):
                c_rares_cand = getattr(e_cand, "custom_rare_items", None) or {}
                if not any("maximum runic ward" in str(v).lower() for v in (c_rares_cand.values() if isinstance(c_rares_cand, dict) else ())):
                    continue
            vs_c = e_cand.fitness if (akey in primary_map) else score_entry_for_playstyle(e_cand, ps_sel)
            scored_sel.append((round(vs_c, 2), e_cand.effective_dps, akey, e_cand))
        scored_sel.sort(reverse=True)
        for _, _, akey, _ in scored_sel[:top_per_view]:
            selected_std_keys.add(akey)
        seen_sk_sel: set[str] = set()
        for _, _, akey, ec in scored_sel:
            if ec.main_skill in seen_sk_sel:
                continue
            seen_sk_sel.add(ec.main_skill)
            selected_std_keys.add(akey)
            if len(seen_sk_sel) >= top_per_view:
                break
        seen_asc_sel: dict[str, set[str]] = {}
        for _, _, akey, ec in scored_sel:
            aset = seen_asc_sel.setdefault(ec.ascendancy_name, set())
            if ec.main_skill in aset or len(aset) >= per_asc_limit:
                continue
            aset.add(ec.main_skill)
            selected_std_keys.add(akey)
        for _, _, akey, ec in [r for r in scored_sel if getattr(r[3], "discovered_combo", None)][:32]:
            selected_std_keys.add(akey)

    # Also ensure top starter/mid/endgame_ssf archetypes that exist in canonical_tier are retained in the unified showcase
    for low_t in ("endgame_ssf", "ssf", "league_start", "mid_game"):
        low_arch = raw_archives.get((low_t, "balanced", False))
        if low_arch is None:
            continue
        low_top = sorted(
            (e for e in low_arch.archetypes.values() if e.effective_dps > 1.0),
            key=lambda x: (x.fitness, x.effective_dps),
            reverse=True,
        )[:top_per_view]
        for le in low_top:
            if le.archetype_key in all_std_keys:
                selected_std_keys.add(le.archetype_key)

    for akey in sorted(selected_std_keys):
        e_base = bal_map.get(akey) or sc_map.get(akey) or hc_map.get(akey)
        if e_base is None:
            continue
        bid = _slugify(akey)
        unique_builds[bid] = (e_base, canonical_tier, "balanced", False)
        alts_here: dict[str, ArchiveEntry] = {}
        if akey in sc_map and sc_map[akey] is not e_base:
            alts_here["softcore"] = sc_map[akey]
        if akey in hc_map and hc_map[akey] is not e_base:
            alts_here["hardcore"] = hc_map[akey]
        if alts_here:
            alt_entries_by_bid[bid] = alts_here
        for lt in ("endgame", "mid_game", "league_start", "ssf"):
            for lps in ("balanced", "softcore", "hardcore"):
                legacy_aliases[_slugify(f"{lt}_{lps}_std_{akey}")] = bid
                legacy_aliases[_slugify(f"{lt}_{lps}_1b_{akey}")] = bid

    # One-Button unified builds (reuse std build when already pure 1-button; create `1b_<akey>` when dedicated or stripped)
    ded_1b_maps: dict[str, dict[str, ArchiveEntry]] = {}
    for ps_1b in ("balanced", "softcore", "hardcore"):
        a_1b = raw_archives.get((canonical_tier, ps_1b, True))
        ded_1b_maps[ps_1b] = dict(a_1b.archetypes) if a_1b else {}

    rivals: dict[str, str] = {}
    cand_1b_by_key: dict[str, tuple[ArchiveEntry, bool]] = {}
    for akey in all_std_keys:
        e_c = bal_map.get(akey) or sc_map.get(akey) or hc_map.get(akey)
        if e_c is None or e_c.effective_dps <= 1.0:
            continue
        g_obj = gd.gems_by_name.get(e_c.main_skill)
        if g_obj and is_one_button_skill(g_obj)[0] and e_c.main_skill.lower() != "twister":
            cand_1b_by_key[akey] = (e_c, False)
    for ps_1b in ("softcore", "hardcore", "balanced"):
        for akey, e_d in ded_1b_maps[ps_1b].items():
            if e_d.effective_dps <= 1.0:
                continue
            g_obj = gd.gems_by_name.get(e_d.main_skill)
            if g_obj and is_one_button_skill(g_obj)[0] and e_d.main_skill.lower() != "twister":
                cand_1b_by_key[akey] = (e_d, True)

    scored_1b: list[tuple[float, float, str, ArchiveEntry, bool]] = []
    for akey, (e_1c, is_ded) in cand_1b_by_key.items():
        scored_1b.append((round(e_1c.fitness, 2), e_1c.effective_dps, akey, e_1c, is_ded))
    scored_1b.sort(reverse=True)

    selected_1b_keys: set[str] = {r[2] for r in scored_1b[:top_per_view]}
    seen_1b_sk: set[str] = set()
    for _, _, akey, ec, _ in scored_1b:
        if ec.main_skill in seen_1b_sk:
            continue
        seen_1b_sk.add(ec.main_skill)
        selected_1b_keys.add(akey)
        if len(seen_1b_sk) >= top_per_view:
            break
    seen_1b_asc: dict[str, set[str]] = {}
    for _, _, akey, ec, _ in scored_1b:
        aset = seen_1b_asc.setdefault(ec.ascendancy_name, set())
        if ec.main_skill in aset or len(aset) >= per_asc_limit:
            continue
        aset.add(ec.main_skill)
        selected_1b_keys.add(akey)

    for akey in sorted(selected_1b_keys):
        e_1c, is_ded = cand_1b_by_key[akey]
        std_bid = _slugify(akey)
        if (
            not is_ded
            and std_bid in unique_builds
            and bool(unique_builds[std_bid][0].one_button)
            and not unique_builds[std_bid][0].clear_skill
            and not unique_builds[std_bid][0].combo_partner
        ):
            # Standard unified build is already pure 1-button -> no duplicate file needed!
            continue
        bid_1b = _slugify(f"1b_{akey}")
        e_1b_clean, derived = _one_button_copy(e_1c)
        if derived:
            derived_bids.add(bid_1b)
        unique_builds[bid_1b] = (e_1b_clean, canonical_tier, "balanced", True)
        general = bal_map.get(akey) or sc_map.get(akey) or hc_map.get(akey)
        if is_ded and general is not None and general.fitness > e_1c.fitness + BORROW_LEAD:
            # The one-button list saw less training. Price the general build without its second skill as well and
            # keep whichever page scores higher.
            rivals[bid_1b] = f"{bid_1b}:general"
            unique_builds[rivals[bid_1b]] = (_one_button_copy(general)[0], canonical_tier, "balanced", True)
        alts_1b: dict[str, ArchiveEntry] = {}
        for ps_k in ("softcore", "hardcore"):
            ae = ded_1b_maps[ps_k].get(akey)
            if ae is not None and ae is not e_1c:
                alts_1b[ps_k] = _one_button_copy(ae)[0]
        if alts_1b:
            alt_entries_by_bid[bid_1b] = alts_1b
            if bid_1b in rivals and "hardcore" in alts_1b:
                alt_entries_by_bid[rivals[bid_1b]] = {"hardcore": alts_1b["hardcore"]}
        for lt in ("endgame", "mid_game", "league_start", "ssf"):
            for lps in ("balanced", "softcore", "hardcore"):
                legacy_aliases[_slugify(f"{lt}_{lps}_1b_{akey}")] = bid_1b
                if std_bid not in unique_builds:
                    legacy_aliases[_slugify(f"{lt}_{lps}_std_{akey}")] = bid_1b

    # The best builds trained for a smaller budget get their own page, listed under that budget alone. An endgame
    # build with weaker gear is another build, and usually a worse one.
    budget_only: dict[str, str] = {}
    for low_t, lens in (("league_start", "league_start"), ("mid_game", "mid_game"), ("ssf", "ssf"), ("endgame_ssf", "ssf")):
        low_arch = raw_archives.get((low_t, "softcore", False))
        if low_t == canonical_tier or low_arch is None:
            continue
        rows_low = sorted((e for e in low_arch.archetypes.values() if e.effective_dps > 1.0),
                          key=lambda x: (x.fitness, x.effective_dps), reverse=True)
        for e_low in rows_low[:BUDGET_PAGES]:
            bid = _slugify(f"{lens}_{e_low.archetype_key}")
            if bid not in unique_builds:
                budget_only[bid] = lens
                unique_builds[bid] = (e_low, low_t, "balanced", False)

    experiments = {}
    if experimental_cache_dir is not None:
        for bid, row, evidence in _experimental_candidates(Path(experimental_cache_dir), top_per_view):
            if bid in unique_builds:
                raise ValueError(f"Conflicting experimental build ID: {bid}")
            experiments[bid] = evidence
            unique_builds[bid] = row

    # 4. Cached lightweight single-worker PoB2 enrichment (strict signature validation)
    eval_cache_path = cache_dir / "site_eval_cache.json"
    eval_cache: dict[str, Any] = load_derived_cache(eval_cache_path)

    from poe2_engine.loadout_catalog import search_revision

    runtime_pin_ck = search_revision(cache_dir, econ, guide=True)

    alt_partner_entries_by_bid = _collect_alt_partner_entries(
        unique_builds, alt_entries_by_bid, bal_std_arch, sc_std_arch, hc_std_arch,
        raw_archives=raw_archives,
    )

    expected_sigs: dict[str, str] = {}
    pending_evals: list[tuple[str, str, ArchiveEntry, str, str, bool]] = []
    for bid, (e, stier, sps, s1b) in unique_builds.items():
        sig = _compute_entry_eval_sig(gd, runtime_pin_ck, bid, e, s1b, alt_entries_by_bid.get(bid))
        expected_sigs[bid] = sig
        cached = eval_cache.get(bid)
        needs_combo_ablation = (
            isinstance(getattr(e, "discovered_combo", None), dict)
            and bool(e.discovered_combo.get("pieces"))
            and isinstance(cached, dict)
            and "combo_ablation" not in cached
        )
        if not _fresh_site_evaluation(cached, sig) or needs_combo_ablation:
            pending_evals.append((bid, sig, e, stier, sps, s1b))

    for bid, pv_list in alt_partner_entries_by_bid.items():
        _, stier, _sps, _s1b = unique_builds[bid]
        for role, pname, pv_entry in pv_list:
            pv_key = _partner_variant_cache_key(bid, role, pname)
            pv_alts = {role: pv_entry}
            pv_sig = _compute_entry_eval_sig(gd, runtime_pin_ck, pv_key, pv_entry, False, pv_alts)
            expected_sigs[pv_key] = pv_sig
            if not _fresh_site_evaluation(eval_cache.get(pv_key), pv_sig):
                pending_evals.append((pv_key, pv_sig, pv_entry, stier, role, False))
                alt_entries_by_bid[pv_key] = pv_alts
    pending_evals.sort(
        key=lambda row: (
            bool(getattr(row[2], "discovered_combo", None)),
            TIER_META.get(row[3], {}).get("order", 0),
            row[2].fitness,
        ),
        reverse=True,
    )

    new_evals_done = 0
    if enrich_pob and pending_evals:
        to_eval = pending_evals[:max_new_evals]
        eff_workers = workers if workers > 0 else min(24, max(1, (os.cpu_count() or 8) - 4))
        if len(to_eval) <= 2 or eff_workers <= 1:
            orig_cwd = os.getcwd()
            worker = PoBWorker()
            try:
                for idx, (bid, sig, e, stier, _sps, s1b) in enumerate(to_eval, start=1):
                    if progress_cb:
                        progress_cb(idx, len(to_eval), f"{e.ascendancy_name} {e.main_skill} ({stier})")
                    try:
                        res_obj = _enrich_single_build_entry(
                            worker, gd, econ, sig, e, stier, s1b, alt_entries=alt_entries_by_bid.get(bid)
                        )
                        if res_obj is not None:
                            eval_cache[bid] = res_obj
                            new_evals_done += 1
                    except Exception:
                        pass
                    if new_evals_done > 0 and new_evals_done % 25 == 0:
                        atomic_write_json(eval_cache_path, eval_cache, indent=None, keep_backup=False)
            finally:
                worker.close()
                os.chdir(orig_cwd)
        else:
            econ_dict = econ.to_dict()
            cache_dir_str = str(cache_dir)
            pool_workers = min(eff_workers, len(to_eval))
            tasks = [
                (
                    bid,
                    sig,
                    e.to_dict(),
                    stier,
                    s1b,
                    cache_dir_str,
                    econ_dict,
                    {k: v.to_dict() for k, v in (alt_entries_by_bid.get(bid) or {}).items()},
                )
                for (bid, sig, e, stier, _sps, s1b) in to_eval
            ]
            with concurrent.futures.ProcessPoolExecutor(max_workers=pool_workers) as pool:
                futs = {pool.submit(_enrich_site_build_worker_task, t): t[0] for t in tasks}
                for done_idx, fut in enumerate(concurrent.futures.as_completed(futs), start=1):
                    bid_out, res_obj = fut.result()
                    if progress_cb:
                        progress_cb(done_idx, len(to_eval), bid_out)
                    if res_obj is not None:
                        eval_cache[bid_out] = res_obj
                        new_evals_done += 1
                        if new_evals_done % 50 == 0:
                            atomic_write_json(eval_cache_path, eval_cache, indent=None, keep_backup=False)
        atomic_write_json(eval_cache_path, eval_cache, indent=None, keep_backup=False)

    # 5. Build serialized unified build records + per-build lazy export files + power curves + lens views
    builds_out: dict[str, dict[str, Any]] = {}
    exports_by_bid: dict[str, dict[str, Any]] = {}
    entries_by_bid: dict[str, ArchiveEntry] = {}
    referenced_gems: set[str] = set()
    referenced_uniques: set[str] = set()
    active_export_files: set[str] = set()

    granted_asc_skills = extract_ascendancy_granted_skills(gd)
    synergy_graph = get_synergy_graph(gd)

    priced_as: dict[str, str] = {}  # page -> cache key, where the page shows its rival

    def _get_fresh_cached_ev(bid_key: str) -> dict[str, Any] | None:
        rec = eval_cache.get(priced_as.get(bid_key, bid_key))
        exp_sig = expected_sigs.get(bid_key)
        if exp_sig and _fresh_site_evaluation(rec, exp_sig):
            return rec
        return None

    settled = _settle_rivals(rivals, unique_builds, alt_entries_by_bid, _get_fresh_cached_ev)
    for bid, rival in settled.items():
        expected_sigs[bid], priced_as[bid] = expected_sigs[rival], rival
        derived_bids.add(bid)
    for bid in _drop_idle_pages(unique_builds, legacy_aliases, _get_fresh_cached_ev):
        alt_entries_by_bid.pop(bid, None)
        derived_bids.discard(bid)

    # Never overwrite previously calculated DPS and share codes with archive estimates
    # after a verifier upgrade, an evaluation failure or a partial refresh.
    missing = [bid for bid in unique_builds if not _get_fresh_cached_ev(bid)]
    if missing:
        raise RuntimeError(
            f"Site refresh incomplete for {len(missing)} builds ({', '.join(missing[:4])}). "
            "Run export-site with PoB enrichment to finish. Existing build data was preserved."
        )

    if enrich_pob and _add_mechanic_evidence([
        (eval_cache[priced_as.get(bid, bid)]["variants"][key], row[3])
        for bid, row in unique_builds.items()
        for key in ("softcore", "hardcore", "balanced")
    ], cache_dir, workers, progress_cb):
        atomic_write_json(eval_cache_path, eval_cache, indent=None, keep_backup=False)

    for bid, (e, stier, sps, s1b) in unique_builds.items():
        entries_by_bid[bid] = e
        cls = gd.find_class(e.class_id)
        asc = gd.find_ascendancy(cls, e.ascendancy_name)
        target_gem = gd.find_gem(e.main_skill)
        spec, gear, raw_skills, gear_slots = _reconstruct_spec_and_gear(gd, econ, e, stier, s1b)
        cached_ev = _get_fresh_cached_ev(bid)
        ev_stats = cached_ev.get("stats") if cached_ev else None
        raw_skills_src = (
            cached_ev.get("final_skills")
            if (cached_ev and isinstance(cached_ev.get("final_skills"), list) and cached_ev["final_skills"])
            else raw_skills
        )
        skill_groups = _format_skill_groups(gd, raw_skills_src, e)

        for grp in skill_groups:
            for g in grp["gems"]:
                referenced_gems.add(g["n"])
        if cached_ev and cached_ev.get("main_count") and skill_groups and skill_groups[0]["gems"]:
            c_main = int(cached_ev["main_count"])
            for g_ui in skill_groups[0]["gems"][1:]:
                g_ui.pop("c", None)
            if c_main > 1:
                skill_groups[0]["gems"][0]["c"] = c_main
            else:
                skill_groups[0]["gems"][0].pop("c", None)
        if cached_ev and isinstance(cached_ev.get("group_counts"), dict):
            g_cnts = cached_ev["group_counts"]
            for grp in skill_groups[1:]:
                c_val = g_cnts.get(grp.get("label", ""))
                if c_val and grp.get("gems"):
                    grp["gems"][0]["c"] = int(c_val)

        tier_cfg = _resolve_tier_with_level(BUDGET_TIERS.get(stier, BUDGET_TIERS["endgame"]), e.character_level or None)
        char_lvl = e.character_level or tier_cfg.character_level

        # Resolve final endgame gear slots (keeping Jewel & attaching verified PoE2 Trade2 search slugs)
        raw_endgame_slots = list(cached_ev.get("gear_slots")) if (cached_ev and cached_ev.get("gear_slots")) else list(gear_slots)
        if not any(str(it.get("slot", "")) in ("Jewel", "Unique Jewel") for it in raw_endgame_slots):
            if gear.unique_jewel_raw:
                raw_endgame_slots.append(_parse_item_summary(gear.unique_jewel_raw, "Unique Jewel"))
            elif gear.jewel_raw:
                raw_endgame_slots.append(_parse_item_summary(gear.jewel_raw, "Jewel"))
        resolved_gear_slots = _attach_trade_links(
            raw_endgame_slots,
            gd=gd,
            max_level=char_lvl,
            stage_tier=tier_cfg.rare_tier,
            drop_swaps=False,
        )

        eff_m_rec, eff_w1_rec, eff_w2_rec = sanitize_ci_es_bypass_nodes(
            gd,
            cls.start_node_id,
            asc.name,
            e.ascendancy_nodes,
            e.main_nodes,
            [] if (s1b or e.one_button) else e.weapon_set1_nodes,
            [] if (s1b or e.one_button) else e.weapon_set2_nodes,
        )
        ws_meta_rec = classify_weapon_set2_candidates(
            raw_skills_src,
            gd,
            asc_nodes=e.ascendancy_nodes,
            one_button=bool(s1b or e.one_button),
        )
        if ws_meta_rec["mode"] == "none" or not ws_meta_rec["group_indices"] or not eff_w2_rec:
            eff_w1_rec = []
            eff_w2_rec = []
            ws1_lbl_rec = ""
            ws2_lbl_rec = ""
            ws2_sks_rec: list[str] = []
            for grp_u in skill_groups:
                grp_u.pop("ws", None)
        else:
            ws1_lbl_rec = str(ws_meta_rec["ws1_label"])
            ws2_lbl_rec = str(ws_meta_rec["ws2_label"])
            ws2_sks_rec = [str(x) for x in ws_meta_rec["skill_names"]]
            ws2_sks_low_rec = {x.lower() for x in ws2_sks_rec}
            for gi_u, grp_u in enumerate(skill_groups):
                g0_nm_u = str((grp_u.get("gems") or [{}])[0].get("n") or "").strip().lower()
                if gi_u == 0:
                    grp_u["ws"] = 1
                elif g0_nm_u in ws2_sks_low_rec:
                    grp_u["ws"] = 2
                else:
                    grp_u.pop("ws", None)

        # 9-Stage Lifecycle roadmap (Headless PoB2 verified stages when cached_ev.lifecycle is present)
        lifecycle_cached = cached_ev.get("lifecycle") if isinstance(cached_ev, dict) else None
        if isinstance(lifecycle_cached, dict) and isinstance(lifecycle_cached.get("stages"), list) and len(lifecycle_cached["stages"]) == len(UNIFIED_LIFECYCLE_CHECKPOINTS):
            leveling_stages = copy.deepcopy(lifecycle_cached["stages"])
            for idx_cp, cp_def in enumerate(UNIFIED_LIFECYCLE_CHECKPOINTS):
                leveling_stages[idx_cp]["label"] = cp_def.label
            # Keep final stage gearSlots & progressive Weapon Set slices synced cleanly
            ws2_low_set_stg = {x.lower() for x in ws2_sks_rec}
            fin_clear_grp = next((g for g in skill_groups if str(g.get("role") or "") == "clear" and g.get("gems")), None)
            for idx_st, stg_obj in enumerate(leveling_stages[:-1]):
                st_lvl_c = int(stg_obj.get("level") or 1)
                st_nodes_raw = [int(x) for x in (stg_obj.get("nodes") or ())]
                st_asc_n = [n for n in st_nodes_raw if gd.nodes.get(n, {}).get("ascendancyName")]
                if fin_clear_grp is not None and not (s1b or e.one_button) and st_lvl_c >= 20:
                    cl_nm_c = str(fin_clear_grp["gems"][0].get("n") or "")
                    cl_g_c = gd.gems_by_name.get(cl_nm_c)
                    existing_st_low = {str(sg.get("name") or "").strip().lower() for sg in (stg_obj.get("skillGroups") or ())}
                    if (
                        cl_g_c is not None
                        and cl_nm_c.lower() not in existing_st_low
                        and gd.is_skill_unlocked(
                            cl_g_c,
                            st_lvl_c,
                            ascendancy_name=asc.name,
                            allocated_asc_nodes=st_asc_n,
                            max_asc_points=len(st_asc_n),
                        )
                    ):
                        st_act_g = gd.gems_by_name.get(str(stg_obj.get("skill") or ""))
                        st_wt_ok = (not cl_g_c.weapon_types) or (
                            st_act_g is not None and bool(set(cl_g_c.weapon_types) & set(st_act_g.weapon_types))
                        )
                        if st_wt_ok:
                            cp_def_c = UNIFIED_LIFECYCLE_CHECKPOINTS[min(idx_st, len(UNIFIED_LIFECYCLE_CHECKPOINTS) - 1)]
                            cl_sup_cap = 1 if st_lvl_c < 35 else (2 if st_lvl_c < 60 else 3)
                            cl_sups_c = [
                                str(gs["n"])
                                for gs in fin_clear_grp["gems"][1:]
                                if (gd.gems_by_name.get(str(gs["n"])) is not None and gd.gems_by_name[str(gs["n"])].req_level <= st_lvl_c)
                            ][:cl_sup_cap]
                            stg_obj.setdefault("skillGroups", []).append({
                                "name": cl_g_c.name,
                                "supports": cl_sups_c,
                                "level": cp_def_c.gem_level,
                                "quality": 0,
                                "role": "clear",
                                "unlockLevel": gd.skill_unlock_info(cl_g_c, ascendancy_name=asc.name).min_level,
                            })
                old_w2_set = {int(x) for x in (stg_obj.get("ws2") or ())}
                st_main_n = [n for n in st_nodes_raw if n not in set(st_asc_n) and n not in old_w2_set]
                st_w1, st_w2 = _slice_stage_weapon_sets(
                    gd,
                    cls,
                    asc.name,
                    st_asc_n,
                    st_main_n,
                    eff_w1_rec,
                    eff_w2_rec,
                    st_lvl_c,
                    stg_obj.get("skillGroups") or [],
                    ws2_low_set_stg,
                )
                stg_obj["ws1"] = st_w1
                stg_obj["ws2"] = st_w2
                stg_obj["nodes"] = list(dict.fromkeys([*st_main_n, *st_w2, *st_asc_n]))
                for sgi_c, sgrp_c in enumerate(stg_obj.get("skillGroups") or ()):
                    if st_w2 and sgi_c == 0:
                        sgrp_c["ws"] = 1
                    elif st_w2 and str(sgrp_c.get("name") or "").strip().lower() in ws2_low_set_stg:
                        sgrp_c["ws"] = 2
                    else:
                        sgrp_c.pop("ws", None)
            leveling_stages[-1]["ws1"] = list(eff_w1_rec)
            leveling_stages[-1]["ws2"] = list(eff_w2_rec)
            leveling_stages[-1]["nodes"] = list(dict.fromkeys([*eff_m_rec, *eff_w2_rec, *e.ascendancy_nodes]))
            leveling_stages[-1]["gearSlots"] = resolved_gear_slots
            leveling_stages[-1]["skillGroups"] = [
                {
                    "name": str(grp["gems"][0]["n"]),
                    "supports": [str(g_sub["n"]) for g_sub in grp["gems"][1:]],
                    "level": tier_cfg.gem_level,
                    "quality": tier_cfg.gem_quality,
                    "role": str(grp.get("role") or "utility"),
                    **({"ws": int(grp["ws"])} if grp.get("ws") in (1, 2) and eff_w2_rec else {}),
                }
                for grp in skill_groups
                if grp.get("gems")
            ]
        else:
            leveling_stages = _build_leveling_roadmap(
                gd,
                cls,
                asc,
                target_gem,
                e,
                stier,
                skill_groups,
                endgame_gear_slots=resolved_gear_slots,
                econ=econ,
            )

        # Attach offline Waystone mapping checks (T10 / T15 / T15 6-Mod) to Stages 7-9 if not yet populated
        if len(leveling_stages) >= 3:
            try:
                from poe2_engine.sim import _skill_coverage_factor
                from poe2_engine.waystone_map_benchmark import evaluate_waystone_stage_summary

                clear_gem_ws = gd.gems_by_name.get(e.clear_skill) if getattr(e, "clear_skill", "") else None
                cov_ws = _skill_coverage_factor(clear_gem_ws or target_gem)
                ms_pct_ev = (cached_ev or {}).get("move_speed_pct")
                ms_mod_end = max(
                    0.8,
                    (1.0 + float(ms_pct_ev) / 100.0)
                    if ms_pct_ev is not None
                    else float(getattr(e, "move_speed_mod", 1.18) or 1.18),
                )
                ev_life_val = (cached_ev or {}).get("life")
                ev_es_val = (cached_ev or {}).get("energy_shield")
                end_pool_est = max(
                    1200.0,
                    float(ev_life_val if ev_life_val is not None else (getattr(e, "life", 2500.0) or 2500.0))
                    + float(ev_es_val if ev_es_val is not None else (getattr(e, "energy_shield", 0.0) or 0.0)),
                )
                ws_stage_specs = (
                    (len(leveling_stages) - 3, "t10", max(0.85, ms_mod_end - 0.08), 0.72),
                    (len(leveling_stages) - 2, "t15", max(0.90, ms_mod_end - 0.04), 0.86),
                    (len(leveling_stages) - 1, "t15_juiced", ms_mod_end, 1.00),
                )
                for stg_i, ws_scen, stg_ms, pool_scale in ws_stage_specs:
                    stg_obj = leveling_stages[stg_i]
                    if stg_obj.get("pobDps") and not isinstance(stg_obj.get("waystoneCheck"), dict):
                        stg_obj["waystoneCheck"] = evaluate_waystone_stage_summary(
                            ws_scen,
                            clear_dps=float(stg_obj.get("pobDps") or 1000.0),
                            boss_dps=float(stg_obj.get("pobDps") or 1000.0),
                            move_speed_mod=stg_ms,
                            coverage_factor=cov_ws,
                            phys_max_hit=float(stg_obj.get("physMaxHit") or 3000.0),
                            ele_max_hit=float(stg_obj.get("eleMaxHit") or 9000.0),
                            pool=max(900.0, min(float(stg_obj.get("pobEhp") or end_pool_est) * 0.45, end_pool_est * pool_scale)),
                        )
            except Exception:
                pass
        for stg in leveling_stages:
            referenced_gems.add(stg["skill"])
            for sn in stg["supports"]:
                referenced_gems.add(sn)
            for spn in stg["spiritGems"]:
                referenced_gems.add(spn)
            for sgrp in stg.get("skillGroups", []):
                if sgrp.get("name"):
                    referenced_gems.add(str(sgrp["name"]))
                for sgsn in sgrp.get("supports", []):
                    referenced_gems.add(str(sgsn))

        was_cp_pruned = e.partner_was_pruned
        live_pair = None if was_cp_pruned else synergy_graph.resolve_combo_partner(target_gem, one_button=s1b)
        live_cp = e.combo_partner or (live_pair.partner_skill if live_pair else "")
        raw_cm = e.combo_mechanic or (live_pair.mechanic if live_pair else "")
        live_cm = _validate_combo_mechanic(
            gd,
            target_gem.name,
            live_cp,
            raw_cm,
            live_pair_mechanic=(live_pair.mechanic if (live_pair and live_pair.partner_skill == live_cp) else ""),
        )
        # Resolve keystones, ascendancy notables, anoint node ID (excluding stripped Wildsurge Incantation on sustained storms)
        is_sustained_storm_exp = "storm" in target_gem.tags and "duration" in target_gem.tags
        keystone_nodes = [
            nid
            for nid in (*e.main_nodes, *e.weapon_set2_nodes)
            if gd.nodes.get(nid, {}).get("isKeystone")
            and not (
                is_sustained_storm_exp
                and str(gd.nodes.get(nid, {}).get("name", "")).strip().lower() == "wildsurge incantation"
            )
        ]
        asc_notable_nodes = [
            nid
            for nid in e.ascendancy_nodes
            if gd.nodes.get(nid, {}).get("isNotable")
        ]
        resolved_anoint = (cached_ev.get("anoint_notable") if cached_ev and cached_ev.get("anoint_notable") else None) or gear.anoint_notable or e.anoint_notable or ""
        anoint_nid = topo["notablesByName"].get(resolved_anoint.lower()) if resolved_anoint else None

        # Ascendancy-granted skills allocated on this build
        alloc_asc_set = set(e.ascendancy_nodes)
        asc_granted_active = [
            {"skill": sname, "nodeId": nid}
            for (aname, sname), nid in granted_asc_skills.items()
            if aname == asc.name and nid in alloc_asc_set
        ]

        discovered_combo_obj = (
            dict(e.discovered_combo)
            if isinstance(getattr(e, "discovered_combo", None), dict) and e.discovered_combo
            else None
        )
        if discovered_combo_obj is not None:
            # Verify every claimed combo piece actually exists on this exported build (never show unequipped
            # uniques like Perfidy on League Start, incompatible buffs like Trinity on Flameblast, or 1-piece 'combos'!)
            present_gems_low = {
                str(g_ui.get("n", "")).strip().lower()
                for grp_ui in skill_groups
                for g_ui in (grp_ui.get("gems") or ())
                if g_ui.get("n")
            }
            present_uniques_low = {
                str(u_it.get("name", "")).strip().lower()
                for u_it in _index_uniques(e.equipped_uniques, resolved_gear_slots)
                if u_it.get("name")
            }
            present_ks_low = {
                str((gd.nodes.get(nid) or {}).get("name", "")).strip().lower()
                for nid in keystone_nodes
            } | {str(k).strip().lower() for k in (e.keystones or ())}
            present_asc_notables_low = {
                str((gd.nodes.get(nid) or {}).get("name", "")).strip().lower()
                for nid in asc_notable_nodes
            }
            stat_axis_low = str(getattr(e, "stat_axis", "") or "").strip().lower()
            valid_pieces: list[str] = []
            for raw_p in (discovered_combo_obj.get("pieces") or ()):
                p_str = str(raw_p or "").strip()
                if not p_str:
                    continue
                p_low = p_str.lower()
                is_present = (
                    p_low in present_gems_low
                    or p_low in present_uniques_low
                    or p_low in present_ks_low
                    or p_low in present_asc_notables_low
                    or (stat_axis_low and ("stacker" in p_low or stat_axis_low.split("_")[0] in p_low))
                )
                if not is_present and "(" in p_low and p_low.endswith(")"):
                    inner_notable = p_low.split("(", 1)[1][:-1].strip()
                    if p_low.startswith(asc.name.lower()) and inner_notable in present_asc_notables_low:
                        is_present = True
                if is_present and p_str not in valid_pieces:
                    valid_pieces.append(p_str)
            if len(valid_pieces) < 2 or (gd.gem_consumes_freeze(target_gem, e.supports) and not live_cp):
                discovered_combo_obj = None
            else:
                discovered_combo_obj["pieces"] = valid_pieces
                ab_ev = cached_ev.get("combo_ablation") if isinstance(cached_ev, dict) else None
                if not isinstance(ab_ev, dict):
                    # Strictly forbid unmeasured / synthetic fallback multipliers: no measurement evidence -> no combo badge!
                    discovered_combo_obj = None
                else:
                    m_dps = float(ab_ev.get("dps_lift", 1.0) or 1.0)
                    m_ehp = float(ab_ev.get("ehp_lift", 1.0) or 1.0)
                    if m_dps < 1.08 and m_ehp < 1.10:
                        # Combo pieces did not produce a meaningful witnessed DPS or EHP lift on the final character
                        discovered_combo_obj = None
                    else:
                        honest_dps_val = round(ev_stats["effective_dps"] if (ev_stats and "effective_dps" in ev_stats) else e.effective_dps, 0)
                        honest_ehp_val = round(ev_stats["total_ehp"] if (ev_stats and "total_ehp" in ev_stats) else e.total_ehp, 0)
                        ab_dps_val = round(float(ab_ev.get("ablated_paid_dps", honest_dps_val) or honest_dps_val), 0)
                        ab_ehp_val = round(float(ab_ev.get("ablated_ehp", honest_ehp_val) or honest_ehp_val), 0)
                        discovered_combo_obj["dps_lift"] = round(m_dps, 2) if abs(m_dps - 1.0) >= 0.05 else 1.0
                        discovered_combo_obj["ehp_lift"] = round(m_ehp, 2) if abs(m_ehp - 1.0) >= 0.05 else 1.0
                        discovered_combo_obj["synergy_ratio"] = round(max(m_dps, m_ehp), 2)
                        lift_clauses: list[str] = []
                        if abs(m_dps - 1.0) >= 0.05:
                            lift_clauses.append(f"{m_dps:.2f}x paid DPS ({honest_dps_val:,.0f} vs {ab_dps_val:,.0f} without combo)")
                        if abs(m_ehp - 1.0) >= 0.05:
                            lift_clauses.append(f"{m_ehp:.2f}x EHP ({honest_ehp_val:,.0f} vs {ab_ehp_val:,.0f} without combo)")
                        discovered_combo_obj["summary"] = (
                            f"[{cls.name}/{e.ascendancy_name} · {e.main_skill}] "
                            f"Headless PoB2 ablation ({' + '.join(valid_pieces)}): "
                            f"{', '.join(lift_clauses)}."
                        )
        from poe2_engine.data_extractor import is_unviable_sustained_captured_minion

        is_spectre_skill = e.main_skill == "Summon Spectre"
        cap_minion_id = gd.resolve_captured_minion_id(str(getattr(e, "skill_minion_id", "") or ""))
        cap_minion_name = str(getattr(e, "skill_minion_name", "") or "")
        cap_minion = gd.resolve_captured_minion(
            skill_minion_id=cap_minion_id,
            skill_minion_name=cap_minion_name,
            kind=("spectre" if is_spectre_skill else "beast"),
        ) if (cap_minion_id or cap_minion_name) and e.main_skill in ("Summon Spectre", "Tamed Companion") else None
        if cap_minion is not None and is_unviable_sustained_captured_minion(cap_minion):
            cap_minion = None
            cap_minion_id = ""
            cap_minion_name = ""
        if cap_minion is None and e.main_skill in ("Summon Spectre", "Tamed Companion"):
            def_cm_rec = default_captured_minion(gd, target_gem, asc.name)
            if def_cm_rec is not None:
                cap_minion = def_cm_rec
                cap_minion_id = def_cm_rec.id
                cap_minion_name = def_cm_rec.name
        skill_minion_spirit: int | float | None = None
        skill_minion_kind = ""
        skill_minion_hint = ""
        skill_minion_zone = ""
        skill_minion_level = 0
        if cap_minion is not None:
            cap_minion_name = cap_minion.name
            skill_minion_kind = "spectre" if is_spectre_skill else cap_minion.kind
            skill_minion_zone = str(getattr(cap_minion, "min_spawn_zone", "") or "")
            skill_minion_level = int(getattr(cap_minion, "min_spawn_level", 0) or 0)
            where_hint = (
                f" in {skill_minion_zone} (Lv {skill_minion_level}+)"
                if skill_minion_zone and skill_minion_level > 0
                else (f" in {skill_minion_zone}" if skill_minion_zone else "")
            )
            if is_spectre_skill:
                sp_ea = int(round(cap_minion.spectre_reservation))
                skill_minion_spirit = sp_ea
                skill_minion_hint = (
                    f"Bind '{cap_minion.name}'{where_hint} using Bind Spectre — "
                    f"true post-capture reservation is {sp_ea} Spirit per Spectre."
                )
            else:
                pct_ea = round(cap_minion.companion_reservation, 1)
                skill_minion_spirit = pct_ea
                skill_minion_hint = (
                    f"Capture '{cap_minion.name}'{where_hint} using Tame Beast — "
                    f"reserves {pct_ea}% of Maximum Spirit."
                )

        target_unlock_lvl = int(
            gd.skill_unlock_info(
                target_gem,
                ascendancy_name=asc.name,
                skill_minion_id=cap_minion_id,
                skill_minion_name=cap_minion_name,
            ).min_level
        )
        if bid in budget_only and len(leveling_stages) >= 3:
            # The build itself is the last stage of this budget. Stages with other gear would only stand in its way.
            leveling_stages = [*leveling_stages[:-3], leveling_stages[-1]]
            leveling_stages[-1].update(label=f"{TIER_META[budget_only[bid]]['label']} (final gear)",
                                       budgetKey="mid_game" if budget_only[bid] == "mid_game" else "starter")
        pivot_count = sum(1 for stg in leveling_stages if stg.get("pivotedFrom"))
        start_skill = str(leveling_stages[0].get("skill") or e.main_skill) if leveling_stages else e.main_skill
        same_skill_start_to_end = bool(
            leveling_stages
            and pivot_count == 0
            and start_skill == e.main_skill
        )

        fb_hc_stats = {
            "life": ev_stats["life"] if ev_stats else None,
            "es": ev_stats["es"] if ev_stats else None,
            # No measurement means unknown. Capped resistances are never assumed.
            "fireRes": ev_stats["fire_res"] if ev_stats else None,
            "coldRes": ev_stats["cold_res"] if ev_stats else None,
            "lightningRes": ev_stats["lightning_res"] if ev_stats else None,
            "chaosRes": ev_stats["chaos_res"] if ev_stats else None,
            "lifeRegen": ev_stats["life_regen"] if ev_stats else None,
            "chaosMaxHit": ev_stats["chaos_max_hit"] if ev_stats else None,
        }
        variants_cached = cached_ev.get("variants") if isinstance(cached_ev, dict) else None
        notable_by_low_v: dict[str, int] = {
            str(nd.get("name") or "").strip().lower(): int(nid)
            for nid, nd in gd.nodes.items()
            if nd.get("name") and not nd.get("ascendancyName")
        }
        base_end_sig = (
            tuple(eff_m_rec),
            tuple(e.ascendancy_nodes),
            tuple(eff_w1_rec),
            tuple(eff_w2_rec),
        )
        if isinstance(variants_cached, dict) and isinstance(variants_cached.get("balanced"), dict):
            # Balanced aliases Softcore in memory. Detach them so fresh and cached
            # exports consume the same gear and evidence exactly once per variant.
            variants_obj = {key: copy.deepcopy(value) for key, value in variants_cached.items()}
            for ps_v in ("balanced", "softcore", "hardcore"):
                v_rec = variants_obj.get(ps_v)
                if isinstance(v_rec, dict):
                    raw_g_items = v_rec.pop("rawGearItems", None)
                    if isinstance(raw_g_items, list) and raw_g_items:
                        v_parsed_slots = [
                            _parse_item_summary(str(it.get("raw", "")), str(it.get("slot", "")))
                            for it in raw_g_items
                            if isinstance(it, dict) and it.get("raw")
                        ]
                        v_rec["gearSlots"] = _attach_trade_links(
                            v_parsed_slots,
                            gd=gd,
                            max_level=char_lvl,
                            stage_tier=tier_cfg.rare_tier,
                            drop_swaps=False,
                        )
                        for vu in (v_rec.get("uniques") or ()):
                            if isinstance(vu, dict) and vu.get("name"):
                                referenced_uniques.add(str(vu["name"]))
                    v_skill_groups = v_rec.get("skillGroups") or []
                    for v_grp in v_skill_groups:
                        for vg in (v_grp.get("gems") or ()):
                            if vg.get("n"):
                                referenced_gems.add(str(vg["n"]))
                    # Hydrate each variant's OWN exact WS1/WS2 split, anoint, and 9-stage connected tree prefix
                    # so Dedicated HC/SC forks never inherit Softcore WS nodes or jump abruptly at Endgame BiS.
                    v_raw_main = [int(n) for n in (v_rec.get("mainNodes") or ())]
                    v_raw_asc = [int(n) for n in (v_rec.get("ascNodes") or ())]
                    if v_raw_main:
                        pob_w1, pob_w2, pob_anoint, pob_anoint_nid = _extract_variant_pob_tree_meta(
                            str(v_rec.get("pobCode") or ""),
                            notable_by_low_v,
                        )
                        has_explicit_ws = isinstance(v_rec.get("ws1Nodes"), list) and isinstance(v_rec.get("ws2Nodes"), list)
                        v_w1_in = [int(n) for n in v_rec["ws1Nodes"]] if has_explicit_ws else pob_w1
                        v_w2_in = [int(n) for n in v_rec["ws2Nodes"]] if has_explicit_ws else pob_w2
                        if s1b or e.one_button:
                            v_w1_in, v_w2_in = [], []
                        v_w2_in_set = set(v_w2_in)
                        v_core_m = [n for n in v_raw_main if n not in v_w2_in_set]
                        v_eff_m, v_eff_w1, v_eff_w2 = sanitize_ci_es_bypass_nodes(
                            gd,
                            cls.start_node_id,
                            asc.name,
                            v_raw_asc,
                            v_core_m,
                            v_w1_in,
                            v_w2_in,
                        )
                        v_ws_meta = classify_weapon_set2_candidates(
                            v_skill_groups if v_skill_groups else raw_skills_src,
                            gd,
                            asc_nodes=v_raw_asc,
                            one_button=bool(s1b or e.one_button),
                        )
                        if v_ws_meta["mode"] == "none" or not v_ws_meta["group_indices"] or not v_eff_w2:
                            v_eff_w1 = []
                            v_eff_w2 = []
                            v_ws1_lbl = ""
                            v_ws2_lbl = ""
                            v_ws2_sks: list[str] = []
                            for v_grp_u in v_skill_groups:
                                v_grp_u.pop("ws", None)
                        else:
                            v_ws1_lbl = str(v_ws_meta["ws1_label"])
                            v_ws2_lbl = str(v_ws_meta["ws2_label"])
                            v_ws2_sks = [str(x) for x in v_ws_meta["skill_names"]]
                            v_ws2_low_tmp = {x.lower() for x in v_ws2_sks}
                            for v_gi, v_grp_u in enumerate(v_skill_groups):
                                vg0 = str((v_grp_u.get("gems") or [{}])[0].get("n") or "").strip().lower()
                                if v_gi == 0:
                                    v_grp_u["ws"] = 1
                                elif vg0 in v_ws2_low_tmp:
                                    v_grp_u["ws"] = 2
                                else:
                                    v_grp_u.pop("ws", None)
                        v_rec["mainNodes"] = list(v_eff_m)
                        v_rec["ascNodes"] = list(v_raw_asc)
                        v_rec["ws1Nodes"] = list(v_eff_w1)
                        v_rec["ws2Nodes"] = list(v_eff_w2)
                        v_rec["ws1Label"] = v_ws1_lbl
                        v_rec["ws2Label"] = v_ws2_lbl
                        v_rec["ws2Skills"] = v_ws2_sks
                        if not v_rec.get("anoint") and pob_anoint:
                            v_rec["anoint"] = pob_anoint
                            v_rec["anointNodeId"] = pob_anoint_nid
                        v_sig = (tuple(v_eff_m), tuple(v_raw_asc), tuple(v_eff_w1), tuple(v_eff_w2))
                        if v_sig != base_end_sig and leveling_stages:
                            v_rec["stageTrees"] = _build_variant_stage_trees(
                                gd,
                                cls,
                                asc,
                                v_eff_m,
                                v_raw_asc,
                                v_eff_w1,
                                v_eff_w2,
                                {x.lower() for x in v_ws2_sks},
                                leveling_stages,
                            )
                        else:
                            v_rec.pop("stageTrees", None)
            hc_viable = is_hardcore_viable_stats(
                variants_obj.get("hardcore") or variants_obj["balanced"],
                stage="endgame",
                fallback_stats=fb_hc_stats,
            )
            variants_obj["hc_viable"] = hc_viable
            variants_obj["hcEvidenceVariant"] = "hardcore" if variants_obj.get("hardcore") else "balanced"
        else:
            base_dps_est = round(ev_stats["effective_dps"] if (ev_stats and "effective_dps" in ev_stats) else e.effective_dps, 0)
            base_ehp_est = round(ev_stats["total_ehp"] if (ev_stats and "total_ehp" in ev_stats) else e.total_ehp, 0)
            fallback_var_base = {
                "dps": base_dps_est,
                "ehp": base_ehp_est,
                "physMaxHit": ev_stats["phys_max_hit"] if ev_stats else None,
                "eleMaxHit": ev_stats["ele_max_hit"] if ev_stats else None,
                "chaosMaxHit": ev_stats["chaos_max_hit"] if ev_stats else None,
                "life": ev_stats["life"] if ev_stats else None,
                "es": ev_stats["es"] if ev_stats else None,
                "fireRes": ev_stats["fire_res"] if ev_stats else None,
                "coldRes": ev_stats["cold_res"] if ev_stats else None,
                "lightningRes": ev_stats["lightning_res"] if ev_stats else None,
                "chaosRes": ev_stats["chaos_res"] if ev_stats else None,
                "spirit": ev_stats["spirit"] if ev_stats else None,
                "spiritUnreserved": ev_stats["spirit_unreserved"] if ev_stats else None,
                "bossKillPct": round(e.pinnacle_kill_rate * 100.0, 0),
                "bossTtk": round(e.pinnacle_ttk, 1),
                "oneShotDeaths": int(getattr(e, "one_shot_deaths", 0) or 0),
                "mapsPerHour": round(e.maps_per_hour, 1),
                "mapSurvivalPct": round(e.map_survival_rate * 100.0, 0),
                "manaPct": round(e.mana_uptime * 100.0, 0),
                "score": round(e.fitness, 2),
                "pobCode": cached_ev.get("pob_code", "") if cached_ev else "",
                "skillGroups": skill_groups,
                "mainNodes": list(e.main_nodes),
                "ascNodes": list(e.ascendancy_nodes),
            }
            hc_viable = is_hardcore_viable_stats(fallback_var_base, stage="endgame", fallback_stats=fb_hc_stats)
            fallback_bids.add(bid)
            variants_obj = {
                "balanced": dict(fallback_var_base),
                "softcore": {**fallback_var_base, "score": round(score_entry_for_playstyle(e, "softcore"), 2)},
                "hardcore": {**fallback_var_base, "score": round(score_entry_for_playstyle(e, "hardcore"), 2)},
                "hc_viable": hc_viable,
            }

        bal_v = variants_obj["balanced"]
        base_uniq_cnt = len(_index_uniques(e.equipped_uniques, resolved_gear_slots))
        for ps_fill in ("balanced", "softcore", "hardcore"):
            v_fill = variants_obj.get(ps_fill)
            if isinstance(v_fill, dict):
                apply_variant_mechanics(v_fill, resolved_gear_slots, e.main_skill, live_cp, live_cm)
                if discovered_combo_obj is not None:
                    # The measured lift belongs only to the exact kit we ablated.
                    v_fill["discovered_combo"] = (
                        discovered_combo_obj if v_fill.get("pobCode") == cached_ev["pob_code"] else None
                    )
                if v_fill.get("uniquesCount") is None:
                    v_fill["uniquesCount"] = len(v_fill["uniques"]) if isinstance(v_fill.get("uniques"), list) else base_uniq_cnt
                if v_fill.get("divines") is None:
                    v_fill["divines"] = round(e.estimated_divines, 1)
                if not isinstance(v_fill.get("combatSim"), dict):
                    v_fill["combatSim"] = build_combat_sim_bundle(
                        ev_stats,
                        paid_dps=v_fill.get("dps"),
                        pob_dps=v_fill.get("pobDps"),
                    )
                if s1b or e.one_button:
                    v_cp_eff = ""
                    v_cm_eff = ""
                elif "comboPartner" in v_fill:
                    v_cp_eff = str(v_fill.get("comboPartner") or "").strip()
                    v_cm_eff = str(v_fill.get("comboMechanic") or "").strip() if v_cp_eff else ""
                else:
                    v_grp_cp = next(
                        (
                            str(grp_c["gems"][0].get("n") or "").strip()
                            for grp_c in (v_fill.get("skillGroups") or ())
                            if grp_c.get("role") == "combo" and grp_c.get("gems")
                        ),
                        "",
                    )
                    v_cp_eff = v_grp_cp or str(live_cp or "").strip()
                    v_cm_eff = str(live_cm or "").strip() if v_cp_eff else ""
                v_geo_existing = v_fill.get("skillGeometry")
                if isinstance(v_geo_existing, dict):
                    if not v_cp_eff:
                        v_geo_existing.pop("partner", None)
                    elif (
                        not isinstance(v_geo_existing.get("partner"), dict)
                        or str(v_geo_existing["partner"].get("name") or "").strip().lower() != v_cp_eff.lower()
                    ):
                        v_cs = v_fill.get("combatSim") or {}
                        v_ms_pct = v_fill.get("moveSpeedPct")
                        v_geo_re = build_skill_geometry_preview(
                            e.main_skill,
                            skill_id=str(getattr(target_gem, "granted_effect_id", "") or ""),
                            eval_stats=ev_stats,
                            combo_partner=v_cp_eff,
                            combo_mechanic=v_cm_eff,
                            weapon_type=gear.weapon_type,
                            one_button=bool(s1b or e.one_button),
                            speed=v_fill.get("speed"),
                            aoe_mod=v_cs.get("aoeMod"),
                            projectiles=v_cs.get("projectiles"),
                            move_speed_mod=(1.0 + float(v_ms_pct) / 100.0) if v_ms_pct is not None else None,
                            summon_count=(
                                int(v_fill["skillGroups"][0]["gems"][0].get("c"))
                                if (v_fill.get("skillGroups") and v_fill["skillGroups"][0].get("gems") and v_fill["skillGroups"][0]["gems"][0].get("c"))
                                else None
                            ),
                        )
                        if v_geo_re is not None:
                            v_fill["skillGeometry"] = v_geo_re
                else:
                    v_cs = v_fill.get("combatSim") or {}
                    v_ms_pct = v_fill.get("moveSpeedPct")
                    v_geo_new = build_skill_geometry_preview(
                        e.main_skill,
                        skill_id=str(getattr(target_gem, "granted_effect_id", "") or ""),
                        eval_stats=ev_stats,
                        combo_partner=v_cp_eff,
                        combo_mechanic=v_cm_eff,
                        weapon_type=gear.weapon_type,
                        one_button=bool(s1b or e.one_button),
                        speed=v_fill.get("speed"),
                        aoe_mod=v_cs.get("aoeMod"),
                        projectiles=v_cs.get("projectiles"),
                        move_speed_mod=(1.0 + float(v_ms_pct) / 100.0) if v_ms_pct is not None else None,
                        summon_count=(
                            int(v_fill["skillGroups"][0]["gems"][0].get("c"))
                            if (v_fill.get("skillGroups") and v_fill["skillGroups"][0].get("gems") and v_fill["skillGroups"][0]["gems"][0].get("c"))
                            else None
                        ),
                    )
                    if v_geo_new is not None:
                        v_fill["skillGeometry"] = v_geo_new
        live_cp = bal_v.get("comboPartner", live_cp)
        live_cm = bal_v.get("comboMechanic", live_cm)
        discovered_combo_obj = bal_v.get("discovered_combo")
        if bal_v.get("skillGroups"):
            skill_groups = bal_v["skillGroups"]
        variants_summary = {
            ps_k: {
                k_num: variants_obj[ps_k].get(k_num)
                for k_num in (
                    "dps", "pobDps", "ehp", "physMaxHit", "eleMaxHit", "chaosMaxHit",
                    "bossKillPct", "bossFirstAttemptPct", "bossDeathlessPct", "bossTtk", "bossKillTtk", "bossKillsPerHour",
                    "mapsPerHour", "mapSurvivalPct", "mapDeathlessPct", "xpEfficiencyPct",
                    "hcStressPassed", "hcStressMargin", "allHcScenariosPassed",
                    "oneShotDeaths", "score", "simBosser", "simMapper", "simTank",
                    "spiritUnreserved", "divines", "uniquesCount",
                    "mechanicCombos", "comboPartner", "comboMechanic", "discovered_combo",
                )
                if k_num in variants_obj[ps_k]
            }
            for ps_k in ("softcore", "hardcore", "balanced")
            if isinstance(variants_obj.get(ps_k), dict)
        }

        starter_sum = (
            dict(lifecycle_cached["starter"])
            if (isinstance(lifecycle_cached, dict) and isinstance(lifecycle_cached.get("starter"), dict) and lifecycle_cached["starter"])
            else {
                "viable": bool(len(e.equipped_uniques or ()) <= 2 and float(bal_v["dps"] or 0) >= 25_000),
                "dps": round(float(bal_v["dps"] or 0) * 0.18, 0),
                "ehp": round(float(bal_v["ehp"] or 0) * 0.55, 0),
                "physMaxHit": bal_v.get("physMaxHit"),
                "eleMaxHit": bal_v.get("eleMaxHit"),
                "bossKillPct": bal_v.get("bossKillPct", 0),
                "bossTtk": bal_v.get("bossTtk", 15.0),
                "mapsPerHour": bal_v.get("mapsPerHour", 5.0),
                "mapSurvivalPct": bal_v.get("mapSurvivalPct", 80.0),
                "score": round(float(bal_v["score"] or 0) * 0.88, 2),
                "divines": 0.0,
            }
        )
        mid_sum = (
            dict(lifecycle_cached["mid_game"])
            if (isinstance(lifecycle_cached, dict) and isinstance(lifecycle_cached.get("mid_game"), dict) and lifecycle_cached["mid_game"])
            else {
                "viable": True,
                "dps": round(float(bal_v["dps"] or 0) * 0.48, 0),
                "ehp": round(float(bal_v["ehp"] or 0) * 0.78, 0),
                "physMaxHit": bal_v.get("physMaxHit"),
                "eleMaxHit": bal_v.get("eleMaxHit"),
                "bossKillPct": bal_v.get("bossKillPct", 0),
                "bossTtk": bal_v.get("bossTtk", 12.0),
                "mapsPerHour": bal_v.get("mapsPerHour", 6.0),
                "mapSurvivalPct": bal_v.get("mapSurvivalPct", 85.0),
                "score": round(float(bal_v["score"] or 0) * 0.94, 2),
                "divines": round(min(22.0, float(e.estimated_divines or 8.0)), 1),
            }
        )
        if bid in budget_only:
            own_sum = {"viable": True, "dps": bal_v["dps"], "ehp": bal_v["ehp"], "score": bal_v["score"],
                       "divines": round(e.estimated_divines, 1), "uniquesCount": base_uniq_cnt,
                       **{k: bal_v.get(k) for k in ("physMaxHit", "eleMaxHit", "bossKillPct", "bossTtk", "mapsPerHour",
                                                    "mapSurvivalPct")}}
            if budget_only[bid] == "mid_game":
                mid_sum = own_sum
            else:
                starter_sum = own_sum
        starter_sum.setdefault("uniquesCount", 0)
        if "uniquesCount" not in mid_sum or mid_sum["uniquesCount"] is None:
            mid_stg_obj = leveling_stages[-2] if len(leveling_stages) >= 2 else {}
            mid_sum["uniquesCount"] = sum(
                1 for gi in (mid_stg_obj.get("gearSlots") or ()) if str(gi.get("rarity") or "").lower() == "unique"
            )
        starter_viable = bool(starter_sum.get("viable", True))
        mid_viable = bool(mid_sum.get("viable", True))
        starter_hc_viable = bool(hc_viable and starter_viable and is_hardcore_viable_stats(starter_sum, stage="starter"))
        mid_hc_viable = bool(hc_viable and mid_viable and is_hardcore_viable_stats(mid_sum, stage="mid_game"))
        starter_sum["hcViable"] = starter_hc_viable
        mid_sum["hcViable"] = mid_hc_viable
        live_dps = round(float(bal_v["dps"] if cached_ev else (ev_stats["effective_dps"] if ev_stats else e.effective_dps)), 0)
        live_pob_dps = round(
            float(
                (bal_v.get("pobDps") if cached_ev else None)
                or (ev_stats.get("pob_configured_dps") if ev_stats else None)
                or live_dps
            ),
            0,
        )
        live_ehp = round(float(bal_v["ehp"] if cached_ev else (ev_stats["total_ehp"] if ev_stats else e.total_ehp)), 0)
        live_fit = round(float(bal_v["score"] if cached_ev else e.fitness), 2)

        build_record: dict[str, Any] = {
            "id": bid,
            "unified": True,
            "archetypeKey": e.archetype_key,
            "className": e.class_name,
            "ascendancy": e.ascendancy_name,
            "mainSkill": e.main_skill,
            "budgetTier": budget_only.get(bid, "endgame"),
            "charLevel": char_lvl,
            "unlockLevel": target_unlock_lvl,
            "startSkill": start_skill,
            "pivotCount": pivot_count,
            "sameSkillStartToEnd": same_skill_start_to_end,
            "scalesToEndgame": True,
            "endgameBuildId": bid,
            "endgameDps": live_dps,
            "endgameEhp": live_ehp,
            "endgameScore": live_fit,
            "hcViable": hc_viable,
            "starterHcViable": starter_hc_viable,
            "midHcViable": mid_hc_viable,
            "starterViable": starter_viable,
            "midViable": mid_viable,
            "variantsSummary": variants_summary,
            "checkpoints": {
                "starter": starter_sum,
                "mid_game": mid_sum,
                "endgame": {
                    "viable": True,
                    "hcViable": hc_viable,
                    "dps": live_dps,
                    "ehp": live_ehp,
                    "physMaxHit": bal_v.get("physMaxHit"),
                    "eleMaxHit": bal_v.get("eleMaxHit"),
                    "bossKillPct": bal_v.get("bossKillPct"),
                    "bossTtk": bal_v.get("bossTtk"),
                    "mapsPerHour": bal_v.get("mapsPerHour"),
                    "mapSurvivalPct": bal_v.get("mapSurvivalPct"),
                    "score": live_fit,
                    "divines": round(e.estimated_divines, 1),
                    "uniquesCount": base_uniq_cnt,
                },
            },
            "defenseProfile": e.defense_profile or gear.defense_profile,
            "offenseProfile": e.offense_profile or "hit_crit",
            "statAxis": str(getattr(e, "stat_axis", "") or ""),
            "weaponType": gear.weapon_type,
            "divines": round(e.estimated_divines, 1),
            "fitness": live_fit,
            "dps": live_dps,
            "pobDps": live_pob_dps,
            "ehp": live_ehp,
            "bossKillPct": bal_v["bossKillPct"] if cached_ev else round(e.pinnacle_kill_rate * 100.0, 0),
            "bossTtk": bal_v["bossTtk"] if cached_ev else round(e.pinnacle_ttk, 1),
            "mapsPerHour": bal_v["mapsPerHour"] if cached_ev else round(e.maps_per_hour, 1),
            "mapSurvivalPct": bal_v["mapSurvivalPct"] if cached_ev else round(e.map_survival_rate * 100.0, 0),
            "manaPct": bal_v["manaPct"] if cached_ev else round(e.mana_uptime * 100.0, 0),
            "deflectPct": round(ev_stats["deflect_pct"] if ev_stats else e.deflect_chance, 0),
            "physMaxHit": ev_stats["phys_max_hit"] if ev_stats else None,
            "eleMaxHit": ev_stats["ele_max_hit"] if ev_stats else None,
            "chaosMaxHit": ev_stats["chaos_max_hit"] if ev_stats else None,
            "life": ev_stats["life"] if ev_stats else None,
            "es": ev_stats["es"] if ev_stats else None,
            "evadePct": ev_stats["evade_pct"] if ev_stats else None,
            "blockPct": ev_stats["block_pct"] if ev_stats else None,
            "fireRes": ev_stats["fire_res"] if ev_stats else None,
            "coldRes": ev_stats["cold_res"] if ev_stats else None,
            "lightningRes": ev_stats["lightning_res"] if ev_stats else None,
            "chaosRes": ev_stats["chaos_res"] if ev_stats else None,
            "critChance": ev_stats["crit_chance"] if ev_stats else None,
            "critMult": ev_stats["crit_mult"] if ev_stats else None,
            "speed": ev_stats["speed"] if ev_stats else None,
            "moveSpeedPct": ev_stats["move_speed_pct"] if ev_stats else None,
            "lifeRegen": ev_stats["life_regen"] if ev_stats else None,
            "manaRegen": ev_stats["mana_regen"] if ev_stats else None,
            "spirit": ev_stats["spirit"] if ev_stats else None,
            "spiritUnreserved": ev_stats["spirit_unreserved"] if ev_stats else None,
            "pobVerified": bool(cached_ev and cached_ev.get("pob_verified")),
            "radar": _radar_scores(e, ev_stats),
            "comboPartner": live_cp,
            "comboMechanic": live_cm,
            "skillMinionName": cap_minion_name,
            "skillMinionKind": skill_minion_kind,
            "skillMinionSpirit": skill_minion_spirit,
            "skillMinionHint": skill_minion_hint,
            "skillMinionZone": skill_minion_zone,
            "skillMinionLevel": skill_minion_level,
            "clearSkill": (
                ""
                if s1b
                else next(
                    (
                        str(grp["gems"][0]["n"])
                        for grp in skill_groups
                        if grp.get("role") == "clear" and grp.get("gems")
                    ),
                    "",
                )
            ),
            "oneButton": bool(s1b or e.one_button),
            "skillGroups": skill_groups,
            "keystones": list(e.keystones),
            "keystoneNodes": keystone_nodes,
            "ascNotableNodes": asc_notable_nodes,
            "ascGrantedSkills": asc_granted_active,
            "anoint": resolved_anoint,
            "anointNodeId": anoint_nid,
            "uniques": _index_uniques(e.equipped_uniques, resolved_gear_slots),
            "mainNodes": list(eff_m_rec),
            "ascNodes": list(e.ascendancy_nodes),
            "ws1Nodes": list(eff_w1_rec),
            "ws2Nodes": list(eff_w2_rec),
            "ws1Label": ws1_lbl_rec,
            "ws2Label": ws2_lbl_rec,
            "ws2Skills": ws2_sks_rec,
            "attrChoices": {str(k): int(v) for k, v in (e.attribute_choices or {}).items()},
        }
        referenced_uniques.update(item["name"] for item in build_record["uniques"])
        is_new10_cls = (cls.name in new10_cls_set) or (e.ascendancy_name in new10_asc_set)
        is_new10_sk = e.main_skill in new10_gem_set
        build_new10_gems: list[str] = []
        build_new10_items: list[str] = []
        seen_n10_i: set[str] = set()
        for gs_it in resolved_gear_slots:
            if str(gs_it.get("slot") or "") in ("Weapon 1 Swap", "Weapon 2 Swap"):
                continue
            inm = str(gs_it.get("name") or "")
            ibs = str(gs_it.get("base") or "")
            if inm in new10_uniq_set and inm not in seen_n10_i:
                seen_n10_i.add(inm)
                build_new10_items.append(inm)
            elif ibs in new10_base_set and ibs not in seen_n10_i:
                seen_n10_i.add(ibs)
                build_new10_items.append(ibs)

        build_record["isNew10Class"] = is_new10_cls
        build_record["isNew10Skill"] = is_new10_sk
        build_record["new10Gems"] = build_new10_gems
        build_record["new10Items"] = build_new10_items[:6]
        build_record["hasNew10"] = bool(is_new10_cls or is_new10_sk)
        if discovered_combo_obj is not None:
            build_record["discovered_combo"] = discovered_combo_obj
        if bal_v.get("mechanicCombos"):
            build_record["mechanicCombos"] = bal_v["mechanicCombos"]
        if isinstance(bal_v.get("skillGeometry"), dict):
            build_record["skillGeometry"] = copy.deepcopy(bal_v["skillGeometry"])
        builds_out[bid] = build_record

        export_payload: dict[str, Any] = {
            "id": bid,
            "pobCode": cached_ev.get("pob_code", "") if cached_ev else "",
            "poe2BuildJson": cached_ev.get("poe2_build_json") if cached_ev else None,
            "gearSlots": resolved_gear_slots,
            "levelingStages": leveling_stages,
            "nodeImpacts": (cached_ev.get("node_impacts") or {}) if cached_ev else {},
            "variants": variants_obj,
        }
        if eff_w2_rec:
            export_payload["ws1Label"] = ws1_lbl_rec
            export_payload["ws2Label"] = ws2_lbl_rec
            export_payload["ws2Skills"] = ws2_sks_rec
        if cap_minion_name:
            export_payload["skillMinionName"] = cap_minion_name
            export_payload["skillMinionKind"] = skill_minion_kind
            export_payload["skillMinionSpirit"] = skill_minion_spirit
            export_payload["skillMinionHint"] = skill_minion_hint
            export_payload["skillMinionZone"] = skill_minion_zone
            export_payload["skillMinionLevel"] = skill_minion_level
        if discovered_combo_obj is not None:
            export_payload["discovered_combo"] = discovered_combo_obj
        if bal_v.get("mechanicCombos"):
            export_payload["mechanicCombos"] = bal_v["mechanicCombos"]

        # Attach verified alternate combo-partner variants (e.g., Shield Wall + Sunder alongside Earthquake)
        pv_specs = alt_partner_entries_by_bid.get(bid) or []
        if pv_specs and not s1b and not e.one_button:
            pv_export_by_role: dict[str, dict[str, Any]] = {}
            pv_summary_by_role: dict[str, list[dict[str, Any]]] = {}
            alt_partner_names_seen: list[str] = []
            for role, pname, pv_entry in pv_specs:
                pv_key = _partner_variant_cache_key(bid, role, pname)
                pv_cached = _get_fresh_cached_ev(pv_key)
                if not isinstance(pv_cached, dict):
                    continue
                pv_variants = pv_cached.get("variants")
                if not isinstance(pv_variants, dict):
                    continue
                pv_raw = pv_variants.get(role) or pv_variants.get("balanced")
                if not isinstance(pv_raw, dict) or not pv_raw.get("pobCode"):
                    continue
                prim_v = variants_obj.get(role) or variants_obj.get("balanced") or {}
                prim_entry_role = (alt_entries_by_bid.get(bid) or {}).get(role) or e
                prim_cp_live = str(
                    prim_v.get("comboPartner")
                    or getattr(prim_entry_role, "combo_partner", "")
                    or live_cp
                    or ""
                ).strip()
                if prim_cp_live and isinstance(prim_v, dict) and not prim_v.get("comboPartner"):
                    prim_v["comboPartner"] = prim_cp_live
                pv_rec = copy.deepcopy(pv_raw)
                raw_pv_items = pv_rec.pop("rawGearItems", None)
                if isinstance(raw_pv_items, list) and raw_pv_items:
                    pv_slots_parsed = [
                        _parse_item_summary(str(it.get("raw", "")), str(it.get("slot", "")))
                        for it in raw_pv_items
                        if isinstance(it, dict) and it.get("raw")
                    ]
                    pv_gear_slots = _attach_trade_links(
                        pv_slots_parsed,
                        gd=gd,
                        max_level=char_lvl,
                        stage_tier=tier_cfg.rare_tier,
                        drop_swaps=False,
                    )
                else:
                    raw_pv_fallback = list(pv_cached.get("gear_slots") or ())
                    pv_gear_slots = _attach_trade_links(
                        raw_pv_fallback,
                        gd=gd,
                        max_level=char_lvl,
                        stage_tier=tier_cfg.rare_tier,
                        drop_swaps=False,
                    ) if raw_pv_fallback else copy.deepcopy(resolved_gear_slots)
                pv_rec["gearSlots"] = pv_gear_slots
                pv_lc = pv_cached.get("lifecycle") if isinstance(pv_cached.get("lifecycle"), dict) else {}
                if isinstance(pv_lc.get("stages"), list) and pv_lc["stages"]:
                    pv_rec["levelingStages"] = copy.deepcopy(pv_lc["stages"])
                pv_rec["poe2BuildJson"] = pv_cached.get("poe2_build_json")
                pv_rec["nodeImpacts"] = pv_cached.get("node_impacts") or {}
                pv_cp_live = str(pv_rec.get("comboPartner") or pname).strip()
                if not pv_cp_live or pv_cp_live.lower() == prim_cp_live.lower():
                    continue
                pv_cm_live = str(pv_rec.get("comboMechanic") or pv_entry.combo_mechanic or live_cm or "").strip()
                pv_rec["comboPartner"] = pv_cp_live
                pv_rec["comboMechanic"] = pv_cm_live
                apply_variant_mechanics(pv_rec, pv_gear_slots, e.main_skill, pv_cp_live, pv_cm_live)
                if pv_rec.get("uniquesCount") is None:
                    pv_rec["uniquesCount"] = len(pv_rec["uniques"]) if isinstance(pv_rec.get("uniques"), list) else 0
                if pv_rec.get("divines") is None:
                    pv_rec["divines"] = round(float(pv_entry.estimated_divines or 0.0), 1)
                pv_stats = pv_cached.get("stats") if isinstance(pv_cached.get("stats"), dict) else None
                if not isinstance(pv_rec.get("combatSim"), dict):
                    pv_rec["combatSim"] = build_combat_sim_bundle(
                        pv_stats, paid_dps=pv_rec.get("dps"), pob_dps=pv_rec.get("pobDps"),
                    )
                pv_hc_ok = is_hardcore_viable_stats(pv_rec, stage="endgame")
                pv_rec["hcViable"] = pv_hc_ok
                prim_score = float(prim_v.get("score") or 0.0)
                pv_score = float(pv_rec.get("score") or 0.0)
                if pv_score < prim_score - 6.5:
                    continue
                if role == "hardcore" and hc_viable and not pv_hc_ok:
                    continue
                for vu in (pv_rec.get("uniques") or ()):
                    if isinstance(vu, dict) and vu.get("name"):
                        referenced_uniques.add(str(vu["name"]))
                for v_grp in (pv_rec.get("skillGroups") or ()):
                    for vg in (v_grp.get("gems") or ()):
                        if vg.get("n"):
                            referenced_gems.add(str(vg["n"]))
                pv_export_by_role.setdefault(role, {})[pv_cp_live] = pv_rec
                if role not in pv_summary_by_role:
                    pv_summary_by_role[role] = [{
                        "partner": prim_cp_live or "Primary",
                        "score": round(prim_score, 2),
                        "dps": round(float(prim_v.get("dps") or 0.0), 0),
                        "ehp": round(float(prim_v.get("ehp") or 0.0), 0),
                        "hcViable": bool(hc_viable if role == "hardcore" else is_hardcore_viable_stats(prim_v, stage="endgame")),
                        "primary": True,
                    }]
                pv_summary_by_role[role].append({
                    "partner": pv_cp_live,
                    "score": round(pv_score, 2),
                    "dps": round(float(pv_rec.get("dps") or 0.0), 0),
                    "ehp": round(float(pv_rec.get("ehp") or 0.0), 0),
                    "hcViable": bool(pv_hc_ok),
                    "primary": False,
                })
                if pv_cp_live not in alt_partner_names_seen:
                    alt_partner_names_seen.append(pv_cp_live)
            if pv_export_by_role:
                build_record["altPartners"] = sorted(alt_partner_names_seen)
                build_record["partnerVariants"] = pv_summary_by_role
                export_payload["partnerVariants"] = pv_export_by_role

        exports_by_bid[bid] = export_payload

    from poe2_engine.loadout_catalog import enrich_loadouts
    new_loadouts = enrich_loadouts(
        builds_out, exports_by_bid, cache_dir, econ, workers, enrich_pob, progress_cb, loadout_depth,
    )
    # Normalize cross-catalog 7-stage Power Curves (Lv 14 -> Lv 95 BiS) and write per-build export JSONs
    for experimental in (False, True):
        subset = {k: v for k, v in exports_by_bid.items() if (k in experiments) == experimental}
        if subset:
            normalize_catalog_power_curves({k: builds_out[k] for k in subset}, subset)
    from .hc_requirements import explain_hc
    claim_rows: list[dict[str, Any]] = []
    claim_state: dict[str, Any] = {}

    def _claim_worker() -> PoBWorker:
        # Only opened when a variant has a stored full pass, so an ordinary export pays nothing.
        if "worker" not in claim_state:
            claim_state["worker"] = PoBWorker()
        return claim_state["worker"]

    def _claim_bases() -> dict[str, Any] | None:
        if "bases" not in claim_state:
            path = cache_dir / "bases.json"
            claim_state["bases"] = ({b["name"]: b for b in json.loads(path.read_text(encoding="utf-8"))["bases"]}
                                    if path.is_file() else None)
        return claim_state["bases"]

    for bid, export_payload in exports_by_bid.items():
        _attach_evidence(builds_out[bid], export_payload, experiments.get(bid, {
            "status": "official", "rules": [],
        }), unique_builds[bid][2])
        builds_out[bid]["hcChecks"] = explain_hc(builds_out[bid], export_payload)
        # Identity is taken here, after every edit to the payload, from the bytes a user would import.
        from .artifact_check import attach_export_artifacts
        attach_export_artifacts(export_payload)
        # Qualification is decided last, from the stamped final bytes of each role variant.
        from .finalist_qualification import QUALIFIED_CLAIM, export_claims
        e_src, tier_src, _ps_src, _1b_src = unique_builds[bid]
        alts_src = alt_entries_by_bid.get(bid) or {}
        sources = {role: alts_src.get(role) or (e_src if normalize_playstyle(e_src.playstyle) == role else None)
                   for role in ("softcore", "hardcore")}
        claims = export_claims(
            export_payload, sources, get_worker=_claim_worker, manifest_id=run_manifest_id, unpinned_reason=unpinned_reason,
            blanket_reasons=tuple(r for r, hit in (("fallback_variant_not_evaluated", bid in fallback_bids),
                                                   ("derived_variant_not_assessed", bid in derived_bids),
                                                   ("experimental_build", bid in experiments)) if hit),
            bases=_claim_bases(), budget_divines=None if tier_src not in BUDGET_TIERS or BUDGET_TIERS[tier_src].is_ssf
            else BUDGET_TIERS[tier_src].max_divines,
        )
        builds_out[bid]["qualifiedRoles"] = sorted(r for r, c in claims.items() if c["claim"] == QUALIFIED_CLAIM)
        for role, claim in claims.items():
            if role in builds_out[bid]["variantsSummary"]:
                builds_out[bid]["variantsSummary"][role]["qualification"] = {"claim": claim["claim"], "reasons": claim["reasons"]}
        from .finalist_qualification import claim_rows as _claim_rows
        rows_here = _claim_rows(bid, export_payload)
        # Roles for which some exact file passed: the guide variant itself, or the assessed build's own file.
        builds_out[bid]["qualifiedFiles"] = sorted({r["role"] for r in rows_here if r["claim"] == QUALIFIED_CLAIM})
        claim_rows += rows_here
        exp_name = f"{bid}.json"
        active_export_files.add(exp_name)
        _write_text_resilient(exports_dir / exp_name, json.dumps(export_payload, separators=(",", ":")))

    if "worker" in claim_state:
        claim_state.pop("worker").close()

    # Remove stale export files from deleted/replaced builds
    for old_f in exports_dir.glob("*.json"):
        if old_f.name not in active_export_files:
            old_f.unlink()

    for bid, lens in budget_only.items():  # The same pair trained for endgame is the next step, when there is one.
        twin = builds_out.get(_slugify(builds_out[bid]["archetypeKey"])) or {}
        builds_out[bid].update(budgetOnly=lens, scalesToEndgame=bool(twin), endgameBuildId=twin.get("id"),
                               endgameDps=twin.get("dps"), endgameEhp=twin.get("ehp"), endgameScore=twin.get("fitness"))

    # Assemble all 24 Checkpoint x Playstyle x Button-Mode lens views over the unified build catalog
    std_bids_by_akey = {b["archetypeKey"]: bid for bid, b in builds_out.items()
                        if bid not in experiments and bid not in budget_only and not bid.startswith("1b_")}
    ob_bids_by_akey: dict[str, str] = {}
    for bid, b in builds_out.items():
        if bid in experiments or bid in budget_only or not b.get("oneButton"):
            continue
        g_ob = gd.gems_by_name.get(b["mainSkill"])
        if not (g_ob and is_one_button_skill(g_ob)[0] and b["mainSkill"].lower() != "twister"):
            continue
        if bid.startswith("1b_") or b["archetypeKey"] not in ob_bids_by_akey:
            ob_bids_by_akey[b["archetypeKey"]] = bid

    src_arch_canonical = bal_std_arch or sc_std_arch or hc_std_arch
    for tier_lens in SITE_EXPORT_TIERS:
        if tier_lens not in BUDGET_TIERS:
            continue
        for ps in ("balanced", "softcore", "hardcore"):
            for is_1b in (False, True):
                base_id_pool = list(ob_bids_by_akey.values()) if is_1b else list(std_bids_by_akey.values())
                own_ids = [bid for bid, lens in budget_only.items() if lens == tier_lens]
                if own_ids and not is_1b and ps != "hardcore":
                    # Trained and tested for this budget. An endgame build's early stage is measured on easier content,
                    # so the two scores do not belong in one list.
                    base_id_pool = own_ids
                # Filter strictly by stage-matched HC viability on Hardcore lenses & Starter/Mid viability on budget lenses
                filtered_ids = [
                    bid_c for bid_c in base_id_pool
                    if (
                        ps != "hardcore"
                        or (
                            builds_out[bid_c].get("hcViable", False)
                            and (tier_lens not in ("league_start", "ssf") or builds_out[bid_c].get("starterHcViable", False))
                            and (tier_lens != "mid_game" or builds_out[bid_c].get("midHcViable", False))
                        )
                    )
                    and (tier_lens not in ("league_start", "ssf") or builds_out[bid_c].get("starterViable", True))
                    and (tier_lens != "mid_game" or builds_out[bid_c].get("midViable", True))
                ]
                # Never fall back to SC-only glass-cannon builds on Hardcore lenses!
                if ps != "hardcore" and len(filtered_ids) < min(8, len(base_id_pool)):
                    filtered_ids = base_id_pool

                scored_lens: list[tuple[str, dict[str, Any], float, float]] = []
                for bid_c in filtered_ids:
                    b_c = builds_out[bid_c]
                    v_ps = (b_c.get("variantsSummary") or {}).get(ps) or (b_c.get("variantsSummary") or {}).get("balanced") or {}
                    ps_score = float(v_ps.get("score") or b_c.get("fitness") or 0.0)
                    ps_dps = float(v_ps.get("dps") or b_c.get("dps") or 0.0)
                    if tier_lens in ("league_start", "ssf"):
                        cp_s = (b_c.get("checkpoints") or {}).get("starter") or {}
                        early_par = float((b_c.get("powerCurve") or {}).get("earlyPar") or 1.0)
                        vs = round(0.68 * float(cp_s.get("score") or ps_score) + 0.32 * ps_score + 3.0 * min(1.3, early_par), 2)
                        rank_dps = float(cp_s.get("dps") or ps_dps)
                    elif tier_lens == "mid_game":
                        cp_m = (b_c.get("checkpoints") or {}).get("mid_game") or {}
                        vs = round(0.72 * float(cp_m.get("score") or ps_score) + 0.28 * ps_score, 2)
                        rank_dps = float(cp_m.get("dps") or ps_dps)
                    else:
                        vs = round(ps_score, 2)
                        rank_dps = ps_dps
                    scored_lens.append((bid_c, b_c, vs, rank_dps))

                scored_lens.sort(key=lambda r: (r[2], r[3]), reverse=True)
                top_all_l = scored_lens[:top_per_view]
                top_uniq_l: list[tuple[str, dict[str, Any], float, float]] = []
                seen_sk_l: set[str] = set()
                for row_l in scored_lens:
                    sk_l = row_l[1]["mainSkill"]
                    if sk_l in seen_sk_l:
                        continue
                    seen_sk_l.add(sk_l)
                    top_uniq_l.append(row_l)
                    if len(top_uniq_l) >= top_per_view:
                        break

                rank_all_map = {r[0]: i + 1 for i, r in enumerate(top_all_l)}
                rank_uniq_map = {r[0]: i + 1 for i, r in enumerate(top_uniq_l)}
                rank_asc_map: dict[str, int] = {}
                seen_asc_l: dict[str, set[str]] = {}
                for row_l in scored_lens:
                    an_l = row_l[1]["ascendancy"]
                    sk_l = row_l[1]["mainSkill"]
                    aset_l = seen_asc_l.setdefault(an_l, set())
                    if sk_l in aset_l or len(aset_l) >= per_asc_limit:
                        continue
                    aset_l.add(sk_l)
                    rank_asc_map[row_l[0]] = len(aset_l)

                niche_badges = _assign_niche_badges(
                    [(r[0], entries_by_bid[r[0]], r[2]) for r in top_all_l if r[0] in entries_by_bid]
                )
                view_entries: list[dict[str, Any]] = [
                    {
                        "id": bid_c,
                        "rankAll": rank_all_map.get(bid_c),
                        "rankUnique": rank_uniq_map.get(bid_c),
                        "rankAsc": rank_asc_map.get(bid_c),
                        "viewScore": vs,
                        "niches": niche_badges.get(bid_c, []),
                        "isDedicated1b": bid_c.startswith("1b_"),
                    }
                    for bid_c, _b_c, vs, _rd in scored_lens
                ]
                view_key = f"{tier_lens}__{ps}__{'1b' if is_1b else 'all'}"
                unranked = []
                for bid in experiments:
                    entry, source_tier, source_ps, dedicated = unique_builds[bid]
                    b = builds_out[bid]
                    if (tier_lens != ("ssf" if source_tier == "endgame_ssf" else source_tier)
                            or ("softcore" if ps == "balanced" else ps) != source_ps
                            or (is_1b and not b.get("oneButton"))
                            or (ps == "hardcore" and not b.get("hcViable"))
                            or (tier_lens in ("league_start", "ssf") and (
                                not b.get("starterViable") or (ps == "hardcore" and not b.get("starterHcViable"))))
                            or (tier_lens == "mid_game" and (
                                not b.get("midViable") or (ps == "hardcore" and not b.get("midHcViable"))))):
                        continue
                    variant = b["variantsSummary"].get(source_ps) or {}
                    unranked.append({"id": bid, "viewScore": variant.get("score", entry.fitness),
                                     "isDedicated1b": dedicated})
                views_out[view_key] = {
                    "tier": tier_lens,
                    "playstyle": ps,
                    "oneButton": is_1b,
                    "sourceKind": "dedicated",
                    "episodes": src_arch_canonical.total_episodes if src_arch_canonical else 0,
                    "archetypes": len(view_entries),
                    "entries": view_entries,
                    "experimentalEntries": unranked,
                }

    # 6. Write compact catalog.json (referenced gems + active gem base geometry fallback, uniques, combos)
    try:
        _geo_index = get_skill_geometry_index()
    except (FileNotFoundError, ValueError):
        _geo_index = None

    catalog_gem_names = set(referenced_gems) | {
        g.name for g in gd.active_gems if not g.is_support and g.tier > 0
    }
    gems_catalog: dict[str, dict[str, Any]] = {}
    for gname in sorted(catalog_gem_names):
        g = gd.gems_by_name.get(gname)
        if not g:
            continue
        gem_rec: dict[str, Any] = {
            "gid": g.game_id,
            "color": _gem_color(g),
            "isSup": bool(g.is_support),
            "type": g.gem_type,
            "tier": g.tier,
            "spirit": g.spirit_cost,
            "castTime": round(g.cast_time, 2),
            "tags": g.tags[:8],
            "desc": g.description,
        }
        if not g.is_support and _geo_index is not None:
            base_geo = _geo_index.base_geometry(gname)
            if base_geo is None and getattr(g, "granted_effect_id", ""):
                base_geo = _geo_index.base_geometry(g.granted_effect_id)
            if base_geo is not None:
                gem_rec["geo"] = base_geo.resolve().to_preview_dict()
                # The unscaled catalogue defaults to one use per second. Retain
                # explicit rates on live variants and all uncertainty markers.
                geo = gem_rec["geo"]
                if geo.get("attackRate") == 1 and "attackRate" not in geo.get("estimatedFields", ()):
                    del geo["attackRate"]
        gems_catalog[gname] = gem_rec

    uniques_catalog: dict[str, dict[str, Any]] = {}
    for uname in sorted(referenced_uniques):
        umeta = gd.uniques_by_name.get(uname)
        if not umeta:
            continue
        base_n, imps, exps = _clean_unique_stats(str(umeta.get("raw", "")))
        u_trade = build_item_trade_spec(
            {"slot": "", "name": uname, "base": base_n or str(umeta.get("base", "")), "rarity": "UNIQUE", "mods": []},
            gd=gd,
        )
        uniques_catalog[uname] = {
            "base": base_n or str(umeta.get("base", "")),
            "category": str(umeta.get("category", "")),
            "implicits": imps,
            "explicits": exps[:10],
            "tradeSlug": u_trade["slug"] if u_trade else "",
        }

    combos_catalog: dict[str, dict[str, Any]] = {}
    for b in builds_out.values():
        ms = b["mainSkill"]
        if ms not in combos_catalog:
            g_obj = gd.gems_by_name.get(ms)
            if g_obj:
                pair = synergy_graph.resolve_combo_partner(g_obj, one_button=False)
                if pair:
                    combos_catalog[ms] = {
                        "partner": pair.partner_skill,
                        "mechanic": pair.mechanic,
                        "role": pair.role,
                        "coDps": pair.include_partner_in_full_dps,
                        "rotMult": round(pair.rotation_dps_mult, 2),
                    }

    catalog_out = {
        "gems": gems_catalog,
        "uniques": uniques_catalog,
        "combos": combos_catalog,
    }
    _write_text_resilient(data_dir / "catalog.json", json.dumps(catalog_out, separators=(",", ":")))

    # 7. Write builds_index.json
    builds_index = {
        "unified": True,
        "builds": builds_out,
        "views": views_out,
        "legacyAliases": legacy_aliases,
    }
    _write_text_resilient(data_dir / "builds_index.json", json.dumps(builds_index, separators=(",", ":")))

    _write_text_resilient(data_dir / "qualification.json", json.dumps(
        {"summary": qualification.summary(), "exclusions": qualification.exclusions()}, indent=1))
    # The one list of role variants that may be called qualified, and every other variant with its reasons.
    from .finalist_qualification import QUALIFIED_CLAIM as _Q
    _write_text_resilient(data_dir / "qualified.json", json.dumps({
        "schema": 1, "inputs": run.identity() if run is not None else None,
        "variants": [r for r in claim_rows if r["claim"] == _Q],
        "research": [{k: r[k] for k in ("build", "variant", "role", "file", "reasons")} for r in claim_rows if r["claim"] != _Q],
    }, indent=1))

    # 8. Write manifest.json
    total_episodes = sum(v["episodes"] for v in archive_stats.values())
    total_archetypes = sum(v["archetypes"] for v in archive_stats.values())
    trade_leagues = fetch_poe2_trade_leagues()
    manifest = {
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "treeVersion": gd.tree_version,
        "treeFile": tree_filename,
        "tradeLeagues": trade_leagues,
        "totalArchiveEpisodes": total_episodes,
        "totalArchiveEntries": total_archetypes,
        "qualifiedArchiveEntries": sum(v["qualified"] for v in archive_stats.values()),
        "qualification": qualification.summary(),
        "inputs": run.identity() if run is not None else None,
        "qualifiedVariantsCount": sum(1 for r in claim_rows if r["claim"] == _Q),
        "exportedBuildsCount": len(builds_out),
        "experimentalBuildsCount": len(experiments),
        "pobEnrichedCount": sum(1 for b in builds_out.values() if b["pobVerified"]),
        "tiers": [
            {
                "key": k,
                "label": TIER_META[k]["label"],
                "short": TIER_META[k]["short"],
                "mode": TIER_META[k].get("mode", "trade"),
                "maxDivines": BUDGET_TIERS[k].max_divines,
                "level": BUDGET_TIERS[k].character_level,
                "hasDedicated": any(
                    v["tier"] == k and v["episodes"] > 0 and v["sourceKind"] == "dedicated"
                    for v in views_out.values()
                ),
            }
            for k in SITE_EXPORT_TIERS
            if k in BUDGET_TIERS
        ],
        "playstyles": PLAYSTYLE_INFO,
        "classColors": CLASS_COLORS,
        "newIn10": new_in_1_0,
        "archives": archive_stats,
    }
    _write_text_resilient(data_dir / "manifest.json", json.dumps(manifest, indent=2))

    # 9. Pack client-side browser WASM bundles (Headless PoB2 + Python M.E.T.A. optimizer)
    wasm_res: dict[str, Any] | None = None
    try:
        from poe2_engine.wasm_packager import build_wasm_bundles

        wasm_res = build_wasm_bundles(out_dir=out_dir, cache_dir=cache_dir)
    except Exception:
        wasm_res = None

    elapsed = round(time.perf_counter() - t0, 2)
    return {
        "ok": True,
        "out_dir": str(out_dir),
        "tree_version": gd.tree_version,
        "exported_builds": len(builds_out),
        "pob_enriched": sum(1 for b in builds_out.values() if b["pobVerified"]),
        "new_pob_evals": new_evals_done,
        "new_loadout_searches": new_loadouts,
        "views": len(views_out),
        "wasm_bundle": wasm_res,
        "elapsed_seconds": elapsed,
    }
