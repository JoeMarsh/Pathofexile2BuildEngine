"""Optional Rust native accelerator bindings (`poe2_accel.dll` / `.so` / `.dylib`).

Wraps the zero-dependency `#![no_std]` + `alloc` Rust core crates:
  - `poe2_graph`: flat-CSR passive tree solver (`exchange_path`, `exchange_main_set_path`, `solve_mwcs_steiner`)
  - `poe2_sim`: bit-exact CPython 3.12 MT19937, Kernel A/B/C, Philox4x32-10, parallel full-suite runners, SIMD batch
  - `poe2_moddb`: L1-resident incremental delta engine + `CompiledBuildDag` (AVX-512F / AVX2+FMA / scalar)

Safety & portability guarantees:
  - 100% safe to import on Pyodide / WASM / any machine without a compiled library (never raises on import).
  - Runtime CPUID dispatch inside one cross-machine binary (AVX-512F on Zen 5, AVX2 on older x64, scalar on ARM64).
  - Verifies ABI version and all C struct sizes on load; falls back cleanly to Python/LuaJIT on any mismatch.
  - Respects `POE2_USE_RUST_ACCEL`: `"0"` / `"false"` / `"off"` disables native acceleration; default `"auto"` enables when present.
"""

from __future__ import annotations

import os
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

try:
    import ctypes
    from ctypes import (
        POINTER,
        Structure,
        byref,
        c_char_p,
        c_double,
        c_int32,
        c_int64,
        c_size_t,
        c_uint8,
        c_uint16,
        c_uint32,
        c_uint64,
        c_void_p,
        sizeof,
    )
    _HAS_CTYPES = True
except Exception:  # pragma: no cover - Pyodide / restricted runtimes
    ctypes = None  # type: ignore[assignment]
    _HAS_CTYPES = False

EXPECTED_ABI_VERSION = 1

# Node flag bits mirroring `crates/poe2_graph/src/lib.rs`
FLAG_CLASS_START = 1 << 0
FLAG_KEYSTONE = 1 << 1
FLAG_MULTIPLE_CHOICE_OPTION = 1 << 2
FLAG_JEWEL_SOCKET = 1 << 3
FLAG_ATTRIBUTE = 1 << 4
FLAG_NOTABLE = 1 << 5
FLAG_CONTAIN_JEWEL_SOCKET = 1 << 6
FLAG_ASCENDANCY = 1 << 7
FLAG_TRUNK_PROTECTED = 1 << 8
FLAG_ALLOW_ATTR_BRIDGE = 1 << 9

# CPU feature bits mirroring `crates/poe2_sim/src/simd_batch.rs`
CPU_SSE41 = 1 << 0
CPU_AVX2 = 1 << 1
CPU_FMA = 1 << 2
CPU_AVX512F = 1 << 3
CPU_AVX512DQ = 1 << 4
CPU_AVX512BW = 1 << 5
CPU_AVX512VL = 1 << 6

SIMD_TIER_NAMES = {0: "scalar", 1: "avx2+fma", 2: "avx512f"}
DMG_ORDER = ("Physical", "Lightning", "Cold", "Fire", "Chaos")
ACTOR_CODE = {"self": 0, "player": 1, "enemy": 2, "parent": 3}

TAG_KIND_CODE = {
    "Condition": 0,
    "NotCondition": 1,
    "ActorCondition": 2,
    "Multiplier": 3,
    "MultiplierThreshold": 4,
    "PerStat": 5,
    "PercentStat": 6,
    "StatThreshold": 7,
    "SkillFlag": 8,
    "SkillType": 9,
    "ModFlagOr": 10,
    "KeywordFlagAnd": 11,
    "Limit": 12,
}

DAG_PARAM_COUNT = 16
DAG_OUT_COUNT = 6


def _env_mode() -> str:
    val = os.environ.get("POE2_USE_RUST_ACCEL", "auto").strip().lower()
    if val in ("0", "false", "no", "off"):
        return "off"
    if val in ("1", "true", "yes", "on"):
        return "on"
    return "auto"


def _library_candidates() -> tuple[Path, ...]:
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


if _HAS_CTYPES:

    class CMod(Structure):
        _fields_ = [
            ("value", c_double),
            ("flags", c_uint64),
            ("kw_flags", c_uint32),
            ("tag_off", c_uint32),
            ("source_id", c_uint32),
            ("stat_id", c_uint16),
            ("mod_type", c_uint8),
            ("tag_len", c_uint8),
        ]

    class CModTag(Structure):
        _fields_ = [
            ("kind", c_uint8),
            ("actor", c_uint8),
            ("neg", c_uint8),
            ("flag_a", c_uint8),
            ("stat_id", c_uint16),
            ("aux_u16", c_uint16),
            ("var", c_uint32),
            ("aux_u32", c_uint32),
            ("p0", c_double),
            ("p1", c_double),
            ("p2", c_double),
            ("flags_u64", c_uint64),
        ]

    class CSkillMeta(Structure):
        _fields_ = [
            ("main_socket_group", c_uint32),
            ("flags_bits", c_uint32),
            ("full_dps_groups", c_uint32),
            ("active_skill_count", c_uint32),
            ("mod_flags", c_uint64),
            ("kw_flags", c_uint32),
            ("_pad", c_uint32),
            ("base_min", c_double * 5),
            ("base_max", c_double * 5),
            ("summed_min", c_double * 5),
            ("summed_max", c_double * 5),
            ("hit_avg", c_double * 5),
            ("base_multiplier", c_double),
            ("damage_effectiveness", c_double),
            ("base_crit", c_double),
            ("crit_chance_cap", c_double),
            ("base_time", c_double),
            ("action_speed_mod", c_double),
            ("dps_multiplier", c_double),
            ("quantity_multiplier", c_double),
            ("cull_multiplier", c_double),
            ("reservation_dps_multiplier", c_double),
            ("enemy_evasion", c_double),
            ("enemy_accuracy", c_double),
            ("enemy_block_chance", c_double),
            ("enemy_level", c_double),
            ("convert", c_double * 25),
            ("remain", c_double * 5),
            ("gain", c_double * 25),
        ]

    class CBaseline(Structure):
        _fields_ = [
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
            ("gear_armour", c_double),
            ("gear_evasion", c_double),
            ("gear_es", c_double),
            ("gear_ward", c_double),
            ("block_chance", c_double),
            ("block_chance_max", c_double),
            ("spell_block_chance", c_double),
            ("spell_block_chance_max", c_double),
            ("evade_chance", c_double),
            ("melee_evade_chance", c_double),
            ("projectile_evade_chance", c_double),
            ("spell_evade_chance", c_double),
            ("spell_projectile_evade_chance", c_double),
            ("deflection_rating", c_double),
            ("deflect_chance", c_double),
            ("deflect_effect", c_double),
            ("resist", c_double * 5),
            ("resist_total", c_double * 5),
            ("resist_overcap", c_double * 5),
            ("resist_max", c_double * 5),
            ("total_ehp", c_double),
            ("max_hit", c_double * 5),
            ("total_hit_pool", c_double * 5),
            ("taken_hit", c_double * 5),
            ("enemy_damage", c_double * 5),
            ("enemy_damage_mult", c_double * 5),
            ("enemy_pen", c_double * 5),
            ("enemy_overwhelm", c_double * 5),
            ("after_reduction_taken_multi", c_double * 5),
            ("taken_flat", c_double * 5),
            ("es_bypass", c_double * 5),
            ("phys_damage_reduction_max", c_double),
            ("phys_flat_dr", c_double),
            ("armour_defense", c_double),
            ("damage_shift", c_double * 25),
            ("total_enemy_damage_in", c_double),
            ("configured_not_hit_chance", c_double),
            ("configured_damage_chance", c_double),
            ("number_of_damaging_hits", c_double),
            ("speed", c_double),
            ("hit_speed", c_double),
            ("crit_chance", c_double),
            ("crit_multiplier", c_double),
            ("accuracy", c_double),
            ("accuracy_hit_chance", c_double),
            ("hit_chance", c_double),
            ("average_hit", c_double),
            ("average_damage", c_double),
            ("total_dps", c_double),
            ("total_dot_dps", c_double),
            ("combined_dps", c_double),
            ("full_dps", c_double),
            ("minion_combined_dps", c_double),
            ("mana_regen_recovery", c_double),
            ("life_regen_recovery", c_double),
            ("es_regen_recovery", c_double),
            ("mana_cost", c_double),
            ("bool_flags", c_uint32),
            ("_pad", c_uint32),
        ]

    class CDeltaOut(Structure):
        _fields_ = [
            ("status", c_uint8),
            ("_pad", c_uint8 * 3),
            ("guard_reasons", c_uint32),
            ("metrics", c_double * 6),
            ("new_dps", c_double),
            ("new_ehp", c_double),
            ("new_phys_max_hit", c_double),
            ("new_ele_max_hit", c_double),
            ("new_chaos_max_hit", c_double),
            ("new_spirit", c_double),
            ("new_mana_regen", c_double),
            ("new_life", c_double),
            ("new_mana", c_double),
            ("new_es", c_double),
            ("new_armour", c_double),
            ("new_evasion", c_double),
            ("new_crit_chance", c_double),
            ("new_crit_multiplier", c_double),
            ("new_speed", c_double),
            ("new_hit_chance", c_double),
            ("new_resists", c_double * 5),
        ]

    class MapSuiteAggregateC(Structure):
        _fields_ = [
            ("completed_maps", c_int32),
            ("map_clears", c_int32),
            ("map_deaths", c_int32),
            ("first_attempt_clears", c_int32),
            ("boss_kills", c_int32),
            ("mana_starved_contacts", c_int32),
            ("first_failure_counts", c_int32 * 5),
            ("_pad", c_int32),
            ("total_travel_t", c_double),
            ("total_pack_t", c_double),
            ("total_portal_penalty_t", c_double),
            ("total_boss_elapsed_all", c_double),
            ("total_boss_kill_ttk", c_double),
            ("total_boss_dps", c_double),
        ]


