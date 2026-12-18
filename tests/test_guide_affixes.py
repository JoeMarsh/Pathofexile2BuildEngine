from copy import deepcopy

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.guide_affixes import normalize_guide_affixes


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def repair(gd, raw, level=95):
    spec = dict(level=level, items=[dict(slot="Weapon 2", raw=raw)])
    old = deepcopy(spec)
    result, changes = normalize_guide_affixes(gd, spec)
    assert spec == old
    assert not normalize_guide_affixes(gd, result)[1]
    return result["items"][0]["raw"], changes


def test_combined_armour_and_stun_is_two_prefixes_not_four_suffixes(gd):
    raw = """Rarity: RARE
Engine Shield
Tawhoan Tower Shield
Armour: 1858
Quality: 20
Sockets: S S
Rune: Perfect Iron Rune
Rune: Perfect Iron Rune
Implicits: 2
{enchant}{rune}40% increased Armour, Evasion and Energy Shield
Grants Skill: Raise Shield
+270 to Armour
150% increased Armour
+128 to Stun Threshold
+42% to Fire Resistance
+42% to Cold Resistance
+42% to Lightning Resistance"""
    out, changes = repair(gd, raw)
    assert len(changes) == 1
    assert out.count("Rune: ") == 1 and "Sockets: S\n" in out
    assert "Armour: 1858" not in out and "{rune}" not in out
    assert out.split("Implicits: 1\n")[1] == "Grants Skill: Raise Shield\n" + raw.split("Raise Shield\n")[1]


def test_retain_valid_rage_suffix_and_bind_other_rolls_to_jewel_limits(gd):
    ruby = """Rarity: RARE
Engine Jewel
Ruby
Quality: 0
Implicits: 0
18% increased Armour
15% increased Attack Damage
Gain 1 Rage on Melee Hit
10% increased Life Regeneration rate"""
    spec = dict(level=95, items=[], jewelTemplate=ruby)
    fitted, changes = normalize_guide_affixes(gd, spec)
    assert changes[0]["slot"] == "jewelTemplate"
    assert fitted["jewelTemplate"] == ruby.replace("15%", "12%").replace("10%", "9%")
    assert spec["jewelTemplate"] == ruby


def test_invalid_jewel_moves_to_matching_tradeable_base(gd):
    raw = """Rarity: RARE
Engine Jewel
Sapphire
Implicits: 0
15% increased Attack Damage
15% increased Area Damage
6% increased Attack Speed
15% increased Critical Hit Chance"""
    out, _ = repair(gd, raw)
    assert out.endswith("Emerald\nImplicits: 0\n12% increased Attack Damage\n4% increased Attack Speed")
    imported = raw.replace("Engine Jewel", "Storm Prism")
    assert repair(gd, imported) == (imported, [])


def test_essence_weapon_slot_and_item_level_gate(gd):
    essence = "Gain 20% of Damage as Extra Physical Damage"
    raw = "Rarity: RARE\nEngine Weapon\nFortified Hammer\nImplicits: 0\n" + essence
    assert repair(gd, raw) == (raw, [])
    assert essence not in repair(gd, raw, level=60)[0]
    assert essence not in repair(gd, raw.replace("Fortified Hammer", "Prismatic Ring"))[0]


def test_rare_suffix_limit_and_duplicate_families(gd):
    raw = """Rarity: RARE
Engine Ring
Prismatic Ring
Implicits: 0
+36% to Cold Resistance
+37% to Cold Resistance
+36% to Fire Resistance
+36% to Lightning Resistance
+25% to Chaos Resistance"""
    out, _ = repair(gd, raw)
    assert out.count("Resistance") == 3 and out.count("Cold") == 1
