"""Stage 3 Batched Multi-Archetype 6-Lane Native Training Scheduler (`poe2-engine train-batch`).

Designed for **50x-200x** end-to-end training throughput across all 6 canonical lanes
(`endgame`, `endgame_hc`, `endgame_one_button`, `endgame_ssf`, `mid_game`, `league_start`):
  1. Loads `poe2_patch_data.bin` (~9 MB) ONCE in shared Rust memory (0 per-build Lua snapshots!).
  2. Each batch cycle samples `batch_size` (`64..512`) diverse `(Ascendancy x Skill x Lane)` tasks
     using archive-aware UCB1 + Cross-Archetype Warm-Start + Cold-Start exploration.
  3. **Zero-Lua Batch Tier A:** Assembles & evaluates thousands to tens of thousands of coupled
     `(Tree + Keystones + Supports + Uniques + Affixes + Runes + Anoints)` candidates across
     the entire batch in ONE Rust `poe2_patchdata_assemble_and_calc_batch` call + ONE single
     RTX 5070 Ti CUDA megabatch launch (`poe2_gpu`, falling back cleanly to Rayon CPU on
     `rust-native` or when no GPU is present).
  4. **Batch Tier B + Same-Scale Incumbent Gate:** Re-ranks Top-`16..32` Tier-A survivors per
     archetype through ONE parallel bit-exact `poe2_sim` Kernel D MT19937 call (`eval_tier_b_batch`)
     with dynamic `VerifiedRulesConfig`, compares each #1 winner against its cached same-scale
     Tier-B incumbent score (`FunnelIncumbentCache`), and filters out ~90-95% of non-winning
     candidates BEFORE touching LuaJIT!
  5. **Parallel Tier-C Live PoB2 Certification + `#8` HC Stress Gate:** Dispatches ONLY
     archive-beating finalists (plus brand-new archetypes and periodic calibration probes) to
     parallel warm `ProcessPoolExecutor` LuaJIT PoB2 workers (`verify_build_spec` + `inspect_xml`
     with `0.00%` drift + `#8` HC adversarial stress gate on `endgame_hc`), atomically saving
     strictly improving `verified=True` elites (ZERO downgrades!) into each lane's
     `map_elites_<lane>.json` archive!

100% safe to import on Pyodide / WASM and under `POE2_USE_RUST_ACCEL=0`.
"""

from __future__ import annotations

import copy
import ctypes
import math
import os
import random
import sys
import time
try:
    from concurrent.futures import ProcessPoolExecutor, as_completed
except Exception:  # pragma: no cover - Pyodide / Emscripten has no _multiprocessing
    ProcessPoolExecutor = None  # type: ignore[assignment,misc]
    as_completed = None  # type: ignore[assignment]
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import native_accel as na
from . import native_funnel as nf
from .config import BUDGET_TIERS, CACHE_DIR, HONEST_BOSS_CONFIG
from .data_extractor import GameData, load_game_data
from .economy import EconomySnapshot, equipped_lineage_cost, load_economy_snapshot
from .gear import GearPlan, eligible_offense_profiles, synthesize_gear_plan
from .granted_synergies import is_item_main_skill, item_skill_source
from .optimizer import (
    _build_spec_dict,
    _compute_main_skill_count,
    _pick_spirit_gems,
    _pick_utility_skill_groups,
    enumerate_archetypes,
    infer_earned_config,
    strip_rakiata_conflicting_utilities,
)
from .pob_runtime import PoBWorker, _get_process_worker
from .scoring import normalize_playstyle
from .synergy import compute_skill_ascendancy_affinity, get_synergy_graph
from . import toads
from .trainer import (
    WARM_START_USE_PROBABILITY,
    ArchiveEntry,
    MAPElitesArchive,
    _apply_saved_uniques,
    _certify_funnel_candidate_tier_c,
    _class_start_distance,
    _connected_warm_start_nodes,
    _find_compatible_warm_start_elite,
    _get_worker_game_data,
    _resolve_tier_with_level,
    archive_path_for_budget,
    reset_archive_file,
    saved_priced_spec,
)


@dataclass(frozen=True)
class LaneConfig:
    """One persistent training lane (budget x playstyle x control mode)."""

    name: str
    budget_name: str
    playstyle: str
    one_button: bool = False
    char_level_override: int | None = None
    max_divines_override: float | None = None

    def archive_path(self, cache_dir: Path) -> Path:
        return archive_path_for_budget(
            self.budget_name,
            cache_dir,
            one_button=self.one_button,
            playstyle=self.playstyle,
        )


CANONICAL_LANES: dict[str, LaneConfig] = {
    "endgame": LaneConfig("endgame", "endgame", "softcore", False),
    "endgame_hc": LaneConfig("endgame_hc", "endgame", "hardcore", False),
    "endgame_one_button": LaneConfig("endgame_one_button", "endgame", "softcore", True),
    "endgame_ssf": LaneConfig("endgame_ssf", "endgame_ssf", "softcore", False),
    "mid_game": LaneConfig("mid_game", "mid_game", "softcore", False),
    "league_start": LaneConfig("league_start", "league_start", "softcore", False),
}

CANONICAL_LANE_ORDER: tuple[str, ...] = (
    "endgame",
    "endgame_hc",
    "endgame_one_button",
    "endgame_ssf",
    "mid_game",
    "league_start",
)


def resolve_lanes(lanes: str | Sequence[str | LaneConfig] = "all") -> list[LaneConfig]:
    """Resolve `'all'`, comma-separated lane names, or explicit `LaneConfig` objects."""
    if isinstance(lanes, str):
        raw = lanes.strip().lower()
        if raw in ("", "all"):
            return [CANONICAL_LANES[k] for k in CANONICAL_LANE_ORDER]
        tokens = [t.strip().lower() for t in raw.split(",") if t.strip()]
    else:
        tokens = list(lanes)

    out: list[LaneConfig] = []
    seen: set[str] = set()
    for tok in tokens:
        if isinstance(tok, LaneConfig):
            if tok.name not in seen:
                out.append(tok)
                seen.add(tok.name)
            continue
        k = str(tok).strip().lower()
        if k == "all":
            for ck in CANONICAL_LANE_ORDER:
                if ck not in seen:
                    out.append(CANONICAL_LANES[ck])
                    seen.add(ck)
            continue
        if k in CANONICAL_LANES:
            cfg = CANONICAL_LANES[k]
        elif k in BUDGET_TIERS:
            cfg = LaneConfig(k, k, "softcore", False)
        elif k.endswith("_hc") and k[:-3] in BUDGET_TIERS:
            cfg = LaneConfig(k, k[:-3], "hardcore", False)
        elif k.endswith("_one_button") and k[:-11] in BUDGET_TIERS:
            cfg = LaneConfig(k, k[:-11], "softcore", True)
        else:
            raise ValueError(
                f"Unknown lane {tok!r}. Choose 'all' or from: {', '.join(CANONICAL_LANE_ORDER)}"
            )
        if cfg.name not in seen:
            out.append(cfg)
            seen.add(cfg.name)
    if not out:
        raise ValueError("No training lanes resolved")
    return out


@dataclass
class BatchTrainingReport:
    """Structured throughput, gating, certification, and archive quality telemetry."""

    elapsed_seconds: float
    backend: str
    requested_backend: str = ""
    used_gpu: bool = False
    lanes: list[str] = field(default_factory=list)
    batch_cycles: int = 0
    logical_episodes: int = 0
    tier_a_candidates_evaluated: int = 0
    tier_b_reranked: int = 0
    tier_c_certified: int = 0
    tier_c_skipped: int = 0
    tier_c_skip_rate: float = 0.0
    archive_improvements: int = 0
    new_archetypes: int = 0
    hc_stress_checked: int = 0
    hc_stress_passed: int = 0
    hc_stress_rejected: int = 0
    episodes_per_hour: float = 0.0
    builds_evaluated_per_sec: float = 0.0
    max_xml_drift_pct: float = 0.0
    tier_a_total_ms: float = 0.0
    tier_b_total_ms: float = 0.0
    tier_c_total_ms: float = 0.0
    space_build_total_ms: float = 0.0
    incumbent_cache_hits: int = 0
    incumbent_cache_misses: int = 0
    per_lane: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "elapsed_seconds": round(float(self.elapsed_seconds), 3),
            "backend": self.backend,
            "requested_backend": self.requested_backend,
            "used_gpu": bool(self.used_gpu),
            "lanes": list(self.lanes),
            "batch_cycles": int(self.batch_cycles),
            "logical_episodes": int(self.logical_episodes),
            "tier_a_candidates_evaluated": int(self.tier_a_candidates_evaluated),
            "tier_b_reranked": int(self.tier_b_reranked),
            "tier_c_certified": int(self.tier_c_certified),
            "tier_c_skipped": int(self.tier_c_skipped),
            "tier_c_skip_rate": round(float(self.tier_c_skip_rate), 4),
            "archive_improvements": int(self.archive_improvements),
            "new_archetypes": int(self.new_archetypes),
            "hc_stress_checked": int(self.hc_stress_checked),
            "hc_stress_passed": int(self.hc_stress_passed),
            "hc_stress_rejected": int(self.hc_stress_rejected),
            "episodes_per_hour": round(float(self.episodes_per_hour), 1),
            "builds_evaluated_per_sec": round(float(self.builds_evaluated_per_sec), 1),
            "max_xml_drift_pct": round(float(self.max_xml_drift_pct), 6),
            "tier_a_total_ms": round(float(self.tier_a_total_ms), 2),
            "tier_b_total_ms": round(float(self.tier_b_total_ms), 2),
            "tier_c_total_ms": round(float(self.tier_c_total_ms), 2),
            "space_build_total_ms": round(float(self.space_build_total_ms), 2),
            "incumbent_cache_hits": int(self.incumbent_cache_hits),
            "incumbent_cache_misses": int(self.incumbent_cache_misses),
            "per_lane": copy.deepcopy(self.per_lane),
        }


