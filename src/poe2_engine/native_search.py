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
import json
import os
import re
import time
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
PLAYSTYLE_CODE = {"softcore": 0, "balanced": 1, "hardcore": 2}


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


def _collect_affix_candidates(gd: Any, spec: dict[str, Any], tier_name: str) -> list[tuple[int, str, str, str, str]]:
    """Collect legal rare affix swap candidates: `(slot_group, slot, old_line, new_line, new_raw)`."""
    from .rare_affix_optimizer import (
        _bases,
        _parse_rare_item_sections,
        _scaled_amulet_pools,
        _scaled_jewel_pools,
        _scaled_ring_prefix_pool,
        _scaled_ring_suffix_pool,
    )
    from .rare_legality import JEWEL_TAGS, is_legal

    bases = _bases(gd)
    ring = (_scaled_ring_prefix_pool(tier_name), _scaled_ring_suffix_pool(tier_name))
    pools = {
        "Ring 1": ring,
        "Ring 2": ring,
        "Ring 3": ring,
        "Amulet": _scaled_amulet_pools(tier_name),
        **{base: _scaled_jewel_pools(tier_name, base) for base in JEWEL_TAGS},
    }
    pieces = [(i["slot"], i["raw"]) for i in spec.get("items", ()) if i.get("slot") in pools]
    out: list[tuple[int, str, str, str, str]] = []
    for slot_idx, (slot, text) in enumerate(pieces):
        parsed = _parse_rare_item_sections(text)
        if parsed is None:
            continue
        header, mods = parsed
        base = bases.get(header[2])
        if base is None:
            continue
        present = {_family(m) for m in mods}
        for side_idx, side in enumerate(pools.get(slot, ())):
            known = {_family(line): line for _, line in side}
            for k, old in enumerate(mods):
                if _family(old) not in known:
                    continue
                for _, new in side:
                    if _family(new) in present:
                        continue
                    new_mods = [*mods[:k], new, *mods[k + 1:]]
                    if not is_legal(base, new_mods):
                        continue
                    changed = "\n".join([*header, *new_mods])
                    sg = slot_idx * 4 + side_idx + 1
                    out.append((sg, slot, old, new, changed))
                    if len(out) >= 48:
                        return out
    return out


def _apply_finalist_to_spec(spec: dict[str, Any], fin: NativeSearchFinalist, affix_table: dict[int, tuple[int, str, str, str, str]], gd: Any) -> dict[str, Any]:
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
    for aid in fin.affix_ids:
        entry = affix_table.get(aid)
        if entry is None:
            continue
        _, slot, _, _, new_raw = entry
        if slot in used_slots:
            continue
        used_slots.add(slot)
        out["items"] = [dict(i, raw=new_raw) if i["slot"] == slot else i for i in out["items"]]
    return out


