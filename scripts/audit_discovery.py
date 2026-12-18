"""Compare individual ladder exports with isolated engine episodes after search.

Inputs are a local directory of {url, code} JSON files and one of episode results
with audit_spec. No public gear, nodes, skills or scores go into the optimiser.
"""
from __future__ import annotations

import argparse
import csv
from functools import lru_cache
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from poe2_engine.config import CACHE_DIR
from poe2_engine.pob_xml import decode_pob_code


def load(path):
    return json.loads(path.read_bytes())


def enabled(element):
    return element.get("enabled", "true") != "false"


def active_set(parent, name):
    key = parent.get("active" + name, "1")
    return next(x for x in parent.findall(name) if x.get("id", "1") == key)


@lru_cache(maxsize=1)
def gem_roles():
    data = load(CACHE_DIR / "gems.json")
    return ({g["name"]: set(g["tags"]) for g in data["active"]},
            {g["name"] for g in data["support"]})


def delivery(groups, skill):
    """Prefer a direct comparison. Never treat another active as a support."""
    direct = [(g, sets) for g, sets in groups if g[0] == skill and sets]
    if direct:
        gems, sets = max(direct, key=lambda x: len(x[0]))
        return dict(host=None, active=[skill], index=1, links=gems[1:], sets=sets)
    active, supports = gem_roles()
    hosted = [(g, sets) for g, sets in groups if sets and skill in g[1:]
              and skill in active and "meta" in active.get(g[0], ())]
    if not hosted:
        raise ValueError(f"No enabled direct or hosted {skill}")
    gems, sets = max(hosted, key=lambda x: len(x[0]))
    if any((n in active) == (n in supports) for n in gems[1:]):
        raise ValueError("Ambiguous active or support in hosted group")
    spells = [n for n in gems if n in active]
    return dict(host=gems[0], active=spells, index=spells.index(skill)+1,
                links=[n for n in gems[1:] if n in supports], sets=sets)


def reference(data, skill):
    root = ET.fromstring(decode_pob_code(data["code"]))
    build = root.find("Build")
    tree = root.find("Tree")
    spec = tree.findall("Spec")[int(tree.get("activeSpec", 1)) - 1]
    items = root.find("Items")
    raw = {x.get("id"): x.text.strip() for x in items.findall("Item")}
    gear = {x.get("name"): raw[x.get("itemId")] for x in active_set(items, "ItemSet").findall("Slot")
            if x.get("itemId") in raw}
    for socket in spec.findall("Sockets/Socket"):
        if socket.get("itemId") in raw:
            gear["Jewel " + socket.get("nodeId")] = raw[socket.get("itemId")]
    groups = []
    for group in active_set(root.find("Skills"), "SkillSet").findall("Skill"):
        gems = [g.get("nameSpec") for g in group.findall("Gem") if enabled(g) and g.get("nameSpec")]
        if enabled(group) and gems and enabled(group[0]) and group[0].get("nameSpec"):
            groups.append((gems, [i for i in (1, 2, 3) if group.get(f"set{i}") != "false"]))
    selected = delivery(groups, skill)
    return dict(delivery=selected, asc=build.get("ascendClassName"), level=build.get("level"), groups=groups,
                variants={x.get("nodeId"): int(x.get("effectId")) for x in spec.findall(".//VariantOverride")},
                gear=gear, nodes=set(spec.get("nodes").split(",")),
                sets={i: set(x.get("nodes", "").split(",")) - {""} for i in (1, 2, 3)
                      if (x := spec.find(f"WeaponSet{i}")) is not None})


def candidate(result):
    spec = result["audit_spec"]
    groups = []
    for group in spec["skills"]:
        if group.get("enabled", True) and group["gems"] and group["gems"][0].get("enabled", True):
            groups.append(([g["name"] for g in group["gems"] if g.get("enabled", True)],
                           [i for i in (1, 2, 3) if group.get(f"set{i}", True)]))
    return dict(asc=result["entry"]["ascendancy_name"], level=spec["level"], groups=groups,
                variants=spec.get("attributeChoices", {}),
                gear={**{g["slot"]: g["raw"] for g in spec["items"]},
                      **{f"Jewel {n}": raw for n, raw in (spec.get("socketJewels") or {}).items()}},
                nodes=set(map(str, spec["nodes"])),
                sets={i: {str(k) for k, v in spec.get("weaponSets", {}).items() if v == i}
                      for i in (1, 2, 3)})