def _bind_signatures(lib: Any) -> None:
    lib.poe2_accel_abi_version.restype = c_uint32
    lib.poe2_accel_cpu_features.restype = c_uint32
    lib.poe2_accel_set_threads.argtypes = [c_uint32]
    lib.poe2_accel_set_threads.restype = c_uint32
    lib.poe2_accel_get_threads.restype = c_uint32
    lib.poe2_accel_moddb_simd_tier.restype = c_uint8
    lib.poe2_accel_struct_sizes.argtypes = [POINTER(c_uint32)]
    lib.poe2_accel_struct_sizes.restype = c_int32

    # poe2_graph
    lib.poe2_graph_create.argtypes = [
        POINTER(c_uint32), c_uint32,
        POINTER(c_uint32), POINTER(c_uint32), c_uint32,
        POINTER(c_uint16), POINTER(c_uint8),
        POINTER(c_uint32), POINTER(c_uint32), c_uint32,
    ]
    lib.poe2_graph_create.restype = c_void_p
    lib.poe2_graph_free.argtypes = [c_void_p]
    lib.poe2_graph_len.argtypes = [c_void_p]
    lib.poe2_graph_len.restype = c_uint32
    lib.poe2_graph_bfs_distances_ids.argtypes = [
        c_void_p, POINTER(c_uint32), c_uint32, c_int32,
        POINTER(c_uint32), POINTER(c_int32), c_uint32, POINTER(c_uint32),
    ]
    lib.poe2_graph_bfs_distances_ids.restype = c_int32
    lib.poe2_graph_check_connectivity.argtypes = [
        c_void_p, POINTER(c_uint32), c_uint32,
        POINTER(c_uint32), POINTER(c_uint8), c_uint32, c_uint32,
        POINTER(c_uint8), POINTER(c_uint32), POINTER(c_uint32),
    ]
    lib.poe2_graph_check_connectivity.restype = c_int32
    lib.poe2_graph_exchange_path.argtypes = [
        c_void_p,
        POINTER(c_uint32), c_uint32,
        POINTER(c_uint32), c_uint32,
        c_uint32, c_uint32,
        POINTER(c_uint32), c_uint32,
        c_uint32, c_uint32, c_int32,
        POINTER(c_uint32), POINTER(c_double), c_uint32,
        POINTER(c_uint32), c_uint32, POINTER(c_uint32),
        POINTER(c_uint32), c_uint32, POINTER(c_uint32),
    ]
    lib.poe2_graph_exchange_path.restype = c_int32
    lib.poe2_graph_exchange_main_set_path.argtypes = [
        c_void_p,
        POINTER(c_uint32), c_uint32,
        POINTER(c_uint32), POINTER(c_uint8), c_uint32,
        c_uint32, c_uint32,
        POINTER(c_uint32), c_uint32,
        c_uint32, c_uint32, c_int32,
        POINTER(c_uint32), c_uint32, POINTER(c_uint32),
        POINTER(c_uint32), c_uint32, POINTER(c_uint32),
    ]
    lib.poe2_graph_exchange_main_set_path.restype = c_int32
    lib.poe2_graph_solve_mwcs_steiner.argtypes = [
        c_void_p, c_uint32, c_uint32,
        POINTER(c_uint32), POINTER(c_double), c_uint32,
        POINTER(c_uint32), c_uint32,
        c_uint32, c_uint32,
        POINTER(c_uint32), c_uint32,
        POINTER(c_uint32), c_uint32, POINTER(c_uint32), POINTER(c_double),
    ]
    lib.poe2_graph_solve_mwcs_steiner.restype = c_int32

    # poe2_sim
    lib.poe2_sim_philox_fill_f32.argtypes = [c_uint64, c_uint64, c_void_p, c_size_t]
    lib.poe2_sim_uses_to_kill.argtypes = [c_double, c_double, c_double, c_int32]
    lib.poe2_sim_uses_to_kill.restype = c_double
    lib.poe2_sim_whole_uses.argtypes = [
        c_double, c_double, c_double, c_double, c_double, c_int32, c_double, c_double, c_int32,
    ]
    lib.poe2_sim_whole_uses.restype = c_double
    lib.poe2_sim_hit_and_burn.argtypes = [
        c_double, c_double, c_double, c_double, POINTER(c_double), c_size_t,
        c_double, c_double, c_double, c_double, c_double, c_int32,
        POINTER(c_double), POINTER(c_double),
    ]
    lib.poe2_sim_hit_and_burn.restype = c_int32
    lib.poe2_sim_boss_trial_loop.argtypes = [c_void_p, c_void_p, c_void_p, c_void_p, c_void_p]
    lib.poe2_sim_boss_trial_loop.restype = c_int32
    lib.poe2_sim_map_run_packs_and_rares.argtypes = [c_void_p, c_void_p, c_int32, c_void_p, c_void_p]
    lib.poe2_sim_map_run_packs_and_rares.restype = c_int32
    lib.poe2_sim_boss_suite_batch.argtypes = [
        c_void_p, c_void_p, c_uint8, POINTER(c_int64), c_uint32, c_void_p, c_void_p, c_uint32,
    ]
    lib.poe2_sim_boss_suite_batch.restype = c_int32
    lib.poe2_sim_map_suite_batch.argtypes = [
        c_void_p, c_void_p, c_uint32, POINTER(c_uint32), c_void_p, c_void_p,
        POINTER(c_int64), c_uint32, c_void_p, c_void_p, c_uint32,
    ]
    lib.poe2_sim_map_suite_batch.restype = c_int32
    lib.poe2_sim_batch_mitigation_eval.argtypes = [POINTER(c_double), c_size_t, c_void_p, POINTER(c_double)]
    lib.poe2_sim_batch_mitigation_eval.restype = c_int32

    # poe2_moddb
    lib.poe2_moddb_snapshot_create.argtypes = [
        c_char_p,
        POINTER(CMod), c_uint32, POINTER(CModTag), c_uint32,
        POINTER(CMod), c_uint32, POINTER(CModTag), c_uint32,
        POINTER(CMod), c_uint32, POINTER(CModTag), c_uint32,
        POINTER(c_uint8), c_uint32,
        POINTER(c_uint8), c_uint32,
        POINTER(c_uint8), c_uint32,
        POINTER(c_uint16), c_uint32,
        POINTER(c_double), c_uint32,
        POINTER(c_double), c_uint32,
        POINTER(c_double), c_uint32,
        POINTER(c_double), c_uint32,
        POINTER(CSkillMeta), POINTER(CBaseline),
    ]
    lib.poe2_moddb_snapshot_create.restype = c_void_p
    lib.poe2_moddb_snapshot_free.argtypes = [c_void_p]
    lib.poe2_moddb_eval_deltas_batch.argtypes = [
        c_void_p,
        POINTER(CMod), c_uint32, POINTER(c_uint32),
        POINTER(CModTag), c_uint32, POINTER(c_uint32),
        POINTER(c_uint8), c_uint32,
        POINTER(CDeltaOut),
    ]
    lib.poe2_moddb_eval_deltas_batch.restype = c_int32
    lib.poe2_moddb_dag_eval_batch.argtypes = [c_void_p, POINTER(c_double), c_size_t, POINTER(c_double)]
    lib.poe2_moddb_dag_eval_batch.restype = c_int32
    lib.poe2_moddb_dag_eval_batch_parallel.argtypes = [c_void_p, POINTER(c_double), c_size_t, POINTER(c_double), c_uint32]
    lib.poe2_moddb_dag_eval_batch_parallel.restype = c_int32
    lib.poe2_moddb_dag_op_count.argtypes = [c_void_p]
    lib.poe2_moddb_dag_op_count.restype = c_uint32


