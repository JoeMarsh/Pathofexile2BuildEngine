"""Improve a saved build by small edits to the exact loadout that was priced.

A normal try generates a whole build and prices it once, in about a minute. This starts from the stored loadout.
The simulator itself takes a fraction of a second, so each small edit (a passive, the anoint, a mod on a rare, a
support) is judged by its simulated score, with the edit's stat changes applied to the encounter that was already
priced. Edits that help are stacked. The result is kept only when the complete scoring path (verification, rotation
pricing and simulation) says that the build got better.
"""
from __future__ import annotations

import inspect
import json
import os
import re
import time
from copy import deepcopy
from dataclasses import fields, replace
from typing import Any

import networkx as nx

from . import coins, energy_trigger, mark_search, sim, trainer
from .archive_reprice import Rejected, reprice_entry, restore_priced_build
from .boss_states import boss_in_presence
from .dependency_search import alternatives, variant_trials
from .rotation_optimizer import is_instant
from .rotation_payments import scored_evaluation
from .scoring import joint_fitness, score_evaluation
from .support_recovery import _eligible
from .tree_recovery import _graph, exchange_main_set_path, exchange_path, tree_issues

REACH = 5
MIN_GAIN = 0.1  # Below this a gain is as likely to be a rounding step in the simulator as a better build.
TILTS = (2.0, 9.0)  # Points per e-fold of survival when ranking ideas, against 7 for damage. Only the order depends on it.
DAMAGE = 7.0
SCREEN_RUNS = {"boss_runs": 400, "map_runs": 280}
ROUGH_SCREEN_RUNS = {"boss_runs": 100, "map_runs": 70}
ROUGH_MARGIN = 1.8
SCREEN_SEED = 73_000  # Not the seed that decides, so an edit cannot win by fitting the deciding fights.
PER_KIND = {"affix": 10, "anoint": 6, "coin": 6, "tree": 14, "support": 8, "pack": 4}
ANOINT = re.compile(r"Allocates ([^\n]+)")
NUMBER = re.compile(r"\d+(?:\.\d+)?")
FULL_PRICE = 14.0  # Seconds to keep for the last complete pricing.
# Groups that cost no time of their own in the rotation, or that it pays for apart from the other second skills.
OWN_TIME = ("clear", "set-2 clear", "travel (", "setup (", "ascendancy (", "item (", "trigger", "combo (", "charge generator")
SPARE_TRIES = 3  # Each one is priced in full.
CHOICE_SHARE = 0.65  # Of the time stays for the other edits. Only Master at Arms has more than a handful of choices.
WITHER = "Withering Presence"

# Search backend configuration (`--backend` / `POE2_SEARCH_BACKEND`)
VALID_SEARCH_BACKENDS: tuple[str, ...] = ("auto", "python", "rust-native", "gpu-megabatch")
ARCHIVE_SCREEN_MARGIN: float = 6.0  # Safe fitness margin below archive best so borderline real winners are never dropped.
NATIVE_SCREEN_MIN_DELTA: float = 1e-6  # Minimum native-scale gain over baseline required before certifying a finalist.
NATIVE_PLAUSIBLE_GAIN_MIN: float = 4.0  # Floor on plausible official 0..100 gain for any positive native improvement.
NATIVE_PLAUSIBLE_GAIN_MAX: float = 20.0  # Ceiling on plausible official 0..100 gain from one local beam refinement.
NATIVE_PLAUSIBLE_GAIN_SCALE: float = 0.5  # Conservative conversion from native screen delta to official fitness points.

# #8 Hardcore / Top-Tier Finalist Adversarial Stress Gate (disjoint seed; ~21 ms via Wave-2 Kernel D C sim)
ADVERSARIAL_STRESS_SEED: int = 842_117
HC_ADVERSARIAL_BOSS_RUNS: int = 360
HC_ADVERSARIAL_MAP_RUNS: int = 240
SC_ADVERSARIAL_BOSS_RUNS: int = 180
SC_ADVERSARIAL_MAP_RUNS: int = 140
HC_STRESS_MIN_BOSS_DEATHLESS: float = 0.99
HC_STRESS_MIN_MAP_DEATHLESS: float = 0.985
SC_STRESS_MIN_MAP_DEATHLESS: float = 0.75
SC_STRESS_MAX_BOSS_ONESHOT_RATE: float = 0.35
SC_STRESS_MIN_BOSS_KILL_RATE: float = 0.50
SC_TOP_TIER_FINALIST_FITNESS: float = 70.0


def normalize_search_backend(backend: str | None = None) -> str:
    """Validate and normalize the requested search backend (honoring `POE2_SEARCH_BACKEND` when omitted)."""
    raw = os.environ.get("POE2_SEARCH_BACKEND", "auto") if backend is None else backend
    norm = str(raw or "auto").strip().lower() or "auto"
    if norm not in VALID_SEARCH_BACKENDS:
        raise ValueError(
            f"Unknown search backend {backend!r}. Choose from: {', '.join(VALID_SEARCH_BACKENDS)}"
        )
    return norm


def _native_search_available() -> bool:
    """Safely check whether Arch-5 native Rust coupled beam search is available (100% Pyodide/WASM safe)."""
    try:
        from . import native_search

        return bool(native_search.is_available())
    except Exception:
        return False


def resolve_search_backend(
    backend: str | None = None,
    *,
    fallback_if_unavailable: bool = True,
) -> tuple[str, str, str | None]:
    """Return `(effective_backend, requested_backend, fallback_reason)`.

    - `"auto"` keeps existing Wave-2 + drop-in Rust CSR/ModDB without activating the Arch-5 coupled beam.
    - `"rust-native"` and `"gpu-megabatch"` activate Arch-5 coupled beam when `native_search.is_available()`
      is True, and fall back cleanly to `"python"` when unavailable (Pyodide/WASM or missing DLL).
    """
    requested = normalize_search_backend(backend)
    if requested in ("auto", "python"):
        return requested, requested, None
    if fallback_if_unavailable and not _native_search_available():
        return "python", requested, "native_search_unavailable"
    return requested, requested, None


def run_finalist_adversarial_stress_gate(
    encounter: Any,
    *,
    playstyle: str,
    boss_runs: int | None = None,
    map_runs: int | None = None,
    seed: int = ADVERSARIAL_STRESS_SEED,
) -> dict[str, Any]:
    """High-precision adversarial stress verification strictly for archive-beating HC / top-tier SC finalists.

    Runs on a disjoint adversarial seed via Wave-2 Kernel D C sim (~21 ms for 360 boss / 240 map HC runs)
    to reject lucky-seed glass cannons with worst-case lethal streaks before storing in the archive.
    """
    ps = "hardcore" if str(playstyle or "").strip().lower() in ("hardcore", "hc") else "softcore"
    if encounter is None or not callable(getattr(encounter, "simulate", None)):
        return {
            "ran": False,
            "passed": True,
            "playstyle": ps,
            "reasons": [],
            "skipped": "no_encounter",
        }
    b_runs = int(boss_runs if boss_runs is not None else (HC_ADVERSARIAL_BOSS_RUNS if ps == "hardcore" else SC_ADVERSARIAL_BOSS_RUNS))
    m_runs = int(map_runs if map_runs is not None else (HC_ADVERSARIAL_MAP_RUNS if ps == "hardcore" else SC_ADVERSARIAL_MAP_RUNS))
    rep = encounter.simulate(seed=int(seed), boss_runs=b_runs, map_runs=m_runs)
    boss = getattr(rep, "pinnacle_boss", None)
    maps = getattr(rep, "t15_map", None)
    hc_stress = getattr(rep, "hc_stress", None)

    boss_done = max(1, int(getattr(boss, "runs", b_runs) or b_runs))
    boss_one_shots = int(getattr(boss, "one_shot_deaths", 0) or 0)
    boss_one_shot_rate = boss_one_shots / boss_done
    boss_deathless = float(
        getattr(boss, "deathless_rate", None)
        if getattr(boss, "deathless_rate", None) is not None
        else getattr(boss, "survival_rate", 1.0)
    )
    boss_kill_rate = float(getattr(boss, "kill_rate", 1.0))
    map_deathless = float(
        getattr(maps, "deathless_rate", None)
        if getattr(maps, "deathless_rate", None) is not None
        else getattr(maps, "survival_rate", 1.0)
    )
    all_hc_maps_ok = bool(getattr(maps, "all_hc_scenarios_passed", True))
    hc_det_ok = True if hc_stress is None else bool(getattr(hc_stress, "passed", True))

    reasons: list[str] = []
    if ps == "hardcore":
        if not hc_det_ok:
            reasons.append("hc_deterministic_stress_failed")
        if boss_one_shots > 0:
            reasons.append(f"hc_boss_oneshots:{boss_one_shots}/{boss_done}")
        if boss_deathless < HC_STRESS_MIN_BOSS_DEATHLESS:
            reasons.append(f"hc_boss_deathless:{boss_deathless:.4f}<{HC_STRESS_MIN_BOSS_DEATHLESS}")
        if map_deathless < HC_STRESS_MIN_MAP_DEATHLESS:
            reasons.append(f"hc_map_deathless:{map_deathless:.4f}<{HC_STRESS_MIN_MAP_DEATHLESS}")
        if not all_hc_maps_ok:
            reasons.append("hc_map_scenarios_failed")
    else:
        if map_deathless < SC_STRESS_MIN_MAP_DEATHLESS:
            reasons.append(f"sc_map_deathless:{map_deathless:.4f}<{SC_STRESS_MIN_MAP_DEATHLESS}")
        if boss_one_shot_rate > SC_STRESS_MAX_BOSS_ONESHOT_RATE:
            reasons.append(f"sc_boss_oneshot_rate:{boss_one_shot_rate:.4f}>{SC_STRESS_MAX_BOSS_ONESHOT_RATE}")
        if boss_kill_rate < SC_STRESS_MIN_BOSS_KILL_RATE:
            reasons.append(f"sc_boss_kill_rate:{boss_kill_rate:.4f}<{SC_STRESS_MIN_BOSS_KILL_RATE}")

    return {
        "ran": True,
        "passed": len(reasons) == 0,
        "playstyle": ps,
        "seed": int(seed),
        "boss_runs": b_runs,
        "map_runs": m_runs,
        "boss_deathless_rate": round(boss_deathless, 4),
        "boss_one_shot_deaths": boss_one_shots,
        "boss_kill_rate": round(boss_kill_rate, 4),
        "map_deathless_rate": round(map_deathless, 4),
        "hc_deterministic_passed": hc_det_ok,
        "all_hc_scenarios_passed": all_hc_maps_ok,
        "reasons": reasons,
    }


