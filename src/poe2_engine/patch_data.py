"""Phase 6A: Zero-Lua `poe2_patch_data.bin` build assembly + RTX 5070 Ti GPU megabatch screening.

Architecture:
  1. `dump_patch_data(...)`: runs PoB2 Preview's own LuaJIT `ModParser.lua` / `Item.lua` /
     `PassiveTree.lua` / `CalcActiveSkill.lua` ONCE per patch (~5-7 s) via standalone
     `lua/dump_patch_data.lua` to emit compact binary `poe2_patch_data.bin` (`POE2PD01`).
  2. `load_patch_data(...)`: loads `poe2_patch_data.bin` into the Rust `#![no_std]` crate
     `poe2_patchdata` via `poe2_accel` C-ABI (~8 ms once per process).
  3. `assemble_and_eval_batch(...)`: assembles & runs full `poe2_calcs` on N builds across
     Rust worker threads in microseconds per build with ZERO Lua calls, optionally packing
     contiguous `GpuCombatBuildParams` (`160 B/build`) directly from Rust.
  4. `gpu_megabatch_screen_builds(...)`: assembles 256-2,048 candidate builds in Rust
     (zero Lua) and streams the entire batch in ONE single CUDA launch onto the RTX 5070 Ti
     via `poe2_gpu`, returning ranked Top-K finalists for 100% live PoB2 Preview certification
     (`0.000%` drift). GPU FP32+Philox scores are strictly screening-only and never overwrite
     authoritative PoB2 Preview / CPU FP64 certified scores.

100% Pyodide / WASM safe: zero top-level `ctypes` failures and zero side effects on import.
"""

from __future__ import annotations

from array import array
import hashlib
import math
import os
import re
import struct
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

try:
    import ctypes
    from ctypes import (
        POINTER,
        Structure,
        byref,
        c_char,
        c_char_p,
        c_double,
        c_float,
        c_int16,
        c_int32,
        c_size_t,
        c_uint8,
        c_uint16,
        c_uint32,
        c_uint64,
        c_void_p,
        cast,
        sizeof,
    )

    _HAS_CTYPES = True
except Exception:  # pragma: no cover - Pyodide / restricted runtimes
    ctypes = None  # type: ignore[assignment]
    _HAS_CTYPES = False

from poe2_engine import gpu_megabatch as _gm
from poe2_engine.config import CACHE_DIR, POB_ROOT

DEFAULT_PATCH_DATA_PATH = CACHE_DIR / "poe2_patch_data.bin"
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_LUA_DUMPER_PATH = _PROJECT_ROOT / "lua" / "dump_patch_data.lua"

# EquipSlot codes matching `poe2_patchdata::EquipSlot`
SLOT_NAME_TO_CODE: dict[str, int] = {
    "weapon 1": 1,
    "weapon 1 swap": 1,
    "weapon 2": 2,
    "weapon 2 swap": 2,
    "helmet": 3,
    "body armour": 4,
    "gloves": 5,
    "boots": 6,
    "amulet": 7,
    "ring 1": 8,
    "ring 2": 9,
    "ring 3": 10,
    "belt": 11,
    "jewel": 12,
}

SLOT_CODE_TO_RUNE_CAT: dict[int, str] = {
    1: "weapon",
    2: "armour",
    3: "helmet",
    4: "body armour",
    5: "gloves",
    6: "boots",
}

_RANGE_RE = re.compile(r"\([+-]?\d+(?:\.\d+)?-[+]?\d+(?:\.\d+)?\)")
_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")
_WS_RE = re.compile(r"\s+")

_REQUIRED_PATCHDATA_SYMBOLS: tuple[str, ...] = (
    "poe2_patchdata_struct_sizes",
    "poe2_patchdata_load",
    "poe2_patchdata_free",
    "poe2_patchdata_info",
    "poe2_patchdata_lookup_gem",
    "poe2_patchdata_lookup_unique",
    "poe2_patchdata_lookup_base",
    "poe2_patchdata_lookup_rune",
    "poe2_patchdata_lookup_affix_id",
    "poe2_patchdata_lookup_affix_template",
    "poe2_patchdata_lookup_cond",
    "poe2_patchdata_lookup_mult",
    "poe2_patchdata_lookup_stat",
    "poe2_patchdata_lookup_node_by_name",
    "poe2_patchdata_lookup_minion",
    "poe2_patchdata_assemble_and_calc_batch",
)


if _HAS_CTYPES:

    class CPatchDataInfo(Structure):
        _fields_ = [
            ("version", c_uint32),
            ("num_strings", c_uint32),
            ("num_stats", c_uint32),
            ("num_conds", c_uint32),
            ("num_mults", c_uint32),
            ("num_mods", c_uint32),
            ("num_tags", c_uint32),
            ("num_classes", c_uint32),
            ("num_nodes", c_uint32),
            ("num_gems", c_uint32),
            ("num_gem_levels", c_uint32),
            ("num_bases", c_uint32),
            ("num_uniques", c_uint32),
            ("num_runes", c_uint32),
            ("num_affixes", c_uint32),
            ("num_skill_level_bonuses", c_uint32),
            ("num_minions", c_uint32),
            ("_pad_info", c_uint32),
            ("tree_hash", c_uint64),
            ("pob_commit_hash", c_uint64),
            ("tree_version", c_char * 32),
            ("pob_version", c_char * 64),
        ]

    class CAffixInst(Structure):
        _fields_ = [
            ("affix_idx", c_uint32),
            ("has_values", c_uint8),
            ("_pad", c_uint8 * 3),
            ("val0", c_double),
            ("val1", c_double),
        ]

    class CSkillLevelBonus(Structure):
        _fields_ = [
            ("tag_mask", c_uint32),
            ("delta", c_int16),
            ("_pad", c_uint16),
        ]

    class CBuildItem(Structure):
        _fields_ = [
            ("slot", c_uint8),
            ("quality", c_uint8),
            ("_pad", c_uint16),
            ("unique_idx", c_uint32),
            ("base_idx", c_uint32),
            ("affix_start", c_uint32),
            ("affix_len", c_uint32),
            ("rune_start", c_uint32),
            ("rune_len", c_uint32),
            ("slvl_start", c_uint32),
            ("slvl_len", c_uint32),
        ]

    class CExtraSkillGroup(Structure):
        _fields_ = [
            ("gem_idx", c_uint32),
            ("gem_level", c_uint8),
            ("gem_quality", c_uint8),
            ("flags", c_uint16),
            ("minion_idx", c_uint32),
            ("active_count", c_uint32),
            ("support_start", c_uint32),
            ("support_len", c_uint32),
        ]

    class CBuildReq(Structure):
        _fields_ = [
            ("class_id", c_uint32),
            ("character_level", c_uint32),
            ("enemy_level", c_uint32),
            ("flags", c_uint32),
            ("resistance_penalty", c_double),
            ("main_gem_idx", c_uint32),
            ("main_gem_level", c_uint8),
            ("main_gem_quality", c_uint8),
            ("_pad", c_uint16),
            ("node_start", c_uint32),
            ("node_len", c_uint32),
            ("attr_start", c_uint32),
            ("attr_len", c_uint32),
            ("item_start", c_uint32),
            ("item_len", c_uint32),
            ("support_start", c_uint32),
            ("support_len", c_uint32),
            ("cond_start", c_uint32),
            ("cond_len", c_uint32),
            ("enemy_cond_start", c_uint32),
            ("enemy_cond_len", c_uint32),
            ("mult_start", c_uint32),
            ("mult_len", c_uint32),
            ("main_minion_idx", c_uint32),
            ("main_active_count", c_uint32),
            ("extra_group_start", c_uint32),
            ("extra_group_len", c_uint32),
        ]

    class CGpuBossProfile(Structure):
        _fields_ = [
            ("boss_hp", c_float),
            ("timeout_s", c_float),
            ("dt", c_float),
            ("boss_hit_interval", c_float),
            ("boss_slam_interval", c_float),
            ("hit_phys", c_float),
            ("hit_ele", c_float),
            ("hit_chaos", c_float),
            ("slam_phys", c_float),
            ("slam_ele", c_float),
            ("slam_chaos", c_float),
            ("slam_dodge_p", c_float),
        ]

    class CBuildCalcOut(Structure):
        _fields_ = [
            ("ok", c_int32),
            ("oracle_reasons", c_uint32),
            ("str_val", c_double),
            ("dex_val", c_double),
            ("int_val", c_double),
            ("req_str", c_double),
            ("req_dex", c_double),
            ("req_int", c_double),
            ("life", c_double),
            ("mana", c_double),
            ("energy_shield", c_double),
            ("ward", c_double),
            ("spirit", c_double),
            ("spirit_unreserved", c_double),
            ("armour", c_double),
            ("evasion", c_double),
            ("evade_chance", c_double),
            ("deflect_chance", c_double),
            ("block_chance", c_double),
            ("spell_block_chance", c_double),
            ("resist", c_double * 5),
            ("max_hit", c_double * 5),
            ("total_ehp", c_double),
            ("speed", c_double),
            ("hit_speed", c_double),
            ("crit_chance", c_double),
            ("crit_multiplier", c_double),
            ("accuracy", c_double),
            ("hit_chance", c_double),
            ("average_hit", c_double),
            ("average_damage", c_double),
            ("total_dps", c_double),
            ("total_dot_dps", c_double),
            ("combined_dps", c_double),
            ("full_dps", c_double),
            ("effective_dps", c_double),
            ("minion_life", c_double),
            ("life_regen", c_double),
            ("mana_regen", c_double),
            ("es_regen", c_double),
            ("mana_cost", c_double),
            ("bool_flags", c_uint32),
            ("minion_active_count", c_uint32),
        ]


