"""What a generated rare item can roll in the current patch, read from Path of Building's modifier tables.

Training, tuning and the repair of saved builds share this. A list of rolls typed by hand goes stale with every patch.
"""
from __future__ import annotations

from functools import lru_cache
from itertools import combinations
import re

from .affix_witness import _bounds, explain_explicit, item_mods, veiled_mods
from .config import POB_SRC
from .guide_affixes import _catalog, _explicit, _fit, _tiers
from .progression_gear import _NUMBER

JEWEL_TAGS = {"Ruby": "strjewel", "Emerald": "dexjewel", "Sapphire": "intjewel"}
# Lines that hold only in some moments, and Rage, which has its own price. The search does not pick them by itself.
_ROLL = re.compile(r"\d+(?:\.\d+)?")
_SITUATIONAL = re.compile(r"\b(?:if|while|when|during|against|rage|empowered)\b", re.I)


def parse(raw):
    """(header with implicits and enchants, explicit lines) of a generated rare, or None for any other item."""
    lines = [x.rstrip() for x in str(raw or "").splitlines() if x.strip()]
    if len(lines) < 3 or lines[0].lower() != "rarity: rare" or not lines[1].startswith("Engine "):
        return None
    start = next((i + 1 + int(x.split(":")[1]) for i, x in enumerate(lines) if x.startswith("Implicits:")), None)
    return None if start is None else (lines[:start], lines[start:])


def join(header, explicit):
    return "\n".join([*header, *explicit])


@lru_cache(maxsize=65536)
def _legal(lines, tags, jewel):
    if jewel:
        fitted = _explicit(list(lines), {"tags": tags, "type": "Jewel"}, 100, True)
        return [x.casefold() for x in fitted] == [x.casefold() for x in lines]
    return explain_explicit(lines, tags, include_veiled=True) is not None


def is_legal(base, lines):
    """Whether one ordinary rare on this base can carry all of these explicit lines at once."""
    tags = tuple(base["tags"])
    return _legal(tuple(x.strip() for x in lines if x.strip()), tags, "jewel" in tags)


@lru_cache(maxsize=4096)
def closest(line, tag, base_type):
    """The nearest roll a single tier allows, or the line itself when the item type has no such modifier."""
    fits = [_fit(texts[0], line) for _, _, texts in _tiers(line, {"tags": (tag,), "type": base_type}, 100, False)]
    return min(fits)[1] if fits else line


def fitted(base, lines):
    """The lines this base can carry. Rolls move into their range first, then the fewest and latest lines go."""
    if is_legal(base, lines):
        return list(lines)
    if "jewel" in base["tags"]:
        return _explicit(lines, base, 100, True)
    tag = base["type"].lower()
    lines = [x if is_legal(base, [x]) else closest(x, tag, base["type"]) for x in lines]
    for drop in range(len(lines) + 1):
        for gone in combinations(range(len(lines) - 1, -1, -1), drop):
            kept = [x for i, x in enumerate(lines) if i not in gone]
            if is_legal(base, kept):
                return kept
    return []


# What a build needs to work at all: a lower roll here is a missing requirement, not a weaker build.
_NEEDED = re.compile(r"resistance|to (?:strength|dexterity|intelligence|all attributes|spirit)$|increased spirit$")


@lru_cache(maxsize=256)
def _ladders(tags):
    """Every modifier these tags can roll, best tier first, grouped by family and by the numbers it shows."""
    rows = {}
    for label, kind, level, family, gates, amounts in item_mods():
        if next((weight for tag, weight in gates if tag in tags or tag == "default"), 0) > 0:
            rows.setdefault((family, kind, tuple(sorted(amounts))), []).append((level, label, amounts))
    return {key: sorted(tiers, key=lambda row: -row[0]) for key, tiers in rows.items()}


def one_tier_lower(base, lines):
    """The same lines, each at the same place of the next lower tier. The lowest tier and what a build needs stay."""
    tags = tuple(base["tags"])
    witness = explain_explicit(lines, tags, include_veiled=True)
    if not witness:
        return list(lines)
    amounts = {row[0]: row[5] for row in (*item_mods(), *veiled_mods())}
    before, after = {}, {}
    for mod in witness:
        old = new = amounts[mod["mod"]]
        tiers = _ladders(tags).get((mod["family"], mod["kind"], tuple(sorted(old))), [])
        place = next((i for i, row in enumerate(tiers) if row[1] == mod["mod"]), None)
        if place is not None and place + 1 < len(tiers) and not any(_NEEDED.search(text) for text, _ in old):
            new = tiers[place + 1][2]
        for key in old:
            for total, (low, high) in ((before, old[key]), (after, new[key])):
                a, b = total.get(key, (0, 0))
                total[key] = (a + low, b + high)
    out = []
    for line in lines:
        keys = iter(_bounds(line))

        def roll(match):
            key = next(keys)
            (a, b), (c, d) = before[key], after[key]
            value = c + ((float(match[0]) - a) / (b - a) if b > a else 1.0) * (d - c)
            return f"{round(value, 2 if '.' in match[0] else 0):g}"

        out.append(_ROLL.sub(roll, line) if before != after else line)
    return out if is_legal(base, out) else fitted(base, out)


def fitted_jewel(base_name, lines):
    """The same for a jewel that is only known by its base name. Unchanged when the modifier table is missing."""
    if not (POB_SRC / "Data" / "ModJewel.lua").exists():
        return list(lines)
    return fitted({"tags": ("default", "jewel", JEWEL_TAGS[base_name]), "type": "Jewel"}, lines)


@lru_cache(maxsize=64)
def jewel_pool(base_name, scale=1.0):
    """((family, line) prefixes, the same for suffixes) an ordinary jewel can roll. `scale` lowers the roll in its range."""
    tags = (JEWEL_TAGS[base_name], "jewel", "default")

    def roll(m):
        if m[3]:
            return m[3]
        return f"{max(float(m[1]), round(float(m[2]) * scale, 1 if '.' in m[2] else 0)):g}"

    pools = {"Prefix": [], "Suffix": []}
    for rows in _catalog(True).values():
        for _, kind, family, texts, rules, _ in rows:
            if (len(texts) == 1 and not _SITUATIONAL.search(texts[0])
                    and next((weight for tag, weight in rules if tag in tags), 0) > 0):
                pools[kind].append((family, _NUMBER.sub(roll, texts[0])))
    return tuple(pools["Prefix"]), tuple(pools["Suffix"])
