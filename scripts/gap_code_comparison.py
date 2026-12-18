"""Measure primary-tree overlap using the exported XML for each final candidate."""
import argparse
import csv
from pathlib import Path
from audit_discovery import CACHE_DIR, compare, features, load, reference

if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for a in ("folder", "refs", "out"):
        p.add_argument(a, type=Path)
    args = p.parse_args()
    tree = load(CACHE_DIR / "tree.json")["nodes"]
    bases = {b["name"]: b["type"] for b in load(CACHE_DIR / "bases.json")["bases"]}
    rows = []
    for record in load(args.folder / "imports.json"):
        skill = record["main"][0]
        path = args.folder / f"{record['seed']}.pob"
        ours = reference(dict(code=path.read_text(encoding="ascii")), skill)
        a = features(ours, skill, tree, bases, {})
        for f in sorted(args.refs.glob("*.json")):
            data = load(f)
            their = reference(data, skill)
            assert ours["asc"] == their["asc"]
            b = features(their, skill, tree, bases, {})
            rows.append(dict(trial=path.stem, reference=f.stem, url=data["url"], **compare(b, a)))
    with args.out.open("w", encoding="utf8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
