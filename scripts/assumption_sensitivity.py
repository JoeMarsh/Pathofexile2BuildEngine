"""Sensitivity of one fixed candidate to each unresolved assumption. No search, no training.

    python scripts/assumption_sensitivity.py --out report.json [--xml build.xml] [--with-buff NAME ...]

For every rule in `research_search.ASSUMPTIONS` the candidate is simulated officially (the assumption
earns nothing) and again inside a paired experiment that applies only that rule. A rule the
simulation never reaches on this candidate is reported as `not_reached`, which is a missing-data
reason, not a zero effect. `--with-buff` adds a named buff to a second, clearly synthetic copy so
gated name effects can be exercised.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

SEED, BOSS, MAPS = 424_242, 24, 24


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--xml", type=Path, default=ROOT / "tests/fixtures/artifact/clean.xml")
    ap.add_argument("--skill", default="Lightning Arrow")
    ap.add_argument("--with-buff", action="append", default=[])
    ap.add_argument("--synthetic", action="store_true",
                    help="also run the synthetic reference evaluation from tests/test_sim_v3.py, with the same buffs")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    from poe2_engine import artifact_check
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.mechanic_primitives import DEFAULT_INTERACTIONS_PATH, load_verified_interactions
    from poe2_engine.pob_runtime import PoBWorker
    from poe2_engine.research_search import ASSUMPTIONS, experiment
    from poe2_engine.sim import simulate_build_suite

    gem = load_game_data().find_gem(args.skill)
    data = args.xml.read_bytes()
    worker = PoBWorker()
    try:
        ev = worker.evaluate_xml(data.decode("utf-8"))
    finally:
        worker.close()

    def suite(evaluation):
        r = simulate_build_suite(evaluation, main_gem=gem, boss_runs=BOSS, map_runs=MAPS, seed=SEED, playstyle="softcore")
        return {"combined": r.combined_sim_score, "maps_per_hour": r.t15_map.maps_per_hour,
                "kill_rate": r.pinnacle_boss.kill_rate, "ttk": r.pinnacle_boss.avg_ttk_seconds,
                "map_deathless": r.t15_map.deathless_rate}

    variants = {"as_exported": ev}
    if args.with_buff:
        buffs = list(ev.stats.active_buffs) + list(args.with_buff)
        variants["synthetic_with_" + "+".join(b.lower().replace(" ", "_") for b in args.with_buff)] = replace(
            ev, stats=replace(ev.stats, active_buffs=buffs))
    if args.synthetic:
        from test_sim_v3 import _make_eval, _make_stats

        variants["synthetic_reference"] = _make_eval(_make_stats(), "Deadeye", args.skill)
        if args.with_buff:
            variants["synthetic_reference_with_buffs"] = _make_eval(
                _make_stats(active_buffs=list(args.with_buff)), "Deadeye", args.skill)
    registry = load_verified_interactions()
    report = {"artifact_id": artifact_check.artifact_id(data), "skill": args.skill, "seed": SEED,
              "boss_runs": BOSS, "map_runs": MAPS, "game_patch": registry.game_patch, "training_credit": False,
              "note": "Model sensitivity only. A large delta says the assumption matters to this candidate. It is not evidence that the effect exists.",
              "variants": {}}
    for label, evaluation in variants.items():
        official = suite(evaluation)
        rows = {}
        for rule in sorted(ASSUMPTIONS):
            with experiment({rule}) as applied:
                assumed = suite(evaluation)
            reached = rule in applied
            delta = {k: round(assumed[k] - official[k], 4) for k in official}
            rows[rule] = {"reached": reached, "delta": delta if reached else None,
                          "reason": None if reached else "not_reached: this candidate never exercises the assumption",
                          "moves_score": bool(reached and abs(delta["combined"]) >= 0.01)}
        if official["combined"] <= 0.0:
            for v in rows.values():
                if v["reached"] and not v["moves_score"]:
                    v["reason"] = "floored: the candidate scores zero officially, so a zero delta is not informative"
        report["variants"][label] = {"official": official, "assumptions": rows,
                                     "informative": official["combined"] > 0.0,
                                     "pivotal": sorted((r for r, v in rows.items() if v["moves_score"]),
                                                       key=lambda r: -abs(rows[r]["delta"]["combined"]))}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=1), encoding="utf-8")
    for label, block in report["variants"].items():
        print(label, block["official"]["combined"], {r: block["assumptions"][r]["delta"]["combined"] for r in block["pivotal"]},
              "not reached:", sum(1 for v in block["assumptions"].values() if not v["reached"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
