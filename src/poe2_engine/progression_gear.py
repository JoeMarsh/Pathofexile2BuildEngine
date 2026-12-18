"""Fit campaign equipment and travel-node choices to the current checkpoint."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from functools import lru_cache
import math
import re

from .config import POB_SRC
from .gear import _make_raw_item, _resolve_base_implicits, swap_rare_item_base_raw


_NUMBER = re.compile(r"\((\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)\)|(\d+(?:\.\d+)?)")
_MOD = re.compile(
    r'type = "(Prefix|Suffix)", affix = "[^"]*", "([^"]+)", statOrder = \{[^}]*\}, '
    r'level = (\d+), group = "([^"]+)", weightKey = \{([^}]*)\}, weightVal = \{([^}]*)\}'
)


@lru_cache(maxsize=1)
def _affixes():
    """Regular single-line rolls only. Never split a hybrid into invented mods."""
    catalog = defaultdict(list)
    for kind, text, level, family, tags, weights in _MOD.findall(
        (POB_SRC / "Data" / "ModItem.lua").read_text(encoding="utf-8")
    ):
        rules = tuple(zip(re.findall(r'"([^"]+)"', tags), map(int, re.findall(r"\d+", weights))))
        catalog[_NUMBER.sub("#", text)].append((int(level), kind, family, text, rules))
    return catalog


def _roll(line, tags, level):
    """Find an attainable roll near the requested magnitude for this slot."""
    wanted = [float(m[3]) for m in _NUMBER.finditer(line) if m[3]]
    best = None
    for required, kind, family, text, rules in _affixes().get(_NUMBER.sub("#", line), ()):
        if required > level or not next((v for k, v in rules if k in tags), 0):
            continue
        values = iter(wanted)
        error = 0.

        def clamp(m):
            nonlocal error
            goal = next(values)
            lo, hi = float(m[1] or m[3]), float(m[2] or m[3])
            # Keep within the lower two thirds of a tier for self-found gear.
            value = max(lo, min(goal, lo + .65 * (hi - lo)))
            value = round(value, 1 if "." in m[0] else 0)
            error += abs(goal - value)
            return f"{value:g}"

        result = _NUMBER.sub(clamp, text)
        candidate = (error, required, kind, family, result)
        if best is None or candidate < best:
            best = candidate
    return best[2:] if best else None


def _campaign_rare(raw, base, level, limit):
    lines = raw.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith("Implicits:")), None)
    if start is None:
        return raw
    first = start + 1 + int(lines[start].split(":")[1])
    tags = set(base["tags"]) | {"default"}
    lines_to_fit = lines[first:]

    def priority(line):
        if any(s in line for s in ("to maximum Life", "to Spirit", "Movement Speed", "as Mana")):
            return 0
        if "Resistance" in line and "Chaos" not in line:
            return 1
        if "Armour" in line and "shield" in tags:
            return 0
        if "Strength" in line or "all Attributes" in line or "Attack Speed" in line:
            return 1
        return 2

    affixes, families, counts = [], set(), defaultdict(int)
    for line in sorted(lines_to_fit, key=priority):
        roll = _roll(line, tags, level)
        if not roll:
            continue
        kind, family, value = roll
        if family in families or counts[kind] >= 3:
            continue
        families.add(family)
        counts[kind] += 1
        affixes.append(value)
        if len(affixes) == limit:
            break
    # PoB XML may also contain the previous base's calculated defence and
    # level lines. Re-derive them from the new affixes on import.
    header = [s for s in lines[:first] if not s.startswith(("Armour:", "Energy Shield:", "Evasion:", "LevelReq:"))]
    return "\n".join(header + affixes)


def _base_name(raw):
    lines = raw.splitlines()
    return lines[1 if lines[0].strip() == "Rarity: NORMAL" else 2] if len(lines) >= 3 else ""


def _normal_body_required(gd, nodes):
    return any("can only use a normal body armour" in stat.lower()
               for node in nodes for stat in gd.nodes[node].get("stats", ()))


def _equipment(gd, spec, stage):
    by_name = {b["name"]: b for b in gd.bases if not b.get("hidden")}
    level, tier = spec["level"], stage.get("gearTier", "")
    normal = _normal_body_required(gd, spec["nodes"])
    rings = []
    for item in spec["items"]:
        raw = item["raw"]
        base = by_name.get(_base_name(raw))
        if not base:
            continue
        if item["slot"] == "Body Armour" and normal and not raw.startswith("Rarity: NORMAL"):
            quality = re.search(r"^Quality: (\d+)", raw, re.M)
            item["raw"] = _make_raw_item(
                "", base["name"], [], quality=int(quality[1]) if quality else 0,
                runes=re.findall(r"^Rune: (.+)$", raw, re.M), rarity="NORMAL",
                implicits=_resolve_base_implicits(gd, base["name"], tier, "Body Armour"),
            )
        elif tier in ("campaign_early", "campaign_mid") and raw.startswith("Rarity: RARE\nEngine "):
            # Avoid six useful rolls on every item at the first checkpoint.
            limit = 5 if tier == "campaign_mid" else 3 if level < 20 else 4
            item["raw"] = _campaign_rare(raw, base, level, limit)
            if base["type"] == "Ring" and tier == "campaign_early":
                rings.append(item)

    # Keep the ring's own explicit resistances when evaluating another base.
    for ring in rings:
        totals = dict.fromkeys(("Fire", "Cold", "Lightning"), 0)
        for item in spec["items"]:
            if item["slot"].endswith(" Swap"):
                continue
            raw = item["raw"]
            if item is ring:
                lines = raw.splitlines()
                start = next(i for i, line in enumerate(lines) if line.startswith("Implicits:"))
                raw = "\n".join(lines[start + 1 + int(lines[start].split(":")[1]):])
            for value, element in re.findall(r"\+(\d+)% to (Fire|Cold|Lightning) Resistance", raw):
                totals[element] += int(value)
        eligible = {e: b["name"] for b in gd.bases_by_type["Ring"] for e in totals
                    if not b.get("hidden") and b["reqLevel"] <= level
                    and re.fullmatch(r"\+\(\d+-\d+\)% to " + e + " Resistance", b.get("implicit", ""))}
        if eligible and min(totals.values()) < 75:
            best = eligible[min(eligible, key=totals.get)]
            ring["raw"] = swap_rare_item_base_raw(gd, ring["raw"], best, "Ring", tier) or ring["raw"]
    if rings:
        _balance_resists(spec, by_name)
    return by_name


def _balance_resists(spec, bases):
    """Trade surplus single-element suffixes within the same affix budget."""
    resist = re.compile(r"\+(\d+)% to (Fire|Cold|Lightning) Resistance")
    totals = dict.fromkeys(("Fire", "Cold", "Lightning"), 0)
    for item in spec["items"]:
        if not item["slot"].endswith(" Swap"):
            for value, elem in resist.findall(item["raw"]):
                totals[elem] += int(value)
    for item in spec["items"]:
        raw = item["raw"]
        if not raw.startswith("Rarity: RARE\nEngine ") or item["slot"].startswith("Weapon"):
            continue
        base = bases.get(_base_name(raw))
        if not base:
            continue
        lines = raw.splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith("Implicits:"))
        first = start + 1 + int(lines[start].split(":")[1])
        for i in range(first, len(lines)):
            found = resist.fullmatch(lines[i])
            if not found:
                continue
            amount, src = int(found[1]), found[2]
            dst = min(totals, key=totals.get)
            if totals[src] - amount <= totals[dst] or any(f"to {dst} Resistance" in s for s in lines[first:]):
                continue
            trade = _roll(lines[i].replace(src, dst), set(base["tags"]), spec["level"])
            if trade and trade[2] == lines[i].replace(src, dst):
                lines[i] = trade[2]
                totals[src] -= amount
                totals[dst] += amount
        item["raw"] = "\n".join(lines)


def _shield_only(node):
    text = " ".join([node["name"], *node.get("stats", ())]).lower()
    return bool(re.search(r"\b(?:shield block|block chance|equipped shield|raised shield|with a shield)\b", text))


def _tree(gd, spec, stage, bases):
    """Defer unavailable shield branches without disconnecting the remaining tree."""
    slots = {i["slot"]: bases.get(_base_name(i["raw"]), {}) for i in spec["items"]}
    if ("two_hand_weapon" not in slots.get("Weapon 1", {}).get("tags", ())
            or slots.get("Weapon 2", {}).get("type") == "Shield"):
        return []
    asc = [n for n in spec["nodes"] if gd.nodes[n].get("ascendancyName")]
    original = [n for n in spec["nodes"] if n not in asc]
    root = gd.classes[spec["classId"]].start_node_id
    candidates = list(dict.fromkeys(original + list(map(int, stage.get("futureNodes", ())))))
    candidates = [n for n in candidates if n in gd.main_graph and n != root
                  and not _shield_only(gd.nodes[n]) and not gd.nodes[n].get("isClassStart")
                  and (n in original or not gd.nodes[n].get("isKeystone"))]
    reached, chosen = {root}, []
    while len(chosen) < len(original):
        node = next((n for n in candidates if n not in reached and reached.intersection(gd.main_graph[n])), None)
        if node is None:
            break
        reached.add(node)
        chosen.append(node)
    spec["nodes"] = chosen + asc
    return [n for n in original if n not in reached]


def _attribute_margins(stats):
    return dict(enumerate((stats.str_val - stats.req_str, stats.dex_val - stats.req_dex,
                           stats.int_val - stats.req_int), 1))


def _reallocate(choices, old, margins, wanted=None):
    """Use newly acquired travel nodes before paying to change an old one."""
    result = dict(choices)
    for dst in sorted(margins, key=margins.get):
        for _ in range(math.ceil(-margins[dst] / 5)):
            candidates = [n for n, src in result.items() if src in margins and margins[src] >= 5]
            if not candidates:
                return result
            # A dexterity surplus may still be needed to land attacks.
            key = min(candidates, key=lambda n: (n in old, result[n] == 2, result[n] == 1,
                                                  (wanted or {}).get(n) != dst, -margins[result[n]]))
            margins[result[key]] -= 5
            result[key] = dst
            margins[dst] += 5
    return result


def _frontload_strength(current, old, final):
    """Spend the destination's Strength allocation earlier with no extra refunds."""
    plan = dict(current)
    desired = list(map(int, final.values())).count(1)
    spare = sum(v == 1 for v in current.values()) - desired
    for key, value in current.items():
        if key in old or not spare:
            continue
        if spare < 0 and value == 2:
            plan[key] = 1
            spare += 1
        elif spare > 0 and value == 1:
            plan[key] = 2
            spare -= 1
    return plan


