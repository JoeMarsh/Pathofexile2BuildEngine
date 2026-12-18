"""Remove one allocated leaf and its override from a public export, then recover that goal only.

This checks native allocation and point accounting separately from engine rotation verification.
"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from audit_discovery import load, reference
from gap_tree import breakdown
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import decode_pob_code
from poe2_engine.variant_goal import goal_paths, resolve_effect


def inspect(worker, root, node):
    response = worker.inspect_xml(ET.tostring(root, encoding="unicode"))
    if not response.get("ok"):
        return {"error": response.get("error", "inspect_failed")}
    info = response["inspection"]
    stats = response["stats"]
    return dict(effect=(info.get("allocatedVariants") or {}).get(str(node)),
                overflow=stats.get("lifeLeechOverflow"), dropped_nodes=info["droppedNodes"],
                dropped_slots=info["droppedSlots"], disabled=info["disabledItemSlots"])


def check(worker, gd, raw, skill, target, budget):
    original = reference(raw, skill)
    asc = original["asc"]
    matches = resolve_effect(gd, asc, target)
    if len(matches) != 1:
        return dict(blocked="unknown_or_ambiguous")
    n, opt = matches[0]
    root = ET.fromstring(decode_pob_code(raw["code"]))
    tree = root.find("Tree")
    active = tree.findall("Spec")[int(tree.get("activeSpec", "1")) - 1]
    if len(tree.findall("Spec")) != 1:
        return dict(blocked="single_tree_required")
    key = str(n)
    if key not in original["nodes"] or original["variants"].get(key) != opt["effectId"]:
        return dict(blocked="source_lacks_effect")
    if any(key in group for group in original["sets"].values()):
        return dict(blocked="weapon_set_specific_choice")
    class_root = gd.find_class(int(active.get("classId"))).start_node_id
    count, *_ = breakdown(gd, class_root, original)
    record = dict(source=raw["url"], asc=asc, before=inspect(worker, root, n),
                  spent=count["spent"], budget=count["base_budget"] + count["extra_points"])
    # Remove the complete target and any stale link carrying the original tree.
    active.set("nodes", ",".join(k for k in active.get("nodes").split(",") if k != key))
    for url in active.findall("URL"):
        active.remove(url)
    overrides = active.find("Overrides")
    for child in overrides.findall("VariantOverride"):
        if child.get("nodeId") == key:
            overrides.remove(child)
    record["removed"] = inspect(worker, root, n)
    if "error" in record["removed"] or record["removed"]["effect"] is not None:
        return dict(record, blocked="could_not_remove")
    spec = dict(nodes=list(map(int, active.get("nodes").split(","))),
                attributeChoices={x.get("nodeId"): int(x.get("effectId"))
                                  for x in overrides.findall("VariantOverride")},
                weaponSets={k: i for i, group in original["sets"].items() for k in group},
                skills=[dict(gems=[dict(name=names[0])]) for names, _ in original["groups"]])
    trace = record["goal"] = {}
    path = next(goal_paths(gd, asc, spec, target, budget, trace), None)
    if not path:
        return dict(record, blocked="no_goal_path")
    trial, change = path
    if change["refund"] or set(map(str, trial["nodes"])) != original["nodes"]:
        return dict(record, blocked="other_nodes_changed")
    active.set("nodes", ",".join(map(str, trial["nodes"])))
    ET.SubElement(overrides, "VariantOverride", nodeId=key, effectId=str(trial["attributeChoices"][key]))
    restored = record["restored"] = inspect(worker, root, n)
    record["recovered"] = (restored.get("effect") == opt["effectId"] and restored == record["before"])
    return record


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("target")
    p.add_argument("skill")
    p.add_argument("output", type=Path)
    p.add_argument("files", type=Path, nargs="+")
    p.add_argument("--points", type=int, required=True)
    args = p.parse_args()
    output = args.output.resolve()
    files = [f.resolve() for f in args.files]
    gd = load_game_data(auto_extract=False)
    rows = {}
    with closing(PoBWorker()) as worker:
        for f in files:
            r = rows[f.stem] = check(worker, gd, load(f), args.skill, args.target, args.points)
            print(f.stem, r.get("blocked"), r.get("recovered"), flush=True)
            output.write_text(json.dumps(rows, indent=2)+"\n", encoding="utf8")
    raise SystemExit(int(not all(v.get("recovered") for v in rows.values())))
