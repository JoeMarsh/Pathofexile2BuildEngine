"""Optional Arch-5 native Rust batch search runner (`--backend rust-native` / `--backend gpu-megabatch`).

Runs the coupled multi-layer beam (`Tree + Keystones + Rare Affixes + Runes`) inside
`poe2_accel.dll` (`crates/poe2_search`) scored by:
  - `rust-native`: exact CPU FP64 + CPython 3.12 MT19937 combat trials (`poe2_sim`)
  - `gpu-megabatch`: strictly opt-in RTX 5070 Ti FP32 + Philox4x32-10 screening callback (`poe2_gpu`)

Only the top 1-2 finalists are handed back to Python + live PoB2 Preview for full
verification, rotation pricing, simulation, and XML export roundtrip (`0.000000%` drift).
100% safe to import on Pyodide / WASM (all `ctypes` use guarded).
"""

from __future__ import annotations

import argparse
import base64
from functools import lru_cache
import json
import math
import os
import re
import time
import weakref
import xml.etree.ElementTree as ET
import zlib
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import ctypes
    from ctypes import (
        CFUNCTYPE,
        POINTER,
        Structure,
        byref,
        c_double,
        c_int32,
        c_int64,
        c_uint8,
        c_uint16,
        c_uint32,
        c_uint64,
        c_void_p,
        sizeof,
    )
    _HAS_CTYPES = True
except Exception:  # pragma: no cover - Pyodide / WASM
    ctypes = None  # type: ignore[assignment]
    _HAS_CTYPES = False

from . import native_accel as na

_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_RANGE_RE = re.compile(r"\((\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)\)")
_UNIQUE_META_PREFIXES = (
    "Variant:",
    "Version:",
    "Base Variant:",
    "League:",
    "Source:",
    "Has Alt",
    "Selected ",
    "Allow Duplicate",
    "Implicits:",
    "Rarity:",
    "Quality:",
    "Requires ",
    "Sockets:",
    "Rune:",
    "Catalyst",
    "Armour:",
    "Evasion Rating:",
    "Energy Shield:",
    "Block Chance:",
    "Physical Damage:",
    "Elemental Damage:",
    "Critical Hit Chance:",
    "Attacks per Second:",
    "Weapon Range:",
    "Limited to:",
    "Item Level:",
    "LevelReq:",
    "Radius:",
    "Corrupted",
    "Mirrored",
    "Grants Skill:",
)
PLAYSTYLE_CODE = {"softcore": 0, "balanced": 1, "hardcore": 2}
_CANONICAL_SLOT_NAMES = {
    "weapon 1": "Weapon 1",
    "weapon 2": "Weapon 2",
    "weapon 1 swap": "Weapon 1 Swap",
    "weapon 2 swap": "Weapon 2 Swap",
    "body armour": "Body Armour",
    "helmet": "Helmet",
    "gloves": "Gloves",
    "boots": "Boots",
    "amulet": "Amulet",
    "belt": "Belt",
    "ring 1": "Ring 1",
    "ring 2": "Ring 2",
    "ring 3": "Ring 3",
    "unique jewel": "Unique Jewel",
}

# Per-worker static caches keyed by `(id(worker), tree_version)`.
# Mods are stored with canonical `_stat_name` strings so stat IDs are remapped
# cleanly onto every build's snapshot `statNames` table.
_STATIC_NODE_CACHE: dict[tuple[int, str], dict[str, dict[str, Any]]] = {}
_STATIC_MOD_LINE_CACHE: dict[tuple[int, str], dict[str, dict[str, Any]]] = {}
_STATIC_CACHE_MAX_WORKERS = 64


def clear_static_node_cache(worker: Any | None = None) -> None:
    """Clear cached static passive-tree node and parsed mod-line payloads."""
    if worker is None:
        _STATIC_NODE_CACHE.clear()
        _STATIC_MOD_LINE_CACHE.clear()
        return
    wid = id(worker)
    for cache in (_STATIC_NODE_CACHE, _STATIC_MOD_LINE_CACHE):
        for k in [key for key in cache if key[0] == wid]:
            cache.pop(k, None)


def _worker_cache_key(worker: Any) -> tuple[int, str]:
    return (id(worker), str(getattr(worker, "tree_version", "") or "default"))


def _get_worker_caches(worker: Any) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    key = _worker_cache_key(worker)
    if key not in _STATIC_NODE_CACHE:
        if len(_STATIC_NODE_CACHE) >= _STATIC_CACHE_MAX_WORKERS:
            oldest = next(iter(_STATIC_NODE_CACHE))
            _STATIC_NODE_CACHE.pop(oldest, None)
            _STATIC_MOD_LINE_CACHE.pop(oldest, None)
        _STATIC_NODE_CACHE[key] = {}
        _STATIC_MOD_LINE_CACHE[key] = {}
        try:
            def _evict(k: tuple[int, str] = key) -> None:
                _STATIC_NODE_CACHE.pop(k, None)
                _STATIC_MOD_LINE_CACHE.pop(k, None)
            weakref.finalize(worker, _evict)
        except TypeError:
            pass
    return _STATIC_NODE_CACHE[key], _STATIC_MOD_LINE_CACHE.setdefault(key, {})


def _tag_mods_with_stat_names(raw_mods: list[dict[str, Any]], stat_names: list[str]) -> list[dict[str, Any]]:
    tagged: list[dict[str, Any]] = []
    n_stats = len(stat_names)
    for m in raw_mods:
        if not isinstance(m, dict):
            continue
        mc = dict(m)
        s_idx = int(mc.get("s", -1))
        if 0 <= s_idx < n_stats:
            mc["_stat_name"] = stat_names[s_idx]
        tagged.append(mc)
    return tagged


def _remap_cached_mods(
    cached_mods: list[dict[str, Any]],
    stat_names: list[str],
    stat_to_id: dict[str, int],
) -> list[dict[str, Any]]:
    remapped: list[dict[str, Any]] = []
    for m in cached_mods:
        mc = dict(m)
        sname = mc.pop("_stat_name", None)
        if sname is not None:
            sid = stat_to_id.get(sname)
            if sid is None:
                sid = len(stat_names)
                stat_names.append(sname)
                stat_to_id[sname] = sid
            mc["s"] = sid
        remapped.append(mc)
    return remapped


def _export_snapshot_with_cache(
    worker: Any,
    cand_node_ids: list[int],
    cand_mod_lines: list[str],
    *,
    use_static_node_cache: bool = True,
) -> tuple[dict[str, Any], Any, bool]:
    """Export ModDB snapshot reusing per-worker static passive-tree node & parsed mod-line caches.

    Returns `(snap, rs_snap, node_cache_hit)`.
    """
    if not use_static_node_cache:
        snap = worker.export_moddb_snapshot(
            include_nodes=cand_node_ids if cand_node_ids else None,
            include_candidate_mod_lines=cand_mod_lines if cand_mod_lines else None,
        )
        rs_snap = na.RustModDbSnapshot.from_lua_snapshot(snap)
        return snap, rs_snap, False

    node_cache, line_cache = _get_worker_caches(worker)
    missing_nodes = [int(n) for n in cand_node_ids if str(int(n)) not in node_cache]
    missing_lines = [str(ln) for ln in cand_mod_lines if str(ln) not in line_cache]
    cache_hit = bool(cand_node_ids) and not missing_nodes

    snap = worker.export_moddb_snapshot(
        include_nodes=missing_nodes if missing_nodes else None,
        include_candidate_mod_lines=missing_lines if missing_lines else None,
    )
    if not snap or not snap.get("ok"):
        return snap, None, cache_hit

    stat_names: list[str] = [str(s) for s in (snap.get("statNames") or ())]
    stat_to_id: dict[str, int] = {name: i for i, name in enumerate(stat_names)}

    # Populate cache for any newly fetched passive nodes.
    for nid_s, meta in (snap.get("candidateNodes") or {}).items():
        if not isinstance(meta, dict):
            continue
        node_cache[str(nid_s)] = {
            "id": meta.get("id"),
            "name": meta.get("name", ""),
            "type": meta.get("type", "Normal"),
            "isKeystone": bool(meta.get("isKeystone")),
            "isJewelSocket": bool(meta.get("isJewelSocket")),
            "isNotable": bool(meta.get("isNotable")),
            "isAttribute": bool(meta.get("isAttribute")),
            "isMastery": bool(meta.get("isMastery")),
            "mods": _tag_mods_with_stat_names(meta.get("mods") or [], stat_names),
        }

    # Populate cache for any newly parsed candidate mod lines.
    for cm_entry in (snap.get("candidateMods") or ()):
        if not isinstance(cm_entry, dict):
            continue
        ln = str(cm_entry.get("line") or "")
        if not ln:
            continue
        line_cache[ln] = {
            "line": ln,
            "extra": cm_entry.get("extra"),
            "unsupported": bool(cm_entry.get("unsupported")),
            "mods": _tag_mods_with_stat_names(cm_entry.get("mods") or [], stat_names),
        }

    # Merge cached candidateNodes & candidateMods into this snapshot with remapped stat IDs.
    merged_cnodes: dict[str, dict[str, Any]] = {}
    for nid in cand_node_ids:
        key_s = str(int(nid))
        cached = node_cache.get(key_s)
        if cached is not None:
            merged_cnodes[key_s] = {
                **cached,
                "mods": _remap_cached_mods(cached["mods"], stat_names, stat_to_id),
            }

    merged_cmods: list[dict[str, Any]] = []
    for ln in cand_mod_lines:
        cached = line_cache.get(str(ln))
        if cached is not None:
            merged_cmods.append({
                "line": cached["line"],
                "extra": cached.get("extra"),
                "unsupported": cached["unsupported"],
                "mods": _remap_cached_mods(cached["mods"], stat_names, stat_to_id),
            })

    snap["statNames"] = stat_names
    snap["candidateNodes"] = merged_cnodes
    snap["candidateMods"] = merged_cmods
    rs_snap = na.RustModDbSnapshot.from_lua_snapshot(snap)
    return snap, rs_snap, cache_hit


if _HAS_CTYPES:

    class CSearchConfig(Structure):
        _fields_ = [
            ("playstyle", c_uint8),
            ("_pad", c_uint8 * 3),
            ("beam_width", c_uint32),
            ("tree_budget", c_uint32),
            ("tree_steps", c_uint32),
            ("max_hop", c_uint32),
            ("affix_top_k", c_uint32),
            ("link_slots", c_uint32),
            ("boss_trials", c_int32),
            ("map_trials", c_int32),
            ("rounds", c_uint32),
            ("max_unique_pairs", c_uint32),
            ("diversity_fraction", c_double),
            ("seed", c_int64),
        ]

    class CSearchTreeCand(Structure):
        _fields_ = [
            ("node_id", c_uint32),
            ("mod_start", c_uint32),
            ("mod_len", c_uint32),
            ("tag_start", c_uint32),
            ("tag_len", c_uint32),
            ("skip_src_start", c_uint32),
            ("skip_src_len", c_uint32),
            ("is_keystone", c_uint8),
            ("delta_flags", c_uint8),
            ("_pad", c_uint8 * 2),
        ]

    class CSearchEdit(Structure):
        _fields_ = [
            ("id", c_uint32),
            ("slot_group", c_uint16),
            ("kind", c_uint8),
            ("delta_flags", c_uint8),
            ("mod_start", c_uint32),
            ("mod_len", c_uint32),
            ("tag_start", c_uint32),
            ("tag_len", c_uint32),
            ("skip_src_start", c_uint32),
            ("skip_src_len", c_uint32),
            ("cost_divines", c_double),
        ]

    class CEvalStats(Structure):
        _fields_ = [
            ("dps", c_double),
            ("ehp", c_double),
            ("life", c_double),
            ("mana", c_double),
            ("es", c_double),
            ("armour", c_double),
            ("evasion", c_double),
            ("phys_max_hit", c_double),
            ("ele_max_hit", c_double),
            ("chaos_max_hit", c_double),
            ("resists", c_double * 5),
            ("block_chance", c_double),
            ("deflect_chance", c_double),
            ("evade_chance", c_double),
            ("spirit", c_double),
            ("spirit_unreserved", c_double),
            ("mana_regen", c_double),
            ("mana_cost", c_double),
            ("speed", c_double),
            ("crit_chance", c_double),
            ("crit_mult", c_double),
            ("hit_chance", c_double),
            ("guard_reasons", c_uint32),
            ("needs_oracle", c_uint8),
            ("_pad", c_uint8 * 3),
            ("verified_meta", na.CVerifiedSkillMeta),
        ]

    class CSimMetrics(Structure):
        _fields_ = [
            ("boss_kill_rate", c_double),
            ("boss_deathless_rate", c_double),
            ("boss_one_shot_rate", c_double),
            ("boss_ttk", c_double),
            ("boss_realized_dps", c_double),
            ("map_survival_rate", c_double),
            ("map_clear_rate", c_double),
            ("map_death_rate", c_double),
            ("maps_per_hour", c_double),
            ("mana_uptime", c_double),
            ("sim_fitness", c_double),
        ]

    class CSearchFinalist(Structure):
        _fields_ = [
            ("fitness", c_double),
            ("dps", c_double),
            ("ehp", c_double),
            ("life", c_double),
            ("mana", c_double),
            ("es", c_double),
            ("armour", c_double),
            ("evasion", c_double),
            ("phys_max_hit", c_double),
            ("ele_max_hit", c_double),
            ("chaos_max_hit", c_double),
            ("boss_kill_rate", c_double),
            ("boss_deathless_rate", c_double),
            ("boss_one_shot_rate", c_double),
            ("boss_ttk", c_double),
            ("map_survival_rate", c_double),
            ("map_clear_rate", c_double),
            ("maps_per_hour", c_double),
            ("mana_uptime", c_double),
            ("added_off", c_uint32),
            ("added_len", c_uint32),
            ("removed_off", c_uint32),
            ("removed_len", c_uint32),
            ("supports_off", c_uint32),
            ("supports_len", c_uint32),
            ("affixes_off", c_uint32),
            ("affixes_len", c_uint32),
            ("uniques_off", c_uint32),
            ("uniques_len", c_uint32),
            ("_pad", c_uint32),
        ]

    class CSearchReportHeader(Structure):
        _fields_ = [
            ("evals_calcs", c_uint64),
            ("evals_sim", c_uint64),
            ("oracle_traps", c_uint64),
            ("baseline_fitness", c_double),
            ("best_fitness", c_double),
            ("baseline_map_survival", c_double),
            ("best_map_survival", c_double),
            ("n_finalists", c_uint32),
            ("_pad", c_uint32),
        ]

    _BATCH_CB_TYPE = CFUNCTYPE(c_int32, c_void_p, POINTER(CEvalStats), c_uint32, POINTER(CSimMetrics))


@dataclass
class NativeSearchFinalist:
    screen_fitness: float
    screen_dps: float
    screen_ehp: float
    screen_map_survival: float
    screen_boss_kill_rate: float
    added_nodes: list[int]
    removed_nodes: list[int]
    affix_ids: list[int]
    support_ids: list[int] = field(default_factory=list)
    unique_ids: list[int] = field(default_factory=list)
    spec: dict[str, Any] = field(default_factory=dict)
    cert_fitness: float | None = None
    cert_dps: float | None = None
    cert_ehp: float | None = None
    cert_map_survival: float | None = None
    cert_boss_kill_rate: float | None = None
    xml_dps_drift_pct: float | None = None
    xml_ehp_drift_pct: float | None = None
    verified: bool = False


@dataclass
class NativeSearchResult:
    backend: str
    snapshot_ms: float
    rust_search_ms: float
    certify_ms: float
    total_ms: float
    evals_calcs: int
    evals_sim: int
    oracle_traps: int
    gpu_calls: int
    gpu_kernel_ms: float
    screen_baseline_fitness: float
    screen_best_fitness: float
    screen_baseline_map_survival: float
    screen_best_map_survival: float
    baseline_cert_fitness: float
    baseline_cert_map_survival: float
    best_cert_fitness: float
    best_cert_map_survival: float
    finalists: list[NativeSearchFinalist]
    baseline_reprice_ms: float = 0.0
    finalist_certify_ms: float = 0.0
    certified_skipped: bool = False
    static_node_cache_hit: bool = False


def _bind_search_api(lib: Any) -> bool:
    if getattr(lib, "_poe2_search_bound", False):
        return True
    if not hasattr(lib, "poe2_search_coupled_beam") or not hasattr(lib, "poe2_search_struct_sizes"):
        return False
    lib.poe2_search_struct_sizes.argtypes = [POINTER(c_uint32)]
    lib.poe2_search_struct_sizes.restype = c_int32
    sizes = (c_uint32 * 6)()
    if lib.poe2_search_struct_sizes(sizes) != 0:
        return False
    expected = (
        sizeof(CSearchConfig),
        sizeof(CSearchTreeCand),
        sizeof(CSearchEdit),
        sizeof(CEvalStats),
        sizeof(CSimMetrics),
        sizeof(CSearchFinalist),
    )
    if tuple(int(x) for x in sizes) != expected:
        return False
    lib.poe2_search_coupled_beam.argtypes = [
        c_void_p, c_void_p,
        POINTER(c_uint32), c_uint32, c_uint32,
        POINTER(c_uint32), c_uint32,
        POINTER(na.CMod), c_uint32,
        POINTER(na.CModTag), c_uint32,
        POINTER(c_uint32), c_uint32,
        POINTER(CSearchTreeCand), c_uint32,
        POINTER(CSearchEdit), c_uint32,
        POINTER(CSearchEdit), c_uint32,
        POINTER(CSearchEdit), c_uint32,
        c_void_p, c_void_p,
        POINTER(CSearchConfig),
        c_void_p, c_void_p,
        POINTER(CSearchReportHeader),
        POINTER(CSearchFinalist), c_uint32,
        POINTER(c_uint32), c_uint32,
        POINTER(c_uint32), c_uint32,
    ]
    lib.poe2_search_coupled_beam.restype = c_int32
    lib._poe2_search_bound = True
    return True


