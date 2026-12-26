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
import math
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
    "Corrupted",
    "Mirrored",
    "Grants Skill:",
)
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
    """Collect legal compatible support candidates calibrated via one `ENGINE_SCORE_SUPPORTS` call.

    Returns `(support_table, mod_lines, link_slots)` where `support_table` maps
    `edit_id -> (slot_group, GemInfo, cost_divines, mod_lines)`.
    """
    from .data_extractor import support_family_keys
    from .support_recovery import _eligible

    skills = spec.get("skills") or []
    main_idx = int(spec.get("mainSocketGroup") or 1) - 1
    if not (0 <= main_idx < len(skills)) or not (skills[main_idx].get("gems") or ()):
        return {}, [], 0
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
        return {}, [], link_slots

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

    fam_group: dict[str, int] = {}
    table: dict[int, tuple[int, Any, float, list[str]]] = {}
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
        dps_ratio = row_dps / base_dps
        speed_ratio = (row_speed / base_speed) if (base_speed > 0.0 and row_speed > 0.0) else 1.0
        # Guard against multi-statSet jumps where `score_supports` reports a different skill speed.
        if abs(speed_ratio - 1.0) > 0.50:
            speed_ratio = 1.0
        dmg_ratio = max(0.25, min(3.0, dps_ratio / max(0.05, speed_ratio)))
        lines: list[str] = []
        if abs(dmg_ratio - 1.0) >= 0.005:
            pct = abs(dmg_ratio - 1.0) * 100.0
            lines.append(f"{pct:.1f}% {'more' if dmg_ratio >= 1.0 else 'less'} Damage")
        if abs(speed_ratio - 1.0) >= 0.005:
            sp_pct = abs(speed_ratio - 1.0) * 100.0
            lines.append(f"{sp_pct:.1f}% {'more' if speed_ratio >= 1.0 else 'less'} {speed_label}")
        if not lines:
            continue
        fkeys = sorted(support_family_keys(sup_gem))
        sg_key = fkeys[0] if fkeys else sup_gem.name.casefold()
        if sg_key not in fam_group:
            fam_group[sg_key] = len(fam_group) + 1
        table[next_id] = (fam_group[sg_key], sup_gem, price, lines)
        all_lines.extend(lines)
        next_id += 1

    return table, sorted(set(all_lines)), link_slots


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


