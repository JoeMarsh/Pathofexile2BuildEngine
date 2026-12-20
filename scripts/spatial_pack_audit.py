"""Offline contact sensitivity. Synthetic routes never contribute training credit."""
import argparse
from collections import Counter
import json
from statistics import mean

from poe2_engine.sim import _pack_intersection
from poe2_engine.skill_geometry import resolve_skill_geometry, spatial_pattern
from poe2_engine.waystone_map_benchmark import load_waystone_map_pack


def contact(geo, x, y=0.):
    shape = spatial_pattern(geo)
    return _pack_intersection(tuple(map(tuple, shape.get("waves", ()))),
                              tuple(map(tuple, shape.get("segments", ()))),
                              shape.get("frontM", 0), shape.get("nearM", 0),
                              min(4.5, geo.range_m), x, y)


def audit(routes, geo):
    steps = []
    gaps = []
    for route in routes:
        previous = False
        for step in route["steps"]:
            normal = step["kind"] in ("pack", "magic")
            if normal:
                count = sum(e["count"] for e in step["enemies"])
                steps.append(count)
                if previous:
                    gaps.append((step["incoming_m"], count))
            previous = normal
    if not gaps:
        raise ValueError("Need consecutive pack contacts on a matching route")
    result = dict(contacts=len(steps), size_histogram=dict(Counter(steps)), pairs=len(gaps),
                  mean_size=mean(steps), first_pack_fraction=contact(geo, 4.5))
    for label, lateral in (("aligned", 0.), ("offset", 3.2)):
        fractions = [(contact(geo, 4.5 + distance, lateral), size) for distance, size in gaps]
        result[label] = dict(pairs_with_second_contact=sum(f > 0 for f, _ in fractions),
                             mean_secondary_targets=mean(f * size for f, size in fractions))
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--aoe", type=float, nargs="+", default=[.62, 1., 1.5])
    args = p.parse_args()
    routes = load_waystone_map_pack().routes
    report = dict(training_credit=False, assumptions="Synthetic straight walk, no obstacles, 3.2 m pack radius. "
                  "Geometric contacts only. Secondary targets belong to the next pack, not shockwaves.", scenarios={})
    for scenario in ("t15", "t15_juiced"):
        subset = [r for r in routes if r["scenario"] == scenario]
        report["scenarios"][scenario] = {
            f"{skill} x{aoe}": audit(subset, resolve_skill_geometry(skill, aoe_mod=aoe))
            for skill in ("Sunder", "Shield Wall") for aoe in args.aoe}
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
