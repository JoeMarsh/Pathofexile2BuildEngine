from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine.melee_cadence import paid_blood_loss, sustained_attack
from poe2_engine.pob_runtime import BuildStats, GroupWitness


def test_blood_loss_requires_paid_active_consumer_and_hit_supply():
    st = BuildStats.from_dict(dict(effectiveDPS=100, totalDPS=100, speed=2, lifePerSecondCost=5,
                                   bloodLossHitDPS=20, bloodLossConsumeLeech=0.1, bloodLossKillLeech=1))
    w = GroupWitness.from_dict(dict(index=2, gemName="Consumer", weaponSet=1, speed=0.5, actionRate=1,
                                    bloodLossConsumed=1, bloodLossAsLifeLoss=0.5, bloodLossRateLimit=0.1,
                                    averageDamage=120, hitChance=50, lifeCost=10))
    assert paid_blood_loss(st, [w], 2) == (st, "")
    assert paid_blood_loss(st, [replace(w, trigger_rate=1)], 1) == (st, "")
    assert paid_blood_loss(st, [replace(w, hit_chance=0)], 1) == (st, "")
    assert not paid_blood_loss(replace(st, blood_loss_hit_dps=0), [w], 1)[1]
    paid, note = paid_blood_loss(st, [w], 1)
    assert "40 Blood Loss" in note
    assert paid.effective_dps == pytest.approx((400 + 120 + 20) / 5)
    assert paid.life_leech_rate == pytest.approx(4 / 5)
    assert paid.effective_life_drain_per_sec() == pytest.approx(30 / 5)

    # The consumer's instant recovery adds to the main skill's recovery.
    # The smaller ongoing instance cannot stack with that main leech.
    consumer = replace(w, blood_loss_consume_leech=0.2, blood_loss_instant_leech=0.1,
                       blood_loss_leech_duration=10)
    active, _ = paid_blood_loss(replace(st, life_leech_rate=2), [consumer], 1)
    assert active.life_leech_rate == pytest.approx(2 * 4 / 5 + 4 / 5)
    blocked = replace(consumer, blood_loss_consume_leech=0, blood_loss_instant_leech=0)
    assert paid_blood_loss(st, [blocked], 1)[0].life_leech_rate == 0


def test_final_pulses_use_one_window_and_single_bleed():
    main = BuildStats.from_dict(dict(effectiveDPS=100, totalDPS=100, speed=2, finalComboPart=2))
    gem = SimpleNamespace(tags=["strike"])
    fin = replace(main, total_dps=40, pulse_seconds=0.25, bleed_duration=0.75, bleed_dps=200, hit_chance=100)

    def evaluate(part, cfg):
        assert part == 2 and not cfg
        return fin

    actual, _ = sustained_attack(main, gem, [], evaluate)
    # Three stabs of 50 plus two finishing pulses of 20 over 1.5s, half bleed uptime.
    assert actual.effective_dps == pytest.approx(190 / 1.5 + 100)
    ready, _ = sustained_attack(fin, gem, [], lambda part, config: main if part == 1 else None)
    assert ready.effective_dps == pytest.approx(380)
    assert sustained_attack(main, gem, [], lambda *args: main) == (main, "")


def test_dual_strikes_count_five_hands_and_one_target_life_adjustment():
    main = BuildStats.from_dict(dict(effectiveDPS=9999, combinedDPS=9999, totalDPS=200, speed=2,
                                     totalDotDPS=30, finalComboPart=2, equippedWeapon1Type="Sword",
                                     equippedWeapon2Type="Sword", cullMultiplier=1.1, reservationDpsMultiplier=1.2))
    fin = replace(main, total_dps=40, pulse_seconds=0.25, total_dot_dps=60)
    actual, _ = sustained_attack(main, SimpleNamespace(tags=["strike"]), [], lambda *args: fin)
    # The first strike uses one hand. Both the second and third use two.
    assert actual.effective_dps == pytest.approx((290 / 1.5 + 40) * 1.1 * 1.2)
    assert actual.total_dot_dps == 40
    assert main.effective_dps == 9999


def test_channel_pays_to_reach_momentum_threshold():
    st = BuildStats.from_dict(dict(effectiveDPS=100, speed=3, movingSkillSpeed=1, skillFlags={"channel": True}))
    gem = SimpleNamespace(tags=["melee"])
    support = SimpleNamespace(name="Momentum")

    def evaluate(part, cfg):
        assert part is None and cfg == {"momentumDamage": True}
        return replace(st, effective_dps=140)

    boss, _ = sustained_attack(st, gem, [support], evaluate)
    clear, _ = sustained_attack(st, gem, [support], evaluate, pack=True)
    assert 100 < clear.effective_dps < boss.effective_dps < 140
    assert sustained_attack(st, gem, [], None) == (st, "")
    stationary = replace(st, moving_skill_speed=0)
    assert sustained_attack(stationary, gem, [support], None) == (stationary, "")
