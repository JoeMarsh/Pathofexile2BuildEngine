"""Opt-in RTX/CUDA pure-PTX GPU megabatch screening backend (`--backend gpu-megabatch`).

Strictly screening-only contract:
  - Default engine backend remains CPU / LuaJIT. Nothing in the core engine invokes this
    module unless explicitly requested via `backend="gpu-megabatch"` or CLI `--backend gpu-megabatch`.
  - GPU FP32 + Philox4x32-10 outputs are used strictly to screen large candidate populations.
  - Finalists are ALWAYS certified on live PoB2 Preview (`worker.evaluate_spec(..., includeExports=True)`)
    + CPU FP64 / MT19937 simulation (`sim.simulate_pinnacle_suite`) + PoB2 XML roundtrip
    (`worker.inspect_xml`). GPU screening scores never overwrite certified or exported scores.
  - 100% Pyodide / WASM safe: zero top-level `ctypes` failures and zero side effects on import.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

try:
    import ctypes
    from ctypes import (
        POINTER,
        Structure,
        byref,
        c_char_p,
        c_double,
        c_float,
        c_int32,
        c_size_t,
        c_uint32,
        c_void_p,
        create_string_buffer,
        sizeof,
    )

    _HAS_CTYPES = True
except Exception:  # pragma: no cover - Pyodide / Emscripten / restricted runtimes
    ctypes = None  # type: ignore[assignment]
    _HAS_CTYPES = False

DAG_PARAM_COUNT = 16
DAG_OUT_COUNT = 6

EXPECTED_DAG_SNAPSHOT_SIZE = 80
EXPECTED_COMBAT_BUILD_SIZE = 160
EXPECTED_COMBAT_SUMMARY_SIZE = 32

_PHILOX_M0 = 0xD251_1F53
_PHILOX_M1 = 0xCD9E_8D57
_PHILOX_W0 = 0x9E37_79B9
_PHILOX_W1 = 0xBB67_AE85
_U32_MASK = 0xFFFF_FFFF

_COMBAT_FIELD_NAMES: tuple[str, ...] = (
    "boss_hp",
    "timeout_s",
    "dt",
    "boss_hit_interval",
    "boss_slam_interval",
    "hit_phys",
    "hit_ele",
    "hit_chaos",
    "slam_phys",
    "slam_ele",
    "slam_chaos",
    "hit_dmg_base",
    "crit_chance",
    "crit_mult",
    "attack_rate",
    "hit_chance",
    "max_life",
    "max_es",
    "max_mana",
    "mom_frac",
    "armour",
    "evade_p",
    "block_p",
    "block_taken_mult",
    "deflect_p",
    "deflect_mult",
    "ele_taken_mult",
    "chaos_taken_mult",
    "phys_pdr_flat",
    "life_regen_ps",
    "es_regen_ps",
    "es_recharge_ps",
    "es_recharge_delay",
    "mana_regen_ps",
    "mana_cost_per_use",
    "life_flask_heal",
    "life_flask_charges",
    "life_flask_cost",
    "life_flask_regen_ps",
    "slam_dodge_p",
)

_DAG_SNAPSHOT_FIELDS: tuple[str, ...] = (
    "base_crit_frac",
    "base_crit_mult_extra",
    "base_crit_eff",
    "base_crit_c",
    "base_life",
    "base_es",
    "ward",
    "base_pool",
    "base_armour",
    "phys_denom",
    "base_phys_keep",
    "base_ele_r",
    "base_ele_cap",
    "base_ele_keep",
    "base_evasion",
    "four_acc",
    "base_hit_m",
    "base_mana_regen",
    "flags",
    "_pad0",
)

_SUMMARY_FIELDS: tuple[str, ...] = (
    "kills",
    "deaths",
    "one_shots",
    "timeouts",
    "sum_ttk",
    "sum_realized_dps",
    "sum_dmg_dealt",
    "sum_time",
)

_REQUIRED_SYMBOLS: tuple[str, ...] = (
    "poe2_gpu_is_available",
    "poe2_gpu_device_info",
    "poe2_gpu_philox_selftest",
    "poe2_gpu_dag_megabatch_fp32",
    "poe2_gpu_mc_combat_megabatch_fp32",
    "poe2_gpu_session_create",
    "poe2_gpu_session_free",
    "poe2_gpu_session_device_info",
    "poe2_gpu_session_dag_megabatch_fp32",
    "poe2_gpu_session_mc_combat_megabatch_fp32",
)

_NON_POB_KEYS = frozenset({"spec", "combat_params", "gpu_params", "stats", "label", "main_skill"})


if _HAS_CTYPES:

    class DagSnapshotParams(Structure):
        """80-byte C-ABI struct matching `poe2_gpu::DagSnapshotParams`."""

        _fields_ = [
            ("base_crit_frac", c_float),
            ("base_crit_mult_extra", c_float),
            ("base_crit_eff", c_float),
            ("base_crit_c", c_float),
            ("base_life", c_float),
            ("base_es", c_float),
            ("ward", c_float),
            ("base_pool", c_float),
            ("base_armour", c_float),
            ("phys_denom", c_float),
            ("base_phys_keep", c_float),
            ("base_ele_r", c_float),
            ("base_ele_cap", c_float),
            ("base_ele_keep", c_float),
            ("base_evasion", c_float),
            ("four_acc", c_float),
            ("base_hit_m", c_float),
            ("base_mana_regen", c_float),
            ("flags", c_uint32),
            ("_pad0", c_uint32),
        ]

    class GpuCombatBuildParams(Structure):
        """160-byte C-ABI struct matching `poe2_gpu::GpuCombatBuildParams`."""

        _fields_ = [(name, c_float) for name in _COMBAT_FIELD_NAMES]

    class GpuCombatBuildSummary(Structure):
        """32-byte C-ABI struct matching `poe2_gpu::GpuCombatBuildSummary`."""

        _fields_ = [
            ("kills", c_uint32),
            ("deaths", c_uint32),
            ("one_shots", c_uint32),
            ("timeouts", c_uint32),
            ("sum_ttk", c_float),
            ("sum_realized_dps", c_float),
            ("sum_dmg_dealt", c_float),
            ("sum_time", c_float),
        ]

else:  # pragma: no cover - Pyodide / WASM fallback without ctypes

    class _PureStruct:
        _fields_names: tuple[str, ...] = ()

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            for name in self._fields_names:
                setattr(self, name, 0.0)
            for name, val in zip(self._fields_names, args):
                setattr(self, name, val)
            for name, val in kwargs.items():
                if name not in self._fields_names:
                    raise TypeError(f"Unknown field {name!r}")
                setattr(self, name, val)

    class DagSnapshotParams(_PureStruct):  # type: ignore[no-redef]
        _fields_names = _DAG_SNAPSHOT_FIELDS

    class GpuCombatBuildParams(_PureStruct):  # type: ignore[no-redef]
        _fields_names = _COMBAT_FIELD_NAMES

    class GpuCombatBuildSummary(_PureStruct):  # type: ignore[no-redef]
        _fields_names = _SUMMARY_FIELDS


@dataclass(frozen=True)
class BatchTiming:
    kernel_ms: float
    total_ms: float


@dataclass(frozen=True)
class CandidateScreenResult:
    """Screening-only outcome. Never substitute into certified PoB2 / official fields."""

    index: int
    label: str
    screen_backend: str
    screen_score: float
    screen_kill_rate: float
    screen_death_rate: float
    screen_one_shot_rate: float
    screen_timeout_rate: float
    screen_avg_ttk_s: float
    screen_realized_dps: float
    screen_trials: int


@dataclass(frozen=True)
class CertifiedFinalist:
    """Authoritative live PoB2 Preview + CPU FP64/MT19937 certified finalist.

    Screening fields (`screen_*`) are kept strictly separate from `certified_*` and `reimport_*`.
    """

    index: int
    label: str
    screen_rank: int
    screen_score: float
    screen_backend: str
    certified_ok: bool
    error: str | None
    certified_effective_dps: float
    certified_total_ehp: float
    certified_phys_max_hit: float
    certified_min_ele_max_hit: float
    certified_chaos_max_hit: float
    certified_boss_score: float
    certified_kill_rate: float
    certified_deathless_rate: float
    certified_kill_ttk_s: float
    certified_realized_dps: float
    certified_map_score: float | None
    certified_maps_per_hour: float | None
    export_xml_sha256: str
    reimport_ok: bool
    reimport_effective_dps: float
    reimport_total_ehp: float
    dps_drift_pct: float
    ehp_drift_pct: float
    drift_ok: bool
    dropped_nodes: list[int] = field(default_factory=list)
    dropped_slots: list[str] = field(default_factory=list)
    disabled_item_slots: list[str] = field(default_factory=list)
    score_source: str = "pob2_preview+cpu_fp64_mt19937"


@dataclass(frozen=True)
class ScreenCertifyResult:
    requested_backend: str
    screening_backend: str
    gpu_available: bool
    device: dict[str, Any]
    total_candidates: int
    trials_per_build: int
    screen_kernel_ms: float
    screen_total_ms: float
    certify_total_ms: float
    screen_results: list[CandidateScreenResult]
    finalists: list[CertifiedFinalist]
    max_dps_drift_pct: float
    max_ehp_drift_pct: float
    all_finalists_certified: bool
    all_zero_drift: bool
    screening_only_policy: str = (
        "GPU FP32+Philox scores are screening-only and never overwrite "
        "certified PoB2 Preview / CPU FP64 scores."
    )


def _library_candidates() -> tuple[Path, ...]:
    env_override = os.environ.get("POE2_GPU_LIB", "").strip()
    candidates: list[Path] = []
    if env_override:
        candidates.append(Path(env_override))
    here = Path(__file__).resolve().parent
    rel_target = here.parent.parent / "native" / "poe2_gpu" / "target" / "release"
    if sys.platform == "win32":
        candidates.extend((here / "poe2_gpu.dll", rel_target / "poe2_gpu.dll"))
    elif sys.platform == "darwin":
        candidates.extend(
            (
                here / "poe2_gpu.dylib",
                here / "libpoe2_gpu.dylib",
                rel_target / "libpoe2_gpu.dylib",
            )
        )
    else:
        candidates.extend(
            (
                here / "poe2_gpu.so",
                here / "libpoe2_gpu.so",
                rel_target / "libpoe2_gpu.so",
            )
        )
    return tuple(candidates)


_LIB_CACHE: dict[str, Any] = {"loaded": False, "lib": None, "path": None, "error": None}
_LIB_LOCK = threading.Lock()


def _bind_library(lib: Any) -> None:
    if (
        sizeof(DagSnapshotParams) != EXPECTED_DAG_SNAPSHOT_SIZE
        or sizeof(GpuCombatBuildParams) != EXPECTED_COMBAT_BUILD_SIZE
        or sizeof(GpuCombatBuildSummary) != EXPECTED_COMBAT_SUMMARY_SIZE
    ):
        raise RuntimeError(
            "poe2_gpu ctypes struct size mismatch: "
            f"snap={sizeof(DagSnapshotParams)} (want {EXPECTED_DAG_SNAPSHOT_SIZE}), "
            f"build={sizeof(GpuCombatBuildParams)} (want {EXPECTED_COMBAT_BUILD_SIZE}), "
            f"summary={sizeof(GpuCombatBuildSummary)} (want {EXPECTED_COMBAT_SUMMARY_SIZE})"
        )

    for sym in _REQUIRED_SYMBOLS:
        if not hasattr(lib, sym):
            raise RuntimeError(f"poe2_gpu library missing required symbol {sym!r}")

    lib.poe2_gpu_is_available.argtypes = []
    lib.poe2_gpu_is_available.restype = c_int32

    lib.poe2_gpu_device_info.argtypes = [c_int32, c_char_p, c_size_t]
    lib.poe2_gpu_device_info.restype = c_int32

    lib.poe2_gpu_philox_selftest.argtypes = [c_int32]
    lib.poe2_gpu_philox_selftest.restype = c_int32

    lib.poe2_gpu_dag_megabatch_fp32.argtypes = [
        c_int32,
        POINTER(DagSnapshotParams),
        POINTER(c_float),
        POINTER(c_float),
        c_size_t,
        POINTER(c_float),
        POINTER(c_double),
    ]
    lib.poe2_gpu_dag_megabatch_fp32.restype = c_int32

    lib.poe2_gpu_mc_combat_megabatch_fp32.argtypes = [
        c_int32,
        POINTER(GpuCombatBuildParams),
        POINTER(GpuCombatBuildSummary),
        c_size_t,
        c_uint32,
        c_uint32,
        c_uint32,
        POINTER(c_float),
        POINTER(c_double),
    ]
    lib.poe2_gpu_mc_combat_megabatch_fp32.restype = c_int32

    lib.poe2_gpu_session_create.argtypes = []
    lib.poe2_gpu_session_create.restype = c_void_p

    lib.poe2_gpu_session_free.argtypes = [c_void_p]
    lib.poe2_gpu_session_free.restype = None

    lib.poe2_gpu_session_device_info.argtypes = [c_void_p, c_char_p, c_size_t]
    lib.poe2_gpu_session_device_info.restype = c_int32

    lib.poe2_gpu_session_dag_megabatch_fp32.argtypes = [
        c_void_p,
        POINTER(DagSnapshotParams),
        POINTER(c_float),
        POINTER(c_float),
        c_size_t,
        POINTER(c_float),
        POINTER(c_double),
    ]
    lib.poe2_gpu_session_dag_megabatch_fp32.restype = c_int32

    lib.poe2_gpu_session_mc_combat_megabatch_fp32.argtypes = [
        c_void_p,
        POINTER(GpuCombatBuildParams),
        POINTER(GpuCombatBuildSummary),
        c_size_t,
        c_uint32,
        c_uint32,
        c_uint32,
        POINTER(c_float),
        POINTER(c_double),
    ]
    lib.poe2_gpu_session_mc_combat_megabatch_fp32.restype = c_int32


def _force_python_ptx() -> bool:
    val = os.environ.get("POE2_GPU_FORCE_PYTHON_PTX", "").strip().lower()
    return val in ("1", "true", "yes", "on")


def _load_library() -> Any | None:
    if not _HAS_CTYPES:
        return None
    if _LIB_CACHE["loaded"]:
        return _LIB_CACHE["lib"]
    with _LIB_LOCK:
        if _LIB_CACHE["loaded"]:
            return _LIB_CACHE["lib"]
        last_err: str | None = None
        if not _force_python_ptx():
            for path in _library_candidates():
                if not path.is_file():
                    continue
                try:
                    lib = ctypes.CDLL(str(path))
                    _bind_library(lib)
                    _LIB_CACHE.update({"loaded": True, "lib": lib, "path": str(path), "error": None})
                    return lib
                except Exception as exc:
                    last_err = f"{path}: {exc}"
        try:
            from poe2_engine import gpu_ptx_fallback

            py_lib = gpu_ptx_fallback.load_library()
            if py_lib is not None:
                _bind_library(py_lib)
                _LIB_CACHE.update(
                    {
                        "loaded": True,
                        "lib": py_lib,
                        "path": py_lib.backend_label,
                        "error": None,
                    }
                )
                return py_lib
            fb_err = gpu_ptx_fallback.last_error()
            if fb_err:
                last_err = f"{last_err}; python-ptx-fallback: {fb_err}" if last_err else fb_err
        except Exception as exc:
            last_err = f"{last_err}; python-ptx-fallback: {exc}" if last_err else str(exc)
        _LIB_CACHE.update(
            {
                "loaded": True,
                "lib": None,
                "path": None,
                "error": last_err or "poe2_gpu shared library and CUDA driver unavailable",
            }
        )
        return None


def _split_seed(seed: int) -> tuple[int, int]:
    val = int(seed) & 0xFFFF_FFFF_FFFF_FFFF
    return val & _U32_MASK, (val >> 32) & _U32_MASK


def _coerce_dag_snapshot(snap: DagSnapshotParams | Mapping[str, Any]) -> DagSnapshotParams:
    if isinstance(snap, DagSnapshotParams):
        return snap
    out = DagSnapshotParams()
    for name in _DAG_SNAPSHOT_FIELDS:
        if name in snap:
            val = snap[name]
            setattr(out, name, int(val) if name in ("flags", "_pad0") else float(val))
    return out


def _coerce_combat_build(build: GpuCombatBuildParams | Mapping[str, Any]) -> GpuCombatBuildParams:
    if isinstance(build, GpuCombatBuildParams):
        return build
    out = GpuCombatBuildParams()
    for name in _COMBAT_FIELD_NAMES:
        if name in build:
            setattr(out, name, float(build[name]))
    return out


def _summary_to_dict(s: Any, n_trials: int) -> dict[str, Any]:
    kills = int(s.kills)
    deaths = int(s.deaths)
    one_shots = int(s.one_shots)
    timeouts = int(s.timeouts)
    sum_ttk = float(s.sum_ttk)
    sum_rdps = float(s.sum_realized_dps)
    sum_dmg = float(s.sum_dmg_dealt)
    sum_time = float(s.sum_time)
    trials = max(1, int(n_trials))
    return {
        "kills": kills,
        "deaths": deaths,
        "one_shots": one_shots,
        "timeouts": timeouts,
        "sum_ttk": sum_ttk,
        "sum_realized_dps": sum_rdps,
        "sum_dmg_dealt": sum_dmg,
        "sum_time": sum_time,
        "trials": int(n_trials),
        "kill_rate": kills / trials,
        "death_rate": deaths / trials,
        "one_shot_rate": one_shots / trials,
        "timeout_rate": timeouts / trials,
        "avg_ttk_s": (sum_ttk / kills) if kills > 0 else 0.0,
        "avg_realized_dps": sum_rdps / trials,
        "avg_dmg_dealt": sum_dmg / trials,
        "avg_time_s": sum_time / trials,
    }


def _mc_screen_score(summary: Mapping[str, Any], timeout_s: float) -> float:
    """Compute a screening-only heuristic score from Monte Carlo summary metrics."""
    kill_rate = float(summary["kill_rate"])
    death_rate = float(summary["death_rate"])
    one_shot_rate = float(summary["one_shot_rate"])
    avg_ttk = float(summary["avg_ttk_s"]) if int(summary["kills"]) > 0 else float(timeout_s)
    avg_rdps = float(summary["avg_realized_dps"])
    ttk_factor = math.exp(-avg_ttk / 30.0) if int(summary["kills"]) > 0 else 0.0
    return (
        55.0 * kill_rate * (0.4 + 0.6 * ttk_factor)
        + 30.0 * max(0.0, 1.0 - death_rate)
        - 15.0 * one_shot_rate
        + 15.0 * min(1.0, max(0.0, avg_rdps) / 250_000.0)
    )


def dag_snapshot_from_raw(
    crit_chance_pct: float,
    crit_multiplier: float,
    skill_base_crit_pct: float,
    accuracy_hit_chance_pct: float,
    life: float,
    energy_shield: float,
    ward: float,
    chaos_inoculation: bool,
    cannot_have_es: bool,
    armour: float,
    enemy_phys_hit: float,
    phys_flat_dr_pct: float,
    resist_fcl: Sequence[float],
    resist_max_fcl: Sequence[float],
    evasion: float,
    enemy_accuracy: float,
    mana_regen_recovery: float,
) -> DagSnapshotParams:
    """Construct `DagSnapshotParams` mirroring `poe2_gpu::DagSnapshotParams::from_raw`."""
    base_crit_frac = min(1.0, max(0.0, crit_chance_pct * 0.01))
    base_crit_mult_extra = max(0.0, crit_multiplier - 1.0)
    base_crit_eff = max(1e-6, 1.0 + base_crit_frac * base_crit_mult_extra)
    base_crit_c = skill_base_crit_pct * 0.01 * (accuracy_hit_chance_pct * 0.01)

    base_pool = max(1.0, life + energy_shield + ward)
    ref_phys = max(100.0, enemy_phys_hit)
    phys_denom = ref_phys * 10.0
    base_arm_dr = armour / (armour + phys_denom)
    base_phys_keep = max(0.1, 1.0 - min(0.9, base_arm_dr + phys_flat_dr_pct * 0.01))

    base_ele_r = min(float(resist_fcl[0]), float(resist_fcl[1]), float(resist_fcl[2]))
    base_ele_cap = min(float(resist_max_fcl[0]), float(resist_max_fcl[1]), float(resist_max_fcl[2]))
    base_ele_keep = max(0.05, 1.0 - base_ele_r * 0.01)

    e_acc = max(10.0, enemy_accuracy)
    four_acc = 4.0 * e_acc
    base_hit_m = min(1.0, max(0.05, 1.0 - (0.95 * evasion) / (evasion + four_acc)))

    flags = (1 if chaos_inoculation else 0) | (2 if cannot_have_es else 0)
    return DagSnapshotParams(
        base_crit_frac=float(base_crit_frac),
        base_crit_mult_extra=float(base_crit_mult_extra),
        base_crit_eff=float(base_crit_eff),
        base_crit_c=float(base_crit_c),
        base_life=float(life),
        base_es=float(energy_shield),
        ward=float(ward),
        base_pool=float(base_pool),
        base_armour=float(armour),
        phys_denom=float(phys_denom),
        base_phys_keep=float(base_phys_keep),
        base_ele_r=float(base_ele_r),
        base_ele_cap=float(base_ele_cap),
        base_ele_keep=float(base_ele_keep),
        base_evasion=float(evasion),
        four_acc=float(four_acc),
        base_hit_m=float(base_hit_m),
        base_mana_regen=float(mana_regen_recovery),
        flags=int(flags),
        _pad0=0,
    )


def _stat_get(stats: Any, name: str, default: float = 0.0) -> float:
    if isinstance(stats, Mapping):
        val = stats.get(name, default)
    else:
        val = getattr(stats, name, default)
    if val is None:
        return default
    return float(val)


def build_params_from_stats(
    stats: Any,
    *,
    boss_hp: float = 900_000.0,
    timeout_s: float = 35.0,
    dt: float = 0.05,
    boss_hit_interval: float = 1.15,
    boss_slam_interval: float = 4.5,
    hit_phys: float = 1150.0,
    hit_ele: float = 950.0,
    hit_chaos: float = 450.0,
    slam_phys: float = 3200.0,
    slam_ele: float = 2800.0,
    slam_chaos: float = 900.0,
    slam_dodge_p: float = 0.60,
) -> GpuCombatBuildParams:
    """Convert PoB2 `BuildStats` (or compatible dict) into screening-only `GpuCombatBuildParams`."""
    crit_p = min(1.0, max(0.0, _stat_get(stats, "crit_chance", 0.0) / 100.0))
    crit_mult = max(1.0, _stat_get(stats, "crit_multiplier", 2.0))
    hit_p = min(1.0, max(0.05, _stat_get(stats, "hit_chance", 95.0) / 100.0))
    attack_rate = max(0.1, _stat_get(stats, "speed", 1.5))
    crit_eff = max(1.0, 1.0 + crit_p * (crit_mult - 1.0))

    eff_dps = max(0.0, _stat_get(stats, "effective_dps", 0.0))
    avg_dmg = max(0.0, _stat_get(stats, "average_damage", 0.0))
    if avg_dmg > 0.0:
        hit_dmg_base = avg_dmg / crit_eff
    elif eff_dps > 0.0:
        hit_dmg_base = (eff_dps / (attack_rate * hit_p)) / crit_eff
    else:
        hit_dmg_base = 0.0

    fire_res = _stat_get(stats, "fire_res", 0.0)
    cold_res = _stat_get(stats, "cold_res", 0.0)
    light_res = _stat_get(stats, "lightning_res", 0.0)
    chaos_res = _stat_get(stats, "chaos_res", 0.0)
    chaos_immune = bool(
        stats.get("chaos_immune", False)
        if isinstance(stats, Mapping)
        else getattr(stats, "chaos_immune", False)
    )
    ele_taken = max(0.05, 1.0 - min(fire_res, cold_res, light_res) / 100.0)
    chaos_taken = 0.0 if chaos_immune else max(0.05, 1.0 - chaos_res / 100.0)

    deflect_eff = _stat_get(stats, "deflect_effect", 40.0)
    if deflect_eff <= 0.0:
        deflect_eff = 40.0
    deflect_mult = min(1.0, max(0.0, 1.0 - deflect_eff / 100.0))

    max_life = max(1.0, _stat_get(stats, "life", 1.0))
    max_es = max(0.0, _stat_get(stats, "energy_shield", 0.0))
    max_mana = max(0.0, _stat_get(stats, "mana", 0.0))
    mom_frac = min(1.0, max(0.0, _stat_get(stats, "mind_over_matter_pct", 0.0) / 100.0))

    return GpuCombatBuildParams(
        boss_hp=float(boss_hp),
        timeout_s=float(timeout_s),
        dt=float(dt),
        boss_hit_interval=float(boss_hit_interval),
        boss_slam_interval=float(boss_slam_interval),
        hit_phys=float(hit_phys),
        hit_ele=float(hit_ele),
        hit_chaos=float(hit_chaos),
        slam_phys=float(slam_phys),
        slam_ele=float(slam_ele),
        slam_chaos=float(slam_chaos),
        hit_dmg_base=float(hit_dmg_base),
        crit_chance=float(crit_p),
        crit_mult=float(crit_mult),
        attack_rate=float(attack_rate),
        hit_chance=float(hit_p),
        max_life=float(max_life),
        max_es=float(max_es),
        max_mana=float(max_mana),
        mom_frac=float(mom_frac),
        armour=float(max(0.0, _stat_get(stats, "armour", 0.0))),
        evade_p=float(min(0.95, max(0.0, _stat_get(stats, "evade_chance", 0.0) / 100.0))),
        block_p=float(min(0.90, max(0.0, _stat_get(stats, "block_chance", 0.0) / 100.0))),
        block_taken_mult=0.0,
        deflect_p=float(min(0.95, max(0.0, _stat_get(stats, "deflect_chance", 0.0) / 100.0))),
        deflect_mult=float(deflect_mult),
        ele_taken_mult=float(ele_taken),
        chaos_taken_mult=float(chaos_taken),
        phys_pdr_flat=float(min(0.90, max(0.0, _stat_get(stats, "phys_damage_reduction", 0.0) / 100.0))),
        life_regen_ps=float(max(0.0, _stat_get(stats, "life_regen", 0.0))),
        es_regen_ps=float(max(0.0, _stat_get(stats, "es_regen", 0.0))),
        es_recharge_ps=float(max(0.0, _stat_get(stats, "es_recharge_rate", 0.0))),
        es_recharge_delay=float(max(0.5, _stat_get(stats, "es_recharge_delay", 4.0))),
        mana_regen_ps=float(max(0.0, _stat_get(stats, "mana_regen", 0.0))),
        mana_cost_per_use=float(max(0.0, _stat_get(stats, "mana_cost", 0.0))),
        life_flask_heal=float(1100.0 if max_life > 10.0 else 0.0),
        life_flask_charges=60.0,
        life_flask_cost=20.0,
        life_flask_regen_ps=1.0,
        slam_dodge_p=float(min(0.95, max(0.0, slam_dodge_p))),
    )


def is_available() -> bool:
    """Return True if a CUDA device is available via `poe2_gpu` or the Python PTX fallback."""
    lib = _load_library()
    if lib is None:
        return False
    try:
        return int(lib.poe2_gpu_is_available()) == 1
    except Exception:
        return False


def device_info(ordinal: int = 0) -> dict[str, Any]:
    """Query CUDA device metadata JSON without opening a persistent session."""
    lib = _load_library()
    if lib is None:
        return {
            "available": False,
            "error": _LIB_CACHE.get("error") or "poe2_gpu unavailable",
        }
    buf = create_string_buffer(1024)
    rc = int(lib.poe2_gpu_device_info(int(ordinal), buf, len(buf)))
    if rc != 0:
        return {"available": False, "error": f"poe2_gpu_device_info returned {rc}"}
    info = json.loads(buf.value.decode("utf-8"))
    info["available"] = True
    info["library"] = _LIB_CACHE.get("path")
    return info


class GpuMegabatchSession:
    """Context manager wrapping a reusable `poe2_gpu::GpuSession` C-ABI handle.

    Compiles the pure-PTX module once on entry (~194 ms) and reuses it across repeated
    launches (~2-3 ms for 512 x 2,040 Monte Carlo combat fights). Use and close on the
    creating thread (CUDA driver context affinity).
    """

    def __init__(self) -> None:
        lib = _load_library()
        if lib is None:
            raise RuntimeError(
                f"GPU megabatch backend is unavailable: {_LIB_CACHE.get('error')}"
            )
        ptr = lib.poe2_gpu_session_create()
        if not ptr:
            raise RuntimeError("poe2_gpu_session_create returned null (no CUDA device?)")
        self._lib = lib
        self._ptr = int(ptr)
        self._thread_id = threading.get_ident()
        self._closed = False

    def __enter__(self) -> "GpuMegabatchSession":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        ptr = getattr(self, "_ptr", 0)
        lib = getattr(self, "_lib", None)
        if ptr and lib is not None:
            self._ptr = 0
            lib.poe2_gpu_session_free(c_void_p(ptr))

    def _check_open(self) -> int:
        if self._closed or not self._ptr:
            raise RuntimeError("GpuMegabatchSession is closed")
        if threading.get_ident() != self._thread_id:
            raise RuntimeError("GpuMegabatchSession must be used on its creating thread")
        return self._ptr

    def device_info(self) -> dict[str, Any]:
        ptr = self._check_open()
        buf = create_string_buffer(1024)
        rc = int(self._lib.poe2_gpu_session_device_info(c_void_p(ptr), buf, len(buf)))
        if rc != 0:
            raise RuntimeError(f"poe2_gpu_session_device_info failed ({rc})")
        info = json.loads(buf.value.decode("utf-8"))
        info["available"] = True
        info["library"] = _LIB_CACHE.get("path")
        return info

    def dag_screen_fp32(
        self,
        snap: DagSnapshotParams | Mapping[str, Any],
        in_soa: Sequence[float],
    ) -> tuple[list[float], BatchTiming]:
        """Run `poe2_gpu_session_dag_megabatch_fp32` on SoA `[16][count]` -> `[6][count]`."""
        ptr = self._check_open()
        n_vals = len(in_soa)
        if n_vals == 0:
            return [], BatchTiming(kernel_ms=0.0, total_ms=0.0)
        if n_vals % DAG_PARAM_COUNT != 0:
            raise ValueError(f"in_soa length ({n_vals}) must be a multiple of {DAG_PARAM_COUNT}")
        count = n_vals // DAG_PARAM_COUNT
        c_snap = _coerce_dag_snapshot(snap)
        in_arr = (c_float * n_vals)(*(float(v) for v in in_soa))
        out_len = count * DAG_OUT_COUNT
        out_arr = (c_float * out_len)()
        kms = c_float(0.0)
        tms = c_double(0.0)
        rc = int(
            self._lib.poe2_gpu_session_dag_megabatch_fp32(
                c_void_p(ptr),
                byref(c_snap),
                in_arr,
                out_arr,
                count,
                byref(kms),
                byref(tms),
            )
        )
        if rc != 0:
            raise RuntimeError(f"poe2_gpu_session_dag_megabatch_fp32 failed ({rc})")
        return list(out_arr), BatchTiming(kernel_ms=float(kms.value), total_ms=float(tms.value))

    def mc_combat_screen_fp32(
        self,
        builds: Sequence[GpuCombatBuildParams | Mapping[str, Any]],
        *,
        n_trials: int = 2040,
        seed: int = 42,
    ) -> tuple[list[dict[str, Any]], BatchTiming]:
        """Run `poe2_gpu_session_mc_combat_megabatch_fp32` across `builds` x `n_trials`."""
        ptr = self._check_open()
        n_builds = len(builds)
        if n_builds == 0 or n_trials <= 0:
            return [], BatchTiming(kernel_ms=0.0, total_ms=0.0)
        c_builds = (GpuCombatBuildParams * n_builds)(*(_coerce_combat_build(b) for b in builds))
        c_out = (GpuCombatBuildSummary * n_builds)()
        seed_lo, seed_hi = _split_seed(seed)
        kms = c_float(0.0)
        tms = c_double(0.0)
        rc = int(
            self._lib.poe2_gpu_session_mc_combat_megabatch_fp32(
                c_void_p(ptr),
                c_builds,
                c_out,
                n_builds,
                int(n_trials),
                seed_lo,
                seed_hi,
                byref(kms),
                byref(tms),
            )
        )
        if rc != 0:
            raise RuntimeError(f"poe2_gpu_session_mc_combat_megabatch_fp32 failed ({rc})")
        summaries = [_summary_to_dict(c_out[i], int(n_trials)) for i in range(n_builds)]
        return summaries, BatchTiming(kernel_ms=float(kms.value), total_ms=float(tms.value))


def dag_screen_fp32(
    snap: DagSnapshotParams | Mapping[str, Any],
    in_soa: Sequence[float],
    *,
    session: GpuMegabatchSession | None = None,
) -> tuple[list[float], BatchTiming]:
    """Run FP32 DAG screening, reusing `session` when provided."""
    if session is not None:
        return session.dag_screen_fp32(snap, in_soa)
    with GpuMegabatchSession() as sess:
        return sess.dag_screen_fp32(snap, in_soa)


def mc_combat_screen_fp32(
    builds: Sequence[GpuCombatBuildParams | Mapping[str, Any]],
    *,
    n_trials: int = 2040,
    seed: int = 42,
    session: GpuMegabatchSession | None = None,
) -> tuple[list[dict[str, Any]], BatchTiming]:
    """Run FP32+Philox Monte Carlo combat screening, reusing `session` when provided."""
    if session is not None:
        return session.mc_combat_screen_fp32(builds, n_trials=n_trials, seed=seed)
    with GpuMegabatchSession() as sess:
        return sess.mc_combat_screen_fp32(builds, n_trials=n_trials, seed=seed)


# ---------------------------------------------------------------------------
# Pure-Python FP64 + Philox4x32-10 fallback (Pyodide / non-GPU parity)
# ---------------------------------------------------------------------------


def _philox4x32_10(c0: int, c1: int, c2: int, c3: int, k0: int, k1: int) -> tuple[int, int, int, int]:
    mask = _U32_MASK
    m0 = _PHILOX_M0
    m1 = _PHILOX_M1
    w0 = _PHILOX_W0
    w1 = _PHILOX_W1
    for _ in range(10):
        p0 = m0 * c0
        p1 = m1 * c2
        lo0 = p0 & mask
        hi0 = p0 >> 32
        lo1 = p1 & mask
        hi1 = p1 >> 32
        n0 = (hi1 ^ c1 ^ k0) & mask
        n1 = lo1
        n2 = (hi0 ^ c3 ^ k1) & mask
        n3 = lo0
        c0, c1, c2, c3 = n0, n1, n2, n3
        k0 = (k0 + w0) & mask
        k1 = (k1 + w1) & mask
    return c0, c1, c2, c3


def _f32(x: float) -> float:
    return float(x)


def mc_combat_screen_cpu_fp64(
    builds: Sequence[GpuCombatBuildParams | Mapping[str, Any]],
    *,
    n_trials: int = 2040,
    seed: int = 42,
) -> tuple[list[dict[str, Any]], BatchTiming]:
    """Pure-Python FP64 + Philox4x32-10 reference matching `poe2_gpu::mc_combat_cpu_f64`."""
    t0 = time.perf_counter()
    seed_lo, seed_hi = _split_seed(seed)
    scale = 1.0 / 16_777_216.0
    mask = _U32_MASK
    out: list[dict[str, Any]] = []

    def _mit_phys(raw: float, armour: float, flat_pdr: float) -> float:
        if raw <= 0.0:
            return 0.0
        arm_pdr = armour / (armour + 10.0 * raw)
        eff = min(0.90, arm_pdr + flat_pdr)
        return raw * (1.0 - eff)

    def _apply_dmg(
        dmg: float,
        is_chaos: bool,
        es: float,
        mana: float,
        life: float,
        mom_frac: float,
    ) -> tuple[float, float, float]:
        if dmg <= 0.0:
            return es, mana, life
        if es > 0.0:
            if is_chaos:
                scaled = dmg * 2.0
                loss = es if es < scaled else scaled
                es -= loss
                rem = max(0.0, dmg - loss * 0.5)
            else:
                loss = es if es < dmg else dmg
                es -= loss
                rem = max(0.0, dmg - loss)
        else:
            rem = dmg
        if rem > 0.0 and mom_frac > 0.0 and mana > 0.0:
            want = rem * mom_frac
            absorb = mana if mana < want else want
            mana -= absorb
            rem -= absorb
        if rem > 0.0:
            life -= rem
        return es, mana, life

    for build_idx, raw_b in enumerate(builds):
        b = _coerce_combat_build(raw_b)
        dt = float(b.dt)
        max_life = float(b.max_life)
        max_es = float(b.max_es)
        max_mana = float(b.max_mana)
        mom_frac = float(b.mom_frac)
        full_pool_ref = max_life + max_es + max_mana * mom_frac
        timeout_s = float(b.timeout_s)
        boss_hp_init = float(b.boss_hp)
        boss_hit_interval = float(b.boss_hit_interval)
        boss_slam_interval = float(b.boss_slam_interval)
        hit_phys = float(b.hit_phys)
        hit_ele = float(b.hit_ele)
        hit_chaos = float(b.hit_chaos)
        slam_phys = float(b.slam_phys)
        slam_ele = float(b.slam_ele)
        slam_chaos = float(b.slam_chaos)
        hit_dmg_base = float(b.hit_dmg_base)
        crit_chance = float(b.crit_chance)
        crit_mult = float(b.crit_mult)
        attack_rate = float(b.attack_rate)
        hit_chance = float(b.hit_chance)
        armour = float(b.armour)
        evade_p = float(b.evade_p)
        block_p = float(b.block_p)
        block_taken_mult = float(b.block_taken_mult)
        deflect_p = float(b.deflect_p)
        deflect_mult = float(b.deflect_mult)
        ele_taken_mult = float(b.ele_taken_mult)
        chaos_taken_mult = float(b.chaos_taken_mult)
        phys_pdr_flat = float(b.phys_pdr_flat)
        life_regen_ps = float(b.life_regen_ps)
        es_regen_ps = float(b.es_regen_ps)
        es_recharge_ps = float(b.es_recharge_ps)
        es_recharge_delay = float(b.es_recharge_delay)
        mana_regen_ps = float(b.mana_regen_ps)
        mana_cost = float(b.mana_cost_per_use)
        lf_heal = float(b.life_flask_heal)
        lf_cap = float(b.life_flask_charges)
        lf_cost = float(b.life_flask_cost)
        lf_regen = float(b.life_flask_regen_ps)
        slam_dodge_p = float(b.slam_dodge_p)

        kills = 0
        deaths = 0
        one_shots = 0
        timeouts = 0
        sum_ttk = 0.0
        sum_rdps = 0.0
        sum_dmg = 0.0
        sum_time = 0.0

        for trial_idx in range(int(n_trials)):
            c2 = 0
            buf0 = buf1 = buf2 = buf3 = 0
            left = 0

            def _next_u() -> float:
                nonlocal c2, buf0, buf1, buf2, buf3, left
                if left == 0:
                    buf0, buf1, buf2, buf3 = _philox4x32_10(
                        trial_idx & mask, build_idx & mask, c2, 0, seed_lo, seed_hi
                    )
                    c2 = (c2 + 1) & mask
                    left = 4
                v = buf0
                buf0, buf1, buf2, buf3 = buf1, buf2, buf3, 0
                left -= 1
                return (v >> 8) * scale

            boss_hp = boss_hp_init
            life = max_life
            es = max_es
            mana = max_mana
            es_delay = 0.0
            lf_charges = lf_cap
            atk_accum = 0.0
            dmg_dealt = 0.0
            t = 0.0
            next_hit = boss_hit_interval * (0.85 + 0.30 * _next_u())
            next_slam = boss_slam_interval * (0.90 + 0.20 * _next_u())
            dead = False
            one_shot = False

            while t < timeout_s and boss_hp > 0.0 and not dead:
                t += dt
                life = min(max_life, life + life_regen_ps * dt)
                mana = min(max_mana, mana + mana_regen_ps * dt)
                if es_delay > 0.0:
                    es_delay = max(0.0, es_delay - dt)
                    es = min(max_es, es + es_regen_ps * dt)
                else:
                    es = min(max_es, es + (es_regen_ps + es_recharge_ps) * dt)
                if lf_cap > 0.0:
                    lf_charges = min(lf_cap, lf_charges + lf_regen * dt)

                atk_accum += attack_rate * dt
                safety = 0
                while atk_accum >= 1.0 and safety < 16:
                    atk_accum -= 1.0
                    safety += 1
                    if mana_cost <= 0.0 or mana >= mana_cost:
                        if mana_cost > 0.0:
                            mana -= mana_cost
                        if _next_u() < hit_chance:
                            is_crit = _next_u() < crit_chance
                            spread = 0.85 + 0.30 * _next_u()
                            hit = hit_dmg_base * spread * (crit_mult if is_crit else 1.0)
                            boss_hp -= hit
                            dmg_dealt += hit
                            if boss_hp <= 0.0:
                                break
                if boss_hp <= 0.0:
                    break

                if t >= next_hit:
                    next_hit += boss_hit_interval * (0.85 + 0.30 * _next_u())
                    if _next_u() >= evade_p:
                        mult = 1.0
                        if _next_u() < block_p:
                            mult *= block_taken_mult
                        if _next_u() < deflect_p:
                            mult *= deflect_mult
                        if mult > 0.0:
                            spread = 0.85 + 0.30 * _next_u()
                            m_phys = _mit_phys(hit_phys * spread * mult, armour, phys_pdr_flat)
                            m_ele = hit_ele * spread * mult * ele_taken_mult
                            m_chaos = hit_chaos * spread * mult * chaos_taken_mult
                            tot = m_phys + m_ele + m_chaos
                            if tot > 0.0:
                                es_delay = es_recharge_delay
                                es, mana, life = _apply_dmg(m_phys + m_ele, False, es, mana, life, mom_frac)
                                es, mana, life = _apply_dmg(m_chaos, True, es, mana, life, mom_frac)
                                if life <= 0.0:
                                    dead = True
                                    if tot >= full_pool_ref:
                                        one_shot = True

                if not dead and t >= next_slam:
                    next_slam += boss_slam_interval * (0.90 + 0.20 * _next_u())
                    if _next_u() >= slam_dodge_p:
                        mult = 1.0
                        if _next_u() < block_p:
                            mult *= block_taken_mult
                        if _next_u() < deflect_p:
                            mult *= deflect_mult
                        if mult > 0.0:
                            spread = 0.85 + 0.30 * _next_u()
                            m_phys = _mit_phys(slam_phys * spread * mult, armour, phys_pdr_flat)
                            m_ele = slam_ele * spread * mult * ele_taken_mult
                            m_chaos = slam_chaos * spread * mult * chaos_taken_mult
                            tot = m_phys + m_ele + m_chaos
                            if tot > 0.0:
                                es_delay = es_recharge_delay
                                es, mana, life = _apply_dmg(m_phys + m_ele, False, es, mana, life, mom_frac)
                                es, mana, life = _apply_dmg(m_chaos, True, es, mana, life, mom_frac)
                                if life <= 0.0:
                                    dead = True
                                    if tot >= full_pool_ref:
                                        one_shot = True

                if not dead and life < max_life * 0.55 and lf_cost > 0.0 and lf_charges >= lf_cost:
                    lf_charges -= lf_cost
                    life = min(max_life, life + lf_heal)

            if dead:
                deaths += 1
                if one_shot:
                    one_shots += 1
            elif boss_hp <= 0.0:
                kills += 1
                sum_ttk += t
            else:
                timeouts += 1
            denom_t = t if t > dt else dt
            sum_rdps += dmg_dealt / denom_t
            sum_dmg += dmg_dealt
            sum_time += t

        trials = max(1, int(n_trials))
        out.append(
            {
                "kills": kills,
                "deaths": deaths,
                "one_shots": one_shots,
                "timeouts": timeouts,
                "sum_ttk": sum_ttk,
                "sum_realized_dps": sum_rdps,
                "sum_dmg_dealt": sum_dmg,
                "sum_time": sum_time,
                "trials": int(n_trials),
                "kill_rate": kills / trials,
                "death_rate": deaths / trials,
                "one_shot_rate": one_shots / trials,
                "timeout_rate": timeouts / trials,
                "avg_ttk_s": (sum_ttk / kills) if kills > 0 else 0.0,
                "avg_realized_dps": sum_rdps / trials,
                "avg_dmg_dealt": sum_dmg / trials,
                "avg_time_s": sum_time / trials,
            }
        )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return out, BatchTiming(kernel_ms=elapsed_ms, total_ms=elapsed_ms)


def _unwrap_candidate(item: Any, index: int) -> tuple[dict[str, Any], str, Any | None, Any | None]:
    if not isinstance(item, Mapping):
        raise TypeError(f"specs[{index}] must be a mapping, got {type(item).__name__}")
    if "spec" in item and isinstance(item["spec"], Mapping):
        pob_spec = {k: v for k, v in item["spec"].items() if k not in _NON_POB_KEYS}
        label = str(item.get("label") or f"candidate_{index}")
        combat_params = item.get("combat_params") or item.get("gpu_params")
        stats = item.get("stats")
    else:
        pob_spec = {k: v for k, v in item.items() if k not in _NON_POB_KEYS}
        label = str(item.get("label") or f"candidate_{index}")
        combat_params = item.get("combat_params") or item.get("gpu_params")
        stats = item.get("stats")
    return pob_spec, label, combat_params, stats


def _lookup_gem(gd: Any, skill_name: str) -> Any | None:
    if gd is None or not skill_name:
        return None
    try:
        return gd.find_gem(skill_name)
    except Exception:
        return None


def screen_and_certify_builds(
    specs: Sequence[Mapping[str, Any]],
    worker: Any,
    gd: Any,
    *,
    backend: str = "gpu-megabatch",
    top_k: int = 3,
    trials_per_build: int = 2040,
    seed: int = 42,
    boss_runs: int = 120,
    map_runs: int = 84,
) -> ScreenCertifyResult:
    """Screen `specs` via GPU FP32+Philox (or CPU FP64 fallback), then certify Top-K finalists.

    Certification always uses live PoB2 Preview `worker.evaluate_spec(..., includeExports=True)`,
    CPU FP64/MT19937 `sim.simulate_pinnacle_suite` (+ `sim.simulate_map_suite` when `map_runs > 0`),
    and PoB2 XML roundtrip `worker.inspect_xml(ev.pob_xml)`.
    GPU screening scores remain strictly isolated from certified scores.
    """
    from poe2_engine import sim as _sim
    from poe2_engine.pob_runtime import EvaluationResult

    if not specs:
        return ScreenCertifyResult(
            requested_backend=backend,
            screening_backend="cpu-fp64",
            gpu_available=False,
            device={"available": False},
            total_candidates=0,
            trials_per_build=int(trials_per_build),
            screen_kernel_ms=0.0,
            screen_total_ms=0.0,
            certify_total_ms=0.0,
            screen_results=[],
            finalists=[],
            max_dps_drift_pct=0.0,
            max_ehp_drift_pct=0.0,
            all_finalists_certified=True,
            all_zero_drift=True,
        )

    unwrapped: list[tuple[dict[str, Any], str, GpuCombatBuildParams]] = []
    for i, item in enumerate(specs):
        pob_spec, label, raw_combat, raw_stats = _unwrap_candidate(item, i)
        if raw_combat is not None:
            combat = _coerce_combat_build(raw_combat)
        elif raw_stats is not None:
            combat = build_params_from_stats(raw_stats)
        else:
            pre_ev = worker.evaluate_spec(pob_spec)
            if not pre_ev.ok:
                combat = GpuCombatBuildParams(
                    boss_hp=900_000.0,
                    timeout_s=35.0,
                    dt=0.05,
                    boss_hit_interval=1.15,
                    boss_slam_interval=4.5,
                    hit_phys=1150.0,
                    hit_ele=950.0,
                    hit_chaos=450.0,
                    slam_phys=3200.0,
                    slam_ele=2800.0,
                    slam_chaos=900.0,
                    max_life=1.0,
                    ele_taken_mult=1.0,
                    chaos_taken_mult=1.0,
                )
            else:
                combat = build_params_from_stats(pre_ev.stats)
        unwrapped.append((pob_spec, label, combat))

    combat_batch = [u[2] for u in unwrapped]
    use_gpu = (backend == "gpu-megabatch") and is_available()
    dev_meta: dict[str, Any] = {"available": False}
    screening_backend = "cpu-fp64"

    if use_gpu:
        try:
            with GpuMegabatchSession() as sess:
                dev_meta = sess.device_info()
                summaries, screen_timing = sess.mc_combat_screen_fp32(
                    combat_batch,
                    n_trials=int(trials_per_build),
                    seed=int(seed),
                )
            screening_backend = "gpu-megabatch"
        except Exception:
            use_gpu = False
            dev_meta = {"available": False, "fallback": "cpu-fp64"}
            summaries, screen_timing = mc_combat_screen_cpu_fp64(
                combat_batch,
                n_trials=int(trials_per_build),
                seed=int(seed),
            )
    else:
        if backend == "gpu-megabatch":
            dev_meta = device_info()
        summaries, screen_timing = mc_combat_screen_cpu_fp64(
            combat_batch,
            n_trials=int(trials_per_build),
            seed=int(seed),
        )

    screen_results: list[CandidateScreenResult] = []
    for i, ((_, label, combat), s) in enumerate(zip(unwrapped, summaries)):
        screen_results.append(
            CandidateScreenResult(
                index=i,
                label=label,
                screen_backend=screening_backend,
                screen_score=_mc_screen_score(s, float(combat.timeout_s)),
                screen_kill_rate=float(s["kill_rate"]),
                screen_death_rate=float(s["death_rate"]),
                screen_one_shot_rate=float(s["one_shot_rate"]),
                screen_timeout_rate=float(s["timeout_rate"]),
                screen_avg_ttk_s=float(s["avg_ttk_s"]),
                screen_realized_dps=float(s["avg_realized_dps"]),
                screen_trials=int(trials_per_build),
            )
        )
    screen_results.sort(key=lambda r: (r.screen_score, r.screen_realized_dps, -r.index), reverse=True)

    # Certify Top-K finalists strictly via live PoB2 Preview + CPU FP64/MT19937 + XML roundtrip
    t_cert = time.perf_counter()
    k = max(0, min(int(top_k), len(screen_results)))
    finalists: list[CertifiedFinalist] = []
    drift_tol_pct = 1e-4  # 1e-6 relative == 1e-4 percent

    for rank, sr in enumerate(screen_results[:k], start=1):
        pob_spec, label, _ = unwrapped[sr.index]
        cert_spec = {**pob_spec, "includeExports": True, "includeGroupWitness": True}
        ev = worker.evaluate_spec(cert_spec)
        if not ev.ok or not ev.pob_xml:
            finalists.append(
                CertifiedFinalist(
                    index=sr.index,
                    label=label,
                    screen_rank=rank,
                    screen_score=sr.screen_score,
                    screen_backend=sr.screen_backend,
                    certified_ok=False,
                    error=ev.error or "Missing pobXml from evaluate_spec(includeExports=True)",
                    certified_effective_dps=0.0,
                    certified_total_ehp=0.0,
                    certified_phys_max_hit=0.0,
                    certified_min_ele_max_hit=0.0,
                    certified_chaos_max_hit=0.0,
                    certified_boss_score=0.0,
                    certified_kill_rate=0.0,
                    certified_deathless_rate=0.0,
                    certified_kill_ttk_s=0.0,
                    certified_realized_dps=0.0,
                    certified_map_score=None,
                    certified_maps_per_hour=None,
                    export_xml_sha256="",
                    reimport_ok=False,
                    reimport_effective_dps=0.0,
                    reimport_total_ehp=0.0,
                    dps_drift_pct=100.0,
                    ehp_drift_pct=100.0,
                    drift_ok=False,
                )
            )
            continue

        xml_text = ev.pob_xml
        xml_sha = hashlib.sha256(xml_text.encode("utf-8")).hexdigest()
        main_gem = _lookup_gem(gd, ev.main_skill_name)

        pinnacle = _sim.simulate_pinnacle_suite(
            ev.stats,
            runs=int(boss_runs),
            seed=int(seed),
            main_gem=main_gem,
        )
        map_score: float | None = None
        maps_per_hour: float | None = None
        if int(map_runs) > 0:
            map_rep = _sim.simulate_map_suite(
                ev.stats,
                main_gem=main_gem,
                runs=int(map_runs),
                seed=int(seed) + 101,
                boss_stats=ev.stats,
            )
            map_score = float(map_rep.map_score)
            maps_per_hour = float(map_rep.maps_per_hour)

        raw_reimport = worker.inspect_xml(xml_text)
        reimport_ev = EvaluationResult.from_raw(raw_reimport)
        ins = raw_reimport.get("inspection") or {}
        cert_dps = float(ev.stats.effective_dps)
        cert_ehp = float(ev.stats.total_ehp)
        reimp_dps = float(reimport_ev.stats.effective_dps) if reimport_ev.ok else 0.0
        reimp_ehp = float(reimport_ev.stats.total_ehp) if reimport_ev.ok else 0.0
        dps_drift_rel = abs(cert_dps - reimp_dps) / max(1.0, abs(reimp_dps))
        ehp_drift_rel = abs(cert_ehp - reimp_ehp) / max(1.0, abs(reimp_ehp))
        dps_drift_pct = dps_drift_rel * 100.0
        ehp_drift_pct = ehp_drift_rel * 100.0
        drift_ok = bool(reimport_ev.ok and dps_drift_rel < 1e-6 and ehp_drift_rel < 1e-6)

        finalists.append(
            CertifiedFinalist(
                index=sr.index,
                label=label,
                screen_rank=rank,
                screen_score=sr.screen_score,
                screen_backend=sr.screen_backend,
                certified_ok=True,
                error=None if reimport_ev.ok else reimport_ev.error,
                certified_effective_dps=cert_dps,
                certified_total_ehp=cert_ehp,
                certified_phys_max_hit=float(ev.stats.phys_max_hit),
                certified_min_ele_max_hit=float(ev.stats.min_ele_max_hit),
                certified_chaos_max_hit=float(ev.stats.chaos_max_hit),
                certified_boss_score=float(pinnacle.boss_score),
                certified_kill_rate=float(pinnacle.kill_rate),
                certified_deathless_rate=float(pinnacle.deathless_rate),
                certified_kill_ttk_s=float(pinnacle.kill_ttk_seconds),
                certified_realized_dps=float(pinnacle.realized_dps),
                certified_map_score=map_score,
                certified_maps_per_hour=maps_per_hour,
                export_xml_sha256=xml_sha,
                reimport_ok=bool(reimport_ev.ok),
                reimport_effective_dps=reimp_dps,
                reimport_total_ehp=reimp_ehp,
                dps_drift_pct=dps_drift_pct,
                ehp_drift_pct=ehp_drift_pct,
                drift_ok=drift_ok,
                dropped_nodes=list(ins.get("droppedNodes") or ()),
                dropped_slots=list(ins.get("droppedSlots") or ()),
                disabled_item_slots=list(ins.get("disabledItemSlots") or ()),
            )
        )

    certify_total_ms = (time.perf_counter() - t_cert) * 1000.0
    max_dps_drift_pct = max((f.dps_drift_pct for f in finalists), default=0.0)
    max_ehp_drift_pct = max((f.ehp_drift_pct for f in finalists), default=0.0)
    all_certified = all(f.certified_ok and f.reimport_ok for f in finalists)
    all_zero_drift = all(f.drift_ok for f in finalists) and max_dps_drift_pct < drift_tol_pct and max_ehp_drift_pct < drift_tol_pct

    return ScreenCertifyResult(
        requested_backend=backend,
        screening_backend=screening_backend,
        gpu_available=bool(use_gpu),
        device=dev_meta,
        total_candidates=len(specs),
        trials_per_build=int(trials_per_build),
        screen_kernel_ms=screen_timing.kernel_ms,
        screen_total_ms=screen_timing.total_ms,
        certify_total_ms=certify_total_ms,
        screen_results=screen_results,
        finalists=finalists,
        max_dps_drift_pct=max_dps_drift_pct,
        max_ehp_drift_pct=max_ehp_drift_pct,
        all_finalists_certified=all_certified,
        all_zero_drift=all_zero_drift,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m poe2_engine.gpu_megabatch",
        description="Opt-in RTX/CUDA pure-PTX GPU megabatch probe and benchmark helper.",
    )
    parser.add_argument(
        "--backend",
        choices=("cpu", "gpu-megabatch"),
        default="cpu",
        help="Explicit opt-in backend selection (default: cpu).",
    )
    parser.add_argument(
        "--builds",
        type=int,
        default=512,
        help="Number of synthetic builds for session reuse smoke check.",
    )
    parser.add_argument(
        "--trials",
        type=int,
        default=2040,
        help="Monte Carlo trials per build.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="64-bit Philox seed.",
    )
    args = parser.parse_args(argv)

    if args.backend != "gpu-megabatch":
        print(
            json.dumps(
                {
                    "backend": "cpu",
                    "gpu_invoked": False,
                    "gpu_available": is_available(),
                    "note": "Pass --backend gpu-megabatch to opt into GPU screening.",
                },
                indent=2,
            )
        )
        return 0

    if not is_available():
        print(
            json.dumps(
                {
                    "backend": "gpu-megabatch",
                    "gpu_available": False,
                    "fallback": "cpu-fp64",
                    "device": device_info(),
                },
                indent=2,
            )
        )
        return 0

    template = GpuCombatBuildParams(
        boss_hp=900_000.0,
        timeout_s=35.0,
        dt=0.05,
        boss_hit_interval=1.15,
        boss_slam_interval=4.5,
        hit_phys=1150.0,
        hit_ele=950.0,
        hit_chaos=450.0,
        slam_phys=3200.0,
        slam_ele=2800.0,
        slam_chaos=900.0,
        hit_dmg_base=24_000.0,
        crit_chance=0.35,
        crit_mult=2.6,
        attack_rate=2.2,
        hit_chance=0.95,
        max_life=3600.0,
        max_es=1400.0,
        max_mana=1100.0,
        mom_frac=0.0,
        armour=8000.0,
        evade_p=0.30,
        block_p=0.25,
        block_taken_mult=0.0,
        deflect_p=0.20,
        deflect_mult=0.60,
        ele_taken_mult=0.25,
        chaos_taken_mult=0.50,
        phys_pdr_flat=0.05,
        life_regen_ps=120.0,
        es_regen_ps=90.0,
        es_recharge_ps=250.0,
        es_recharge_delay=2.0,
        mana_regen_ps=120.0,
        mana_cost_per_use=35.0,
        life_flask_heal=1100.0,
        life_flask_charges=60.0,
        life_flask_cost=20.0,
        life_flask_regen_ps=1.0,
        slam_dodge_p=0.60,
    )
    builds = [template] * max(1, args.builds)
    with GpuMegabatchSession() as sess:
        info = sess.device_info()
        _, t1 = sess.mc_combat_screen_fp32(builds, n_trials=args.trials, seed=args.seed)
        t_wall = time.perf_counter()
        out2, t2 = sess.mc_combat_screen_fp32(builds, n_trials=args.trials, seed=args.seed)
        wall2_ms = (time.perf_counter() - t_wall) * 1000.0

    print(
        json.dumps(
            {
                "backend": "gpu-megabatch",
                "gpu_available": True,
                "device": info,
                "builds": len(builds),
                "trials_per_build": args.trials,
                "launch1": asdict(t1),
                "launch2": asdict(t2),
                "launch2_wall_ms": round(wall2_ms, 3),
                "sample_summary": out2[0],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
