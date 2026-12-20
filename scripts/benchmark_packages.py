"""Run a single isolated paired discovery trial. Summarise with compare_package_runs.py.

Use one process per policy/seed, with PYTHONHASHSEED=0 and a pinned local Preview.
The same fixed skill cohort applies to every policy. No input builds or target gear.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from unittest.mock import patch

POLICIES = ("current", "evolution", "coverage", "packages", "hybrid")
COHORT = ("Shield Wall", "Comet", "Skeletal Sniper", "Cast on Critical", "Gas Arrow", "Sunder")
FILES = ("bases", "gems", "tree", "uniques", "beasts_spectres", "constants",
         "economy_Standard", "discovered_combos", "discovered_mechanisms_v2")


@contextmanager
def measure_calls(dest):
    """Measure inclusive durations, including nested map bosses. Single worker only."""
    from poe2_engine import pob_runtime, sim

    elapsed, cpu, calls = Counter(), Counter(), Counter()

    def timed(func):
        @wraps(func)
        def measure(*args, **kwargs):
            name = func.__name__
            if name == "_call_json":
                name = args[1] if len(args) > 1 else kwargs["fn_name"]
            start, proc = time.perf_counter(), time.process_time()
            try:
                return func(*args, **kwargs)
            finally:
                elapsed[name] += time.perf_counter() - start
                cpu[name] += time.process_time() - proc
                calls[name] += 1

        return measure

    with ExitStack() as stack:
        worker = pob_runtime.PoBWorker
        stack.enter_context(patch.object(worker, "_call_json", timed(worker._call_json)))
        for name in ("simulate_build_suite", "simulate_map_suite", "simulate_boss_encounter"):
            stack.enter_context(patch.object(sim, name, timed(getattr(sim, name))))
        # Bind suite aliases in the trainer only after installing the wrappers.
        yield
    rows = {key: dict(calls=calls[key], wall_s=wall, cpu_s=cpu[key])
            for key, wall in elapsed.most_common()}
    (dest / "timings.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")


def run(args):
    from poe2_engine import trainer
    from poe2_engine.config import POB_ROOT
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.economy import load_economy_snapshot
    from poe2_engine.pob_runtime import apply_process_priority

    apply_process_priority()
    dest = args.root.resolve() / f"{args.policy}-{args.seed}"
    cache = dest / "cache"
    cache.mkdir(parents=True, exist_ok=False)
    files = {}
    for key in FILES:
        path = args.inputs / (key + ".json")
        if path.exists():
            shutil.copyfile(path, cache / path.name)
            files[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    cohort = args.skills.split(",") if args.skills else []
    engine = Path(trainer.__file__).parent
    digest = hashlib.sha256()
    for path in sorted([*engine.glob("*.py"), *engine.glob("*.json"), *engine.rglob("*.lua")]):
        digest.update(path.relative_to(engine).as_posix().encode())
        digest.update(path.read_bytes())
    meta = dict(policy=args.policy, seed=args.seed, cohort=cohort, files=files, ascendancy=args.ascendancy,
                engine_digest=digest.hexdigest(),
                hash_seed=os.getenv("PYTHONHASHSEED"), episodes=args.episodes,
                iterations=args.iterations, seconds=args.seconds, workers=args.workers,
                preview=subprocess.check_output(["git", "-C", str(POB_ROOT), "rev-parse", "HEAD"], text=True).strip(),
                source=hashlib.sha256(Path(trainer.__file__).read_bytes()).hexdigest())
    (dest / "manifest.json").write_text(json.dumps(meta, indent=2))
    gd = load_game_data(cache, auto_extract=False)
    economy = load_economy_snapshot(cache_dir=cache, allow_network=False)
    enumerate_all = trainer.enumerate_archetypes
    if cohort:
        def restricted(*a, **kw):
            arms = [row for row in enumerate_all(*a, **kw) if row[2].name in cohort]
            if set(cohort) != {row[2].name for row in arms}:
                raise ValueError("Missing requested skill")
            return arms
        trainer.enumerate_archetypes = restricted
    start = time.monotonic()

    class Deadline:
        def is_set(self):
            return bool(args.seconds and time.monotonic() - start >= args.seconds)

    def save(n, total, entry, cell, improved, archive):
        row = asdict(entry)
        row.update(elapsed=time.monotonic() - start, process_cpu=time.process_time(), episode=n)
        with (dest / "trials.jsonl").open("a", encoding="utf8") as out:
            print(json.dumps(row), file=out)
        print(n, entry.archetype_key, entry.combo_partner, entry.fitness, entry.verified, flush=True)

    try:
        result = trainer.train_on_simulator(
            gd, economy, episodes=args.episodes, workers=args.workers, top_n=0,
            tree_iterations=args.iterations, all_skills=True, budget_name="endgame", playstyle="softcore",
            cache_dir=cache, experience_path=dest / "experience.jsonl", out_dir=dest / "output",
            episode_cb=save, cancel_event=Deadline(), search_policy=args.policy, rng_seed=args.seed,
            ascendancy_filter=args.ascendancy,
            use_discovered_combos=args.policy != "evolution")
        (dest / "completed.json").write_text(json.dumps(asdict(result), default=str))
    finally:
        trainer.enumerate_archetypes = enumerate_all


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--inputs", type=Path, default=Path("data/cache"))
    p.add_argument("--policy", choices=POLICIES, required=True)
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--skills", default=",".join(COHORT), help="Comma-separated, empty for the entire patch")
    p.add_argument("--ascendancy", help="Optional host constraint for a separate fixed-host diagnostic")
    p.add_argument("--iterations", type=int, default=12)
    p.add_argument("--episodes", type=int, default=12)
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--seconds", type=int, default=0)
    p.add_argument("--timings", action="store_true", help="Record inclusive PoB and simulation times")
    args = p.parse_args()
    if min(args.workers, args.iterations, args.episodes) <= 0 or args.seconds < 0:
        p.error("Workers, iterations and episodes must be positive and seconds nonnegative")
    if args.timings:
        if args.workers != 1 or args.seconds:
            p.error("--timings requires a single worker and an episode budget")
        with measure_calls(args.root.resolve() / f"{args.policy}-{args.seed}"):
            run(args)
    else:
        run(args)


if __name__ == "__main__":
    main()
