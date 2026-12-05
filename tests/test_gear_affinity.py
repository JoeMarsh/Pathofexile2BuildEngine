"""Regression tests for strict PoE2 rare armour prefix budgets & Spear ascendancy affinity."""

from __future__ import annotations

import re

from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.synergy import compute_skill_ascendancy_affinity


_ARMOUR_PREFIX_PATTERNS = (
    re.compile(r"^\+\d+ to maximum Life$"),
    re.compile(r"^\+\d+ to Evasion Rating$"),
    re.compile(r"^\+\d+ to maximum Energy Shield$"),
    re.compile(r"^\+\d+ to Armour$"),
    re.compile(r"^\d+% increased (Evasion and Energy Shield|Evasion Rating|Energy Shield|Armour)$"),
    re.compile(r"^\+\d+ to Spirit$"),
    re.compile(r"^\d+% increased Movement Speed$"),
    re.compile(r"^Adds \d+ to \d+ Physical Damage to Attacks$"),
)


def _count_armour_prefixes(raw_item: str) -> list[str]:
    mods = [
        line.strip()
        for line in raw_item.splitlines()
        if line.strip()
        and not line.startswith(
            ("Rarity:", "Engine ", "Quality:", "Sockets:", "Rune:", "Implicits:", "Catalyst", "Allocates")
        )
    ]
    # Skip base item name (first remaining line)
    return [m for m in mods[1:] if any(p.match(m) for p in _ARMOUR_PREFIX_PATTERNS)]


def test_rare_armour_slots_respect_poe2_three_prefix_cap() -> None:
    gd = load_game_data(CACHE_DIR, auto_extract=True)

    cases = [
        ("Invoker", "Twister", "life_evasion"),
        ("Invoker", "Ice Strike", "es_hybrid"),
        ("Martial Artist", "Whirling Assault", "es_hybrid"),
        ("Deadeye", "Twister", "life_evasion"),
        ("Blood Mage", "Arc", "es_hybrid"),
        ("Titan", "Sunder", "life_armour"),
        ("Infernalist", "Skeletal Arsonist", "es_hybrid"),
    ]

    for asc, skill, def_prof in cases:
        gem = gd.find_gem(skill)
        gp = synthesize_gear_plan(
            gd,
            gem,
            tier_name="endgame",
            char_level=95,
            ascendancy_name=asc,
            defense_profile_override=def_prof,
        )
        by_slot = {it["slot"]: it["raw"] for it in gp.items}
        for slot in ("Body Armour", "Helmet", "Gloves", "Boots"):
            prefixes = _count_armour_prefixes(by_slot[slot])
            assert len(prefixes) <= 3, f"{asc}::{skill} {slot} has {len(prefixes)} prefixes (>3): {prefixes}"

        # Invoker Lead me through Grace & Hollow Palm chests must NOT stack +Life on top of triple EV/ES prefixes
        if asc in ("Invoker", "Martial Artist"):
            body_prefixes = _count_armour_prefixes(by_slot["Body Armour"])
            assert not any("to maximum Life" in p for p in body_prefixes), f"{asc} Body Armour still has illegal +Life: {body_prefixes}"
            assert not any("to Spirit" in p for p in body_prefixes), f"{asc} Body Armour still has illegal +Spirit: {body_prefixes}"


def test_huntress_spear_affinity_ranks_amazon_and_ritualist() -> None:
    gd = load_game_data(CACHE_DIR, auto_extract=True)

    def _top_ascendancies(skill_name: str, k: int) -> list[str]:
        gem = gd.find_gem(skill_name)
        scored = []
        for cls in gd.classes.values():
            for asc in cls.ascendancies:
                scored.append((compute_skill_ascendancy_affinity(gem, asc, cls, gd), asc.name))
        scored.sort(reverse=True)
        return [name for _, name in scored[:k]]

    twister_top5 = _top_ascendancies("Twister", 5)
    assert "Deadeye" in twister_top5[:4]
    assert "Spirit Walker" in twister_top5[:4]
    assert "Amazon" in twister_top5[:4]
    assert "Ritualist" in twister_top5
    assert "Invoker" not in twister_top5

    ls_top4 = _top_ascendancies("Lightning Spear", 4)
    assert set(ls_top4) == {"Spirit Walker", "Amazon", "Deadeye", "Ritualist"}

    sunder_top5 = _top_ascendancies("Sunder", 5)
    assert sunder_top5[0] == "Titan"