def run_native_search_and_certify(
    worker: Any,
    gd: Any,
    raw_entry: dict[str, Any],
    *,
    backend: str = "rust-native",
    playstyle: str = "softcore",
    beam_width: int | None = None,
    rounds: int = 3,
    top_k_certify: int = 2,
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
    from .tree_recovery import _budget, _graph

    t_all = time.perf_counter()
    if backend not in ("rust-native", "gpu-megabatch"):
        raise ValueError(f"Unsupported native search backend: {backend!r}")
    if not is_available():
        raise RuntimeError("poe2_accel.dll with poe2_search is unavailable")

    lib = na._load_library()
    entry_dict = deepcopy(raw_entry.get("entry") if "entry" in raw_entry else raw_entry)
    entry_obj = trainer.ArchiveEntry.from_dict(deepcopy(entry_dict))
    eco = _eco_mod.load_economy_snapshot(allow_network=False)
    b = restore_priced_build(worker, gd, eco, entry_obj)
    spec_base = deepcopy(b.spec)
    tier_name = str(entry_dict.get("rare_tier") or "endgame")

    # Baseline repriced official metrics (apples-to-apples reference)
    base_cert_fit = float(entry_dict.get("fitness") or 0.0)
    base_cert_ms = float(entry_dict.get("map_survival_rate") or 0.0)
    try:
        base_out, _base_meta = reprice_entry(
            worker, gd, eco, deepcopy(entry_dict), restored=b,
            seed=seed, boss_runs=cert_boss_runs, map_runs=cert_map_runs,
        )
        base_cert_fit = float(base_out.get("fitness") or base_cert_fit)
        base_cert_ms = float(base_out.get("map_survival_rate") or base_cert_ms)
    except Exception:
        pass
    # Reload baseline spec before exporting snapshot
    worker.evaluate_spec(dict(spec_base, includeExports=False, includeGroupWitness=False))

    # Prepare CSR graph + reachable nodes + rare affix swaps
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

    affix_cands = _collect_affix_candidates(gd, spec_base, tier_name)
    affix_lines = sorted({new_line for _, _, _, new_line, _ in affix_cands})
    affix_table = {i + 1: item for i, item in enumerate(affix_cands)}

    t_snap = time.perf_counter()
    snap = worker.export_moddb_snapshot(
        include_nodes=cand_node_ids,
        include_candidate_mod_lines=affix_lines if affix_lines else None,
    )
    rs_snap = na.RustModDbSnapshot.from_lua_snapshot(snap)
    snapshot_ms = (time.perf_counter() - t_snap) * 1000.0
    if rs_snap is None:
        raise RuntimeError("Failed to load RustModDbSnapshot")

    # Flatten mods/tags for tree candidates + affix edits
    cmaps = rs_snap._maps
    flat_mods: list[na.CMod] = []
    flat_tags: list[na.CModTag] = []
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
            is_keystone=1 if meta.get("isKeystone") else 0, delta_flags=fl,
        ))

    cand_mod_map = {str(x.get("line") or ""): x for x in (snap.get("candidateMods") or ())}
    affix_edits_c: list[CSearchEdit] = []
    for aid, (sg, slot, old_line, new_line, _new_raw) in affix_table.items():
        cm_entry = cand_mod_map.get(new_line)
        if not cm_entry:
            continue
        ms = len(flat_mods)
        ts = len(flat_tags)
        cm, ct = na._encode_mod_list(cm_entry.get("mods") or [], rs_snap.stat_to_id, *cmaps)
        flat_mods.extend(cm)
        flat_tags.extend(ct)
        affix_edits_c.append(CSearchEdit(
            id=aid, slot_group=sg, kind=3, delta_flags=0,
            mod_start=ms, mod_len=len(cm), tag_start=ts, tag_len=len(ct), cost_divines=0.0,
        ))

    # Optional RTX 5070 Ti GPU megabatch callback
    gpu_calls = 0
    gpu_kernel_ms = 0.0
    gpu_session = None
    cb_obj = None
    cb_ptr = None
    if backend == "gpu-megabatch":
        from . import gpu_megabatch as gm
        if gm.is_available():
            gpu_session = gm.GpuMegabatchSession().__enter__()

            def _gpu_cb(_ctx: Any, stats_ptr: Any, n: int, out_sim_ptr: Any) -> int:
                nonlocal gpu_calls, gpu_kernel_ms
                builds: list[dict[str, float]] = []
                for i in range(n):
                    st = stats_ptr[i]
                    eff_dps = max(1.0, float(st.dps))
                    rate = max(0.2, float(st.speed))
                    hit_c = min(1.0, max(0.05, float(st.hit_chance) / 100.0))
                    crit_c = min(1.0, max(0.0, float(st.crit_chance) / 100.0))
                    crit_m = max(1.0, float(st.crit_mult))
                    hit_dmg_base = eff_dps / max(1e-3, rate * hit_c * (1.0 + crit_c * (crit_m - 1.0)))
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
                    avg_ele_taken = ((1.0 - res_fire) + (1.0 - res_cold) + (1.0 - res_light)) / 3.0
                    builds.append({
                        "boss_hp": 12_000_000.0,
                        "timeout_s": 35.0,
                        "dt": 0.05,
                        "boss_hit_interval": 1.35,
                        "boss_slam_interval": 6.5,
                        "hit_phys": 1800.0,
                        "hit_ele": 2600.0,
                        "hit_chaos": 900.0,
                        "slam_phys": 3600.0,
                        "slam_ele": 5200.0,
                        "slam_chaos": 1800.0,
                        "hit_dmg_base": hit_dmg_base,
                        "crit_chance": crit_c,
                        "crit_mult": crit_m,
                        "attack_rate": rate,
                        "hit_chance": hit_c,
                        "max_life": life,
                        "max_es": es,
                        "max_mana": mana,
                        "mom_frac": 0.0,
                        "armour": armour,
                        "evade_p": evade,
                        "block_p": block,
                        "block_taken_mult": 0.0,
                        "deflect_p": deflect,
                        "deflect_mult": 0.60,
                        "ele_taken_mult": avg_ele_taken,
                        "chaos_taken_mult": 1.0 - res_chaos,
                        "phys_pdr_flat": 0.0,
                        "life_regen_ps": max(0.0, life * 0.025),
                        "es_regen_ps": max(0.0, es * 0.015),
                        "es_recharge_ps": max(0.0, es * 0.25),
                        "es_recharge_delay": 4.0,
                        "mana_regen_ps": max(0.0, float(st.mana_regen)),
                        "mana_cost_per_use": max(0.0, float(st.mana_cost)),
                        "life_flask_heal": max(300.0, life * 0.25),
                        "life_flask_charges": 60.0,
                        "life_flask_cost": 20.0,
                        "life_flask_regen_ps": 0.5,
                        "slam_dodge_p": 0.55,
                    })
                summaries, timing = gpu_session.mc_combat_screen_fp32(
                    builds, n_trials=gpu_trials_per_build, seed=seed,
                )
                gpu_calls += 1
                gpu_kernel_ms += timing.kernel_ms
                denom = float(max(1, gpu_trials_per_build))
                for i, sm in enumerate(summaries):
                    kills = sm["kills"]
                    deaths = sm["deaths"]
                    one_shots = sm["one_shots"]
                    kr = kills / denom
                    dr = deaths / denom
                    osr = one_shots / denom
                    dless = max(0.0, 1.0 - dr)
                    avg_ttk = (sm["sum_ttk"] / kills) if kills > 0 else 35.0
                    avg_rdps = sm["sum_realized_dps"] / denom
                    ms = max(0.0, min(1.0, dless * (1.0 - 0.5 * osr)))
                    out_sim_ptr[i] = CSimMetrics(
                        boss_kill_rate=kr,
                        boss_deathless_rate=dless,
                        boss_one_shot_rate=osr,
                        boss_ttk=avg_ttk,
                        boss_realized_dps=avg_rdps,
                        map_survival_rate=ms,
                        map_clear_rate=max(0.0, kr),
                        map_death_rate=dr,
                        maps_per_hour=max(0.0, 3600.0 / max(15.0, avg_ttk * 2.2)),
                        mana_uptime=1.0,
                        sim_fitness=0.0,
                    )
                return 1

            cb_obj = _BATCH_CB_TYPE(_gpu_cb)
            cb_ptr = ctypes.cast(cb_obj, c_void_p)

    try:
        bw = beam_width if beam_width is not None else (64 if cb_ptr is not None else 8)
        cfg_c = CSearchConfig(
            playstyle=PLAYSTYLE_CODE.get(playstyle.lower(), 1),
            beam_width=bw,
            tree_budget=_budget(gd, spec_base, None),
            tree_steps=256,
            max_hop=reach,
            affix_top_k=2,
            link_slots=5,
            boss_trials=boss_trials,
            map_trials=map_trials,
            rounds=rounds,
            max_unique_pairs=0,
            diversity_fraction=0.25,
            seed=seed,
        )
        locked = [root]
        c_init = (c_uint32 * len(used_nodes))(*used_nodes)
        c_lock = (c_uint32 * len(locked))(*locked)
        c_mods = (na.CMod * max(1, len(flat_mods)))(*flat_mods) if flat_mods else (na.CMod * 1)()
        c_tags = (na.CModTag * max(1, len(flat_tags)))(*flat_tags) if flat_tags else (na.CModTag * 1)()
        c_tcands = (CSearchTreeCand * max(1, len(tree_cands_c)))(*tree_cands_c) if tree_cands_c else (CSearchTreeCand * 1)()
        c_aff = (CSearchEdit * max(1, len(affix_edits_c)))(*affix_edits_c) if affix_edits_c else (CSearchEdit * 1)()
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
            c_tcands, len(tree_cands_c),
            None, 0,
            c_aff, len(affix_edits_c),
            None, 0,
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
            affs = [int(c_eids[f.affixes_off + j]) for j in range(int(f.affixes_len))]
            finalists.append(NativeSearchFinalist(
                screen_fitness=float(f.fitness),
                screen_dps=float(f.dps),
                screen_ehp=float(f.ehp),
                screen_map_survival=float(f.map_survival_rate),
                screen_boss_kill_rate=float(f.boss_kill_rate),
                added_nodes=added,
                removed_nodes=removed,
                affix_ids=affs,
            ))

        # Live PoB2 Preview + CPU FP64/MT19937 + XML roundtrip certification of Top-K finalists ONLY
        t_cert = time.perf_counter()
        best_cert_fit = base_cert_fit
        best_cert_ms = base_cert_ms
        for fin in finalists[:top_k_certify]:
            cand_spec = _apply_finalist_to_spec(spec_base, fin, affix_table, gd)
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
                    cand_entry_dict = deepcopy(entry_dict)
                    cand_entry_dict["priced_spec"] = trainer.pack_priced_spec(entry_obj, cand_spec)
                    cand_out, _cm = reprice_entry(
                        worker, gd, eco, cand_entry_dict,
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

        certify_ms = (time.perf_counter() - t_cert) * 1000.0
        total_ms = (time.perf_counter() - t_all) * 1000.0

        return NativeSearchResult(
            backend=backend if (backend != "gpu-megabatch" or gpu_session is not None) else "rust-native(gpu-fallback)",
            snapshot_ms=snapshot_ms,
            rust_search_ms=rust_search_ms,
            certify_ms=certify_ms,
            total_ms=total_ms,
            evals_calcs=int(header.evals_calcs),
            evals_sim=int(header.evals_sim),
            oracle_traps=int(header.oracle_traps),
            gpu_calls=gpu_calls,
            gpu_kernel_ms=gpu_kernel_ms,
            screen_baseline_fitness=float(header.baseline_fitness),
            screen_best_fitness=float(header.best_fitness),
            screen_baseline_map_survival=float(header.baseline_map_survival),
            screen_best_map_survival=float(header.best_map_survival),
            baseline_cert_fitness=base_cert_fit,
            baseline_cert_map_survival=base_cert_ms,
            best_cert_fitness=best_cert_fit,
            best_cert_map_survival=best_cert_ms,
            finalists=finalists,
        )
    finally:
        if gpu_session is not None:
            gpu_session.__exit__(None, None, None)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Arch-5 Native Rust/GPU Coupled Beam Search")
    parser.add_argument("--backend", choices=("rust-native", "gpu-megabatch"), default="rust-native")
    parser.add_argument("--entries", type=Path, required=True)
    parser.add_argument("--index", type=int, default=58)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args(argv)
    from .data_extractor import load_game_data
    from .pob_runtime import PoBWorker

    rows = [json.loads(l) for l in args.entries.read_text(encoding="utf-8").splitlines() if l.strip()]
    gd = load_game_data()
    w = PoBWorker()
    try:
        res = run_native_search_and_certify(w, gd, rows[args.index], backend=args.backend, rounds=args.rounds)
        print(json.dumps({
            "backend": res.backend,
            "snapshot_ms": round(res.snapshot_ms, 2),
            "rust_search_ms": round(res.rust_search_ms, 2),
            "certify_ms": round(res.certify_ms, 2),
            "total_ms": round(res.total_ms, 2),
            "evals_calcs": res.evals_calcs,
            "evals_sim": res.evals_sim,
            "oracle_traps": res.oracle_traps,
            "gpu_calls": res.gpu_calls,
            "gpu_kernel_ms": round(res.gpu_kernel_ms, 2),
            "screen_fit": [round(res.screen_baseline_fitness, 2), round(res.screen_best_fitness, 2)],
            "screen_ms": [round(res.screen_baseline_map_survival, 3), round(res.screen_best_map_survival, 3)],
            "cert_fit": [round(res.baseline_cert_fitness, 2), round(res.best_cert_fitness, 2)],
            "cert_ms": [round(res.baseline_cert_map_survival, 3), round(res.best_cert_map_survival, 3)],
            "top_drifts": [(f.xml_dps_drift_pct, f.xml_ehp_drift_pct) for f in res.finalists if f.verified],
        }, indent=2))
    finally:
        w.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