@dataclass(frozen=True)
class PatchDataInfo:
    version: int
    tree_hash: int
    pob_commit_hash: int
    tree_version: str
    pob_version: str
    num_strings: int
    num_stats: int
    num_conds: int
    num_mults: int
    num_mods: int
    num_tags: int
    num_classes: int
    num_nodes: int
    num_gems: int
    num_gem_levels: int
    num_bases: int
    num_uniques: int
    num_runes: int
    num_affixes: int
    num_skill_level_bonuses: int
    num_minions: int = 0


@dataclass(frozen=True)
class BossProfile:
    boss_hp: float = 900_000.0
    timeout_s: float = 35.0
    dt: float = 0.05
    boss_hit_interval: float = 1.15
    boss_slam_interval: float = 4.5
    hit_phys: float = 1150.0
    hit_ele: float = 950.0
    hit_chaos: float = 450.0
    slam_phys: float = 3200.0
    slam_ele: float = 2800.0
    slam_chaos: float = 900.0
    slam_dodge_p: float = 0.60


@dataclass(frozen=True)
class PatchBuildCalc:
    """Zero-Lua full `poe2_calcs` output for one assembled build."""

    ok: bool
    oracle_reasons: int
    str_val: float
    dex_val: float
    int_val: float
    req_str: float
    req_dex: float
    req_int: float
    life: float
    mana: float
    energy_shield: float
    ward: float
    spirit: float
    spirit_unreserved: float
    armour: float
    evasion: float
    evade_chance: float
    deflect_chance: float
    block_chance: float
    spell_block_chance: float
    fire_res: float
    cold_res: float
    lightning_res: float
    chaos_res: float
    phys_max_hit: float
    fire_max_hit: float
    cold_max_hit: float
    lightning_max_hit: float
    chaos_max_hit: float
    min_ele_max_hit: float
    total_ehp: float
    speed: float
    hit_speed: float
    crit_chance: float
    crit_multiplier: float
    accuracy: float
    hit_chance: float
    average_hit: float
    average_damage: float
    total_dps: float
    total_dot_dps: float
    combined_dps: float
    effective_dps: float
    life_regen: float
    mana_regen: float
    es_regen: float
    mana_cost: float
    chaos_inoculation: bool
    blood_magic: bool
    iron_reflexes: bool
    mind_over_matter: bool
    needs_oracle: bool
    full_dps: float = 0.0
    minion_life: float = 0.0
    minion_active_count: int = 0


@dataclass
class CompiledExtraSkillGroup:
    gem_idx: int
    gem_level: int = 20
    gem_quality: int = 20
    supports: list[int] = field(default_factory=list)
    minion_idx: int = 0xFFFFFFFF
    active_count: int = 0
    unsupported_exotic: bool = False


@dataclass
class CompiledItem:
    slot: int
    quality: int = 20
    unique_idx: int = 0xFFFFFFFF
    base_idx: int = 0xFFFFFFFF
    affixes: list[tuple[int, int, float, float]] = field(default_factory=list)
    runes: list[int] = field(default_factory=list)
    extra_slvl: list[tuple[int, int]] = field(default_factory=list)


@dataclass
class CompiledBuildSpec:
    """Pre-indexed build request ready for zero-copy C-ABI batch assembly."""

    class_id: int
    character_level: int
    main_gem_idx: int
    main_gem_level: int = 20
    main_gem_quality: int = 20
    main_minion_idx: int = 0xFFFFFFFF
    main_active_count: int = 0
    extra_full_dps_groups: list[CompiledExtraSkillGroup] = field(default_factory=list)
    nodes: list[int] = field(default_factory=list)
    attribute_choices: list[tuple[int, int]] = field(default_factory=list)
    items: list[CompiledItem] = field(default_factory=list)
    supports: list[int] = field(default_factory=list)
    conditions: list[int] = field(default_factory=list)
    enemy_conditions: list[int] = field(default_factory=list)
    multipliers: list[tuple[int, float]] = field(default_factory=list)
    enemy_level: int = 82
    enemy_is_pinnacle: bool = True
    include_default_quests: bool = True
    resistance_penalty: float = -60.0
    label: str = ""
    raw_spec: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class MegabatchRankedCandidate:
    """Screening-only ranked candidate (never overwrites certified PoB2 / CPU FP64 scores)."""

    index: int
    label: str
    screen_rank: int
    screen_score: float
    screen_backend: str
    screen_kill_rate: float
    screen_death_rate: float
    screen_one_shot_rate: float
    screen_timeout_rate: float
    screen_avg_ttk_s: float
    screen_realized_dps: float
    calc: PatchBuildCalc


@dataclass(frozen=True)
class MegabatchScreenResult:
    n_builds: int
    n_trials: int
    total_fights: int
    screening_backend: str
    gpu_available: bool
    device: dict[str, Any]
    compile_ms: float
    assemble_calc_ms: float
    us_per_build: float
    gpu_kernel_ms: float
    gpu_total_ms: float
    total_wall_ms: float
    builds_per_sec: float
    fights_per_sec: float
    ranked_top_k: list[MegabatchRankedCandidate]
    all_calcs: list[PatchBuildCalc]
    certified_finalists: list[_gm.CertifiedFinalist] = field(default_factory=list)
    max_dps_drift_pct: float = 0.0
    max_ehp_drift_pct: float = 0.0
    all_zero_drift: bool = True


_ACCEL_CACHE: dict[str, Any] = {"loaded": False, "lib": None, "path": None, "error": None}
_ACCEL_LOCK = threading.Lock()


def _accel_library_candidates() -> tuple[Path, ...]:
    here = Path(__file__).resolve().parent
    rel_target = here.parent.parent / "native" / "poe2_accel" / "target" / "release"
    if sys.platform == "win32":
        return (here / "poe2_accel.dll", rel_target / "poe2_accel.dll")
    if sys.platform == "darwin":
        return (
            here / "poe2_accel.dylib",
            here / "libpoe2_accel.dylib",
            rel_target / "libpoe2_accel.dylib",
        )
    return (
        here / "poe2_accel.so",
        here / "libpoe2_accel.so",
        rel_target / "libpoe2_accel.so",
    )


def _bind_accel_lib(lib: Any) -> None:
    for sym in _REQUIRED_PATCHDATA_SYMBOLS:
        if not hasattr(lib, sym):
            raise RuntimeError(f"poe2_accel missing symbol {sym!r} (rebuild poe2_accel.dll)")

    lib.poe2_patchdata_struct_sizes.argtypes = [POINTER(c_uint32)]
    lib.poe2_patchdata_struct_sizes.restype = c_int32

    got = (c_uint32 * 7)()
    if int(lib.poe2_patchdata_struct_sizes(got)) != 0:
        raise RuntimeError("poe2_patchdata_struct_sizes failed")
    expected = (
        sizeof(CPatchDataInfo),
        sizeof(CAffixInst),
        sizeof(CSkillLevelBonus),
        sizeof(CBuildItem),
        sizeof(CBuildReq),
        sizeof(CGpuBossProfile),
        sizeof(CBuildCalcOut),
    )
    if tuple(int(x) for x in got) != expected:
        raise RuntimeError(
            f"poe2_patchdata ABI struct size mismatch: dll={tuple(int(x) for x in got)} py={expected}"
        )

    lib.poe2_patchdata_load.argtypes = [c_char_p, c_size_t]
    lib.poe2_patchdata_load.restype = c_void_p

    lib.poe2_patchdata_free.argtypes = [c_void_p]
    lib.poe2_patchdata_free.restype = None

    lib.poe2_patchdata_info.argtypes = [c_void_p, POINTER(CPatchDataInfo)]
    lib.poe2_patchdata_info.restype = c_int32

    for fn_name in (
        "poe2_patchdata_lookup_gem",
        "poe2_patchdata_lookup_unique",
        "poe2_patchdata_lookup_base",
        "poe2_patchdata_lookup_affix_id",
        "poe2_patchdata_lookup_cond",
        "poe2_patchdata_lookup_mult",
        "poe2_patchdata_lookup_stat",
        "poe2_patchdata_lookup_node_by_name",
        "poe2_patchdata_lookup_minion",
    ):
        fn = getattr(lib, fn_name)
        fn.argtypes = [c_void_p, c_char_p, c_size_t]
        fn.restype = c_int32

    lib.poe2_patchdata_lookup_rune.argtypes = [c_void_p, c_char_p, c_size_t, c_char_p, c_size_t]
    lib.poe2_patchdata_lookup_rune.restype = c_int32

    lib.poe2_patchdata_lookup_affix_template.argtypes = [c_void_p, c_char_p, c_size_t, c_uint8]
    lib.poe2_patchdata_lookup_affix_template.restype = c_int32

    lib.poe2_patchdata_assemble_and_calc_batch.argtypes = [
        c_void_p,
        POINTER(CBuildReq),
        c_uint32,
        POINTER(c_uint32),
        c_uint32,
        POINTER(c_uint32),
        POINTER(c_uint8),
        c_uint32,
        POINTER(CBuildItem),
        c_uint32,
        POINTER(CAffixInst),
        c_uint32,
        POINTER(c_uint32),
        c_uint32,
        POINTER(CSkillLevelBonus),
        c_uint32,
        POINTER(c_uint32),
        c_uint32,
        POINTER(c_uint32),
        c_uint32,
        POINTER(c_uint32),
        c_uint32,
        POINTER(c_uint32),
        POINTER(c_double),
        c_uint32,
        POINTER(CExtraSkillGroup),
        c_uint32,
        POINTER(CGpuBossProfile),
        c_uint32,
        POINTER(CBuildCalcOut),
        POINTER(c_float),
    ]
    lib.poe2_patchdata_assemble_and_calc_batch.restype = c_int32


