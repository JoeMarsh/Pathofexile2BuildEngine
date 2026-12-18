"""Search defensive alternatives to the Conquerors audit's original zero-finish builds."""
import argparse
import csv
import json
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
from pathlib import Path

from audit_conquerors import CACHE_DIR, ECONOMY, ROOT, enumerate_archetypes, load_game_data, read_json
from poe2_engine.pob_runtime import BuildStats
from poe2_engine.sim import simulate_map_suite
from poe2_engine.trainer import _parallel_episode_entrypoint


def alternatives(row):
    asc, skill = row["pair"].split("::")
    offense = "hit_crit" if skill == "Ethereal Knives" else row["probe_offense"]
    profiles = ["ci_es", "es_hybrid", "ci_evasion_es"]
    if asc == "Blood Mage":
        profiles = ["es_hybrid", "evasion_es", "life_armour"]
    if skill == "Ravenous Swarm":
        profiles = ["es_hybrid", "evasion_es", "ci_es"]
    for i, defense in enumerate(profiles):
        yield dict(blueprint=dict(offense_profile=offense, defense_profile=defense),
                   enable_uniques=i != 0, seed=125 if i < 2 else 126)
    if skill in {"Shrapnel Trap", "Freezing Trap"}:
        # Try the ladder's physical setup alongside elemental weapons with defensive Spirit.
        for i, defense in enumerate(("evasion_es", "es_hybrid", "ci_evasion_es", "life_armour")):
            physical = skill == "Shrapnel Trap" and i in (0, 3)
            spirit = (["Time of Need", "Wind Dancer"] if defense == "life_armour"
                      else ["Ghost Dance", "Wind Dancer", "Convalescence"])
            yield dict(blueprint=dict(
                offense_profile="hit_crit" if physical else offense, defense_profile=defense,
                locked_spirit_gems=spirit, locked_supports=["Heft", "Brutality II"] if physical else [],
            ), enable_uniques=True, seed=125 + i)
    if skill in {"Shrapnel Trap", "Freezing Trap", "Ravenous Swarm"}:
        # Cross-check the defensive unique found by the hardcore Swarm search.
        for defense in ("ci_es", "ci_evasion_es"):
            yield dict(blueprint=dict(
                offense_profile=offense, defense_profile=defense, locked_uniques=["Hyrri's Ire"],
                locked_spirit_gems=["Ghost Dance", "Wind Dancer", "Convalescence"],
            ), enable_uniques=True, seed=126)