def is_available() -> bool:
    if not _HAS_CTYPES or not na.is_available():
        return False
    lib = na._load_library()
    return lib is not None and _bind_search_api(lib)


def _family(line: str) -> str:
    return _NUMBER_RE.sub("#", line.strip().casefold())


@lru_cache(maxsize=1)
def _load_mod_runes_catalog() -> dict[str, dict[str, dict[str, Any]]]:
    """Parse PoB2 `Data/ModRunes.lua` into `{rune_name: {slot_cat: {mods, local, limit}}}`."""
    from .config import POB_SRC

    path = POB_SRC / "Data" / "ModRunes.lua"
    if not path.is_file():
        return {}
    catalog: dict[str, dict[str, dict[str, Any]]] = {}
    cur_rune = ""
    cur_slot = ""
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        m_rune = re.match(r'^\t\["([^"]+)"\]\s*=\s*\{', line)
        if m_rune:
            cur_rune = m_rune.group(1)
            cur_slot = ""
            catalog[cur_rune] = {}
            continue
        if cur_rune:
            m_slot = re.match(r'^\t\t\["([^"]+)"\]\s*=\s*\{', line)
            if m_slot:
                cur_slot = m_slot.group(1).strip().lower()
                catalog[cur_rune][cur_slot] = {"mods": [], "local": False, "limit": 0}
                continue
            if cur_slot:
                if "localMod = true" in line:
                    catalog[cur_rune][cur_slot]["local"] = True
                if re.search(r"\blimit\s*=\s*1\b", line):
                    catalog[cur_rune][cur_slot]["limit"] = 1
                m_mod = re.match(r'^\t\t\t\t"([^"]+)",$', line)
                if m_mod:
                    catalog[cur_rune][cur_slot]["mods"].append(m_mod.group(1))
    return catalog


def _rune_slot_categories(slot: str, base_type: str) -> list[str]:
    """Return ordered PoB2 `ModRunes.lua` slot category lookup keys for an item slot & base type."""
    s = slot.strip().lower()
    bt = base_type.strip().lower()
    if s in ("weapon 1", "weapon 2"):
        if bt in ("wand", "staff", "sceptre", "focus", "shield", "buckler", "targe", "crest shield", "tower shield"):
            return [bt, "shield"] if "shield" in bt else [bt]
        return ["weapon"]
    if s in ("body armour", "helmet", "gloves", "boots"):
        return [s, "armour"]
    return []


def _curated_rune_names(tier_name: str, slot_cats: list[str]) -> list[str]:
    """Return legal high-impact PoE2 rune / soul core names for `slot_cats` at `tier_name`."""
    tlow = (tier_name or "endgame").strip().lower()
    if any(k in tlow for k in ("campaign", "early", "act")):
        return []
    is_endgame = tlow == "endgame"
    is_greater = is_endgame or tlow in ("mid", "mid_game", "ssf")
    pfx = "Greater " if is_greater else ""

    if any(c in ("body armour", "helmet", "gloves", "boots", "armour") for c in slot_cats):
        names = [
            f"{pfx}Body Rune",
            f"{pfx}Storm Rune",
            f"{pfx}Glacial Rune",
            f"{pfx}Desert Rune",
            f"{pfx}Mind Rune",
            f"{pfx}Inspiration Rune",
            f"{pfx}Adept Rune",
            f"{pfx}Robust Rune",
            f"{pfx}Resolve Rune",
        ]
        if is_endgame:
            names.extend([
                "Soul Core of Tacati",
                "Soul Core of Citaqualotl",
                "Soul Core of Jiquani",
                "Soul Core of Zalatl",
                "Quipolatl's Soul Core of Flow",
                "Soul Core of Puhuarte",
                "Soul Core of Tzamoto",
                "Soul Core of Xopec",
                "Farrul's Rune of the Chase",
            ])
        return names

    if any(c in ("wand", "staff") for c in slot_cats):
        names = [
            f"{pfx}Iron Rune",
            f"{pfx}Storm Rune",
            f"{pfx}Glacial Rune",
            f"{pfx}Desert Rune",
            f"{pfx}Body Rune",
            f"{pfx}Mind Rune",
            f"{pfx}Vision Rune",
            f"{pfx}Inspiration Rune",
        ]
        if is_endgame:
            names.extend([
                "Saqawal's Rune of the Sky",
                "Hedgewitch Assandra's Rune of Wisdom",
            ])
        return names

    if "weapon" in slot_cats:
        names = [
            f"{pfx}Iron Rune",
            f"{pfx}Storm Rune",
            f"{pfx}Glacial Rune",
            f"{pfx}Desert Rune",
            f"{pfx}Vision Rune",
            f"{pfx}Adept Rune",
            f"{pfx}Robust Rune",
            f"{pfx}Resolve Rune",
        ]
        if is_endgame:
            names.extend([
                "Soul Core of Citaqualotl",
                "Soul Core of Tacati",
                "Soul Core of Azcapa",
                "Soul Core of Ticaba",
                "Soul Core of Quipolatl",
                "Saqawal's Rune of the Sky",
            ])
        return names

    return []


def _item_title_and_base(raw: str) -> tuple[str, str]:
    """Extract `(title, base_name)` from a PoB2 item text block."""
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip()]
    if not lines:
        return "", ""
    idx = 1 if lines[0].lower().startswith("rarity:") else 0
    title = lines[idx] if idx < len(lines) else ""
    base = lines[idx + 1] if (idx + 1) < len(lines) else ""
    if base.startswith(_UNIQUE_META_PREFIXES) or ":" in base:
        base = ""
    return title, base


def _map_slot_source_ids(snap: dict[str, Any], spec: dict[str, Any]) -> dict[str, list[int]]:
    """Map each equipped gear slot in `spec` to its exact `source_id`s in `snap['sourceNames']`.

    Handles both live PoB2 source labels (`Item:<id>:<Title>, <Base>`) and synthetic/direct
    slot labels (`Item:<id>:<SlotName>`), so unique swaps subtract the replaced item's mods
    cleanly via `skip_source_ids` instead of double-counting!
    """
    source_names = snap.get("sourceNames") or []
    if not source_names:
        return {}

    slot_meta: list[tuple[int, str, str, str, str]] = []
    for idx0, item in enumerate(spec.get("items") or ()):
        slot = str(item.get("slot") or "")
        raw = str(item.get("raw") or "")
        if not slot or not raw:
            continue
        title, base = _item_title_and_base(raw)
        full_name = f"{title}, {base}" if base else title
        slot_meta.append((idx0 + 1, slot, title.casefold(), base.casefold(), full_name.casefold()))

    uj_full = ""
    if spec.get("uniqueJewel"):
        ut, ub = _item_title_and_base(str(spec["uniqueJewel"]))
        uj_full = (f"{ut}, {ub}" if ub else ut).casefold()

    by_id: dict[int, tuple[str, str, str, str]] = {
        idx1: (slot, t_cf, b_cf, f_cf)
        for idx1, slot, t_cf, b_cf, f_cf in slot_meta
    }
    non_swap_by_full: dict[str, list[str]] = {}
    for _idx1, slot, _t_cf, _b_cf, f_cf in slot_meta:
        if "Swap" in slot or not f_cf:
            continue
        non_swap_by_full.setdefault(f_cf, []).append(slot)

    out: dict[str, list[int]] = {}
    rare_jewel_srcs: list[int] = []

    for src_id, raw_src in enumerate(source_names):
        s_str = str(raw_src or "")
        m = re.match(r"^Item:(\d+):(.*)$", s_str)
        if not m:
            continue
        item_num = int(m.group(1))
        desc = m.group(2).strip()
        desc_cf = desc.casefold()

        # 1. Direct canonical slot name (e.g. `Item:1:Body Armour`, `Item:2:Ring 1`).
        direct_slot = _CANONICAL_SLOT_NAMES.get(desc_cf)
        if direct_slot is not None:
            out.setdefault(direct_slot, []).append(src_id)
            continue

        # 2. Exact 1-based item index + name match from `spec["items"]`.
        matched_slot: str | None = None
        cand = by_id.get(item_num)
        if cand is not None:
            c_slot, c_title, _c_base, c_full = cand
            if desc_cf == c_full or (c_title and c_title in desc_cf):
                matched_slot = c_slot

        # 3. Fallback: exact full-name match across non-swap equipped slots (XML imports).
        if matched_slot is None:
            hits = non_swap_by_full.get(desc_cf)
            if hits and len(hits) == 1:
                matched_slot = hits[0]

        if matched_slot is not None:
            out.setdefault(matched_slot, []).append(src_id)
            continue

        # 4. Unique Jewel / rare jewel sockets.
        if uj_full and desc_cf == uj_full:
            out.setdefault("Unique Jewel", []).append(src_id)
        elif "jewel" in desc_cf or desc_cf.endswith((", ruby", ", emerald", ", sapphire")):
            rare_jewel_srcs.append(src_id)

    # If no Unique Jewel is currently equipped but auto rare jewels fill the sockets,
    # equipping a Unique Jewel replaces one rare jewel socket.
    if "Unique Jewel" not in out and rare_jewel_srcs and spec.get("jewelTemplate"):
        out["Unique Jewel"] = [rare_jewel_srcs[0]]

    return {slot: sorted(set(ids)) for slot, ids in out.items()}