def _should_run_adversarial_stress(
    playstyle: str,
    *,
    fitness: float,
    boss_runs: int,
    archive_best_fitness: float | None = None,
    hc_passed_gain: bool = False,
) -> bool:
    ps = "hardcore" if str(playstyle or "").strip().lower() in ("hardcore", "hc") else "softcore"
    beats_archive = (
        archive_best_fitness is None
        or float(fitness) >= float(archive_best_fitness)
        or hc_passed_gain
    )
    if not beats_archive:
        return False
    if ps == "hardcore":
        return True
    return float(fitness) >= SC_TOP_TIER_FINALIST_FITNESS and int(boss_runs) >= 100


def _sync_unique_items_on_entry(
    entry: Any,
    spec: dict[str, Any],
    base_spec: dict[str, Any],
    economy: Any,
) -> float:
    """Sync any newly added uniques in `spec` onto `entry.equipped_uniques` and return extra divine cost."""
    old_by_slot = {str(i.get("slot") or ""): str(i.get("raw") or "") for i in (base_spec.get("items") or ())}
    existing = {str(u.get("slot") or ""): dict(u) for u in (getattr(entry, "equipped_uniques", None) or ())}
    extra_div = 0.0
    changed = False
    for it in spec.get("items") or ():
        slot = str(it.get("slot") or "")
        raw_txt = str(it.get("raw") or "")
        if not slot or "Rarity: UNIQUE" not in raw_txt or raw_txt == old_by_slot.get(slot, ""):
            continue
        lines = [ln.strip() for ln in raw_txt.splitlines() if ln.strip()]
        uname = lines[1] if len(lines) >= 2 and lines[0].startswith("Rarity:") else ""
        if not uname:
            continue
        price = 0.0
        if economy is not None and hasattr(economy, "price_of_unique"):
            try:
                price = max(0.0, float(economy.price_of_unique(uname) or 0.0))
            except Exception:
                price = 0.0
        existing[slot] = {"slot": slot, "name": uname, "divines": round(price, 3)}
        extra_div += price
        changed = True
    if spec.get("uniqueJewel") and spec.get("uniqueJewel") != base_spec.get("uniqueJewel"):
        raw_j = str(spec["uniqueJewel"])
        lines = [ln.strip() for ln in raw_j.splitlines() if ln.strip()]
        uname = lines[1] if len(lines) >= 2 and lines[0].startswith("Rarity:") else ""
        if uname:
            price = 0.0
            if economy is not None and hasattr(economy, "price_of_unique"):
                try:
                    price = max(0.0, float(economy.price_of_unique(uname) or 0.0))
                except Exception:
                    price = 0.0
            existing["Unique Jewel"] = {"slot": "Unique Jewel", "name": uname, "divines": round(price, 3)}
            entry.spatial_jewel_raw = raw_j
            extra_div += price
            changed = True
    if changed:
        entry.equipped_uniques = list(existing.values())
    return extra_div


def _synthetic_sim_dict_from_entry(raw: dict[str, Any]) -> dict[str, Any]:
    """Build a minimal sim telemetry dict from an already-priced entry when live reprice is skipped."""
    return {
        "pinnacle_boss": {
            "kill_rate": float(raw.get("pinnacle_kill_rate") or 0.0),
            "first_attempt_rate": float(raw.get("pinnacle_first_attempt_rate") or 0.0),
            "deathless_rate": float(raw.get("pinnacle_deathless_rate") or 0.0),
            "kills_per_hour": float(raw.get("pinnacle_kills_per_hour") or 0.0),
            "avg_ttk_s": float(raw.get("pinnacle_ttk") or 0.0),
            "mana_uptime": float(raw.get("mana_uptime") or 1.0),
        },
        "t15_map": {
            "maps_per_hour": float(raw.get("maps_per_hour") or 0.0),
            "survival_rate": float(raw.get("map_survival_rate") or 0.0),
            "deathless_rate": float(raw.get("map_survival_rate") or 0.0),
            "xp_efficiency_factor": float(raw.get("map_xp_efficiency") or 1.0),
        },
        "combined_sim_score": float(raw.get("sim_combined") or 0.0),
        "bosser_sim_score": float(raw.get("sim_bosser") or 0.0),
        "mapper_sim_score": float(raw.get("sim_mapper") or 0.0),
        "tank_sim_score": float(raw.get("sim_tank") or 0.0),
    }


def _native_max_plausible_gain(screen_delta: float) -> float:
    """Map a positive native Rust screen delta (`-180..+180` scale) to a conservative official `0..100` gain ceiling."""
    if screen_delta <= NATIVE_SCREEN_MIN_DELTA:
        return 0.0
    return min(
        NATIVE_PLAUSIBLE_GAIN_MAX,
        max(NATIVE_PLAUSIBLE_GAIN_MIN, float(screen_delta) * NATIVE_PLAUSIBLE_GAIN_SCALE),
    )


