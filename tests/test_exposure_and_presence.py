"""Exposure as patch 1.0.0 describes it, and an aura that only counts near the boss."""
import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.optimizer import infer_earned_config
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.verifier import witness_earned_config

STAFF = "Rarity: RARE\nTest Staff\nChiming Staff\n--------\nImplicits: 0\n"
FURY_OF_THE_KING = (
    "Rarity: UNIQUE\nFury of the King\nAshbark Talisman\n--------\nImplicits: 2\n"
    "Grants Skill: Level 20 Molten Crash\n"
    "65% increased Flammability Magnitude\n"
    "Adds 546 to 680 Fire Damage\n"
    "Bear Skills Convert 80% of Physical Damage to Fire Damage\n"
    "18% reduced Attack Speed\n"
    "+35 to Strength\n"
    "Skills which require Glory generate 3 Glory every 2 seconds\n"
    "Enemies in your Presence have Exposure\n"
)
LARGER_PRESENCE = (
    "Rarity: RARE\nTest Charm\nStellar Amulet\n--------\nImplicits: 0\n"
    "40% increased Presence Area of Effect\n"
)


@pytest.fixture(scope="module")
def worker():
    instance = PoBWorker()
    yield instance
    instance.close()


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def stats(worker, *gems, items=None, **config):
    result = worker.evaluate_spec(dict(
        classId=11 if items else 1, ascendancyId=0, level=90, nodes=[], mainSocketGroup=1,
        items=items if items is not None else [dict(slot="Weapon 1", raw=STAFF)],
        config=dict(enemyLevel=82, enemyFireResist=0, enemyColdResist=0, enemyLightningResist=0, **config),
        skills=[dict(enabled=True, includeInFullDPS=not i, gems=[dict(name=name, level=20, quality=0, count=1)])
                for i, name in enumerate(gems)]))
    assert result.ok, result.error
    return result.stats


@pytest.mark.parametrize("skill,element", [("Fireball", "Fire"), ("Comet", "Cold"), ("Arc", "Lightning")])
def test_exposure_lowers_resistance_by_30_and_half_of_that_on_a_boss(worker, skill, element):
    source = dict(customMods="Inflict Fire, Cold, and Lightning Exposure on Hit")
    exposed = {f"conditionEnemy{element}Exposure": True}
    for boss, gain in (("None", 1.30), ("Pinnacle", 1.15)):
        plain = stats(worker, skill, enemyIsBoss=boss, **source)
        paid = stats(worker, skill, enemyIsBoss=boss, **source, **exposed)
        assert paid.total_dps / plain.total_dps == pytest.approx(gain, rel=.003), boss


def test_overwhelming_presence_waits_for_the_time_a_boss_spends_in_it(worker):
    ask = dict(enemyIsBoss="Pinnacle", customMods="+500 to Spirit")
    alone, aided = stats(worker, "Arc", **ask), stats(worker, "Arc", "Overwhelming Presence", **ask)
    assert aided.shock_chance == pytest.approx(alone.shock_chance), "24% less threshold, but only within 4 metres"


def test_fury_of_the_king_presence_exposure_requires_boss_inside_presence(worker, gd):
    """Fury of the King exposes enemies in Presence: ranged skills stand outside Presence (no free Exposure),
    while melee skills remain inside Presence and keep the Exposure bonus."""
    fury_items = [dict(slot="Weapon 1", raw=FURY_OF_THE_KING)]
    enlarged_items = [*fury_items, dict(slot="Amulet", raw=LARGER_PRESENCE)]
    swap_only_items = [dict(slot="Weapon 1", raw=STAFF), dict(slot="Weapon 1 Swap", raw=FURY_OF_THE_KING)]

    # Ranged Arc with Fury of the King: bridge detects Presence Exposure, engine places boss outside Presence
    arc_inside = stats(worker, "Arc", items=fury_items, enemyIsBoss="Pinnacle", enemyDistance=35)
    assert arc_inside.presence_exposes is True and arc_inside.presence_radius == 40
    earned_cfg, _ = witness_earned_config({}, gd.find_gem("Arc"), [], [], arc_inside, group_witnesses=[], game_data=gd)
    search_cfg = infer_earned_config({}, gd.find_gem("Arc"), [], eval_stats=arc_inside)
    assert earned_cfg["enemyDistance"] == search_cfg["enemyDistance"] == 41

    arc_outside = stats(worker, "Arc", items=fury_items, enemyIsBoss="Pinnacle", enemyDistance=earned_cfg["enemyDistance"])
    arc_bare = stats(worker, "Arc", items=[dict(slot="Weapon 1", raw=STAFF)], enemyIsBoss="Pinnacle", enemyDistance=35)
    assert arc_outside.presence_exposes is True, "re-evaluation at enemyDistance=41 must keep the flag"
    assert arc_inside.effective_dps > 1.1 * arc_outside.effective_dps
    assert arc_outside.effective_dps == pytest.approx(arc_bare.effective_dps, rel=.01)

    # Enlarged Presence pushes ranged skills past the larger radius too
    arc_large = stats(worker, "Arc", items=enlarged_items, enemyIsBoss="Pinnacle", enemyDistance=35)
    assert arc_large.presence_radius == 47
    large_cfg, _ = witness_earned_config({}, gd.find_gem("Arc"), [], [], arc_large, group_witnesses=[], game_data=gd)
    assert large_cfg["enemyDistance"] == 48
    arc_past_large = stats(worker, "Arc", items=enlarged_items, enemyIsBoss="Pinnacle", enemyDistance=48)
    assert arc_past_large.effective_dps == pytest.approx(arc_bare.effective_dps, rel=.01)

    # Inactive weapon swap does not trigger Presence Exposure
    arc_swap = stats(worker, "Arc", items=swap_only_items, enemyIsBoss="Pinnacle", enemyDistance=35)
    assert arc_swap.presence_exposes is False
    swap_cfg, _ = witness_earned_config({}, gd.find_gem("Arc"), [], [], arc_swap, group_witnesses=[], game_data=gd)
    assert swap_cfg.get("enemyDistance") == 35

    # Melee Maul stays within Presence and keeps Fury of the King's Exposure
    maul_inside = stats(worker, "Maul", items=fury_items, enemyIsBoss="Pinnacle", enemyDistance=10)
    maul_outside = stats(worker, "Maul", items=fury_items, enemyIsBoss="Pinnacle", enemyDistance=41)
    maul_cfg, _ = witness_earned_config({}, gd.find_gem("Maul"), [], [], maul_inside, group_witnesses=[], game_data=gd)
    assert maul_cfg["enemyDistance"] == 10
    assert maul_inside.effective_dps > 1.1 * maul_outside.effective_dps
