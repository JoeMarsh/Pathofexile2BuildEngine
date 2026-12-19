"""Compare one exported candidate to one reference at a time, excluding inactive set nodes."""
import argparse
import csv
from pathlib import Path

from audit_discovery import CACHE_DIR, load, reference, features
from gap_tree import breakdown
from poe2_engine.data_extractor import load_game_data


def signature(gd, tree, bases, raw, skill):
    build = reference(raw, skill)
    asc = build["asc"]
    root, = [c.start_node_id for c in gd.classes.values() if any(a.name == asc for a in c.ascendancies)]
    info, common, sets, _ = breakdown(gd, root, build)
    profile = features(build, skill, tree, bases, {})
    primary_set = profile["primary"]
    if primary_set not in (1, 2, 3):
        raise ValueError(f"Unsupported primary weapon set: {primary_set}")
    profile["primary_nodes"] = common | sets[primary_set]
    return profile, info


def rows(gd, refs, codes):
    tree = load(CACHE_DIR / "tree.json")["nodes"]
    bases = {b["name"]: b["type"] for b in load(CACHE_DIR / "bases.json")["bases"]}
    for entry in load(codes / "imports.json"):
        skill, seed = entry["main"][0], entry["seed"]
        raw = (codes / f"{seed}.pob").read_text(encoding="ascii")
        candidate, info = signature(gd, tree, bases, dict(code=raw), skill)
        if info["unexplained_excess"]:
            raise ValueError(f"Excess points on {seed}")
        for f in sorted(refs.glob("*.json")):
            data = load(f)
            ref, refinfo = signature(gd, tree, bases, data, skill)
            row = dict(seed=seed, reference=f.stem, name=data["url"].split("/")[-1],
                       level=candidate["level"], reference_level=ref["level"],
                       reference_unexplained_points=refinfo["unexplained_excess"])
            for category in ("weapons", "ascendancy", "variants", "keystones", "primary_nodes", "notables",
                             "supports", "uniques", "swap", "skills"):
                a, b = candidate[category], ref[category]
                row[category] = len(a & b)
                row[category + "_reference"] = len(b)
                row[category + "_candidate"] = len(a)
            yield row


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("refs", "codes", "output"):
        p.add_argument(name, type=Path)
    args = p.parse_args()
    records = list(rows(load_game_data(auto_extract=False), args.refs, args.codes))
    with args.output.open("w", encoding="utf8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(records[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(records)