def _load_accel_lib() -> Any | None:
    if not _HAS_CTYPES:
        return None
    if _ACCEL_CACHE["loaded"]:
        return _ACCEL_CACHE["lib"]
    with _ACCEL_LOCK:
        if _ACCEL_CACHE["loaded"]:
            return _ACCEL_CACHE["lib"]
        last_err: str | None = None
        for cand in _accel_library_candidates():
            if not cand.is_file():
                continue
            try:
                lib = ctypes.CDLL(str(cand))
                _bind_accel_lib(lib)
                _ACCEL_CACHE.update({"loaded": True, "lib": lib, "path": str(cand), "error": None})
                return lib
            except Exception as exc:
                last_err = f"{cand}: {exc}"
        _ACCEL_CACHE.update(
            {
                "loaded": True,
                "lib": None,
                "path": None,
                "error": last_err or "poe2_accel shared library not found",
            }
        )
        return None


def is_native_available() -> bool:
    """Return True when `poe2_accel` with Phase 6A `poe2_patchdata_*` symbols is loaded."""
    return _load_accel_lib() is not None


def dump_patch_data(
    out_path: Path | str = DEFAULT_PATCH_DATA_PATH,
    *,
    pob_root: Path | str | None = None,
    lua_script: Path | str = _LUA_DUMPER_PATH,
) -> dict[str, Any]:
    """Run standalone `lua/dump_patch_data.lua` once per patch to emit `poe2_patch_data.bin`."""
    scripts_dir = _PROJECT_ROOT / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import dump_patch_data as _dumper  # type: ignore[import-not-found]

    return _dumper.dump_patch_data_bin(
        out_path=Path(out_path),
        pob_root=Path(pob_root) if pob_root is not None else POB_ROOT,
        lua_script=Path(lua_script),
    )


def normalize_mod_template(line: str) -> str:
    """Normalize a PoE2 mod line into its `#` template matching `lua/dump_patch_data.lua`."""
    s = line.replace("\n", " ").strip()
    s = _RANGE_RE.sub("#", s)
    s = _NUM_RE.sub("#", s)
    s = _WS_RE.sub(" ", s).strip()
    return s.lower()


def _extract_numbers(line: str) -> list[float]:
    vals: list[float] = []
    for m in _NUM_RE.finditer(line):
        try:
            vals.append(float(m.group(0)))
        except ValueError:
            pass
    return vals


class PatchData:
    """In-memory handle for `poe2_patch_data.bin` backed by Rust `poe2_patchdata::PatchData`."""

    def __init__(self, raw_bytes: bytes, *, source_path: Path | None = None) -> None:
        lib = _load_accel_lib()
        if lib is None:
            raise RuntimeError(f"poe2_accel patchdata backend unavailable: {_ACCEL_CACHE.get('error')}")
        if not raw_bytes:
            raise ValueError("poe2_patch_data.bin bytes cannot be empty")
        ptr = lib.poe2_patchdata_load(raw_bytes, len(raw_bytes))
        if not ptr:
            raise ValueError("poe2_patchdata_load failed (corrupt or incompatible POE2PD01 binary)")
        self._lib = lib
        self._ptr = int(ptr)
        self._closed = False
        self.source_path = source_path
        self.byte_size = len(raw_bytes)
        self._cache_gem: dict[str, int] = {}
        self._cache_unique: dict[str, int] = {}
        self._cache_base: dict[str, int] = {}
        self._cache_rune: dict[tuple[str, str], int] = {}
        self._cache_affix_id: dict[str, int] = {}
        self._cache_affix_tmpl: dict[tuple[str, int], int] = {}
        self._cache_cond: dict[str, int] = {}
        self._cache_mult: dict[str, int] = {}
        self._cache_stat: dict[str, int] = {}
        self._cache_node_name: dict[str, int] = {}
        self._cache_minion: dict[str, int] = {}
        self._info = self._query_info()

    @classmethod
    def from_file(cls, path: Path | str = DEFAULT_PATCH_DATA_PATH) -> "PatchData":
        p = Path(path).resolve()
        return cls(p.read_bytes(), source_path=p)

    @classmethod
    def from_bytes(cls, raw_bytes: bytes) -> "PatchData":
        return cls(raw_bytes, source_path=None)

    def __enter__(self) -> "PatchData":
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
            lib.poe2_patchdata_free(c_void_p(ptr))

    def _handle(self) -> c_void_p:
        if self._closed or not self._ptr:
            raise RuntimeError("PatchData handle is closed")
        return c_void_p(self._ptr)

    def _query_info(self) -> PatchDataInfo:
        ci = CPatchDataInfo()
        rc = int(self._lib.poe2_patchdata_info(self._handle(), byref(ci)))
        if rc != 0:
            raise RuntimeError(f"poe2_patchdata_info failed ({rc})")
        return PatchDataInfo(
            version=int(ci.version),
            tree_hash=int(ci.tree_hash),
            pob_commit_hash=int(ci.pob_commit_hash),
            tree_version=bytes(ci.tree_version).split(b"\x00", 1)[0].decode("utf-8", "replace"),
            pob_version=bytes(ci.pob_version).split(b"\x00", 1)[0].decode("utf-8", "replace"),
            num_strings=int(ci.num_strings),
            num_stats=int(ci.num_stats),
            num_conds=int(ci.num_conds),
            num_mults=int(ci.num_mults),
            num_mods=int(ci.num_mods),
            num_tags=int(ci.num_tags),
            num_classes=int(ci.num_classes),
            num_nodes=int(ci.num_nodes),
            num_gems=int(ci.num_gems),
            num_gem_levels=int(ci.num_gem_levels),
            num_bases=int(ci.num_bases),
            num_uniques=int(ci.num_uniques),
            num_runes=int(ci.num_runes),
            num_affixes=int(ci.num_affixes),
            num_skill_level_bonuses=int(ci.num_skill_level_bonuses),
            num_minions=int(ci.num_minions),
        )

    @property
    def info(self) -> PatchDataInfo:
        return self._info

    def lookup_gem(self, key: str) -> int:
        k = key.strip()
        if not k:
            return -1
        hit = self._cache_gem.get(k)
        if hit is not None:
            return hit
        b = k.encode("utf-8")
        res = int(self._lib.poe2_patchdata_lookup_gem(self._handle(), b, len(b)))
        self._cache_gem[k] = res
        return res

    def lookup_minion(self, key: str) -> int:
        k = key.strip()
        if not k:
            return -1
        hit = self._cache_minion.get(k)
        if hit is not None:
            return hit
        b = k.encode("utf-8")
        res = int(self._lib.poe2_patchdata_lookup_minion(self._handle(), b, len(b)))
        self._cache_minion[k] = res
        return res

    def lookup_unique(self, name: str) -> int:
        k = name.strip()
        if not k:
            return -1
        hit = self._cache_unique.get(k)
        if hit is not None:
            return hit
        b = k.encode("utf-8")
        res = int(self._lib.poe2_patchdata_lookup_unique(self._handle(), b, len(b)))
        self._cache_unique[k] = res
        return res

    def lookup_base(self, name: str) -> int:
        k = name.strip()
        if not k:
            return -1
        hit = self._cache_base.get(k)
        if hit is not None:
            return hit
        b = k.encode("utf-8")
        res = int(self._lib.poe2_patchdata_lookup_base(self._handle(), b, len(b)))
        self._cache_base[k] = res
        return res

    def lookup_rune(self, name: str, slot_cat: str = "") -> int:
        key = (name.strip(), slot_cat.strip().lower())
        if not key[0]:
            return -1
        hit = self._cache_rune.get(key)
        if hit is not None:
            return hit
        nb = key[0].encode("utf-8")
        sb = key[1].encode("utf-8")
        res = int(self._lib.poe2_patchdata_lookup_rune(self._handle(), nb, len(nb), sb, len(sb)))
        self._cache_rune[key] = res
        return res

    def lookup_affix_id(self, affix_id: str) -> int:
        k = affix_id.strip()
        if not k:
            return -1
        hit = self._cache_affix_id.get(k)
        if hit is not None:
            return hit
        b = k.encode("utf-8")
        res = int(self._lib.poe2_patchdata_lookup_affix_id(self._handle(), b, len(b)))
        self._cache_affix_id[k] = res
        return res

    def lookup_affix_template(self, template: str, slot_hint: int = 0) -> int:
        key = (template, int(slot_hint))
        if not template:
            return -1
        hit = self._cache_affix_tmpl.get(key)
        if hit is not None:
            return hit
        b = template.encode("utf-8")
        res = int(
            self._lib.poe2_patchdata_lookup_affix_template(
                self._handle(), b, len(b), c_uint8(int(slot_hint))
            )
        )
        self._cache_affix_tmpl[key] = res
        return res

    def lookup_cond(self, name: str) -> int:
        k = name.strip()
        if not k:
            return -1
        hit = self._cache_cond.get(k)
        if hit is not None:
            return hit
        b = k.encode("utf-8")
        res = int(self._lib.poe2_patchdata_lookup_cond(self._handle(), b, len(b)))
        self._cache_cond[k] = res
        return res

    def lookup_mult(self, name: str) -> int:
        k = name.strip()
        if not k:
            return -1
        hit = self._cache_mult.get(k)
        if hit is not None:
            return hit
        b = k.encode("utf-8")
        res = int(self._lib.poe2_patchdata_lookup_mult(self._handle(), b, len(b)))
        self._cache_mult[k] = res
        return res

    def lookup_stat(self, name: str) -> int:
        k = name.strip()
        if not k:
            return -1
        hit = self._cache_stat.get(k)
        if hit is not None:
            return hit
        b = k.encode("utf-8")
        res = int(self._lib.poe2_patchdata_lookup_stat(self._handle(), b, len(b)))
        self._cache_stat[k] = res
        return res

    def lookup_node_by_name(self, name: str) -> int:
        k = name.strip()
        if not k:
            return -1
        hit = self._cache_node_name.get(k)
        if hit is not None:
            return hit
        b = k.encode("utf-8")
        res = int(self._lib.poe2_patchdata_lookup_node_by_name(self._handle(), b, len(b)))
        self._cache_node_name[k] = res
        return res