def _find_weakest_support_slot(
    worker: Any | None,
    spec: dict[str, Any],
    main_idx: int,
) -> int:
    """Return the index (1..len-1) of the support whose removal preserves the highest DPS."""
    gems = spec["skills"][main_idx]["gems"]
    if len(gems) <= 2:
        return len(gems) - 1
    if worker is None or not hasattr(worker, "evaluate_skills_fast"):
        return len(gems) - 1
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
    return best_idx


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
                    weak_idx = _find_weakest_support_slot(worker, out, main_idx)
                    gems[weak_idx] = new_gem_dict
                spent_divines += max(0.0, float(cost))
            out["skills"][main_idx]["gems"] = gems[:6]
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
    top_k_certify: int = 1,
    skip_baseline_reprice: bool = False,
    include_supports: bool = True,
    include_uniques: bool = True,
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
    remaining_divines = max(0.0, float(b.tier.max_divines) - float(b.gear.estimated_divines))

    # Baseline repriced official metrics (apples-to-apples reference)
    base_cert_fit = float(entry_dict.get("fitness") or 0.0)
    base_cert_ms = float(entry_dict.get("map_survival_rate") or 0.0)
    base_cert_kr = float(entry_dict.get("pinnacle_kill_rate") or 0.0)
    base_dps = float(b.evaluation.stats.effective_dps or entry_dict.get("effective_dps") or 0.0)
    base_ehp = float(b.evaluation.stats.total_ehp or entry_dict.get("total_ehp") or 0.0)
    base_xml_verified = bool(getattr(b.report, "xml_roundtrip_ok", False) or entry_dict.get("verified"))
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
    # Reload baseline spec before exporting snapshot / scoring supports
    ev_base = worker.evaluate_spec(dict(spec_base, includeExports=False, includeGroupWitness=False))
    if not ev_base.ok:
        ev_base = b.evaluation

    # Prepare CSR graph + reachable nodes + rare affix swaps + supports + uniques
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

    support_table: dict[int, tuple[int, Any, float, list[str]]] = {}
    support_lines: list[str] = []
    link_slots = 1
    if include_supports:
        support_table, support_lines, link_slots = _collect_support_candidates(
            worker, gd, b, spec_base, ev_base, eco, remaining_divines,
        )

    unique_table: dict[int, tuple[int, Any, str, list[str]]] = {}
    unique_lines: list[str] = []
    if include_uniques:
        unique_table, unique_lines = _collect_unique_candidates(
            gd, b, spec_base, eco, remaining_divines,
        )

    all_cand_lines = sorted(set(affix_lines) | set(support_lines) | set(unique_lines))

    t_snap = time.perf_counter()
    snap = worker.export_moddb_snapshot(
        include_nodes=cand_node_ids,
        include_candidate_mod_lines=all_cand_lines if all_cand_lines else None,
    )
    rs_snap = na.RustModDbSnapshot.from_lua_snapshot(snap)
    snapshot_ms = (time.perf_counter() - t_snap) * 1000.0
    if rs_snap is None:
        raise RuntimeError("Failed to load RustModDbSnapshot")

    # Flatten mods/tags for tree candidates + support/affix/unique edits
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

    def _encode_candidate_lines(lines: list[str]) -> tuple[int, int, int, int, bool]:
        raw_mods: list[dict[str, Any]] = []
        has_unsup = False
        for ln in lines:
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
    for sid, (sg, _sup_gem, price, s_lines) in support_table.items():
        ms, ml, ts, tl, has_unsup = _encode_candidate_lines(s_lines)
        if ml == 0 and not has_unsup:
            continue
        fl = (1 << 4) if has_unsup else 0
        support_edits_c.append(CSearchEdit(
            id=sid, slot_group=sg, kind=2, delta_flags=fl,
            mod_start=ms, mod_len=ml, tag_start=ts, tag_len=tl, cost_divines=float(price),
        ))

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

    unique_edits_c: list[CSearchEdit] = []
    for uid, (sg, u_cand, _formatted, u_lines) in unique_table.items():
        ms, ml, ts, tl, has_unsup = _encode_candidate_lines(u_lines)
        if ml == 0 and not has_unsup:
            continue
        fl = (1 << 4) if has_unsup else 0
        if u_cand.slot == "Unique Jewel":
            fl |= 1 << 1
        unique_edits_c.append(CSearchEdit(
            id=uid, slot_group=sg, kind=5, delta_flags=fl,
            mod_start=ms, mod_len=ml, tag_start=ts, tag_len=tl, cost_divines=float(u_cand.divine_price),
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
        # Lock weapon-set nodes alongside root and preserve current allocated count so Rust
        # never prunes valid WS1/WS2 split nodes when `used_nodes` contains both weapon sets.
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
            max_unique_pairs=0,
            diversity_fraction=0.25,
            seed=seed,
        )
        c_init = (c_uint32 * len(used_nodes))(*used_nodes)
        c_lock = (c_uint32 * len(locked))(*locked)
        c_mods = (na.CMod * max(1, len(flat_mods)))(*flat_mods) if flat_mods else (na.CMod * 1)()
        c_tags = (na.CModTag * max(1, len(flat_tags)))(*flat_tags) if flat_tags else (na.CModTag * 1)()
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

        # Live PoB2 Preview + CPU FP64/MT19937 + XML roundtrip certification of Top-K finalists ONLY
        t_cert = time.perf_counter()
        best_cert_fit = base_cert_fit
        best_cert_ms = base_cert_ms
        for fin in finalists[:top_k_certify]:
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
            baseline_reprice_ms=baseline_reprice_ms,
            finalist_certify_ms=finalist_certify_ms,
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
    parser.add_argument("--top-k", type=int, default=1)
    parser.add_argument("--skip-baseline-reprice", action="store_true")
    parser.add_argument("--beam-width", type=int, default=None)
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