def _tier_a_cpu_score(calc: Any, playstyle: str, *, frozen_dps: float = 0.0) -> float:
    """Fast CPU Tier-A screening score aligned with `funnel_ffi.rs::tier_a_screen_score`."""
    if not getattr(calc, "ok", False):
        return -1e9
    dps = float(calc.effective_dps or 0.0)
    if getattr(calc, "needs_oracle", False):
        dps = frozen_dps if frozen_dps > 0.0 else (dps if dps > 0.0 else nf.DEFAULT_EXOTIC_FALLBACK_DPS)
    ehp = float(calc.total_ehp or 0.0)
    min_mh = min(
        float(calc.phys_max_hit or 0.0),
        float(calc.min_ele_max_hit or 0.0),
        max(1.0, float(calc.chaos_max_hit or 0.0)),
    )
    dps_t = 18.0 * math.log10(1.0 + max(0.0, dps) / 10_000.0)
    ehp_t = 14.0 * math.log10(1.0 + max(0.0, ehp) / 2_000.0)
    mh_t = 16.0 * math.log10(1.0 + max(0.0, min_mh) / 1_500.0)
    min_ele_res = min(float(calc.fire_res), float(calc.cold_res), float(calc.lightning_res))
    res_pen = max(0.0, 75.0 - min_ele_res) * 0.9
    chaos_pen = max(0.0, -float(calc.chaos_res)) * 0.25
    spirit_pen = max(0.0, -float(calc.spirit_unreserved)) * 1.5
    speed = max(0.5, float(calc.speed or 1.0))
    mana_ps = max(0.0, float(calc.mana_cost or 0.0)) * speed
    mana_avail = max(0.0, float(calc.mana_regen or 0.0)) + max(0.0, float(calc.mana or 0.0)) / 25.0
    mana_ratio = min(1.0, mana_avail / mana_ps) if mana_ps > 1e-6 else 1.0
    mana_pen = 35.0 * (0.65 - mana_ratio) / 0.65 if mana_ratio < 0.65 else 0.0

    ps = normalize_playstyle(playstyle)
    if ps == "softcore":
        sc = 1.25 * dps_t + 0.75 * ehp_t + 0.85 * mh_t
    elif ps == "hardcore":
        sc = 0.65 * dps_t + 1.45 * ehp_t + 1.60 * mh_t
    else:
        sc = dps_t + ehp_t + mh_t
    sc -= res_pen + chaos_pen + spirit_pen + mana_pen
    return sc if math.isfinite(sc) else -1e9


def _run_single_launch_gpu_tier_a(
    gpu_session: Any,
    gpu_params_arr: Any,
    n_builds: int,
    *,
    n_trials: int = 256,
    seed: int = 2026,
) -> tuple[list[float] | None, float]:
    """Stream ALL `n_builds` across the entire batch in ONE single RTX 5070 Ti CUDA launch!"""
    from . import gpu_megabatch as gm

    if gpu_session is None or gpu_params_arr is None or n_builds <= 0:
        return None, 0.0
    try:
        ptr = gpu_session._check_open()
        c_out = (gm.GpuCombatBuildSummary * n_builds)()
        seed_lo, seed_hi = gm._split_seed(int(seed))
        kms = ctypes.c_float(0.0)
        tms = ctypes.c_double(0.0)
        rc = int(
            gpu_session._lib.poe2_gpu_session_mc_combat_megabatch_fp32(
                ctypes.c_void_p(ptr),
                gpu_params_arr,
                c_out,
                int(n_builds),
                int(n_trials),
                seed_lo,
                seed_hi,
                ctypes.byref(kms),
                ctypes.byref(tms),
            )
        )
        if rc != 0:
            return None, 0.0
        trials = max(1, int(n_trials))
        scores: list[float] = []
        for k in range(n_builds):
            s_k = c_out[k]
            kr = float(s_k.kills) / trials
            dr = float(s_k.deaths) / trials
            osr = float(s_k.one_shots) / trials
            rdps = float(s_k.sum_realized_dps) / trials
            scores.append(
                25.0 * kr
                + 35.0 * (1.0 - dr)
                - 40.0 * osr
                + 12.0 * math.log10(1.0 + max(0.0, rdps) / 10_000.0)
            )
        return scores, float(tms.value)
    except Exception:
        return None, 0.0


def _certify_batch_finalist_worker(payload: dict[str, Any]) -> dict[str, Any]:
    """Top-level picklable Tier-C live PoB2 certification worker for `ProcessPoolExecutor`."""
    try:
        worker = _get_process_worker()
        gd_dir = str(payload.get("game_data_cache_dir") or payload.get("cache_dir") or "")
        if not gd_dir or not (Path(gd_dir) / "gems.json").exists():
            gd_dir = str(CACHE_DIR)
        gd = _get_worker_game_data(gd_dir)
        return _certify_batch_finalist_in_process(worker, gd, payload)
    except Exception as exc:
        return {
            "ok": False,
            "lane_name": str(payload.get("lane_name") or ""),
            "arm_key": str(payload.get("arm_key") or ""),
            "error": f"{type(exc).__name__}: {exc}",
        }