@lru_cache(maxsize=1)
def _load_library() -> Any | None:
    if not _HAS_CTYPES:
        return None
    for path in _library_candidates():
        if not path.is_file():
            continue
        try:
            lib = ctypes.CDLL(str(path))
            _bind_signatures(lib)
            if int(lib.poe2_accel_abi_version()) != EXPECTED_ABI_VERSION:
                continue
            sizes = (c_uint32 * 7)()
            if lib.poe2_accel_struct_sizes(sizes) != 0:
                continue
            expected = (
                sizeof(CMod),
                sizeof(CModTag),
                sizeof(CSkillMeta),
                sizeof(CBaseline),
                sizeof(CDeltaOut),
                None,  # MapSuiteItemResult checked when sim_native is imported
                sizeof(MapSuiteAggregateC),
            )
            if any(exp is not None and int(got) != exp for got, exp in zip(sizes, expected)):
                continue
            return lib
        except Exception:
            continue
    return None


def is_available() -> bool:
    """Return True if `poe2_accel` native library is loaded, ABI-matched, and not disabled."""
    if _env_mode() == "off":
        return False
    return _load_library() is not None


def cpu_features() -> dict[str, bool]:
    lib = _load_library()
    if lib is None:
        return {}
    bits = int(lib.poe2_accel_cpu_features())
    return {
        "sse4_1": bool(bits & CPU_SSE41),
        "avx2": bool(bits & CPU_AVX2),
        "fma": bool(bits & CPU_FMA),
        "avx512f": bool(bits & CPU_AVX512F),
        "avx512dq": bool(bits & CPU_AVX512DQ),
        "avx512bw": bool(bits & CPU_AVX512BW),
        "avx512vl": bool(bits & CPU_AVX512VL),
    }


def moddb_simd_tier() -> str:
    lib = _load_library()
    if lib is None:
        return "none"
    return SIMD_TIER_NAMES.get(int(lib.poe2_accel_moddb_simd_tier()), "scalar")


def set_threads(n: int) -> int:
    lib = _load_library()
    if lib is None:
        return 1
    return int(lib.poe2_accel_set_threads(max(0, int(n))))


def get_threads() -> int:
    lib = _load_library()
    if lib is None:
        return 1
    return int(lib.poe2_accel_get_threads())


# =========================================================================
# poe2_graph wrapper
# =========================================================================


