"""Find a legal set of ordinary affixes explaining a generated item's explicit lines.

This checks the stated affix rolls, independently of item value and rune effects.
Failure to find a witness can mean a special acquisition method is required.
"""
from collections import Counter
from functools import lru_cache
import re

from .config import POB_SRC

_VALUE = re.compile(r"\((\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)\)|(\d+(?:\.\d+)?)")


def _bounds(text):
    shape = _VALUE.sub("#", text).lower()
    return {(shape, i): (float(a or v), float(b or v))
            for i, (a,b,v) in enumerate(_VALUE.findall(text))}


@lru_cache(maxsize=2)
def _load_mods(filename):
    entries = []
    for line in (POB_SRC / "Data" / filename).read_text(encoding="utf8").splitlines():
        m = re.search(r'\["([^"]+)"\] = \{ type = "(Prefix|Suffix)", affix = ".*?", (.*?)statOrder = .*?'
                      r'level = (\d+), group = "([^"]+)", weightKey = \{(.*?)\}, weightVal = \{(.*?)\}', line)
        if not m:
            continue
        label, kind, desc, lvl, group, tags, weights = m.groups()
        text = re.findall(r'"([^"]+)"', desc)
        if not text or not all(_bounds(t) for t in text):
            continue
        gates = tuple(zip(re.findall(r'"([^"]+)"', tags), map(int, re.findall(r'-?\d+', weights))))
        entries.append((label, kind, int(lvl), group, gates, {k:v for t in text for k,v in _bounds(t).items()}))
    return entries


@lru_cache(maxsize=1)
def item_mods():
    return _load_mods("ModItem.lua")


@lru_cache(maxsize=1)
def veiled_mods():
    return _load_mods("ModVeiled.lua")


def explain_explicit(lines, tags, *, item_level=100, include_veiled=False):
    """Resolve additive hybrid stats and enforce prefix, suffix, family and tier constraints."""
    target = {}
    for line in lines:
        values = _bounds(line)
        if not values or any(k in target or a != b for k, (a,b) in values.items()):
            return None
        target.update({k:a for k,(a,_) in values.items()})
    tags = set(tags) | {"default"}
    pool = item_mods() + (veiled_mods() if include_veiled else [])
    choices = []
    for label, kind, lvl, family, gates, amounts in pool:
        if lvl > item_level:
            continue
        weight = next((w for key, w in gates if key in tags), 0)
        if weight <= 0:
            is_essence_weapon = (
                label.startswith("EssenceDamageasExtra")
                and (
                    ("two_hand_weapon" in tags and label.endswith("2H"))
                    or ("one_hand_weapon" in tags and not label.endswith("2H"))
                )
            )
            if not is_essence_weapon:
                continue
        if all(k in target and low <= target[k] for k,(low,_) in amounts.items()):
            choices.append((label, kind, lvl, family, amounts))

    def search(chosen, ranges, used, counts):
        missing = [k for k, number in target.items() if ranges.get(k, (0,0))[1] < number]
        if not missing:
            return [dict(mod=r[0], kind=r[1], level=r[2], family=r[3]) for r in chosen]
        if len(chosen) == 6:
            return None
        allowed = [r for r in choices if r[3] not in used and counts[r[1]] < 3]
        key = min(missing, key=lambda k: sum(k in row[4] for row in allowed))
        for row in sorted(allowed, key=lambda r: (-len(r[4]), -r[2], r[0])):
            if key not in row[4]:
                continue
            new = dict(ranges)
            for k, (a,b) in row[4].items():
                x,y = ranges.get(k, (0,0))
                if a + x > target[k] + 1e-8:
                    break
                new[k] = (a+x,b+y)
            else:
                result = search(chosen + [row], new, used | {row[3]}, counts + Counter([row[1]]))
                if result:
                    return result
        return None

    return search([], {}, set(), Counter())


def audit_generated_rare_items(spec, bases, *, include_veiled=True):
    """Validate explicit affixes on every generated rare equipment slot against ModItem.lua."""
    records = []
    for item in spec["items"]:
        raw = item["raw"].splitlines()
        if not raw or raw[0] != "Rarity: RARE" or len(raw) < 3:
            continue
        base = bases.get(raw[2])
        if not base:
            continue
        start = next((i + 1 + int(line.split(":")[1]) for i, line in enumerate(raw) if line.startswith("Implicits:")), None)
        if start is None:
            raise ValueError(f"Expected synthetic rare with explicit implicit count in {item['slot']}")
        lines = [line.strip() for line in raw[start:] if line.strip()]
        mods = explain_explicit(lines, base["tags"], include_veiled=include_veiled)
        records.append(dict(slot=item["slot"], base=base["name"], lines=lines, witness=mods,
                            required_item_level=max((m["level"] for m in mods or []), default=None)))
    return records


def audit_generated_weapons(spec, bases):
    """Check the pre-export PoB text before PoB combines runes and explicit modifiers."""
    records = []
    for item in spec["items"]:
        raw = item["raw"].splitlines()
        if item["slot"] not in ("Weapon 1", "Weapon 2") or raw[0] != "Rarity: RARE":
            continue
        base = bases[raw[2]]
        if not base.get("weapon"):
            continue
        start = next((i+1+int(line.split(":")[1]) for i,line in enumerate(raw) if line.startswith("Implicits:")), None)
        if start is None:
            raise ValueError("Expected synthetic rare with explicit implicit count")
        lines = [line.strip() for line in raw[start:] if line.strip()]
        mods = explain_explicit(lines, base["tags"])
        records.append(dict(slot=item["slot"], base=base["name"], lines=lines, witness=mods,
                            required_item_level=max((m["level"] for m in mods or []), default=None)))
    return records
