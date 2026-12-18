"""Mutate a generated spec, then attempt repair without access to the original."""
from argparse import ArgumentParser
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import random

import networkx as nx

from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.verifier import verify_build_spec


def cases(gd, spec):
    main = gd.main_graph
    root = gd.find_class(spec["classId"]).start_node_id
    allocated = {n for n in spec["nodes"] if n in main and str(n) not in spec["weaponSets"]}
    target = next(n for n in allocated if gd.nodes[n]["name"] == "Giant's Blood")
    bridges = sorted(n for n in nx.articulation_points(main.subgraph(allocated | {root}))
                     if n in allocated and not gd.nodes[n]["isKeystone"])
    removed = set(random.Random(7342).sample(bridges, 20))
    for label, cuts, deficit in [
        ("original", set(), False), ("keystone", {target}, False),
        ("twenty_bridges", removed, False), ("attribute_deficit", set(), True),
        ("combined", removed | {target}, True), ("keystone_forbidden", {target}, False)
    ]:
        trial = deepcopy(spec)
        trial["nodes"] = [n for n in spec["nodes"] if n not in cuts]
        for n in cuts:
            trial["attributeChoices"].pop(str(n), None)
        if deficit:
            keys = sorted(k for k, v in trial["attributeChoices"].items()
                          if int(k) in allocated and gd.nodes[int(k)]["isAttribute"] and v == 3)
            for k in keys[:8]:
                trial["attributeChoices"][k] = 1
        yield label, trial, [target] if label == "keystone_forbidden" else []


def verify(worker, gd, spec, tier):
    gem = gd.find_gem(spec["skills"][spec["mainSocketGroup"] - 1]["gems"][0]["name"])
    report = verify_build_spec(worker, gd, deepcopy(spec), gem, tier=tier, inspect_roundtrip_xml=True)
    return dict(valid=report.valid, reasons=report.hard_violations, dropped=report.dropped_nodes,
                xml=report.xml_roundtrip_checked and report.xml_roundtrip_ok,
                paid=bool(report.charge_payment), dps=report.witnessed_effective_dps if report.valid else None)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--baseline", action="store_true")
    args = parser.parse_args()
    dest = args.output.resolve()
    data = json.loads(args.trial.read_bytes())
    tier = BUDGET_TIERS[data["entry"]["budget_tier"]]
    gd = load_game_data(auto_extract=False)
    output = {"seed": args.trial.stem, "cases": {}}
    with closing(PoBWorker()) as worker:
        for name, trial, blocked in cases(gd, data["audit_spec"]):
            case = output["cases"][name] = {}
            case["before"] = verify(worker, gd, trial, tier)
            if not args.baseline:
                from poe2_engine.tree_recovery import repair_tree, tree_issues
                case["issues"] = tree_issues(gd, trial)
                result = repair_tree(worker, gd, trial, blocked=blocked)
                case.update(error=result.error, changes=result.changes)
                if result.spec:
                    case["after"] = verify(worker, gd, result.spec, tier)
            print(name, case, flush=True)
            dest.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