class RustCsrGraph:
    """Opaque flat-CSR passive tree handle backed by `poe2_graph`."""

    def __init__(self, handle: int, n_nodes: int) -> None:
        self._handle = handle
        self._lib = _load_library()
        self.n_nodes = n_nodes

    def __del__(self) -> None:
        h = getattr(self, "_handle", 0)
        lib = getattr(self, "_lib", None)
        if h and lib is not None:
            try:
                lib.poe2_graph_free(c_void_p(h))
            except Exception:
                pass
            self._handle = 0

    @classmethod
    def from_nx_graph(cls, gd: Any, graph: Any) -> "RustCsrGraph | None":
        lib = _load_library()
        if lib is None:
            return None
        from .tree_optimizer import is_trunk_protected_node

        node_ids = sorted(int(n) for n in graph.nodes)
        n = len(node_ids)
        if n == 0:
            return None
        id_to_idx = {nid: i for i, nid in enumerate(node_ids)}
        offsets = [0]
        neighbors: list[int] = []
        flags: list[int] = []
        stats_len: list[int] = []
        unlock_offsets = [0]
        unlock_deps: list[int] = []

        nodes_meta = gd.nodes
        for nid in node_ids:
            meta = nodes_meta.get(nid) or {}
            fl = 0
            if meta.get("isClassStart"):
                fl |= FLAG_CLASS_START
            if meta.get("isKeystone"):
                fl |= FLAG_KEYSTONE
            if meta.get("isMultipleChoiceOption"):
                fl |= FLAG_MULTIPLE_CHOICE_OPTION
            if meta.get("isJewelSocket"):
                fl |= FLAG_JEWEL_SOCKET
            if meta.get("isAttribute"):
                fl |= FLAG_ATTRIBUTE
            if meta.get("isNotable"):
                fl |= FLAG_NOTABLE
            if meta.get("containJewelSocket"):
                fl |= FLAG_CONTAIN_JEWEL_SOCKET
            if meta.get("isAscendancyStart") or meta.get("ascendancyName"):
                fl |= FLAG_ASCENDANCY
            if is_trunk_protected_node(meta):
                fl |= FLAG_TRUNK_PROTECTED
                if not is_trunk_protected_node(meta, allow_attribute_bridge=True):
                    fl |= FLAG_ALLOW_ATTR_BRIDGE
            flags.append(fl)
            stats_len.append(min(255, len(meta.get("stats") or ())))

            nbrs = sorted(id_to_idx[int(v)] for v in graph.neighbors(nid) if int(v) in id_to_idx)
            neighbors.extend(nbrs)
            offsets.append(len(neighbors))

            constraint = meta.get("unlockConstraint")
            if isinstance(constraint, dict):
                for dep in constraint.get("nodes") or ():
                    di = id_to_idx.get(int(dep))
                    if di is not None:
                        unlock_deps.append(di)
            unlock_offsets.append(len(unlock_deps))

        c_ids = (c_uint32 * n)(*node_ids)
        c_offs = (c_uint32 * (n + 1))(*offsets)
        c_nbrs = (c_uint32 * max(1, len(neighbors)))(*neighbors) if neighbors else (c_uint32 * 1)()
        c_flags = (c_uint16 * n)(*flags)
        c_slens = (c_uint8 * n)(*stats_len)
        c_uoffs = (c_uint32 * (n + 1))(*unlock_offsets)
        c_udeps = (c_uint32 * max(1, len(unlock_deps)))(*unlock_deps) if unlock_deps else (c_uint32 * 1)()

        h = lib.poe2_graph_create(
            c_ids, n,
            c_offs, c_nbrs, len(neighbors),
            c_flags, c_slens,
            c_uoffs, c_udeps, len(unlock_deps),
        )
        if not h:
            return None
        return cls(int(h), n)

    def bfs_distances(self, sources: list[int] | tuple[int, ...], cutoff: int | None = None) -> dict[int, int]:
        n_src = len(sources)
        if n_src == 0:
            return {}
        c_src = (c_uint32 * n_src)(*(int(s) for s in sources))
        c_ids = (c_uint32 * self.n_nodes)()
        c_dists = (c_int32 * self.n_nodes)()
        c_cnt = c_uint32(0)
        rc = self._lib.poe2_graph_bfs_distances_ids(
            c_void_p(self._handle), c_src, n_src, -1 if cutoff is None else int(cutoff),
            c_ids, c_dists, self.n_nodes, byref(c_cnt),
        )
        if rc != 0:
            raise RuntimeError("poe2_graph_bfs_distances_ids failed")
        cnt = int(c_cnt.value)
        return {int(c_ids[i]): int(c_dists[i]) for i in range(cnt)}

    def check_connectivity(
        self,
        used_ids: list[int],
        bindings: dict[int, int],
        root_id: int,
    ) -> list[tuple[bool, int, int]]:
        nu = len(used_ids)
        c_used = (c_uint32 * max(1, nu))(*(int(x) for x in used_ids)) if nu else (c_uint32 * 1)()
        nb = len(bindings)
        c_bids = (c_uint32 * max(1, nb))(*(int(k) for k in bindings)) if nb else (c_uint32 * 1)()
        c_bsets = (c_uint8 * max(1, nb))(*(int(v) for v in bindings.values())) if nb else (c_uint8 * 1)()
        oc = (c_uint8 * 4)()
        ob = (c_uint32 * 4)()
        oa = (c_uint32 * 4)()
        rc = self._lib.poe2_graph_check_connectivity(
            c_void_p(self._handle), c_used, nu, c_bids, c_bsets, nb, int(root_id), oc, ob, oa,
        )
        if rc < 0:
            raise RuntimeError("poe2_graph_check_connectivity failed")
        return [(bool(oc[i]), int(ob[i]), int(oa[i])) for i in range(4)]

    def exchange_path(
        self,
        used_ids: list[int],
        bound_ids: list[int],
        root_id: int,
        target_id: int,
        locked_ids: list[int],
        budget: int,
        largest_branch: int,
        max_hops: int | None = None,
        node_values: dict[int, float] | None = None,
    ) -> tuple[list[int], list[int]] | None:
        nu = len(used_ids)
        nb = len(bound_ids)
        nl = len(locked_ids)
        c_used = (c_uint32 * max(1, nu))(*used_ids) if nu else (c_uint32 * 1)()
        c_bound = (c_uint32 * max(1, nb))(*bound_ids) if nb else (c_uint32 * 1)()
        c_locked = (c_uint32 * max(1, nl))(*locked_ids) if nl else (c_uint32 * 1)()
        if node_values:
            nv = len(node_values)
            c_vids = (c_uint32 * nv)(*(int(k) for k in node_values))
            c_vvals = (c_double * nv)(*(float(v) for v in node_values.values()))
        else:
            nv = 0
            c_vids = None
            c_vvals = None
        cap = max(64, self.n_nodes)
        out_add = (c_uint32 * cap)()
        out_rem = (c_uint32 * cap)()
        add_len = c_uint32(0)
        rem_len = c_uint32(0)
        rc = self._lib.poe2_graph_exchange_path(
            c_void_p(self._handle),
            c_used, nu, c_bound, nb, int(root_id), int(target_id),
            c_locked, nl, int(budget), int(largest_branch),
            -1 if max_hops is None else int(max_hops),
            c_vids, c_vvals, nv,
            out_add, cap, byref(add_len),
            out_rem, cap, byref(rem_len),
        )
        if rc == 0:
            return None
        if rc != 1:
            raise RuntimeError(f"poe2_graph_exchange_path error rc={rc}")
        return (
            [int(out_add[i]) for i in range(int(add_len.value))],
            [int(out_rem[i]) for i in range(int(rem_len.value))],
        )

    def exchange_main_set_path(
        self,
        used_ids: list[int],
        bindings: dict[int, int],
        root_id: int,
        target_id: int,
        locked_ids: list[int],
        budget: int,
        weapon_set_cap: int,
        max_hops: int | None = None,
    ) -> tuple[list[int], list[int]] | None:
        nu = len(used_ids)
        nb = len(bindings)
        nl = len(locked_ids)
        c_used = (c_uint32 * max(1, nu))(*used_ids) if nu else (c_uint32 * 1)()
        c_bids = (c_uint32 * max(1, nb))(*(int(k) for k in bindings)) if nb else (c_uint32 * 1)()
        c_bsets = (c_uint8 * max(1, nb))(*(int(v) for v in bindings.values())) if nb else (c_uint8 * 1)()
        c_locked = (c_uint32 * max(1, nl))(*locked_ids) if nl else (c_uint32 * 1)()
        cap = max(64, self.n_nodes)
        out_add = (c_uint32 * cap)()
        out_rem = (c_uint32 * cap)()
        add_len = c_uint32(0)
        rem_len = c_uint32(0)
        rc = self._lib.poe2_graph_exchange_main_set_path(
            c_void_p(self._handle),
            c_used, nu, c_bids, c_bsets, nb, int(root_id), int(target_id),
            c_locked, nl, int(budget), int(weapon_set_cap),
            -1 if max_hops is None else int(max_hops),
            out_add, cap, byref(add_len),
            out_rem, cap, byref(rem_len),
        )
        if rc == 0:
            return None
        if rc != 1:
            raise RuntimeError(f"poe2_graph_exchange_main_set_path error rc={rc}")
        return (
            [int(out_add[i]) for i in range(int(add_len.value))],
            [int(out_rem[i]) for i in range(int(rem_len.value))],
        )

    def solve_mwcs_steiner(
        self,
        root_id: int,
        max_passives: int,
        node_weights: dict[int, float],
        protected_ids: list[int] | set[int] = (),
        max_hop: int = 14,
        two_opt_rounds: int = 16,
        allowed_ids: list[int] | set[int] | None = None,
    ) -> tuple[list[int], float]:
        nw = len(node_weights)
        c_wids = (c_uint32 * max(1, nw))(*(int(k) for k in node_weights)) if nw else (c_uint32 * 1)()
        c_wvals = (c_double * max(1, nw))(*(float(v) for v in node_weights.values())) if nw else (c_double * 1)()
        prot_l = [int(x) for x in protected_ids]
        np = len(prot_l)
        c_prot = (c_uint32 * max(1, np))(*prot_l) if np else (c_uint32 * 1)()
        if allowed_ids is not None:
            al = [int(x) for x in allowed_ids]
            na = len(al)
            c_allow = (c_uint32 * max(1, na))(*al) if na else (c_uint32 * 1)()
        else:
            na = 0
            c_allow = None
        cap = max(16, int(max_passives) + 1)
        out_nodes = (c_uint32 * cap)()
        out_len = c_uint32(0)
        out_w = c_double(0.0)
        rc = self._lib.poe2_graph_solve_mwcs_steiner(
            c_void_p(self._handle), int(root_id), int(max_passives),
            c_wids, c_wvals, nw, c_prot, np, int(max_hop), int(two_opt_rounds),
            c_allow, na, out_nodes, cap, byref(out_len), byref(out_w),
        )
        if rc != 0:
            raise RuntimeError(f"poe2_graph_solve_mwcs_steiner failed rc={rc}")
        return [int(out_nodes[i]) for i in range(int(out_len.value))], float(out_w.value)


