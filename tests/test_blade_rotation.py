"""Impale supply, orbit durability and paid Decay controls."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine.blade_rotation import (CONSUMED_IMMUNITY_SECONDS, DECAY_BUILD_SECONDS, _blade_batch, _orbit_contacts,
                                        alternate_payoffs, decay_rotation)
from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine.rotation_optimizer import WEAPON_OR_SKILL_SWAP_SECONDS


def test_extraction_speed_supply_and_blade_limits():
    main = GroupWitness(1, "", "extractor", speed=4, hit_chance=100, blade_limit=10,
                        impale_extractions_per_hit=2, impale_limit=20)
    primer = GroupWitness(2, "", "primer", hit_chance=50, impale_applications_per_hit=2)
    assert _blade_batch(main, primer, 0) == (0, 0, 0)
    assert _blade_batch(main, primer, 5) == (3, 5, .75)
    assert _blade_batch(main, primer, 30) == (10, 20, 2.5)
    assert _blade_batch(replace(main, hit_chance=50), primer, 4) == (1, 2, .5)
    assert _blade_batch(replace(main, blade_limit=1), primer, 4) == (1, 2, .5)
    assert _blade_batch(replace(main, impale_extractions_per_hit=1), primer, 4) == (4, 4, 1)


def test_generated_alternate_requires_distinct_equipment_and_enabled_group():
    gem = SimpleNamespace(id="source", tags={"attack", "sustained"})
    payoff = SimpleNamespace(id="payoff", weapon_types=[], description="Attack hits inflict Decay")
    gd = SimpleNamespace(gems_by_name={"candidate": payoff})
    group = {"gems": [{"name": "candidate"}]}
    swap = {"slot": "Weapon 1 Swap", "raw": "dagger"}
    spec = {"items": [{"slot": "Weapon 1", "raw": "dagger"}, swap], "skills": [{}, group]}

    def options():
        return list(alternate_payoffs(gd, gem, SimpleNamespace(active_weapon_set=1), spec, dict))

    assert not options()
    swap["raw"] = "sword"
    ((weapon, probe),) = options()
    assert weapon == 2 and probe() == {"weapon": 2, "payoff": 2}
    group["set2"] = False
    assert not options()


def test_orbits_ramp_up_and_expire():
    main = GroupWitness(1, "", "extractor", blade_hits=6, blade_hit_rate=2,
                        blade_limit=8, hit_chance=100, blade_durability_cost_normal=2)
    # Cold start, then two residual cycles before the first blade wears out.
    assert _orbit_contacts(main, 1, 1, .5, False) == pytest.approx((.5 + 2.5 + 4.5) / 3)
    assert _orbit_contacts(main, 1, 1, .5, True) == .5
    assert _orbit_contacts(main, 8, 1, .5, False) <= 8 * 2
    assert _orbit_contacts(main, 1, 8, 8, True) == 3
    assert _orbit_contacts(main, 0, 1, .5, False) == 0


def test_alternate_payoff_requires_legal_weapon_both_swaps_and_ailment_uptime():
    stats = BuildStats.from_dict({"effectiveDPS": 10, "speed": 2, "manaCost": 10, "poisonDPS": 10})
    main = GroupWitness(1, "", "source", speed=2, hit_chance=100, decay_on_hit=30)
    grant = GroupWitness(2, "", "payoff")
    ev = SimpleNamespace(stats=stats, ok=True, active_weapon_set=1, group_witnesses=[main, grant])

    asked = []

    def probe(config, active):
        if active:
            group = replace(grant, weapon_set=2, speed=1, mana_cost=5)
        else:
            asked.append(config.pop("decayConsumed"))
            assert not config
            group = replace(grant, weapon_set=2, average_damage=300, ignite_dps=100,
                            ignite_duration=1, ignite_chance=50, poison_dps=240,
                            poison_duration=2, poison_chance=50, poison_stacks_max=3)
        return SimpleNamespace(stats=stats, ok=True, active_weapon_set=2, group_witnesses=[group])

    # The set-2 witnesses cannot be used on either other set.
    assert decay_rotation(None, ev, main, grant, probe, False, [(3, probe)]) == (stats, "")
    paid, note = decay_rotation(None, ev, main, grant, probe, False, [(2, probe)])
    build = DECAY_BUILD_SECONDS
    cycle = build + 1 + 2 * WEAPON_OR_SKILL_SWAP_SECONDS
    # Two hits a second add 30 Decay each once the immunity is over. The way back to set 1 runs down a part of it.
    lost = CONSUMED_IMMUNITY_SECONDS - WEAPON_OR_SKILL_SWAP_SECONDS
    assert asked[-1] == pytest.approx(60 * (build - lost))
    assert "payoff set 2" in note
    assert paid.poison_dps == pytest.approx(80 / cycle)
    assert paid.effective_dps == pytest.approx(430 / cycle)
    assert paid.effective_mana_drain_per_sec() == pytest.approx((5 + 20 * build) / cycle)
    # The targets of a pack are fresh. They get one setup and are not immune yet.
    paid, note = decay_rotation(None, ev, main, grant, probe, True, [(2, probe)])
    cycle = 2 + 2 * WEAPON_OR_SKILL_SWAP_SECONDS
    assert asked[-1] == 60 and "60 Decay" in note
    assert paid.effective_dps == pytest.approx(430 / cycle)
    assert paid.effective_mana_drain_per_sec() == pytest.approx(25 / cycle)


def test_a_lone_boss_is_immune_once_per_build_and_every_setup_is_paid():
    stats = BuildStats.from_dict({"effectiveDPS": 1, "speed": 4, "manaPerSecondCost": 8})
    main = GroupWitness(1, "", "source", speed=4, hit_chance=100, decay_on_hit=10, blade_hits=6, blade_hit_rate=2,
                        blade_limit=50, impale_limit=20, impale_extractions_per_hit=2)
    primer = GroupWitness(2, "", "primer", speed=1, hit_chance=100, decay_on_hit=10, average_damage=7, mana_cost=30,
                          impale_applications_per_hit=2)
    grant = GroupWitness(3, "", "payoff")
    ev = SimpleNamespace(stats=stats, ok=True, active_weapon_set=1, group_witnesses=[main, primer, grant])
    plain = SimpleNamespace(tags={"attack"}, description="")
    gd = SimpleNamespace(gems_by_name={"primer": plain})
    asked = []

    def probe(config, active):
        if not active:
            asked.append(config["decayConsumed"])
        group = replace(grant, speed=2, average_damage=0 if active else asked[-1])
        return SimpleNamespace(stats=stats, ok=True, active_weapon_set=1, group_witnesses=[group])

    paid, note = decay_rotation(gd, ev, main, grant, probe, False, [])
    # A setup is one use of the primer and one extraction of a quarter second, so twelve of them fit.
    setups, build = 12, 12 * 1.25
    cycle = build + .5
    orbit = setups * _orbit_contacts(main, 1, cycle / setups, .25, False)
    hits = setups * .25 * 2
    immune = CONSUMED_IMMUNITY_SECONDS
    assert asked[-1] == pytest.approx(10 * (orbit * (1 - immune / cycle) + (hits + setups) * (1 - immune / build)))
    assert paid.effective_dps == pytest.approx((asked[-1] + 7 * setups) / cycle)
    assert paid.effective_mana_drain_per_sec() == pytest.approx((30 * setups + 8 * .25 * setups) / cycle)
    # A blast for each setup would waste most of the Decay on an immune boss.
    assert f"every {cycle:.2f}s" in note


def test_added_attack_damage_does_not_cancel_the_decay_payoff():
    """Damage added by a ring gives the explosion a price of its own. The Decay on top is still unpaid."""
    stats = BuildStats.from_dict({"effectiveDPS": 10, "speed": 2, "manaCost": 10})
    main = GroupWitness(1, "", "source", speed=2, hit_chance=100, decay_on_hit=30)
    grant = GroupWitness(2, "", "payoff", average_damage=50)
    ev = SimpleNamespace(stats=stats, ok=True, active_weapon_set=1, group_witnesses=[main, grant])

    def probe(config, active, full=False):
        group = replace(grant, speed=1, average_damage=50 if active else 350, included_in_full_dps=full)
        return SimpleNamespace(stats=stats, ok=True, active_weapon_set=1, group_witnesses=[group])

    paid, note = decay_rotation(None, ev, main, grant, probe, False, [])
    amount = 60 * (DECAY_BUILD_SECONDS - CONSUMED_IMMUNITY_SECONDS)
    assert paid.effective_dps > 10 and f"{amount:.0f} Decay" in note
    counted = lambda config, active: probe(config, active, full=True)
    assert decay_rotation(None, ev, main, grant, counted, False, []) == (stats, ""), "Full DPS already holds it"