def refine_with_native_beam(
    worker,
    gd,
    economy,
    raw: dict[str, Any],
    *,
    backend: str,
    seed: int,
    boss_runs: int,
    map_runs: int,
    archive_best_fitness: float | None = None,
    archive_screen_margin: float = ARCHIVE_SCREEN_MARGIN,
    rounds: int = 3,
    top_k_certify: int = 1,
    max_divines: float | None = None,
    enable_adversarial_stress: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run Arch-5 coupled multi-layer beam first with a scale-invariant archive-threshold gate.

    `poe2_search::combat_fitness` scores candidates on its own `-180..+180` scale, while
    `archive_best_fitness` and `raw['fitness']` live on official `scoring.py`'s `0..100` scale.
    We NEVER compare raw `screen_best_fitness` against `archive_best_fitness - margin`. Instead:
    - Skip immediately if `entry_fitness + NATIVE_PLAUSIBLE_GAIN_MAX < archive_best_fitness - margin`.
    - Run native search with `min_screen_fitness=None` so negative Rust screen scores are never dropped.
    - Skip live PoB2 certification if Rust found no real gain over `screen_baseline_fitness`, or if
      `entry_fitness + max_plausible_gain(screen_gain) < archive_best_fitness - margin`.
    - Certify 100% of passing finalists through live PoB2 Preview + official `reprice_entry` (`0.0%` drift).
    """
    from . import native_search

    entry = trainer.ArchiveEntry.from_dict(deepcopy(raw))
    entry_fitness = float(raw.get("fitness") or 0.0)
    archive_threshold = (
        float(archive_best_fitness) - float(archive_screen_margin)
        if archive_best_fitness is not None
        else None
    )
    hc_needs_pass = entry.playstyle == "hardcore" and not bool(raw.get("hc_stress_passed", False))

    # A-priori hopeless check strictly in official 0..100 scale: avoids even exporting a ModDB snapshot
    # when the incumbent is too far below the archive bar for any local refinement to bridge the gap.
    if (
        archive_threshold is not None
        and not hc_needs_pass
        and (entry_fitness + NATIVE_PLAUSIBLE_GAIN_MAX) < archive_threshold
    ):
        round_row = {
            "family": "native_beam",
            "backend": backend,
            "tried": 0,
            "entry_fitness": round(entry_fitness, 2),
            "archive_threshold": round(archive_threshold, 2),
            "max_plausible_gain": round(NATIVE_PLAUSIBLE_GAIN_MAX, 2),
            "steps": [],
            "status": "skipped_below_archive_threshold",
        }
        return deepcopy(raw), {
            "backend": backend,
            "ran": True,
            "skipped_certification": True,
            "reason": "below_archive_threshold",
            "min_screen_fitness": None,
            "archive_threshold": archive_threshold,
            "max_plausible_gain": NATIVE_PLAUSIBLE_GAIN_MAX,
            "screen_baseline_fitness": None,
            "screen_best_fitness": None,
            "screen_gain": 0.0,
            "certified_count": 0,
            "improved": False,
            "stress_rejected": 0,
            "rust_search_ms": 0.0,
            "evals_calcs": 0,
            "evals_sim": 0,
            "rounds": [round_row],
            "sim": _synthetic_sim_dict_from_entry(raw),
        }

    ns_fn = native_search.run_native_search_and_certify
    try:
        ns_params = inspect.signature(ns_fn).parameters
    except (TypeError, ValueError):
        ns_params = {}
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in ns_params.values())
    ns_kwargs: dict[str, Any] = {
        "backend": backend,
        "playstyle": str(entry.playstyle or "softcore"),
        "rounds": max(1, int(rounds)),
        "top_k_certify": max(1, int(top_k_certify)),
        "skip_baseline_reprice": True,
        "cert_boss_runs": int(boss_runs),
        "cert_map_runs": int(map_runs),
        "seed": int(seed),
    }
    # Never pass an official 0..100 archive threshold into native_search's -180..+180 screen gate!
    if has_var_kw or "min_screen_fitness" in ns_params:
        ns_kwargs["min_screen_fitness"] = None
    if has_var_kw or "use_static_node_cache" in ns_params:
        ns_kwargs["use_static_node_cache"] = True

    ns_res = ns_fn(worker, gd, deepcopy(raw), **ns_kwargs)
    finalists = list(getattr(ns_res, "finalists", ()) or ())
    screen_base = float(getattr(ns_res, "screen_baseline_fitness", 0.0))
    screen_best = float(getattr(ns_res, "screen_best_fitness", screen_base))
    eff_screen_best = max(
        [screen_best, *(float(getattr(f, "screen_fitness", screen_base)) for f in finalists)]
    )
    screen_gain = eff_screen_best - screen_base
    resolved_backend = str(getattr(ns_res, "backend", backend))

    # Gate 1 (native scale only): skip live PoB2 certification when Rust found no improvement over baseline.
    if screen_gain <= NATIVE_SCREEN_MIN_DELTA:
        round_row = {
            "family": "native_beam",
            "backend": resolved_backend,
            "tried": len(finalists),
            "screen_baseline_fitness": round(screen_base, 2),
            "screen_best_fitness": round(eff_screen_best, 2),
            "screen_gain": round(screen_gain, 4),
            "steps": [],
            "status": "skipped_no_screen_gain",
        }
        return deepcopy(raw), {
            "backend": resolved_backend,
            "ran": True,
            "skipped_certification": True,
            "reason": "no_screen_gain",
            "min_screen_fitness": None,
            "archive_threshold": archive_threshold,
            "max_plausible_gain": 0.0,
            "screen_baseline_fitness": screen_base,
            "screen_best_fitness": eff_screen_best,
            "screen_gain": screen_gain,
            "certified_count": 0,
            "improved": False,
            "stress_rejected": 0,
            "rust_search_ms": float(getattr(ns_res, "rust_search_ms", 0.0)),
            "evals_calcs": int(getattr(ns_res, "evals_calcs", 0)),
            "evals_sim": int(getattr(ns_res, "evals_sim", 0)),
            "rounds": [round_row],
            "sim": _synthetic_sim_dict_from_entry(raw),
        }

    # Gate 2 (official scale with bounded native-delta lift): skip certification only when entry_fitness
    # plus the maximum plausible gain from this screen delta still falls below archive_best - margin.
    max_plausible_gain = _native_max_plausible_gain(screen_gain)
    if (
        archive_threshold is not None
        and not hc_needs_pass
        and (entry_fitness + max_plausible_gain) < archive_threshold
    ):
        round_row = {
            "family": "native_beam",
            "backend": resolved_backend,
            "tried": len(finalists),
            "entry_fitness": round(entry_fitness, 2),
            "archive_threshold": round(archive_threshold, 2),
            "max_plausible_gain": round(max_plausible_gain, 2),
            "screen_baseline_fitness": round(screen_base, 2),
            "screen_best_fitness": round(eff_screen_best, 2),
            "screen_gain": round(screen_gain, 4),
            "steps": [],
            "status": "skipped_below_archive_threshold",
        }
        return deepcopy(raw), {
            "backend": resolved_backend,
            "ran": True,
            "skipped_certification": True,
            "reason": "below_archive_threshold",
            "min_screen_fitness": None,
            "archive_threshold": archive_threshold,
            "max_plausible_gain": max_plausible_gain,
            "screen_baseline_fitness": screen_base,
            "screen_best_fitness": eff_screen_best,
            "screen_gain": screen_gain,
            "certified_count": 0,
            "improved": False,
            "stress_rejected": 0,
            "rust_search_ms": float(getattr(ns_res, "rust_search_ms", 0.0)),
            "evals_calcs": int(getattr(ns_res, "evals_calcs", 0)),
            "evals_sim": int(getattr(ns_res, "evals_sim", 0)),
            "rounds": [round_row],
            "sim": _synthetic_sim_dict_from_entry(raw),
        }

    passing = []
    for fin in finalists[: max(1, int(top_k_certify))]:
        fin_delta = float(getattr(fin, "screen_fitness", screen_base)) - screen_base
        if fin_delta <= NATIVE_SCREEN_MIN_DELTA:
            continue
        fin_gain_cap = _native_max_plausible_gain(fin_delta)
        if (
            archive_threshold is not None
            and not hc_needs_pass
            and (entry_fitness + fin_gain_cap) < archive_threshold
        ):
            continue
        passing.append(fin)
    if not passing:
        round_row = {
            "family": "native_beam",
            "backend": resolved_backend,
            "tried": len(finalists),
            "screen_baseline_fitness": round(screen_base, 2),
            "screen_best_fitness": round(eff_screen_best, 2),
            "screen_gain": round(screen_gain, 4),
            "steps": [],
            "status": "skipped_no_passing_finalist",
        }
        return deepcopy(raw), {
            "backend": resolved_backend,
            "ran": True,
            "skipped_certification": True,
            "reason": "no_screen_gain",
            "min_screen_fitness": None,
            "archive_threshold": archive_threshold,
            "max_plausible_gain": max_plausible_gain,
            "screen_baseline_fitness": screen_base,
            "screen_best_fitness": eff_screen_best,
            "screen_gain": screen_gain,
            "certified_count": 0,
            "improved": False,
            "stress_rejected": 0,
            "rust_search_ms": float(getattr(ns_res, "rust_search_ms", 0.0)),
            "evals_calcs": int(getattr(ns_res, "evals_calcs", 0)),
            "evals_sim": int(getattr(ns_res, "evals_sim", 0)),
            "rounds": [round_row],
            "sim": _synthetic_sim_dict_from_entry(raw),
        }

    best = deepcopy(raw)
    best_sim_dict = _synthetic_sim_dict_from_entry(raw)
    b_base = None
    certified_count = 0
    stress_rejected = 0
    improved = False
    rounds_log: list[dict[str, Any]] = []
    scored = dict(seed=int(seed), boss_runs=int(boss_runs), map_runs=int(map_runs))

    for fin in passing:
        has_edits = bool(
            getattr(fin, "added_nodes", None)
            or getattr(fin, "removed_nodes", None)
            or getattr(fin, "affix_ids", None)
            or getattr(fin, "support_ids", None)
            or getattr(fin, "unique_ids", None)
        )
        fin_spec = getattr(fin, "spec", None)
        if not has_edits or not fin_spec:
            continue
        fin_cert_fit = getattr(fin, "cert_fitness", None)
        if (
            fin_cert_fit is not None
            and float(fin_cert_fit) < float(best.get("fitness") or 0.0) + MIN_GAIN
            and not (entry.playstyle == "hardcore" and not bool(best.get("hc_stress_passed", False)))
        ):
            certified_count += 1
            rounds_log.append({
                "family": "native_beam",
                "backend": resolved_backend,
                "tried": 1,
                "screen_fitness": round(float(fin.screen_fitness), 2),
                "fitness": float(fin_cert_fit),
                "before": float(best.get("fitness") or 0.0),
                "steps": [f"native_beam(+{len(fin.added_nodes)}n/-{len(fin.removed_nodes)}n/{len(fin.affix_ids)}a/{len(fin.support_ids)}s/{len(fin.unique_ids)}u)"],
                "status": "not_better",
            })
            continue

        if b_base is None:
            b_base = restore_priced_build(worker, gd, economy, entry)
        extra_div = 0.0
        if economy is not None and getattr(fin, "support_ids", None):
            idx = int(fin_spec.get("mainSocketGroup") or 1) - 1
            old_idx = int(b_base.spec.get("mainSocketGroup") or 1) - 1
            old_sups = {
                str(g.get("name") or "")
                for g in ((b_base.spec.get("skills") or [{}])[old_idx].get("gems") or ())[1:]
            } if 0 <= old_idx < len(b_base.spec.get("skills") or ()) else set()
            new_sups = [
                str(g.get("name") or "")
                for g in ((fin_spec.get("skills") or [{}])[idx].get("gems") or ())[1:]
            ] if 0 <= idx < len(fin_spec.get("skills") or ()) else []
            for sname in new_sups:
                if sname and sname not in old_sups:
                    sg = gd.find_gem(sname)
                    if sg is not None and getattr(sg, "is_lineage", False):
                        extra_div += max(0.0, float(economy.price_of_lineage_support(sg.name)))

        candidate = _entry_with(gd, entry, fin_spec, b_base.asc.name, extra_div, b_base.spec)
        u_extra = _sync_unique_items_on_entry(candidate, fin_spec, b_base.spec, economy)
        if u_extra > 0.0:
            candidate.estimated_divines = round(candidate.estimated_divines + u_extra, 6)
            candidate.priced_spec = trainer.pack_priced_spec(candidate, fin_spec)
        budget_cap = b_base.tier.max_divines if max_divines is None else min(float(max_divines), float(b_base.tier.max_divines))
        if not b_base.tier.is_ssf and candidate.estimated_divines > budget_cap + 1e-4:
            rounds_log.append({
                "family": "native_beam",
                "backend": resolved_backend,
                "tried": 1,
                "steps": [],
                "status": "rejected:over_budget",
            })
            continue

        row: dict[str, Any] = {
            "family": "native_beam",
            "backend": resolved_backend,
            "tried": 1,
            "screen_fitness": round(float(fin.screen_fitness), 2),
            "steps": [
                f"native_beam(+{len(fin.added_nodes)}n/-{len(fin.removed_nodes)}n/"
                f"{len(fin.affix_ids)}a/{len(fin.support_ids)}s/{len(fin.unique_ids)}u)"
            ],
        }
        rounds_log.append(row)
        try:
            restored = restore_priced_build(worker, gd, economy, candidate)
            cand_out, _ = reprice_entry(worker, gd, economy, candidate.to_dict(), restored=restored, **scored)
        except Rejected as error:
            row["status"] = f"rejected:{error}"
            continue
        certified_count += 1
        if cand_out.get("verified") is not True:
            row["status"] = "rejected:unverified"
            continue

        hc_gain = bool(cand_out.get("hc_stress_passed", False)) and not bool(best.get("hc_stress_passed", False))
        kept = (
            float(cand_out["fitness"]) >= float(best.get("fitness") or 0.0) + MIN_GAIN
            and bool(cand_out.get("hc_stress_passed", False)) >= bool(best.get("hc_stress_passed", False))
        ) or (entry.playstyle == "hardcore" and hc_gain)
        if kept and enable_adversarial_stress and _should_run_adversarial_stress(
            entry.playstyle,
            fitness=float(cand_out["fitness"]),
            boss_runs=boss_runs,
            archive_best_fitness=archive_best_fitness,
            hc_passed_gain=hc_gain,
        ):
            stress = run_finalist_adversarial_stress_gate(
                getattr(restored, "encounter", None),
                playstyle=entry.playstyle,
            )
            if stress.get("ran"):
                row["adversarial_stress"] = stress
                if isinstance(cand_out.get("trial_account"), dict):
                    cand_out["trial_account"]["adversarial_stress"] = stress
            if not stress.get("passed", True):
                kept = False
                stress_rejected += 1
                row.update(
                    fitness=cand_out["fitness"],
                    before=best.get("fitness", 0.0),
                    status="rejected:hc_adversarial_stress" if entry.playstyle == "hardcore" else "rejected:adversarial_stress",
                )
                continue

        row.update(fitness=cand_out["fitness"], before=best.get("fitness", 0.0), status="kept" if kept else "not_better")
        if kept:
            best = cand_out
            if getattr(restored, "sim", None) is not None:
                best_sim_dict = restored.sim.to_dict()
            improved = True

    return best, {
        "backend": resolved_backend,
        "ran": True,
        "skipped_certification": False,
        "reason": "certified" if certified_count else "no_edited_finalist",
        "min_screen_fitness": None,
        "archive_threshold": archive_threshold,
        "max_plausible_gain": max_plausible_gain,
        "screen_baseline_fitness": screen_base,
        "screen_best_fitness": eff_screen_best,
        "screen_gain": screen_gain,
        "certified_count": certified_count,
        "improved": improved,
        "stress_rejected": stress_rejected,
        "rust_search_ms": float(getattr(ns_res, "rust_search_ms", 0.0)),
        "evals_calcs": int(getattr(ns_res, "evals_calcs", 0)),
        "evals_sim": int(getattr(ns_res, "evals_sim", 0)),
        "rounds": rounds_log,
        "sim": best_sim_dict,
    }


def _item_base_name(raw: str) -> str:
    """Extract the base item type name from a PoB2 raw item text block."""
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip()]
    if len(lines) >= 3 and lines[0].startswith(("Rarity: RARE", "Rarity: UNIQUE")):
        return lines[2]
    if len(lines) >= 2 and lines[0].startswith("Rarity:"):
        return lines[1]
    return ""


def _rare_caster_weapon_family(gd, raw: str) -> str:
    """Return `'Staff'` or `'Wand'` if `raw` is a rare caster Staff or Wand, else `''`."""
    if not raw or not raw.strip().startswith("Rarity: RARE"):
        return ""
    base = _item_base_name(raw).lower()
    if not base:
        return ""
    for b in gd.bases_by_type.get("Wand", ()):
        if str(b.get("name", "")).strip().lower() == base:
            return "Wand"
    for b in gd.bases_by_type.get("Staff", ()):
        if (
            b.get("subType") != "Warstaff"
            and "quarterstaff" not in str(b.get("name", "")).lower()
            and str(b.get("name", "")).strip().lower() == base
        ):
            return "Staff"
    return ""


def _entry_with(gd, entry, spec, asc_name, extra_divines=0.0, before=None):
    """The entry for an edited loadout, with every descriptive field taken from the spec itself."""
    sets = {int(n): int(v) for n, v in (spec.get("weaponSets") or {}).items()}
    nodes = [int(n) for n in spec["nodes"]]
    asc = [n for n in nodes if n in gd.ascendancy_graphs[asc_name]]
    second = {n for n, v in sets.items() if v == 2}
    main = [n for n in nodes if n not in second and n not in set(asc)]
    index = int(spec.get("mainSocketGroup") or 1) - 1
    out = replace(
        entry, main_nodes=main, ascendancy_nodes=asc, attribute_choices=dict(spec.get("attributeChoices") or {}),
        weapon_set1_nodes=[n for n in entry.weapon_set1_nodes if n in sets] + [
            n for n, v in sets.items() if v == 1 and n not in entry.weapon_set1_nodes],
        weapon_set2_nodes=[n for n in entry.weapon_set2_nodes if n in second],
        supports=[g["name"] for g in spec["skills"][index]["gems"][1:]],
        estimated_divines=round(entry.estimated_divines + extra_divines, 6),
    )
    heads = lambda s: {g["gems"][0]["name"] for g in s["skills"] if g.get("gems")}
    if before is not None and heads(spec) != heads(before):  # Tuning adds the Withering aura or a triggered spell.
        names = heads(spec)
        gone = heads(before) - names
        out.spirit_gems = [n for n in entry.spirit_gems if n not in gone]
        for added_sp in (WITHER, *energy_trigger.HOSTS):
            if added_sp in names and added_sp not in out.spirit_gems:
                out.spirit_gems.append(added_sp)
        if entry.combo_partner in gone:
            out.combo_partner, out.combo_mechanic, out.partner_supports = "", "", []
        if entry.mark_herald_groups is not None:
            out.mark_herald_groups = mark_search.saved_sockets(spec["skills"])
        if entry.verified_utilities:
            out.verified_utilities = dict(entry.verified_utilities, groups=deepcopy(spec["skills"][1:]))
        if entry.charge_setup:
            out.charge_setup = dict(entry.charge_setup, verified_groups=deepcopy(spec["skills"][1:]))
    if before is not None:
        old = {i["slot"]: i["raw"] for i in before["items"]}
        now_items = {i["slot"]: i["raw"] for i in spec["items"]}
        dropped_slots = set(old) - set(now_items)
        merged_rares = {k: v for k, v in (entry.custom_rare_items or {}).items() if k not in dropped_slots}
        if "Weapon 2" not in now_items:
            merged_rares.pop("Weapon 2", None)
        if "Weapon 2 Swap" not in now_items:
            merged_rares.pop("Weapon 2 Swap", None)
        rares = {
            slot: raw for slot, raw in now_items.items()
            if raw != old.get(slot) and "Rarity: UNIQUE" not in raw
        }
        merged_rares.update(rares)
        out.custom_rare_items = merged_rares
        if now_items.get("Weapon 1") != old.get("Weapon 1"):
            w1_family = _rare_caster_weapon_family(gd, now_items.get("Weapon 1", ""))
            if w1_family:
                out.weapon_family = w1_family
                if w1_family == "Staff" and "Weapon 2" not in now_items:
                    out.synthesis_offhand = ""
                    out.empty_offhand = False
                elif w1_family == "Wand" and "Weapon 2" in now_items:
                    w2_base = _item_base_name(now_items["Weapon 2"]).lower()
                    if any(str(x.get("name", "")).strip().lower() == w2_base for x in gd.bases_by_type.get("Focus", ())):
                        out.synthesis_offhand = ""
                        out.empty_offhand = False
        if spec.get("jewelTemplate") != before.get("jewelTemplate"):
            out.custom_jewel_raw = spec["jewelTemplate"]
        anoint = next((ANOINT.search(i["raw"]) for i in spec["items"] if i["slot"] == "Amulet"), None)
        out.anoint_notable = anoint.group(1).strip() if anoint else entry.anoint_notable
    out.keystones = [str(gd.nodes[n].get("name")) for n in main if gd.nodes[n].get("isKeystone")]
    out.priced_spec = trainer.pack_priced_spec(out, spec)
    return out


def _moved(old, before, after):
    """`old` with the change from `before` to `after` applied to every number in it."""
    changes = {}
    for f in fields(old):
        x, a, z = getattr(old, f.name), getattr(before, f.name), getattr(after, f.name)
        if a == z:
            continue
        if x == a or not isinstance(x, (int, float)) or isinstance(x, bool):
            changes[f.name] = z if x == a else x
        elif isinstance(a, (int, float)) and isinstance(z, (int, float)):
            changes[f.name] = x * z / a if a else x + z
    return replace(old, **changes)


def shifted(encounter, before, after):
    """The priced encounter with the stat changes of a small edit, without pricing its rotation again.

    An estimate to choose between edits. The kept build is always verified and priced in full.
    """
    move = lambda ev: replace(ev, stats=_moved(ev.stats, before, after)) if ev is not None and ev.ok else ev
    return replace(
        encounter, boss_for_sim=move(encounter.boss_for_sim), map_eval_for_sim=move(encounter.map_eval_for_sim),
        granted=move(encounter.granted),
        rare_stats=_moved(encounter.rare_stats, before, after) if encounter.rare_stats is not None else None,
        pack_clear_options=[replace(o, stats=_moved(o.stats, before, after)) for o in encounter.pack_clear_options],
    )


def _worth(vec, tilt):
    """Value of a small stat change in rough points of fitness. Good enough to decide what to simulate first."""
    v = [max(-0.4, min(0.5, float(x))) for x in vec[:4]]
    return DAMAGE * v[0] + tilt * (0.6 * v[1] + 0.2 * v[2] + 0.2 * v[3]) + 0.002 * min(60.0, max(0.0, float(vec[4])))


def _use_rust_accel_moddb() -> bool:
    return os.environ.get("POE2_USE_RUST_ACCEL_MODDB", "").strip().lower() in ("1", "true", "yes", "on")


def _score_nodes_accel(worker, node_ids, include_allocated=True):
    """Opt-in Rust ModDB node screening (`POE2_USE_RUST_ACCEL_MODDB=1`), routing any NeedsOracle node to PoB2."""
    ids = [int(n) for n in node_ids]
    if not ids:
        return {}
    if _use_rust_accel_moddb():
        try:
            from . import native_accel

            if native_accel.is_available() and hasattr(worker, "export_moddb_snapshot"):
                snap = worker.export_moddb_snapshot(include_nodes=ids)
                if snap.get("ok"):
                    rust_snap = native_accel.RustModDbSnapshot.from_lua_snapshot(snap)
                    if rust_snap is not None:
                        cand_nodes = snap.get("candidateNodes") or {}
                        batch_ids = []
                        batch_deltas = []
                        fallback_ids = []
                        for nid in ids:
                            meta = cand_nodes.get(str(nid))
                            if meta is None:
                                fallback_ids.append(nid)
                                continue
                            if not include_allocated and meta.get("isAllocated"):
                                continue
                            batch_ids.append(nid)
                            batch_deltas.append(meta)
                        scores = {}
                        if batch_deltas:
                            _, results = rust_snap.eval_deltas_batch(batch_deltas)
                            for nid, res in zip(batch_ids, results):
                                if res.get("exact"):
                                    scores[str(nid)] = list(res["metrics"])
                                else:
                                    fallback_ids.append(nid)
                        if fallback_ids:
                            oracle = worker.score_passive_nodes(
                                node_ids=fallback_ids, include_allocated=include_allocated
                            ).get("scores") or {}
                            scores.update(oracle)
                        return scores
        except Exception:
            pass
    return worker.score_passive_nodes(node_ids=ids, include_allocated=include_allocated).get("scores") or {}


def _tree_near_nodes(gd, spec):
    """Allocated main-tree nodes and reachable neighborhood within `REACH` hops."""
    graph, root = _graph(gd, spec)
    used = set(map(int, spec["nodes"])) & set(graph)
    near = nx.multi_source_dijkstra_path_length(graph, sorted(used | {root}), cutoff=REACH)
    return used, near


def _tree_edits(worker, gd, spec):
    """Swaps of the least valuable leaves for a nearby notable."""
    used, near = _tree_near_nodes(gd, spec)
    raw = _score_nodes_accel(worker, sorted(near), include_allocated=True)
    for tilt in TILTS:
        value = {int(n): _worth(v, tilt) for n, v in raw.items()}
        worth = lambda n: value.get(n, 0.0)
        for node in sorted(near):
            meta = gd.nodes[node]
            if node in used or not meta.get("isNotable") or meta.get("isKeystone") or worth(node) <= 0:
                continue
            for trial in (exchange_path(gd, spec, node, max_hops=REACH, value=worth),
                          exchange_main_set_path(gd, spec, node, max_hops=REACH)):
                if trial:
                    gain = sum(map(worth, trial[1])) - sum(map(worth, trial[2]))
                    yield gain, "tree", f"{node}-{'.'.join(map(str, trial[2]))}", trial[0], 0.0


def _anoint_candidate_ids(gd, spec, tier):
    """Return `(amulet_item_index, {node_id: notable_name})` for legal anoint candidates, or None."""
    from .gear import TIER_MAX_ANOINT_EMOTION, TIER_MODS, _anoint_recipe_max_tier, _get_anoint_recipes

    at = next((i for i, item in enumerate(spec["items"]) if item["slot"] == "Amulet" and ANOINT.search(item["raw"])), None)
    key = {"league_start": "starter", "mid_game": "mid"}.get(tier.rare_tier, tier.rare_tier)
    if at is None or not TIER_MODS.get(key, TIER_MODS["starter"]).get("use_anoint"):
        return None
    recipes, cap = _get_anoint_recipes(gd.tree_version), TIER_MAX_ANOINT_EMOTION.get(tier.rare_tier, 11)
    taken = {gd.nodes[int(n)]["name"].casefold() for n in spec["nodes"]} | {ANOINT.search(spec["items"][at]["raw"]).group(1).casefold()}
    ids = {n: meta["name"] for n, meta in gd.nodes.items() if meta.get("isNotable") and meta["name"] in recipes
           and _anoint_recipe_max_tier(recipes[meta["name"]]) <= cap and meta["name"].casefold() not in taken}
    return at, ids


def _anoint_edits(worker, gd, spec, tier):
    from .gear import _replace_amulet_anoint_in_raw

    cands = _anoint_candidate_ids(gd, spec, tier)
    if cands is None:
        return
    at, ids = cands
    raw = _score_nodes_accel(worker, sorted(ids), include_allocated=False)
    for tilt in TILTS:
        for n, vec in raw.items():
            trial = dict(spec, items=[dict(i) for i in spec["items"]])
            trial["items"][at]["raw"] = _replace_amulet_anoint_in_raw(trial["items"][at]["raw"], ids[int(n)])
            yield _worth(vec, tilt) - 1.0, "anoint", ids[int(n)], trial, 0.0


_ORIG_TREE_EDITS = _tree_edits
_ORIG_ANOINT_EDITS = _anoint_edits


def _family(line):
    return NUMBER.sub("#", line.strip().casefold())


def _affix_edits(worker, gd, spec, tier):
    """Another prefix for a prefix or suffix for a suffix on the rare jewel, rings and amulet, from training's own pools."""
    from .rare_affix_optimizer import _parse_rare_item_sections, _scaled_amulet_pools, _scaled_jewel_pools
    from .rare_affix_optimizer import _bases, _scaled_ring_prefix_pool, _scaled_ring_suffix_pool
    from .rare_legality import JEWEL_TAGS, is_legal

    name, bases = tier.rare_tier, _bases(gd)
    ring = (_scaled_ring_prefix_pool(name), _scaled_ring_suffix_pool(name))
    pools = {"Ring 1": ring, "Ring 2": ring, "Ring 3": ring, "Amulet": _scaled_amulet_pools(name),
             **{base: _scaled_jewel_pools(name, base) for base in JEWEL_TAGS}}
    pieces = [(i["slot"], i["raw"]) for i in spec["items"] if i["slot"] in pools]
    if spec.get("jewelTemplate"):
        pieces.append(("Jewel", spec["jewelTemplate"]))
    lines = sorted({line for pool in pools.values() for side in pool for _, line in side})
    raw = worker.score_candidate_mods(lines).get("scores") or {}
    for tilt in TILTS:
        value = {line: _worth(vec, tilt) for line, vec in raw.items() if isinstance(vec, list) and len(vec) >= 6}
        for slot, text in pieces:
            parsed = _parse_rare_item_sections(text)
            if parsed is None:
                continue
            header, mods = parsed
            base = bases.get(header[2])
            if base is None:
                continue
            present = {_family(m) for m in mods}
            for side in pools.get(header[2] if slot == "Jewel" else slot, ()):
                known = {_family(line): line for _, line in side}
                for k, old in enumerate(mods):
                    if _family(old) not in known:
                        continue
                    for _, new in side:
                        if _family(new) in present or value.get(new, 0.0) <= 0:
                            continue
                        if not is_legal(base, [*mods[:k], new, *mods[k + 1:]]):
                            continue
                        changed = "\n".join([*header, *mods[:k], new, *mods[k + 1:]])
                        if slot == "Jewel":
                            trial = dict(spec, jewelTemplate=changed)
                        else:
                            trial = dict(spec, items=[dict(i, raw=changed) if i["slot"] == slot else i for i in spec["items"]])
                        yield value[new] - value.get(known[_family(old)], 0.0), "affix", f"{slot}: {old} > {new}", trial, 0.0


def _coin_edits(worker, spec, tier):
    """Another line on one of the two coins of an Assassin. Training puts the same few lines on every build."""
    trials = list(coins.variants(spec["items"], 0.8 if tier.rare_tier.startswith("endgame") else 0.5))
    if not trials:
        return
    lines = sorted({part for _, old, new, _ in trials for text in (old, new) for part in text.split("\n")})
    raw = worker.score_candidate_mods(lines).get("scores") or {}
    for tilt in TILTS:
        value = lambda text: sum(_worth(raw[p], tilt) for p in text.split("\n") if isinstance(raw.get(p), list) and len(raw[p]) >= 6)
        for slot, old, new, changed in trials:
            if value(new) > 0:
                trial = dict(spec, items=[dict(i, raw=changed) if i["slot"] == slot else i for i in spec["items"]])
                yield value(new) - value(old), "coin", f"{slot}: {old} > {new}", trial, 0.0


def _reach(b, stats, row):
    """Monsters of a pack that one use of the main skill hits with the reach that `row` reads. A guess for the order."""
    keys = {"projectile_count": "projectileCount", "chain_count": "chainCount", "pierce_count": "pierceCount", "fork_count": "forkCount"}
    area = float(row.get("areaOfEffectMod") or stats.area_of_effect_mod)
    options = [o.geometry for o in b.encounter.pack_clear_options if o.gem.name == b.gem.name]
    return sim._skill_coverage_factor(b.gem, area, replace(stats, **{k: float(row.get(v, getattr(stats, k))) for k, v in keys.items()}),
                                      options[0] if options else None)


_BASE_SPEC_KEYS = (
    "classId",
    "ascendancyId",
    "level",
    "items",
    "jewelTemplate",
    "socketJewels",
    "uniqueJewel",
    "uniqueJewelSocketNodeId",
    "characterRunes",
    "activeWeaponSet",
    "beastList",
    "spectreList",
)
_TREE_SPEC_KEYS = ("nodes", "attributeChoices", "weaponSets")
_SKILLS_SPEC_KEYS = ("skills", "mainSocketGroup", "config")


def _fn_accepts_kw(fn: Any, kw: str) -> bool:
    if not callable(fn):
        return False
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kw in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _needs_screen_witnesses(b: Any) -> bool:
    """True only when `tune_search.estimate()` actually reads `ev.group_witnesses` or witness-derived stats."""
    ev_stats = getattr(getattr(b, "evaluation", None), "stats", None)
    if ev_stats is not None:
        untimed = getattr(ev_stats, "untimed_ratio", 1.0)
        if untimed is not None and float(untimed) < 1.0:
            return True
    mult = getattr(b, "mult", 1.0)
    if mult is not None and float(mult) > 1.0 and getattr(getattr(b, "encounter", None), "granted", None) is None:
        return True
    return False


class _SpecEvaluator:
    """Evaluates candidate specs via fast Lua tree/skill patches and caches node/mod scores per loaded spec."""

    def __init__(self, worker, *, include_group_witness: bool = False):
        self.worker = worker
        self.loaded: dict[str, Any] | None = None
        self._loaded_key_cache: str | None = None
        self._include_group_witness = bool(include_group_witness)
        tree_fn = getattr(worker, "evaluate_tree_fast", None)
        skills_fn = getattr(worker, "evaluate_skills_fast", None)
        self._has_tree_fast = callable(tree_fn)
        self._has_skills_fast = callable(skills_fn)
        self._tree_fast_accepts_gw = _fn_accepts_kw(tree_fn, "include_group_witness")
        self._skills_fast_accepts_gw = _fn_accepts_kw(skills_fn, "include_group_witness")
        # Bounded per-spec caches for stateless GetMiscCalculator() node/mod queries.
        self._node_scores_cache: dict[str, dict[str, Any]] = {}
        self._mod_scores_cache: dict[tuple[str, tuple[tuple[str, Any], ...]], dict[str, Any]] = {}

    def set_include_group_witness(self, flag: bool) -> None:
        self._include_group_witness = bool(flag)

    def invalidate(self) -> None:
        self.loaded = None
        self._loaded_key_cache = None

    @staticmethod
    def _snapshot(spec: dict[str, Any]) -> dict[str, Any]:
        return {
            "base": deepcopy({k: spec.get(k) for k in _BASE_SPEC_KEYS}),
            "tree": deepcopy({k: spec.get(k) for k in _TREE_SPEC_KEYS}),
            "skills": deepcopy({k: spec.get(k) for k in _SKILLS_SPEC_KEYS}),
        }

    def _loaded_key(self) -> str | None:
        if self.loaded is None:
            return None
        if self._loaded_key_cache is None:
            self._loaded_key_cache = json.dumps(self.loaded, sort_keys=True, separators=(",", ":"))
        return self._loaded_key_cache

    def _set_loaded(self, snap: dict[str, Any] | None) -> None:
        self.loaded = snap
        self._loaded_key_cache = None

    def evaluate(self, spec: dict[str, Any], *, include_group_witness: bool | None = None):
        gw = self._include_group_witness if include_group_witness is None else bool(include_group_witness)
        snap = self._snapshot(spec)
        if self.loaded is not None and snap["base"] == self.loaded["base"]:
            same_tree = snap["tree"] == self.loaded["tree"]
            same_skills = snap["skills"] == self.loaded["skills"]
            if same_tree and not same_skills and self._has_skills_fast and (not gw or self._skills_fast_accepts_gw):
                cfg = (spec.get("config") or {}) if snap["skills"]["config"] != self.loaded["skills"]["config"] else None
                if gw:
                    ev = self.worker.evaluate_skills_fast(
                        spec.get("skills") or [],
                        int(spec.get("mainSocketGroup") or 1),
                        cfg,
                        include_group_witness=True,
                    )
                else:
                    ev = self.worker.evaluate_skills_fast(
                        spec.get("skills") or [],
                        int(spec.get("mainSocketGroup") or 1),
                        cfg,
                    )
                self._set_loaded(snap if ev.ok else None)
                return ev
            if same_skills and not same_tree and self._has_tree_fast and spec.get("classId") is not None and (not gw or self._tree_fast_accepts_gw):
                tree_kw: dict[str, Any] = {
                    "attribute_choices": spec.get("attributeChoices") or {},
                    "weapon_sets": spec.get("weaponSets") or {},
                    "active_weapon_set": spec.get("activeWeaponSet"),
                    "include_exports": False,
                }
                if gw:
                    tree_kw["include_group_witness"] = True
                ev = self.worker.evaluate_tree_fast(
                    int(spec["classId"]),
                    int(spec.get("ascendancyId") or 0),
                    list(spec.get("nodes") or ()),
                    **tree_kw,
                )
                self._set_loaded(snap if ev.ok else None)
                return ev
        # Explicitly set includeGroupWitness so restore_priced_build's True never leaks into fast screen evals.
        ev = self.worker.evaluate_spec(dict(spec, includeExports=False, includeGroupWitness=gw))
        self._set_loaded(snap if ev.ok else None)
        return ev

    def ensure_loaded(self, spec: dict[str, Any]) -> None:
        if self.loaded == self._snapshot(spec):
            return
        self.evaluate(spec, include_group_witness=False)

    def score_passive_nodes(
        self,
        node_ids: list[int] | None = None,
        *,
        include_allocated: bool = True,
        **kwargs: Any,
    ) -> dict[str, Any]:
        key = self._loaded_key()
        if key is None or not node_ids or kwargs:
            return self.worker.score_passive_nodes(
                node_ids=node_ids, include_allocated=include_allocated, **kwargs
            )
        req_ids = [int(n) for n in node_ids]
        alloc_nodes = {int(n) for n in (self.loaded["tree"].get("nodes") or ())}
        bucket = self._node_scores_cache.get(key)
        if bucket is None:
            if len(self._node_scores_cache) >= 8:
                self._node_scores_cache.clear()
            bucket = {
                "inc_alloc_queried": set(),
                "inc_alloc_scores": {},
                "unalloc_queried": set(),
                "unalloc_scores": {},
            }
            self._node_scores_cache[key] = bucket

        if include_allocated:
            # Unallocated nodes queried with include_allocated=False already have identical add-node scores.
            missing = [
                n for n in req_ids
                if n not in bucket["inc_alloc_queried"]
                and (n in alloc_nodes or n not in bucket["unalloc_queried"])
            ]
            if missing:
                res = self.worker.score_passive_nodes(node_ids=missing, include_allocated=True)
                if res.get("ok") is False:
                    return res
                scores = res.get("scores") or {}
                bucket["inc_alloc_queried"].update(missing)
                for raw_id, vec in scores.items():
                    nid = int(raw_id)
                    bucket["inc_alloc_scores"][nid] = vec
                    if nid not in alloc_nodes:
                        bucket["unalloc_scores"][nid] = vec
                bucket["unalloc_queried"].update(n for n in missing if n not in alloc_nodes)
            out_scores = {}
            for n in req_ids:
                if n in bucket["inc_alloc_scores"]:
                    out_scores[str(n)] = bucket["inc_alloc_scores"][n]
                elif n not in alloc_nodes and n in bucket["unalloc_scores"]:
                    out_scores[str(n)] = bucket["unalloc_scores"][n]
            return {"ok": True, "scores": out_scores}

        # include_allocated=False: unallocated nodes already scored under include_allocated=True are bit-exact hits.
        missing = [
            n for n in req_ids
            if n not in bucket["unalloc_queried"]
            and (n in alloc_nodes or n not in bucket["inc_alloc_queried"])
        ]
        if missing:
            res = self.worker.score_passive_nodes(node_ids=missing, include_allocated=False)
            if res.get("ok") is False:
                return res
            scores = res.get("scores") or {}
            bucket["unalloc_queried"].update(missing)
            for raw_id, vec in scores.items():
                nid = int(raw_id)
                bucket["unalloc_scores"][nid] = vec
                if nid not in alloc_nodes:
                    bucket["inc_alloc_scores"][nid] = vec
            bucket["inc_alloc_queried"].update(n for n in missing if n not in alloc_nodes)
        out_scores = {}
        for n in req_ids:
            if n in bucket["unalloc_scores"]:
                out_scores[str(n)] = bucket["unalloc_scores"][n]
            elif n not in alloc_nodes and n in bucket["inc_alloc_scores"]:
                out_scores[str(n)] = bucket["inc_alloc_scores"][n]
        return {"ok": True, "scores": out_scores}

    def score_candidate_mods(self, mod_lines: list[str], **kwargs: Any) -> dict[str, Any]:
        key = self._loaded_key()
        if key is None or not mod_lines:
            return self.worker.score_candidate_mods(mod_lines, **kwargs)
        req_lines = [str(m) for m in mod_lines if str(m).strip()]
        ckey = (key, tuple(sorted(kwargs.items())))
        bucket = self._mod_scores_cache.get(ckey)
        if bucket is None:
            if len(self._mod_scores_cache) >= 8:
                self._mod_scores_cache.clear()
            bucket = {"queried": set(), "scores": {}}
            self._mod_scores_cache[ckey] = bucket
        missing = [ln for ln in req_lines if ln not in bucket["queried"]]
        if missing:
            res = self.worker.score_candidate_mods(missing, **kwargs)
            if res.get("ok") is False:
                return res
            scores = res.get("scores") or {}
            bucket["queried"].update(missing)
            bucket["scores"].update(scores)
        return {"ok": True, "scores": {ln: bucket["scores"][ln] for ln in req_lines if ln in bucket["scores"]}}

    def __getattr__(self, name: str):
        return getattr(self.worker, name)


def _prefetch_number_scores(evaluator: _SpecEvaluator, gd, spec: dict[str, Any], tier) -> None:
    """Merge `_anoint_edits` and `_tree_edits` passive node scoring into a single Lua RPC when both are active."""
    if (
        _use_rust_accel_moddb()
        or _anoint_edits is not _ORIG_ANOINT_EDITS
        or _tree_edits is not _ORIG_TREE_EDITS
        or not callable(getattr(evaluator.worker, "score_passive_nodes", None))
        or evaluator.loaded is None
    ):
        return
    _, near = _tree_near_nodes(gd, spec)
    anoint = _anoint_candidate_ids(gd, spec, tier)
    union_ids = sorted(set(near) | (set(anoint[1]) if anoint is not None else set()))
    if union_ids:
        evaluator.score_passive_nodes(node_ids=union_ids, include_allocated=True)


def _support_edits(worker, gd, b, spec, ev, economy, remaining, locked):
    """Replacement of one support on the main skill, ranked by the calculator with that slot empty."""
    index = int(spec.get("mainSocketGroup") or 1) - 1
    gems = spec["skills"][index]["gems"]
    pool = gd.get_compatible_supports(b.gem, max_level=b.tier.character_level, limit=60,
                                      offense_profile=spec.get("offenseProfile", ""), allow_lineage=remaining > 0)
    ev_helper = worker if isinstance(worker, _SpecEvaluator) else _SpecEvaluator(worker)
    for i, current in enumerate(gems[1:], 1):
        old = gd.find_gem(current["name"])
        if old is None or old.name.casefold() in locked:
            continue
        refund = economy.price_of_lineage_support(old.name) if old.is_lineage else 0.0
        empty = deepcopy(spec)
        del empty["skills"][index]["gems"][i]
        options = {s.name: (s, price - refund) for s, price in _eligible(gd, empty, index, pool, economy, remaining + refund)
                   if s.name != old.name}
        if not options or not ev_helper.evaluate(empty, include_group_witness=False).ok:
            continue
        rows = worker.score_supports([s.id for s, _ in options.values()], socket_group_index=index + 1).get("scores") or {}
        for row in rows.values():
            if row["name"] in options and row["dps"] > 0:
                gem, cost = options[row["name"]]
                trial = deepcopy(spec)
                trial["skills"][index]["gems"][i] = dict(id=gem.id, name=gem.name, level=1, quality=0)
                change = f"{old.name} > {gem.name}"
                yield row["dps"] / max(1.0, ev.stats.effective_dps) - 1.0, "support", change, trial, cost
                # A link that chains, forks or widens deals no more to one enemy, so the list above never gets to it.
                reach = _reach(b, ev.stats, row) / _reach(b, ev.stats, {})
                if reach > 1.01:
                    yield reach * row["dps"] / max(1.0, ev.stats.effective_dps) - 1.0, "pack", change, trial, cost


def _spare_skills(gd, entry, spec, locked):
    """Second skills to try the loadout without, those that only filled a place first.

    Each one cast by hand takes about 5% of the time from the main skill, and a used Blink cannot dodge until it has
    recharged. No other step ever takes one out again.
    """
    rank = {"defense": 0, "mobility": 0, "utility": 0, "blink": 2, "curse": 3}
    out = []
    for i, group in enumerate(spec["skills"]):
        label = str(group.get("label", "")).lower()
        gem = gd.gems_by_name.get(group["gems"][0]["name"]) if group.get("gems") else None
        if (entry.one_button or i == int(spec.get("mainSocketGroup") or 1) - 1 or gem is None or group.get("includeInFullDPS")
                or group.get("grantSlot") or label.startswith(OWN_TIME) or gem.name.casefold() in locked
                or {"minion", "meta"} & set(gem.tags) or (gem.spirit_cost and gem.name != "Blink")
                or is_instant(gd, gem.name)):
            continue
        out.append((rank.get(label.split(" (")[0], 1), i, gem.name))
    return [(name, dict(spec, skills=spec["skills"][:i] + spec["skills"][i + 1:])) for _, i, name in sorted(out)]


def _targets(violations):
    """Which targets of the score a build misses, such as Chaos Resistance, whatever it is short by.

    The score takes points off for them and nothing else refuses the build. An edit may keep a miss but not add one.
    One in six saved builds misses a target, and until v3.21 none of them could be tuned.
    """
    return {re.split(r"[\d<(]", v)[0].strip() for v in violations}


def _choice_edits(gd, asc_name, spec, locked):
    """The other options of an ascendancy choice, and other branches with a choice of their own at the same cost."""
    name = lambda n: gd.nodes[n]["name"]
    for old, new, trial in variant_trials(gd, asc_name, spec, locked):
        picked = trial["attributeChoices"][str(new)]
        option = next(o["name"] for o in gd.nodes[new]["variantOptions"] if o["effectId"] == picked)
        yield f"{name(old)} > {name(new)}: {option}", trial
    for old, new in alternatives(gd, asc_name, spec, locked):
        yield f"{name(old)} > {name(new)}", dict(spec, nodes=[n for n in spec["nodes"] if int(n) != old] + [new])


def _weapon_layout_edits(worker, gd, b, spec, *, locks: set[str] | frozenset[str] = frozenset()):
    """Swap an unrestricted spell caster between rare Wand (+ optional rare offhand) and rare caster Staff."""
    if b.gem is None or not spec.get("items"):
        return []
    tags = set(b.gem.tags)
    if b.gem.weapon_types or "spell" not in tags or (tags & {"attack", "trap", "meta", "hazard", "minion"}):
        return []
    locks_low = {str(x).casefold() for x in locks}
    if locks_low & {"weapon 1", "weapon 2", "wand", "staff"}:
        return []

    by_slot = {str(it.get("slot", "")): str(it.get("raw", "")) for it in spec["items"]}
    w1_raw = by_slot.get("Weapon 1", "")
    w2_raw = by_slot.get("Weapon 2", "")
    if not w1_raw or "Rarity: UNIQUE" in w1_raw or (w2_raw and "Rarity: UNIQUE" in w2_raw):
        return []

    cur_family = _rare_caster_weapon_family(gd, w1_raw)
    if cur_family not in ("Wand", "Staff"):
        return []
    is_wand = cur_family == "Wand"
    # Keep Disciple of Varashta Staff+Focus untouched here; only swap pure 2H Staff (no Weapon 2).
    if not is_wand and w2_raw:
        return []
    if is_wand and w2_raw:
        if not w2_raw.strip().startswith("Rarity: RARE"):
            return []
        w2_base = _item_base_name(w2_raw).lower()
        legal_offhand = any(
            str(x.get("name", "")).strip().lower() == w2_base
            for off_t in ("Focus", "Shield", "Sceptre")
            for x in gd.bases_by_type.get(off_t, ())
        )
        if not legal_offhand:
            return []

    from . import gear, uniques

    target_weapon = "Staff" if is_wand else "Wand"
    g_plan = getattr(b, "gear", None)
    rare_tier = getattr(g_plan, "rare_tier", "") or getattr(b.tier, "rare_tier", "endgame")
    char_level = int(spec.get("level") or getattr(b.tier, "character_level", 90))
    def_profile = getattr(g_plan, "defense_profile", "") or None
    off_profile = getattr(g_plan, "offense_profile", "") or None
    stat_axis = getattr(g_plan, "stat_axis", "") or ""
    asc_name = getattr(getattr(b, "asc", None), "name", "") or ""
    alt_plan = gear.synthesize_gear_plan(
        gd,
        b.gem,
        tier_name=rare_tier,
        char_level=char_level,
        ascendancy_name=asc_name,
        defense_profile_override=def_profile,
        offense_profile_override=off_profile,
        weapon_type_override=target_weapon,
        stat_axis=stat_axis,
    )
    alt_by_slot = {str(it.get("slot", "")): str(it.get("raw", "")) for it in alt_plan.items}
    new_w1 = alt_by_slot.get("Weapon 1", "")
    new_w2 = alt_by_slot.get("Weapon 2", "")
    if not new_w1 or (target_weapon == "Wand" and not new_w2):
        return []

    # Preserve distinct Weapon Set 2 swaps; mirror swaps that previously matched Weapon 1 / Weapon 2.
    w1_swap_raw = by_slot.get("Weapon 1 Swap", "")
    w2_swap_raw = by_slot.get("Weapon 2 Swap", "")
    has_distinct_w1_swap = bool(w1_swap_raw and w1_swap_raw != w1_raw)
    has_distinct_w2_swap = bool(w2_swap_raw and w2_swap_raw != w2_raw)
    had_mirrored_w1_swap = bool(w1_swap_raw and w1_swap_raw == w1_raw)
    had_mirrored_w2_swap = bool(w2_swap_raw and w2_swap_raw == w2_raw)

    new_items: list[dict[str, Any]] = []
    saw_w2 = False
    saw_w2_swap = False
    for it in spec["items"]:
        sl = str(it.get("slot", ""))
        if sl == "Weapon 1":
            new_items.append(dict(it, raw=new_w1))
        elif sl == "Weapon 2":
            saw_w2 = True
            if target_weapon == "Wand" and new_w2:
                new_items.append(dict(it, raw=new_w2))
            # Omit Weapon 2 when swapping Wand -> Staff
        elif sl == "Weapon 1 Swap":
            new_items.append(dict(it, raw=new_w1) if had_mirrored_w1_swap else dict(it))
        elif sl == "Weapon 2 Swap":
            saw_w2_swap = True
            if has_distinct_w2_swap:
                new_items.append(dict(it))
            elif target_weapon == "Wand" and new_w2 and (had_mirrored_w2_swap or had_mirrored_w1_swap):
                new_items.append(dict(it, raw=new_w2))
            # Omit mirrored Weapon 2 Swap when swapping Wand -> Staff
        else:
            new_items.append(dict(it))
    if target_weapon == "Wand" and new_w2 and not saw_w2:
        w1_pos = next((idx for idx, it in enumerate(new_items) if it.get("slot") == "Weapon 1"), 0)
        new_items.insert(w1_pos + 1, {"slot": "Weapon 2", "raw": new_w2})
    if target_weapon == "Wand" and new_w2 and had_mirrored_w1_swap and not saw_w2_swap:
        w1s_pos = next((idx for idx, it in enumerate(new_items) if it.get("slot") == "Weapon 1 Swap"), len(new_items) - 1)
        new_items.insert(w1s_pos + 1, {"slot": "Weapon 2 Swap", "raw": new_w2})

    trial = dict(spec, items=new_items)
    if worker is not None and hasattr(worker, "evaluate_spec"):
        orig_gw = trial.get("includeGroupWitness")
        eval_trial = dict(trial, includeExports=False, includeGroupWitness=False)
        ev_trial = worker.evaluate_spec(eval_trial)
        if not ev_trial.ok:
            return []
        protected = {"Weapon 1", "Weapon 2"} | {
            str(it.get("slot", ""))
            for it in trial["items"]
            if "Rarity: UNIQUE" in str(it.get("raw", ""))
        }
        target_res = float(getattr(b.tier, "target_min_ele_res", 75.0) or 75.0)
        trial_reb, ev_reb = uniques.rebalance_spec_for_uniques(
            worker, eval_trial, ev_trial, protected, target_ele_res=target_res
        )
        if ev_reb.ok:
            eval_trial = trial_reb
            ev_trial = ev_reb
        if ev_trial.ok and (
            ev_trial.stats.req_str > ev_trial.stats.str_val + 0.5
            or ev_trial.stats.req_dex > ev_trial.stats.dex_val + 0.5
            or ev_trial.stats.req_int > ev_trial.stats.int_val + 0.5
        ):
            trial_attr, ev_attr, _ = uniques.repair_rare_item_attributes(
                worker, gd, eval_trial, ev_trial, rare_tier=rare_tier, target_ele_res=target_res
            )
            if ev_attr.ok:
                eval_trial = trial_attr
        trial = dict(eval_trial)
        if orig_gw is None:
            trial.pop("includeGroupWitness", None)
        else:
            trial["includeGroupWitness"] = orig_gw
        # Restore distinct Weapon Set 2 swaps if suffix rebalancing synced them to Weapon 1/2
        if has_distinct_w1_swap or has_distinct_w2_swap:
            restored_items = []
            for it in trial["items"]:
                sl = str(it.get("slot", ""))
                if sl == "Weapon 1 Swap" and has_distinct_w1_swap:
                    restored_items.append(dict(it, raw=w1_swap_raw))
                elif sl == "Weapon 2 Swap" and has_distinct_w2_swap:
                    restored_items.append(dict(it, raw=w2_swap_raw))
                else:
                    restored_items.append(it)
            trial = dict(trial, items=restored_items)

    return [(f"{cur_family} > {target_weapon}", trial)]


def _wither_aura(worker, gd, b, spec):
    """The loadout with Withering Presence when it burns and has the Spirit to spare.

    Withered raises all Damage over Time since 1.0. Searches before rules v3.18 offered the aura to Chaos skills only.
    """
    gem, link = gd.gems_by_name.get(WITHER), gd.gems_by_name.get("Prolonged Duration II")
    cap = 9 + sum("unset ring" in i["raw"].lower() for i in spec["items"])
    if gem is None or len(spec["skills"]) >= cap or any(x["name"] == WITHER for g in spec["skills"] for x in g.get("gems") or ()):
        return None
    gems = [dict(id=gem.id, name=gem.name, level=b.tier.gem_level, quality=b.tier.gem_quality)]
    if link is not None and b.tier.character_level >= 70 and gd.can_support_gem(gem, link):
        gems.append(dict(id=link.id, name=link.name, level=1, quality=0))
    trial = dict(spec, skills=[*spec["skills"], dict(label=WITHER, enabled=True, includeInFullDPS=False, set1=True, set2=True, gems=gems)])
    s = worker.evaluate_spec(dict(trial, includeExports=False, includeGroupWitness=False)).stats
    burns = s.total_dot_dps > 0.1 * s.effective_dps
    return trial if s.spirit_unreserved >= 0 and burns and boss_in_presence(b.gem, s) else None


def tune_entry(worker, gd, economy, raw: dict[str, Any], *, seed: int, boss_runs: int, map_runs: int,
               seconds: float = 60.0, locked=(), depth: int = 0, max_divines: float | None = None,
               supports_first: bool = False, backend: str | None = None,
               archive_best_fitness: float | None = None,
               archive_screen_margin: float = ARCHIVE_SCREEN_MARGIN,
               native_rounds: int = 3, native_top_k: int = 1) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the entry, rescored with `seed`, or a better edited version of it, and what was tried.

    `depth` counts earlier calls on this same loadout that found nothing. Each one looks further down the lists.
    `supports_first` suits a build that fell with a rules change: its links were chosen for the old rules.
    `backend`: `"auto"` (default Wave-2 Python/CSR/ModDB), `"python"`, `"rust-native"`, or `"gpu-megabatch"`.
    When `"rust-native"` or `"gpu-megabatch"` is requested and available, runs Arch-5 coupled beam first with
    archive-threshold certification gating and live PoB2 certification for winning finalists; falls back cleanly
    to `"python"` if `native_search.is_available()` is False.
    """
    start = time.perf_counter()
    eff_backend, req_backend, fallback_reason = resolve_search_backend(backend)
    if eff_backend in ("rust-native", "gpu-megabatch"):
        raw_fit = float(raw.get("fitness") or 0.0)
        eff_archive_best = (
            float(archive_best_fitness)
            if archive_best_fitness is not None
            else (raw_fit if raw_fit > 0.0 else None)
        )
        try:
            native_best, native_info = refine_with_native_beam(
                worker,
                gd,
                economy,
                raw,
                backend=eff_backend,
                seed=seed,
                boss_runs=boss_runs,
                map_runs=map_runs,
                archive_best_fitness=eff_archive_best,
                archive_screen_margin=archive_screen_margin,
                rounds=native_rounds,
                top_k_certify=native_top_k,
                max_divines=max_divines,
            )
            native_meta = {k: v for k, v in native_info.items() if k not in ("sim", "rounds")}
            return native_best, dict(
                sim=native_info["sim"],
                exhausted=False,
                start=raw_fit,
                end=float(native_best.get("fitness") or 0.0),
                seconds=round(time.perf_counter() - start, 1),
                screens=int(native_info.get("evals_sim", 0)),
                rounds=native_info["rounds"],
                backend=native_info["backend"],
                requested_backend=req_backend,
                native_beam=native_meta,
            )
        except Exception as exc:
            eff_backend = "python"
            fallback_reason = f"native_beam_error:{type(exc).__name__}:{exc}"

    left = lambda: seconds - (time.perf_counter() - start)
    entry = trainer.ArchiveEntry.from_dict(deepcopy(raw))
    scored = dict(seed=seed, boss_runs=boss_runs, map_runs=map_runs)
    b = restore_priced_build(worker, gd, economy, entry)
    base, _ = reprice_entry(worker, gd, economy, raw, restored=b, **scored)
    source, best, spent, log, screens = b.spec, base, 0.0, [], 0
    budget = b.tier.max_divines if max_divines is None else min(max_divines, b.tier.max_divines)
    ceiling = 0.0 if b.tier.is_ssf else max(0.0, budget - entry.estimated_divines)
    locks = {n.casefold() for n in locked}
    failed, missed, misjudged = set(), set(), set()
    # A hardcore build that passes the stress check always outranks one that fails it, whatever they score.
    must_pass = entry.playstyle == "hardcore" and base["hc_stress_passed"]
    evaluator = _SpecEvaluator(worker, include_group_witness=_needs_screen_witnesses(b))
    incumbent_rough: float | None = None
    last_rough: float | None = None

    def estimate(spec, cost, before):
        nonlocal screens, missed, incumbent_rough, last_rough
        screens += 1
        ev = evaluator.evaluate(spec)
        if not ev.ok:
            return None, ev
        moved = shifted(b.encounter, before or ev.stats, ev.stats)
        scored, share = scored_evaluation(moved.granted or ev, b.report, b.mult, b.evaluation.stats)
        score = score_evaluation(scored, b.tier, b.gem, entry.estimated_divines + cost, combo_rotation_mult=share,
                                 playstyle=entry.playstyle)
        if before is None:
            missed = _targets(score.violations)
        elif _targets(score.violations) - missed:
            return None, ev
        rough_sim = moved.simulate(seed=SCREEN_SEED, **ROUGH_SCREEN_RUNS)
        if must_pass and not (rough_sim.hc_stress and rough_sim.hc_stress.passed):
            return None, ev
        rough = joint_fitness(score.overall, rough_sim.combined_sim_score)
        last_rough = rough
        if before is None:
            incumbent_rough = rough
        elif incumbent_rough is not None and rough < incumbent_rough - ROUGH_MARGIN:
            return None, ev
        sim_rep = moved.simulate(seed=SCREEN_SEED, **SCREEN_RUNS)
        if must_pass and not (sim_rep.hc_stress and sim_rep.hc_stress.passed):
            return None, ev
        return joint_fitness(score.overall, sim_rep.combined_sim_score), ev

    # Passives, anoint and affixes keep the rotation, so several can be stacked before the full pricing. A support
    # can change what the rotation earns. Test those one at a time.
    def settle(spec, spent, steps, row):
        """Price an edited loadout in full and keep it when it is better."""
        nonlocal best, b
        evaluator.invalidate()
        try:
            candidate = _entry_with(gd, entry, spec, b.asc.name, spent, source)
            restored = restore_priced_build(worker, gd, economy, candidate)
            out, _ = reprice_entry(worker, gd, economy, candidate.to_dict(), restored=restored, **scored)
        except Rejected as error:
            row["status"] = f"rejected:{error}"
            failed.update(steps)
            return False
        hc_gain = bool(out.get("hc_stress_passed", False)) and not bool(best.get("hc_stress_passed", False))
        kept = (
            out["fitness"] >= best["fitness"] + MIN_GAIN and out["hc_stress_passed"] >= best["hc_stress_passed"]
        ) or (entry.playstyle == "hardcore" and hc_gain)
        if kept and _should_run_adversarial_stress(
            entry.playstyle,
            fitness=float(out["fitness"]),
            boss_runs=boss_runs,
            archive_best_fitness=archive_best_fitness,
            hc_passed_gain=hc_gain,
        ):
            stress = run_finalist_adversarial_stress_gate(
                getattr(restored, "encounter", None),
                playstyle=entry.playstyle,
            )
            if stress.get("ran"):
                row["adversarial_stress"] = stress
                if isinstance(out.get("trial_account"), dict):
                    out["trial_account"]["adversarial_stress"] = stress
            if not stress.get("passed", True):
                kept = False
                row.update(
                    fitness=out["fitness"],
                    before=best["fitness"],
                    status="rejected:hc_adversarial_stress" if entry.playstyle == "hardcore" else "rejected:adversarial_stress",
                )
                failed.update(steps)
                return False
        row.update(fitness=out["fitness"], before=best["fitness"], status="kept" if kept else "not_better")
        if kept:
            best, b = out, restored
            evaluator.set_include_group_witness(_needs_screen_witnesses(b))
        else:
            failed.update(steps)
        return kept

    if not depth and WITHER.casefold() not in locks and (trial := _wither_aura(worker, gd, b, b.spec)):
        evaluator.invalidate()
        row = dict(family="spirit", tried=1, steps=[f"with {WITHER}"])
        log.append(row)
        settle(trial, spent, [("with", WITHER)], row)
    # This takes about half of the time, so it waits until the small edits have found nothing on this loadout.
    if depth == 1 and not locks & {n.casefold() for n in energy_trigger.HOSTS}:
        for name, trial in energy_trigger.trials(worker, gd, b, b.spec, locked_spirit_gems=locks, one_button=entry.one_button):
            evaluator.invalidate()
            if left() < FULL_PRICE + 5:
                break
            row = dict(family="trigger", tried=1, steps=[f"with {name}"])
            log.append(row)
            settle(trial, spent, [("with", name)], row)
        evaluator.invalidate()
    if depth <= 1 and (layout_edits := _weapon_layout_edits(worker, gd, b, b.spec, locks=locks)):
        for name, trial in layout_edits:
            evaluator.invalidate()
            if left() < FULL_PRICE + 5:
                break
            row = dict(family="weapon_layout", tried=1, steps=[name])
            log.append(row)
            settle(trial, spent, [("weapon_layout", name)], row)
        evaluator.invalidate()
    if not depth and (choices := list(_choice_edits(gd, b.asc.name, b.spec, locks))):
        now, ev = estimate(b.spec, 0.0, None)
        row = dict(family="ascendancy", estimate=now, tried=0, steps=[])
        log.append(row)
        better = []
        for name, trial in choices if now is not None else ():
            if left() < CHOICE_SHARE * seconds:
                break
            row["tried"] += 1
            v, _ = estimate(trial, spent, ev.stats)
            if v is not None and v > now + 0.03:
                better.append((v, name, trial))
        if better:
            v, name, trial = max(better, key=lambda e: (e[0], e[1]))
            row.update(steps=[name], expected=round(v - now, 2))
            settle(trial, spent, [("choice", name)], row)
    plan = (*(("supports",) if supports_first else ()), "numbers", *(() if depth else ("skills",)),
            "supports", "numbers", "supports", "numbers")
    for family in plan:
        if left() < FULL_PRICE + 5:
            break
        if family == "skills":  # The estimate below does not see the time that a second skill takes.
            for name in [n for n, _ in _spare_skills(gd, entry, b.spec, locks)][:SPARE_TRIES]:
                trial = dict(_spare_skills(gd, entry, b.spec, locks)).get(name)  # Of the version kept so far.
                if left() < FULL_PRICE + 5:
                    break
                if trial is None:
                    continue
                row = dict(family=family, tried=1, steps=[f"without {name}"])
                log.append(row)
                settle(trial, spent, [("without", name)], row)
            continue
        now, ev = estimate(b.spec, 0.0, None)
        if now is None:
            break
        first, stats, spec, cost, steps = now, ev.stats, b.spec, 0.0, []
        row = dict(family=family, estimate=round(now, 2))
        log.append(row)
        passes = 0
        while left() > FULL_PRICE and passes < (3 if family == "numbers" else 1):
            passes += 1
            if passes > 1:
                evaluator.ensure_loaded(spec)  # The calls below score the loaded build.
            if family == "numbers":
                _prefetch_number_scores(evaluator, gd, spec, b.tier)
                edits = [*_affix_edits(evaluator, gd, spec, b.tier), *_anoint_edits(evaluator, gd, spec, b.tier),
                         *_coin_edits(evaluator, spec, b.tier), *_tree_edits(evaluator, gd, spec)]
            else:
                edits = [*_support_edits(evaluator, gd, b, spec, ev, economy, ceiling - spent, locks)]
            tree_queue, other_queue, seen = [], [], set()
            for kind in sorted({e[1] for e in edits}):  # Run tree swaps while `spec` is loaded, then take turns across item edits.
                ranked = sorted((e for e in edits if e[1] == kind), key=lambda e: (-e[0], e[2]))
                unique = [e for e in ranked if (e[1], e[2]) not in failed and e[2].split(" > ")[-1] not in misjudged and not (e[2] in seen or seen.add(e[2]))]
                size = PER_KIND[kind]
                picked = unique[depth * size:(depth + 1) * size]
                if kind == "tree":
                    tree_queue.extend(picked)
                else:
                    other_queue += [(k, e) for k, e in enumerate(picked)]
            queue = tree_queue + [e for _, e in sorted(other_queue, key=lambda q: q[0])]
            better = []
            for gain, kind, name, trial, extra in queue:
                if left() < FULL_PRICE:
                    break
                v, _ = estimate(trial, spent + extra, stats)
                if v is not None and v > now + 0.03:
                    better.append((v, kind, name, trial, extra, last_rough))
            row["tried"] = row.get("tried", 0) + len(queue)
            if not better:
                row["complete"] = left() >= FULL_PRICE
                break
            better.sort(key=lambda e: (-e[0], e[2]))
            if family == "supports":
                now, kind, name, spec, cost, _ = better[0]
                steps.append((kind, name))
                break
            # Stack the winners in order, keeping each one only while it still helps on top of the others.
            origin = spec
            for v, kind, name, trial, _, cand_rough in better:
                if left() < FULL_PRICE:
                    break
                merged = trial if spec is origin else _merge(gd, origin, trial, spec)
                if merged is None:
                    continue
                if spec is not origin:
                    v, _ = estimate(merged, spent, stats)
                    cand_rough = last_rough
                if v is not None and v > now + 0.03:
                    spec, now = merged, v
                    incumbent_rough = cand_rough
                    steps.append((kind, name))
        row.update(steps=[f"{k} {n}" for k, n in steps], expected=round(now - first, 2))
        if not steps:
            continue
        if settle(spec, spent + cost, steps, row):
            spent += cost
        elif family == "supports" and row.get("fitness", 0.0) < row.get("before", 0.0):
            # The estimate misses what this support costs, such as paid Rage. In another slot it would mislead again.
            misjudged.add(name.split(" > ")[-1])
    # Nothing in this part of the lists helps any more. The next try on this loadout looks further down.
    exhausted = any(r["family"] == "numbers" and r.get("complete") and not r["steps"] for r in log)
    meta = dict(
        sim=b.sim.to_dict(),
        exhausted=exhausted,
        start=base["fitness"],
        end=best["fitness"],
        seconds=round(time.perf_counter() - start, 1),
        screens=screens,
        rounds=log,
        backend=eff_backend,
        requested_backend=req_backend,
    )
    if fallback_reason is not None:
        meta["fallback_reason"] = fallback_reason
    return best, meta


def _merge(gd, origin, trial, spec):
    """The change from `origin` to `trial`, applied to `spec`. None when they touch the same thing."""
    out = deepcopy(spec)
    was, new = {i["slot"]: i["raw"] for i in origin["items"]}, {i["slot"]: i["raw"] for i in trial["items"]}
    for item in out["items"]:
        slot = item["slot"]
        if new[slot] != was[slot]:
            if item["raw"] != was[slot]:
                return None
            item["raw"] = new[slot]
    if trial.get("jewelTemplate") != origin.get("jewelTemplate"):
        if spec.get("jewelTemplate") != origin.get("jewelTemplate"):
            return None
        out["jewelTemplate"] = trial["jewelTemplate"]
    a, z, have = set(map(int, origin["nodes"])), set(map(int, trial["nodes"])), set(map(int, spec["nodes"]))
    if a != z:
        add, drop = z - a, a - z
        if add & have or drop - have:
            return None
        out["nodes"] = [n for n in spec["nodes"] if int(n) not in drop] + sorted(add)
        for table in ("weaponSets", "attributeChoices"):
            values = {k: v for k, v in (out.get(table) or {}).items() if int(k) not in drop}
            values.update({k: v for k, v in (trial.get(table) or {}).items() if int(k) in add})
            out[table] = values
        if tree_issues(gd, out):
            return None
    return out
