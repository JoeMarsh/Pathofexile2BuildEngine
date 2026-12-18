"""Diagnose one saved episode against held-out gear-independent goals after search."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

from audit_discovery import load, reference
from poe2_engine.charge_discovery import charge_producers
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import is_lineage_allowed_for_tier
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.verifier import verify_build_spec


def support_screen(gd, sample, names):
    """Replay the initial compatibility ranking without inferring later pruning."""
    spec, entry = sample["audit_spec"], sample["entry"]
    main = gd.find_gem(entry["main_skill"])
    reasons = {}
    pool = gd.get_compatible_supports(
        main, limit=999, max_level=spec["level"], offense_profile=spec.get("offenseProfile", ""),
        allow_lineage=is_lineage_allowed_for_tier(entry["budget_tier"], spec["level"]),
        exclusion_log=reasons,
    )
    ranks = {g.name: i for i, g in enumerate(pool, 1)}
    return {name: dict(rank=ranks.get(name), excluded_text=reasons.get(name)) for name in names}


def trace(worker, gd, sample, refs):
    entry = sample["entry"]
    main = gd.find_gem(entry["main_skill"])
    spec = sample["audit_spec"]
    tier = BUDGET_TIERS[entry["budget_tier"]]

    def assess(changes, trial):
        result = verify_build_spec(worker, gd, deepcopy(trial), main, tier=tier, inspect_roundtrip_xml=True)
        return dict(changes=changes, valid=result.valid, roundtrip=result.xml_roundtrip_ok,
                    reasons=result.hard_violations,
                    static_dps=round(result.witnessed_effective_dps) if result.valid else None)

    yield assess([], spec)
    producers = charge_producers(gd, main)
    reservations = []
    for idx, group in enumerate(spec["skills"]):
        if not group.get("enabled", True) or not group["gems"]:
            continue
        name = group["gems"][0]["name"]
        gem = gd.find_gem(name)
        if gem and gd.gem_has_skill_type(gem, "HasReservation"):
            reservations.append((idx, name))
        if name in producers:
            trial = deepcopy(spec)
            trial["skills"][idx]["enabled"] = False
            yield assess(["disable " + name], trial)

    seen = set()
    for ref in sorted(refs.glob("*.json")):
        target = reference(load(ref), main.name)
        if target["asc"] != entry["ascendancy_name"]:
            raise ValueError(f"Different ascendancy in {ref.name}")
        group, allowed = max(((g, sets) for g, sets in target["groups"] if g[0] == main.name),
                             key=lambda pair: len(pair[0]))
        names = group[1:]
        active = target["nodes"].difference(*(nodes for i, nodes in target["sets"].items()
                                              if i != min(allowed)))
        trial = deepcopy(spec)
        gems = trial["skills"][spec["mainSocketGroup"] - 1]["gems"]
        if gems[0]["name"] != main.name:
            raise ValueError("Main group does not match the trial")
        missing = [n for n in names if not gd.find_gem(n)]
        if missing:
            yield dict(reference=ref.stem, missing_supports=missing)
        else:
            gems[1:] = [dict(id=gd.find_gem(n).id, name=n, level=1, quality=0) for n in names]
            yield dict(reference=ref.stem, screen=support_screen(gd, sample, names),
                       **assess(["supports " + ", ".join(names)], trial))

        for pos, current in enumerate(spec["nodes"]):
            node = gd.nodes[int(current)]
            if not node["name"].startswith("Weapon Mastery:"):
                continue
            for key in sorted(active - {str(current)} - seen):
                other = gd.nodes.get(int(key), {})
                if not other.get("name", "").startswith("Weapon Mastery:"):
                    continue
                seen.add(key)
                trial = deepcopy(spec)
                trial["nodes"][pos] = int(key)
                sets = trial.get("weaponSets", {})
                if str(current) in sets:
                    sets[key] = sets.pop(str(current))
                edit = [node["name"] + " -> " + other["name"]]
                row = assess(edit, trial)
                yield dict(reference=ref.stem, **row)
                if any("spirit" in v for v in row["reasons"]):
                    for idx, name in reservations:
                        repair = deepcopy(trial)
                        repair["skills"][idx]["enabled"] = False
                        yield dict(reference=ref.stem, **assess(edit + ["disable " + name], repair))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("trial", "references", "output"):
        parser.add_argument(key, type=Path)
    args = parser.parse_args()
    sample = load(args.trial)
    references, output = args.references.resolve(), args.output.resolve()
    gd = load_game_data(auto_extract=False)
    with closing(PoBWorker()) as worker:
        rows = list(trace(worker, gd, sample, references))
    output.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