def load_patch_data(
    path: Path | str = DEFAULT_PATCH_DATA_PATH,
    *,
    auto_dump: bool = False,
    pob_root: Path | str | None = None,
) -> PatchData:
    """Load `poe2_patch_data.bin` into a Rust `PatchData` handle (optionally dumping if missing)."""
    p = Path(path).resolve()
    if not p.is_file():
        if auto_dump:
            dump_patch_data(p, pob_root=pob_root)
        else:
            raise FileNotFoundError(
                f"Patch data binary not found: {p}. Run `python scripts/dump_patch_data.py` first."
            )
    return PatchData.from_file(p)


def _parse_raw_item(
    patch_data: PatchData,
    slot_name: str,
    raw_text: str,
    anoint_nodes_out: list[int] | None = None,
) -> CompiledItem | None:
    """Convert PoB2 item raw text into a zero-Lua `CompiledItem` (0 Lua calls!)."""
    slot_low = slot_name.strip().lower()
    slot_code = SLOT_NAME_TO_CODE.get(slot_low, 0)
    if slot_code == 0:
        if "jewel" in slot_low:
            slot_code = 12
        else:
            return None

    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    if not lines:
        return None

    rarity = "RARE"
    start_idx = 0
    if lines[0].lower().startswith("rarity:"):
        rarity = lines[0].split(":", 1)[1].strip().upper()
        start_idx = 1

    title_line = lines[start_idx] if start_idx < len(lines) else ""
    base_line = lines[start_idx + 1] if (start_idx + 1) < len(lines) else title_line
    mod_start_idx = start_idx + (2 if rarity in ("RARE", "UNIQUE", "RELIC") else 1)

    quality = 20
    rune_names: list[str] = []
    mod_lines: list[str] = []
    for ln in lines[mod_start_idx:]:
        low = ln.lower()
        if low.startswith("quality:"):
            nums = _extract_numbers(ln)
            if nums:
                quality = max(0, min(30, int(round(nums[0]))))
        elif low.startswith("rune:"):
            rn = ln.split(":", 1)[1].strip()
            if rn and rn.lower() != "none":
                rune_names.append(rn)
        elif (
            low.startswith("sockets:")
            or low.startswith("implicits:")
            or low.startswith("item level:")
            or low.startswith("levelreq:")
            or low.startswith("unique id:")
            or low.startswith("variant:")
            or low.startswith("selected variant:")
            or low.startswith("league:")
            or low.startswith("source:")
            or low.startswith("crafted:")
            or low.startswith("corrupted")
            or low.startswith("mirrored")
            or low.startswith("prefix:")
            or low.startswith("suffix:")
            or low.startswith("armour:")
            or low.startswith("evasion:")
            or low.startswith("energy shield:")
            or low.startswith("armourbasepercentile:")
            or low.startswith("evasionbasepercentile:")
            or low.startswith("energyshieldbasepercentile:")
            or low.startswith("radius:")
        ):
            continue
        else:
            # Strip PoB inline tags like `{tags:...}`, `{range:...}`, `{crafted}`
            clean = re.sub(r"\{[^}]*\}", "", ln).strip()
            if clean:
                if clean.lower().startswith("allocates ") and anoint_nodes_out is not None:
                    aname = clean[len("allocates "):].strip()
                    nid = patch_data.lookup_node_by_name(aname)
                    if nid >= 0:
                        anoint_nodes_out.append(nid)
                else:
                    mod_lines.append(clean)

    rune_cat = SLOT_CODE_TO_RUNE_CAT.get(slot_code, "armour")
    base_low = base_line.lower()
    if slot_code == 1:
        rune_cat = "sceptre" if "sceptre" in base_low else ("wand" if "wand" in base_low else ("staff" if "staff" in base_low and "quarterstaff" not in base_low else "weapon"))
    elif slot_code == 2:
        if any(k in base_low for k in ("shield", "buckler", "targe", "crest", "tower", "focus", "quiver")):
            rune_cat = "armour"
        elif "sceptre" in base_low:
            rune_cat = "sceptre"
        elif "wand" in base_low:
            rune_cat = "wand"
        else:
            rune_cat = "weapon"

    resolved_runes: list[int] = []
    for rn in rune_names:
        ridx = patch_data.lookup_rune(rn, rune_cat)
        if ridx < 0 and rune_cat in ("sceptre", "wand", "staff"):
            ridx = patch_data.lookup_rune(rn, "caster")
        if ridx < 0 and rune_cat != "weapon":
            ridx = patch_data.lookup_rune(rn, "weapon")
        if ridx >= 0:
            resolved_runes.append(ridx)

    if rarity in ("UNIQUE", "RELIC"):
        uidx = patch_data.lookup_unique(title_line)
        if uidx < 0 and base_line:
            uidx = patch_data.lookup_unique(f"{title_line}, {base_line}")
        if uidx >= 0:
            return CompiledItem(
                slot=slot_code,
                quality=quality,
                unique_idx=uidx,
                base_idx=0xFFFFFFFF,
                runes=resolved_runes,
            )

    # Crafted Rare / Magic / Normal (or fallback unique)
    bidx = patch_data.lookup_base(base_line)
    if bidx < 0:
        bidx = patch_data.lookup_base(title_line)
    if bidx < 0:
        return None

    slot_hint = 1 if slot_code == 1 else (2 if slot_code in (2, 3, 4, 5, 6) else 0)
    affixes: list[tuple[int, int, float, float]] = []
    for ln in mod_lines:
        tmpl = normalize_mod_template(ln)
        aidx = patch_data.lookup_affix_template(tmpl, slot_hint)
        if aidx < 0 and slot_hint != 0:
            aidx = patch_data.lookup_affix_template(tmpl, 0)
        if aidx >= 0:
            nums = _extract_numbers(ln)
            if len(nums) >= 2:
                affixes.append((aidx, 2, nums[0], nums[1]))
            elif len(nums) == 1:
                affixes.append((aidx, 1, nums[0], 0.0))
            else:
                affixes.append((aidx, 0, 0.0, 0.0))

    return CompiledItem(
        slot=slot_code,
        quality=quality,
        unique_idx=0xFFFFFFFF,
        base_idx=bidx,
        affixes=affixes,
        runes=resolved_runes,
    )