def _certify_batch_finalist_in_process(
    worker: PoBWorker,
    gd: GameData,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Execute Tier-C authoritative live PoB2 certification + `#8` HC stress gate on one finalist."""
    econ = EconomySnapshot.from_dict(payload["economy"])
    cls = gd.find_class(int(payload["class_id"]))
    asc = gd.find_ascendancy(cls, str(payload["ascendancy_name"]))
    gem = gd.find_gem(str(payload["main_skill"]))
    budget_name = str(payload["budget_name"])
    tier = _resolve_tier_with_level(
        BUDGET_TIERS.get(budget_name, BUDGET_TIERS["endgame"]),
        payload.get("char_level_override"),
    )
    eff_max_div = float(payload["eff_max_div"])
    playstyle = normalize_playstyle(payload["playstyle"])
    one_button = bool(payload["one_button"])

    g_dict = payload["gear"]
    gear = GearPlan(
        weapon_type=str(g_dict["weapon_type"]),
        defense_profile=str(g_dict["defense_profile"]),
        items=list(g_dict["items"]),
        estimated_divines=float(g_dict["estimated_divines"]),
        rare_tier=str(g_dict["rare_tier"]),
        offense_profile=str(g_dict["offense_profile"]),
        jewel_raw=str(g_dict.get("jewel_raw") or ""),
        unique_jewel_raw=str(g_dict.get("unique_jewel_raw") or ""),
        anoint_notable=str(g_dict.get("anoint_notable") or ""),
        equipped_uniques=list(g_dict.get("equipped_uniques") or ()),
        empty_offhand=bool(g_dict.get("empty_offhand", False)),
        giants_blood_shield=bool(g_dict.get("giants_blood_shield", False)),
        dual_wield=bool(g_dict.get("dual_wield", False)),
        skill_minion_id=str(g_dict.get("skill_minion_id") or ""),
    )
    supports = [
        gd.support_gems_by_name[n] if n in gd.support_gems_by_name else gd.gems_by_name[n]
        for n in (payload.get("supports") or ())
        if n in gd.support_gems_by_name or n in gd.gems_by_name
    ]
    spirit_gems = [
        gd.gems_by_name[n]
        for n in (payload.get("spirit_gems") or ())
        if n in gd.gems_by_name
    ]
    utility_groups = list(payload.get("utility_groups") or ())
    combo_pair = None
    cp_name = str(payload.get("combo_partner") or "").strip()
    if cp_name and not one_button:
        combo_pair = get_synergy_graph(gd).resolve_combo_partner(
            gem, one_button=False, preferred_partner=cp_name, weapon_type=gear.weapon_type
        )

    cert_task = {
        "ep_idx": int(payload["ep_idx"]),
        "arm_key": str(payload["arm_key"]),
        "playstyle": playstyle,
        "budget_name": budget_name,
        "one_button": one_button,
        "seed": int(payload["seed"]),
        "is_finals_polish": bool(payload.get("is_finals_polish", False)),
        "archive_best_fitness": payload.get("archive_best_fitness"),
        "archive_cell_best_by_cell": payload.get("archive_cell_best_by_cell") or {},
        "archive_incumbent_hc_passed": bool(payload.get("archive_incumbent_hc_passed", False)),
        "run_identity": payload.get("run_identity"),
        "fork_source": str(payload.get("lane_name") or ""),
    }

    res = _certify_funnel_candidate_tier_c(
        worker,
        gd,
        econ,
        cls=cls,
        asc=asc,
        gem=gem,
        tier=tier,
        budget_name=budget_name,
        eff_max_div=eff_max_div,
        playstyle=playstyle,
        one_button=one_button,
        mode="batch_native",
        arm_key=str(payload["arm_key"]),
        ep_idx=int(payload["ep_idx"]),
        task=cert_task,
        gear=gear,
        supports=supports,
        spirit_gems=spirit_gems,
        utility_groups=utility_groups,
        combo_pair=combo_pair,
        main_nodes=[int(n) for n in payload["main_nodes"]],
        asc_nodes=[int(n) for n in payload["asc_nodes"]],
        attribute_choices={str(k): int(v) for k, v in (payload.get("attribute_choices") or {}).items()},
        main_count=int(payload.get("main_count", 1) or 1),
        stat_axis=str(payload.get("stat_axis") or ""),
        base_synth_slot_raws=dict(payload.get("base_synth_slot_raws") or {}),
        funnel_telemetry=dict(payload.get("funnel_telemetry") or {}),
    )
    res["ok"] = True
    res["lane_name"] = str(payload["lane_name"])
    res["arm_key"] = str(payload["arm_key"])
    return res


def _gear_to_payload(gear: GearPlan) -> dict[str, Any]:
    return {
        "weapon_type": gear.weapon_type,
        "defense_profile": gear.defense_profile,
        "items": copy.deepcopy(gear.items),
        "estimated_divines": float(gear.estimated_divines),
        "rare_tier": gear.rare_tier,
        "offense_profile": gear.offense_profile,
        "jewel_raw": gear.jewel_raw,
        "unique_jewel_raw": gear.unique_jewel_raw,
        "anoint_notable": gear.anoint_notable,
        "equipped_uniques": copy.deepcopy(gear.equipped_uniques),
        "empty_offhand": bool(gear.empty_offhand),
        "giants_blood_shield": bool(gear.giants_blood_shield),
        "dual_wield": bool(gear.dual_wield),
        "skill_minion_id": str(getattr(gear, "skill_minion_id", "") or ""),
    }


@dataclass
class _LaneState:
    cfg: LaneConfig
    tier: Any
    eff_max_div: float
    archive: MAPElitesArchive
    arch_map: dict[str, tuple[Any, Any, Any]]
    candidate_keys: list[str]
    logical_episodes: int = 0
    tier_c_certified: int = 0
    tier_c_skipped: int = 0
    archive_improvements: int = 0
    new_archetypes: int = 0
    dirty: bool = False


class BatchNativeTrainer:
    """High-throughput batched multi-archetype 6-lane native trainer."""

    def __init__(
        self,
        game_data: GameData,
        economy: EconomySnapshot,
        *,
        lanes: str | Sequence[str | LaneConfig] = "all",
        backend: str = "gpu-megabatch",
        cache_dir: Path = CACHE_DIR,
        archive_paths: Mapping[str, Path] | None = None,
        patch_data_path: Path | str | None = None,
        workers: int = 4,
        batch_size: int = 128,
        candidates_per_task: int = 64,
        top_k_tier_b: int = 16,
        tier_b_boss_runs: int = 16,
        tier_b_map_runs: int = 24,
        tier_b_seed: int = 2026,
        gate_margin: float = nf.DEFAULT_GATE_MARGIN,
        calibration_interval: int = 25,
        gpu_n_trials: int = 256,
        max_tier_c_per_batch: int | None = None,
        class_filter: str | None = None,
        ascendancy_filter: str | None = None,
        skill_filter: str | None = None,
        tag_filter: str | None = None,
        all_skills: bool = True,
        enable_uniques: bool = True,
        reset_archives: bool = False,
        rng_seed: int | None = None,
        run_identity: dict[str, Any] | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        eff_patch_data_path = patch_data_path
        if eff_patch_data_path is None and (self.cache_dir / "poe2_patch_data.bin").is_file():
            eff_patch_data_path = self.cache_dir / "poe2_patch_data.bin"
        if not nf.is_funnel_available(eff_patch_data_path):
            raise RuntimeError(
                "Zero-Lua Rust/GPU Funnel unavailable (check poe2_accel.dll, POE2_USE_RUST_ACCEL, and poe2_patch_data.bin)"
            )
        self.gd = game_data
        self.economy = economy
        self.econ_dict = economy.to_dict()
        self.game_data_cache_dir = (
            self.cache_dir if (self.cache_dir / "gems.json").exists() else CACHE_DIR
        )
        self.requested_backend = str(backend or "rust-native").strip().lower()
        self.eff_backend, self.use_gpu = nf.resolve_funnel_backend(self.requested_backend)
        self.pd = nf.get_shared_patch_data(eff_patch_data_path)
        assert self.pd is not None
        self.gpu_session = nf.get_shared_gpu_session() if self.use_gpu else None
        if self.use_gpu and self.gpu_session is None:
            self.eff_backend, self.use_gpu = "rust-native", False

        self.workers = max(1, int(workers))
        self.batch_size = max(1, int(batch_size))
        self.candidates_per_task = max(8, int(candidates_per_task))
        self.top_k_tier_b = max(1, min(int(top_k_tier_b), self.candidates_per_task))
        self.tier_b_boss_runs = max(4, int(tier_b_boss_runs))
        self.tier_b_map_runs = max(4, int(tier_b_map_runs))
        self.tier_b_seed = int(tier_b_seed)
        self.gate_margin = float(gate_margin)
        self.calibration_interval = max(0, int(calibration_interval))
        self.gpu_n_trials = max(64, int(gpu_n_trials))
        self.max_tier_c_per_batch = (
            max(self.workers, int(max_tier_c_per_batch))
            if max_tier_c_per_batch is not None
            else max(self.workers * 4, 24)
        )
        self.enable_uniques = bool(enable_uniques)
        self.run_identity = run_identity
        self.seed = int(time.time()) % 100_000 if rng_seed is None else int(rng_seed)
        self.rng = random.Random(self.seed)
        self.verified_rules = na.build_verified_rules_config()
        self.incumbent_cache = nf.FunnelIncumbentCache(max_entries=16384)

        # In-memory template caches so cold-start gear/tree synthesis is reused across lanes & cycles
        self._seed_template_cache: dict[tuple[Any, ...], dict[str, Any]] = {}
        self._seed_tree_cache: dict[tuple[Any, ...], tuple[list[int], list[int], dict[str, int]]] = {}

        lane_cfgs = resolve_lanes(lanes)
        self.lane_states: list[_LaneState] = []
        self.lanes_by_name: dict[str, _LaneState] = {}
        ap_map = dict(archive_paths or {})

        for lcfg in lane_cfgs:
            tier = _resolve_tier_with_level(
                BUDGET_TIERS.get(lcfg.budget_name, BUDGET_TIERS["endgame"]),
                lcfg.char_level_override,
            )
            eff_max_div = (
                tier.max_divines
                if lcfg.max_divines_override is None
                else max(0.0, float(lcfg.max_divines_override))
            )
            arch_path = Path(ap_map[lcfg.name]) if lcfg.name in ap_map else lcfg.archive_path(self.cache_dir)
            arch = MAPElitesArchive(path=arch_path)
            if reset_archives and arch_path.exists():
                arch = reset_archive_file(arch_path)
            arch.require_loaded()
            can_equip = self.enable_uniques and tier.allow_uniques and not tier.is_ssf
            archetypes = enumerate_archetypes(
                self.gd,
                class_filter=class_filter,
                ascendancy_filter=ascendancy_filter,
                skill_filter=skill_filter,
                tag_filter=tag_filter,
                all_skills=all_skills,
                one_button=lcfg.one_button,
                item_skills=tuple(
                    g
                    for g in self.gd.active_gems
                    if can_equip
                    and is_item_main_skill(g)
                    and item_skill_source(self.gd, g, self.economy, eff_max_div)
                ),
            )
            toad_curses = toads.SEEDS if (self.enable_uniques and toads.in_budget(tier)) else ()
            archetypes = [r for r in archetypes if not toads.carries(r[2]) or r[2].name in toad_curses]
            arch_map = {f"{asc.name}::{gem.name}": (cls, asc, gem) for cls, asc, gem in archetypes}
            if not arch_map:
                continue
            scored_keys = [
                (compute_skill_ascendancy_affinity(gem, asc, cls, self.gd), f"{asc.name}::{gem.name}")
                for cls, asc, gem in archetypes
            ]
            scored_keys.sort(key=lambda x: -x[0])
            cand_keys = [k for _, k in scored_keys]
            st = _LaneState(
                cfg=lcfg,
                tier=tier,
                eff_max_div=eff_max_div,
                archive=arch,
                arch_map=arch_map,
                candidate_keys=cand_keys,
            )
            self.lane_states.append(st)
            self.lanes_by_name[lcfg.name] = st

        if not self.lane_states:
            raise ValueError("No eligible archetypes found across requested lanes")

    def _pick_profiles_for_arm(
        self,
        lstate: _LaneState,
        cls: Any,
        asc: Any,
        gem: Any,
        parent: ArchiveEntry | None,
        warm_start: ArchiveEntry | None,
    ) -> tuple[str, str]:
        asc_low = asc.name.strip().lower()
        elig_off = eligible_offense_profiles(gem, asc.name)
        off_p = elig_off[0] if elig_off else "hit_crit"
        if parent is not None and parent.offense_profile in elig_off and self.rng.random() < 0.70:
            off_p = parent.offense_profile
        elif len(elig_off) > 1 and self.rng.random() < 0.35:
            off_p = self.rng.choice(elig_off)

        is_bm = asc_low == "blood mage"
        is_lich = asc_low in ("lich", "abyssal lich")
        is_wh = asc_low == "witchhunter"
        if is_lich:
            profs = ("es_hybrid", "evasion_es")
        elif is_wh or is_bm:
            profs = ("life_evasion", "evasion_es", "life_armour")
        elif lstate.cfg.playstyle == "hardcore":
            profs = ("life_armour", "es_hybrid", "evasion_es", "life_evasion")
        else:
            profs = ("evasion_es", "es_hybrid", "life_evasion", "life_armour")

        if parent is not None and parent.defense_profile in profs and self.rng.random() < 0.75:
            def_p = parent.defense_profile
        elif warm_start is not None and warm_start.defense_profile in profs and self.rng.random() < 0.65:
            def_p = warm_start.defense_profile
        else:
            def_p = self.rng.choice(profs)
        return def_p, off_p

    def _prepare_task_context(
        self,
        lstate: _LaneState,
        arm_key: str,
        ep_num: int,
    ) -> dict[str, Any]:
        """Prepare zero-Lua starting loadout + coupled search space for one `(lane, arm_key)`."""
        cls, asc, gem = lstate.arch_map[arm_key]
        tier = lstate.tier
        quest_passives = int(self.gd.constants.get("campaignQuestPassives", 24))
        max_passives = max(20, (tier.character_level - 1) + quest_passives)
        spirit_cap = 150 if tier.rare_tier in ("super_budget", "ssf", "starter") else 190

        parent = lstate.archive.archetypes.get(arm_key)
        verified_parent = parent if (parent is not None and parent.verified is True) else None
        warm_start = None
        if (
            verified_parent is None
            and lstate.archive.archetypes
            and self.rng.random() < WARM_START_USE_PROBABILITY
        ):
            warm_start = _find_compatible_warm_start_elite(
                lstate.archive,
                cls.name,
                asc.name,
                gem.name,
                lstate.cfg.budget_name,
                self.gd,
                playstyle=lstate.cfg.playstyle,
                one_button=lstate.cfg.one_button,
            )

        def_p, off_p = self._pick_profiles_for_arm(lstate, cls, asc, gem, verified_parent, warm_start)
        has_parent_tree = bool(
            verified_parent is not None
            and len(verified_parent.main_nodes) >= 10
            and bool(verified_parent.ascendancy_nodes)
        )
        tpl_key = (lstate.cfg.name, arm_key, def_p, off_p)
        tpl = self._seed_template_cache.get(tpl_key)
        if tpl is None:
            gear_key = (
                gem.name,
                tier.rare_tier,
                int(tier.character_level),
                round(float(lstate.eff_max_div), 1),
                asc.name,
                def_p,
                off_p,
            )
            gear_tpl = self._seed_gear_cache.get(gear_key) if hasattr(self, "_seed_gear_cache") else None
            if gear_tpl is None:
                if not hasattr(self, "_seed_gear_cache"):
                    self._seed_gear_cache = {}
                gear_tpl = synthesize_gear_plan(
                    self.gd,
                    gem,
                    tier_name=tier.rare_tier,
                    char_level=tier.character_level,
                    economy=self.economy,
                    max_divines=lstate.eff_max_div,
                    ascendancy_name=asc.name,
                    defense_profile_override=def_p,
                    offense_profile_override=off_p,
                )
                if len(self._seed_gear_cache) >= 4096:
                    self._seed_gear_cache.pop(next(iter(self._seed_gear_cache)), None)
                self._seed_gear_cache[gear_key] = gear_tpl
            base_raws = {
                str(it.get("slot", "")): str(it.get("raw", ""))
                for it in gear_tpl.items
                if it.get("slot") and "Swap" not in str(it.get("slot", ""))
            }
            sg = get_synergy_graph(self.gd)
            cp = sg.resolve_combo_partner(gem, one_button=lstate.cfg.one_button, weapon_type=gear_tpl.weapon_type)
            sp_gems = _pick_spirit_gems(
                self.gd,
                gem,
                max_spirit=spirit_cap,
                defense_profile=gear_tpl.defense_profile,
                playstyle=lstate.cfg.playstyle,
                weapon_type=gear_tpl.weapon_type,
                offense_profile=gear_tpl.offense_profile,
                gear=gear_tpl,
                one_button=lstate.cfg.one_button,
            )
            u_groups = _pick_utility_skill_groups(
                self.gd,
                gem,
                gem_level=tier.gem_level,
                gem_quality=tier.gem_quality,
                one_button=lstate.cfg.one_button,
                combo_pair=cp,
                spirit_gems=sp_gems,
                max_spirit=spirit_cap,
                weapon_type=gear_tpl.weapon_type,
                offense_profile=gear_tpl.offense_profile,
                ascendancy_name=asc.name,
                gear=gear_tpl,
            )
            m_cnt = _compute_main_skill_count(
                gem,
                sp_gems,
                estimated_spirit=spirit_cap + 60,
                ascendancy_name=asc.name,
                tree_version=self.gd.tree_version,
                one_button=lstate.cfg.one_button,
            )
            seed_mn: list[int] = []
            seed_an: list[int] = []
            seed_ac: dict[str, int] = {}
            if not has_parent_tree:
                tree_key = (
                    int(cls.id),
                    asc.name,
                    gem.name,
                    gear_tpl.weapon_type,
                    gear_tpl.defense_profile,
                    gear_tpl.offense_profile,
                    int(max_passives),
                    int(tier.ascendancy_points),
                    lstate.cfg.playstyle,
                )
                cached_tree = self._seed_tree_cache.get(tree_key)
                if cached_tree is None:
                    cached_tree = nf.build_zero_lua_seed_tree(
                        self.gd,
                        cls,
                        asc,
                        gem,
                        gear_tpl.weapon_type,
                        gear_tpl.defense_profile,
                        tier,
                        max_passives=max_passives,
                        offense_profile=gear_tpl.offense_profile,
                        playstyle=lstate.cfg.playstyle,
                    )
                    if len(self._seed_tree_cache) >= 4096:
                        self._seed_tree_cache.pop(next(iter(self._seed_tree_cache)), None)
                    self._seed_tree_cache[tree_key] = cached_tree
                seed_mn, seed_an, seed_ac = cached_tree
            reserved_u = 0.0 if tier.is_ssf else equipped_lineage_cost(self.gd, {"skills": u_groups}, self.economy)
            sup_allow = None if tier.is_ssf else max(0.0, lstate.eff_max_div - gear_tpl.estimated_divines - reserved_u)
            init_sups = nf.pick_zero_lua_supports(
                self.gd,
                gem,
                tier,
                offense_profile=gear_tpl.offense_profile,
                defense_profile=gear_tpl.defense_profile,
                economy=self.economy,
                support_allowance=sup_allow,
            )
            tpl = {
                "gear": gear_tpl,
                "base_raws": base_raws,
                "combo_pair": cp,
                "spirit_gems": sp_gems,
                "utility_groups": u_groups,
                "main_count": m_cnt,
                "main_nodes": seed_mn,
                "asc_nodes": seed_an,
                "attr_choices": seed_ac,
                "supports": init_sups,
            }
            if len(self._seed_template_cache) >= 4096:
                self._seed_template_cache.pop(next(iter(self._seed_template_cache)), None)
            self._seed_template_cache[tpl_key] = tpl
        elif not has_parent_tree and not tpl.get("main_nodes"):
            gear_tpl = tpl["gear"]
            tree_key = (
                int(cls.id),
                asc.name,
                gem.name,
                gear_tpl.weapon_type,
                gear_tpl.defense_profile,
                gear_tpl.offense_profile,
                int(max_passives),
                int(tier.ascendancy_points),
                lstate.cfg.playstyle,
            )
            cached_tree = self._seed_tree_cache.get(tree_key)
            if cached_tree is None:
                cached_tree = nf.build_zero_lua_seed_tree(
                    self.gd,
                    cls,
                    asc,
                    gem,
                    gear_tpl.weapon_type,
                    gear_tpl.defense_profile,
                    tier,
                    max_passives=max_passives,
                    offense_profile=gear_tpl.offense_profile,
                    playstyle=lstate.cfg.playstyle,
                )
                if len(self._seed_tree_cache) >= 4096:
                    self._seed_tree_cache.pop(next(iter(self._seed_tree_cache)), None)
                self._seed_tree_cache[tree_key] = cached_tree
            tpl["main_nodes"], tpl["asc_nodes"], tpl["attr_choices"] = cached_tree

        gear = copy.deepcopy(tpl["gear"])
        spirit_gems = list(tpl["spirit_gems"])
        utility_groups = copy.deepcopy(tpl["utility_groups"])
        combo_pair = tpl["combo_pair"]
        main_count = int(tpl["main_count"])

        # Start from verified incumbent if present (or warm-start / cached template)
        inc_spec: dict[str, Any] | None = None
        inc_fp: str | None = None
        frozen_exotic_dps = 0.0
        hc_needs_pass = False
        starting_from_incumbent = False
        if verified_parent is not None:
            hc_needs_pass = lstate.cfg.playstyle == "hardcore" and not bool(verified_parent.hc_stress_passed)
            frozen_exotic_dps = float(verified_parent.effective_dps or 0.0)
            p_dict = verified_parent.to_dict()
            inc_fp = nf.incumbent_fingerprint(p_dict)
            inc_spec = saved_priced_spec(verified_parent)
            same_prof = (
                (not verified_parent.defense_profile or def_p == verified_parent.defense_profile)
                and (not verified_parent.offense_profile or off_p == verified_parent.offense_profile)
            )
            starting_from_incumbent = bool(same_prof)
            if verified_parent.equipped_uniques:
                gear_with_inc_u = _apply_saved_uniques(
                    self.gd,
                    gear,
                    list(verified_parent.equipped_uniques),
                    main_skill=gem.name,
                    tier_name=lstate.cfg.budget_name,
                )
                if verified_parent.anoint_notable:
                    gear_with_inc_u.anoint_notable = str(verified_parent.anoint_notable)
                if same_prof:
                    gear = gear_with_inc_u
            elif same_prof and verified_parent.anoint_notable:
                gear.anoint_notable = str(verified_parent.anoint_notable)
            start_mn = (
                [int(n) for n in verified_parent.main_nodes if int(n) != int(cls.start_node_id)][:max_passives]
                if len(verified_parent.main_nodes) >= 10
                else list(tpl["main_nodes"])
            )
            start_an = list(verified_parent.ascendancy_nodes) or list(tpl["asc_nodes"])
            start_ac = nf._default_attr_choices_for_nodes(
                self.gd, cls, gem, start_mn, existing=verified_parent.attribute_choices
            )
            supports = [
                self.gd.support_gems_by_name[n] if n in self.gd.support_gems_by_name else self.gd.gems_by_name[n]
                for n in (verified_parent.supports or ())
                if n in self.gd.support_gems_by_name or n in self.gd.gems_by_name
            ][: tier.support_slots] or list(tpl["supports"])
            if inc_spec is None and not same_prof:
                # Reconstruct incumbent spec faithfully with its saved defense/offense/uniques/anoint
                inc_gear = gear_with_inc_u if verified_parent.equipped_uniques else copy.deepcopy(gear)
                if verified_parent.anoint_notable:
                    inc_gear.anoint_notable = str(verified_parent.anoint_notable)
                inc_cfg = infer_earned_config(
                    HONEST_BOSS_CONFIG,
                    gem,
                    spirit_gems,
                    utility_groups,
                    main_count=main_count,
                    one_button=lstate.cfg.one_button,
                    combo_pair=combo_pair,
                    supports=supports,
                    gear=inc_gear,
                )
                inc_spec = _build_spec_dict(
                    cls,
                    asc,
                    tier.character_level,
                    gem,
                    supports,
                    spirit_gems,
                    inc_gear,
                    list(dict.fromkeys([*start_mn, *start_an])),
                    start_ac,
                    tier.gem_level,
                    tier.gem_quality,
                    inc_cfg,
                    utility_groups=utility_groups,
                    game_data=self.gd,
                    main_count=main_count,
                    one_button=lstate.cfg.one_button,
                )
        elif (
            warm_start is not None
            and warm_start.main_nodes
            and _class_start_distance(self.gd, cls.name, warm_start.class_name) == 0
        ):
            wc = _connected_warm_start_nodes(self.gd, cls.start_node_id, warm_start.main_nodes, max_passives)
            start_mn = wc if len(wc) >= 10 else list(tpl["main_nodes"])
            start_an = list(tpl["asc_nodes"])
            start_ac = nf._default_attr_choices_for_nodes(self.gd, cls, gem, start_mn)
            supports = list(tpl["supports"])
        else:
            start_mn = list(tpl["main_nodes"])
            start_an = list(tpl["asc_nodes"])
            start_ac = dict(tpl["attr_choices"])
            supports = list(tpl["supports"])

        if any(s.name.lower() == "rakiata's flow" for s in supports):
            utility_groups = strip_rakiata_conflicting_utilities(utility_groups)

        earned_cfg = infer_earned_config(
            HONEST_BOSS_CONFIG,
            gem,
            spirit_gems,
            utility_groups,
            main_count=main_count,
            one_button=lstate.cfg.one_button,
            combo_pair=combo_pair,
            supports=supports,
            gear=gear,
        )
        base_spec = _build_spec_dict(
            cls,
            asc,
            tier.character_level,
            gem,
            supports,
            spirit_gems,
            gear,
            list(dict.fromkeys([*start_mn, *start_an])),
            start_ac,
            tier.gem_level,
            tier.gem_quality,
            earned_cfg,
            utility_groups=utility_groups,
            game_data=self.gd,
            main_count=main_count,
            one_button=lstate.cfg.one_button,
        )
        if verified_parent is not None and inc_spec is None:
            inc_spec = base_spec

        rem_div = 0.0 if tier.is_ssf else max(0.0, lstate.eff_max_div - float(gear.estimated_divines))
        space = nf.build_coupled_search_space(
            self.pd,
            self.gd,
            self.economy,
            base_spec,
            cls=cls,
            asc=asc,
            gem=gem,
            gear=gear,
            tier=tier,
            playstyle=lstate.cfg.playstyle,
            max_passives=max_passives,
            remaining_divines=rem_div,
            enable_uniques=self.enable_uniques and tier.allow_uniques and not tier.is_ssf,
            enable_tree=True,
            enable_supports=True,
            enable_affixes=True,
            enable_runes=True,
            enable_anoints=True,
            enable_defense_profiles=False,
            allow_steiner=False,
            frozen_exotic_dps=frozen_exotic_dps,
            max_candidates=self.candidates_per_task,
            rng_seed=self.rng.randint(1, 9_999_999),
        )
        return {
            "lstate": lstate,
            "arm_key": arm_key,
            "ep_num": ep_num,
            "cls": cls,
            "asc": asc,
            "gem": gem,
            "gear": gear,
            "base_raws": tpl["base_raws"],
            "supports": supports,
            "spirit_gems": spirit_gems,
            "utility_groups": utility_groups,
            "combo_pair": combo_pair,
            "main_count": main_count,
            "max_passives": max_passives,
            "space": space,
            "verified_parent": verified_parent,
            "inc_spec": inc_spec,
            "inc_fp": inc_fp,
            "frozen_exotic_dps": frozen_exotic_dps,
            "hc_needs_pass": hc_needs_pass,
            "starting_from_incumbent": starting_from_incumbent,
        }

    def run(
        self,
        *,
        max_seconds: float | None = None,
        max_episodes: int | None = None,
        max_cycles: int | None = None,
        cancel_event: Any = None,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
    ) -> BatchTrainingReport:
        """Run batched multi-archetype training until `max_seconds`, `max_episodes`, or `max_cycles`."""
        from . import patch_data as pdm

        t_start = time.perf_counter()
        if max_seconds is None and max_episodes is None and max_cycles is None:
            max_cycles = 1

        batch_cycles = 0
        logical_episodes = 0
        tier_a_cands_total = 0
        tier_b_reranked_total = 0
        tier_c_certified = 0
        tier_c_skipped = 0
        archive_improvements = 0
        new_archetypes = 0
        hc_stress_checked = 0
        hc_stress_passed = 0
        hc_stress_rejected = 0
        max_xml_drift_pct = 0.0
        tier_a_total_ms = 0.0
        tier_b_total_ms = 0.0
        tier_c_total_ms = 0.0
        space_build_total_ms = 0.0
        used_gpu_any = False

        single_worker: PoBWorker | None = None
        executor: ProcessPoolExecutor | None = None
        if self.workers <= 1 or ProcessPoolExecutor is None:
            single_worker = PoBWorker()
        else:
            executor = ProcessPoolExecutor(max_workers=self.workers)

        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    break
                if max_seconds is not None and (time.perf_counter() - t_start) >= float(max_seconds):
                    break
                if max_episodes is not None and logical_episodes >= int(max_episodes):
                    break
                if max_cycles is not None and batch_cycles >= int(max_cycles):
                    break

                rem_eps = (
                    max(1, int(max_episodes) - logical_episodes)
                    if max_episodes is not None
                    else self.batch_size
                )
                cur_batch_n = min(self.batch_size, rem_eps)

                # ---------------------------------------------------------------
                # STEP 1: Sample `cur_batch_n` diverse (Lane x Archetype) tasks
                # ---------------------------------------------------------------
                t_sp0 = time.perf_counter()
                n_lanes = len(self.lane_states)
                base_q = cur_batch_n // n_lanes
                extra_q = cur_batch_n % n_lanes
                sampled_pairs: list[tuple[_LaneState, str]] = []
                for li, lstate in enumerate(self.lane_states):
                    q = base_q + (1 if ((li + batch_cycles) % n_lanes) < extra_q else 0)
                    if q <= 0:
                        continue
                    warm_keys = [k for k in lstate.candidate_keys if k in lstate.archive.archetypes]
                    cold_keys = [k for k in lstate.candidate_keys if k not in lstate.archive.archetypes]
                    if len(warm_keys) >= 20 and cold_keys:
                        q_cold = max(1, int(round(q * 0.20)))
                        q_warm = max(0, q - q_cold)
                        arms = (
                            lstate.archive.select_batch_ucb1(warm_keys, batch_size=q_warm, rng=self.rng)
                            + lstate.archive.select_batch_ucb1(cold_keys, batch_size=q_cold, rng=self.rng)
                        )
                    else:
                        arms = lstate.archive.select_batch_ucb1(
                            lstate.candidate_keys, batch_size=q, rng=self.rng
                        )
                    for ak in arms:
                        sampled_pairs.append((lstate, ak))

                task_ctxs: list[dict[str, Any]] = []
                all_compiled: list[Any] = []
                task_slices: list[tuple[int, int]] = []
                for idx_t, (lstate, ak) in enumerate(sampled_pairs):
                    ep_num = logical_episodes + idx_t + 1
                    ctx = self._prepare_task_context(lstate, ak, ep_num)
                    space: nf.CoupledSearchSpace = ctx["space"]
                    start_off = len(all_compiled)
                    for cand in space.candidates:
                        all_compiled.append(nf.apply_candidate_to_compiled_spec(space.base_compiled, cand))
                    task_slices.append((start_off, len(all_compiled)))
                    task_ctxs.append(ctx)
                space_build_total_ms += (time.perf_counter() - t_sp0) * 1000.0

                if not task_ctxs or not all_compiled:
                    break

                # ---------------------------------------------------------------
                # STEP 2: Zero-Lua Batch Tier A (ONE Rust calc + ONE CUDA launch!)
                # ---------------------------------------------------------------
                t_a0 = time.perf_counter()
                n_total_builds = len(all_compiled)
                if self.use_gpu and self.gpu_session is not None:
                    all_calcs, gpu_params_buf, _ = pdm.assemble_and_eval_batch(
                        self.pd, all_compiled, n_threads=0, return_gpu_params=True
                    )
                    # Freeze exotic baseline DPS before GPU launch if any build needs_oracle
                    for ti, (s0, s1) in enumerate(task_slices):
                        fdps = float(task_ctxs[ti]["frozen_exotic_dps"] or 0.0)
                        for bi in range(s0, s1):
                            if all_calcs[bi].needs_oracle:
                                anchor = fdps if fdps > 0.0 else (all_calcs[bi].effective_dps if all_calcs[bi].effective_dps > 0.0 else nf.DEFAULT_EXOTIC_FALLBACK_DPS)
                                gpu_params_buf[bi].dps = ctypes.c_float(anchor)
                    gpu_scores, _gpu_ms = _run_single_launch_gpu_tier_a(
                        self.gpu_session,
                        gpu_params_buf,
                        n_total_builds,
                        n_trials=self.gpu_n_trials,
                        seed=self.tier_b_seed + batch_cycles * 31,
                    )
                    if gpu_scores is not None:
                        tier_a_scores = gpu_scores
                        used_gpu_any = True
                    else:
                        tier_a_scores = [
                            _tier_a_cpu_score(
                                all_calcs[bi],
                                task_ctxs[ti]["lstate"].cfg.playstyle,
                                frozen_dps=task_ctxs[ti]["frozen_exotic_dps"],
                            )
                            for ti, (s0, s1) in enumerate(task_slices)
                            for bi in range(s0, s1)
                        ]
                else:
                    all_calcs, _ = pdm.assemble_and_eval_batch(
                        self.pd, all_compiled, n_threads=0, return_gpu_params=False
                    )
                    tier_a_scores = [
                        _tier_a_cpu_score(
                            all_calcs[bi],
                            task_ctxs[ti]["lstate"].cfg.playstyle,
                            frozen_dps=task_ctxs[ti]["frozen_exotic_dps"],
                        )
                        for ti, (s0, s1) in enumerate(task_slices)
                        for bi in range(s0, s1)
                    ]
                tier_a_total_ms += (time.perf_counter() - t_a0) * 1000.0
                tier_a_cands_total += n_total_builds

                # ---------------------------------------------------------------
                # STEP 3: Batch Tier B (Bit-Exact MT19937) + Same-Scale Incumbent Gate
                # ---------------------------------------------------------------
                t_b0 = time.perf_counter()
                # Group Top-K Tier-A survivors & incumbents by playstyle
                ps_groups: dict[str, list[int]] = {}
                for ti, ctx in enumerate(task_ctxs):
                    ps = ctx["lstate"].cfg.playstyle
                    ps_groups.setdefault(ps, []).append(ti)

                tier_c_payloads: list[dict[str, Any]] = []
                for ps, tis in ps_groups.items():
                    surv_eval_stats: list[Any] = []
                    surv_map: list[tuple[int, int]] = []  # (ti, local_cand_idx)
                    inc_reqs: list[dict[str, Any]] = []
                    inc_req_tis: list[int] = []

                    for ti in tis:
                        ctx = task_ctxs[ti]
                        s0, s1 = task_slices[ti]
                        space = ctx["space"]
                        # Rank candidates for task `ti` by Tier-A score
                        local_idxs = list(range(s1 - s0))
                        local_idxs.sort(key=lambda li: -tier_a_scores[s0 + li])
                        top_local = local_idxs[: self.top_k_tier_b]
                        for li in top_local:
                            calc = all_calcs[s0 + li]
                            st = nf.calc_to_funnel_eval_stats(
                                calc,
                                verified_meta=space.verified_meta,
                                frozen_exotic_dps=ctx["frozen_exotic_dps"],
                            )
                            surv_eval_stats.append(st)
                            surv_map.append((ti, li))

                        if ctx["verified_parent"] is not None and ctx["inc_spec"] is not None:
                            inc_reqs.append({
                                "spec": ctx["inc_spec"],
                                "archetype_key": ctx["arm_key"],
                                "budget_tier": ctx["lstate"].cfg.budget_name,
                                "fingerprint": ctx["inc_fp"],
                                "verified_meta": space.verified_meta,
                                "frozen_exotic_dps": ctx["frozen_exotic_dps"],
                            })
                            inc_req_tis.append(ti)

                    # ONE parallel Rust Tier-B batch for all Top-K survivors in this playstyle!
                    tb_results = (
                        na.eval_tier_b_batch(
                            surv_eval_stats,
                            verified_rules=self.verified_rules,
                            playstyle=ps,
                            boss_runs=self.tier_b_boss_runs,
                            map_runs=self.tier_b_map_runs,
                            seed=self.tier_b_seed,
                            n_threads=0,
                        )
                        if surv_eval_stats
                        else []
                    )
                    tier_b_reranked_total += len(tb_results)

                    # ONE batch incumbent Tier-B lookup/eval on the exact same Tier-B scale!
                    inc_tb_by_ti: dict[int, float] = {}
                    if inc_reqs:
                        inc_res_list = self.incumbent_cache.score_incumbents_batch(
                            self.pd,
                            inc_reqs,
                            playstyle=ps,
                            verified_rules=self.verified_rules,
                            boss_runs=self.tier_b_boss_runs,
                            map_runs=self.tier_b_map_runs,
                            seed=self.tier_b_seed,
                            n_threads=0,
                        )
                        for ti_inc, r_inc in zip(inc_req_tis, inc_res_list):
                            if r_inc.get("ok") is not False:
                                inc_tb_by_ti[ti_inc] = float(r_inc["tier_b_fitness"])

                    # Pick #1 Tier-B winner per task and apply Same-Scale Incumbent Gate!
                    best_by_ti: dict[int, tuple[float, int, dict[str, Any]]] = {}
                    for (ti, li), tb in zip(surv_map, tb_results):
                        fit_tb = float(tb["tier_b_fitness"])
                        prev = best_by_ti.get(ti)
                        if prev is None or fit_tb > prev[0]:
                            best_by_ti[ti] = (fit_tb, li, tb)

                    for ti in tis:
                        ctx = task_ctxs[ti]
                        lstate: _LaneState = ctx["lstate"]
                        arm_key: str = ctx["arm_key"]
                        ep_num: int = ctx["ep_num"]
                        space: nf.CoupledSearchSpace = ctx["space"]
                        best_pack = best_by_ti.get(ti)
                        if best_pack is None:
                            tier_c_skipped += 1
                            lstate.tier_c_skipped += 1
                            lstate.logical_episodes += 1
                            logical_episodes += 1
                            continue

                        win_tb, win_li, win_tb_dict = best_pack
                        win_cand = space.candidates[win_li]
                        inc_tb = inc_tb_by_ti.get(ti)
                        is_calib = bool(
                            self.calibration_interval > 0
                            and ep_num > 0
                            and (ep_num % self.calibration_interval == 0)
                        )
                        if (
                            ctx.get("starting_from_incumbent")
                            and inc_tb is not None
                            and not is_calib
                            and not ctx["hc_needs_pass"]
                        ):
                            if win_cand.edit_id == 0:
                                do_cert, gate_reason = False, "noop_baseline_skip"
                            else:
                                # Direct mutation around incumbent must show genuine Tier-B gain
                                # (respecting negative gate_margin in strict-gate tests as well)
                                min_gain = max(0.5, -float(self.gate_margin))
                                if win_tb >= inc_tb + min_gain:
                                    do_cert, gate_reason = True, "passed_local_improvement_gate"
                                else:
                                    do_cert, gate_reason = False, "no_tier_b_improvement"
                        else:
                            do_cert, gate_reason = nf.FunnelIncumbentCache.should_certify(
                                win_tb,
                                inc_tb,
                                gate_margin=self.gate_margin,
                                is_calibration_probe=is_calib,
                                hc_needs_pass=ctx["hc_needs_pass"],
                            )
                        if not do_cert:
                            # Filtered BEFORE touching LuaJIT (0 Lua calls!)
                            tier_c_skipped += 1
                            lstate.tier_c_skipped += 1
                            lstate.logical_episodes += 1
                            logical_episodes += 1
                            arch = lstate.archive
                            arch.total_episodes += 1
                            arch.arm_pulls[arm_key] = arch.arm_pulls.get(arm_key, 0) + 1
                            if ctx["verified_parent"] is not None:
                                arch.arm_reward_sum[arm_key] = arch.arm_reward_sum.get(arm_key, 0.0) + float(
                                    ctx["verified_parent"].fitness
                                )
                            arch.arm_stale_pulls[arm_key] = arch.arm_stale_pulls.get(arm_key, 0) + 1
                            sk_nm = ctx["gem"].name
                            arch.skill_stale_pulls[sk_nm] = arch.skill_stale_pulls.get(sk_nm, 0) + 1
                            lstate.dirty = True
                            continue

                        # Passed same-scale Tier-B gate -> materialize & enqueue for parallel Tier C!
                        mat = nf.materialize_funnel_winner(
                            space,
                            win_cand,
                            game_data=self.gd,
                            economy=self.economy,
                            cls=ctx["cls"],
                            asc=ctx["asc"],
                            gem=ctx["gem"],
                            gear=ctx["gear"],
                            supports=ctx["supports"],
                            tier=lstate.tier,
                            max_passives=ctx["max_passives"],
                            eff_max_div=lstate.eff_max_div,
                        )
                        vp = ctx["verified_parent"]
                        cell_best = {
                            c_k: float(e.fitness)
                            for c_k, e in lstate.archive.cells.items()
                            if e.verified is True
                        }
                        # Sort priority: brand-new archetypes & biggest Tier-B margin first
                        margin_gain = (win_tb - inc_tb) if inc_tb is not None else 1000.0
                        tier_c_payloads.append({
                            "_priority": margin_gain,
                            "cache_dir": str(self.cache_dir),
                            "game_data_cache_dir": str(self.game_data_cache_dir),
                            "economy": self.econ_dict,
                            "lane_name": lstate.cfg.name,
                            "arm_key": arm_key,
                            "ep_idx": ep_num,
                            "class_id": int(ctx["cls"].id),
                            "ascendancy_name": ctx["asc"].name,
                            "main_skill": ctx["gem"].name,
                            "budget_name": lstate.cfg.budget_name,
                            "char_level_override": lstate.cfg.char_level_override,
                            "eff_max_div": lstate.eff_max_div,
                            "playstyle": lstate.cfg.playstyle,
                            "one_button": lstate.cfg.one_button,
                            "seed": self.rng.randint(1, 9_999_999),
                            "gear": _gear_to_payload(mat["gear"]),
                            "supports": [s.name for s in mat["supports"]],
                            "spirit_gems": [s.name for s in ctx["spirit_gems"]],
                            "utility_groups": ctx["utility_groups"],
                            "combo_partner": ctx["combo_pair"].partner_skill if ctx["combo_pair"] is not None else "",
                            "main_nodes": mat["main_nodes"],
                            "asc_nodes": mat["asc_nodes"],
                            "attribute_choices": mat["attribute_choices"],
                            "main_count": ctx["main_count"],
                            "base_synth_slot_raws": ctx["base_raws"],
                            "archive_best_fitness": float(vp.fitness) if vp is not None else None,
                            "archive_cell_best_by_cell": cell_best,
                            "archive_incumbent_hc_passed": bool(vp.hc_stress_passed) if vp is not None else False,
                            "run_identity": self.run_identity,
                            "funnel_telemetry": {
                                "backend": "gpu-megabatch" if used_gpu_any else self.eff_backend,
                                "used_gpu": bool(used_gpu_any),
                                "tier_a_candidates": len(space.candidates),
                                "tier_b_reranked": min(self.top_k_tier_b, len(space.candidates)),
                                "incumbent_tier_b": round(float(inc_tb), 3) if inc_tb is not None else None,
                                "winner_tier_b": round(float(win_tb), 3),
                                "winner_edit_id": int(win_cand.edit_id),
                                "winner_label": str(win_cand.label),
                                "gate_reason": gate_reason,
                                "needs_oracle": bool(win_tb_dict.get("needs_oracle", False)),
                            },
                        })
                tier_b_total_ms += (time.perf_counter() - t_b0) * 1000.0

                # ---------------------------------------------------------------
                # STEP 4: Parallel Tier-C Live PoB2 Certification + #8 HC Stress Gate
                # ---------------------------------------------------------------
                if tier_c_payloads:
                    # Interleave finalists round-robin across all active lanes (each lane sorted by
                    # highest Tier-B margin / brand-new first) so no single lane starves the others!
                    by_lane_pay: dict[str, list[dict[str, Any]]] = {}
                    for p in tier_c_payloads:
                        by_lane_pay.setdefault(str(p["lane_name"]), []).append(p)
                    for lst in by_lane_pay.values():
                        lst.sort(key=lambda p: -float(p.pop("_priority", 0.0)))
                    lane_order_pay = [ls.cfg.name for ls in self.lane_states if ls.cfg.name in by_lane_pay]
                    interleaved: list[dict[str, Any]] = []
                    pos_by_lane = {ln: 0 for ln in lane_order_pay}
                    while len(interleaved) < min(len(tier_c_payloads), self.max_tier_c_per_batch):
                        progressed = False
                        for ln in lane_order_pay:
                            idx_l = pos_by_lane[ln]
                            lst_l = by_lane_pay[ln]
                            if idx_l < len(lst_l):
                                interleaved.append(lst_l[idx_l])
                                pos_by_lane[ln] = idx_l + 1
                                progressed = True
                                if len(interleaved) >= self.max_tier_c_per_batch:
                                    break
                        if not progressed:
                            break
                    tier_c_payloads = interleaved

                    t_c0 = time.perf_counter()
                    cert_results: list[dict[str, Any]] = []
                    if single_worker is not None:
                        for pay in tier_c_payloads:
                            if max_seconds is not None and (time.perf_counter() - t_start) >= float(max_seconds) and cert_results:
                                break
                            cert_results.append(_certify_batch_finalist_in_process(single_worker, self.gd, pay))
                    elif executor is not None:
                        futs = [executor.submit(_certify_batch_finalist_worker, pay) for pay in tier_c_payloads]
                        for fut in as_completed(futs):
                            try:
                                cert_results.append(fut.result())
                            except Exception as exc:
                                cert_results.append({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                    tier_c_total_ms += (time.perf_counter() - t_c0) * 1000.0

                    for cres in cert_results:
                        l_name = str(cres.get("lane_name") or "")
                        lstate = self.lanes_by_name.get(l_name)
                        if lstate is None:
                            continue
                        logical_episodes += 1
                        lstate.logical_episodes += 1
                        if not cres.get("ok") or not isinstance(cres.get("entry"), dict):
                            continue
                        tier_c_certified += 1
                        lstate.tier_c_certified += 1

                        drift_v = float(cres.get("max_xml_drift_pct", 0.0) or 0.0)
                        if drift_v > max_xml_drift_pct:
                            max_xml_drift_pct = drift_v

                        adv = cres.get("adversarial_stress")
                        if isinstance(adv, dict) and adv.get("ran"):
                            hc_stress_checked += 1
                            if adv.get("passed"):
                                hc_stress_passed += 1
                            else:
                                hc_stress_rejected += 1

                        entry = ArchiveEntry.from_dict(cres["entry"])
                        had_prev = entry.archetype_key in lstate.archive.archetypes and (
                            lstate.archive.archetypes[entry.archetype_key].verified is True
                        )
                        imp_cell, imp_arch = lstate.archive.record(entry)
                        lstate.dirty = True
                        if imp_arch or imp_cell:
                            archive_improvements += 1
                            lstate.archive_improvements += 1
                            if not had_prev and imp_arch:
                                new_archetypes += 1
                                lstate.new_archetypes += 1

                # Atomic archive save for every modified lane
                for lstate in self.lane_states:
                    if lstate.dirty:
                        lstate.archive.save()
                        lstate.dirty = False

                batch_cycles += 1
                if progress_cb is not None:
                    el = max(1e-6, time.perf_counter() - t_start)
                    progress_cb({
                        "batch_cycles": batch_cycles,
                        "logical_episodes": logical_episodes,
                        "tier_a_candidates_evaluated": tier_a_cands_total,
                        "tier_b_reranked": tier_b_reranked_total,
                        "tier_c_certified": tier_c_certified,
                        "tier_c_skipped": tier_c_skipped,
                        "archive_improvements": archive_improvements,
                        "new_archetypes": new_archetypes,
                        "elapsed_seconds": round(el, 2),
                        "episodes_per_hour": round(logical_episodes / el * 3600.0, 1),
                        "builds_evaluated_per_sec": round(tier_a_cands_total / el, 1),
                    })
        finally:
            if single_worker is not None:
                try:
                    single_worker.close()
                except Exception:
                    pass
            if executor is not None:
                try:
                    executor.shutdown(wait=True)
                except Exception:
                    pass
            for lstate in self.lane_states:
                if lstate.dirty:
                    lstate.archive.save()
                    lstate.dirty = False

        elapsed = max(1e-6, time.perf_counter() - t_start)
        total_gated = tier_c_certified + tier_c_skipped
        skip_rate = (tier_c_skipped / total_gated) if total_gated > 0 else 0.0
        cache_st = self.incumbent_cache.stats()

        per_lane: dict[str, dict[str, Any]] = {}
        for lstate in self.lane_states:
            best_fit = max(
                (float(e.fitness) for e in lstate.archive.archetypes.values() if e.verified is True),
                default=0.0,
            )
            per_lane[lstate.cfg.name] = {
                "logical_episodes": lstate.logical_episodes,
                "tier_c_certified": lstate.tier_c_certified,
                "tier_c_skipped": lstate.tier_c_skipped,
                "archive_improvements": lstate.archive_improvements,
                "new_archetypes": lstate.new_archetypes,
                "archetypes_total": len(lstate.archive.archetypes),
                "cells_filled": len(lstate.archive.cells),
                "best_fitness": round(best_fit, 2),
                "archive_path": str(lstate.archive.path),
            }

        return BatchTrainingReport(
            elapsed_seconds=elapsed,
            backend="gpu-megabatch" if used_gpu_any else self.eff_backend,
            requested_backend=self.requested_backend,
            used_gpu=used_gpu_any,
            lanes=[ls.cfg.name for ls in self.lane_states],
            batch_cycles=batch_cycles,
            logical_episodes=logical_episodes,
            tier_a_candidates_evaluated=tier_a_cands_total,
            tier_b_reranked=tier_b_reranked_total,
            tier_c_certified=tier_c_certified,
            tier_c_skipped=tier_c_skipped,
            tier_c_skip_rate=skip_rate,
            archive_improvements=archive_improvements,
            new_archetypes=new_archetypes,
            hc_stress_checked=hc_stress_checked,
            hc_stress_passed=hc_stress_passed,
            hc_stress_rejected=hc_stress_rejected,
            episodes_per_hour=(logical_episodes / elapsed) * 3600.0,
            builds_evaluated_per_sec=tier_a_cands_total / elapsed,
            max_xml_drift_pct=max_xml_drift_pct,
            tier_a_total_ms=tier_a_total_ms,
            tier_b_total_ms=tier_b_total_ms,
            tier_c_total_ms=tier_c_total_ms,
            space_build_total_ms=space_build_total_ms,
            incumbent_cache_hits=cache_st["hits"],
            incumbent_cache_misses=cache_st["misses"],
            per_lane=per_lane,
        )


def run_batch_training(
    *,
    lanes: str | Sequence[str | LaneConfig] = "all",
    backend: str = "gpu-megabatch",
    seconds: float | None = None,
    episodes: int | None = None,
    cycles: int | None = None,
    workers: int = 4,
    batch_size: int = 128,
    candidates_per_task: int = 64,
    cache_dir: Path = CACHE_DIR,
    archive_paths: Mapping[str, Path] | None = None,
    patch_data_path: Path | str | None = None,
    game_data: GameData | None = None,
    economy: EconomySnapshot | None = None,
    league: str = "Standard",
    class_filter: str | None = None,
    ascendancy_filter: str | None = None,
    skill_filter: str | None = None,
    tag_filter: str | None = None,
    all_skills: bool = True,
    enable_uniques: bool = True,
    reset_archives: bool = False,
    gate_margin: float = nf.DEFAULT_GATE_MARGIN,
    calibration_interval: int = 25,
    max_tier_c_per_batch: int | None = None,
    rng_seed: int | None = None,
    cancel_event: Any = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
) -> BatchTrainingReport:
    """Convenience entrypoint for Stage-3 batched multi-archetype 6-lane native training."""
    cdir = Path(cache_dir)
    gd_cache = cdir if (cdir / "gems.json").exists() else CACHE_DIR
    econ_cache = cdir if (cdir / f"economy_{league}.json").exists() else CACHE_DIR
    gd = game_data or load_game_data(gd_cache, auto_extract=True)
    econ = economy or load_economy_snapshot(league=league, cache_dir=econ_cache, allow_network=False)
    trainer_obj = BatchNativeTrainer(
        gd,
        econ,
        lanes=lanes,
        backend=backend,
        cache_dir=cache_dir,
        archive_paths=archive_paths,
        patch_data_path=patch_data_path,
        workers=workers,
        batch_size=batch_size,
        candidates_per_task=candidates_per_task,
        gate_margin=gate_margin,
        calibration_interval=calibration_interval,
        max_tier_c_per_batch=max_tier_c_per_batch,
        class_filter=class_filter,
        ascendancy_filter=ascendancy_filter,
        skill_filter=skill_filter,
        tag_filter=tag_filter,
        all_skills=all_skills,
        enable_uniques=enable_uniques,
        reset_archives=reset_archives,
        rng_seed=rng_seed,
    )
    return trainer_obj.run(
        max_seconds=seconds,
        max_episodes=episodes,
        max_cycles=cycles,
        cancel_event=cancel_event,
        progress_cb=progress_cb,
    )