def fit_stage_attributes(worker, gd, spec, stage, *, previous=None, target=None, one_button=False, hardcore=False):
    """Validate a concrete skill and equipment selection, including changed gem requirements."""
    spec, stage = deepcopy(spec), deepcopy(stage)
    nodes = list(map(int, spec["nodes"]))
    spec["nodes"] = nodes
    prior = (previous or {}).get("spec", {})
    old = {str(k): int(v) for k, v in prior.get("attributeChoices", {}).items()}
    wanted = {str(k): int(v) for k, v in spec.get("attributeChoices", {}).items()}
    current = {str(n): wanted.get(str(n), 1) for n in nodes if gd.nodes[n].get("isAttribute")}
    current.update({k: old[k] for k in current if k in old})

    def evaluate(choices):
        result = worker.evaluate_spec(dict(spec, attributeChoices=choices, includeExports=False))
        if not result.ok:
            raise ValueError(f"Checkpoint {spec['level']} failed: {result.error}")
        return result

    ev = evaluate(current)
    future = stage.pop("futureChoices", ())
    active = gd.gems_by_name.get(stage.get("skill")) if future else None
    if active and "strength" in active.tags and "attack" in active.tags:
        plan = _frontload_strength(current, old, future[-1])
        if plan != current:
            trial = evaluate(plan)
            if trial.stats.hit_chance >= ev.stats.hit_chance and not trial.stats.disabled_item_slots:
                current, ev = plan, trial
    for _ in range(4):
        margins = _attribute_margins(ev.stats)
        if min(margins.values()) >= 0:
            break
        proposal = _reallocate(current, old, margins, wanted)
        if proposal == current:
            break
        ev = evaluate(proposal)
        current = proposal
    stats = ev.stats
    changes = {k: [old[k], val] for k, val in current.items() if k in old and old[k] != val}
    old_nodes = set(map(int, prior.get("nodes", ())))
    dropped = sorted(old_nodes - set(nodes))
    main = [n for n in nodes if not gd.nodes[n].get("ascendancyName")]
    asc = [n for n in nodes if n not in main]
    spec["attributeChoices"] = current
    stage.update(nodes=nodes, attrChoices=dict(current), passiveCount=len(main),
                 newNodesCount=len(set(nodes)-old_nodes), respecs=len(dropped) + len(changes),
                 treeRespecs=len(dropped),
                 attributeRespecs=len(changes), attributeChanges=changes,
                 ascNotables=[gd.nodes[n]["name"] for n in asc if gd.nodes[n].get("isNotable")])
    margins = list(_attribute_margins(stats).values())
    problems = []
    if min(margins) < 0:
        problems.append("attribute shortfall")
    if stats.disabled_item_slots:
        problems.append("disabled items")
    if stats.spirit_unreserved < 0:
        problems.append("spirit shortfall")
    if any((m := re.search(r"^LevelReq: (\d+)", i["raw"], re.M)) and int(m[1]) > spec["level"]
           for i in spec["items"]):
        problems.append("item above checkpoint level")
    if any(n not in gd.main_graph for n in main):
        problems.append("unknown passive")
    elif main:
        node_set = set(main)
        frontier = [gd.classes[spec["classId"]].start_node_id]
        while frontier:
            adjacent = node_set.intersection(gd.main_graph[frontier.pop()])
            node_set.difference_update(adjacent)
            frontier.extend(adjacent)
        if node_set:
            problems.append("disconnected passives")
    evidence = dict(valid=not problems, problems=problems, requirements=margins,
                    disabledSlots=stats.disabled_item_slots, spirit=stats.spirit_unreserved,
                    strength=stats.str_val, dexterity=stats.dex_val, intelligence=stats.int_val,
                    hitChance=stats.hit_chance, dropped=dropped, attributeChanges=changes)
    return dict(spec=spec, stage=stage, evidence=evidence)