def compile_build_spec(
    patch_data: PatchData,
    spec: Mapping[str, Any] | CompiledBuildSpec,
    *,
    label: str = "",
) -> CompiledBuildSpec:
    """Convert a PoB2 `priced_spec` dict (or structured build dict) into a `CompiledBuildSpec`."""
    if isinstance(spec, CompiledBuildSpec):
        return spec

    # Unwrap `{"spec": ..., "label": ...}` wrapper if provided
    if "spec" in spec and isinstance(spec["spec"], Mapping):
        inner = spec["spec"]
        label = label or str(spec.get("label") or "")
    else:
        inner = spec
        label = label or str(spec.get("label") or "")

    class_id = int(inner.get("classId", inner.get("class_id", 9)) or 9)
    char_level = int(inner.get("level", inner.get("character_level", 95)) or 95)
    active_ws = int(inner.get("activeWeaponSet", 1) or 1)
    ws_map: dict[int, int] = {}
    for k, v in (inner.get("weaponSets") or {}).items():
        try:
            ws_map[int(k)] = int(v)
        except Exception:
            pass
    nodes = [
        int(n)
        for n in (inner.get("nodes") or ())
        if ws_map.get(int(n), 0) in (0, active_ws)
    ]

    attr_choices: list[tuple[int, int]] = []
    raw_attrs = inner.get("attributeChoices") or inner.get("attribute_choices") or {}
    if isinstance(raw_attrs, Mapping):
        for k, v in raw_attrs.items():
            nid = int(k)
            if ws_map.get(nid, 0) in (0, active_ws):
                attr_choices.append((nid, int(v)))
    elif isinstance(raw_attrs, Sequence):
        for pair in raw_attrs:
            nid = int(pair[0])
            if ws_map.get(nid, 0) in (0, active_ws):
                attr_choices.append((nid, int(pair[1])))

    # Skills: either PoB2 `skills` list + `mainSocketGroup` OR direct `main_gem` + `supports`
    main_gem_idx = -1
    main_gem_level = int(inner["main_gem_level"]) if inner.get("main_gem_level") is not None else 20
    main_gem_quality = int(inner["main_gem_quality"]) if inner.get("main_gem_quality") is not None else 20
    main_minion_idx = int(inner.get("main_minion_idx", 0xFFFFFFFF))
    if main_minion_idx == 0xFFFFFFFF and inner.get("main_minion"):
        mi = patch_data.lookup_minion(str(inner["main_minion"]))
        if mi >= 0:
            main_minion_idx = mi
    main_active_count = int(inner.get("main_active_count", 0) or 0)
    supports: list[int] = []
    extra_full_dps_groups: list[CompiledExtraSkillGroup] = []

    def _extract_group(grp: Mapping[str, Any]) -> tuple[int, int, int, list[int], int, int]:
        gems = grp.get("gems") or []
        active_pos = max(0, int(grp.get("mainActiveSkill", 1) or 1) - 1)
        g_idx = -1
        g_lvl = 20
        g_qual = 20
        g_sups: list[int] = []
        g_midx = 0xFFFFFFFF
        g_cnt = 0
        g_stage: tuple[int, float] | None = None
        if gems:
            ap = min(active_pos, len(gems) - 1)
            ag = gems[ap]
            for k in ("id", "name", "gemId", "gem_id"):
                val = ag.get(k)
                if val:
                    cand = patch_data.lookup_gem(str(val))
                    if cand >= 0:
                        g_idx = cand
                        break
            g_lvl = int(ag["level"]) if ag.get("level") is not None else 20
            g_qual = int(ag["quality"]) if ag.get("quality") is not None else 20
            if ag.get("count"):
                g_cnt = int(ag["count"])
            stg_val = ag.get("skillStageCount") or grp.get("skillStageCount")
            if stg_val is not None:
                try:
                    stg_f = float(stg_val)
                except (TypeError, ValueError):
                    stg_f = 0.0
                if stg_f > 0.0:
                    g_name = str(ag.get("name") or "").replace(" ", "")
                    if g_name:
                        sm_id = patch_data.lookup_mult(f"{g_name}Stage")
                        if sm_id >= 0:
                            g_stage = (sm_id, stg_f)
            for mk in ("skillMinion", "skill_minion", "minion", "minion_key"):
                mv = ag.get(mk) or grp.get(mk)
                if mv:
                    mi = patch_data.lookup_minion(str(mv))
                    g_midx = mi if mi >= 0 else (0xFFFFFFFF - 1)
                    break
            for gi, g in enumerate(gems):
                if gi == ap or not g.get("enabled", True):
                    continue
                for k in ("id", "name", "gemId", "gem_id"):
                    val = g.get(k)
                    if val:
                        sidx = patch_data.lookup_gem(str(val))
                        if sidx >= 0:
                            g_sups.append(sidx)
                            break
        return g_idx, g_lvl, g_qual, g_sups, g_midx, g_cnt, g_stage

    stage_mults: list[tuple[int, float]] = []
    if "main_gem_idx" in inner:
        main_gem_idx = int(inner["main_gem_idx"])
        supports = [int(s) for s in (inner.get("support_gem_idxs") or ())]
    elif "main_gem" in inner:
        main_gem_idx = patch_data.lookup_gem(str(inner["main_gem"]))
        for s in inner.get("supports") or ():
            sidx = s if isinstance(s, int) else patch_data.lookup_gem(str(s))
            if sidx >= 0:
                supports.append(sidx)
    else:
        skills_list = inner.get("skills") or []
        main_sg = int(inner.get("mainSocketGroup", inner.get("main_socket_group", 1)) or 1)
        main_idx0 = max(0, min(len(skills_list) - 1, main_sg - 1)) if skills_list else -1
        if main_idx0 >= 0 and isinstance(skills_list[main_idx0], Mapping):
            g_idx, g_lvl, g_qual, g_sups, g_midx, g_cnt, g_stg = _extract_group(skills_list[main_idx0])
            main_gem_idx = g_idx
            main_gem_level = g_lvl
            main_gem_quality = g_qual
            supports = g_sups
            if main_minion_idx == 0xFFFFFFFF and g_midx != 0xFFFFFFFF:
                main_minion_idx = g_midx
            if main_active_count == 0 and g_cnt > 0:
                main_active_count = g_cnt
            if g_stg is not None:
                stage_mults.append(g_stg)
        # Collect any additional `includeInFullDPS` / `include_in_full_dps` groups!
        for sgi, grp in enumerate(skills_list):
            if sgi == main_idx0 or not isinstance(grp, Mapping):
                continue
            if not grp.get("enabled", True):
                continue
            if not (grp.get("includeInFullDPS") or grp.get("include_in_full_dps")):
                continue
            eg_idx, eg_lvl, eg_qual, eg_sups, eg_midx, eg_cnt, eg_stg = _extract_group(grp)
            if eg_idx >= 0:
                if eg_stg is not None:
                    stage_mults.append(eg_stg)
                extra_full_dps_groups.append(
                    CompiledExtraSkillGroup(
                        gem_idx=eg_idx,
                        gem_level=eg_lvl,
                        gem_quality=eg_qual,
                        supports=eg_sups,
                        minion_idx=eg_midx,
                        active_count=eg_cnt,
                        unsupported_exotic=bool(grp.get("unsupported_exotic", False)),
                    )
                )

    for eg in inner.get("extra_full_dps_groups") or ():
        if isinstance(eg, CompiledExtraSkillGroup):
            extra_full_dps_groups.append(eg)
        elif isinstance(eg, Mapping):
            eg_idx = int(eg["gem_idx"]) if "gem_idx" in eg else patch_data.lookup_gem(str(eg.get("gem", "")))
            if eg_idx >= 0:
                eg_sups = [
                    s if isinstance(s, int) else patch_data.lookup_gem(str(s))
                    for s in (eg.get("supports") or ())
                ]
                eg_sups = [s for s in eg_sups if s >= 0]
                eg_midx = int(eg.get("minion_idx", 0xFFFFFFFF))
                if eg_midx == 0xFFFFFFFF and eg.get("minion"):
                    mi = patch_data.lookup_minion(str(eg["minion"]))
                    eg_midx = mi if mi >= 0 else (0xFFFFFFFF - 1)
                extra_full_dps_groups.append(
                    CompiledExtraSkillGroup(
                        gem_idx=eg_idx,
                        gem_level=int(eg["level"]) if eg.get("level") is not None else 20,
                        gem_quality=int(eg["quality"]) if eg.get("quality") is not None else 20,
                        supports=eg_sups,
                        minion_idx=eg_midx,
                        active_count=int(eg.get("active_count", 0) or 0),
                        unsupported_exotic=bool(eg.get("unsupported_exotic", False)),
                    )
                )

    if main_gem_idx < 0:
        main_gem_idx = max(0, patch_data.lookup_gem("Arc"))

    # Items
    compiled_items: list[CompiledItem] = []
    anoint_nodes: list[int] = []
    raw_items = inner.get("items") or []
    if isinstance(raw_items, Mapping):
        raw_items_iter = [{"slot": k, **v} if isinstance(v, Mapping) else {"slot": k, "raw": str(v)} for k, v in raw_items.items()]
    else:
        raw_items_iter = list(raw_items)

    for it in raw_items_iter:
        if isinstance(it, CompiledItem):
            compiled_items.append(it)
            continue
        if not isinstance(it, Mapping):
            continue
        if "unique_idx" in it or "base_idx" in it or "unique" in it or "base" in it:
            slot_val = it.get("slot", 0)
            slot_code = slot_val if isinstance(slot_val, int) else SLOT_NAME_TO_CODE.get(str(slot_val).lower(), 0)
            uidx = int(it["unique_idx"]) if "unique_idx" in it else (
                patch_data.lookup_unique(str(it["unique"])) if it.get("unique") else 0xFFFFFFFF
            )
            if uidx < 0:
                uidx = 0xFFFFFFFF
            bidx = int(it["base_idx"]) if "base_idx" in it else (
                patch_data.lookup_base(str(it["base"])) if it.get("base") else 0xFFFFFFFF
            )
            if bidx < 0:
                bidx = 0xFFFFFFFF
            affs: list[tuple[int, int, float, float]] = []
            for a in it.get("affixes") or ():
                if isinstance(a, tuple):
                    affs.append(a)
                elif isinstance(a, int):
                    affs.append((a, 0, 0.0, 0.0))
                elif isinstance(a, str):
                    ai = patch_data.lookup_affix_id(a)
                    if ai >= 0:
                        affs.append((ai, 0, 0.0, 0.0))
            runes_list: list[int] = []
            rcat = SLOT_CODE_TO_RUNE_CAT.get(slot_code, "armour")
            for r in it.get("runes") or ():
                ri = r if isinstance(r, int) else patch_data.lookup_rune(str(r), rcat)
                if ri >= 0:
                    runes_list.append(ri)
            slvls = [(int(x[0]), int(x[1])) for x in (it.get("extra_slvl") or ())]
            compiled_items.append(
                CompiledItem(
                    slot=slot_code,
                    quality=int(it.get("quality", 20)),
                    unique_idx=uidx,
                    base_idx=bidx,
                    affixes=affs,
                    runes=runes_list,
                    extra_slvl=slvls,
                )
            )
            continue

        slot_name = str(it.get("slot") or "")
        slot_low = slot_name.lower()
        if "flask" in slot_low or "charm" in slot_low:
            continue
        is_swap = "swap" in slot_low
        if active_ws == 1 and is_swap:
            continue
        if active_ws == 2 and slot_low in ("weapon 1", "weapon 2"):
            continue
        raw_txt = str(it.get("raw") or "")
        if not raw_txt:
            continue
        ci = _parse_raw_item(patch_data, slot_name, raw_txt, anoint_nodes)
        if ci is not None:
            compiled_items.append(ci)
    if anoint_nodes:
        existing = set(nodes)
        for anid in anoint_nodes:
            if anid not in existing:
                nodes.append(anid)
                existing.add(anid)

    # Config conditions & enemy settings
    cfg = inner.get("config") or {}
    enemy_level = int(cfg.get("enemyLevel", inner.get("enemy_level", 82)) or 82)
    boss_kind = str(cfg.get("enemyIsBoss", "Pinnacle") or "Pinnacle")
    enemy_is_pinnacle = bool(inner.get("enemy_is_pinnacle", boss_kind in ("Pinnacle", "Uber")))
    res_pen = float(cfg.get("resistancePenalty", inner.get("resistance_penalty", -60.0)))
    include_quests = bool(inner.get("include_default_quests", True))

    conds: list[int] = []
    econds: list[int] = []
    mults: list[tuple[int, float]] = list(stage_mults)
    for ck, cv in cfg.items():
        if not isinstance(ck, str):
            continue
        if cv is True and ck.startswith("condition"):
            cname = ck[len("condition"):]
            if cname.startswith("Enemy"):
                ec_id = patch_data.lookup_cond(cname[len("Enemy"):])
                if ec_id >= 0:
                    econds.append(ec_id)
                c_id = patch_data.lookup_cond(cname)
                if c_id >= 0:
                    conds.append(c_id)
            else:
                c_id = patch_data.lookup_cond(cname)
                if c_id >= 0:
                    conds.append(c_id)
        elif ck.startswith("multiplier") and isinstance(cv, (int, float)) and not isinstance(cv, bool) and float(cv) != 0.0:
            mname = ck[len("multiplier"):]
            m_id = patch_data.lookup_mult(mname)
            if m_id >= 0:
                mults.append((m_id, float(cv)))
    for c_item in inner.get("conditions") or ():
        cid = c_item if isinstance(c_item, int) else patch_data.lookup_cond(str(c_item))
        if cid >= 0:
            conds.append(cid)
    raw_mults = inner.get("multipliers") or ()
    if isinstance(raw_mults, Mapping):
        for mk, mv in raw_mults.items():
            mid = mk if isinstance(mk, int) else patch_data.lookup_mult(str(mk))
            if mid >= 0:
                mults.append((mid, float(mv)))
    else:
        for pair in raw_mults:
            mid = pair[0] if isinstance(pair[0], int) else patch_data.lookup_mult(str(pair[0]))
            if mid >= 0:
                mults.append((mid, float(pair[1])))

    return CompiledBuildSpec(
        class_id=class_id,
        character_level=char_level,
        main_gem_idx=main_gem_idx,
        main_gem_level=main_gem_level,
        main_gem_quality=main_gem_quality,
        main_minion_idx=main_minion_idx,
        main_active_count=main_active_count,
        extra_full_dps_groups=extra_full_dps_groups,
        nodes=nodes,
        attribute_choices=attr_choices,
        items=compiled_items,
        supports=supports,
        conditions=conds,
        enemy_conditions=econds,
        multipliers=mults,
        enemy_level=enemy_level,
        enemy_is_pinnacle=enemy_is_pinnacle,
        include_default_quests=include_quests,
        resistance_penalty=res_pen,
        label=label,
        raw_spec=inner if isinstance(inner, Mapping) else None,
    )