_CSR_CACHE: dict[tuple[int, int, int, int], RustCsrGraph] = {}


def get_csr_graph(gd: Any, graph: Any) -> RustCsrGraph | None:
    if not is_available():
        return None
    # Key by GameData identity + graph identity + node/edge counts (invalidated cleanly if mutated/rebuilt).
    key = (id(gd), id(graph), graph.number_of_nodes(), graph.number_of_edges())
    cached = _CSR_CACHE.get(key)
    if cached is not None:
        return cached
    built = RustCsrGraph.from_nx_graph(gd, graph)
    if built is not None:
        if len(_CSR_CACHE) > 32:
            _CSR_CACHE.clear()
        _CSR_CACHE[key] = built
    return built


# =========================================================================
# poe2_moddb & arch6_dag wrapper
# =========================================================================


def _intern(table: dict[str, int], values: list[Any], name: str, default: Any) -> int:
    idx = table.get(name)
    if idx is None:
        idx = len(values)
        table[name] = idx
        values.append(default)
    return idx


def _encode_tag(
    tag: dict[str, Any],
    stat_to_id: dict[str, int],
    cond_map: dict[str, int],
    cond_vals: list[int],
    econd_map: dict[str, int],
    econd_vals: list[int],
    mult_map: dict[str, int],
    mult_vals: list[float],
    emult_map: dict[str, int],
    emult_vals: list[float],
    sflag_map: dict[str, int],
    sflag_vals: list[int],
) -> CModTag:
    tt = str(tag.get("type") or "")
    kind = TAG_KIND_CODE.get(tt, 255)
    actor_str = str(tag.get("actor") or "").lower()
    actor = ACTOR_CODE.get(actor_str, 0 if not actor_str else 255)
    neg = 1 if tag.get("neg") else 0
    flag_a = 0
    if tag.get("upper") or tag.get("floor"):
        flag_a |= 1
    if tag.get("limit") is not None:
        flag_a |= 2
    if tag.get("limitTotal"):
        flag_a |= 4
    if tag.get("invert"):
        flag_a |= 8
    if tag.get("equals"):
        flag_a |= 16

    var = 0
    stat_id = 0xFFFF
    aux_u16 = 0
    aux_u32 = 0
    p0 = 0.0
    p1 = 0.0
    p2 = 0.0
    flags_u64 = 0

    if kind == 255 or tag.get("varList") or tag.get("statList") or tag.get("divVar") or tag.get("limitVar") or tag.get("thresholdVar"):
        return CModTag(kind=255)

    if tt in ("Condition", "NotCondition"):
        vname = str(tag.get("var") or "")
        var = _intern(cond_map, cond_vals, vname, 0)
    elif tt == "ActorCondition":
        vname = str(tag.get("var") or "")
        if actor == 2:
            var = _intern(econd_map, econd_vals, vname, 0)
        else:
            var = _intern(cond_map, cond_vals, vname, 0)
    elif tt == "Multiplier":
        vname = str(tag.get("var") or "")
        var = _intern(emult_map, emult_vals, vname, 0.0) if actor == 2 else _intern(mult_map, mult_vals, vname, 0.0)
        p0 = float(tag.get("div") or 1.0)
        p1 = float(tag.get("limit") or 0.0)
        p2 = float(tag.get("base") or 0.0)
    elif tt == "MultiplierThreshold":
        vname = str(tag.get("var") or "")
        var = _intern(emult_map, emult_vals, vname, 0.0) if actor == 2 else _intern(mult_map, mult_vals, vname, 0.0)
        p0 = float(tag.get("threshold") or 0.0)
    elif tt == "PerStat":
        stat_id = stat_to_id.get(str(tag.get("stat") or ""), 0xFFFF)
        p0 = float(tag.get("div") or 1.0)
        p1 = float(tag.get("limit") or 0.0)
        p2 = float(tag.get("base") or 0.0)
    elif tt == "PercentStat":
        stat_id = stat_to_id.get(str(tag.get("stat") or ""), 0xFFFF)
        p0 = float(tag.get("percent") or 0.0)
        p1 = float(tag.get("limit") or 0.0)
        p2 = float(tag.get("base") or 0.0)
    elif tt == "StatThreshold":
        stat_id = stat_to_id.get(str(tag.get("stat") or ""), 0xFFFF)
        p0 = float(tag.get("threshold") or 0.0)
        ts = tag.get("thresholdStat")
        aux_u16 = stat_to_id.get(str(ts), 0xFFFF) if ts else 0xFFFF
        p1 = float(tag.get("thresholdPercent") or 0.0)
    elif tt == "SkillFlag":
        var = _intern(sflag_map, sflag_vals, str(tag.get("var") or ""), 0)
    elif tt == "SkillType":
        aux_u16 = int(tag.get("skillType") or 0)
    elif tt == "ModFlagOr":
        flags_u64 = int(tag.get("modFlags") or 0) & 0xFFFFFFFFFFFFFFFF
    elif tt == "KeywordFlagAnd":
        aux_u32 = int(tag.get("keywordFlags") or 0) & 0xFFFFFFFF
    elif tt == "Limit":
        p0 = float(tag.get("limit") or 0.0)

    return CModTag(
        kind=kind, actor=actor, neg=neg, flag_a=flag_a,
        stat_id=stat_id, aux_u16=aux_u16, var=var, aux_u32=aux_u32,
        p0=p0, p1=p1, p2=p2, flags_u64=flags_u64,
    )