def features(build, skill, tree, bases, prices):
    groups = build["groups"]
    selected = delivery(groups, skill)
    allowed = selected["sets"]
    # Keep one coherent set. Availability on multiple sets cannot establish cast order.
    primary = min(allowed)
    inactive = set().union(*(nodes for i, nodes in build["sets"].items() if i != primary))
    nodes = [tree[n] for n in build["nodes"] - inactive if n in tree]
    out = dict(level=build["level"], primary=primary, supports=set(selected["links"]),
               skills=({names[0] for names, _ in groups} | set(selected["active"])) - {skill},
               ascendancy={n["name"] for n in nodes if n.get("ascendancyName") and n.get("isNotable")},
               variants={opt["name"] for n in nodes for opt in n.get("variantOptions") or []
                         if opt["effectId"] == int(build["variants"].get(str(n["id"]), 0)) and n.get("ascendancyName")},
               keystones={n["name"] for n in nodes if n.get("isKeystone")},
               notables={n["name"] for n in nodes if n.get("isNotable") and not n.get("ascendancyName")},
               uniques=set(), swap=set(), weapons=set(), unknown=set(), quoted=0.)
    suffix = {1: "", 2: " Swap", 3: " Set 3"}[primary]
    for slot, raw in build["gear"].items():
        lines = raw.strip().splitlines()
        if len(lines) < 2:
            continue
        base = next((name for name in lines[1:3][::-1] if name in bases), "")
        if slot in ("Weapon 1" + suffix, "Weapon 2" + suffix):
            out["weapons"].add(slot[7] + " " + bases.get(base, "?"))
        if lines[0].lower() != "rarity: unique":
            continue
        name = lines[1]
        swap = slot.startswith("Weapon ") and slot not in ("Weapon 1" + suffix, "Weapon 2" + suffix)
        category = "Jewel" if slot.startswith("Jewel ") else slot
        out["swap" if swap else "uniques"].add(category + " " + name)
        quote = prices.get(name + "|" + base, prices.get(name))
        if quote is None:
            out["unknown"].add(name)
        else:
            out["quoted"] += quote
    return out


def compare(left, right):
    result = {}
    for key in ("weapons", "ascendancy", "variants", "keystones", "notables", "skills", "supports", "uniques", "swap"):
        a, b = left[key], right[key]
        for label, values in (("shared", a & b), ("reference_only", a - b), ("engine_only", b - a)):
            result[key + "_" + label] = " | ".join(sorted(values))
    return result


def audit(refs, trials, prices):
    tree = load(CACHE_DIR / "tree.json")["nodes"]
    bases = {b["name"]: b["type"] for b in load(CACHE_DIR / "bases.json")["bases"]}
    for file in sorted(trials.glob("*.json")):
        result = load(file)
        if "audit_spec" not in result:
            continue
        entry = result["entry"]
        skill = entry["main_skill"]
        ours = features(candidate(result), skill, tree, bases, prices)
        for ref in sorted(refs.glob("*.json")):
            data = load(ref)
            their = reference(data, skill)
            if their["asc"] != entry["ascendancy_name"]:
                raise ValueError(f"Different ascendancy in {ref.name}")
            target = features(their, skill, tree, bases, prices)
            yield dict(trial=file.stem, reference=ref.stem, url=data["url"], skill=skill,
                       ascendancy=their["asc"], verified=entry["verified"],
                       violations=", ".join(entry["verification_violations"]),
                       reference_level=target["level"], candidate_level=ours["level"],
                       reference_quoted_uniques=round(target["quoted"], 4),
                       reference_unpriced=" | ".join(sorted(target["unknown"])),
                       engine_budget_estimate=entry["estimated_divines"], **compare(target, ours))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("references", "trials", "quotes", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    rows = list(audit(args.references, args.trials, load(args.quotes)["unique_prices_divine"]))
    if not rows:
        parser.error("No trial and reference pairs")
    with args.output.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
