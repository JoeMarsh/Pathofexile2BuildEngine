from poe2_engine.combat_mechanics import combat_parameters


def test_comet_parameters_keep_zero_and_merge_secondary_stats():
    instances = [
        {"name": "Comet", "stats": {"base_spell_%_chance_to_echo": 0,
                                     "comet_fall_time_ms": 550}},
        {"name": "Comet", "stats": {"range_backflip_conditional_distance": 30},
         "timers": {"cooldown": 0}},
        {"name": "Unregistered", "timers": {"duration": 10}},
    ]
    assert combat_parameters(instances) == {
        "Comet": {"echo": 0, "delay": 550, "jump": 30, "cooldown": 0}
    }


def test_fire_infusion_training_needs_a_compatible_source():
    from poe2_engine.combat_mechanics import fire_infusion_cycle
    from poe2_engine.pob_runtime import GroupWitness

    main = GroupWitness.from_dict(dict(index=1, gemName="Comet", infusionElement="fire",
                                       infusionBaseDps=500, infusionBaseIgnite=0))
    main.own_dps = 1000
    siphon = GroupWitness.from_dict(dict(index=2, gemName="Siphon Elements", siphonFire=7))
    bomb = GroupWitness(index=3, label="Combo", gem_name="Living Bomb", speed=.5,
                        action_rate=4, cooldown=4, mana_cost=100)
    main.shock_chance = 100
    seed = dict(hit=100, threshold=200, threshold_pct=200, duration=15, delay=0)
    def price(single, pool=1000):
        return fire_infusion_cycle(main, [main, siphon, bomb], 1, one_button=single, max_mana=pool, diagnostic=True, seed=seed)
    assert price(True) == (.5, 0)
    assert price(False, 50) == (.5, 0)
    assert price(False) == (.625 / 1.0625, 25)
    seed["duration"] = 3
    assert price(False) == (.5, 0)
    seed["duration"] = 15
    main.infusion_base_ignite = 100
    assert price(True) == (.535, 0)
    # Normal training and export must not price the hypothetical pickups.
    assert fire_infusion_cycle(main, [main, siphon, bomb], 1, one_button=False, max_mana=1000, seed=seed) == (.5, 0)
    from poe2_engine.combat_mechanics import training_verified
    for rule in ("missing", "mana_remnants_boss_collection", "living_bomb_fire_pickup",
                 "siphon_fire_pickup", "ice_bite_linked_freeze_buff", "unbound_cross_ailments",
                 "rupture_cursed_kill_chain", "shield_wall_multi_segment_shotgun"):
        assert not training_verified(rule)
    main.infusion_element = "base"
    assert price(False) == (1, 0)


def test_measured_commands_and_percent_costs():
    from poe2_engine.combat_mechanics import apply_combat_measurements

    data = {"extraSkills": {"Covenant of Beidat": {}}}
    secondary = {"Elemental Conflux": {"Duration": 10.824},
                 "Covenant of Beidat": {"ManaCost": 74, "ManaPercentCost": 20},
                 "Kelari's Malediction command": {"CastRate": 4, "Speed": .5, "ManaCost": 68}}
    apply_combat_measurements(data, secondary, 1000)
    assert data["conflux"] == 10.824
    assert data["extraSkills"]["Covenant of Beidat"]["cost"] == 274
    assert data["extraSkills"]["Beetle Command"] == {"rate": 4, "cost": 68}


def test_live_infusion_payment_replaces_average_throttle_once():
    from dataclasses import dataclass
    from poe2_engine.combat_mechanics import infusion_encounter
    from poe2_engine.verifier import FreezeDutyCycle

    @dataclass
    class Stats:
        mana_cost: float = 75

    original = Stats()
    cycle = FreezeDutyCycle(priced_infusion=True, infusion_mana_per_use=25, mana_throttle_mult=.5)
    live, mult, damage = infusion_encounter(original, cycle, .3, 300)
    assert (live.mana_cost, mult, damage) == (100, .6, 600)
    assert original.mana_cost == 75
    cycle.priced_infusion = False
    assert infusion_encounter(original, cycle, .3, 300) == (original, .3, 300)


def test_a_blood_mage_gets_no_life_from_remnants_without_a_verified_rule(monkeypatch):
    """The simulator paid up to 9.9% of maximum Life per second from numbers without a source."""
    from dataclasses import replace

    from poe2_engine import combat_mechanics
    from poe2_engine.pob_runtime import BuildStats
    from poe2_engine.sim import simulate_boss_encounter
    hits = {f"{kind}_max_hit": 20_000. for kind in ("phys", "fire", "cold", "lightning", "chaos", "min_ele")}
    stats = replace(BuildStats.from_dict({}), life=4000, life_unreserved=4000, total_ehp=60_000, crit_chance=60, speed=3,
                    hit_chance=100, effective_dps=300_000, mana=1000, mana_unreserved=1000, mana_regen=200,
                    life_cost=60, recovery_flasks={}, **hits)  # pays 180 Life a second and has no flask
    fight = lambda mage: simulate_boss_encounter(stats, "ladder_xesht", runs=20, seed=5, has_life_remnants=mage)
    plain = fight(False)
    assert fight(True) == plain
    real = combat_mechanics.training_verified
    monkeypatch.setattr(combat_mechanics, "training_verified", lambda rule: rule == "life_remnants_collection" or real(rule))
    assert fight(True) != plain, "a verified rule reaches the fight"


def test_mana_remnants_need_prior_ailment_and_critical_hit():
    from random import Random
    from poe2_engine.combat_mechanics import ManaRemnantCycle

    rng = Random(1)
    rule = dict(mana=321, period=2000, ailments=[[100, 4]])
    cycle = ManaRemnantCycle(rule, 100)
    assert cycle.paid_hits(1, rng) == 0
    assert cycle.paid_hits(.5, rng) == 0
    assert cycle.paid_hits(.5, rng) == 321
    cycle.advance(1.9)
    assert cycle.paid_hits(1, rng) == 0
    cycle.advance(.1)
    assert cycle.paid_hits(1, rng) == 321
    cycle.advance(5)
    assert cycle.paid_hits(1, rng) == 0
    assert ManaRemnantCycle(rule, 0).paid_hits(10, rng) == 0
    assert ManaRemnantCycle(dict(rule, ailments=[]), 100).paid_hits(10, rng) == 0