def _calc_out_to_dataclass(o: Any) -> PatchBuildCalc:
    bf = int(o.bool_flags)
    fire_mh = float(o.max_hit[3])
    cold_mh = float(o.max_hit[2])
    light_mh = float(o.max_hit[1])
    return PatchBuildCalc(
        ok=bool(int(o.ok) == 1),
        oracle_reasons=int(o.oracle_reasons),
        str_val=float(o.str_val),
        dex_val=float(o.dex_val),
        int_val=float(o.int_val),
        req_str=float(o.req_str),
        req_dex=float(o.req_dex),
        req_int=float(o.req_int),
        life=float(o.life),
        mana=float(o.mana),
        energy_shield=float(o.energy_shield),
        ward=float(o.ward),
        spirit=float(o.spirit),
        spirit_unreserved=float(o.spirit_unreserved),
        armour=float(o.armour),
        evasion=float(o.evasion),
        evade_chance=float(o.evade_chance),
        deflect_chance=float(o.deflect_chance),
        block_chance=float(o.block_chance),
        spell_block_chance=float(o.spell_block_chance),
        fire_res=float(o.resist[3]),
        cold_res=float(o.resist[2]),
        lightning_res=float(o.resist[1]),
        chaos_res=float(o.resist[4]),
        phys_max_hit=float(o.max_hit[0]),
        fire_max_hit=fire_mh,
        cold_max_hit=cold_mh,
        lightning_max_hit=light_mh,
        chaos_max_hit=float(o.max_hit[4]),
        min_ele_max_hit=min(fire_mh, cold_mh, light_mh),
        total_ehp=float(o.total_ehp),
        speed=float(o.speed),
        hit_speed=float(o.hit_speed),
        crit_chance=float(o.crit_chance),
        crit_multiplier=float(o.crit_multiplier),
        accuracy=float(o.accuracy),
        hit_chance=float(o.hit_chance),
        average_hit=float(o.average_hit),
        average_damage=float(o.average_damage),
        total_dps=float(o.total_dps),
        total_dot_dps=float(o.total_dot_dps),
        combined_dps=float(o.combined_dps),
        effective_dps=float(o.effective_dps),
        life_regen=float(o.life_regen),
        mana_regen=float(o.mana_regen),
        es_regen=float(o.es_regen),
        mana_cost=float(o.mana_cost),
        chaos_inoculation=bool(bf & (1 << 0)),
        blood_magic=bool(bf & (1 << 1)),
        iron_reflexes=bool(bf & (1 << 2)),
        mind_over_matter=bool(bf & (1 << 3)),
        needs_oracle=bool(bf & (1 << 4)),
        full_dps=float(o.full_dps),
        minion_life=float(o.minion_life),
        minion_active_count=int(o.minion_active_count),
    )


_AFF_ST = struct.Struct("<IB3xdd")
_SLVL_ST = struct.Struct("<IhH")
_ITEM_ST = struct.Struct("<BBHIIIIIIII")
_EGRP_ST = struct.Struct("<IBBHIIII")
_REQ_ST = struct.Struct("<IIIIdIBBHIIIIIIIIIIIIIIIIII")

if _HAS_CTYPES:
    assert _AFF_ST.size == sizeof(CAffixInst)
    assert _SLVL_ST.size == sizeof(CSkillLevelBonus)
    assert _ITEM_ST.size == sizeof(CBuildItem)
    assert _EGRP_ST.size == sizeof(CExtraSkillGroup)
    assert _REQ_ST.size == sizeof(CBuildReq)


def _pack_flat_batch(
    compiled: Sequence[CompiledBuildSpec],
) -> tuple[Any, ...]:
    n_reqs = len(compiled)
    total_items = 0
    total_affixes = 0
    total_slvls = 0
    total_egrps = 0
    for b in compiled:
        total_items += len(b.items)
        total_egrps += len(b.extra_full_dps_groups)
        for it in b.items:
            total_affixes += len(it.affixes)
            total_slvls += len(it.extra_slvl)

    reqs_buf = bytearray(n_reqs * _REQ_ST.size)
    items_buf = bytearray(total_items * _ITEM_ST.size)
    affixes_buf = bytearray(total_affixes * _AFF_ST.size)
    slvls_buf = bytearray(total_slvls * _SLVL_ST.size)
    egrps_buf = bytearray(total_egrps * _EGRP_ST.size)

    nodes_flat = array("I")
    attr_nids = array("I")
    attr_ch = bytearray()
    runes_flat = array("I")
    supports_flat = array("I")
    conds_flat = array("I")
    econds_flat = array("I")
    mult_ids = array("I")
    mult_vals = array("d")

    pack_req = _REQ_ST.pack_into
    pack_item = _ITEM_ST.pack_into
    pack_aff = _AFF_ST.pack_into
    pack_slvl = _SLVL_ST.pack_into
    pack_egrp = _EGRP_ST.pack_into
    req_sz = _REQ_ST.size
    item_sz = _ITEM_ST.size
    aff_sz = _AFF_ST.size
    slvl_sz = _SLVL_ST.size
    egrp_sz = _EGRP_ST.size

    item_idx = 0
    aff_idx = 0
    slvl_idx = 0
    egrp_idx = 0

    for bi, b in enumerate(compiled):
        n_start = len(nodes_flat)
        if b.nodes:
            nodes_flat.extend(b.nodes)
        a_start = len(attr_nids)
        if b.attribute_choices:
            for nid, ch in b.attribute_choices:
                attr_nids.append(nid)
                attr_ch.append(ch & 0xFF)
        i_start = item_idx
        for it in b.items:
            af_start = aff_idx
            for aidx, hv, v0, v1 in it.affixes:
                pack_aff(affixes_buf, aff_idx * aff_sz, aidx, hv, v0, v1)
                aff_idx += 1
            rn_start = len(runes_flat)
            if it.runes:
                runes_flat.extend(it.runes)
            sl_start = slvl_idx
            for tmask, delta in it.extra_slvl:
                pack_slvl(slvls_buf, slvl_idx * slvl_sz, tmask, delta, 0)
                slvl_idx += 1
            pack_item(
                items_buf,
                item_idx * item_sz,
                it.slot,
                it.quality,
                0,
                it.unique_idx,
                it.base_idx,
                af_start,
                aff_idx - af_start,
                rn_start,
                len(it.runes),
                sl_start,
                slvl_idx - sl_start,
            )
            item_idx += 1
        s_start = len(supports_flat)
        if b.supports:
            supports_flat.extend(b.supports)
        c_start = len(conds_flat)
        if b.conditions:
            conds_flat.extend(b.conditions)
        ec_start = len(econds_flat)
        if b.enemy_conditions:
            econds_flat.extend(b.enemy_conditions)
        m_start = len(mult_ids)
        if b.multipliers:
            for mid, mval in b.multipliers:
                mult_ids.append(mid)
                mult_vals.append(mval)
        eg_start = egrp_idx
        for eg in b.extra_full_dps_groups:
            egs_start = len(supports_flat)
            if eg.supports:
                supports_flat.extend(eg.supports)
            pack_egrp(
                egrps_buf,
                egrp_idx * egrp_sz,
                eg.gem_idx,
                eg.gem_level,
                eg.gem_quality,
                1 if eg.unsupported_exotic else 0,
                eg.minion_idx,
                eg.active_count,
                egs_start,
                len(eg.supports),
            )
            egrp_idx += 1

        flags = (1 if b.enemy_is_pinnacle else 0) | (2 if b.include_default_quests else 0)
        pack_req(
            reqs_buf,
            bi * req_sz,
            b.class_id,
            b.character_level,
            b.enemy_level,
            flags,
            b.resistance_penalty,
            b.main_gem_idx,
            b.main_gem_level,
            b.main_gem_quality,
            0,
            n_start,
            len(b.nodes),
            a_start,
            len(b.attribute_choices),
            i_start,
            item_idx - i_start,
            s_start,
            len(b.supports),
            c_start,
            len(b.conditions),
            ec_start,
            len(b.enemy_conditions),
            m_start,
            len(b.multipliers),
            b.main_minion_idx,
            b.main_active_count,
            eg_start,
            egrp_idx - eg_start,
        )

    keepalive = (
        reqs_buf,
        items_buf,
        affixes_buf,
        slvls_buf,
        egrps_buf,
        nodes_flat,
        attr_nids,
        attr_ch,
        runes_flat,
        supports_flat,
        conds_flat,
        econds_flat,
        mult_ids,
        mult_vals,
    )
    return (
        (CBuildReq * n_reqs).from_buffer(reqs_buf),
        (c_uint32 * len(nodes_flat)).from_buffer(nodes_flat) if nodes_flat else None,
        len(nodes_flat),
        (c_uint32 * len(attr_nids)).from_buffer(attr_nids) if attr_nids else None,
        (c_uint8 * len(attr_ch)).from_buffer(attr_ch) if attr_ch else None,
        len(attr_nids),
        (CBuildItem * item_idx).from_buffer(items_buf) if item_idx else None,
        item_idx,
        (CAffixInst * aff_idx).from_buffer(affixes_buf) if aff_idx else None,
        aff_idx,
        (c_uint32 * len(runes_flat)).from_buffer(runes_flat) if runes_flat else None,
        len(runes_flat),
        (CSkillLevelBonus * slvl_idx).from_buffer(slvls_buf) if slvl_idx else None,
        slvl_idx,
        (c_uint32 * len(supports_flat)).from_buffer(supports_flat) if supports_flat else None,
        len(supports_flat),
        (c_uint32 * len(conds_flat)).from_buffer(conds_flat) if conds_flat else None,
        len(conds_flat),
        (c_uint32 * len(econds_flat)).from_buffer(econds_flat) if econds_flat else None,
        len(econds_flat),
        (c_uint32 * len(mult_ids)).from_buffer(mult_ids) if mult_ids else None,
        (c_double * len(mult_vals)).from_buffer(mult_vals) if mult_vals else None,
        len(mult_ids),
        (CExtraSkillGroup * egrp_idx).from_buffer(egrps_buf) if egrp_idx else None,
        egrp_idx,
        keepalive,
    )


