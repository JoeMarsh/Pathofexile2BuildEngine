"""Post-search passives audit. References select diagnostic targets, never trainer inputs."""
from argparse import ArgumentParser
from collections import Counter
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
from poe2_engine.tree_optimizer import ascendancy_point_bonuses
from poe2_engine.tree_recovery import try_capacity_path, exchange_path

from audit_discovery import load, reference, candidate
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.tree_recovery import repair_tree
from poe2_engine.verifier import verify_build_spec


def breakdown(gd, root, b):
    allocated = set(map(int, b["nodes"]))
    graph = gd.main_graph
    branches = {i: set(map(int, b["sets"].get(i, ()))) for i in (1, 2, 3)}
    shared = allocated - set.union(*branches.values())
    ordinary = lambda nodes: {n for n in nodes if n != root and not gd.nodes[n].get("ascendancyName")
                              and not gd.nodes[n].get("isFreeAllocate")}
    core = ordinary(shared)
    sets = {i: ordinary(nodes) for i, nodes in branches.items()}
    one = core | sets[1]
    summary = dict(level=int(b["level"]), core=len(core), sets={i: len(nodes) for i, nodes in sets.items()},
                   spent=len(core) + max(map(len, sets.values())),
                   keystones=sorted(gd.nodes[n]["name"] for n in one if gd.nodes[n]["isKeystone"]),
                   sockets=sum(gd.nodes[n]["isJewelSocket"] for n in one),
                   off_graph=sorted(gd.nodes[n]["name"] for n in ordinary(allocated) if n not in graph),
                   free_choices={i: [gd.nodes[n]["name"] for n in sorted(nodes) if gd.nodes[n].get("isFreeAllocate")]
                                 for i, nodes in {0: shared, **branches}.items()})
    extra, converted = ascendancy_point_bonuses(gd, allocated, b["variants"])
    summary.update(base_budget=int(b["level"]) - 1 + gd.constants["campaignQuestPassives"],
                   extra_points=extra, converted_points=converted, weapon_limit=gd.constants["maxWeaponSetPoints"] + converted)
    summary["unexplained_excess"] = max(0, summary["spent"] - summary["base_budget"] - extra)
    return summary, core, sets, {n for n in one if gd.nodes[n]["isNotable"]}


def assess(worker, gd, data, trial):
    entry = data["entry"]
    report = verify_build_spec(worker, gd, deepcopy(trial), gd.find_gem(entry["main_skill"]),
                               tier=BUDGET_TIERS[entry["budget_tier"]], inspect_roundtrip_xml=True)
    ok = bool(report.valid and report.xml_roundtrip_checked and report.xml_roundtrip_ok and
              not report.dropped_nodes and not report.dropped_slots and report.charge_payment)
    return dict(ok=ok, errors=report.hard_violations, warnings=report.warnings, dropped=report.dropped_nodes,
                paid=report.charge_payment, dps=round(report.witnessed_effective_dps) if ok else None,
                ehp=round(report.total_ehp) if ok else None)


def run(worker, gd, data, refs, output):
    spec = data["audit_spec"]
    root = gd.find_class(spec["classId"]).start_node_id
    ours, core, branches, notables = breakdown(gd, root, candidate(data))
    counts = Counter()
    choices = {i: Counter() for i in (1, 2, 3)}
    ours.update(notables=len(notables), refs={}, probes=[])
    for name, b in refs.items():
        ref, common, sets, targets = breakdown(gd, root, b)
        ref.update(notables=len(targets), shared_notables=sorted(gd.nodes[n]["name"] for n in targets & notables),
                   common_nodes=len(common & core), primary_nodes=len((common | sets[1]) & (core | branches[1])))
        counts.update(targets - notables)
        for i in choices:
            choices[i].update(int(n) for n in b["sets"].get(i, ()) if gd.nodes[int(n)].get("isFreeAllocate"))
        ours["refs"][name] = ref
    def probe(label, trial, **info):
        row = dict(change=label, **info)
        row.update(assess(worker, gd, data, trial))
        ours["probes"].append(row)
        print(label, row["dps"], row["ehp"], row["errors"], row["warnings"], flush=True)
        output.write_text(json.dumps(ours, indent=2), encoding="utf-8")
    probe("baseline", spec)
    split = deepcopy(spec)
    free = {n for n in split["nodes"] if gd.nodes[n].get("isFreeAllocate")}
    new = {i: c.most_common(1)[0][0] for i, c in choices.items() if c}
    if free and len(set(new.values())) == len(new):
        split["nodes"] = [n for n in split["nodes"] if n not in free] + list(new.values())
        split["weaponSets"].update({str(n): i for i, n in new.items()})
        probe("individual_free_masteries", split, proposed=new)
    for target, freq in counts.most_common():
        if freq < 4:
            continue
        label = gd.nodes[target]["name"]
        proposal = exchange_path(gd, spec, target)
        if not proposal:
            ours["probes"].append(dict(change=label, blocked="path"))
            continue
        trial, add, remove = proposal
        repaired = repair_tree(worker, gd, trial)
        if not repaired.spec:
            ours["probes"].append(dict(change=label, blocked=repaired.error))
            continue
        probe(label, repaired.spec, frequency=freq, added=add, removed=remove, repair=repaired.changes)
    tier = BUDGET_TIERS[data["entry"]["budget_tier"]]
    gem = gd.find_gem(data["entry"]["main_skill"])
    base = verify_build_spec(worker, gd, spec, gem, tier=tier, inspect_roundtrip_xml=True)
    log = []
    try_capacity_path(worker, gd, spec, gem, tier, base, log)
    print("blind capacity check", log, flush=True)
    ours["capacity"] = log
    output.write_text(json.dumps(ours, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("build/anchor/gap-tree.json"))
    parser.add_argument("references", type=Path)
    parser.add_argument("trials", type=Path, nargs="+")
    args = parser.parse_args()
    paths = [p.resolve() for p in args.trials]
    refs = {p.stem: reference(load(p), load(paths[0])["entry"]["main_skill"]) for p in sorted(args.references.glob("*.json"))}
    out = args.output.resolve()
    out.parent.mkdir(exist_ok=True, parents=True)
    rows = {}
    gd = load_game_data(auto_extract=False)
    with closing(PoBWorker()) as worker:
        for path in paths:
            interim = out.with_name(f"{out.stem}-{path.stem}.json")
            run(worker, gd, load(path), refs, interim)
            rows[path.stem] = load(interim)
    out.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
