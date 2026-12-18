"""Fit engine-generated guide rares to the preview's actual modifier tables.

Leave imported and unique items alone. The generated rares use plain numeric
explicit lines. Their jewellery catalysts and implicit properties remain in
the header and PoB applies those effects when rebuilding each item.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from functools import lru_cache
import re

from .config import POB_SRC
from .progression_gear import _NUMBER


_MOD = re.compile(
    r'\["([^"]+)"\] = \{ type = "(Prefix|Suffix)", affix = "[^"]*", '
    r'((?:"[^"]+", )+)statOrder = \{[^}]*\}, level = (\d+), group = "([^"]+)", '
    r'weightKey = \{([^}]*)\}, weightVal = \{([^}]*)\}'
)


def _key(text):
    return _NUMBER.sub("#", text).casefold()


@lru_cache(maxsize=2)
def _catalog(jewel):
    path = POB_SRC / "Data"
    essences = defaultdict(set)
    if not jewel:
        for base_type, mod in re.findall(r'\["([^"]+)"\] = "(Essence[^"]+)"',
                                        (path / "Essence.lua").read_text(encoding="utf-8")):
            essences[mod].add(base_type)
    rows = defaultdict(list)
    data = (path / ("ModJewel.lua" if jewel else "ModItem.lua")).read_text(encoding="utf-8")
    for mod, kind, texts, level, family, tags, weights in _MOD.findall(data):
        lines = tuple(re.findall(r'"([^"]+)"', texts))
        rules = tuple(zip(re.findall(r'"([^"]+)"', tags), map(int, re.findall(r"\d+", weights))))
        rows[_key(lines[0])].append((int(level), kind, family, lines, rules, essences.get(mod, ())))
    return rows


def _tiers(line, base, level, jewel, size=1):
    tags = set(base["tags"]) | {"default"}
    for required, kind, family, lines, rules, essences in _catalog(jewel).get(_key(line), ()):
        if required > level or len(lines) != size:
            continue
        if next((v for k, v in rules if k in tags), 0) or base["type"] in essences:
            yield kind, family, lines


def _fit(text, target):
    values = iter(float(m[0]) for m in _NUMBER.finditer(target))
    error = 0.

    def clamp(m):
        nonlocal error
        desired = next(values)
        value = min(float(m[2] or m[3]), max(float(m[1] or m[3]), desired))
        value = round(value, 1 if "." in m[0] else 0)
        error += abs(desired - value)
        return f"{value:g}"

    result = _NUMBER.sub(clamp, text)
    return error, result


def _hybrid(first, second, base, level):
    """Prove a combined single + hybrid roll before counting the second line.

    PoB can export two '% increased Armour' prefixes as one sum, followed
    by the linked stun threshold. The latter is then part of the prefix.
    """
    if len(_NUMBER.findall(first)) != 1 or "." in _NUMBER.search(first)[0]:
        return
    best = None
    for kind, family, (a, b) in _tiers(first, base, level, False, 2):
        if _key(b) != _key(second):
            continue
        err, linked = _fit(b, second)
        roll = _NUMBER.search(a)
        wanted = int(_NUMBER.search(first)[0])
        for other, single, (text,) in _tiers(first, base, level, False):
            if other != kind or single == family:
                continue
            pure = _NUMBER.search(text)
            lo = float(roll[1] or roll[3]) + float(pure[1] or pure[3])
            hi = float(roll[2] or roll[3]) + float(pure[2] or pure[3])
            value = max(lo, min(wanted, hi))
            choice = (err + abs(wanted-value), kind, (family, single),
                      _NUMBER.sub(f"{value:g}", first), linked)
            if best is None or choice < best:
                best = choice
    return best


def _explicit(lines, base, level, jewel):
    result, groups, counts = [], set(), Counter()
    limit = 2 if jewel else 3
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not jewel and i < len(lines):
            hybrid = _hybrid(line, lines[i], base, level)
            if hybrid:
                _, kind, families, main, linked = hybrid
                if counts[kind] + 2 <= limit and groups.isdisjoint(families):
                    result.extend((main, linked))
                    groups.update(families)
                    counts[kind] += 2
                    i += 1
                    continue
        fits = [(*_fit(text, line), kind, family)
                for kind, family, (text,) in _tiers(line, base, level, jewel)
                if family not in groups and counts[kind] < limit]
        if fits:
            _, fitted, kind, family = min(fits)
            counts[kind] += 1
            groups.add(family)
            result.append(fitted)
    return result


def _normalise(raw, bases, level):
    if not raw.startswith("Rarity: RARE\nEngine "):
        return raw
    lines = raw.splitlines()
    base = bases.get(lines[2])
    start = next((i for i, line in enumerate(lines) if line.startswith("Implicits: ")), None)
    if not base or start is None:
        return raw
    end = start + 1 + int(lines[start].split(":")[1])
    jewel = "jewel" in base["tags"]
    explicit = _explicit(lines[end:], base, level, jewel)
    header, implicits = lines[:start], lines[start+1:end]
    if jewel:
        # Select a normal base that can actually roll the most requested lines.
        for other in bases.values():
            if ("not_for_sale" in other["tags"] or
                    not {"strjewel", "intjewel", "dexjewel"}.intersection(other["tags"])):
                continue
            fitted = _explicit(lines[end:], other, level, True)
            if len(fitted) > len(explicit):
                header[2], explicit = other["name"], fitted
    runes = [x for x in header if x.startswith("Rune: ")]
    tags = base["tags"]
    # Ordinary Artificer's Orb sockets. Never assume a corruption or special
    # socket modifier on a generated rare. PoB rebuilds effects from Rune:.
    cap = 2 if "body_armour" in tags or "two_hand_weapon" in tags else 1
    if len(runes) > cap:
        header = [x for x in header if not x.startswith(("Rune:", "Sockets:"))]
        header.extend(["Sockets: " + " ".join(["S"] * cap), *runes[:cap]])
        implicits = [x for x in implicits if "{rune}" not in x]
    if header == lines[:start] and explicit == lines[end:]:
        return raw
    header = [x for x in header if not x.startswith(("Armour:", "Energy Shield:", "Evasion:", "LevelReq:"))]
    return "\n".join([*header, f"Implicits: {len(implicits)}", *implicits, *explicit])


def normalize_guide_affixes(gd, spec, *, item_level=82):
    """Return a fresh spec and the original and revised raw items by slot."""
    updated = deepcopy(spec)
    bases = {b["name"]: b for b in gd.bases if not b.get("hidden")}
    changes = []

    def repair(slot, raw):
        adjusted = _normalise(raw, bases, min(item_level, updated["level"]))
        if adjusted != raw:
            changes.append(dict(slot=slot, before=raw, after=adjusted))
        return adjusted

    for item in updated["items"]:
        item["raw"] = repair(item["slot"], item["raw"])
    if updated.get("jewelTemplate"):
        updated["jewelTemplate"] = repair("jewelTemplate", updated["jewelTemplate"])
    return updated, changes
