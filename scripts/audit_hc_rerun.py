"""Rerun the previous 25 searches plus data-derived discovery seeds, then validate by fixed seed."""
import argparse
import csv
import json
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
from pathlib import Path

from audit_conquerors import CACHE_DIR, ECONOMY, ROOT, enumerate_archetypes, load_game_data, read_json
from audit_t15 import holdout, priority, write_rows
from poe2_engine.granted_synergies import discovery_blueprints
from poe2_engine.pob_runtime import BuildStats
from poe2_engine.sim import simulate_map_suite
from poe2_engine.rotation_optimizer import rare_rotation_stats
from poe2_engine.trainer import _parallel_episode_entrypoint, _get_worker_game_data


def common_hc(result):
    e, inputs = result["entry"], result["map_inputs"]
    gd = _get_worker_game_data(str(CACHE_DIR))
    return asdict(simulate_map_suite(
        stats=BuildStats(**inputs["pack"]), boss_stats=BuildStats(**inputs["boss"]),
        rare_stats=BuildStats(**inputs["rare"]), main_gem=gd.find_gem(e["main_skill"]),
        clear_gem=gd.find_gem(inputs["clear"]) if inputs["clear"] else None,
        combo_rotation_mult=inputs["rotation"], playstyle="hardcore", runs=1000, seed=3700123,
    ))


def untriggered_hc(result):
    """Hold the selected pack clear fixed and remove added rare/boss trigger damage and costs."""
    original = result.get("pob_stats")
    inputs = result["map_inputs"]
    if not original or original["effective_dps"] == inputs["boss"]["effective_dps"]:
        return ""
    gd = _get_worker_game_data(str(CACHE_DIR))
    gem = gd.find_gem(result["entry"]["main_skill"])
    raw = BuildStats(**original)
    rare = rare_rotation_stats(raw, gem, inputs["rotation"])
    baseline = dict(result, map_inputs=dict(inputs, boss=original, rare=asdict(rare)))
    return round(1000 * common_hc(baseline)["deathless_rate"])


def validate(result):
    control, validation = holdout(result)
    hc = common_hc(result) if result["entry"]["playstyle"] != "hardcore" else validation
    return control, validation, hc, untriggered_hc(result)