def _accuracy_trial(spec, bases):
    """Offer one legal accuracy roll on an open generated ring prefix."""
    for i, item in enumerate(spec["items"]):
        raw = item["raw"]
        if not item["slot"].startswith("Ring") or not raw.startswith("Rarity: RARE\nEngine "):
            continue
        base = bases.get(_base_name(raw))
        if not base or "Accuracy Rating" in raw:
            continue
        lines = raw.splitlines()
        start = next((i for i, line in enumerate(lines) if line.startswith("Implicits:")), None)
        if start is None:
            continue
        tags = set(base["tags"])
        mods = lines[start + 1 + int(lines[start].split(":")[1]):]
        # Count unknown lines conservatively against the prefix limit.
        if len(mods) >= 6 or sum(not (r := _roll(m, tags, spec["level"])) or r[0] == "Prefix"
                                 for m in mods) >= 3:
            continue
        attempt = _roll(f"+{2 * spec['level']} to Accuracy Rating", tags, spec["level"])
        if attempt and attempt[0] == "Prefix":
            trial = deepcopy(spec)
            trial["items"][i]["raw"] = raw.rstrip() + "\n" + attempt[2]
            return trial
    return None


def prepare_stage_gear(worker, gd, spec, stage, *, previous=None, target=None, one_button=False, hardcore=False):
    """Prepare a copy for skill selection. Recheck with fit_stage_attributes after selection."""
    spec, stage = deepcopy(spec), deepcopy(stage)
    spec["nodes"] = list(map(int, spec["nodes"]))
    bases = _equipment(gd, spec, stage)
    deferred = _tree(gd, spec, stage, bases)
    stage.pop("futureNodes", None)
    # For newly allocated travel nodes, meet a later off-attribute need
    # early when the supplied route would otherwise pay to reassign them.
    future = stage.get("futureChoices", ())
    choices = {str(k): int(v) for k, v in spec.get("attributeChoices", {}).items()}
    for n in spec["nodes"]:
        if not gd.nodes[n].get("isAttribute"):
            continue
        key = str(n)
        planned = [int(f.get(key, f.get(n))) for f in future if key in f or n in f]
        if planned:
            choices.setdefault(key, planned[0])
            if choices[key] == planned[-1]:
                choices[key] = next((v for v in planned if v != choices[key]), choices[key])
    spec["attributeChoices"] = choices
    result = fit_stage_attributes(worker, gd, spec, stage, previous=previous, target=target,
                                  one_button=one_button, hardcore=hardcore)
    if 0 < result["evidence"]["hitChance"] < 95:
        trial = _accuracy_trial(result["spec"], bases)
        if trial:
            upgraded = fit_stage_attributes(worker, gd, trial, result["stage"], previous=previous, target=target,
                                            one_button=one_button, hardcore=hardcore)
            if upgraded["evidence"]["valid"] and upgraded["evidence"]["hitChance"] > result["evidence"]["hitChance"]:
                upgraded["evidence"]["previousHitChance"] = result["evidence"]["hitChance"]
                result = upgraded
    result["evidence"]["deferredNodes"] = deferred
    return result
