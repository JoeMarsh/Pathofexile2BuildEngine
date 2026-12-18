"""After a blind run, challenge the candidate with one character's choices."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
from audit_discovery import candidate, load, reference
from gap_tree import assess, breakdown
from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import cap_charms_to_belt
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.tree_recovery import exchange_path, repair_tree


def compare(w, gd, data, ref):
    e = data["entry"]
    name = e["main_skill"]
    ours = data["audit_spec"]
    tree = gd.find_class(ours["classId"]).start_node_id
    _, core, branches, _ = breakdown(gd, tree, candidate(data))
    _, common, sets, _ = breakdown(gd, tree, ref)
    primary = common | sets[1]
    active = core | branches[1]

    def measure(label, spec, **extra):
        trial = deepcopy(spec)
        trial["config"] = {k:v for k,v in ours["config"].items() if k in (
            "enemyIsBoss", "enemyLevel", "enemyDistance", "enemyPhysicalReduction")}
        return dict(change=label, **extra, **assess(w, gd, data, trial))

    yield measure("baseline", ours, primary=len(active), reference=len(primary), shared=len(active & primary))
    for n in e["ascendancy_nodes"]:
        picked = ref["variants"].get(str(n))
        if picked and picked != ours["attributeChoices"].get(str(n)):
            trial = deepcopy(ours)
            trial["attributeChoices"][str(n)] = picked
            yield measure(gd.nodes[n]["name"], trial, effect=picked)
    links = max((g for g, sets in ref["groups"] if g[0] == name and 1 in sets), key=len)[1:]
    linked = deepcopy(ours)
    linked["skills"][linked["mainSocketGroup"]-1]["gems"][1:] = [
        dict(name=n, id=gd.find_gem(n).id, level=1, quality=0) for n in links]
    yield measure("links", linked, links=links)
    for label, base in [("equipment", ours), ("equipment + links", linked)]:
        trial = deepcopy(base)
        changed = []
        for item in trial["items"]:
            slot = item["slot"]
            raw = ref["gear"].get(slot, "")
            if raw.startswith("Rarity: UNIQUE") and (" Swap" not in slot and " Set " not in slot):
                item["raw"] = raw
                changed.append(slot)
        trial["items"] = cap_charms_to_belt(trial["items"])
        yield measure(label, trial, slots=changed)
    for target in sorted(primary - active):
        node = gd.nodes[target]
        if not (node.get("isNotable") or node.get("isKeystone") or node.get("isJewelSocket")):
            continue
        proposal = exchange_path(gd, ours, target)
        label = node["name"]
        if not proposal:
            yield dict(change=label, node=target, blocked="no shared path within budget")
            continue
        trial, add, remove = proposal
        repaired = repair_tree(w, gd, trial)
        if not repaired.spec:
            yield dict(change=label, node=target, blocked=repaired.error)
            continue
        yield measure(label, repaired.spec, node=target, added=add, removed=remove)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("trial", "reference", "output"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--loadout-only", action="store_true", help="Stop before passive path exchanges")
    args = parser.parse_args()
    out = args.output.resolve()
    data = load(args.trial)
    target = reference(load(args.reference), data["entry"]["main_skill"])
    assert target["asc"] == data["entry"]["ascendancy_name"]
    gd = load_game_data(auto_extract=False)
    results = []
    with closing(PoBWorker()) as w:
        for row in compare(w, gd, data, target):
            print(row["change"], row.get("dps"), row.get("ehp"), row.get("blocked") or row.get("errors"), flush=True)
            results.append(row)
            out.write_text(json.dumps(results, indent=2)+"\n", encoding="utf-8")
            if args.loadout_only and row["change"] == "equipment + links":
                break
