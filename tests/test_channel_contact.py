"""Verify channel drain, contact timing and mobility against native skill data."""
from contextlib import closing
from dataclasses import replace

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.melee_cadence import channel_contact
from poe2_engine.pob_runtime import BuildStats, PoBWorker
from poe2_engine.rage import simulate_rage
from poe2_engine.rage_actions import rage_schedule
from poe2_engine.rotation_optimizer import PaidBossRotationMetrics
from poe2_engine.sim import _build_telegraph_dodge_profile


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def test_native_sustained_attack_cost_excludes_inherent_speed_and_upfront_cost():
    def probe(name, weapon, modifier="", *, dual=False, part=1):
        ev = worker.evaluate_spec(dict(
            classId=2, ascendancyId=0, level=90, nodes=[],
            skills=[{"gems": [{"name": name, "level": 20, "quality": 0, "statSet": part}]}],
            items=[{"slot": f"Weapon {i}", "raw": f"Rarity: Normal\n{weapon}"}
                   for i in range(1, 3 if dual else 2)],
            activeWeaponSet=1, mainSocketGroup=1, config={"customMods": modifier}))
        assert ev.ok and ev.main_skill_name == name
        return ev.stats

    with closing(PoBWorker()) as worker:
        sword = "Corroded Longsword"
        base = probe("Cyclone", sword)
        assert base.mana_per_second_cost > 0 and base.moving_skill_speed > 0
        dual = probe("Cyclone", "Shortsword", dual=True)
        assert dual.speed < base.speed
        assert dual.mana_per_second_cost == base.mana_per_second_cost
        local = probe("Cyclone", sword + "\n30% increased Attack Speed")
        assert local.speed > base.speed and local.mana_per_second_cost == base.mana_per_second_cost
        for line in ("20% increased Action Speed", "50% more Cast Speed"):
            assert probe("Cyclone", sword, line).mana_per_second_cost == base.mana_per_second_cost
        faster = probe("Cyclone", sword, "100% increased Attack Speed")
        # Compare after the native bridge serialises fractional per-minute rates.
        assert faster.mana_per_second_cost == pytest.approx(2 * base.mana_per_second_cost, abs=1e-9)
        for part in (1, 2, 3):
            held = probe("Cyclone", "Shortsword", "50% increased Attack Speed", dual=True, part=part)
            assert held.mana_per_second_cost == pytest.approx(73.925, abs=1e-9)
        regular = probe("Oil Barrage", "Changeling Talisman")
        fast = probe("Oil Barrage", "Changeling Talisman", "50% more Attack Speed")
        assert fast.mana_cost == regular.mana_cost > 0
        # The ordinary barrage pays once for each group of Projectiles, and faster attacks fire more groups.
        assert fast.mana_per_second_cost == pytest.approx(1.5 * regular.mana_per_second_cost) and regular.mana_per_second_cost > 0
        paid = probe("Oil Barrage", "Changeling Talisman",
                     "Skills Cost Life instead of Mana\n50% more Attack Speed")
        assert paid.life_cost == regular.mana_cost
        assert paid.life_per_second_cost == fast.mana_per_second_cost
        assert paid.mana_cost == paid.mana_per_second_cost == 0


def test_channel_pays_once_and_stops_at_funded_contact(gd):
    st = BuildStats.from_dict(dict(speed=4, manaUnreserved=100, mana=150, manaRegen=10,
                                   manaPerSecondCost=60, hitChance=100, rageOnHit=2, rageCost=10))
    assert channel_contact(st) == 2
    assert channel_contact(st, pack=True) == 1
    assert channel_contact(replace(st, blood_magic=True)) == 4
    assert channel_contact(replace(st, mana_leech_rate=60), seconds=8) == 8
    schedule = rage_schedule(gd.find_gem("Cyclone"), st, [], gd,
                             paid=PaidBossRotationMetrics(mana_throttle_mult=0.25))
    action, = schedule.actions
    assert action.duration == 8 and action.cost == 10
    assert [h.offset for h in action.hits] == [i / 4 for i in range(1, 9)]
    # Eight contacts in two seconds grant four times. The six seconds of
    # recovery following the hold drain the remaining Rage before restarting.
    trace = simulate_rage(schedule.rules, schedule.actions, initial=10, seconds=16)
    assert trace.actions[0].uses == 2 and trace.actions[0].eligible == 0.5
    assert trace.spend_per_second * 16 == 10
    assert trace.loss_per_second * 16 == 16


def test_mobile_channel_keeps_melee_exposure_and_uses_its_own_movement_speed(gd):
    gem = gd.find_gem("Cyclone")
    st = BuildStats.from_dict(dict(speed=4, moveSpeedMod=1.5, movingSkillSpeed=0.8))
    mobile = _build_telegraph_dodge_profile(st, gem)
    stationary = _build_telegraph_dodge_profile(replace(st, moving_skill_speed=0), gem)
    moving_melee = _build_telegraph_dodge_profile(replace(st, move_speed_mod=0.8),
                                                  replace(gem, tags=frozenset({"melee"})))
    assert mobile == moving_melee
    assert mobile[1] < stationary[1]
    assert _build_telegraph_dodge_profile(st, gd.find_gem("Snipe"))[1] == stationary[1]