def _encode_mod_list(
    raw_mods: list[dict[str, Any]],
    stat_to_id: dict[str, int],
    cond_map: dict[str, int], cond_vals: list[int],
    econd_map: dict[str, int], econd_vals: list[int],
    mult_map: dict[str, int], mult_vals: list[float],
    emult_map: dict[str, int], emult_vals: list[float],
    sflag_map: dict[str, int], sflag_vals: list[int],
) -> tuple[list[CMod], list[CModTag]]:
    mods: list[CMod] = []
    tags: list[CModTag] = []
    for m in raw_mods:
        t_code = int(m.get("t", 255))
        kw_raw = int(m.get("k") or 0)
        if m.get("unsupported") or kw_raw >= (1 << 32) or t_code not in (0, 1, 2, 3, 4, 5, 6, 7):
            t_code = 255
        v_raw = m.get("v", 0.0)
        if isinstance(v_raw, bool):
            val = 1.0 if v_raw else 0.0
        elif isinstance(v_raw, (int, float)):
            val = float(v_raw)
        else:
            val = 0.0
            t_code = 255
        m_tags = m.get("tags") or ()
        tag_off = len(tags)
        tag_len = min(255, len(m_tags))
        for tg in m_tags[:tag_len]:
            if isinstance(tg, dict):
                tags.append(_encode_tag(
                    tg, stat_to_id, cond_map, cond_vals, econd_map, econd_vals,
                    mult_map, mult_vals, emult_map, emult_vals, sflag_map, sflag_vals,
                ))
            else:
                tags.append(CModTag(kind=255))
        mods.append(CMod(
            value=val,
            flags=int(m.get("f") or 0) & 0xFFFFFFFFFFFFFFFF,
            kw_flags=kw_raw & 0xFFFFFFFF,
            tag_off=tag_off,
            source_id=int(m.get("src") or 0) & 0xFFFFFFFF,
            stat_id=int(m.get("s", 0xFFFF)) & 0xFFFF,
            mod_type=t_code,
            tag_len=tag_len,
        ))
    return mods, tags