def assemble_and_eval_batch(
    patch_data: PatchData,
    build_specs: Sequence[Mapping[str, Any] | CompiledBuildSpec],
    *,
    n_threads: int = 0,
    boss_profile: BossProfile | None = None,
    return_gpu_params: bool = False,
) -> tuple[list[PatchBuildCalc], dict[str, float]] | tuple[list[PatchBuildCalc], Any, dict[str, float]]:
    """Batch-assemble and evaluate N builds completely in Rust with ZERO Lua calls."""
    n = len(build_specs)
    if n == 0:
        empty_t = {"compile_ms": 0.0, "assemble_calc_ms": 0.0, "us_per_build": 0.0}
        return ([], None, empty_t) if return_gpu_params else ([], empty_t)

    t0 = time.perf_counter()
    compiled = [
        compile_build_spec(patch_data, spec, label=f"build_{i}")
        for i, spec in enumerate(build_specs)
    ]
    packed = _pack_flat_batch(compiled)
    t_compile = (time.perf_counter() - t0) * 1000.0

    bp = boss_profile or BossProfile()
    c_boss = CGpuBossProfile(
        boss_hp=bp.boss_hp,
        timeout_s=bp.timeout_s,
        dt=bp.dt,
        boss_hit_interval=bp.boss_hit_interval,
        boss_slam_interval=bp.boss_slam_interval,
        hit_phys=bp.hit_phys,
        hit_ele=bp.hit_ele,
        hit_chaos=bp.hit_chaos,
        slam_phys=bp.slam_phys,
        slam_ele=bp.slam_ele,
        slam_chaos=bp.slam_chaos,
        slam_dodge_p=bp.slam_dodge_p,
    )
    out_arr = (CBuildCalcOut * n)()
    gpu_buf = (_gm.GpuCombatBuildParams * n)() if return_gpu_params else None
    gpu_f32_ptr = cast(gpu_buf, POINTER(c_float)) if gpu_buf is not None else None

    t1 = time.perf_counter()
    rc = int(
        patch_data._lib.poe2_patchdata_assemble_and_calc_batch(
            patch_data._handle(),
            packed[0],
            n,
            packed[1],
            packed[2],
            packed[3],
            packed[4],
            packed[5],
            packed[6],
            packed[7],
            packed[8],
            packed[9],
            packed[10],
            packed[11],
            packed[12],
            packed[13],
            packed[14],
            packed[15],
            packed[16],
            packed[17],
            packed[18],
            packed[19],
            packed[20],
            packed[21],
            packed[22],
            packed[23],
            packed[24],
            byref(c_boss),
            int(n_threads),
            out_arr,
            gpu_f32_ptr,
        )
    )
    t_eval_ms = (time.perf_counter() - t1) * 1000.0
    if rc < 0:
        raise RuntimeError(f"poe2_patchdata_assemble_and_calc_batch failed ({rc})")

    calcs = [_calc_out_to_dataclass(out_arr[i]) for i in range(n)]
    timing = {
        "compile_ms": t_compile,
        "assemble_calc_ms": t_eval_ms,
        "us_per_build": (t_eval_ms * 1000.0) / n,
    }
    if return_gpu_params:
        return calcs, gpu_buf, timing
    return calcs, timing


