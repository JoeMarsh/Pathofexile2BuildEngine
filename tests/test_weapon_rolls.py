import pytest

from poe2_engine.gear import (
    TIER_MODS, _LOCAL_TARGETS, _local_damage_tiers, _weapon_flat_ele_range,
    _weapon_flat_phys_range, _legal_range,
)


@pytest.mark.parametrize("weapon,large", [("Bow", False), ("One Hand Sword", False),
                                          ("Crossbow", True), ("Two Hand Sword", True)])
def test_local_damage_endpoints_share_a_real_tier(weapon, large):
    tiers = _local_damage_tiers()
    if not tiers:
        pytest.skip("Native PoB data required")
    for settings in TIER_MODS.values():
        for element in ("Physical", "Cold", "Fire", "Lightning"):
            lo, hi = (_weapon_flat_phys_range(weapon, settings) if element == "Physical"
                      else _weapon_flat_ele_range(element, weapon, settings))
            assert any(a <= lo <= b and c <= hi <= d for a,b,c,d in tiers[element, large])
            if element != "Physical":
                for raw in _LOCAL_TARGETS[element, large]:
                    assert _legal_range(element, large, raw) == raw


def test_disjoint_tiers_cannot_be_combined(monkeypatch):
    monkeypatch.setattr("poe2_engine.gear._local_damage_tiers",
                        lambda: {("Cold", True): [(3, 5, 6, 10), (20, 23, 30, 33)]})
    assert _legal_range("Cold", True, (4, 30)) == (20, 30)
    assert _legal_range("Cold", True, (4, 7)) == (4, 7)


def test_weapon_mod_families_and_item_level_limits():
    from poe2_engine.affix_witness import explain_explicit
    if not _local_damage_tiers():
        pytest.skip("Native PoB data required")
    tags = {"sword", "two_hand_weapon", "weapon"}
    lines = ["249% increased Physical Damage", "+190 to Accuracy Rating", "Adds 48 to 84 Physical Damage",
             "24% increased Attack Speed", "+5 to Level of all Melee Skills", "Leeches 7.5% of Physical Damage as Life"]
    result = explain_explicit(lines, tags)
    assert result and len({row["family"] for row in result}) == 6
    assert not explain_explicit(lines, tags, item_level=70)
    assert not explain_explicit(lines + ["64% increased Critical Hit Chance"], tags)
    assert not explain_explicit(["Adds 118 to 178 Cold Damage"], tags)
