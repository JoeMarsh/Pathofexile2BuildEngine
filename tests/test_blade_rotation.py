"""Impale supply, orbit durability and paid Decay controls."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine.blade_rotation import _blade_batch, _orbit_contacts, alternate_payoffs, decay_rotation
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

    def probe(config, active):
        if active:
            group = replace(grant, weapon_set=2, speed=1, mana_cost=5)
        else:
            assert config == {"decayConsumed": 60}
            group = replace(grant, weapon_set=2, average_damage=300, ignite_dps=100,
                            ignite_duration=1, ignite_chance=50, poison_dps=240,
                            poison_duration=2, poison_chance=50, poison_stacks_max=3)
        return SimpleNamespace(stats=stats, ok=True, active_weapon_set=2, group_witnesses=[group])

    # The set-2 witnesses cannot be used on either other set.
    assert decay_rotation(None, ev, main, grant, probe, False, [(3, probe)]) == (stats, "")
    paid, note = decay_rotation(None, ev, main, grant, probe, False, [(2, probe)])
    cycle = 2 + 2 * WEAPON_OR_SKILL_SWAP_SECONDS
    assert "payoff set 2" in note
    assert paid.poison_dps == pytest.approx(80 / cycle)
    assert paid.effective_dps == pytest.approx(430 / cycle)
    assert paid.effective_mana_drain_per_sec() == pytest.approx(25 / cycle)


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
    assert paid.effective_dps > 10 and "60 Decay" in note
    counted = lambda config, active: probe(config, active, full=True)
    assert decay_rotation(None, ev, main, grant, counted, False, []) == (stats, ""), "Full DPS already holds it"
