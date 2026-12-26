"""Patch-Day Unverified Sweep + Drop-One Ablation + Min-Max Sensitivity Bounds (`#9` / Radar #2 & #3).

Strictly isolated counterfactual triage tool — NEVER mutates official archives, input JSONL
cohorts, or `verified_interactions.json`!

Pipeline:
  1. Loads a frozen cohort of archived builds (`--entries` JSONL or archive JSON) and selects
     `unverified_hypothesis` rules from `verified_interactions.json` (all or `--rules` subset).
  2. Sweeps unverified mechanics ON vs official baseline across the cohort inside isolated
     `research_search.experiment(...)` blocks.
  3. Runs exact **Drop-One Ablation** on every lifted build (turning off each active unverified
     rule one at a time, plus standalone `{r}` check) to measure true marginal lift, builds lifted
     above threshold, rank reversals, and `standalone` vs `coupled_prerequisite` classification.
  4. Computes **Min-Max Sensitivity Bounds** `[conservative_min .. optimistic_max]` for
     parameterized/disputed assumptions (uptime, overlap, stack/trigger rates) so rules with an
     optimistic ceiling `< +2 pts` are immediately marked `PARK (low ceiling)` while high-floor
     rules (`conservative_min >= +2 pts`) jump to `#1 VERIFY NOW`.

Usage:
    python scripts/patch_triage.py --entries cohort/entries.jsonl --workers 4 --json-out triage.json --md-out triage.md
    python scripts/patch_triage.py --entries cohort/entries.jsonl --rules blazing_vortex_copies,ghost_dance_shroud_recovery
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import sys
from typing import Any, Callable, Iterable

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.mechanic_primitives import (
    DEFAULT_INTERACTIONS_PATH,
    InteractionRegistry,
    VerifiedInteraction,
    load_verified_interactions,
)
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.research_search import ASSUMPTIONS, experiment
from poe2_engine.score_sensitivity import compare_ranks


@dataclass(frozen=True)
class SensitivityBoundSpec:
    """Min-max parameter envelope relative to nominal experimental lift for a disputed assumption."""

    parameter: str
    conservative_scale: float
    optimistic_scale: float
    conservative_note: str
    optimistic_note: str


# Explicit envelopes for parameterized / disputed Tier-2 assumptions (uptime, overlap, procs)
DEFAULT_SENSITIVITY_SPECS: dict[str, SensitivityBoundSpec] = {
    "waystone_adjacent_pack_exposure": SensitivityBoundSpec(
        "pack_alignment_overlap", 0.35, 1.35, "35% adjacent-pack aim overlap", "135% dense corridor alignment"
    ),
    "sunder_cascade_contact": SensitivityBoundSpec(
        "cascade_wave_hits", 0.50, 1.50, "1 extra wave contact", "full evenly spaced multi-wave overlap"
    ),
    "shield_wall_blast_shape": SensitivityBoundSpec(
        "wall_segment_geometry", 0.50, 1.30, "curved/partial segment reach", "straight line max reach"
    ),
    "ghost_dance_shroud_recovery": SensitivityBoundSpec(
        "initial_shrouds_and_recharge", 0.33, 1.00, "1 shroud at boss start", "full 3 shrouds at boss start"
    ),
    "blink_roll_availability": SensitivityBoundSpec(
        "blink_cooldown_uptime", 0.40, 1.15, "40% reposition ready uptime", "ready every reposition + dodge"
    ),
    "mirage_archer_uptime_credit": SensitivityBoundSpec(
        "mirage_boss_uptime", 0.35, 1.25, "10% effective boss uptime", "35% sustained boss uptime"
    ),
    "mirage_deadeye_uptime_credit": SensitivityBoundSpec(
        "mirage_deadeye_uptime", 0.35, 1.25, "9% effective boss uptime", "31% duration/cd ceiling"
    ),
    "fire_spell_on_hit_trigger_credit": SensitivityBoundSpec(
        "trigger_proc_rate", 0.30, 1.40, "sparse single-target procs", "near-CD-capped triggers"
    ),
    "infusion_remnant_supply_rates": SensitivityBoundSpec(
        "remnant_pickup_rate", 0.25, 1.40, "25% pickup rate on moving boss", "100% pickup + instant consumption"
    ),
    "shard_scavenger_reload_lift": SensitivityBoundSpec(
        "ailment_consume_cadence", 0.35, 1.20, "intermittent reload skips", "every reload skipped on CD"
    ),
    "blazing_vortex_copies": SensitivityBoundSpec(
        "vortex_overlap_copies", 0.50, 1.50, "1 copied hit / explosion", "3 overlapping copies per cast"
    ),
    "charged_mark_shocked_ground": SensitivityBoundSpec(
        "boss_ground_uptime", 0.35, 1.45, "10% stationary boss uptime", "60% boss ground uptime"
    ),
    "item_granted_main_skill": SensitivityBoundSpec(
        "granted_skill_hit_cadence", 0.50, 1.20, "delayed cooldown cadence", "exact on-CD single-target hits"
    ),
    "critical_weakness_from_mark": SensitivityBoundSpec(
        "mark_consume_stacks", 0.30, 1.10, "3 stacks average", "capped 10 stacks sustained"
    ),
    "armour_between_consumptions": SensitivityBoundSpec(
        "broken_armour_duty_cycle", 0.30, 1.00, "30% uptime between consumes", "100% broken-armour window"
    ),
    "withering_presence_boss_contact": SensitivityBoundSpec(
        "presence_4m_uptime", 0.25, 1.00, "25% close-range contact", "100% within 4m presence"
    ),
    "ignited_ground_gas_explosion": SensitivityBoundSpec(
        "trail_detonation_rate", 0.40, 1.25, "intermittent movement ignition", "continuous cloud detonation"
    ),
}

_FALLBACK_SENSITIVITY_SPEC = SensitivityBoundSpec(
    "uptime_or_overlap", 0.40, 1.50, "40% conservative realization", "150% optimistic realization"
)


@dataclass(frozen=True)
class EvalOutcome:
    """Immutable counterfactual evaluation outcome for one `(build, rule_set, bound_mode)`."""

    score: float
    applied_rules: frozenset[str] = frozenset()
    ok: bool = True
    error: str | None = None
    # Optional direct min/max overrides when a custom/parameterized evaluator computes exact bounds
    conservative_delta: float | None = None
    optimistic_delta: float | None = None


BuildEvaluator = Callable[[dict[str, Any], frozenset[str], str], EvalOutcome]


def load_cohort_entries(entries_path: Path, *, limit: int | None = None) -> list[dict[str, Any]]:
    """Read frozen cohort rows strictly read-only from JSONL or archive JSON."""
    if not entries_path.is_file():
        raise FileNotFoundError(f"Cohort file not found: {entries_path}")
    rows: list[dict[str, Any]] = []
    if entries_path.suffix.lower() == ".jsonl":
        with entries_path.open(encoding="utf-8-sig") as fh:
            for idx, line in enumerate(fh, 1):
                if limit is not None and len(rows) >= limit:
                    break
                s = line.strip()
                if not s:
                    continue
                rec = json.loads(s)
                if "entry" not in rec:
                    rec = {"id": str(rec.get("id") or f"row#{idx}"), "entry": rec}
                else:
                    rec.setdefault("id", str(rec["entry"].get("archetype_key") or f"row#{idx}"))
                rows.append(rec)
    else:
        doc = json.loads(entries_path.read_text(encoding="utf-8-sig"))
        if isinstance(doc, list):
            for idx, rec in enumerate(doc, 1):
                if limit is not None and len(rows) >= limit:
                    break
                if isinstance(rec, dict):
                    rows.append(rec if "entry" in rec else {"id": str(rec.get("id") or f"row#{idx}"), "entry": rec})
        elif isinstance(doc, dict) and ("archetypes" in doc or "cells" in doc):
            for table in ("archetypes", "cells"):
                for key, entry in (doc.get(table) or {}).items():
                    if limit is not None and len(rows) >= limit:
                        break
                    rows.append({"id": f"{table}:{key}", "table": table, "key": key, "entry": entry})
        elif isinstance(doc, dict):
            rows.append(doc if "entry" in doc else {"id": str(doc.get("id") or "row#1"), "entry": doc})
    return rows


def resolve_target_rules(
    registry: InteractionRegistry,
    requested_rules: Iterable[str] | None = None,
) -> list[VerifiedInteraction]:
    """Select target Tier-2 (`unverified_hypothesis`) rules from `verified_interactions.json`."""
    if requested_rules:
        cleaned: list[str] = []
        for item in requested_rules:
            for tok in str(item).split(","):
                t = tok.strip()
                if t and t not in cleaned:
                    cleaned.append(t)
        selected: list[VerifiedInteraction] = []
        for rid in cleaned:
            rule = registry.get(rid)
            if rule is None:
                raise ValueError(f"Unknown rule ID in --rules: {rid!r}")
            if rule.is_disproved:
                raise ValueError(f"Disproved rule cannot be triaged for credit: {rid!r}")
            if rule.status != "unverified_hypothesis":
                raise ValueError(f"Rule {rid!r} has status {rule.status!r}, expected 'unverified_hypothesis'")
            selected.append(rule)
        return selected

    return [r for r in registry.interactions if r.status == "unverified_hypothesis"]


def classify_triage_decision(
    *,
    reached: bool,
    conservative_min: float,
    optimistic_max: float,
    lift_threshold: float = 2.0,
    verify_floor: float = 2.0,
) -> str:
    """Classify a Tier-2 rule into `#1 VERIFY NOW`, `VERIFY SOON (wide bounds)`, `PARK (low ceiling)`, or `UNREACHED`."""
    if not reached:
        return "UNREACHED (needs targeted build)"
    if optimistic_max < lift_threshold:
        return "PARK (low ceiling)"
    if conservative_min >= verify_floor:
        return "#1 VERIFY NOW"
    return "VERIFY SOON (wide bounds)"


def _classify_coupling(
    marginal_lifts: list[float],
    standalone_lifts: list[float],
    eps: float = 0.05,
) -> str:
    if not marginal_lifts:
        return "unreached"
    max_m = max(marginal_lifts)
    max_s = max(standalone_lifts) if standalone_lifts else 0.0
    if max_m <= eps and max_s <= eps:
        return "zero_effect"
    if max_m > eps and max_s <= eps:
        return "coupled_prerequisite"
    if max_m > max_s * 1.5 + 0.5:
        return "coupled_synergy"
    if max_s > eps and max_m <= eps:
        return "redundant_overlap"
    return "standalone"


# ---------------------------------------------------------------------------
# Live PoB2 + Simulator Counterfactual Worker (isolated, strictly read-only)
# ---------------------------------------------------------------------------

_POOL_STATE: dict[str, Any] = {}


def _init_triage_worker(cache_dir: str, seed: int, boss_runs: int, map_runs: int) -> None:
    cdir = Path(cache_dir)
    _POOL_STATE["gd"] = load_game_data(cdir, auto_extract=False)
    _POOL_STATE["economy"] = load_economy_snapshot(cache_dir=cdir, allow_network=False)
    _POOL_STATE["worker"] = PoBWorker()
    _POOL_STATE["seed"] = seed
    _POOL_STATE["boss_runs"] = boss_runs
    _POOL_STATE["map_runs"] = map_runs


def _evaluate_entry_live_bundle(
    row: dict[str, Any],
    executable_rules: tuple[str, ...],
    *,
    worker: PoBWorker,
    gd: Any,
    economy: Any,
    seed: int,
    boss_runs: int,
    map_runs: int,
) -> dict[str, Any]:
    """Restore one archived build once and run official + all-on + exact drop-one ablations."""
    from poe2_engine.archive_reprice import Rejected, _priced_encounter, restore_priced_build
    from poe2_engine.scoring import joint_fitness
    from poe2_engine.trainer import ArchiveEntry

    bid = str(row["id"])
    entry_doc = row["entry"]
    try:
        ae = ArchiveEntry.from_dict(entry_doc)
        b = restore_priced_build(worker, gd, economy, ae)
        _priced_encounter(worker, gd, ae, b)
        assert b.encounter is not None and b.score is not None

        off_sim = b.encounter.simulate(seed=seed, boss_runs=boss_runs, map_runs=map_runs)
        off_score = float(joint_fitness(b.score.overall, off_sim.combined_sim_score, valid=b.report.valid))

        def _sim_with(rule_set: frozenset[str]) -> tuple[float, frozenset[str]]:
            if not rule_set:
                return off_score, frozenset()
            with experiment(rule_set) as applied:
                sim = b.encounter.simulate(seed=seed, boss_runs=boss_runs, map_runs=map_runs)
            sc = float(joint_fitness(b.score.overall, sim.combined_sim_score, valid=b.report.valid))
            return sc, frozenset(applied)

        exec_set = frozenset(r for r in executable_rules if r in ASSUMPTIONS)
        all_on_score, applied_all = _sim_with(exec_set)
        drop_one: dict[str, float] = {}
        standalone: dict[str, float] = {}
        if applied_all:
            for r in sorted(applied_all):
                without_sc, _ = _sim_with(applied_all - {r})
                drop_one[r] = round(all_on_score - without_sc, 4)
                solo_sc, _ = _sim_with(frozenset({r}))
                standalone[r] = round(solo_sc - off_score, 4)

        return {
            "build_id": bid,
            "ascendancy": ae.ascendancy_name,
            "main_skill": ae.main_skill,
            "ok": True,
            "error": None,
            "official_score": round(off_score, 4),
            "all_on_score": round(all_on_score, 4),
            "total_lift": round(all_on_score - off_score, 4),
            "applied_rules": sorted(applied_all),
            "drop_one_marginal": drop_one,
            "standalone_lift": standalone,
            "bound_overrides": {},
        }
    except (Rejected, Exception) as exc:
        return {
            "build_id": bid,
            "ascendancy": str(entry_doc.get("ascendancy_name") or ""),
            "main_skill": str(entry_doc.get("main_skill") or ""),
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "official_score": 0.0,
            "all_on_score": 0.0,
            "total_lift": 0.0,
            "applied_rules": [],
            "drop_one_marginal": {},
            "standalone_lift": {},
            "bound_overrides": {},
        }


def _pool_task(args: tuple[dict[str, Any], tuple[str, ...]]) -> dict[str, Any]:
    row, exec_rules = args
    return _evaluate_entry_live_bundle(
        row,
        exec_rules,
        worker=_POOL_STATE["worker"],
        gd=_POOL_STATE["gd"],
        economy=_POOL_STATE["economy"],
        seed=_POOL_STATE["seed"],
        boss_runs=_POOL_STATE["boss_runs"],
        map_runs=_POOL_STATE["map_runs"],
    )


def _evaluate_entry_with_custom_evaluator(
    row: dict[str, Any],
    target_rule_ids: tuple[str, ...],
    evaluator: BuildEvaluator,
) -> dict[str, Any]:
    """Run official, all-on, exact drop-one, standalone, and min/max checks via a pluggable evaluator."""
    bid = str(row["id"])
    entry_doc = row.get("entry") or {}
    asc = str(entry_doc.get("ascendancy_name") or entry_doc.get("ascendancy") or "")
    main_sk = str(entry_doc.get("main_skill") or "")

    off = evaluator(row, frozenset(), "nominal")
    if not off.ok or not math.isfinite(off.score):
        return {
            "build_id": bid,
            "ascendancy": asc,
            "main_skill": main_sk,
            "ok": False,
            "error": off.error or "official_eval_failed",
            "official_score": 0.0,
            "all_on_score": 0.0,
            "total_lift": 0.0,
            "applied_rules": [],
            "drop_one_marginal": {},
            "standalone_lift": {},
            "bound_overrides": {},
        }

    all_set = frozenset(target_rule_ids)
    all_on = evaluator(row, all_set, "nominal")
    if not all_on.ok or not math.isfinite(all_on.score):
        return {
            "build_id": bid,
            "ascendancy": asc,
            "main_skill": main_sk,
            "ok": False,
            "error": all_on.error or "all_on_eval_failed",
            "official_score": round(off.score, 4),
            "all_on_score": round(off.score, 4),
            "total_lift": 0.0,
            "applied_rules": [],
            "drop_one_marginal": {},
            "standalone_lift": {},
            "bound_overrides": {},
        }

    applied_all = frozenset(all_on.applied_rules) & all_set
    drop_one: dict[str, float] = {}
    standalone: dict[str, float] = {}
    bound_overrides: dict[str, tuple[float, float]] = {}

    for r in sorted(applied_all):
        without_r = evaluator(row, applied_all - {r}, "nominal")
        marginal = (all_on.score - without_r.score) if without_r.ok else 0.0
        drop_one[r] = round(marginal, 4)

        solo = evaluator(row, frozenset({r}), "nominal")
        solo_lift = (solo.score - off.score) if solo.ok else 0.0
        standalone[r] = round(solo_lift, 4)

        # Query explicit conservative/optimistic bounds from the evaluator when it differentiates bound_mode
        cons_all = evaluator(row, applied_all, "conservative")
        cons_without = evaluator(row, applied_all - {r}, "conservative")
        opt_all = evaluator(row, applied_all, "optimistic")
        opt_without = evaluator(row, applied_all - {r}, "optimistic")

        if solo.conservative_delta is not None and solo.optimistic_delta is not None:
            bound_overrides[r] = (round(solo.conservative_delta, 4), round(solo.optimistic_delta, 4))
        elif cons_all.ok and cons_without.ok and opt_all.ok and opt_without.ok:
            c_marg = cons_all.score - cons_without.score
            o_marg = opt_all.score - opt_without.score
            if abs(c_marg - marginal) > 1e-6 or abs(o_marg - marginal) > 1e-6:
                bound_overrides[r] = (round(min(c_marg, o_marg), 4), round(max(c_marg, o_marg), 4))

    return {
        "build_id": bid,
        "ascendancy": asc,
        "main_skill": main_sk,
        "ok": True,
        "error": None,
        "official_score": round(off.score, 4),
        "all_on_score": round(all_on.score, 4),
        "total_lift": round(all_on.score - off.score, 4),
        "applied_rules": sorted(applied_all),
        "drop_one_marginal": drop_one,
        "standalone_lift": standalone,
        "bound_overrides": bound_overrides,
    }


def aggregate_triage_results(
    build_results: list[dict[str, Any]],
    target_rules: list[VerifiedInteraction],
    *,
    registry: InteractionRegistry,
    sensitivity_specs: dict[str, SensitivityBoundSpec] | None = None,
    lift_threshold: float = 2.0,
    verify_floor: float = 2.0,
) -> dict[str, Any]:
    """Aggregate drop-one ablations, cohort rank impacts, and min-max sensitivity classifications."""
    specs = sensitivity_specs if sensitivity_specs is not None else DEFAULT_SENSITIVITY_SPECS
    ok_builds = [b for b in build_results if b.get("ok")]

    official_scores = {b["build_id"]: float(b["official_score"]) for b in ok_builds}
    all_on_scores = {b["build_id"]: float(b["all_on_score"]) for b in ok_builds}
    cohort_rank_diff = (
        compare_ranks(official_scores, all_on_scores) if len(ok_builds) >= 2 else None
    )

    rule_rows: list[dict[str, Any]] = []
    for rule in target_rules:
        rid = rule.id
        spec = specs.get(rid, _FALLBACK_SENSITIVITY_SPEC)
        reached_builds = [b for b in ok_builds if rid in (b.get("applied_rules") or ())]
        marginal_lifts = [float(b["drop_one_marginal"].get(rid, 0.0)) for b in reached_builds]
        standalone_lifts = [float(b["standalone_lift"].get(rid, 0.0)) for b in reached_builds]
        lifted_above = [b for b, m in zip(reached_builds, marginal_lifts) if m >= lift_threshold]

        max_marginal = max(marginal_lifts) if marginal_lifts else 0.0
        mean_marginal = (sum(marginal_lifts) / len(marginal_lifts)) if marginal_lifts else 0.0
        max_standalone = max(standalone_lifts) if standalone_lifts else 0.0

        # Min-Max Sensitivity Bounds
        cons_vals: list[float] = []
        opt_vals: list[float] = []
        for b, m_lift in zip(reached_builds, marginal_lifts):
            ov = (b.get("bound_overrides") or {}).get(rid)
            if ov is not None:
                c_val, o_val = float(ov[0]), float(ov[1])
            else:
                # Scale nominal measured marginal lift by conservative/optimistic parameter envelope
                base_pos = max(0.0, m_lift)
                c_val = base_pos * spec.conservative_scale
                o_val = base_pos * spec.optimistic_scale
            cons_vals.append(c_val)
            opt_vals.append(o_val)

        conservative_min = max(cons_vals) if cons_vals else 0.0
        optimistic_max = max(opt_vals) if opt_vals else 0.0
        if optimistic_max < conservative_min:
            conservative_min, optimistic_max = optimistic_max, conservative_min

        # Drop-one cohort rank reversals (all-on vs all-on-without-r)
        rank_impact = None
        if reached_builds and len(ok_builds) >= 2:
            without_scores = {
                b["build_id"]: float(b["all_on_score"]) - float(b["drop_one_marginal"].get(rid, 0.0))
                for b in ok_builds
            }
            rd = compare_ranks(all_on_scores, without_scores)
            rank_impact = {
                "winner_changed": bool(rd["winner_changed"]),
                "reversals": int(rd["reversals"]),
                "moved": int(rd["moved"]),
                "max_shift": int(rd["max_shift"]),
                "cutoff_changes": len(rd["top_changes"]),
            }

        coupling = _classify_coupling(marginal_lifts, standalone_lifts)
        triage_status = classify_triage_decision(
            reached=bool(reached_builds),
            conservative_min=conservative_min,
            optimistic_max=optimistic_max,
            lift_threshold=lift_threshold,
            verify_floor=verify_floor,
        )

        top_lifted_builds = [
            {
                "build_id": b["build_id"],
                "ascendancy": b.get("ascendancy", ""),
                "main_skill": b.get("main_skill", ""),
                "marginal_lift": round(float(b["drop_one_marginal"].get(rid, 0.0)), 4),
                "standalone_lift": round(float(b["standalone_lift"].get(rid, 0.0)), 4),
            }
            for b in sorted(
                reached_builds,
                key=lambda x: -float(x["drop_one_marginal"].get(rid, 0.0)),
            )[:5]
        ]

        rule_rows.append(
            {
                "rule_id": rid,
                "registry_status": rule.status,
                "priority": int((rule.coverage or {}).get("priority", 3)),
                "in_sim_assumptions": rid in ASSUMPTIONS,
                "triage_status": triage_status,
                "builds_reached": len(reached_builds),
                "builds_lifted_above_threshold": len(lifted_above),
                "max_marginal_lift": round(max_marginal, 4),
                "mean_marginal_lift": round(mean_marginal, 4),
                "max_standalone_lift": round(max_standalone, 4),
                "coupling": coupling,
                "sensitivity_bounds": {
                    "parameter": spec.parameter,
                    "conservative_min": round(conservative_min, 4),
                    "nominal": round(max_marginal, 4),
                    "optimistic_max": round(optimistic_max, 4),
                    "conservative_note": spec.conservative_note,
                    "optimistic_note": spec.optimistic_note,
                },
                "rank_impact": rank_impact,
                "top_lifted_builds": top_lifted_builds,
                "verification_questions": list(rule.verification_questions),
            }
        )

    _ORDER = {
        "#1 VERIFY NOW": 0,
        "VERIFY SOON (wide bounds)": 1,
        "PARK (low ceiling)": 2,
        "UNREACHED (needs targeted build)": 3,
    }
    rule_rows.sort(
        key=lambda r: (
            _ORDER.get(r["triage_status"], 9),
            -float(r["sensitivity_bounds"]["conservative_min"]),
            -float(r["sensitivity_bounds"]["optimistic_max"]),
            -float(r["max_marginal_lift"]),
            int(r["priority"]),
            r["rule_id"],
        )
    )

    counts_by_status: dict[str, int] = {}
    for row in rule_rows:
        st = row["triage_status"]
        counts_by_status[st] = counts_by_status.get(st, 0) + 1

    return {
        "tool": "patch_triage",
        "game_patch": registry.game_patch,
        "training_credit": False,
        "note": "Strictly isolated counterfactual triage. Official archives and verified_interactions.json were NOT modified.",
        "thresholds": {
            "lift_threshold": lift_threshold,
            "verify_floor": verify_floor,
        },
        "summary": {
            "cohort_builds_total": len(build_results),
            "cohort_builds_ok": len(ok_builds),
            "cohort_builds_lifted": sum(1 for b in ok_builds if float(b.get("total_lift") or 0.0) > 0.01),
            "rules_triaged": len(rule_rows),
            "triage_counts": counts_by_status,
        },
        "cohort_rank_diff": cohort_rank_diff,
        "rules": rule_rows,
        "builds": build_results,
    }


def run_triage(
    *,
    entries_path: Path,
    rules: Iterable[str] | None = None,
    cache_dir: Path = CACHE_DIR,
    interactions_path: Path = DEFAULT_INTERACTIONS_PATH,
    workers: int = 1,
    seed: int = 424_242,
    boss_runs: int = 10,
    map_runs: int = 6,
    lift_threshold: float = 2.0,
    verify_floor: float = 2.0,
    limit: int | None = None,
    evaluator: BuildEvaluator | None = None,
    sensitivity_specs: dict[str, SensitivityBoundSpec] | None = None,
) -> dict[str, Any]:
    """Execute Patch-Day Triage sweep + drop-one ablation + min-max bounds."""
    registry = load_verified_interactions(interactions_path)
    target_rules = resolve_target_rules(registry, rules)
    cohort = load_cohort_entries(entries_path, limit=limit)
    rule_ids = tuple(r.id for r in target_rules)

    build_results: list[dict[str, Any]] = []
    if evaluator is not None:
        for row in cohort:
            build_results.append(_evaluate_entry_with_custom_evaluator(row, rule_ids, evaluator))
    else:
        exec_rules = tuple(rid for rid in rule_ids if rid in ASSUMPTIONS)
        if workers > 1 and len(cohort) > 1:
            with ProcessPoolExecutor(
                max_workers=workers,
                initializer=_init_triage_worker,
                initargs=(str(cache_dir), seed, boss_runs, map_runs),
            ) as pool:
                tasks = [(row, exec_rules) for row in cohort]
                build_results = list(pool.map(_pool_task, tasks))
        else:
            gd = load_game_data(cache_dir, auto_extract=False)
            economy = load_economy_snapshot(cache_dir=cache_dir, allow_network=False)
            with closing(PoBWorker()) as worker:
                for row in cohort:
                    build_results.append(
                        _evaluate_entry_live_bundle(
                            row,
                            exec_rules,
                            worker=worker,
                            gd=gd,
                            economy=economy,
                            seed=seed,
                            boss_runs=boss_runs,
                            map_runs=map_runs,
                        )
                    )

    return aggregate_triage_results(
        build_results,
        target_rules,
        registry=registry,
        sensitivity_specs=sensitivity_specs,
        lift_threshold=lift_threshold,
        verify_floor=verify_floor,
    )


def render_markdown(report: dict[str, Any]) -> str:
    """Render a clean Markdown Patch-Day Triage Dashboard."""
    s = report["summary"]
    th = report["thresholds"]
    lines = [
        "# Patch-Day Unverified Triage Dashboard (Sweep + Drop-One + Min-Max Bounds)",
        "",
        f"> **Isolation Guarantee:** {report.get('note')}",
        "",
        f"- **Game Patch:** `{report.get('game_patch', 'unknown')}`",
        f"- **Cohort Builds:** {s['cohort_builds_ok']} ok / {s['cohort_builds_total']} total ({s['cohort_builds_lifted']} lifted)",
        f"- **Tier-2 Rules Triaged:** {s['rules_triaged']} | **Counts:** `{json.dumps(s['triage_counts'], sort_keys=True)}`",
        f"- **Thresholds:** `PARK` if optimistic ceiling `< +{th['lift_threshold']:.1f} pts`; `#1 VERIFY NOW` if conservative floor `>= +{th['verify_floor']:.1f} pts`",
        "",
        "## Ranked Triage Queue",
        "",
        "| Triage Decision | Rule ID | Reached | Lifted >= Threshold | Max Marginal | Min..Max Bounds | Coupling | Rank Reversals |",
        "|---|---|---:|---:|---:|---|---|---:|",
    ]
    for r in report.get("rules") or ():
        b = r["sensitivity_bounds"]
        rev = r["rank_impact"]["reversals"] if isinstance(r.get("rank_impact"), dict) else 0
        lines.append(
            f"| **{r['triage_status']}** | `{r['rule_id']}` | {r['builds_reached']} "
            f"| {r['builds_lifted_above_threshold']} | {r['max_marginal_lift']:+.2f} "
            f"| `[{b['conservative_min']:+.2f} .. {b['optimistic_max']:+.2f}]` "
            f"| `{r['coupling']}` | {rev} |"
        )

    verify_now = [r for r in (report.get("rules") or ()) if r["triage_status"] in ("#1 VERIFY NOW", "VERIFY SOON (wide bounds)")]
    if verify_now:
        lines.extend(["", "## Immediate Verification Questions (`VERIFY NOW` / `VERIFY SOON`)", ""])
        for r in verify_now[:15]:
            b = r["sensitivity_bounds"]
            lines.append(
                f"### `{r['rule_id']}` — **{r['triage_status']}** (`[{b['conservative_min']:+.2f} .. {b['optimistic_max']:+.2f}]`, `{r['coupling']}`)"
            )
            if r["top_lifted_builds"]:
                top = r["top_lifted_builds"][0]
                lines.append(
                    f"- Top lifted build: `{top['build_id']}` ({top['ascendancy']} {top['main_skill']}, "
                    f"marginal `{top['marginal_lift']:+.2f}`, standalone `{top['standalone_lift']:+.2f}`)"
                )
            for q in r.get("verification_questions") or ():
                lines.append(f"- Test: {q}")
            lines.append("")

    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--entries", type=Path, required=True, help="Frozen archived builds JSONL or archive JSON.")
    ap.add_argument(
        "--rules",
        action="append",
        default=None,
        help="Optional subset of unverified_hypothesis rule IDs (comma-separated or repeated). Default: all.",
    )
    ap.add_argument("--workers", type=int, default=1, help="Parallel worker processes (default: 1).")
    ap.add_argument("--cache", type=Path, default=CACHE_DIR, help="PoB2 cache directory (default: data/cache).")
    ap.add_argument("--interactions", type=Path, default=DEFAULT_INTERACTIONS_PATH, help="Path to verified_interactions.json.")
    ap.add_argument("--seed", type=int, default=424_242, help="Deterministic simulation seed.")
    ap.add_argument("--boss-runs", type=int, default=10, help="Boss runs per counterfactual evaluation.")
    ap.add_argument("--map-runs", type=int, default=6, help="Map runs per counterfactual evaluation.")
    ap.add_argument("--lift-threshold", type=float, default=2.0, help="Score lift threshold (default: 2.0 pts; < threshold -> PARK).")
    ap.add_argument("--verify-floor", type=float, default=2.0, help="Conservative floor for #1 VERIFY NOW (default: 2.0 pts).")
    ap.add_argument("--limit", type=int, default=None, help="Limit cohort to first N builds for quick spot checks.")
    ap.add_argument("--json-out", type=Path, default=None, help="Write JSON report to this path.")
    ap.add_argument("--md-out", type=Path, default=None, help="Write Markdown triage report to this path.")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_arg_parser()
    args = ap.parse_args(argv)
    report = run_triage(
        entries_path=args.entries,
        rules=args.rules,
        cache_dir=args.cache,
        interactions_path=args.interactions,
        workers=max(1, int(args.workers)),
        seed=args.seed,
        boss_runs=args.boss_runs,
        map_runs=args.map_runs,
        lift_threshold=args.lift_threshold,
        verify_floor=args.verify_floor,
        limit=args.limit,
    )
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    md_text = render_markdown(report)
    if args.md_out is not None:
        args.md_out.parent.mkdir(parents=True, exist_ok=True)
        args.md_out.write_text(md_text, encoding="utf-8")

    s = report["summary"]
    print(
        f"[patch_triage] builds={s['cohort_builds_ok']}/{s['cohort_builds_total']} "
        f"lifted={s['cohort_builds_lifted']} rules={s['rules_triaged']} "
        f"counts={s['triage_counts']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
