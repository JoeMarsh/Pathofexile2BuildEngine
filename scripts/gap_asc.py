"""Post-search ascendancy controls. Never feed ladder choices to the trainer."""
from argparse import ArgumentParser
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

from audit_discovery import candidate, load, reference
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.dependency_search import optional_reservations
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.tree_optimizer import _asc_point_cost
from poe2_engine.verifier import verify_build_spec


def experiments(worker, gd, data, refs):
    source = data["audit_spec"]
    entry = data["entry"]
    asc = entry["ascendancy_name"]
    graph = gd.ascendancy_graphs[asc]
    main = gd.find_gem(entry["main_skill"])
    tier = BUDGET_TIERS[entry["budget_tier"]]
    used = set(map(int, source["nodes"])) & set(graph)
    start = next(n for n in graph if gd.nodes[n].get("name") == asc)
    def options(build, keep_other_sets=False):
        off = set().union(*(s for k, s in build["sets"].items() if k != 1))
        ids = set(map(int, build["nodes"] if keep_other_sets else build["nodes"] - off)) & set(graph) - {start}
        assert _asc_point_cost(gd, ids) == _asc_point_cost(gd, used)
        trial = deepcopy(source)
        trial["nodes"] = [n for n in source["nodes"] if int(n) not in used] + sorted(ids)
        attrs = trial["attributeChoices"]
        for n in used:
            attrs.pop(str(n), None)
        attrs.update({k:v for k,v in build["variants"].items() if int(k) in ids})
        if keep_other_sets:
            trial["weaponSets"].update({n:i for i, ss in build["sets"].items() for n in ss if int(n) in ids})
        return trial

    def assess(trial, label, refs=(), removed=""):
        trial = deepcopy(trial)
        trial["config"] = {k:v for k,v in source["config"].items()
                           if k in ("enemyLevel","enemyIsBoss","enemyDistance","enemyPhysicalReduction")}
        r = verify_build_spec(worker, gd, trial, main, tier=tier, inspect_roundtrip_xml=True)
        asc_nodes = [int(n) for n in trial["nodes"] if int(n) in graph]
        variants = {str(n):o["name"] for n in asc_nodes for o in gd.nodes[n].get("variantOptions", [])
                    if o["effectId"] == trial["attributeChoices"].get(str(n))}
        valid = bool(r.valid and r.xml_roundtrip_checked and r.xml_roundtrip_ok and not r.dropped_slots
                     and not r.dropped_nodes and r.charge_payment)
        return dict(label=label, references=refs, removed=removed, verified=valid,
                    ascendancy={str(n):gd.nodes[n]["name"] for n in asc_nodes}, variants=variants,
                    sets={k:v for k,v in trial.get("weaponSets",{}).items() if int(k) in asc_nodes},
                    reasons=r.hard_violations, warnings=r.warnings, dropped_nodes=r.dropped_nodes,
                    dps=r.witnessed_effective_dps if valid else None, ehp=r.total_ehp if valid else None,
                    payment=r.charge_payment)

    yield assess(source, "baseline")
    controls = {}
    for file in sorted(refs.glob("*.json")):
        target = reference(load(file), main.name)
        assert target["asc"] == asc
        for other in (False,True):
            trial = options(target, other)
            key = json.dumps(trial, sort_keys=True)
            controls.setdefault(key, (trial, "all mastery sets" if other else "primary ascendancy", []))[2].append(file.stem)
    for trial, label, names in controls.values():
        if label != "primary ascendancy":
            continue
        row = assess(trial, label, names)
        yield row
        if any(r.startswith("negative_spirit_unreserved:") for r in row["reasons"]):
            for idx, name in optional_reservations(gd, trial, set(entry["spirit_gems"])):
                repaired = deepcopy(trial)
                del repaired["skills"][idx]
                yield assess(repaired, "primary with reservation repair", names, name)
    for trial, label, names in controls.values():
        if label == "all mastery sets":
            yield assess(trial, label, names)
    # Isolate only the equal-cost defensive branch, then each variant on it.
    target = next(iter(controls.values()))[0]
    old = {n for n in used if gd.nodes[n].get("isMultipleChoiceVariant") and n not in target["nodes"]}
    new = {n for n in target["nodes"] if n in graph and n not in used and gd.nodes[n].get("isMultipleChoiceVariant")}
    if len(new) == len(old) == 1:
        before, after = old.pop(), new.pop()
        drop = {before, *[n for n in graph.neighbors(before) if n in used and n not in target["nodes"]]}
        add = {after, *[n for n in graph.neighbors(after) if n not in used and n in target["nodes"]]}
        assert _asc_point_cost(gd, drop) == _asc_point_cost(gd, add)
        for opt in gd.nodes[after]["variantOptions"]:
            edit = deepcopy(source)
            edit["nodes"] = [n for n in edit["nodes"] if n not in drop] + sorted(add)
            edit["attributeChoices"].pop(str(before))
            edit["attributeChoices"][str(after)] = opt["effectId"]
            yield assess(edit, "branch " + opt["name"])
    for n in sorted(used):
        for opt in gd.nodes[n].get("variantOptions", []):
            if source["attributeChoices"].get(str(n)) == opt["effectId"]:
                continue
            edit = deepcopy(source)
            edit["attributeChoices"][str(n)] = opt["effectId"]
            yield assess(edit, "variant " + opt["name"])


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("references", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("trials", nargs="+", type=Path)
    args = parser.parse_args()
    out = args.output.resolve()
    refs = args.references.resolve()
    trials = [p.resolve() for p in args.trials]
    gd = load_game_data(auto_extract=False)
    rows = []
    with closing(PoBWorker()) as worker:
        for path in trials:
            for row in experiments(worker, gd, load(path), refs):
                print(path.stem, row["label"], row["references"], row["removed"], row["dps"], row["ehp"], row["reasons"], flush=True)
                rows.append(dict(seed=path.stem, **row))
                out.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