def _certify_finalist_live(
    rank: int,
    cand: MegabatchRankedCandidate,
    pob_spec: Mapping[str, Any],
    worker: Any,
    gd: Any,
    *,
    boss_runs: int,
    map_runs: int,
    seed: int,
) -> _gm.CertifiedFinalist:
    from poe2_engine import sim as _sim
    from poe2_engine.pob_runtime import EvaluationResult

    eval_payload = dict(pob_spec)
    eval_payload["includeExports"] = True
    ev = worker.evaluate_spec(eval_payload)
    if not ev.ok:
        return _gm.CertifiedFinalist(
            index=cand.index,
            label=cand.label,
            screen_rank=rank,
            screen_score=cand.screen_score,
            screen_backend=cand.screen_backend,
            certified_ok=False,
            error=ev.error or "PoB2 Preview evaluation failed",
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

    gem = None
    if gd is not None and ev.main_skill_name:
        try:
            gem = gd.find_gem(ev.main_skill_name)
        except Exception:
            gem = None

    pinnacle = _sim.simulate_pinnacle_suite(
        ev.stats,
        runs=max(1, int(boss_runs)),
        seed=int(seed) + rank * 1009,
        main_gem=gem,
    )
    map_score: float | None = None
    maps_per_hour: float | None = None
    if map_runs > 0:
        mres = _sim.simulate_map_suite(
            ev.stats,
            main_gem=gem,
            runs=int(map_runs),
            seed=int(seed) + rank * 2027,
            boss_stats=ev.stats,
        )
        map_score = float(getattr(mres, "map_score", 0.0))
        maps_per_hour = float(getattr(mres, "maps_per_hour", 0.0))

    xml_text = ev.pob_xml or ""
    xml_sha = hashlib.sha256(xml_text.encode("utf-8")).hexdigest() if xml_text else ""
    reimport_ok = False
    re_dps = 0.0
    re_ehp = 0.0
    dps_drift = 100.0
    ehp_drift = 100.0
    dropped_nodes: list[int] = []
    dropped_slots: list[str] = []
    disabled_slots: list[str] = list(ev.stats.disabled_item_slots)
    if xml_text:
        raw_reimport = worker.inspect_xml(xml_text)
        reimport_ev = EvaluationResult.from_raw(raw_reimport)
        reimport_ok = bool(reimport_ev.ok)
        if reimport_ok:
            re_dps = float(reimport_ev.stats.effective_dps)
            re_ehp = float(reimport_ev.stats.total_ehp)
            dps_drift = abs(re_dps - ev.stats.effective_dps) / max(1.0, abs(re_dps)) * 100.0
            ehp_drift = abs(re_ehp - ev.stats.total_ehp) / max(1.0, abs(re_ehp)) * 100.0
            meta = raw_reimport.get("inspection") or {}
            dropped_nodes = [int(x) for x in (meta.get("droppedNodes") or ())]
            dropped_slots = [str(x) for x in (meta.get("droppedSlots") or ())]
            if meta.get("disabledItemSlots") is not None:
                disabled_slots = [str(x) for x in (meta.get("disabledItemSlots") or ())]

    drift_ok = reimport_ok and dps_drift <= 0.001 and ehp_drift <= 0.001
    return _gm.CertifiedFinalist(
        index=cand.index,
        label=cand.label,
        screen_rank=rank,
        screen_score=cand.screen_score,
        screen_backend=cand.screen_backend,
        certified_ok=True,
        error=None,
        certified_effective_dps=float(ev.stats.effective_dps),
        certified_total_ehp=float(ev.stats.total_ehp),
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
        reimport_ok=reimport_ok,
        reimport_effective_dps=re_dps,
        reimport_total_ehp=re_ehp,
        dps_drift_pct=dps_drift,
        ehp_drift_pct=ehp_drift,
        drift_ok=drift_ok,
        dropped_nodes=dropped_nodes,
        dropped_slots=dropped_slots,
        disabled_item_slots=disabled_slots,
    )


def gpu_megabatch_screen_builds(
    patch_data: PatchData,
    build_specs: Sequence[Mapping[str, Any] | CompiledBuildSpec],
    *,
    n_trials: int = 2040,
    seed: int = 50000,
    top_k: int = 10,
    n_threads: int = 0,
    boss_profile: BossProfile | None = None,
    session: _gm.GpuMegabatchSession | None = None,
    worker: Any | None = None,
    gd: Any | None = None,
    certify_top_k: int = 0,
    boss_runs: int = 60,
    map_runs: int = 0,
) -> MegabatchScreenResult:
    """Single-process ZERO-Lua Rust assembly + ONE-launch RTX 5070 Ti CUDA megabatch screener.

    1. Assembles & runs full `poe2_calcs` on all `N` builds across Rust worker threads (0 Lua!)
       and writes the contiguous `N x 160-byte` `GpuCombatBuildParams` buffer directly in Rust.
    2. Streams all `N` builds x `n_trials` fights in ONE single CUDA launch onto the RTX 5070 Ti
       via `poe2_gpu` (falling back cleanly to CPU FP64 when CUDA is unavailable).
    3. Ranks Top-K finalists (strictly screening-only!) and optionally certifies Top-`certify_top_k`
       against live PoB2 Preview (`worker.evaluate_spec(..., includeExports=True)` + XML reimport
       roundtrip with `0.000%` drift).
    """
    n = len(build_specs)
    bp = boss_profile or BossProfile()
    if n == 0:
        return MegabatchScreenResult(
            n_builds=0,
            n_trials=int(n_trials),
            total_fights=0,
            screening_backend="cpu-fp64",
            gpu_available=False,
            device={"available": False},
            compile_ms=0.0,
            assemble_calc_ms=0.0,
            us_per_build=0.0,
            gpu_kernel_ms=0.0,
            gpu_total_ms=0.0,
            total_wall_ms=0.0,
            builds_per_sec=0.0,
            fights_per_sec=0.0,
            ranked_top_k=[],
            all_calcs=[],
        )

    t_wall0 = time.perf_counter()
    t_comp0 = time.perf_counter()
    compiled = [
        compile_build_spec(patch_data, spec, label=f"candidate_{i}")
        for i, spec in enumerate(build_specs)
    ]
    packed = _pack_flat_batch(compiled)
    compile_ms = (time.perf_counter() - t_comp0) * 1000.0

    c_boss = CGpuBossProfile(
        boss_hp=bp.boss_hp,
        timeout_s=bp.timeout_s,
        dt=bp.dt,
        boss_hit_interval=bp.boss_hit_interval,
        boss_slam_interval=bp.boss_slam_interval,
        hit_phys=bp.hit_phys,
        hit_ele=bp.hit_ele,
        hit_chaos=bp.hit_chaos,
        slam_phys=bp.slam_phys,
        slam_ele=bp.slam_ele,
        slam_chaos=bp.slam_chaos,
        slam_dodge_p=bp.slam_dodge_p,
    )
    out_arr = (CBuildCalcOut * n)()
    gpu_params_arr = (_gm.GpuCombatBuildParams * n)()
    gpu_f32_ptr = cast(gpu_params_arr, POINTER(c_float))

    t_asm0 = time.perf_counter()
    rc = int(
        patch_data._lib.poe2_patchdata_assemble_and_calc_batch(
            patch_data._handle(),
            packed[0],
            n,
            packed[1],
            packed[2],
            packed[3],
            packed[4],
            packed[5],
            packed[6],
            packed[7],
            packed[8],
            packed[9],
            packed[10],
            packed[11],
            packed[12],
            packed[13],
            packed[14],
            packed[15],
            packed[16],
            packed[17],
            packed[18],
            packed[19],
            packed[20],
            packed[21],
            packed[22],
            packed[23],
            packed[24],
            byref(c_boss),
            int(n_threads),
            out_arr,
            gpu_f32_ptr,
        )
    )
    assemble_calc_ms = (time.perf_counter() - t_asm0) * 1000.0
    if rc < 0:
        raise RuntimeError(f"poe2_patchdata_assemble_and_calc_batch failed ({rc})")

    # Launch ONE single CUDA megabatch directly from the Rust-filled contiguous buffer!
    gpu_avail = _gm.is_available()
    dev_meta: dict[str, Any] = {"available": False}
    screening_backend = "cpu-fp64"
    gpu_kernel_ms = 0.0
    gpu_total_ms = 0.0
    summaries: list[dict[str, Any]]

    def _run_gpu_direct(sess: _gm.GpuMegabatchSession) -> tuple[list[dict[str, Any]], _gm.BatchTiming]:
        ptr = sess._check_open()
        c_out = (_gm.GpuCombatBuildSummary * n)()
        seed_lo, seed_hi = _gm._split_seed(int(seed))
        kms = c_float(0.0)
        tms = c_double(0.0)
        grc = int(
            sess._lib.poe2_gpu_session_mc_combat_megabatch_fp32(
                c_void_p(ptr),
                gpu_params_arr,
                c_out,
                n,
                int(n_trials),
                seed_lo,
                seed_hi,
                byref(kms),
                byref(tms),
            )
        )
        if grc != 0:
            raise RuntimeError(f"poe2_gpu_session_mc_combat_megabatch_fp32 failed ({grc})")
        return (
            [_gm._summary_to_dict(c_out[i], int(n_trials)) for i in range(n)],
            _gm.BatchTiming(kernel_ms=float(kms.value), total_ms=float(tms.value)),
        )

    if session is not None:
        dev_meta = session.device_info()
        summaries, gtiming = _run_gpu_direct(session)
        gpu_kernel_ms = gtiming.kernel_ms
        gpu_total_ms = gtiming.total_ms
        screening_backend = "gpu-megabatch"
        gpu_avail = True
    elif gpu_avail:
        with _gm.GpuMegabatchSession() as sess:
            dev_meta = sess.device_info()
            summaries, gtiming = _run_gpu_direct(sess)
            gpu_kernel_ms = gtiming.kernel_ms
            gpu_total_ms = gtiming.total_ms
        screening_backend = "gpu-megabatch"
    else:
        summaries, gtiming = _gm.mc_combat_screen_cpu_fp64(
            [gpu_params_arr[i] for i in range(n)],
            n_trials=int(n_trials),
            seed=int(seed),
        )
        gpu_kernel_ms = gtiming.kernel_ms
        gpu_total_ms = gtiming.total_ms

    total_wall_ms = (time.perf_counter() - t_wall0) * 1000.0
    calcs = [_calc_out_to_dataclass(out_arr[i]) for i in range(n)]

    scored: list[tuple[float, int, dict[str, Any]]] = []
    for i, sm in enumerate(summaries):
        sc = _gm._mc_screen_score(sm, bp.timeout_s)
        scored.append((sc, i, sm))
    scored.sort(key=lambda row: (-row[0], row[1]))

    k_limit = max(1, min(int(top_k), n))
    ranked_top_k: list[MegabatchRankedCandidate] = []
    for rank, (sc, idx, sm) in enumerate(scored[:k_limit], start=1):
        ranked_top_k.append(
            MegabatchRankedCandidate(
                index=idx,
                label=compiled[idx].label or f"candidate_{idx}",
                screen_rank=rank,
                screen_score=float(sc),
                screen_backend=screening_backend,
                screen_kill_rate=float(sm["kill_rate"]),
                screen_death_rate=float(sm["death_rate"]),
                screen_one_shot_rate=float(sm["one_shot_rate"]),
                screen_timeout_rate=float(sm["timeout_rate"]),
                screen_avg_ttk_s=float(sm["avg_ttk_s"]),
                screen_realized_dps=float(sm["avg_realized_dps"]),
                calc=calcs[idx],
            )
        )

    certified: list[_gm.CertifiedFinalist] = []
    max_dps_drift = 0.0
    max_ehp_drift = 0.0
    all_zero_drift = True
    if worker is not None and certify_top_k > 0:
        for cand in ranked_top_k[: int(certify_top_k)]:
            raw_spec = compiled[cand.index].raw_spec
            if raw_spec is None:
                continue
            fin = _certify_finalist_live(
                cand.screen_rank,
                cand,
                raw_spec,
                worker,
                gd,
                boss_runs=boss_runs,
                map_runs=map_runs,
                seed=seed,
            )
            certified.append(fin)
            max_dps_drift = max(max_dps_drift, fin.dps_drift_pct)
            max_ehp_drift = max(max_ehp_drift, fin.ehp_drift_pct)
            if not fin.drift_ok:
                all_zero_drift = False

    exec_s = max(1e-6, (assemble_calc_ms + gpu_total_ms) / 1000.0)
    total_fights = n * int(n_trials)
    return MegabatchScreenResult(
        n_builds=n,
        n_trials=int(n_trials),
        total_fights=total_fights,
        screening_backend=screening_backend,
        gpu_available=gpu_avail,
        device=dev_meta,
        compile_ms=compile_ms,
        assemble_calc_ms=assemble_calc_ms,
        us_per_build=(assemble_calc_ms * 1000.0) / n,
        gpu_kernel_ms=gpu_kernel_ms,
        gpu_total_ms=gpu_total_ms,
        total_wall_ms=total_wall_ms,
        builds_per_sec=n / exec_s,
        fights_per_sec=total_fights / exec_s,
        ranked_top_k=ranked_top_k,
        all_calcs=calcs,
        certified_finalists=certified,
        max_dps_drift_pct=max_dps_drift,
        max_ehp_drift_pct=max_ehp_drift,
        all_zero_drift=all_zero_drift,
    )


def build_verified_rules_config(experimental_rules: Any | None = None) -> Any:
    """Delegate to `native_accel.build_verified_rules_config` (`official_credit.py` source of truth)."""
    from poe2_engine import native_accel as _na

    return _na.build_verified_rules_config(experimental_rules=experimental_rules)


def eval_tier_b_batch(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
    """Delegate to `native_accel.eval_tier_b_batch` (parallel bit-exact Tier-B `poe2_sim`)."""
    from poe2_engine import native_accel as _na

    return _na.eval_tier_b_batch(*args, **kwargs)


def funnel_screen_and_rerank(
    patch_data: PatchData,
    base_spec: Any,
    candidates: list[dict[str, Any]],
    **kwargs: Any,
) -> dict[str, Any]:
    """Delegate to `native_accel.funnel_screen_and_rerank` (Zero-Lua Tier-A -> Tier-B Funnel)."""
    from poe2_engine import native_accel as _na

    return _na.funnel_screen_and_rerank(patch_data, base_spec, candidates, **kwargs)
