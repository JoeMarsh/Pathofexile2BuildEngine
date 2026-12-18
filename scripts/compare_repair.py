"""Measure agreement between two exported builds after generation has ended."""
import argparse
import json
from pathlib import Path

from audit_discovery import reference


def character(path, skill):
    result = reference(dict(url=str(path), code=path.read_text(encoding="ascii").strip()), skill)
    result["links"] = set(next(g[1:] for g, _ in result["groups"] if g[0] == skill))
    result["skills"] = {g[0] for g, _ in result["groups"]}
    return result


def compare(a, b):
    assert a["asc"] == b["asc"] and a["level"] == b["level"]
    result = dict(ascendancy=a["asc"], level=a["level"])
    for name in ("links", "skills", "nodes"):
        left, right = a[name], b[name]
        result[name] = dict(shared=len(left & right), repaired=len(left), blind=len(right),
                            only_repaired=sorted(left - right), only_blind=sorted(right - left))
    slots = a["gear"].keys() | b["gear"].keys()
    result["gear"] = dict(slots=len(slots), different=sorted(k for k in slots if a["gear"].get(k) != b["gear"].get(k)))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("skill")
    for arg in ("repaired", "blind", "output"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    result = compare(character(args.repaired, args.skill), character(args.blind, args.skill))
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
