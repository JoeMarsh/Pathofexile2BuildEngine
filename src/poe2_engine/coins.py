"""Lines of Prospero's Coins that need nothing but the coin, for the tuning of an Assassin.

Ranges are those of the 1.0.1 client (Mods `AssassinCoin...`). Lines with a condition are left out: Point Blank and Far
Shot (distance), Threads of Chaos (ailments on the enemy), lines about Shades, Herald uptime, Charges or stunned enemies.
Whether two coins may carry the same named suffix is not known, so the tuning never offers one twice.
"""
from __future__ import annotations

import re

SLOTS = ("Prospero's Coin 1", "Prospero's Coin 2")
PREFIXES = (
    ("{}% increased Global Armour, Evasion and Energy Shield", 14, 25), ("{}% increased maximum Energy Shield", 18, 30),
    ("{}% increased maximum Life", 4, 7), ("{}% increased Attack Damage", 18, 30), ("{}% increased Elemental Damage", 18, 30),
    ("{}% increased Global Physical Damage", 18, 30), ("{}% increased Chaos Damage", 19, 31),
    ("{}% increased Damage with Hits against Rare and Unique Enemies", 20, 30), ("{}% increased Critical Hit Chance", 10, 20),
    ("{}% increased Critical Damage Bonus", 18, 28), ("{}% increased Magnitude of Ailments you inflict", 14, 25),
    ("Gain {}% of Damage as Extra Fire Damage", 5, 8), ("Gain {}% of Damage as Extra Cold Damage", 5, 8),
    ("Gain {}% of Damage as Extra Lightning Damage", 5, 8), ("{}% increased Mana Cost Efficiency", 14, 20),
    ("{}% increased Mana Regeneration Rate", 13, 19),
)
SUFFIXES = (
    ("+1 to Level of all Skills with a Strength requirement", 1, 1), ("+1 to Level of all Skills with a Dexterity requirement", 1, 1),
    ("+1 to Level of all Skills with an Intelligence requirement", 1, 1), ("+{}% to Quality of all Skills", 8, 10),
    ("Physical Damage with Hits is Lucky", 1, 1), ("{}% increased Elemental Damage", 40, 45),
    ("Gain {}% of Damage as Extra Lightning Damage", 12, 15), ("Gain {}% of Damage as Extra Cold Damage", 12, 15),
    ("Gain {}% of Physical Damage as Extra Damage of a random Element", 15, 18),
    ("Maximum base Critical Hit Chance for Spells is 15%\n+{}% to Spell Critical Hit Chance", 2.5, 3.5),
    ("{}% increased bonuses gained from Equipped Rings and Amulets", 10, 12), ("{}% increased maximum Life", 10, 12),
    ("{}% of Damage is taken from Mana before Life", 30, 40), ("{}% of Physical Damage taken as Chaos Damage", 8, 10),
    ("{}% additional Physical Damage Reduction", 5, 5),
    ("{}% of Evasion Rating also grants Elemental Damage reduction", 25, 30), ("{}% increased Cooldown Recovery Rate", 25, 30),
)


def _filled(side, share):
    """The lines with a roll that lies `share` of the way up their range."""
    out = []
    for text, low, high in side:
        roll = low + share * (high - low)
        out.append(text.format(round(roll, 2) if isinstance(low, float) else int(roll)))
    return out


def family(line: str) -> str:
    return re.sub(r"\d+(?:\.\d+)?", "#", line.strip().casefold())


def variants(items, share: float):
    """(slot, old line, new line, raw text) for every single change to a coin that is worn. A coin has one of each side."""
    worn = {i["slot"]: i["raw"].strip().split("\n") for i in items if i["slot"] in SLOTS}
    parts = {}
    for slot, lines in worn.items():
        at = next((k + 1 for k, line in enumerate(lines) if line.startswith("Implicits:")), None)
        if at is not None and len(lines) > at + 1:
            parts[slot] = lines[:at], lines[at], "\n".join(lines[at + 1:])
    used = [{family(part[side]) for part in parts.values()} for side in (1, 2)]
    pools = _filled(PREFIXES, share), _filled(SUFFIXES, share)
    for slot, (head, prefix, suffix) in parts.items():
        for new in pools[0]:
            if family(new) not in used[0]:
                yield slot, prefix, new, "\n".join([*head, new, suffix])
        for new in pools[1]:
            if family(new) not in used[1]:
                yield slot, suffix, new, "\n".join([*head, prefix, new])