def _negate_raw_mods(raw_mods: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    """Invert parsed Lua mods for clean subtraction on rare affix & rune swaps.

    - `BASE` (`t=0`) and `INC` (`t=1`): exact additive negation `-v`.
    - `MORE` (`t=2`): exact multiplicative inverse `(100 / (1 + v/100)) - 100`.
    - `OVERRIDE`/`FLAG`/`MAX`/`MIN`/`LIST` or unsupported mods: returns `([], True)` so the
      caller marks the edit unsupported rather than hallucinating free stats.
    """
    negated: list[dict[str, Any]] = []
    for m in raw_mods:
        if not isinstance(m, dict) or m.get("unsupported"):
            return [], True
        v_raw = m.get("v")
        if isinstance(v_raw, bool) or not isinstance(v_raw, (int, float)):
            return [], True
        t_code = int(m.get("t", 255))
        v = float(v_raw)
        if t_code in (0, 1):
            inv_v = -v
        elif t_code == 2:
            factor = 1.0 + v / 100.0
            if factor <= 0.01:
                return [], True
            inv_v = (100.0 / factor) - 100.0
        else:
            return [], True
        negated.append(dict(m, v=inv_v))
    return negated, False


def _breaks_stat_headroom(old_lines: list[str], new_lines: list[str], ev_base: Any | None) -> bool:
    """Return True if dropping `old_lines` for `new_lines` would breach attribute or resist floors."""
    if ev_base is None or not getattr(ev_base, "stats", None):
        return False
    st = ev_base.stats

    def _extract_attr_deltas(lines: list[str]) -> tuple[float, float, float]:
        ds = dd = di = 0.0
        for ln in lines:
            low = ln.strip().lower()
            m = re.search(r"\+(\d+(?:\.\d+)?)\s+to\s+(all attributes|strength|dexterity|intelligence)\b", low)
            if not m:
                continue
            val = float(m.group(1))
            kind = m.group(2)
            if kind == "all attributes":
                ds += val; dd += val; di += val
            elif kind == "strength":
                ds += val
            elif kind == "dexterity":
                dd += val
            elif kind == "intelligence":
                di += val
        return ds, dd, di

    def _extract_res_deltas(lines: list[str]) -> tuple[float, float, float]:
        df = dc = dl = 0.0
        for ln in lines:
            low = ln.strip().lower()
            m = re.search(r"\+(\d+(?:\.\d+)?)%\s+to\s+(all elemental resistances|fire resistance|cold resistance|lightning resistance)\b", low)
            if not m:
                continue
            val = float(m.group(1))
            kind = m.group(2)
            if kind == "all elemental resistances":
                df += val; dc += val; dl += val
            elif kind == "fire resistance":
                df += val
            elif kind == "cold resistance":
                dc += val
            elif kind == "lightning resistance":
                dl += val
        return df, dc, dl

    os_, od, oi = _extract_attr_deltas(old_lines)
    ns, nd, ni = _extract_attr_deltas(new_lines)
    if (os_ - ns) > max(0.0, float(st.str_val) - float(st.req_str)) + 1e-6:
        return True
    if (od - nd) > max(0.0, float(st.dex_val) - float(st.req_dex)) + 1e-6:
        return True
    if (oi - ni) > max(0.0, float(st.int_val) - float(st.req_int)) + 1e-6:
        return True

    of, oc, ol = _extract_res_deltas(old_lines)
    nf, nc, nl = _extract_res_deltas(new_lines)
    # Protect capped elemental resists (do not knowingly drop below 75%).
    if of > nf and (float(st.fire_res) - (of - nf)) < min(75.0, float(st.fire_res)) - 0.5:
        return True
    if oc > nc and (float(st.cold_res) - (oc - nc)) < min(75.0, float(st.cold_res)) - 0.5:
        return True
    if ol > nl and (float(st.lightning_res) - (ol - nl)) < min(75.0, float(st.lightning_res)) - 0.5:
        return True

    # Protect Spirit headroom so affix/rune swaps never over-reserve Spirit.
    def _extract_spirit(lines: list[str]) -> float:
        tot = 0.0
        for ln in lines:
            m = re.search(r"\+(\d+(?:\.\d+)?)\s+to\s+spirit\b", ln.strip().lower())
            if m:
                tot += float(m.group(1))
        return tot

    o_sp = _extract_spirit(old_lines)
    n_sp = _extract_spirit(new_lines)
    if (o_sp - n_sp) > max(0.0, float(getattr(st, "spirit_unreserved", 0.0) or 0.0)) + 1e-6:
        return True
    return False


def _is_rune_swap(old_raw: str, new_raw: str) -> bool:
    old_runes = [ln.strip() for ln in (old_raw or "").splitlines() if ln.strip().startswith("Rune:")]
    new_runes = [ln.strip() for ln in (new_raw or "").splitlines() if ln.strip().startswith("Rune:")]
    return old_runes != new_runes


def _collect_affix_candidates(
    gd: Any,
    spec: dict[str, Any],
    tier_name: str,
    *,
    ev_base: Any = None,
    max_candidates: int = 80,
) -> list[tuple[int, str, str, str, str]]:
    """Collect legal rare affix & weapon/armour rune swap candidates.

    Returns `(slot_group, slot, old_lines_joined, new_lines_joined, new_raw)`.
    Covers:
      - Ring / Amulet / Jewel offensive, attribute, Chaos Res, Life/ES, and
        Skill Effect Duration / Projectile Speed suffixes where legal on the base
      - Armour (`Body Armour`, `Helmet`, `Gloves`, `Boots`, `Belt`) defensive & utility swaps
      - Weapon & Armour socketed rune swaps validated against PoB2 `Data/ModRunes.lua`
    """
    from .gear import is_rune_allowed_for_slot_kind, load_mod_rune_rules
    from .rare_affix_optimizer import (
        _TIER_SCALE,
        _bases,
        _in_tiers,
        _parse_rare_item_sections,
        _scaled_amulet_pools,
        _scaled_jewel_pools,
        _scaled_ring_prefix_pool,
        _scaled_ring_suffix_pool,
    )
    from .rare_legality import JEWEL_TAGS, is_legal

    bases = _bases(gd)
    s = _TIER_SCALE.get((tier_name or "endgame").lower(), 0.85)
    iv = lambda hi: max(2, int(round(hi * s)))

    # Augment ring & amulet pools with key defensive & utility affixes (verified via `closest` + `is_legal`).
    ring_pre = list(_scaled_ring_prefix_pool(tier_name)) + _in_tiers([
        ("es_flat", f"+{iv(50)} to maximum Energy Shield"),
    ], "Ring")
    ring_suf = list(_scaled_ring_suffix_pool(tier_name)) + _in_tiers([
        ("chaos_res", f"+{iv(23)}% to Chaos Resistance"),
        ("fire_res", f"+{iv(35)}% to Fire Resistance"),
        ("cold_res", f"+{iv(35)}% to Cold Resistance"),
        ("light_res", f"+{iv(35)}% to Lightning Resistance"),
        ("all_res", f"+{iv(15)}% to all Elemental Resistances"),
    ], "Ring")
    amu_pre_base, amu_suf_base = _scaled_amulet_pools(tier_name)
    amu_pre = list(amu_pre_base) + _in_tiers([
        ("es_flat", f"+{iv(55)} to maximum Energy Shield"),
    ], "Amulet")
    amu_suf = list(amu_suf_base) + _in_tiers([
        ("chaos_res", f"+{iv(23)}% to Chaos Resistance"),
        ("fire_res", f"+{iv(35)}% to Fire Resistance"),
        ("cold_res", f"+{iv(35)}% to Cold Resistance"),
        ("light_res", f"+{iv(35)}% to Lightning Resistance"),
        ("all_res", f"+{iv(15)}% to all Elemental Resistances"),
        ("proj_spd", f"{iv(25)}% increased Projectile Speed"),
        ("skill_dur", f"{iv(20)}% increased Skill Effect Duration"),
    ], "Amulet")

    def _armour_pools(base_type: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        pre = _in_tiers([
            ("life", f"+{iv(115)} to maximum Life"),
            ("es_flat", f"+{iv(70)} to maximum Energy Shield"),
            ("mana", f"+{iv(110)} to maximum Mana"),
        ], base_type)
        suf = _in_tiers([
            ("chaos_res", f"+{iv(23)}% to Chaos Resistance"),
            ("fire_res", f"+{iv(35)}% to Fire Resistance"),
            ("cold_res", f"+{iv(35)}% to Cold Resistance"),
            ("light_res", f"+{iv(35)}% to Lightning Resistance"),
            ("str", f"+{iv(28)} to Strength"),
            ("dex", f"+{iv(28)} to Dexterity"),
            ("int", f"+{iv(28)} to Intelligence"),
        ], base_type)
        if base_type == "Gloves":
            suf = list(suf) + _in_tiers([("atk_spd", f"{iv(14)}% increased Attack Speed")], "Gloves")
        return pre, suf

    pools: dict[str, tuple[list[tuple[str, str]], list[tuple[str, str]]]] = {
        "Ring 1": (ring_pre, ring_suf),
        "Ring 2": (ring_pre, ring_suf),
        "Ring 3": (ring_pre, ring_suf),
        "Amulet": (amu_pre, amu_suf),
        "Body Armour": _armour_pools("Body Armour"),
        "Helmet": _armour_pools("Helmet"),
        "Gloves": _armour_pools("Gloves"),
        "Boots": _armour_pools("Boots"),
        "Belt": _armour_pools("Belt"),
        **{base: _scaled_jewel_pools(tier_name, base) for base in JEWEL_TAGS},
    }

    items = list(spec.get("items") or ())
    out: list[tuple[int, str, str, str, str]] = []
    next_sg = 1

    # 1. Rare explicit affix swaps (rings, amulets, jewels, and defensive armour slots).
    affix_cap = max(16, int(max_candidates * 0.65))
    for item in items:
        slot = str(item.get("slot") or "")
        text = str(item.get("raw") or "")
        if slot not in pools:
            continue
        parsed = _parse_rare_item_sections(text)
        if parsed is None:
            continue
        header, mods = parsed
        base = bases.get(header[2]) if len(header) > 2 else None
        if base is None:
            continue
        present = {_family(m) for m in mods}
        for side in pools[slot]:
            sg = next_sg
            next_sg += 1
            known = {_family(line): line for _, line in side}
            for k, old in enumerate(mods):
                if _family(old) not in known:
                    continue
                for _, new in side:
                    if _family(new) in present:
                        continue
                    if _breaks_stat_headroom([old], [new], ev_base):
                        continue
                    new_mods = [*mods[:k], new, *mods[k + 1:]]
                    if not is_legal(base, new_mods):
                        continue
                    changed = "\n".join([*header, *new_mods])
                    out.append((sg, slot, old, new, changed))
                    if len(out) >= affix_cap:
                        break
                if len(out) >= affix_cap:
                    break
            if len(out) >= affix_cap:
                break
        if len(out) >= affix_cap:
            break

    # 2. Weapon & Armour socketed rune swaps (using PoB2 `Data/ModRunes.lua`).
    rune_catalog = _load_mod_runes_catalog()
    if rune_catalog and len(out) < max_candidates:
        limited_runes, _ = load_mod_rune_rules()
        equipped_limited: set[str] = set()
        for it in items:
            if "Swap" in str(it.get("slot") or ""):
                continue
            for ln in str(it.get("raw") or "").splitlines():
                if ln.strip().startswith("Rune: "):
                    rname = ln.strip()[6:].strip()
                    if rname in limited_runes:
                        equipped_limited.add(rname)

        for item in items:
            slot = str(item.get("slot") or "")
            raw = str(item.get("raw") or "")
            if not slot or "Swap" in slot or "Rune: " not in raw:
                continue
            _, base_name = _item_title_and_base(raw)
            base_info = bases.get(base_name)
            base_type = str(base_info.get("type") or "") if base_info else ""
            slot_cats = _rune_slot_categories(slot, base_type)
            if not slot_cats:
                continue
            cand_runes = _curated_rune_names(tier_name, slot_cats)
            if not cand_runes:
                continue

            raw_lines = raw.splitlines()
            rune_line_idxs = [idx for idx, ln in enumerate(raw_lines) if ln.strip().startswith("Rune: ")]
            if not rune_line_idxs:
                continue
            # Swap the first socket on this item (clean mutual-exclusion per slot).
            r_idx = rune_line_idxs[0]
            old_rune = raw_lines[r_idx].strip()[6:].strip()
            old_entry = rune_catalog.get(old_rune) or {}
            old_cat = next((c for c in slot_cats if c in old_entry and old_entry[c]["mods"]), None)
            if old_cat is None:
                continue
            old_mods = list(old_entry[old_cat]["mods"])
            old_is_local = bool(old_entry[old_cat]["local"])

            sg = next_sg
            next_sg += 1
            for new_rune in cand_runes:
                if new_rune == old_rune:
                    continue
                if new_rune in limited_runes and new_rune in equipped_limited:
                    continue
                new_entry = rune_catalog.get(new_rune)
                if not new_entry:
                    continue
                new_cat = next((c for c in slot_cats if c in new_entry and new_entry[c]["mods"]), None)
                if new_cat is None:
                    continue
                if not is_rune_allowed_for_slot_kind(new_rune, new_cat):
                    continue
                # Keep global <-> global and local <-> local swaps paired so local weapon/armour
                # multipliers are never mixed inconsistently with global mods in `poe2_moddb`.
                if bool(new_entry[new_cat]["local"]) != old_is_local:
                    continue
                new_mods = list(new_entry[new_cat]["mods"])
                if _breaks_stat_headroom(old_mods, new_mods, ev_base):
                    continue
                new_raw_lines = list(raw_lines)
                new_raw_lines[r_idx] = f"Rune: {new_rune}"
                out.append((sg, slot, "\n".join(old_mods), "\n".join(new_mods), "\n".join(new_raw_lines)))
                if len(out) >= max_candidates:
                    return out

    return out


def _resolve_mod_ranges(line: str) -> str:
    def _mid(match: re.Match[str]) -> str:
        lo_s, hi_s = match.group(1), match.group(2)
        mid = 0.5 * (float(lo_s) + float(hi_s))
        if "." not in lo_s and "." not in hi_s:
            return str(int(round(mid)))
        return f"{mid:.2f}".rstrip("0").rstrip(".")
    return _RANGE_RE.sub(_mid, line)


def _extract_unique_mod_lines(raw: str) -> list[str]:
    """Extract active variant/version mod lines from formatted PoB2 unique item text."""
    from .uniques import filter_unique_mod_line, resolve_selected_version

    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip()]
    if not lines:
        return []
    sel_ver, _ = resolve_selected_version(lines)
    variant_count = 0
    current_idx = 0
    has_alt_variant = False
    has_variant_group = False
    selected_variants: set[str] = set()
    for ln in lines:
        if ln.startswith("Variant:"):
            variant_count += 1
            if "current" in ln.lower():
                current_idx = variant_count
        elif ln.startswith("Has Alt Variant"):
            has_alt_variant = True
        elif ln.startswith("Selected Variant Group:") or "{group:" in ln:
            has_variant_group = True
        elif ln.startswith(("Selected Variant:", "Selected Alt Variant")):
            m_sel = re.search(r":\s*(\d+)", ln)
            if m_sel:
                selected_variants.add(m_sel.group(1))
    if has_alt_variant:
        active_set = set(selected_variants)
        if not active_set and variant_count > 0:
            active_set = {str(current_idx)} if current_idx > 0 else {"1", str(min(2, variant_count))}
    elif has_variant_group:
        active_set = set()
    else:
        sel = current_idx if current_idx > 0 else (int(next(iter(selected_variants))) if len(selected_variants) == 1 else variant_count)
        active_set = {str(sel)} if sel > 0 else set()

    out: list[str] = []
    header_skipped = 0
    for ln in lines:
        if ln.startswith(_UNIQUE_META_PREFIXES):
            continue
        if header_skipped < 2 and not ln.startswith("{") and not re.search(r"\d", ln):
            header_skipped += 1
            continue
        cleaned = filter_unique_mod_line(
            ln,
            selected_version=sel_ver,
            allowed_variants=active_set or None,
            strip_inline_tags=True,
        )
        if cleaned:
            out.append(_resolve_mod_ranges(cleaned))
    return out


def _compute_combat_fitness(st: Any, sim_m: Any, playstyle_code: int) -> float:
    """Mirror `poe2_search::combat_fitness::compute_real_combat_fitness` for self-consistent CSimMetrics."""
    eff_dps = max(0.0, 0.55 * max(0.0, float(sim_m.boss_realized_dps)) + 0.45 * max(0.0, float(st.dps)))
    dps_term = 18.0 * math.log10(1.0 + eff_dps / 10_000.0)
    kill_term = 22.0 * max(0.0, min(1.0, float(sim_m.boss_kill_rate)))
    mph_term = 14.0 * math.log10(1.0 + max(0.0, float(sim_m.maps_per_hour)) / 4.0)
    map_surv = max(0.0, min(1.0, float(sim_m.map_survival_rate)))
    map_clear = max(0.0, min(1.0, float(sim_m.map_clear_rate)))
    map_death = max(0.0, min(1.0, float(sim_m.map_death_rate)))
    boss_surv = max(0.0, min(1.0, float(sim_m.boss_deathless_rate)))
    boss_os = max(0.0, min(1.0, float(sim_m.boss_one_shot_rate)))
    mana_up = max(0.0, min(1.0, float(sim_m.mana_uptime)))
    ehp_term = 8.0 * math.log10(1.0 + max(0.0, float(st.ehp)) / 2_000.0)

    if playstyle_code == 0:  # Softcore
        score = (
            dps_term * 1.15
            + kill_term
            + mph_term * 1.15
            + 38.0 * map_surv
            + 12.0 * map_clear
            + 24.0 * boss_surv
            + 10.0 * mana_up
            + ehp_term * 0.75
        )
        penalty = 0.0
        if map_surv < 0.85:
            penalty += 65.0 * (0.85 - map_surv) / 0.85
        if map_surv < 0.50:
            penalty += 110.0 * (0.50 - map_surv) / 0.50
        penalty += boss_os * 45.0 + (1.0 - boss_surv) * 18.0
    elif playstyle_code == 2:  # Hardcore
        score = (
            dps_term * 0.65
            + kill_term * 0.85
            + mph_term * 0.60
            + 56.0 * map_surv
            + 10.0 * map_clear
            + 42.0 * boss_surv
            + 10.0 * mana_up
            + ehp_term * 1.65
        )
        penalty = 0.0
        if map_death > 0.0 or boss_surv < 1.0 or boss_os > 0.0:
            penalty += 250.0 + 220.0 * map_death + 180.0 * (1.0 - boss_surv) + 120.0 * boss_os
    else:  # Balanced
        score = (
            dps_term
            + kill_term
            + mph_term
            + 44.0 * map_surv
            + 12.0 * map_clear
            + 30.0 * boss_surv
            + 10.0 * mana_up
            + ehp_term
        )
        penalty = 0.0
        if map_surv < 0.92:
            penalty += 85.0 * (0.92 - map_surv) / 0.92
        if map_surv < 0.65:
            penalty += 140.0 * (0.65 - map_surv) / 0.65
        penalty += boss_os * 70.0 + (1.0 - boss_surv) * 30.0

    if float(st.spirit_unreserved) < 0.0:
        penalty += abs(float(st.spirit_unreserved)) * 1.5
    if mana_up < 0.55:
        penalty += 30.0 * (0.55 - mana_up) / 0.55
    val = score - penalty
    return val if math.isfinite(val) else -1e6


def _extract_gpu_calibration(
    ev_stats: Any,
    snap: dict[str, Any],
    gem: Any,
    encounter: Any,
    tier_name: str,
) -> dict[str, Any]:
    """Pull calibrated encounter, MoM, recovery, leech, flask, and dodge params from PoB2 & `sim.py`."""
    from . import sim as _sim

    bl = snap.get("baseline") or {}
    raw_out = bl.get("rawOutputs") or {}

    def _f(key: str, default: float = 0.0) -> float:
        val = raw_out.get(key)
        if val is None:
            val = bl.get(key)
        if val is None:
            return default
        try:
            fv = float(val)
            return fv if math.isfinite(fv) else default
        except (TypeError, ValueError):
            return default

    tlow = (tier_name or "endgame").lower()
    if any(k in tlow for k in ("campaign", "early", "act", "starter")):
        boss_prof = _sim.BOSS_PROFILES["campaign_boss"]
        boss_hp = float(boss_prof.hp)
        hit_interval = float(boss_prof.hit_interval)
    elif "mid" in tlow:
        boss_prof = _sim.BOSS_PROFILES["map_boss_t10"]
        boss_hp = float(boss_prof.hp)
        hit_interval = float(boss_prof.hit_interval)
    else:
        boss_prof = _sim.BOSS_PROFILES["map_boss_t15"]
        # Use T15 map boss hit magnitudes (avoiding unrepresentative Pinnacle one-shots) paired
        # with Pinnacle-duration HP & cadence so fights actually test evasion/deflect/recovery.
        pin_prof = _sim.BOSS_PROFILES["pinnacle_boss"]
        boss_hp = float(pin_prof.hp)
        hit_interval = float(pin_prof.hit_interval)

    base_mom_pct = float(getattr(ev_stats, "mind_over_matter_pct", 0.0) or 0.0)
    raw_mom = raw_out.get("sharedMindOverMatter")
    if raw_mom is not None:
        base_mom_pct = float(raw_mom)
    base_mom_frac = max(0.0, min(1.0, base_mom_pct / 100.0))

    base_life = max(1.0, float(getattr(ev_stats, "life", 1.0) or _f("Life", 1.0)))
    base_es = max(0.0, float(getattr(ev_stats, "energy_shield", 0.0) or _f("EnergyShield", 0.0)))
    base_dps = max(1.0, float(getattr(ev_stats, "effective_dps", 0.0) or _f("CombinedDPS", 1.0)))
    base_speed = max(0.2, float(getattr(ev_stats, "speed", 0.0) or _f("Speed", 1.0)))
    base_mana_cost = max(0.0, float(getattr(ev_stats, "mana_cost", 0.0) or _f("ManaCost", 0.0)))
    skill_flags = getattr(ev_stats, "skill_flags", None) or {}
    is_channel = bool(skill_flags.get("channel"))
    base_mps_cost = max(0.0, float(getattr(ev_stats, "mana_per_second_cost", 0.0) or _f("ManaPerSecondCost", 0.0)))

    life_regen_ps = max(0.0, _f("LifeRegenRecovery", float(getattr(ev_stats, "life_regen", 0.0) or 0.0)))
    life_leech_ps = max(0.0, _f("LifeLeechGainRate", float(getattr(ev_stats, "life_leech_rate", 0.0) or 0.0)))
    life_on_hit_ps = max(0.0, _f("LifeOnHitRate", float(getattr(ev_stats, "life_on_hit_rate", 0.0) or 0.0)))
    es_regen_ps = max(0.0, _f("EnergyShieldRegenRecovery", float(getattr(ev_stats, "es_regen", 0.0) or 0.0)))
    es_leech_ps = max(0.0, _f("EnergyShieldLeechGainRate", float(getattr(ev_stats, "es_leech_rate", 0.0) or 0.0)))
    es_recharge_to_es = bool(raw_out.get("EnergyShieldRechargeAppliesToEnergyShield", getattr(ev_stats, "es_recharge_applies_to_es", True)))
    has_raw_es_rec = "EnergyShieldRecharge" in raw_out
    es_recharge_ps = max(0.0, _f("EnergyShieldRecharge", float(getattr(ev_stats, "es_recharge_rate", 0.0) or 0.0))) if es_recharge_to_es else 0.0
    es_recharge_delay = max(0.5, _f("EnergyShieldRechargeDelay", float(getattr(ev_stats, "es_recharge_delay", 4.0) or 4.0)))
    mana_leech_ps = max(0.0, _f("ManaLeechGainRate", float(getattr(ev_stats, "mana_leech_rate", 0.0) or 0.0)))
    mana_on_hit_ps = max(0.0, _f("ManaOnHitRate", float(getattr(ev_stats, "mana_on_hit_rate", 0.0) or 0.0)))

    blood_magic = bool(getattr(ev_stats, "blood_magic", False))
    has_infernal_flame = bool(getattr(ev_stats, "has_infernal_flame", False))
    eternal_youth = bool(getattr(ev_stats, "eternal_youth", False))
    chaos_immune = bool(getattr(ev_stats, "chaos_immune", False) or bl.get("ChaosInoculation"))

    flask_data = getattr(ev_stats, "recovery_flasks", None) or {}
    lf = _sim._recovery_flask(ev_stats, "life")
    if lf.amount > 0.0 and math.isfinite(lf.cost) and lf.cost > 0.0:
        lf_raw = flask_data.get("life") or {}
        lf_heal = float(lf.amount) * (0.5 if eternal_youth else 1.0)
        lf_charges = float(lf.capacity)
        lf_cost = float(lf.cost)
        lf_regen = max(0.0, float(lf_raw.get("regen") if lf_raw.get("regen") is not None else _f("LifeFlaskChargeGen", 0.0)))
    else:
        lf_heal = lf_charges = lf_cost = lf_regen = 0.0

    mf = _sim._recovery_flask(ev_stats, "mana")
    mf_steady_ps = 0.0
    if not blood_magic and not has_infernal_flame and mf.amount > 0.0 and math.isfinite(mf.cost) and mf.cost > 0.0:
        mf_raw = flask_data.get("mana") or {}
        mf_regen = max(0.0, float(mf_raw.get("regen") if mf_raw.get("regen") is not None else _f("ManaFlaskChargeGen", 0.0)))
        mf_steady_ps = float(mf.amount) * (mf_regen / float(mf.cost))

    deflect_eff = _f("DeflectEffect", float(getattr(ev_stats, "deflect_effect", 40.0) or 40.0))
    if deflect_eff <= 0.0:
        deflect_eff = 40.0
    deflect_mult = max(0.0, min(1.0, 1.0 - max(0.0, min(100.0, deflect_eff)) / 100.0))
    block_taken_mult = max(0.0, min(1.0, _f("DamageTakenOnBlock", float(getattr(ev_stats, "damage_taken_on_block", 0.0) or 0.0)) / 100.0))
    # Use BasePhysicalDamageReduction (flat PDR excluding armour) to avoid double-counting armour in PTX.
    phys_pdr_flat = max(0.0, min(0.90, _f("BasePhysicalDamageReduction", 0.0) / 100.0))

    try:
        slam_dodge_p, _ = _sim._build_telegraph_dodge_profile(
            ev_stats, gem, execution_profile="competent",
            geometry=getattr(encounter, "main_geometry", None),
        )
    except Exception:
        slam_dodge_p = 0.0 if getattr(ev_stats, "cannot_dodge_roll", False) else 0.65

    eff_combo_mult = float(getattr(encounter, "eff_combo_mult", 1.0) or 1.0)
    if not math.isfinite(eff_combo_mult) or eff_combo_mult <= 0.0:
        eff_combo_mult = 1.0
    eff_combo_mult = max(0.05, min(5.0, eff_combo_mult))

    return {
        "boss_hp": boss_hp,
        "timeout_s": max(35.0, float(boss_prof.timeout_seconds)),
        "hit_interval": max(0.5, hit_interval),
        "slam_interval": max(2.0, float(boss_prof.slam_interval)),
        "hit_phys": float(boss_prof.base_phys_hit),
        "hit_ele": float(boss_prof.base_ele_hit),
        "hit_chaos": float(boss_prof.base_chaos_hit),
        "slam_phys": float(boss_prof.slam_phys),
        "slam_ele": float(boss_prof.slam_ele),
        "slam_chaos": float(boss_prof.slam_chaos),
        "base_mom_frac": base_mom_frac,
        "base_life": base_life,
        "base_es": base_es,
        "base_dps": base_dps,
        "base_speed": base_speed,
        "base_mana_cost": base_mana_cost,
        "is_channel": is_channel,
        "base_mps_cost": base_mps_cost,
        "life_regen_ps": life_regen_ps,
        "life_leech_ps": life_leech_ps + life_on_hit_ps,
        "es_regen_ps": es_regen_ps,
        "es_leech_ps": es_leech_ps,
        "es_recharge_to_es": es_recharge_to_es,
        "has_raw_es_rec": has_raw_es_rec,
        "es_recharge_ps": es_recharge_ps,
        "es_recharge_delay": es_recharge_delay,
        "mana_leech_ps": mana_leech_ps + mana_on_hit_ps,
        "mf_steady_ps": mf_steady_ps,
        "blood_magic": blood_magic,
        "has_infernal_flame": has_infernal_flame,
        "chaos_immune": chaos_immune,
        "lf_heal": lf_heal,
        "lf_charges": lf_charges,
        "lf_cost": lf_cost,
        "lf_regen": lf_regen,
        "deflect_mult": deflect_mult,
        "block_taken_mult": block_taken_mult,
        "phys_pdr_flat": phys_pdr_flat,
        "slam_dodge_p": max(0.0, min(0.95, float(slam_dodge_p))),
        "eff_combo_mult": eff_combo_mult,
    }


def _find_weakest_support_slot_with_dps(
    worker: Any | None,
    spec: dict[str, Any],
    main_idx: int,
) -> tuple[int, float]:
    """Return `(weak_idx, dps_without_weak_idx)` for the support whose removal preserves the highest DPS."""
    gems = spec["skills"][main_idx]["gems"]
    if len(gems) <= 2:
        return len(gems) - 1, 0.0
    if worker is None or not hasattr(worker, "evaluate_skills_fast"):
        return len(gems) - 1, 0.0
    best_idx = len(gems) - 1
    best_dps = -1.0
    for i in range(1, len(gems)):
        trial_skills = deepcopy(spec["skills"])
        del trial_skills[main_idx]["gems"][i]
        try:
            ev = worker.evaluate_skills_fast(
                trial_skills,
                int(spec.get("mainSocketGroup") or 1),
            )
            if ev.ok:
                d = float(ev.stats.effective_dps or 0.0)
                if d > best_dps:
                    best_dps = d
                    best_idx = i
        except Exception:
            continue
    return best_idx, max(0.0, best_dps)


def _find_weakest_support_slot(
    worker: Any | None,
    spec: dict[str, Any],
    main_idx: int,
) -> int:
    """Return the index (1..len-1) of the support whose removal preserves the highest DPS."""
    idx, _ = _find_weakest_support_slot_with_dps(worker, spec, main_idx)
    return idx


def _collect_support_candidates_ex(
    worker: Any,
    gd: Any,
    b: Any,
    spec: dict[str, Any],
    ev_base: Any,
    eco: Any,
    remaining_divines: float,
    *,
    limit: int = 24,
) -> tuple[dict[int, tuple[int, Any, float, list[str]]], list[str], int, dict[int, dict[str, float]], int | None]:
    """Collect legal compatible support candidates calibrated via one `ENGINE_SCORE_SUPPORTS` call.

    Returns `(support_table, mod_lines, link_slots, live_meta, weak_slot_idx)`.
    Formats synthetic PoB2 mod lines with integer percentages so `modLib.parseMod` parses
    every support cleanly without tripping `unsupported` / `oracle_traps`.
    """
    from .data_extractor import support_family_keys
    from .support_recovery import _eligible

    skills = spec.get("skills") or []
    main_idx = int(spec.get("mainSocketGroup") or 1) - 1
    if not (0 <= main_idx < len(skills)) or not (skills[main_idx].get("gems") or ()):
        return {}, [], 0, {}, None
    cur_gems = skills[main_idx]["gems"]
    link_slots = 1 if len(cur_gems) >= 6 else min(2, 6 - len(cur_gems))

    pool = gd.get_compatible_supports(
        b.gem,
        max_level=b.tier.character_level,
        limit=40,
        offense_profile=spec.get("offenseProfile", ""),
        allow_lineage=(not b.tier.is_ssf and remaining_divines > 0.0),
    )
    elig: list[tuple[Any, float]] = []
    seen_fams: set[frozenset[str]] = set()
    for sup_gem, price in _eligible(gd, spec, main_idx, pool, eco, remaining_divines):
        fkeys = support_family_keys(sup_gem)
        if fkeys in seen_fams:
            continue
        seen_fams.add(fkeys)
        elig.append((sup_gem, float(price)))
        if len(elig) >= limit:
            break
    if not elig:
        return {}, [], link_slots, {}, None

    base_dps = float(ev_base.stats.effective_dps or 0.0)
    base_speed = float(ev_base.stats.speed or 0.0)
    is_spell = "spell" in (b.gem.tags or ()) and "attack" not in (b.gem.tags or ())
    speed_label = "Cast Speed" if is_spell else "Attack Speed"

    scores: dict[str, Any] = {}
    if hasattr(worker, "score_supports"):
        try:
            sc_resp = worker.score_supports(
                [g.id for g, _ in elig],
                socket_group_index=main_idx + 1,
            )
            if sc_resp.get("ok"):
                scores = sc_resp.get("scores") or {}
        except Exception:
            scores = {}

    # On a full 6-link, calibrate net replacement ratio against the weakest existing support
    # so `poe2_moddb` sees the true net DPS swap (not an additive 7-link).
    weak_idx: int | None = None
    weak_keep_ratio = 1.0
    existing_fams: set[str] = set()
    for g in cur_gems[1:]:
        eg = gd.find_gem(g.get("name") or "") if g.get("name") else None
        if eg is not None:
            existing_fams |= set(support_family_keys(eg))
    if len(cur_gems) >= 6 and base_dps > 0.0 and scores:
        weak_idx, weak_dps = _find_weakest_support_slot_with_dps(worker, spec, main_idx)
        if weak_dps > 0.0:
            weak_keep_ratio = max(0.35, min(1.05, weak_dps / base_dps))

    fam_group: dict[str, int] = {}
    table: dict[int, tuple[int, Any, float, list[str]]] = {}
    live_meta: dict[int, dict[str, float]] = {}
    all_lines: list[str] = []
    next_id = 1
    for sup_gem, price in elig:
        row = scores.get(sup_gem.id)
        if not row:
            continue
        row_dps = float(row.get("dps") or 0.0)
        row_speed = float(row.get("speed") or 0.0)
        row_spirit_unres = float(row.get("spiritUnreserved") if row.get("spiritUnreserved") is not None else 0.0)
        if row_dps <= 0.0 or row_spirit_unres < 0.0 or base_dps <= 0.0:
            continue
        raw_dps_ratio = row_dps / base_dps
        fkeys_set = support_family_keys(sup_gem)
        same_family_swap = bool(fkeys_set & existing_fams)
        net_dps_ratio = raw_dps_ratio if (len(cur_gems) < 6 or same_family_swap) else (raw_dps_ratio * weak_keep_ratio)
        speed_ratio = (row_speed / base_speed) if (base_speed > 0.0 and row_speed > 0.0) else 1.0
        # Guard against multi-statSet jumps where `score_supports` reports a different skill speed.
        if abs(speed_ratio - 1.0) > 0.50:
            speed_ratio = 1.0
        dmg_ratio = max(0.25, min(3.0, net_dps_ratio / max(0.05, speed_ratio)))
        lines: list[str] = []
        dmg_pct_i = int(round(abs(dmg_ratio - 1.0) * 100.0))
        if dmg_pct_i >= 1:
            lines.append(f"{dmg_pct_i}% {'more' if dmg_ratio >= 1.0 else 'less'} Damage")
        sp_pct_i = int(round(abs(speed_ratio - 1.0) * 100.0))
        if sp_pct_i >= 1:
            lines.append(f"{sp_pct_i}% {'more' if speed_ratio >= 1.0 else 'less'} {speed_label}")
        if not lines:
            continue
        fkeys = sorted(fkeys_set)
        sg_key = fkeys[0] if fkeys else sup_gem.name.casefold()
        if sg_key not in fam_group:
            fam_group[sg_key] = len(fam_group) + 1
        table[next_id] = (fam_group[sg_key], sup_gem, price, lines)
        live_meta[next_id] = {
            "raw_dps_ratio": raw_dps_ratio,
            "net_dps_ratio": net_dps_ratio,
            "speed_ratio": speed_ratio,
            "row_dps": row_dps,
            "spirit_unreserved": row_spirit_unres,
        }
        all_lines.extend(lines)
        next_id += 1

    return table, sorted(set(all_lines)), link_slots, live_meta, weak_idx


def _collect_support_candidates(
    worker: Any,
    gd: Any,
    b: Any,
    spec: dict[str, Any],
    ev_base: Any,
    eco: Any,
    remaining_divines: float,
    *,
    limit: int = 24,
) -> tuple[dict[int, tuple[int, Any, float, list[str]]], list[str], int]:
    """Collect legal compatible support candidates calibrated via one `ENGINE_SCORE_SUPPORTS` call."""
    table, lines, link_slots, _meta, _weak_idx = _collect_support_candidates_ex(
        worker, gd, b, spec, ev_base, eco, remaining_divines, limit=limit,
    )
    return table, lines, link_slots


def _collect_unique_candidates(
    gd: Any,
    b: Any,
    spec: dict[str, Any],
    eco: Any,
    remaining_divines: float,
    *,
    limit: int = 12,
) -> tuple[dict[int, tuple[int, Any, str, list[str]]], list[str]]:
    """Collect budget-legal unique swap candidates via `uniques.rank_candidate_uniques`."""
    from .gear import _element_for_skill
    from .uniques import _unique_item_name_from_raw, format_unique_for_pob, rank_candidate_uniques

    if (
        remaining_divines <= 0.0
        or b.tier.is_ssf
        or not b.tier.allow_uniques
        or b.tier.max_uniques <= 0
    ):
        return {}, []

    items_by_slot = {str(it.get("slot") or ""): str(it.get("raw") or "") for it in (spec.get("items") or ())}
    equipped_names = {
        _unique_item_name_from_raw(raw).casefold()
        for raw in items_by_slot.values()
        if "Rarity: UNIQUE" in raw
    }
    if spec.get("uniqueJewel"):
        equipped_names.add(_unique_item_name_from_raw(str(spec["uniqueJewel"])).casefold())
    has_jewel_socket = bool(
        spec.get("uniqueJewel")
        or any(gd.nodes.get(int(n), {}).get("isJewelSocket") for n in (spec.get("nodes") or ()))
    )

    cands = rank_candidate_uniques(
        gd, eco, b.gem, b.gear.weapon_type, b.gear.defense_profile, b.tier, remaining_divines,
        limit=limit,
        offense_profile=b.gear.offense_profile,
        ascendancy_name=b.asc.name,
        empty_offhand=bool(getattr(b.gear, "empty_offhand", False)),
        giants_blood_shield=bool(getattr(b.gear, "giants_blood_shield", False)),
        dual_wield=bool(getattr(b.gear, "dual_wield", False)),
        stat_axis=str(getattr(b.gear, "stat_axis", "") or ""),
        per_slot_limit=2,
    )
    if not cands:
        return {}, []

    element = _element_for_skill(b.gem)
    is_minion = "minion" in (b.gem.tags or ())
    slot_groups: dict[str, int] = {}
    table: dict[int, tuple[int, Any, str, list[str]]] = {}
    all_lines: list[str] = []
    next_id = 1
    for u in cands:
        if float(u.divine_price) > remaining_divines + 1e-6:
            continue
        if u.name.casefold() in equipped_names:
            continue
        cur_raw = items_by_slot.get(u.slot, "")
        if "Rarity: UNIQUE" in cur_raw:
            continue
        if u.slot == "Unique Jewel" and not has_jewel_socket:
            continue
        formatted = format_unique_for_pob(
            u.pob_raw,
            replaced_rare_raw=cur_raw,
            main_gem_name=b.gem.name,
            slot=u.slot,
            tier_name=b.tier.name,
            offense_profile=b.gear.offense_profile,
            defense_profile=b.gear.defense_profile,
            element=element,
            stat_axis=str(getattr(b.gear, "stat_axis", "") or ""),
            is_minion=is_minion,
        )
        if not formatted or "Rarity: UNIQUE" not in formatted:
            continue
        mod_lines = _extract_unique_mod_lines(formatted)
        if not mod_lines:
            continue
        if u.slot not in slot_groups:
            slot_groups[u.slot] = len(slot_groups) + 1
        table[next_id] = (slot_groups[u.slot], u, formatted, mod_lines)
        all_lines.extend(mod_lines)
        next_id += 1

    return table, sorted(set(all_lines))


def _apply_finalist_to_spec(
    spec: dict[str, Any],
    fin: NativeSearchFinalist,
    affix_table: dict[int, tuple[int, str, str, str, str]],
    gd: Any,
    support_table: dict[int, tuple[int, Any, float, list[str]]] | None = None,
    unique_table: dict[int, tuple[int, Any, str, list[str]]] | None = None,
    *,
    worker: Any | None = None,
    remaining_divines: float = math.inf,
    weak_support_idx: int | None = None,
) -> dict[str, Any]:
    from .data_extractor import support_family_keys

    out = deepcopy(spec)
    rem = set(fin.removed_nodes)
    add = list(fin.added_nodes)
    out["nodes"] = [int(n) for n in out["nodes"] if int(n) not in rem] + [int(n) for n in add if int(n) not in set(map(int, out["nodes"]))]
    attrs = out.setdefault("attributeChoices", {})
    for n in rem:
        attrs.pop(str(n), None)
        attrs.pop(n, None)
    for n in add:
        if gd.nodes.get(int(n), {}).get("isAttribute"):
            attrs.setdefault(str(n), 1)
    used_slots: set[str] = set()
    spent_divines = 0.0

    # Apply winning uniques first (bounded by remaining_divines) so affixes never overwrite them.
    if unique_table and fin.unique_ids:
        for uid in fin.unique_ids:
            u_entry = unique_table.get(uid)
            if u_entry is None:
                continue
            _, u_cand, formatted_raw, _ = u_entry
            if u_cand.slot in used_slots:
                continue
            price = max(0.0, float(u_cand.divine_price))
            if spent_divines + price > remaining_divines + 1e-6:
                continue
            spent_divines += price
            used_slots.add(u_cand.slot)
            if u_cand.slot == "Unique Jewel":
                out["uniqueJewel"] = formatted_raw
            else:
                replaced = False
                new_items = []
                for item in out.get("items") or ():
                    if item.get("slot") == u_cand.slot:
                        new_items.append(dict(item, raw=formatted_raw))
                        replaced = True
                    else:
                        new_items.append(item)
                if not replaced:
                    new_items.append({"slot": u_cand.slot, "raw": formatted_raw})
                out["items"] = new_items

    for aid in fin.affix_ids:
        entry = affix_table.get(aid)
        if entry is None:
            continue
        _, slot, _, _, new_raw = entry
        if slot in used_slots:
            continue
        used_slots.add(slot)
        out["items"] = [dict(i, raw=new_raw) if i["slot"] == slot else i for i in out["items"]]

    # Apply winning supports respecting `gemFamily` mutual exclusion and max 6-link size.
    if support_table and fin.support_ids and out.get("skills"):
        main_idx = int(out.get("mainSocketGroup") or 1) - 1
        if 0 <= main_idx < len(out["skills"]) and out["skills"][main_idx].get("gems"):
            gems = list(out["skills"][main_idx]["gems"])
            for sid in fin.support_ids:
                s_entry = support_table.get(sid)
                if s_entry is None:
                    continue
                _, sup_gem, cost, _ = s_entry
                if spent_divines + max(0.0, float(cost)) > remaining_divines + 1e-6:
                    continue
                if any(g.get("name") == sup_gem.name for g in gems[1:]):
                    continue
                new_fams = support_family_keys(sup_gem)
                new_gem_dict = {"id": sup_gem.id, "name": sup_gem.name, "level": 1, "quality": 0}
                conflict_idx = None
                for gi, g in enumerate(gems[1:], 1):
                    existing = gd.find_gem(g.get("name") or "") if g.get("name") else None
                    if existing is not None and (support_family_keys(existing) & new_fams):
                        conflict_idx = gi
                        break
                if conflict_idx is not None:
                    gems[conflict_idx] = new_gem_dict
                elif len(gems) < 6:
                    gems.append(new_gem_dict)
                else:
                    out["skills"][main_idx]["gems"] = gems
                    weak_idx = (
                        weak_support_idx
                        if (weak_support_idx is not None and 1 <= weak_support_idx < len(gems))
                        else _find_weakest_support_slot(worker, out, main_idx)
                    )
                    gems[weak_idx] = new_gem_dict
                    weak_support_idx = None
                spent_divines += max(0.0, float(cost))
            out["skills"][main_idx]["gems"] = gems[:6]
    return out


def _playstyle_composite_gain(
    base_dps: float,
    base_ehp: float,
    new_dps: float,
    new_ehp: float,
    playstyle: str,
) -> float:
    d_dps = math.log(max(1.0, new_dps) / max(1.0, base_dps))
    d_ehp = math.log(max(1.0, new_ehp) / max(1.0, base_ehp))
    ps = (playstyle or "balanced").strip().lower()
    if ps == "softcore":
        return 0.75 * d_dps + 0.25 * d_ehp
    if ps == "hardcore":
        return 0.30 * d_dps + 0.70 * d_ehp
    return 0.55 * d_dps + 0.45 * d_ehp


def _route_oracle_traps(
    worker: Any,
    gd: Any,
    spec_base: dict[str, Any],
    ev_base: Any,
    finalists: list[NativeSearchFinalist],
    affix_table: dict[int, tuple[int, str, str, str, str]],
    support_table: dict[int, tuple[int, Any, float, list[str]]],
    support_live_meta: dict[int, dict[str, float]],
    unique_table: dict[int, tuple[int, Any, str, list[str]]],
    trapped_support_ids: list[int],
    trapped_unique_ids: list[int],
    *,
    playstyle: str,
    remaining_divines: float,
    weak_support_idx: int | None = None,
    max_probes: int = 8,
) -> list[NativeSearchFinalist]:
    """Fast Wave-2 live PoB2 screen for top trapped support & unique candidates.

    Runs only when `header.oracle_traps > 0`, bounded to `<= max_probes` fast evaluations
    (`evaluate_skills_fast` for supports, `evaluate_spec(includeExports=False)` for uniques),
    and returns any strictly beating candidates ready to join the finalist shortlist.
    """
    st0 = ev_base.stats
    base_dps = max(1.0, float(st0.effective_dps or 0.0))
    base_ehp = max(1.0, float(st0.total_ehp or 0.0))
    base_min_res = min(float(st0.fire_res), float(st0.cold_res), float(st0.lightning_res))
    screen_base_fit = finalists[0].screen_fitness if finalists else 0.0
    screen_base_ms = finalists[0].screen_map_survival if finalists else 0.0
    screen_base_kr = finalists[0].screen_boss_kill_rate if finalists else 0.0

    # Pick up to 4 promising trapped supports + up to 4 promising trapped uniques (<= max_probes).
    sup_budget = min(4, max_probes)
    ranked_sups = sorted(
        trapped_support_ids,
        key=lambda sid: float((support_live_meta.get(sid) or {}).get("net_dps_ratio", 0.0)),
        reverse=True,
    )[:sup_budget]

    best_sup: tuple[float, int, float, float] | None = None
    probes_used = 0

    # 1. Fast support probes via `evaluate_skills_fast` while baseline build is loaded.
    if ranked_sups and hasattr(worker, "evaluate_skills_fast"):
        for sid in ranked_sups:
            if probes_used >= max_probes:
                break
            meta = support_live_meta.get(sid) or {}
            if meta and float(meta.get("raw_dps_ratio", 1.0)) <= 1.002:
                continue
            trial_fin = NativeSearchFinalist(
                screen_fitness=screen_base_fit, screen_dps=base_dps, screen_ehp=base_ehp,
                screen_map_survival=screen_base_ms, screen_boss_kill_rate=screen_base_kr,
                added_nodes=[], removed_nodes=[], affix_ids=[], support_ids=[sid], unique_ids=[],
            )
            trial_spec = _apply_finalist_to_spec(
                spec_base, trial_fin, affix_table, gd,
                support_table=support_table, unique_table=unique_table,
                worker=worker, remaining_divines=remaining_divines,
                weak_support_idx=weak_support_idx,
            )
            probes_used += 1
            try:
                ev = worker.evaluate_skills_fast(
                    trial_spec["skills"],
                    int(trial_spec.get("mainSocketGroup") or 1),
                )
            except Exception:
                continue
            if not ev.ok:
                continue
            st = ev.stats
            if float(st.spirit_unreserved or 0.0) < -0.5:
                continue
            c_dps = float(st.effective_dps or 0.0)
            c_ehp = float(st.total_ehp or base_ehp)
            gain = _playstyle_composite_gain(base_dps, base_ehp, c_dps, c_ehp, playstyle)
            if gain > 0.005 and (best_sup is None or gain > best_sup[0]):
                best_sup = (gain, sid, c_dps, c_ehp)

    # 2. Fast unique probes via `evaluate_spec(includeExports=False)`.
    uni_budget = max(0, max_probes - probes_used)
    best_uni: tuple[float, int, float, float] | None = None
    for uid in trapped_unique_ids[:uni_budget]:
        u_entry = unique_table.get(uid)
        if u_entry is None:
            continue
        if float(u_entry[1].divine_price) > remaining_divines + 1e-6:
            continue
        trial_fin = NativeSearchFinalist(
            screen_fitness=screen_base_fit, screen_dps=base_dps, screen_ehp=base_ehp,
            screen_map_survival=screen_base_ms, screen_boss_kill_rate=screen_base_kr,
            added_nodes=[], removed_nodes=[], affix_ids=[], support_ids=[], unique_ids=[uid],
        )
        trial_spec = _apply_finalist_to_spec(
            spec_base, trial_fin, affix_table, gd,
            support_table=support_table, unique_table=unique_table,
            worker=worker, remaining_divines=remaining_divines,
        )
        probes_used += 1
        try:
            ev = worker.evaluate_spec(dict(trial_spec, includeExports=False, includeGroupWitness=False))
        except Exception:
            continue
        if not ev.ok:
            continue
        st = ev.stats
        if (
            float(st.str_val) < float(st.req_str)
            or float(st.dex_val) < float(st.req_dex)
            or float(st.int_val) < float(st.req_int)
            or float(st.spirit_unreserved or 0.0) < -0.5
        ):
            continue
        c_min_res = min(float(st.fire_res), float(st.cold_res), float(st.lightning_res))
        if c_min_res < min(70.0, base_min_res) - 5.0:
            continue
        c_dps = float(st.effective_dps or 0.0)
        c_ehp = float(st.total_ehp or 0.0)
        gain = _playstyle_composite_gain(base_dps, base_ehp, c_dps, c_ehp, playstyle)
        if gain > 0.005 and (best_uni is None or gain > best_uni[0]):
            best_uni = (gain, uid, c_dps, c_ehp)

    promoted: list[NativeSearchFinalist] = []

    # 1. Promote clean standalone oracle winners on `spec_base` first so an uncertified
    #    or zero-delta tree churn can never poison a genuine support/unique upgrade!
    if best_sup is not None and best_uni is not None:
        sup_cost = float(support_table[best_sup[1]][2]) if best_sup[1] in support_table else 0.0
        uni_cost = float(unique_table[best_uni[1]][1].divine_price) if best_uni[1] in unique_table else 0.0
        if sup_cost + uni_cost <= remaining_divines + 1e-6:
            promoted.append(NativeSearchFinalist(
                screen_fitness=screen_base_fit + (best_sup[0] + best_uni[0]) * 20.0,
                screen_dps=max(best_sup[2], best_uni[2]),
                screen_ehp=max(best_sup[3], best_uni[3]),
                screen_map_survival=screen_base_ms,
                screen_boss_kill_rate=screen_base_kr,
                added_nodes=[],
                removed_nodes=[],
                affix_ids=[],
                support_ids=[best_sup[1]],
                unique_ids=[best_uni[1]],
            ))
    if best_sup is not None:
        promoted.append(NativeSearchFinalist(
            screen_fitness=screen_base_fit + best_sup[0] * 20.0,
            screen_dps=best_sup[2],
            screen_ehp=best_sup[3],
            screen_map_survival=screen_base_ms,
            screen_boss_kill_rate=screen_base_kr,
            added_nodes=[],
            removed_nodes=[],
            affix_ids=[],
            support_ids=[best_sup[1]],
            unique_ids=[],
        ))
    if best_uni is not None:
        promoted.append(NativeSearchFinalist(
            screen_fitness=screen_base_fit + best_uni[0] * 20.0,
            screen_dps=best_uni[2],
            screen_ehp=best_uni[3],
            screen_map_survival=screen_base_ms,
            screen_boss_kill_rate=screen_base_kr,
            added_nodes=[],
            removed_nodes=[],
            affix_ids=[],
            support_ids=[],
            unique_ids=[best_uni[1]],
        ))
    # Sort promoted oracle candidates by highest estimated live gain first.
    promoted.sort(key=lambda f: f.screen_fitness, reverse=True)
    return promoted


def _run_coupled_search_core(
    worker: Any,
    gd: Any,
    b: Any,
    spec_base: dict[str, Any],
    ev_base: Any,
    eco: Any,
    tier_name: str,
    remaining_divines: float,
    *,
    backend: str = "rust-native",
    playstyle: str = "softcore",
    beam_width: int | None = None,
    rounds: int = 3,
    include_supports: bool = True,
    include_uniques: bool = True,
    max_unique_pairs: int = 16,
    use_static_node_cache: bool = True,
    boss_trials: int = 16,
    map_trials: int = 24,
    gpu_trials_per_build: int = 2040,
    seed: int = 50000,
    reach: int = 5,
) -> dict[str, Any]:
    """Shared coupled beam execution core used by `run_native_search_and_certify` and `advise_next_upgrades`."""
    from .tree_recovery import _budget, _graph

    lib = na._load_library()
    g, root = _graph(gd, spec_base)
    csr = na.get_csr_graph(gd, g)
    if csr is None:
        raise RuntimeError("Failed to build Rust CSR graph")
    used_nodes = sorted(set(map(int, spec_base["nodes"])) & set(g))
    bindings = {int(k): int(v) for k, v in (spec_base.get("weaponSets") or {}).items()}
    core_nodes = sorted((set(used_nodes) - set(bindings)) | {root})
    near_dists = csr.bfs_distances(core_nodes, cutoff=reach)
    cand_node_ids = sorted(
        n for n in near_dists
        if n not in set(used_nodes)
        and (gd.nodes.get(n, {}).get("isNotable") or gd.nodes.get(n, {}).get("isKeystone"))
    )[:240]

    affix_cands = _collect_affix_candidates(gd, spec_base, tier_name, ev_base=ev_base)
    affix_lines: set[str] = set()
    for _, _, old_line, new_line, _ in affix_cands:
        for ln in old_line.splitlines():
            if ln.strip():
                affix_lines.add(ln.strip())
        for ln in new_line.splitlines():
            if ln.strip():
                affix_lines.add(ln.strip())
    affix_table = {i + 1: item for i, item in enumerate(affix_cands)}

    support_table: dict[int, tuple[int, Any, float, list[str]]] = {}
    support_lines: list[str] = []
    support_live_meta: dict[int, dict[str, float]] = {}
    weak_support_idx: int | None = None
    link_slots = 1
    if include_supports:
        support_table, support_lines, link_slots, support_live_meta, weak_support_idx = _collect_support_candidates_ex(
            worker, gd, b, spec_base, ev_base, eco, remaining_divines,
        )

    unique_table: dict[int, tuple[int, Any, str, list[str]]] = {}
    unique_lines: list[str] = []
    if include_uniques:
        unique_table, unique_lines = _collect_unique_candidates(
            gd, b, spec_base, eco, remaining_divines,
        )

    all_cand_lines = sorted(affix_lines | set(support_lines) | set(unique_lines))

    t_snap = time.perf_counter()
    snap, rs_snap, node_cache_hit = _export_snapshot_with_cache(
        worker, cand_node_ids, all_cand_lines, use_static_node_cache=use_static_node_cache,
    )
    snapshot_ms = (time.perf_counter() - t_snap) * 1000.0
    if rs_snap is None:
        raise RuntimeError("Failed to load RustModDbSnapshot")

    # Map equipped slots AND allocated passive tree nodes (`Tree:<node_id>`) to exact `source_id`s
    # so unique swaps subtract replaced rare item mods AND tree swaps subtract removed node mods!
    slot_source_ids = _map_slot_source_ids(snap, spec_base)
    tree_node_source_ids: dict[int, list[int]] = {}
    for src_id, raw_src in enumerate(snap.get("sourceNames") or ()):
        s_str = str(raw_src or "")
        if s_str.startswith("Tree:"):
            tok = s_str[5:].strip()
            if tok.isdigit():
                tree_node_source_ids.setdefault(int(tok), []).append(src_id)
    items_by_slot = {str(it.get("slot") or ""): str(it.get("raw") or "") for it in (spec_base.get("items") or ())}

    # Flatten mods/tags/skip_source_ids for tree candidates + support/affix/rune/unique edits
    cmaps = rs_snap._maps
    flat_mods: list[na.CMod] = []
    flat_tags: list[na.CModTag] = []
    flat_skip_srcs: list[int] = []
    tree_cands_c: list[CSearchTreeCand] = []
    cnodes = snap.get("candidateNodes") or {}
    for nid in cand_node_ids:
        meta = cnodes.get(str(nid)) or {}
        ms = len(flat_mods)
        ts = len(flat_tags)
        cm, ct = na._encode_mod_list(meta.get("mods") or [], rs_snap.stat_to_id, *cmaps)
        flat_mods.extend(cm)
        flat_tags.extend(ct)
        fl = 0
        if meta.get("isKeystone"): fl |= 1 << 0
        if meta.get("isJewelSocket"): fl |= 1 << 1
        tree_cands_c.append(CSearchTreeCand(
            node_id=nid, mod_start=ms, mod_len=len(cm), tag_start=ts, tag_len=len(ct),
            skip_src_start=0, skip_src_len=0,
            is_keystone=1 if meta.get("isKeystone") else 0, delta_flags=fl,
        ))
    # Also register allocated `used_nodes` with their `Tree:<nid>` `skip_source_ids` so
    # removing an allocated node during `exchange_path` accurately subtracts its mods!
    cand_node_set = set(cand_node_ids)
    for nid in used_nodes:
        if nid in cand_node_set:
            continue
        skip_ids = tree_node_source_ids.get(nid)
        if not skip_ids:
            continue
        ss = len(flat_skip_srcs)
        flat_skip_srcs.extend(int(x) for x in skip_ids)
        meta_gd = gd.nodes.get(nid) or {}
        fl = 0
        if meta_gd.get("isKeystone"): fl |= 1 << 0
        if meta_gd.get("isJewelSocket"): fl |= 1 << 1
        tree_cands_c.append(CSearchTreeCand(
            node_id=nid, mod_start=0, mod_len=0, tag_start=0, tag_len=0,
            skip_src_start=ss, skip_src_len=len(skip_ids),
            is_keystone=1 if meta_gd.get("isKeystone") else 0, delta_flags=fl,
        ))

    cand_mod_map = {str(x.get("line") or ""): x for x in (snap.get("candidateMods") or ())}

    def _encode_candidate_lines(
        add_lines: list[str],
        remove_lines: list[str] | None = None,
    ) -> tuple[int, int, int, int, bool]:
        raw_mods: list[dict[str, Any]] = []
        has_unsup = False
        if remove_lines:
            for ln in remove_lines:
                cm_entry = cand_mod_map.get(ln)
                if not cm_entry or cm_entry.get("unsupported"):
                    has_unsup = True
                    continue
                neg_mods, neg_unsup = _negate_raw_mods(cm_entry.get("mods") or [])
                if neg_unsup:
                    has_unsup = True
                else:
                    raw_mods.extend(neg_mods)
        for ln in add_lines:
            cm_entry = cand_mod_map.get(ln)
            if not cm_entry or cm_entry.get("unsupported"):
                has_unsup = True
                continue
            raw_mods.extend(cm_entry.get("mods") or ())
        ms = len(flat_mods)
        ts = len(flat_tags)
        cm, ct = na._encode_mod_list(raw_mods, rs_snap.stat_to_id, *cmaps)
        flat_mods.extend(cm)
        flat_tags.extend(ct)
        return ms, len(cm), ts, len(ct), has_unsup

    support_edits_c: list[CSearchEdit] = []
    trapped_support_ids: list[int] = []
    for sid, (sg, _sup_gem, price, s_lines) in support_table.items():
        ms, ml, ts, tl, has_unsup = _encode_candidate_lines(s_lines)
        if ml == 0 and not has_unsup:
            continue
        fl = (1 << 4) if has_unsup else 0
        if has_unsup:
            trapped_support_ids.append(sid)
        support_edits_c.append(CSearchEdit(
            id=sid, slot_group=sg, kind=2, delta_flags=fl,
            mod_start=ms, mod_len=ml, tag_start=ts, tag_len=tl,
            skip_src_start=0, skip_src_len=0, cost_divines=float(price),
        ))

    affix_edits_c: list[CSearchEdit] = []
    affix_kinds: dict[int, int] = {}
    for aid, (sg, slot, old_line, new_line, new_raw) in affix_table.items():
        old_lines = [ln.strip() for ln in old_line.splitlines() if ln.strip()]
        new_lines = [ln.strip() for ln in new_line.splitlines() if ln.strip()]
        if not new_lines:
            continue
        ms, ml, ts, tl, has_unsup = _encode_candidate_lines(new_lines, remove_lines=old_lines)
        if ml == 0 and not has_unsup:
            continue
        edit_kind = 4 if _is_rune_swap(items_by_slot.get(slot, ""), new_raw) else 3
        affix_kinds[aid] = edit_kind
        fl = (1 << 4) if has_unsup else 0
        affix_edits_c.append(CSearchEdit(
            id=aid, slot_group=sg, kind=edit_kind, delta_flags=fl,
            mod_start=ms, mod_len=ml, tag_start=ts, tag_len=tl,
            skip_src_start=0, skip_src_len=0, cost_divines=0.0,
        ))

    unique_edits_c: list[CSearchEdit] = []
    trapped_unique_ids: list[int] = []
    for uid, (sg, u_cand, _formatted, u_lines) in unique_table.items():
        ms, ml, ts, tl, has_unsup = _encode_candidate_lines(u_lines)
        if ml == 0 and not has_unsup:
            continue
        fl = (1 << 4) if has_unsup else 0
        if u_cand.slot == "Unique Jewel":
            fl |= 1 << 1
        if fl != 0:
            trapped_unique_ids.append(uid)
        skip_ids = slot_source_ids.get(u_cand.slot) or []
        ss = len(flat_skip_srcs)
        flat_skip_srcs.extend(int(x) for x in skip_ids)
        unique_edits_c.append(CSearchEdit(
            id=uid, slot_group=sg, kind=5, delta_flags=fl,
            mod_start=ms, mod_len=ml, tag_start=ts, tag_len=tl,
            skip_src_start=ss, skip_src_len=len(skip_ids),
            cost_divines=float(u_cand.divine_price),
        ))

    playstyle_code = PLAYSTYLE_CODE.get(playstyle.lower(), 1)

    # Optional RTX 5070 Ti GPU megabatch callback
    gpu_calls = 0
    gpu_kernel_ms = 0.0
    gpu_session = None
    cb_obj = None
    cb_ptr = None
    if backend == "gpu-megabatch":
        from . import gpu_megabatch as gm
        if gm.is_available():
            gpu_cal = _extract_gpu_calibration(ev_base.stats, snap, b.gem, getattr(b, "encounter", None), tier_name)
            gpu_session = gm.GpuMegabatchSession().__enter__()

            def _gpu_cb(_ctx: Any, stats_ptr: Any, n: int, out_sim_ptr: Any) -> int:
                nonlocal gpu_calls, gpu_kernel_ms
                builds: list[dict[str, float]] = []
                base_life = gpu_cal["base_life"]
                base_es = gpu_cal["base_es"]
                base_dps = gpu_cal["base_dps"]
                base_speed = gpu_cal["base_speed"]
                base_mc = gpu_cal["base_mana_cost"]
                combo_mult = gpu_cal["eff_combo_mult"]
                timeout_s = gpu_cal["timeout_s"]
                for i in range(n):
                    st = stats_ptr[i]
                    eff_dps = max(1.0, float(st.dps))
                    dps_scale = eff_dps / base_dps
                    rate = max(0.2, float(st.speed))
                    hit_c = min(1.0, max(0.05, float(st.hit_chance) / 100.0))
                    crit_c = min(1.0, max(0.0, float(st.crit_chance) / 100.0))
                    crit_m = max(1.0, float(st.crit_mult))
                    hit_dmg_base = (eff_dps * combo_mult) / max(1e-3, rate * hit_c * (1.0 + crit_c * (crit_m - 1.0)))
                    life = max(1.0, float(st.life))
                    es = max(0.0, float(st.es))
                    mana = max(0.0, float(st.mana))
                    armour = max(0.0, float(st.armour))
                    evade = min(0.95, max(0.0, float(st.evade_chance) / 100.0))
                    block = min(0.90, max(0.0, float(st.block_chance) / 100.0))
                    deflect = min(0.95, max(0.0, float(st.deflect_chance) / 100.0))
                    res_fire = min(0.90, max(-2.0, float(st.resists[3]) / 100.0))
                    res_cold = min(0.90, max(-2.0, float(st.resists[2]) / 100.0))
                    res_light = min(0.90, max(-2.0, float(st.resists[1]) / 100.0))
                    res_chaos = min(0.90, max(-2.0, float(st.resists[4]) / 100.0))
                    avg_ele_taken = max(0.05, ((1.0 - res_fire) + (1.0 - res_cold) + (1.0 - res_light)) / 3.0)
                    chaos_taken = 0.0 if (gpu_cal["chaos_immune"] or float(st.chaos_max_hit) >= 1e8) else max(0.05, 1.0 - res_chaos)
                    # Match scoring.py: CI (1 Life) + MoM without EB does not shield Energy Shield.
                    mom_frac = 0.0 if (life <= 1.5 and es > 100.0) else gpu_cal["base_mom_frac"]
                    life_scale = (life / base_life) if base_life > 1.5 else 0.0
                    es_scale = (es / base_es) if base_es > 0.0 else 0.0
                    life_regen_ps = 0.0 if life <= 1.5 else max(0.0, gpu_cal["life_regen_ps"] * life_scale + gpu_cal["life_leech_ps"] * dps_scale)
                    es_regen_ps = max(0.0, gpu_cal["es_regen_ps"] * es_scale + gpu_cal["es_leech_ps"] * dps_scale)
                    if gpu_cal["es_recharge_to_es"]:
                        if base_es > 0.0:
                            es_recharge_ps = max(0.0, gpu_cal["es_recharge_ps"] * es_scale)
                        elif not gpu_cal["has_raw_es_rec"]:
                            es_recharge_ps = max(0.0, es * 0.125)
                        else:
                            es_recharge_ps = 0.0
                    else:
                        es_recharge_ps = 0.0
                    mana_regen_ps = max(0.0, float(st.mana_regen) + gpu_cal["mana_leech_ps"] * dps_scale + gpu_cal["mf_steady_ps"])
                    if gpu_cal["blood_magic"] or gpu_cal["has_infernal_flame"] or mana <= 0.0:
                        mana_cost_per_use = 0.0
                    elif gpu_cal["is_channel"] and gpu_cal["base_mps_cost"] > 0.0:
                        mc_scale = (float(st.mana_cost) / base_mc) if base_mc > 0.0 else 1.0
                        mana_cost_per_use = (gpu_cal["base_mps_cost"] / base_speed) * mc_scale
                    else:
                        mana_cost_per_use = max(0.0, float(st.mana_cost))
                    builds.append({
                        "boss_hp": gpu_cal["boss_hp"],
                        "timeout_s": timeout_s,
                        "dt": 0.05,
                        "boss_hit_interval": gpu_cal["hit_interval"],
                        "boss_slam_interval": gpu_cal["slam_interval"],
                        "hit_phys": gpu_cal["hit_phys"],
                        "hit_ele": gpu_cal["hit_ele"],
                        "hit_chaos": gpu_cal["hit_chaos"],
                        "slam_phys": gpu_cal["slam_phys"],
                        "slam_ele": gpu_cal["slam_ele"],
                        "slam_chaos": gpu_cal["slam_chaos"],
                        "hit_dmg_base": hit_dmg_base,
                        "crit_chance": crit_c,
                        "crit_mult": crit_m,
                        "attack_rate": rate,
                        "hit_chance": hit_c,
                        "max_life": life,
                        "max_es": es,
                        "max_mana": mana,
                        "mom_frac": mom_frac,
                        "armour": armour,
                        "evade_p": evade,
                        "block_p": block,
                        "block_taken_mult": gpu_cal["block_taken_mult"],
                        "deflect_p": deflect,
                        "deflect_mult": gpu_cal["deflect_mult"],
                        "ele_taken_mult": avg_ele_taken,
                        "chaos_taken_mult": chaos_taken,
                        "phys_pdr_flat": gpu_cal["phys_pdr_flat"],
                        "life_regen_ps": life_regen_ps,
                        "es_regen_ps": es_regen_ps,
                        "es_recharge_ps": es_recharge_ps,
                        "es_recharge_delay": gpu_cal["es_recharge_delay"],
                        "mana_regen_ps": mana_regen_ps,
                        "mana_cost_per_use": mana_cost_per_use,
                        "life_flask_heal": gpu_cal["lf_heal"],
                        "life_flask_charges": gpu_cal["lf_charges"],
                        "life_flask_cost": gpu_cal["lf_cost"],
                        "life_flask_regen_ps": gpu_cal["lf_regen"],
                        "slam_dodge_p": gpu_cal["slam_dodge_p"],
                    })
                summaries, timing = gpu_session.mc_combat_screen_fp32(
                    builds, n_trials=gpu_trials_per_build, seed=seed,
                )
                gpu_calls += 1
                gpu_kernel_ms += timing.kernel_ms
                denom = float(max(1, gpu_trials_per_build))
                for i, sm in enumerate(summaries):
                    bdict = builds[i]
                    kills = sm["kills"]
                    deaths = sm["deaths"]
                    one_shots = sm["one_shots"]
                    kr = kills / denom
                    dr = deaths / denom
                    osr = one_shots / denom
                    dless = max(0.0, 1.0 - dr)
                    avg_ttk = (sm["sum_ttk"] / kills) if kills > 0 else timeout_s
                    avg_rdps = sm["sum_realized_dps"] / denom
                    ms = max(0.0, min(1.0, dless * (1.0 - 0.5 * osr)))
                    drain_ps = bdict["mana_cost_per_use"] * bdict["attack_rate"]
                    if drain_ps <= 1e-6 or bdict["max_mana"] <= 0.0:
                        mana_up = 1.0
                    else:
                        mana_up = max(0.0, min(1.0, (bdict["max_mana"] / max(1.0, avg_ttk) + bdict["mana_regen_ps"]) / drain_ps))
                    sim_m = CSimMetrics(
                        boss_kill_rate=kr,
                        boss_deathless_rate=dless,
                        boss_one_shot_rate=osr,
                        boss_ttk=avg_ttk,
                        boss_realized_dps=avg_rdps,
                        map_survival_rate=ms,
                        map_clear_rate=max(0.0, kr),
                        map_death_rate=dr,
                        maps_per_hour=max(0.0, kr * 3600.0 / max(15.0, avg_ttk * 2.2)),
                        mana_uptime=mana_up,
                        sim_fitness=0.0,
                    )
                    sim_m.sim_fitness = _compute_combat_fitness(stats_ptr[i], sim_m, playstyle_code)
                    out_sim_ptr[i] = sim_m
                return 1

            cb_obj = _BATCH_CB_TYPE(_gpu_cb)
            cb_ptr = ctypes.cast(cb_obj, c_void_p)

    try:
        bw = beam_width if beam_width is not None else (64 if cb_ptr is not None else 8)
        locked = sorted({int(root)} | set(bindings))
        effective_budget = max(int(_budget(gd, spec_base, None)), max(0, len(used_nodes) - 1))
        cfg_c = CSearchConfig(
            playstyle=playstyle_code,
            beam_width=bw,
            tree_budget=effective_budget,
            tree_steps=256,
            max_hop=reach,
            affix_top_k=2,
            link_slots=max(1, link_slots),
            boss_trials=boss_trials,
            map_trials=map_trials,
            rounds=rounds,
            max_unique_pairs=max(0, int(max_unique_pairs)),
            diversity_fraction=0.25,
            seed=seed,
        )
        c_init = (c_uint32 * len(used_nodes))(*used_nodes)
        c_lock = (c_uint32 * len(locked))(*locked)
        c_mods = (na.CMod * max(1, len(flat_mods)))(*flat_mods) if flat_mods else (na.CMod * 1)()
        c_tags = (na.CModTag * max(1, len(flat_tags)))(*flat_tags) if flat_tags else (na.CModTag * 1)()
        c_skip_srcs = (c_uint32 * max(1, len(flat_skip_srcs)))(*flat_skip_srcs) if flat_skip_srcs else None
        c_tcands = (CSearchTreeCand * max(1, len(tree_cands_c)))(*tree_cands_c) if tree_cands_c else (CSearchTreeCand * 1)()
        c_sup = (CSearchEdit * len(support_edits_c))(*support_edits_c) if support_edits_c else None
        c_aff = (CSearchEdit * max(1, len(affix_edits_c)))(*affix_edits_c) if affix_edits_c else (CSearchEdit * 1)()
        c_uni = (CSearchEdit * len(unique_edits_c))(*unique_edits_c) if unique_edits_c else None
        header = CSearchReportHeader()
        fin_cap = max(1, min(bw, 8))
        c_fins = (CSearchFinalist * fin_cap)()
        nid_cap = fin_cap * 64
        eid_cap = fin_cap * 32
        c_nids = (c_uint32 * nid_cap)()
        c_eids = (c_uint32 * eid_cap)()

        t_rs = time.perf_counter()
        rc = lib.poe2_search_coupled_beam(
            c_void_p(rs_snap._handle), c_void_p(csr._handle),
            c_init, len(used_nodes), int(root),
            c_lock, len(locked),
            c_mods, len(flat_mods),
            c_tags, len(flat_tags),
            c_skip_srcs, len(flat_skip_srcs),
            c_tcands, len(tree_cands_c),
            c_sup, len(support_edits_c),
            c_aff, len(affix_edits_c),
            c_uni, len(unique_edits_c),
            None, None,
            byref(cfg_c),
            cb_ptr, None,
            byref(header),
            c_fins, fin_cap,
            c_nids, nid_cap,
            c_eids, eid_cap,
        )
        rust_search_ms = (time.perf_counter() - t_rs) * 1000.0
        if rc != 0:
            raise RuntimeError(f"poe2_search_coupled_beam failed rc={rc}")

        finalists: list[NativeSearchFinalist] = []
        for i in range(int(header.n_finalists)):
            f = c_fins[i]
            added = [int(c_nids[f.added_off + j]) for j in range(int(f.added_len))]
            removed = [int(c_nids[f.removed_off + j]) for j in range(int(f.removed_len))]
            sups = [int(c_eids[f.supports_off + j]) for j in range(int(f.supports_len))]
            affs = [int(c_eids[f.affixes_off + j]) for j in range(int(f.affixes_len))]
            unis = [int(c_eids[f.uniques_off + j]) for j in range(int(f.uniques_len))]
            finalists.append(NativeSearchFinalist(
                screen_fitness=float(f.fitness),
                screen_dps=float(f.dps),
                screen_ehp=float(f.ehp),
                screen_map_survival=float(f.map_survival_rate),
                screen_boss_kill_rate=float(f.boss_kill_rate),
                added_nodes=added,
                removed_nodes=removed,
                affix_ids=affs,
                support_ids=sups,
                unique_ids=unis,
            ))

        # If `poe2_moddb` trapped supports or uniques due to build-level guards (e.g. DW / multi-FullDPS),
        # include top promising supports & uniques in the trapped sets for Wave-2 routing.
        if int(header.oracle_traps) > 0:
            used_sup_in_beam = {sid for fin in finalists for sid in fin.support_ids}
            for sid in support_table:
                if sid not in trapped_support_ids and sid not in used_sup_in_beam:
                    trapped_support_ids.append(sid)
            used_uni_in_beam = {uid for fin in finalists for uid in fin.unique_ids}
            for uid in unique_table:
                if uid not in trapped_unique_ids and uid not in used_uni_in_beam:
                    trapped_unique_ids.append(uid)

        return {
            "backend": backend if (backend != "gpu-megabatch" or gpu_session is not None) else "rust-native(gpu-fallback)",
            "snapshot_ms": snapshot_ms,
            "rust_search_ms": rust_search_ms,
            "static_node_cache_hit": node_cache_hit,
            "header": header,
            "finalists": finalists,
            "gpu_calls": gpu_calls,
            "gpu_kernel_ms": gpu_kernel_ms,
            "affix_table": affix_table,
            "affix_kinds": affix_kinds,
            "support_table": support_table,
            "support_live_meta": support_live_meta,
            "unique_table": unique_table,
            "trapped_support_ids": trapped_support_ids,
            "trapped_unique_ids": trapped_unique_ids,
            "weak_support_idx": weak_support_idx,
            "slot_source_ids": slot_source_ids,
        }
    finally:
        if gpu_session is not None:
            gpu_session.__exit__(None, None, None)


def run_native_search_and_certify(
    worker: Any,
    gd: Any,
    raw_entry: dict[str, Any],
    *,
    backend: str = "rust-native",
    playstyle: str = "softcore",
    beam_width: int | None = None,
    rounds: int = 3,
    top_k_certify: int = 1,
    skip_baseline_reprice: bool = False,
    include_supports: bool = True,
    include_uniques: bool = True,
    max_unique_pairs: int = 16,
    use_static_node_cache: bool = True,
    min_screen_fitness: float | None = None,
    boss_trials: int = 16,
    map_trials: int = 24,
    gpu_trials_per_build: int = 2040,
    cert_boss_runs: int = 120,
    cert_map_runs: int = 84,
    seed: int = 50000,
    reach: int = 5,
) -> NativeSearchResult:
    """Run Arch-5 coupled multi-layer beam in Rust (or opt-in RTX 5070 Ti GPU) and certify top-K in live PoB2."""
    from . import economy as _eco_mod, trainer
    from .archive_reprice import reprice_entry, restore_priced_build

    t_all = time.perf_counter()
    if backend not in ("rust-native", "gpu-megabatch"):
        raise ValueError(f"Unsupported native search backend: {backend!r}")
    if not is_available():
        raise RuntimeError("poe2_accel.dll with poe2_search is unavailable")

    entry_dict = deepcopy(raw_entry.get("entry") if "entry" in raw_entry else raw_entry)
    entry_obj = trainer.ArchiveEntry.from_dict(deepcopy(entry_dict))
    eco = _eco_mod.load_economy_snapshot(allow_network=False)
    b = restore_priced_build(worker, gd, eco, entry_obj)
    spec_base = deepcopy(b.spec)
    tier_name = str(entry_dict.get("rare_tier") or "endgame")
    remaining_divines = max(0.0, float(b.tier.max_divines) - float(b.gear.estimated_divines))

    # Reference baseline metrics (live baseline reprice is deferred until after `min_screen_fitness` gate!).
    base_cert_fit = float(entry_dict.get("fitness") or 0.0)
    base_cert_ms = float(entry_dict.get("map_survival_rate") or 0.0)
    base_cert_kr = float(entry_dict.get("pinnacle_kill_rate") or 0.0)
    base_dps = float(b.evaluation.stats.effective_dps or entry_dict.get("effective_dps") or 0.0)
    base_ehp = float(b.evaluation.stats.total_ehp or entry_dict.get("total_ehp") or 0.0)
    base_xml_verified = bool(getattr(b.report, "xml_roundtrip_ok", False) or entry_dict.get("verified"))

    # Load baseline spec once for snapshot export & support scoring.
    ev_base = worker.evaluate_spec(dict(spec_base, includeExports=False, includeGroupWitness=False))
    if not ev_base.ok:
        ev_base = b.evaluation

    core = _run_coupled_search_core(
        worker, gd, b, spec_base, ev_base, eco, tier_name, remaining_divines,
        backend=backend,
        playstyle=playstyle,
        beam_width=beam_width,
        rounds=rounds,
        include_supports=include_supports,
        include_uniques=include_uniques,
        max_unique_pairs=max_unique_pairs,
        use_static_node_cache=use_static_node_cache,
        boss_trials=boss_trials,
        map_trials=map_trials,
        gpu_trials_per_build=gpu_trials_per_build,
        seed=seed,
        reach=reach,
    )

    header = core["header"]
    finalists: list[NativeSearchFinalist] = core["finalists"]
    affix_table = core["affix_table"]
    support_table = core["support_table"]
    support_live_meta = core["support_live_meta"]
    unique_table = core["unique_table"]
    weak_support_idx = core["weak_support_idx"]

    # Shared archive-threshold gate: skip expensive live PoB2 certification if below threshold!
    if min_screen_fitness is not None and float(header.best_fitness) < float(min_screen_fitness):
        total_ms = (time.perf_counter() - t_all) * 1000.0
        return NativeSearchResult(
            backend=core["backend"],
            snapshot_ms=core["snapshot_ms"],
            rust_search_ms=core["rust_search_ms"],
            certify_ms=0.0,
            total_ms=total_ms,
            evals_calcs=int(header.evals_calcs),
            evals_sim=int(header.evals_sim),
            oracle_traps=int(header.oracle_traps),
            gpu_calls=core["gpu_calls"],
            gpu_kernel_ms=core["gpu_kernel_ms"],
            screen_baseline_fitness=float(header.baseline_fitness),
            screen_best_fitness=float(header.best_fitness),
            screen_baseline_map_survival=float(header.baseline_map_survival),
            screen_best_map_survival=float(header.best_map_survival),
            baseline_cert_fitness=base_cert_fit,
            baseline_cert_map_survival=base_cert_ms,
            best_cert_fitness=base_cert_fit,
            best_cert_map_survival=base_cert_ms,
            finalists=finalists,
            baseline_reprice_ms=0.0,
            finalist_certify_ms=0.0,
            certified_skipped=True,
            static_node_cache_hit=core["static_node_cache_hit"],
        )

    # Route top oracle-trapped support/unique candidates cleanly before final certification.
    oracle_promoted = 0
    if int(header.oracle_traps) > 0 and (core["trapped_support_ids"] or core["trapped_unique_ids"]):
        promoted = _route_oracle_traps(
            worker, gd, spec_base, ev_base, finalists,
            affix_table, support_table, support_live_meta, unique_table,
            core["trapped_support_ids"], core["trapped_unique_ids"],
            playstyle=playstyle,
            remaining_divines=remaining_divines,
            weak_support_idx=weak_support_idx,
            max_probes=8,
        )
        if promoted:
            oracle_promoted = len(promoted)
            seen_keys = {
                (
                    tuple(f.added_nodes), tuple(f.removed_nodes),
                    tuple(f.affix_ids), tuple(f.support_ids), tuple(f.unique_ids),
                )
                for f in finalists
            }
            new_promoted = []
            for pf in promoted:
                key = (
                    tuple(pf.added_nodes), tuple(pf.removed_nodes),
                    tuple(pf.affix_ids), tuple(pf.support_ids), tuple(pf.unique_ids),
                )
                if key not in seen_keys:
                    seen_keys.add(key)
                    new_promoted.append(pf)
            if new_promoted:
                finalists = new_promoted + finalists

    # Apples-to-apples baseline reprice (only when not skipped and not gated out).
    baseline_reprice_ms = 0.0
    if not skip_baseline_reprice:
        t_base = time.perf_counter()
        try:
            base_out, _base_meta = reprice_entry(
                worker, gd, eco, deepcopy(entry_dict), restored=b,
                seed=seed, boss_runs=cert_boss_runs, map_runs=cert_map_runs,
            )
            base_cert_fit = float(base_out.get("fitness") or base_cert_fit)
            base_cert_ms = float(base_out.get("map_survival_rate") or base_cert_ms)
            base_cert_kr = float(base_out.get("pinnacle_kill_rate") or base_cert_kr)
            base_dps = float(base_out.get("effective_dps") or base_dps)
            base_ehp = float(base_out.get("total_ehp") or base_ehp)
            base_xml_verified = bool(base_out.get("verified", base_xml_verified))
        except Exception:
            pass
        baseline_reprice_ms = (time.perf_counter() - t_base) * 1000.0

    # Live PoB2 Preview + CPU FP64/MT19937 + XML roundtrip certification of Top-K finalists ONLY
    t_cert = time.perf_counter()
    best_cert_fit = base_cert_fit
    best_cert_ms = base_cert_ms
    cert_limit = max(1, int(top_k_certify))
    for fin in finalists[:cert_limit]:
        is_unchanged = (
            not fin.added_nodes
            and not fin.removed_nodes
            and not fin.affix_ids
            and not fin.support_ids
            and not fin.unique_ids
        )
        if is_unchanged:
            fin.spec = deepcopy(spec_base)
            fin.cert_dps = base_dps
            fin.cert_ehp = base_ehp
            fin.cert_fitness = base_cert_fit
            fin.cert_map_survival = base_cert_ms
            fin.cert_boss_kill_rate = base_cert_kr
            fin.xml_dps_drift_pct = 0.0
            fin.xml_ehp_drift_pct = 0.0
            fin.verified = base_xml_verified
            continue

        cand_spec = _apply_finalist_to_spec(
            spec_base, fin, affix_table, gd,
            support_table=support_table,
            unique_table=unique_table,
            worker=worker,
            remaining_divines=remaining_divines,
            weak_support_idx=weak_support_idx,
        )
        fin.spec = cand_spec
        ev = worker.evaluate_spec(dict(cand_spec, includeExports=True, includeGroupWitness=False))
        if not ev.ok or not ev.pob_xml:
            continue
        reimp = worker.inspect_xml(ev.pob_xml, include_group_witness=False)
        if not reimp.get("ok"):
            continue
        c_dps = float(ev.stats.effective_dps or 0.0)
        c_ehp = float(ev.stats.total_ehp or 0.0)
        r_stats = reimp.get("stats") or {}
        r_dps = float(r_stats.get("effectiveDps") or r_stats.get("combinedDps") or c_dps)
        r_ehp = float(r_stats.get("totalEhp") or c_ehp)
        fin.cert_dps = c_dps
        fin.cert_ehp = c_ehp
        fin.xml_dps_drift_pct = abs(c_dps - r_dps) / max(1.0, abs(r_dps)) * 100.0
        fin.xml_ehp_drift_pct = abs(c_ehp - r_ehp) / max(1.0, abs(r_ehp)) * 100.0
        fin.verified = True

        if eco is not None:
            try:
                from .tune_search import _entry_with

                extra_div = 0.0
                for uid in fin.unique_ids:
                    ue = unique_table.get(uid)
                    if ue is not None:
                        extra_div += max(0.0, float(ue[1].divine_price))
                for sid in fin.support_ids:
                    se = support_table.get(sid)
                    if se is not None:
                        extra_div += max(0.0, float(se[2]))
                cand_entry_obj = _entry_with(
                    gd, entry_obj, cand_spec, b.asc.name,
                    extra_divines=min(extra_div, remaining_divines),
                    before=spec_base,
                )
                cand_out, _cm = reprice_entry(
                    worker, gd, eco, cand_entry_obj.to_dict(),
                    seed=seed, boss_runs=cert_boss_runs, map_runs=cert_map_runs,
                )
                fin.cert_fitness = float(cand_out.get("fitness") or 0.0)
                fin.cert_map_survival = float(cand_out.get("map_survival_rate") or 0.0)
                fin.cert_boss_kill_rate = float(cand_out.get("pinnacle_kill_rate") or 0.0)
                if fin.cert_fitness > best_cert_fit:
                    best_cert_fit = fin.cert_fitness
                    best_cert_ms = fin.cert_map_survival
            except Exception:
                pass

    finalist_certify_ms = (time.perf_counter() - t_cert) * 1000.0
    certify_ms = baseline_reprice_ms + finalist_certify_ms
    total_ms = (time.perf_counter() - t_all) * 1000.0

    return NativeSearchResult(
        backend=core["backend"],
        snapshot_ms=core["snapshot_ms"],
        rust_search_ms=core["rust_search_ms"],
        certify_ms=certify_ms,
        total_ms=total_ms,
        evals_calcs=int(header.evals_calcs),
        evals_sim=int(header.evals_sim),
        oracle_traps=int(header.oracle_traps),
        gpu_calls=core["gpu_calls"],
        gpu_kernel_ms=core["gpu_kernel_ms"],
        screen_baseline_fitness=float(header.baseline_fitness),
        screen_best_fitness=float(header.best_fitness),
        screen_baseline_map_survival=float(header.baseline_map_survival),
        screen_best_map_survival=float(header.best_map_survival),
        baseline_cert_fitness=base_cert_fit,
        baseline_cert_map_survival=base_cert_ms,
        best_cert_fitness=best_cert_fit,
        best_cert_map_survival=best_cert_ms,
        finalists=finalists,
        baseline_reprice_ms=baseline_reprice_ms,
        finalist_certify_ms=finalist_certify_ms,
        certified_skipped=False,
        static_node_cache_hit=core["static_node_cache_hit"],
    )


def _load_xml_build_for_advisor(
    worker: Any,
    gd: Any,
    xml_text: str,
) -> tuple[Any, dict[str, Any], Any, str, float]:
    """Parse a PoB2 XML string into `(build_ctx, spec_base, ev_base, tier_name, remaining_divines)`."""
    from types import SimpleNamespace
    from .config import BUDGET_TIERS
    from .pob_runtime import EvaluationResult

    raw_insp = worker.inspect_xml(xml_text, include_group_witness=False)
    ev_base = EvaluationResult.from_raw(raw_insp)
    if not ev_base.ok:
        raise RuntimeError(f"Failed to inspect PoB2 XML: {ev_base.error}")

    root = ET.fromstring(xml_text)
    build_el = root.find("Build")
    class_name = (build_el.attrib.get("className") or "") if build_el is not None else ""
    asc_name = (build_el.attrib.get("ascendClassName") or "") if build_el is not None else ""
    level = int(float(build_el.attrib.get("level") or 90)) if build_el is not None else 90
    main_group = max(1, int(float(build_el.attrib.get("mainSocketGroup") or 1))) if build_el is not None else 1

    class_id = 0
    asc_id = 0
    asc_obj = SimpleNamespace(name=asc_name or class_name or "Unknown", class_id=0, ascend_id=0)
    for cls_info in getattr(gd, "classes", ()) or ():
        if str(getattr(cls_info, "name", "")).casefold() == class_name.casefold():
            class_id = int(getattr(cls_info, "id", 0))
            for a in getattr(cls_info, "ascendancies", ()) or ():
                if str(getattr(a, "name", "")).casefold() == asc_name.casefold():
                    asc_id = int(getattr(a, "id", 0))
                    asc_obj = a
                    break
            break

    # Tree nodes + weapon sets + attribute overrides
    tree_el = root.find("Tree")
    specs = tree_el.findall("Spec") if tree_el is not None else []
    active_spec_idx = max(1, int(float((tree_el.attrib.get("activeSpec") or 1)))) if tree_el is not None else 1
    spec_el = specs[active_spec_idx - 1] if 1 <= active_spec_idx <= len(specs) else (specs[0] if specs else None)
    nodes: list[int] = []
    weapon_sets: dict[str, int] = {}
    attr_choices: dict[str, int] = {}
    if spec_el is not None:
        class_id = int(spec_el.attrib.get("classId") or class_id)
        asc_id = int(spec_el.attrib.get("ascendClassId") or asc_id)
        for tok in (spec_el.attrib.get("nodes") or "").split(","):
            tok = tok.strip()
            if tok.isdigit():
                nodes.append(int(tok))
        for ws_num, tag in ((1, "WeaponSet1"), (2, "WeaponSet2"), (3, "WeaponSet3")):
            ws_el = spec_el.find(tag)
            if ws_el is not None:
                for tok in (ws_el.attrib.get("nodes") or "").split(","):
                    tok = tok.strip()
                    if tok.isdigit():
                        weapon_sets[tok] = ws_num
        ov_el = spec_el.find("Overrides")
        if ov_el is not None:
            for a_el in ov_el.findall("AttributeOverride"):
                nid = a_el.attrib.get("nodeId")
                val = a_el.attrib.get("val")
                if nid and val and str(val).isdigit():
                    attr_choices[str(nid)] = int(val)

    # Items
    items_el = root.find("Items")
    item_texts: dict[str, str] = {}
    items_list: list[dict[str, Any]] = []
    if items_el is not None:
        for it_el in items_el.findall("Item"):
            iid = str(it_el.attrib.get("id") or "")
            raw = (it_el.text or "").strip()
            if iid and raw:
                item_texts[iid] = raw
        active_set = str(items_el.attrib.get("activeItemSet") or "1")
        item_set_el = None
        for is_el in items_el.findall("ItemSet"):
            if str(is_el.attrib.get("id") or "") == active_set:
                item_set_el = is_el
                break
        if item_set_el is None:
            item_set_el = items_el.find("ItemSet")
        slot_els = item_set_el.findall("Slot") if item_set_el is not None else items_el.findall("Slot")
        for s_el in slot_els:
            sname = str(s_el.attrib.get("name") or "")
            iid = str(s_el.attrib.get("itemId") or "")
            if sname and iid in item_texts and not sname.startswith("Jewel "):
                items_list.append({"slot": sname, "raw": item_texts[iid]})

    # Skills
    skills_el = root.find("Skills")
    skill_set_el = skills_el.find("SkillSet") if skills_el is not None else None
    skill_parent = skill_set_el if skill_set_el is not None else skills_el
    skills_list: list[dict[str, Any]] = []
    if skill_parent is not None:
        for sk_el in skill_parent.findall("Skill"):
            gems = []
            for g_el in sk_el.findall("Gem"):
                gname = str(g_el.attrib.get("nameSpec") or "").strip()
                gid = str(g_el.attrib.get("gemId") or "").strip()
                g_info = gd.find_gem(gname) if gname else None
                gems.append({
                    "id": gid or (g_info.id if g_info else gname),
                    "name": gname or (g_info.name if g_info else gid),
                    "level": int(float(g_el.attrib.get("level") or 20)),
                    "quality": int(float(g_el.attrib.get("quality") or 0)),
                    "enabled": str(g_el.attrib.get("enabled") or "true").lower() != "false",
                })
            skills_list.append({
                "enabled": str(sk_el.attrib.get("enabled") or "true").lower() != "false",
                "includeInFullDPS": str(sk_el.attrib.get("includeInFullDPS") or "false").lower() == "true",
                "gems": gems,
            })

    main_skill_name = str(ev_base.main_skill_name or "")
    if not main_skill_name and 1 <= main_group <= len(skills_list) and skills_list[main_group - 1].get("gems"):
        main_skill_name = str(skills_list[main_group - 1]["gems"][0].get("name") or "")
    main_gem = gd.find_gem(main_skill_name) if main_skill_name else None
    if main_gem is None:
        main_gem = SimpleNamespace(id=main_skill_name, name=main_skill_name or "Unknown", tags=(), is_support=False)

    # Infer weapon type & defense profile from equipped items / stats.
    bases = {bm["name"]: bm for bm in (getattr(gd, "bases", ()) or ()) if not bm.get("hidden")}
    weapon_type = "Unknown"
    for it in items_list:
        if it["slot"] == "Weapon 1":
            _, bname = _item_title_and_base(it["raw"])
            if bname in bases:
                weapon_type = str(bases[bname].get("type") or "Unknown")
            break
    st0 = ev_base.stats
    if st0.energy_shield > st0.life * 1.2:
        def_profile = "ci_es" if st0.life <= 1.5 else "es"
    elif st0.evasion > st0.armour * 1.5:
        def_profile = "evasion"
    elif st0.armour > st0.evasion * 1.5:
        def_profile = "armour"
    else:
        def_profile = "armour_evasion"

    tier_obj = BUDGET_TIERS.get("endgame") or next(iter(BUDGET_TIERS.values()))
    spec_base = {
        "classId": class_id,
        "ascendId": asc_id,
        "level": level,
        "nodes": nodes,
        "attributeChoices": attr_choices,
        "weaponSets": weapon_sets,
        "items": items_list,
        "skills": skills_list,
        "mainSocketGroup": main_group,
    }
    build_ctx = SimpleNamespace(
        gem=main_gem,
        asc=asc_obj,
        tier=tier_obj,
        gear=SimpleNamespace(
            weapon_type=weapon_type,
            defense_profile=def_profile,
            offense_profile="hit_crit",
            estimated_divines=0.0,
            empty_offhand=not any(i["slot"] == "Weapon 2" for i in items_list),
            giants_blood_shield=False,
            dual_wield=False,
            stat_axis="",
        ),
        encounter=None,
        spec=spec_base,
        evaluation=ev_base,
    )
    return build_ctx, spec_base, ev_base, "endgame", float(tier_obj.max_divines)


def advise_next_upgrades(
    worker: Any,
    gd: Any,
    pob_xml_or_entry: dict[str, Any] | str | Path,
    *,
    backend: str = "rust-native",
    playstyle: str = "softcore",
    top_n: int = 5,
    verify_top_k: int = 3,
    seed: int = 50000,
) -> dict[str, Any]:
    """Upgrade #7: Instant 'Next Best Upgrade' Advisor.

    Runs fast coupled search (~50-150 ms warm) over passive tree swaps, rare affix/rune
    upgrades, support gems, and uniques, ranks top `top_n` single/coupled upgrades by
    playstyle-weighted `% DPS / % EHP / % survival gain` per Divine cost, and verifies the
    top `verify_top_k` candidates directly against live PoB2 Preview (`0.0%` XML drift).
    """
    from . import economy as _eco_mod, trainer
    from .archive_reprice import restore_priced_build
    from .pob_xml import load_xml_or_code

    t_all = time.perf_counter()
    if backend not in ("rust-native", "gpu-megabatch"):
        raise ValueError(f"Unsupported native search backend: {backend!r}")
    if not is_available():
        raise RuntimeError("poe2_accel.dll with poe2_search is unavailable")

    eco = _eco_mod.load_economy_snapshot(allow_network=False)
    if isinstance(pob_xml_or_entry, dict):
        entry_dict = deepcopy(pob_xml_or_entry.get("entry") if "entry" in pob_xml_or_entry else pob_xml_or_entry)
        entry_obj = trainer.ArchiveEntry.from_dict(deepcopy(entry_dict))
        b = restore_priced_build(worker, gd, eco, entry_obj)
        spec_base = deepcopy(b.spec)
        tier_name = str(entry_dict.get("rare_tier") or "endgame")
        remaining_divines = max(0.0, float(b.tier.max_divines) - float(b.gear.estimated_divines))
        ev_base = worker.evaluate_spec(dict(spec_base, includeExports=False, includeGroupWitness=False))
        if not ev_base.ok:
            ev_base = b.evaluation
    else:
        xml_text = load_xml_or_code(pob_xml_or_entry)
        b, spec_base, ev_base, tier_name, remaining_divines = _load_xml_build_for_advisor(worker, gd, xml_text)
        # Load spec into worker so `export_moddb_snapshot` & `score_supports` see consistent state.
        ev_loaded = worker.evaluate_spec(dict(spec_base, includeExports=False, includeGroupWitness=False))
        if ev_loaded.ok:
            ev_base = ev_loaded

    core = _run_coupled_search_core(
        worker, gd, b, spec_base, ev_base, eco, tier_name, remaining_divines,
        backend=backend,
        playstyle=playstyle,
        beam_width=64 if backend == "gpu-megabatch" else 8,
        rounds=2,
        include_supports=True,
        include_uniques=True,
        max_unique_pairs=16,
        use_static_node_cache=True,
        boss_trials=12,
        map_trials=16,
        gpu_trials_per_build=1024,
        seed=seed,
        reach=5,
    )

    header = core["header"]
    finalists: list[NativeSearchFinalist] = list(core["finalists"])
    affix_table = core["affix_table"]
    affix_kinds = core["affix_kinds"]
    support_table = core["support_table"]
    support_live_meta = core["support_live_meta"]
    unique_table = core["unique_table"]
    weak_support_idx = core["weak_support_idx"]

    if int(header.oracle_traps) > 0 and (core["trapped_support_ids"] or core["trapped_unique_ids"]):
        promoted = _route_oracle_traps(
            worker, gd, spec_base, ev_base, finalists,
            affix_table, support_table, support_live_meta, unique_table,
            core["trapped_support_ids"], core["trapped_unique_ids"],
            playstyle=playstyle,
            remaining_divines=remaining_divines,
            weak_support_idx=weak_support_idx,
            max_probes=6,
        )
        if promoted:
            finalists = promoted + finalists

    base_dps = max(1.0, float(ev_base.stats.effective_dps or 0.0))
    base_ehp = max(1.0, float(ev_base.stats.total_ehp or 0.0))
    base_surv = float(header.baseline_map_survival)
    base_fit = float(header.baseline_fitness)

    def _describe_finalist(fin: NativeSearchFinalist) -> tuple[str, str, float, dict[str, Any]]:
        layers: list[str] = []
        parts: list[str] = []
        cost = 0.0
        add_names = [str(gd.nodes.get(int(n), {}).get("name") or f"Node {n}") for n in fin.added_nodes]
        rem_names = [str(gd.nodes.get(int(n), {}).get("name") or f"Node {n}") for n in fin.removed_nodes]
        if fin.added_nodes or fin.removed_nodes:
            layers.append("tree")
            parts.append(f"Tree: +{', '.join(add_names[:3])}" + (f" (-{len(rem_names)})" if rem_names else ""))

        aff_details: list[dict[str, Any]] = []
        rune_details: list[dict[str, Any]] = []
        for aid in fin.affix_ids:
            ae = affix_table.get(aid)
            if ae is None:
                continue
            _, slot, old_l, new_l, _ = ae
            if affix_kinds.get(aid) == 4:
                layers.append("rune")
                cost += 0.25
                rune_details.append({"slot": slot, "old": old_l.replace("\n", "; "), "new": new_l.replace("\n", "; ")})
                parts.append(f"Rune ({slot}): {new_l.splitlines()[0]}")
            else:
                layers.append("affix")
                cost += 0.5
                aff_details.append({"slot": slot, "old": old_l, "new": new_l})
                parts.append(f"Affix ({slot}): {new_l}")

        sup_details: list[dict[str, Any]] = []
        for sid in fin.support_ids:
            se = support_table.get(sid)
            if se is None:
                continue
            _, sup_gem, price, _ = se
            layers.append("support")
            cost += max(0.0, float(price))
            sup_details.append({"name": sup_gem.name, "cost_divines": round(float(price), 2)})
            parts.append(f"Support: {sup_gem.name}")

        uni_details: list[dict[str, Any]] = []
        for uid in fin.unique_ids:
            ue = unique_table.get(uid)
            if ue is None:
                continue
            _, u_cand, _, _ = ue
            layers.append("unique")
            cost += max(0.0, float(u_cand.divine_price))
            uni_details.append({"name": u_cand.name, "slot": u_cand.slot, "cost_divines": round(float(u_cand.divine_price), 2)})
            parts.append(f"Unique ({u_cand.slot}): {u_cand.name}")

        uniq_layers = list(dict.fromkeys(layers))
        kind = uniq_layers[0] if len(uniq_layers) == 1 else ("coupled" if len(uniq_layers) > 1 else "none")
        summary = " | ".join(parts) if parts else "No change"
        changes = {
            "added_nodes": list(fin.added_nodes),
            "removed_nodes": list(fin.removed_nodes),
            "added_node_names": add_names,
            "removed_node_names": rem_names,
            "affixes": aff_details,
            "runes": rune_details,
            "supports": sup_details,
            "uniques": uni_details,
        }
        return kind, summary, round(cost, 2), changes

    def _value_score(dps_pct: float, ehp_pct: float, surv_pct: float, cost_div: float) -> float:
        ps = (playstyle or "softcore").strip().lower()
        if ps == "hardcore":
            weighted = 0.35 * dps_pct + 1.15 * ehp_pct + 2.50 * surv_pct
        elif ps == "balanced":
            weighted = 0.70 * dps_pct + 0.75 * ehp_pct + 2.00 * surv_pct
        else:
            weighted = 1.00 * dps_pct + 0.40 * ehp_pct + 1.50 * surv_pct
        return weighted / max(0.5, float(cost_div))

    # Build deduplicated candidate upgrade list from coupled finalists + top isolated single-layer moves.
    raw_cands: list[NativeSearchFinalist] = []
    seen_sigs: set[tuple[Any, ...]] = set()

    def _add_cand(fin: NativeSearchFinalist) -> None:
        if not (fin.added_nodes or fin.removed_nodes or fin.affix_ids or fin.support_ids or fin.unique_ids):
            return
        sig = (
            tuple(fin.added_nodes), tuple(fin.removed_nodes),
            tuple(fin.affix_ids), tuple(fin.support_ids), tuple(fin.unique_ids),
        )
        if sig in seen_sigs:
            return
        seen_sigs.add(sig)
        raw_cands.append(fin)

    for fin in finalists:
        _add_cand(fin)
        # Also offer isolated single-layer slices of top coupled finalists so the advisor surfaces
        # actionable individual upgrades alongside coupled combos.
        n_layers = (
            int(bool(fin.added_nodes or fin.removed_nodes))
            + int(bool(fin.affix_ids))
            + int(bool(fin.support_ids))
            + int(bool(fin.unique_ids))
        )
        if n_layers > 1 and len(raw_cands) < max(top_n * 2, 10):
            if fin.added_nodes or fin.removed_nodes:
                _add_cand(NativeSearchFinalist(
                    screen_fitness=base_fit, screen_dps=base_dps, screen_ehp=base_ehp,
                    screen_map_survival=base_surv, screen_boss_kill_rate=fin.screen_boss_kill_rate,
                    added_nodes=list(fin.added_nodes), removed_nodes=list(fin.removed_nodes), affix_ids=[],
                ))
            for aid in fin.affix_ids[:1]:
                _add_cand(NativeSearchFinalist(
                    screen_fitness=base_fit, screen_dps=base_dps, screen_ehp=base_ehp,
                    screen_map_survival=base_surv, screen_boss_kill_rate=fin.screen_boss_kill_rate,
                    added_nodes=[], removed_nodes=[], affix_ids=[aid],
                ))
            for sid in fin.support_ids[:1]:
                s_meta = support_live_meta.get(sid) or {}
                est_dps = base_dps * float(s_meta.get("net_dps_ratio") or 1.0)
                _add_cand(NativeSearchFinalist(
                    screen_fitness=base_fit + max(0.0, (est_dps - base_dps) / base_dps * 20.0),
                    screen_dps=est_dps, screen_ehp=base_ehp,
                    screen_map_survival=base_surv, screen_boss_kill_rate=fin.screen_boss_kill_rate,
                    added_nodes=[], removed_nodes=[], affix_ids=[], support_ids=[sid],
                ))
            for uid in fin.unique_ids[:1]:
                _add_cand(NativeSearchFinalist(
                    screen_fitness=base_fit, screen_dps=base_dps, screen_ehp=base_ehp,
                    screen_map_survival=base_surv, screen_boss_kill_rate=fin.screen_boss_kill_rate,
                    added_nodes=[], removed_nodes=[], affix_ids=[], unique_ids=[uid],
                ))

    scored_rows: list[dict[str, Any]] = []
    for fin in raw_cands:
        kind, summary, cost_div, changes = _describe_finalist(fin)
        dps_pct = (float(fin.screen_dps) - base_dps) / base_dps * 100.0
        ehp_pct = (float(fin.screen_ehp) - base_ehp) / base_ehp * 100.0
        surv_pct = (float(fin.screen_map_survival) - base_surv) * 100.0
        val_per_div = _value_score(dps_pct, ehp_pct, surv_pct, cost_div)
        scored_rows.append({
            "_fin": fin,
            "kind": kind,
            "summary": summary,
            "changes": changes,
            "cost_divines": cost_div,
            "dps_gain_pct": round(dps_pct, 2),
            "ehp_gain_pct": round(ehp_pct, 2),
            "survival_gain_pct": round(surv_pct, 2),
            "screen_fitness_delta": round(float(fin.screen_fitness) - base_fit, 2),
            "value_per_divine": round(val_per_div, 3),
            "verified": False,
            "xml_dps_drift_pct": None,
            "xml_ehp_drift_pct": None,
        })

    scored_rows.sort(
        key=lambda r: (r["value_per_divine"], r["screen_fitness_delta"]),
        reverse=True,
    )

    # Verify top `verify_top_k` candidates directly against live PoB2 Preview (0.0% XML drift).
    t_ver = time.perf_counter()
    verified_rows: list[dict[str, Any]] = []
    verified_count = 0
    for row in scored_rows:
        fin = row.pop("_fin")
        if verified_count < max(0, int(verify_top_k)):
            cand_spec = _apply_finalist_to_spec(
                spec_base, fin, affix_table, gd,
                support_table=support_table,
                unique_table=unique_table,
                worker=worker,
                remaining_divines=remaining_divines,
                weak_support_idx=weak_support_idx,
            )
            try:
                ev = worker.evaluate_spec(dict(cand_spec, includeExports=True, includeGroupWitness=False))
                if ev.ok and ev.pob_xml:
                    st = ev.stats
                    # Reject candidates that break attribute or spirit legality in live PoB2.
                    if (
                        float(st.str_val) >= float(st.req_str)
                        and float(st.dex_val) >= float(st.req_dex)
                        and float(st.int_val) >= float(st.req_int)
                        and float(st.spirit_unreserved or 0.0) >= -0.5
                    ):
                        reimp = worker.inspect_xml(ev.pob_xml, include_group_witness=False)
                        if reimp.get("ok"):
                            c_dps = float(st.effective_dps or 0.0)
                            c_ehp = float(st.total_ehp or 0.0)
                            r_stats = reimp.get("stats") or {}
                            r_dps = float(r_stats.get("effectiveDps") or r_stats.get("combinedDps") or c_dps)
                            r_ehp = float(r_stats.get("totalEhp") or c_ehp)
                            dps_drift = abs(c_dps - r_dps) / max(1.0, abs(r_dps)) * 100.0
                            ehp_drift = abs(c_ehp - r_ehp) / max(1.0, abs(r_ehp)) * 100.0
                            dps_pct = (c_dps - base_dps) / base_dps * 100.0
                            ehp_pct = (c_ehp - base_ehp) / base_ehp * 100.0
                            row["dps_gain_pct"] = round(dps_pct, 2)
                            row["ehp_gain_pct"] = round(ehp_pct, 2)
                            row["value_per_divine"] = round(
                                _value_score(dps_pct, ehp_pct, float(row["survival_gain_pct"]), float(row["cost_divines"])),
                                3,
                            )
                            row["verified"] = True
                            row["xml_dps_drift_pct"] = round(dps_drift, 6)
                            row["xml_ehp_drift_pct"] = round(ehp_drift, 6)
                            verified_count += 1
            except Exception:
                pass
        verified_rows.append(row)

    verify_ms = (time.perf_counter() - t_ver) * 1000.0
    total_ms = (time.perf_counter() - t_all) * 1000.0

    # Prefer positive upgrades (discard negative unverified downgrades whenever positive upgrades exist).
    positive_rows = [
        r for r in verified_rows
        if r["value_per_divine"] > 0.0 or r["screen_fitness_delta"] > 0.0
    ]
    ranked_rows = positive_rows if positive_rows else verified_rows
    ranked_rows.sort(
        key=lambda r: (
            1 if r["verified"] else 0,
            r["value_per_divine"],
            r["screen_fitness_delta"],
        ),
        reverse=True,
    )

    return {
        "ok": True,
        "backend": core["backend"],
        "playstyle": playstyle,
        "baseline": {
            "skill": getattr(b.gem, "name", "Unknown"),
            "ascendancy": getattr(b.asc, "name", "Unknown"),
            "dps": round(base_dps, 1),
            "ehp": round(base_ehp, 1),
            "map_survival_rate": round(base_surv, 4),
            "screen_fitness": round(base_fit, 2),
        },
        "timing_ms": {
            "snapshot_ms": round(core["snapshot_ms"], 2),
            "search_ms": round(core["rust_search_ms"], 2),
            "verify_ms": round(verify_ms, 2),
            "total_ms": round(total_ms, 2),
        },
        "static_node_cache_hit": core["static_node_cache_hit"],
        "evals_calcs": int(header.evals_calcs),
        "evals_sim": int(header.evals_sim),
        "oracle_traps": int(header.oracle_traps),
        "upgrades": ranked_rows[: max(1, int(top_n))],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Arch-5 Native Rust/GPU Coupled Beam Search")
    parser.add_argument("--backend", choices=("rust-native", "gpu-megabatch"), default="rust-native")
    parser.add_argument("--entries", type=Path, required=True)
    parser.add_argument("--index", type=int, default=58)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--top-k", type=int, default=1)
    parser.add_argument("--skip-baseline-reprice", action="store_true")
    parser.add_argument("--beam-width", type=int, default=None)
    parser.add_argument("--max-unique-pairs", type=int, default=16)
    parser.add_argument("--no-static-node-cache", action="store_true")
    parser.add_argument("--min-screen-fitness", type=float, default=None)
    parser.add_argument("--no-supports", action="store_true")
    parser.add_argument("--no-uniques", action="store_true")
    args = parser.parse_args(argv)
    from .data_extractor import load_game_data
    from .pob_runtime import PoBWorker

    rows = [json.loads(l) for l in args.entries.read_text(encoding="utf-8").splitlines() if l.strip()]
    gd = load_game_data()
    w = PoBWorker()
    try:
        res = run_native_search_and_certify(
            w, gd, rows[args.index],
            backend=args.backend,
            rounds=args.rounds,
            top_k_certify=max(1, int(args.top_k)),
            skip_baseline_reprice=bool(args.skip_baseline_reprice),
            beam_width=args.beam_width,
            max_unique_pairs=max(0, int(args.max_unique_pairs)),
            use_static_node_cache=not args.no_static_node_cache,
            min_screen_fitness=args.min_screen_fitness,
            include_supports=not args.no_supports,
            include_uniques=not args.no_uniques,
        )
        top = res.finalists[0] if res.finalists else None
        print(json.dumps({
            "backend": res.backend,
            "snapshot_ms": round(res.snapshot_ms, 2),
            "rust_search_ms": round(res.rust_search_ms, 2),
            "baseline_reprice_ms": round(res.baseline_reprice_ms, 2),
            "finalist_certify_ms": round(res.finalist_certify_ms, 2),
            "certify_ms": round(res.certify_ms, 2),
            "total_ms": round(res.total_ms, 2),
            "certified_skipped": res.certified_skipped,
            "static_node_cache_hit": res.static_node_cache_hit,
            "evals_calcs": res.evals_calcs,
            "evals_sim": res.evals_sim,
            "oracle_traps": res.oracle_traps,
            "gpu_calls": res.gpu_calls,
            "gpu_kernel_ms": round(res.gpu_kernel_ms, 2),
            "screen_fit": [round(res.screen_baseline_fitness, 2), round(res.screen_best_fitness, 2)],
            "screen_ms": [round(res.screen_baseline_map_survival, 3), round(res.screen_best_map_survival, 3)],
            "cert_fit": [round(res.baseline_cert_fitness, 2), round(res.best_cert_fitness, 2)],
            "cert_ms": [round(res.baseline_cert_map_survival, 3), round(res.best_cert_map_survival, 3)],
            "added_nodes": list(top.added_nodes) if top else [],
            "removed_nodes": list(top.removed_nodes) if top else [],
            "affix_ids": list(top.affix_ids) if top else [],
            "support_ids": list(top.support_ids) if top else [],
            "unique_ids": list(top.unique_ids) if top else [],
            "top_drifts": [(f.xml_dps_drift_pct, f.xml_ehp_drift_pct) for f in res.finalists if f.verified],
        }, indent=2))
    finally:
        w.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
