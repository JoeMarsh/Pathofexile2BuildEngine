"""Combine predeclared search windows with explicitly rerun seeds, preserving failures."""
import argparse
import json
from pathlib import Path

from audit_discovery import load
from poe2_engine.affix_witness import audit_generated_weapons
from poe2_engine.config import CACHE_DIR


def combine(windows, replacements, out):
    plan = {"layouts":{}, "selected":[], "tasks":{}, "windows":{}}
    sources = {}
    for window in windows:
        old = load(window/"plans.json")
        for seed in old["selected"]:
            if seed in sources:
                raise ValueError(f"Duplicate trial {seed}")
            sources[seed] = window
            plan["selected"].append(seed)
            plan["tasks"][str(seed)] = old["tasks"][str(seed)]
        for layout, seeds in old["layouts"].items():
            plan["layouts"].setdefault(layout, []).extend(seeds)
    replaced = set()
    for window in replacements:
        old = load(window/"plans.json")
        for seed in old["selected"]:
            if seed in replaced or old["tasks"][str(seed)] != plan["tasks"][str(seed)]:
                raise ValueError(f"Conflicting replacement for {seed}")
            replaced.add(seed)
            sources[seed] = window
    bases = {b["name"]:b for b in load(CACHE_DIR/"bases.json")["bases"]}
    trials = {}
    checks = {}
    for seed, window in sources.items():
        data = load(window/f"{seed}.json")
        plan["windows"][seed] = window.name
        trials[seed] = data
        if data.get("audit_spec"):
            checks[seed] = audit_generated_weapons(data["audit_spec"], bases)
    out.mkdir(parents=True, exist_ok=False)
    for key, body in {**trials, "plans":plan, "affixes":checks}.items():
        (out/f"{key}.json").write_text(json.dumps(body,indent=2)+"\n", encoding="utf8")
    missing = [(seed,item["slot"]) for seed,rows in checks.items() for item in rows if not item["witness"]]
    print("Windows", plan["windows"], "unresolved weapon rolls", missing)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("out", type=Path)
    p.add_argument("--windows", type=Path, nargs="+", required=True)
    p.add_argument("--reruns", type=Path, nargs="+", default=[])
    args = p.parse_args()
    combine(args.windows, args.reruns, args.out)