class RustModDbSnapshot:
    """Immutable Rust `BuildSnapshot` + compiled `CompiledBuildDag` handle."""

    def __init__(self, handle: int, stat_to_id: dict[str, int], maps: tuple[Any, ...]) -> None:
        self._handle = handle
        self._lib = _load_library()
        self.stat_to_id = stat_to_id
        self._maps = maps
        self.dag_ops = int(self._lib.poe2_moddb_dag_op_count(c_void_p(handle)))

    def __del__(self) -> None:
        h = getattr(self, "_handle", 0)
        lib = getattr(self, "_lib", None)
        if h and lib is not None:
            try:
                lib.poe2_moddb_snapshot_free(c_void_p(h))
            except Exception:
                pass
            self._handle = 0

    @classmethod
    def from_lua_snapshot(cls, snap: dict[str, Any]) -> "RustModDbSnapshot | None":
        lib = _load_library()
        if lib is None or not snap.get("ok"):
            return None
        stat_names: list[str] = [str(s) for s in (snap.get("statNames") or ())]
        stat_to_id = {name: i for i, name in enumerate(stat_names)}

        cond_map: dict[str, int] = {}
        cond_vals: list[int] = []
        for k, v in (snap.get("conditions") or {}).items():
            idx = _intern(cond_map, cond_vals, str(k), 0)
            cond_vals[idx] = 1 if v else 0

        econd_map: dict[str, int] = {}
        econd_vals: list[int] = []
        for k, v in (snap.get("enemyConditions") or {}).items():
            idx = _intern(econd_map, econd_vals, str(k), 0)
            econd_vals[idx] = 1 if v else 0

        mult_map: dict[str, int] = {}
        mult_vals: list[float] = []
        for k, v in (snap.get("multipliers") or {}).items():
            idx = _intern(mult_map, mult_vals, str(k), 0.0)
            mult_vals[idx] = float(v or 0.0)

        emult_map: dict[str, int] = {}
        emult_vals: list[float] = []
        for k, v in (snap.get("enemyMultipliers") or {}).items():
            idx = _intern(emult_map, emult_vals, str(k), 0.0)
            emult_vals[idx] = float(v or 0.0)

        sm_dict = snap.get("skillMeta") or {}
        sflag_map: dict[str, int] = {}
        sflag_vals: list[int] = []
        for k, v in (sm_dict.get("skillFlags") or {}).items():
            idx = _intern(sflag_map, sflag_vals, str(k), 0)
            sflag_vals[idx] = 1 if v else 0

        pmods, ptags = _encode_mod_list(
            snap.get("playerMods") or [], stat_to_id,
            cond_map, cond_vals, econd_map, econd_vals,
            mult_map, mult_vals, emult_map, emult_vals, sflag_map, sflag_vals,
        )
        smods, stags = _encode_mod_list(
            snap.get("skillMods") or [], stat_to_id,
            cond_map, cond_vals, econd_map, econd_vals,
            mult_map, mult_vals, emult_map, emult_vals, sflag_map, sflag_vals,
        )
        emods, etags = _encode_mod_list(
            snap.get("enemyMods") or [], stat_to_id,
            cond_map, cond_vals, econd_map, econd_vals,
            mult_map, mult_vals, emult_map, emult_vals, sflag_map, sflag_vals,
        )

        b_dict = snap.get("baseline") or {}
        raw_out = b_dict.get("rawOutputs") or {}
        pstats_vals = [float(raw_out.get(name, b_dict.get(name, 0.0)) or 0.0) for name in stat_names]
        # Build SkillMeta
        fb = 0
        if sm_dict.get("isAttack"): fb |= 1 << 0
        if sm_dict.get("isSpell"): fb |= 1 << 1
        if sm_dict.get("isMelee"): fb |= 1 << 2
        if sm_dict.get("isProjectile"): fb |= 1 << 3
        if sm_dict.get("isArea"): fb |= 1 << 4
        if sm_dict.get("isDot"): fb |= 1 << 5
        if sm_dict.get("isDualWielding"): fb |= 1 << 6
        if sm_dict.get("showAverage"): fb |= 1 << 7
        if sm_dict.get("useFullDps"): fb |= 1 << 8
        exotic = snap.get("exoticFlags") or {}
        if exotic.get("hasTriggers") or exotic.get("hasMinions"): fb |= 1 << 9

        bd = sm_dict.get("baseDamages") or {}
        base_min = (c_double * 5)(*(float((bd.get(d) or {}).get("min", 0.0)) for d in DMG_ORDER))
        base_max = (c_double * 5)(*(float((bd.get(d) or {}).get("max", 0.0)) for d in DMG_ORDER))
        sum_min = (c_double * 5)(*(float((bd.get(d) or {}).get("summedMin", 0.0)) for d in DMG_ORDER))
        sum_max = (c_double * 5)(*(float((bd.get(d) or {}).get("summedMax", 0.0)) for d in DMG_ORDER))
        hit_avg = (c_double * 5)(*(float((bd.get(d) or {}).get("hitAvg", 0.0)) for d in DMG_ORDER))

        ct = sm_dict.get("conversionTable") or {}
        gt = sm_dict.get("gainTable") or {}
        conv_arr = (c_double * 25)()
        gain_arr = (c_double * 25)()
        rem_arr = (c_double * 5)()
        for r, src_d in enumerate(DMG_ORDER):
            cr = ct.get(src_d) or {}
            gr = gt.get(src_d) or {}
            rem_arr[r] = float(cr.get("mult", 1.0))
            for c, dst_d in enumerate(DMG_ORDER):
                conv_arr[r * 5 + c] = float(cr.get(dst_d, 0.0))
                gain_arr[r * 5 + c] = float(gr.get(dst_d, 0.0))

        c_sm = CSkillMeta(
            main_socket_group=int(sm_dict.get("mainSocketGroup") or 1),
            flags_bits=fb,
            full_dps_groups=int(sm_dict.get("fullDpsGroups") or 0),
            active_skill_count=int(sm_dict.get("activeSkillCount") or 1),
            mod_flags=int(snap.get("modFlags") or sm_dict.get("modFlags") or 0) & 0xFFFFFFFFFFFFFFFF,
            kw_flags=int(snap.get("keywordFlags") or sm_dict.get("keywordFlags") or 0) & 0xFFFFFFFF,
            base_min=base_min, base_max=base_max, summed_min=sum_min, summed_max=sum_max, hit_avg=hit_avg,
            base_multiplier=float(sm_dict.get("baseMultiplier") or 1.0),
            damage_effectiveness=float(sm_dict.get("damageEffectiveness") or 1.0),
            base_crit=float(sm_dict.get("baseCrit") or 0.0),
            crit_chance_cap=100.0,
            base_time=float(sm_dict.get("baseTime") or 1.0),
            action_speed_mod=float(sm_dict.get("actionSpeedMod") or 1.0),
            dps_multiplier=float(sm_dict.get("dpsMultiplier") or 1.0),
            quantity_multiplier=float(sm_dict.get("quantityMultiplier") or 1.0),
            cull_multiplier=float(sm_dict.get("cullMultiplier") or 1.0),
            reservation_dps_multiplier=float(sm_dict.get("reservationDpsMultiplier") or 1.0),
            enemy_evasion=float(sm_dict.get("enemyEvasion") or 0.0),
            enemy_accuracy=float(sm_dict.get("enemyAccuracy") or 0.0),
            enemy_block_chance=float(sm_dict.get("enemyBlockChance") or 0.0),
            enemy_level=float(sm_dict.get("enemyLevel") or 82.0),
            convert=conv_arr, remain=rem_arr, gain=gain_arr,
        )

        # Build BaselineOutputs
        shift_dict = b_dict.get("damageShiftTable") or {}
        shift_arr = (c_double * 25)()
        for r, sd in enumerate(DMG_ORDER):
            sr = shift_dict.get(sd) or {}
            any_nz = any(float(sr.get(dd, 0.0)) != 0.0 for dd in DMG_ORDER)
            for c, dd in enumerate(DMG_ORDER):
                shift_arr[r * 5 + c] = float(sr.get(dd, 0.0)) if any_nz else (100.0 if r == c else 0.0)

        def _f(k: str, default: float = 0.0) -> float:
            v = b_dict.get(k)
            if v is None:
                v = raw_out.get(k, default)
            try:
                return float(v)
            except Exception:
                return default

        bf = 0
        if b_dict.get("ChaosInoculation"): bf |= 1 << 0
        if b_dict.get("ChaosNotDoubleESDamage"): bf |= 1 << 1
        if b_dict.get("CannotHaveES"): bf |= 1 << 2
        if b_dict.get("IronReflexes"): bf |= 1 << 3
        if b_dict.get("MindOverMatter"): bf |= 1 << 4
        if b_dict.get("AnyTakenReflect"): bf |= 1 << 5
        if str(sm_dict.get("damageCategoryConfig") or "Average").lower() == "average": bf |= 1 << 6

        def _dt5(suffix: str, phys_default: float = 0.0, other_default: float = 0.0) -> Any:
            return (c_double * 5)(
                _f(f"Physical{suffix}", phys_default),
                _f(f"Lightning{suffix}", other_default),
                _f(f"Cold{suffix}", other_default),
                _f(f"Fire{suffix}", other_default),
                _f(f"Chaos{suffix}", other_default),
            )

        def _res_max(elem: str) -> float:
            rm = _f(f"{elem}ResistMax", 0.0)
            if rm > 0.0:
                return rm
            ov = _f(f"{elem}ResistOverCap", 0.0)
            tot = _f(f"{elem}ResistTotal", 0.0)
            cur = _f(f"{elem}Resist", 0.0)
            if ov > 0.0 and tot > ov:
                return max(75.0, tot - ov)
            return max(75.0, cur)

        c_b = CBaseline(
            str_val=_f("Str", 20.0), dex_val=_f("Dex", 20.0), int_val=_f("Int", 20.0),
            req_str=_f("ReqStr"), req_dex=_f("ReqDex"), req_int=_f("ReqInt"),
            life=_f("Life", 100.0), mana=_f("Mana", 100.0),
            energy_shield=_f("EnergyShield"), ward=_f("Ward"),
            spirit=_f("Spirit"), spirit_unreserved=_f("SpiritUnreserved"),
            armour=_f("Armour"), evasion=_f("Evasion"),
            gear_armour=_f("GearArmour"), gear_evasion=_f("GearEvasion"),
            gear_es=_f("GearEnergyShield"), gear_ward=_f("GearWard"),
            block_chance=_f("BlockChance"), block_chance_max=_f("BlockChanceMax", 75.0),
            spell_block_chance=_f("SpellBlockChance"), spell_block_chance_max=_f("SpellBlockChanceMax", 75.0),
            evade_chance=_f("EvadeChance"), melee_evade_chance=_f("MeleeEvadeChance"),
            projectile_evade_chance=_f("ProjectileEvadeChance"),
            spell_evade_chance=_f("SpellEvadeChance"), spell_projectile_evade_chance=_f("SpellProjectileEvadeChance"),
            deflection_rating=_f("DeflectionRating"), deflect_chance=_f("DeflectChance"),
            deflect_effect=_f("DeflectEffect", 40.0),
            resist=(c_double * 5)(0.0, _f("LightningResist"), _f("ColdResist"), _f("FireResist"), _f("ChaosResist")),
            resist_total=(c_double * 5)(0.0, _f("LightningResistTotal"), _f("ColdResistTotal"), _f("FireResistTotal"), _f("ChaosResistTotal")),
            resist_overcap=(c_double * 5)(0.0, _f("LightningResistOverCap"), _f("ColdResistOverCap"), _f("FireResistOverCap"), _f("ChaosResistOverCap")),
            resist_max=(c_double * 5)(0.0, _res_max("Lightning"), _res_max("Cold"), _res_max("Fire"), _res_max("Chaos")),
            total_ehp=_f("TotalEHP", 100.0),
            max_hit=_dt5("MaximumHitTaken", 100.0, 100.0),
            total_hit_pool=_dt5("TotalHitPool", 100.0, 100.0),
            taken_hit=_dt5("TakenHit", 0.0, 0.0),
            enemy_damage=_dt5("EnemyDamage", 100.0, 0.0),
            enemy_damage_mult=_dt5("EnemyDamageMult", 1.0, 1.0),
            enemy_pen=_dt5("EnemyPen"),
            enemy_overwhelm=_dt5("EnemyOverwhelm"),
            after_reduction_taken_multi=_dt5("AfterReductionTakenHitMulti", 1.0, 1.0),
            taken_flat=_dt5("takenFlat"),
            es_bypass=_dt5("EnergyShieldBypass"),
            phys_damage_reduction_max=_f("PhysicalDamageReductionMax", 90.0),
            phys_flat_dr=_f("PhysicalDamageReduction"),
            armour_defense=_f("ArmourDefense"),
            damage_shift=shift_arr,
            total_enemy_damage_in=_f("totalEnemyDamageIn", 100.0),
            configured_not_hit_chance=_f("ConfiguredNotHitChance"),
            configured_damage_chance=_f("ConfiguredDamageChance", 100.0),
            number_of_damaging_hits=_f("NumberOfDamagingHits", 1.0),
            speed=_f("Speed", 1.0), hit_speed=_f("HitSpeed", 1.0),
            crit_chance=_f("CritChance"), crit_multiplier=_f("CritMultiplier", 1.0),
            accuracy=_f("Accuracy", 100.0), accuracy_hit_chance=_f("AccuracyHitChance", 100.0),
            hit_chance=_f("HitChance", 100.0),
            average_hit=_f("AverageHit"), average_damage=_f("AverageDamage"),
            total_dps=_f("TotalDPS"), total_dot_dps=_f("TotalDotDPS", _f("TotalDot")),
            combined_dps=_f("CombinedDPS"), full_dps=_f("FullDPS"),
            minion_combined_dps=_f("MinionCombinedDPS"),
            mana_regen_recovery=_f("ManaRegenRecovery"),
            life_regen_recovery=_f("LifeRegenRecovery"),
            es_regen_recovery=_f("EnergyShieldRegenRecovery"),
            mana_cost=_f("ManaCost"),
            bool_flags=bf,
        )

        names_bytes = "\n".join(stat_names).encode("utf-8")
        st_ids = [int(x) for x in (sm_dict.get("skillTypes") or ()) if 0 <= int(x) < 4096]

        def _arr(cls_t: Any, items: list[Any]) -> Any:
            return (cls_t * max(1, len(items)))(*items) if items else (cls_t * 1)()

        h = lib.poe2_moddb_snapshot_create(
            names_bytes,
            _arr(CMod, pmods), len(pmods), _arr(CModTag, ptags), len(ptags),
            _arr(CMod, smods), len(smods), _arr(CModTag, stags), len(stags),
            _arr(CMod, emods), len(emods), _arr(CModTag, etags), len(etags),
            _arr(c_uint8, cond_vals), len(cond_vals),
            _arr(c_uint8, econd_vals), len(econd_vals),
            _arr(c_uint8, sflag_vals), len(sflag_vals),
            _arr(c_uint16, st_ids), len(st_ids),
            _arr(c_double, mult_vals), len(mult_vals),
            _arr(c_double, emult_vals), len(emult_vals),
            _arr(c_double, pstats_vals), len(pstats_vals),
            None, 0,
            byref(c_sm), byref(c_b),
        )
        if not h:
            return None
        return cls(
            int(h), stat_to_id,
            (cond_map, cond_vals, econd_map, econd_vals, mult_map, mult_vals, emult_map, emult_vals, sflag_map, sflag_vals),
        )

    def eval_deltas_batch(self, candidate_deltas: list[dict[str, Any]]) -> tuple[int, list[dict[str, Any]]]:
        """Evaluate a batch of candidate node/mod dicts (`{mods, isKeystone, isJewelSocket, ...}`)."""
        n = len(candidate_deltas)
        if n == 0:
            return 0, []
        cond_map, cond_vals, econd_map, econd_vals, mult_map, mult_vals, emult_map, emult_vals, sflag_map, sflag_vals = self._maps
        all_mods: list[CMod] = []
        all_tags: list[CModTag] = []
        moffs = [0]
        toffs = [0]
        dflags: list[int] = []
        for cd in candidate_deltas:
            fl = 0
            if cd.get("isKeystone"): fl |= 1 << 0
            if cd.get("isJewelSocket"): fl |= 1 << 1
            if cd.get("touchesWeapon"): fl |= 1 << 2
            if cd.get("touchesSkillGrant"): fl |= 1 << 3
            if cd.get("hasUnsupportedParse"): fl |= 1 << 4
            dflags.append(fl)
            raw_ms = cd.get("mods") or []
            base_tag_off = len(all_tags)
            cm, ct = _encode_mod_list(
                raw_ms, self.stat_to_id,
                cond_map, cond_vals, econd_map, econd_vals,
                mult_map, mult_vals, emult_map, emult_vals, sflag_map, sflag_vals,
            )
            # Rebase tag_off to delta-local offset (eval_delta indexes `delta.add_tags`).
            all_mods.extend(cm)
            all_tags.extend(ct)
            moffs.append(len(all_mods))
            toffs.append(len(all_tags))

        c_mods = (CMod * max(1, len(all_mods)))(*all_mods) if all_mods else (CMod * 1)()
        c_tags = (CModTag * max(1, len(all_tags)))(*all_tags) if all_tags else (CModTag * 1)()
        c_moffs = (c_uint32 * (n + 1))(*moffs)
        c_toffs = (c_uint32 * (n + 1))(*toffs)
        c_dflags = (c_uint8 * n)(*dflags)
        c_out = (CDeltaOut * n)()

        exact = int(self._lib.poe2_moddb_eval_deltas_batch(
            c_void_p(self._handle),
            c_mods, len(all_mods), c_moffs,
            c_tags, len(all_tags), c_toffs,
            c_dflags, n, c_out,
        ))
        if exact < 0:
            raise RuntimeError("poe2_moddb_eval_deltas_batch failed")
        results = [
            {
                "exact": c_out[i].status == 0,
                "guard_reasons": int(c_out[i].guard_reasons),
                "metrics": [float(c_out[i].metrics[j]) for j in range(6)],
                "new_dps": float(c_out[i].new_dps),
                "new_ehp": float(c_out[i].new_ehp),
                "new_phys_max_hit": float(c_out[i].new_phys_max_hit),
                "new_ele_max_hit": float(c_out[i].new_ele_max_hit),
                "new_chaos_max_hit": float(c_out[i].new_chaos_max_hit),
                "new_spirit": float(c_out[i].new_spirit),
                "new_mana_regen": float(c_out[i].new_mana_regen),
                "new_life": float(c_out[i].new_life),
                "new_mana": float(c_out[i].new_mana),
                "new_es": float(c_out[i].new_es),
                "new_armour": float(c_out[i].new_armour),
                "new_evasion": float(c_out[i].new_evasion),
            }
            for i in range(n)
        ]
        return exact, results

    def dag_eval_batch(self, params_buffer: Any, n_variants: int, out_buffer: Any) -> None:
        rc = self._lib.poe2_moddb_dag_eval_batch(
            c_void_p(self._handle), params_buffer, n_variants, out_buffer,
        )
        if rc != 0:
            raise RuntimeError("poe2_moddb_dag_eval_batch failed")

    def dag_eval_batch_parallel(
        self, params_buffer: Any, n_variants: int, out_buffer: Any, n_threads: int = 0
    ) -> None:
        rc = self._lib.poe2_moddb_dag_eval_batch_parallel(
            c_void_p(self._handle), params_buffer, n_variants, out_buffer, max(0, int(n_threads)),
        )
        if rc != 0:
            raise RuntimeError("poe2_moddb_dag_eval_batch_parallel failed")


# =========================================================================
# poe2_sim wrapper helpers
# =========================================================================


def philox_fill_f32(seed: int, counter_start: int, n: int) -> Any | None:
    lib = _load_library()
    if lib is None or n <= 0:
        return None
    buf = (ctypes.c_float * n)()
    lib.poe2_sim_philox_fill_f32(c_uint64(seed), c_uint64(counter_start), buf, n)
    return buf


def batch_mitigation_eval(hits: Any, curve: Any, n: int) -> Any | None:
    lib = _load_library()
    if lib is None or n <= 0:
        return None
    out = (c_double * n)()
    rc = lib.poe2_sim_batch_mitigation_eval(hits, n, byref(curve), out)
    if rc != 0:
        raise RuntimeError("poe2_sim_batch_mitigation_eval failed")
    return out