def run(args):
    out, previous = args.output.resolve(), args.previous.resolve()
    trial_dir = out / "trials"
    trial_dir.mkdir(parents=True, exist_ok=True)
    gd = load_game_data(auto_extract=False)
    eligible = {f"{a.name}::{g.name}": c.id for c, a, g in enumerate_archetypes(gd)}
    with (previous / "comparison.csv").open(encoding="utf-8") as file:
        rows = list(csv.DictReader(file))
    # Keep search inputs independent of the run used as the report baseline.
    if args.baseline:
        with args.baseline.open(encoding="utf-8") as file:
            baseline = {(r["league"], r["rank"], r["pair"]): int(r["deathless_1000"])
                        for r in csv.DictReader(file)}
        for row in rows:
            row["validation_deathless"] = baseline[row["league"], row["rank"], row["pair"]] / 1000
    tasks = {}
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = {}
        for row in rows:
            key = row["pair"]
            label = f"{row['league']}-{row['rank']}"
            asc, skill = key.split("::")
            previous_result = read_json(previous / f"{label}.json")
            base = previous_result.get("trial", {"seed": 125})
            discoveries = discovery_blueprints(gd, asc, gd.find_gem(skill))
            if args.subset and label not in args.subset:
                continue
            variants = [base] + [dict(blueprint=b, enable_uniques=True, seed=125) for b in discoveries]
            # Test the same discovered trigger on a defensive gear roll.
            # Nothing in this sweep changes the number of training episodes.
            for b in discoveries:
                if b.get("required_ascendancy_notable"):
                    defense = dict(b, defense_profile="ci_es", locked_spirit_gems=[
                        "Ghost Dance", "Wind Dancer", "Convalescence"])
                    variants.append(dict(blueprint=defense, enable_uniques=True, seed=126))
                    hybrid = dict(defense, defense_profile="ci_evasion_es",
                                  offense_profile="elemental_hit", locked_supports=[])
                    variants.append(dict(blueprint=hybrid, enable_uniques=True, seed=126))
                    old = previous_result["entry"]
                    if base.get("blueprint"):
                        inherited = dict(b, **base["blueprint"])
                        inherited.update(locked_supports=[], locked_uniques=[u["name"] for u in old["equipped_uniques"]])
                        variants.append(dict(blueprint=inherited, enable_uniques=True, seed=base["seed"]))
            tasks[label] = []
            for i, variant in enumerate(variants):
                name = f"{label}-{i}"
                path = trial_dir / f"{name}.json"
                tasks[label].append(path)
                task = dict(
                    cache_dir=str(CACHE_DIR), ep_idx=1, arm_key=key, class_id=eligible[key],
                    ascendancy_name=asc, main_skill=skill, budget_name="endgame", mode="explore",
                    tree_iterations=12, playstyle="hardcore" if row["league"] == "HC" else "softcore",
                    audit_map_runs=100, economy=ECONOMY.to_dict(), **variant,
                )
                if args.resume and path.exists() and read_json(path)["trial"] == variant:
                    continue
                futures[pool.submit(_parallel_episode_entrypoint, task)] = path, variant
        for future in as_completed(futures):
            path, variant = futures[future]
            result = future.result()
            if not result["ok"]:
                raise RuntimeError(f"{path.stem} {result['error']}")
            result["trial"] = variant
            path.write_text(json.dumps(result, indent=2), encoding="utf-8")
            e = result["entry"]
            print(path.stem, e["verified"], e["map_survival_rate"], e["verification_violations"], flush=True)
        if args.subset:
            return
        ledger, summary, pending = [], [], []
        for row in rows:
            label = f"{row['league']}-{row['rank']}"
            trials = [read_json(p) for p in tasks[label]]
            if any(t["entry"]["archetype_key"] != row["pair"] for t in trials):
                raise ValueError(f"Different archetype found for {label}")
            best = max(trials, key=priority)
            for i, trial in enumerate(trials):
                e = trial["entry"]
                ledger.append(dict(build=label, variant=i, selected=best is trial,
                    strategy=trial["trial"].get("blueprint", {}).get("label", "previous search"),
                    verified=e["verified"], deathless_100=e["map_survival_rate"],
                    hc_stress=e["hc_stress_passed"], pob_dps=round(trial.get("pob_stats", trial["map_inputs"]["boss"])["effective_dps"]),
                    setup=trial.get("rotation_notes", ""),
                    skills=", ".join(g["gems"][0]["name"] for g in trial["audit_spec"]["skills"] if g.get("gems")),
                    violations=", ".join(e["verification_violations"])))
            pending.append((pool.submit(validate, best), row, best, label, trials.index(best)))
        write_rows(out / "trials.csv", ledger)
        for future, row, best, label, index in pending:
            control, validation, hc, without_trigger = future.result()
            best.update(holdout_seed=901337, holdout=control, validation_seed=3700123,
                        validation=validation, common_hc=hc)
            e = best["entry"]
            summary.append(dict(league=row["league"], rank=row["rank"], pair=row["pair"], variant=index,
                verified=e["verified"], previous=round(1000 * float(row["validation_deathless"])),
                selection_100=round(100 * e["map_survival_rate"]), control_100=round(100 * control["deathless_rate"]),
                deathless_1000=round(1000 * validation["deathless_rate"]),
                finished_1000=round(1000 * validation["completion_rate"]),
                hc_deathless_1000=round(1000 * hc["deathless_rate"]), hc_stress=e["hc_stress_passed"],
                **hc["first_failure_counts"], defense=e["defense_profile"], offense=e["offense_profile"],
                clear=e["clear_skill"] or e["main_skill"],
                hc_scenarios=hc["all_hc_scenarios_passed"], hc_without_trigger=without_trigger,
                ehp=round(e["total_ehp"]), pob_dps=round(best.get("pob_stats", best["map_inputs"]["boss"])["effective_dps"]),
                supports=", ".join(e["supports"]), setup=best.get("rotation_notes","")))
            (out / f"{label}.json").write_text(json.dumps(best, indent=2), encoding="utf-8")
            print(label, index, validation["deathless_rate"], hc["deathless_rate"], flush=True)
        write_rows(out / "comparison.csv", summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--output", type=Path, default=ROOT / "build/hc-final")
    parser.add_argument("--previous", type=Path, default=ROOT / "build/t15-selected")
    parser.add_argument("--baseline", type=Path, help="Prior validation CSV for the previous column")
    parser.add_argument("--subset", nargs="+")
    parser.add_argument("--resume", action="store_true")
    run(parser.parse_args())