def sweep(out, workers):
    out.mkdir(parents=True, exist_ok=True)
    gd = load_game_data(auto_extract=False)
    eligible = {f"{a.name}::{g.name}": c.id for c, a, g in enumerate_archetypes(gd)}
    with (ROOT / "docs/research/engine-comparison.csv").open(encoding="utf-8") as file:
        rows = [r for r in csv.DictReader(file) if not float(r["probe_map_survival"])]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = {}
        for row in rows:
            asc, skill = row["pair"].split("::")
            for i, variant in enumerate(alternatives(row)):
                label = f"{row['league']}-{row['rank']}-{i + 1}"
                task = dict(
                    cache_dir=str(CACHE_DIR), ep_idx=1, arm_key=row["pair"], class_id=eligible[row["pair"]],
                    ascendancy_name=asc, main_skill=skill, budget_name="endgame", mode="explore",
                    tree_iterations=12, playstyle="hardcore" if row["league"] == "HC" else "softcore",
                    audit_map_runs=100, economy=ECONOMY.to_dict(), **variant,
                )
                futures[pool.submit(_parallel_episode_entrypoint, task)] = label, variant
        for future in as_completed(futures):
            label, variant = futures[future]
            result = future.result()
            if not result["ok"]:
                raise RuntimeError(f"{label} {result['error']}")
            result["trial"] = variant
            (out / f"{label}.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
            e = result["entry"]
            print(label, e["verified"], e["map_survival_rate"], e["hc_stress_passed"], flush=True)


def priority(result):
    entry = result["entry"]
    report = result["sim"]["t15_map"]
    return (
        entry["verified"],
        entry["playstyle"] != "hardcore" or entry["hc_stress_passed"],
        report["deathless_rate"], report["completion_rate"],
        entry["pinnacle_deathless_rate"],
    )


def holdout(result):
    """Replay the selected candidate without rerunning the search or changing gear."""
    from poe2_engine.trainer import _get_worker_game_data

    gd = _get_worker_game_data(str(CACHE_DIR))
    e, inputs = result["entry"], result["map_inputs"]
    if not e["verified"] or not inputs["rare"]:
        raise ValueError(f"Unverified build {e['archetype_key']}")
    params = dict(
        stats=BuildStats(**inputs["pack"]), boss_stats=BuildStats(**inputs["boss"]),
        rare_stats=BuildStats(**inputs["rare"]), main_gem=gd.find_gem(e["main_skill"]),
        clear_gem=gd.find_gem(inputs["clear"]) if inputs["clear"] else None,
        combo_rotation_mult=inputs["rotation"], playstyle=e["playstyle"], runs=100,
    )
    train = simulate_map_suite(**params, seed=50118)
    aliases = {"map": "map_name", "avg_clear_s": "avg_clear_seconds"}
    if any(getattr(train, aliases.get(k, k)) != v for k, v in result["sim"]["t15_map"].items()):
        raise ValueError(f"Saved simulation inputs drifted for {e['archetype_key']}")
    control = simulate_map_suite(**params, seed=901337)
    params["runs"] = 1000
    stress = simulate_map_suite(**params, seed=3700123)
    return asdict(control), asdict(stress)


def write_rows(path, rows):
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def select(primary, alternatives_dir, selected, workers):
    selected.mkdir(parents=True, exist_ok=True)
    with (primary / "comparison.csv").open(encoding="utf-8") as file:
        checks = list(csv.DictReader(file))
    with (ROOT / "docs/research/engine-comparison.csv").open(encoding="utf-8") as file:
        baseline = {r["league"] + "-" + r["rank"]: r for r in csv.DictReader(file)}
    trials = []
    with ProcessPoolExecutor(max_workers=workers) as pool:
        pending = []
        for row in checks:
            label = row["league"] + "-" + row["rank"]
            original = baseline[label]
            if original["pair"] != row["pair"]:
                raise ValueError(f"Ranking mismatch for {label}")
            options = [read_json(primary / f"{label}.json")]
            if not float(original["probe_map_survival"]):
                for i, variant in enumerate(alternatives(original), 1):
                    candidate = read_json(alternatives_dir / f"{label}-{i}.json")
                    if candidate["trial"] != variant or candidate["entry"]["archetype_key"] != row["pair"]:
                        raise ValueError(f"Trial mismatch for {label}-{i}")
                    options.append(candidate)
            winner = max(range(len(options)), key=lambda i: priority(options[i]))
            for i, result in enumerate(options):
                e = result["entry"]
                trials.append(dict(
                    build=label, variant=i, selected=i == winner, verified=e["verified"],
                    offense=e["offense_profile"], defense=e["defense_profile"],
                    dps=round(e["effective_dps"]), ehp=round(e["total_ehp"]),
                    deathless=e["map_survival_rate"], completion=result["sim"]["t15_map"]["completion_rate"],
                    hc_stress=e["hc_stress_passed"], supports=", ".join(e["supports"]),
                ))
            chosen = options[winner]
            row.update(original_deathless=original["probe_map_survival"],
                       default_deathless=row["probe_map_survival"], variant=winner)
            pending.append((pool.submit(holdout, chosen), row, chosen, label))
        for future, row, chosen, label in pending:
            test, stress = future.result()
            chosen["holdout_seed"] = 901337
            chosen["holdout"] = test
            chosen["validation_seed"] = 3700123
            chosen["validation"] = stress
            e = chosen["entry"]
            row.update(
                probe_dps=round(e["effective_dps"]), verified=e["verified"],
                issues=", ".join(e["verification_violations"]),
                probe_map_survival=e["map_survival_rate"], probe_hc_stress=e["hc_stress_passed"],
                probe_boss_deathless=e["pinnacle_deathless_rate"], probe_supports=", ".join(e["supports"]),
                probe_partner=e["combo_partner"], pruned=e["pruned_partner"], probe_clear=e["clear_skill"],
                probe_offense=e["offense_profile"], probe_defense=e["defense_profile"],
                screen_deathless=chosen["screen"]["t15_map"]["deathless_rate"],
                probe_completion=chosen["sim"]["t15_map"]["completion_rate"],
                **chosen["sim"]["t15_map"]["first_failure_counts"],
                holdout_deathless=test["deathless_rate"], holdout_completion=test["completion_rate"],
                holdout_hc_scenarios=test["all_hc_scenarios_passed"],
                **{"holdout_" + k: v for k, v in test["first_failure_counts"].items()},
                validation_runs=stress["runs"], validation_deathless=stress["deathless_rate"],
                validation_completion=stress["completion_rate"],
                validation_hc_scenarios=stress["all_hc_scenarios_passed"],
                **{"validation_" + k: v for k, v in stress["first_failure_counts"].items()},
            )
            (selected / f"{label}.json").write_text(json.dumps(chosen, indent=2), encoding="utf-8")
            print(label, row["variant"], e["map_survival_rate"], test["deathless_rate"], flush=True)
    write_rows(selected / "comparison.csv", checks)
    write_rows(selected / "trials.csv", trials)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--output", type=Path, default=ROOT / "build/t15-alternatives")
    parser.add_argument("--select", type=Path, help="Write selected trials and independent replay here")
    parser.add_argument("--primary", type=Path, default=ROOT / "build/t15-final")
    args = parser.parse_args()
    if args.select:
        select(args.primary.resolve(), args.output.resolve(), args.select.resolve(), args.workers)
    else:
        sweep(args.output.resolve(), args.workers)
