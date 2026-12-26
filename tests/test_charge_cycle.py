from dataclasses import replace

import pytest

from poe2_engine.charge_cycle import cycle, encounter_stats, independent_source, pack_stats, rage_loss_at, strike_times
from poe2_engine.pob_runtime import BuildStats, GroupWitness


def stats(**changes):
    original = replace(BuildStats.from_dict({}), life=1000, life_regen=100, mana_unreserved=200,
                       mana_regen=20, speed=6, hit_chance=100, average_burst_hits=12,
                       removable_frenzy=3, frenzy_duration=10)
    return replace(original, **changes)


def source(**changes):
    original = GroupWitness(index=2, label="", gem_name="Generator", weapon_set=3, speed=2,
                            hit_chance=100, counts_as_consuming_parried=True, applies_parried_on_hit=True,
                            frenzy_on_parried_consumption=3)
    return replace(original, **changes)


def test_the_pair_earns_nothing_without_a_verified_rule(monkeypatch):
    from poe2_engine import official_credit
    monkeypatch.setattr(official_credit, "allowed", lambda *a, **k: False)
    assert independent_source([source()]) is None


def test_trigger_requires_an_independent_contact():
    assert independent_source([source()]) == source()
    for change in (dict(hit_chance=0), dict(speed=0), dict(trigger_rate=1),
                   dict(counts_as_consuming_parried=False), dict(applies_parried_on_hit=False), dict(is_minion=True),
                   dict(label="Clear"), dict(frenzy_on_parried_consumption=0)):
        assert independent_source([source(**change)]) is None


def test_setup_critical_buff_uses_only_unexpired_opportunities():
    from poe2_engine.charge_cycle import trigger_share
    assert trigger_share(10, 5, 4, [.5, 1, 5]) == pytest.approx((.19 + .1 + 0) / 3)
    assert trigger_share(100, 5, 4, [4.9, 5]) == .5
    assert trigger_share(0, 5, 3, [.5]) == 0
    assert trigger_share(7.45, 5, 3.637, [1]) == pytest.approx(1 - .9255**2)


def test_pay_once_per_burst_and_account_for_misses_and_both_swaps():
    build = stats(life_cost=100, rage_life_loss_on_use=60, mana_cost=10)
    paid = cycle(build, source(hit_chance=50, life_cost=10, mana_cost=5), .18)
    assert not paid.error
    assert (paid.uses, paid.setup, paid.attack, paid.swap) == (1, 1, 2, .36)
    assert paid.period == pytest.approx(3.36)
    assert (paid.life, paid.mana) == (180, 20)
    assert cycle(build, source(weapon_set=1), .18).swap == 0
    assert cycle(build, source(frenzy_on_parried_consumption=1, speed=.1), .18).error == "charge_expiry"
    assert cycle(build, source(), .18).setup == .5


@pytest.fixture(autouse=True)
def no_pause(request, monkeypatch):
    """The arithmetic below is easier to follow without the pause that a refill costs in a boss fight."""
    if "filmed_pause" not in request.node.name:
        monkeypatch.setattr("poe2_engine.charge_cycle.REFILL_PAUSE", 0.)


def test_a_refill_on_a_boss_costs_the_filmed_pause(monkeypatch):
    from poe2_engine import charge_cycle

    def periods():
        build, pair = stats(life_regen=1e6, mana_regen=1e6), source()
        lances = stats(speed=2., average_burst_hits=1, frenzy_capacity=3, effective_dps=1e5, mana_regen=1e6)
        return (cycle(build, pair, 0.).period, charge_cycle.single_cycle(lances, pair, 0., 0., lance()).period,
                pack_stats(build, pair, 0.).use_setup_seconds)

    slow = periods()
    monkeypatch.setattr(charge_cycle, "REFILL_PAUSE", 0.)
    fast = periods()
    assert [round(a - b, 6) for a, b in zip(slow, fast)] == [.9, .9, 0], "packs count their refills in the simulator"


def test_sustainable_period_and_transfer_into_encounter():
    build = stats(life_cost=300, life_regen=30, mana_cost=40)
    paid = cycle(build, source(), .18)
    assert paid.period == pytest.approx(10)
    sim = encounter_stats(build, vars(paid), 500)
    assert sim.effective_life_drain_per_sec() == pytest.approx(30)
    assert sim.effective_mana_drain_per_sec() == pytest.approx(4)
    assert cycle(replace(build, life_regen=0), source(), .18).error == "unsustainable_life"
    assert cycle(replace(build, life_cost=1000), source(), .18).error == "opening_life"


def test_leech_tail_and_burst_startup():
    build = stats(life_cost=100, life_regen=0, speed=2, average_burst_hits=1)
    main = source(recovery={"LifeUnreserved": 1000, "LifeLeechDuration": 1., "LifeLeechAmountPerHit": 100.})
    paid = cycle(build, source(), .18, main=main)
    assert not paid.error
    assert paid.period == pytest.approx(.5 + .36 + .5 + 1)
    assert cycle(replace(build, hit_chance=90), source(), .18, main=main).error == "unsustainable_life"
    assert strike_times(stats(burst_more_speed=100), 4, 2) == (3, 4)


def test_a_use_costs_the_same_on_a_pack_as_on_a_boss():
    from poe2_engine.charge_cycle import pack_stats
    build = stats(life_cost=100, rage_life_loss_on_use=60, mana_cost=10, life_per_second_cost=100, mana_per_second_cost=5)
    pair = source(hit_chance=50, life_cost=10, mana_cost=5)
    boss, pack = cycle(build, pair, .18), pack_stats(build, pair, .18)
    assert pack.use_setup_seconds == pytest.approx(boss.setup + boss.swap)
    assert (pack.life_cost, pack.mana_cost) == (boss.life, boss.mana) == (180, 20)
    assert pack.life_per_second_cost == pack.mana_per_second_cost == 0, "no payment counts twice"
    for change, other in ((dict(removable_frenzy=0), {}), (dict(life=180), {}), (dict(mana_unreserved=19), {}),
                          ({}, dict(hit_chance=0)), ({}, dict(speed=.05)), (dict(eternal_life=True, energy_shield=1), {})):
        assert pack_stats(replace(build, **change), replace(pair, **other), .18) is None


def test_the_simulator_pays_the_setup_before_every_use_on_a_pack(gd):
    from poe2_engine.sim import MAP_PROFILES, _uses_on_pack, simulate_map_run
    safe = dict(phys_max_hit=1e6, min_ele_max_hit=1e6, fire_res=75, cold_res=75, lightning_res=75, chaos_res=60)
    burst = stats(speed=10, average_burst_hits=10, effective_dps=5e6, total_dps=5e6, life=1e6, **safe)
    assert [_uses_on_pack(t, .3, burst) for t in (.3, 1.2, 1.3, 2.2, 2.3)] == [1, 1, 2, 2, 3]
    packs = MAP_PROFILES["waystone_t10"].num_packs

    def seconds(**change):
        return simulate_map_run(replace(burst, **change), main_gem=gd.find_gem("Eviscerate"), profile="waystone_t10",
                                runs=40, seed=3).pack_clear_seconds
    assert seconds(use_setup_seconds=.5) - seconds() == pytest.approx(.5 * packs, rel=.02), "one use kills a pack"
    weak = dict(effective_dps=4e4, total_dps=4e4)
    assert seconds(use_setup_seconds=.5, **weak) - seconds(**weak) > 2 * .5 * packs, "a weak one needs several"


def pack_options(gd, monkeypatch, skill, groups, earned, supports=()):
    """What the maps may choose between, and the settings that each skill was priced with."""
    from types import SimpleNamespace as NS
    from poe2_engine import optimizer, trainer
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.pob_runtime import EvaluationResult
    from poe2_engine.rotation_optimizer import optimize_clear_rotation
    asked, options = {}, []

    def evaluate(spec):
        asked.setdefault(spec["skills"][0]["gems"][0]["name"], spec["config"])
        return EvaluationResult(True, 95, "", "", "", 0, 0, stats(
            effective_dps=1e6, removable_frenzy=spec["config"].get("overrideFrenzyCharges", 0), life_cost=100,
            frenzy_capacity=3))
    monkeypatch.setattr(optimizer, "_build_spec_dict", lambda cls, asc, level, main, supports, *a, **k: {
        "skills": [{"gems": [{"name": main.name}]}], "config": a[6]})
    monkeypatch.setattr(trainer, "sync_main_skill_stat_set", lambda *a, **k: None)
    monkeypatch.setattr("poe2_engine.melee_cadence.spec_attack", lambda worker, spec, ev, *a, **k: (ev, None))
    optimize_clear_rotation(
        NS(evaluate_spec=evaluate, score_supports=lambda **_: {}), gd, None, None, BUDGET_TIERS["endgame"],
        gd.find_gem(skill), list(supports), [], NS(offense_profile=""),
        NS(main_nodes=[1], weapon_set1_nodes=[], weapon_set2_nodes=[], ascendancy_nodes=[], attribute_choices={},
           ws2_evaluation=None, evaluation=NS(group_witnesses=groups)), earned, options=options)
    return options, asked


@pytest.mark.parametrize("skill, flag, paid", [
    ("Eviscerate", "useFrenzyCharges", True), ("Eviscerate", "useFrenzyCharges", False), ("Spiral Volley", "useFrenzyCharges", True),
    ("Spiral Volley", "useFrenzyCharges", False), ("Glacial Lance", "useFrenzyCharges", False), ("Flame Breath", "usePowerCharges", False),
    ("Ancestral Cry", "useEnduranceCharges", False), ("Tempest Flurry", "useFrenzyCharges", None)])
def test_a_skill_that_spends_charges_needs_a_counted_source_on_packs(gd, monkeypatch, skill, flag, paid):
    from poe2_engine.trainer import _pack_pair
    pair = source(gem_name="Engage", life_cost=20)
    earned = {flag: True, **({"overrideFrenzyCharges": 3} if paid else {})}
    options, asked = pack_options(gd, monkeypatch, skill, [pair] if paid else [], earned)
    alone = next((ev.stats for gem, ev, _ in options if gem is None), None)
    other = [cfg for name, cfg in asked.items() if name != skill]
    if paid:
        assert asked[skill][flag] and asked[skill]["overrideFrenzyCharges"] == 3
        assert (alone.use_setup_seconds, alone.life_cost) == (.5, 120), "one Engage before every use"
        assert other and not any(flag in cfg or "overrideFrenzyCharges" in cfg for cfg in other), "they are for this skill"
    elif paid is None:
        assert asked[skill][flag] and alone.use_setup_seconds == 0, "a skill that spends none keeps what the build earns"
    else:
        assert flag not in asked[skill]
        assert alone is None if skill == "Eviscerate" else alone.effective_dps == 1e6 and alone.use_setup_seconds == 0
    # The pair is priced with the charges of the boss fight.
    boss = object()
    assert _pack_pair(gd, gd.find_gem(skill), {"config": earned}, boss) is (boss if paid is None else None)


@pytest.mark.parametrize("skill, holds_exp", [("Glacial Lance", False), ("Spiral Volley", False), ("Fragmentation Rounds", True)])
def test_combat_frenzy_never_fills_a_skill_that_takes_the_charges(gd, monkeypatch, skill, holds_exp):
    from poe2_engine import official_credit
    from poe2_engine.optimizer import infer_earned_config
    from poe2_engine.verifier import witness_earned_config
    gem, buff = gd.find_gem(skill), [gd.find_gem("Combat Frenzy")]
    build = stats(speed=2., average_burst_hits=1, frenzy_capacity=3, pin_buildup_avg=50.)
    # Official mode: combat_frenzy_supply is unverified, so BOTH consuming and non-consuming skills get 0 credit.
    witnessed, _ = witness_earned_config({}, gem, buff, [], build, group_witnesses=[], game_data=gd)
    for earned in (infer_earned_config({}, gem, buff, [], build), witnessed):
        assert not earned.get("useFrenzyCharges"), "official mode grants 0 unverified Combat Frenzy credit"
    # Positive control: only when experimental combat_frenzy_supply is explicitly enabled may non-consuming skills hold charges.
    real_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit,
        "allowed",
        lambda rule, *a, **k: rule == "combat_frenzy_supply" or real_allowed(rule, *a, **k),
    )
    witnessed_exp, _ = witness_earned_config({}, gem, buff, [], build, group_witnesses=[], game_data=gd)
    for earned in (infer_earned_config({}, gem, buff, [], build), witnessed_exp):
        assert bool(earned.get("useFrenzyCharges")) == holds_exp
    if holds_exp:
        ferocity, _ = witness_earned_config({}, gem, buff, [], build, group_witnesses=[], game_data=gd,
                                            supports=[gd.find_gem("Ferocity")])
        assert not ferocity.get("useFrenzyCharges"), "the support takes them instead"


def test_a_found_charge_pays_for_one_use_per_freeze_and_cooldown(gd, monkeypatch):
    from poe2_engine import official_credit
    from poe2_engine.charge_cycle import found_charge_gain
    from poe2_engine.combat_mechanics import freeze_interval
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle, with_all_parts
    lance, build = gd.find_gem("Glacial Lance"), stats(speed=2., average_burst_hits=1, effective_dps=1e5, mana_regen=1000)
    main = GroupWitness(index=1, label="Main", gem_name="Glacial Lance", speed=2., average_damage=5e4,
                        charged_part_damage=15e4, frenzy_cooldown=6., freeze_buildup_per_use=30.)
    assert found_charge_gain(main, 2., 0.) == 1, "nothing while the rule is unverified"

    def paid():
        cycle_ = evaluate_paid_boss_cycle(lance, [], build, [main], gd)
        return with_all_parts(build, lance, [main], cycle_.duty_cycle_mult)
    plain = paid()
    monkeypatch.setattr(official_credit, "allowed", lambda rule, *a, **k: rule == "combat_frenzy_supply")
    assert found_charge_gain(main, 2., 0.) == pytest.approx(1 + 2 / 12), "one of twelve uses does three times the damage"
    assert found_charge_gain(main, 2., 12.) == pytest.approx(1 + 2 / 24), "Freezes are rarer than the cooldown"
    assert found_charge_gain(main, .1, 0.) == 3, "never more than every use"
    for weak in (dict(frenzy_cooldown=0.), dict(charged_part_damage=0.), dict(charged_part_damage=4e4)):
        assert found_charge_gain(replace(main, **weak), 2., 0.) == 1
    counted = paid()
    ratio = counted[0].effective_dps * counted[1] / (plain[0].effective_dps * plain[1])
    assert ratio == pytest.approx(1 + 2 / (2 * freeze_interval(60.)), rel=.02) and freeze_interval(60.) > 6


def lance(**changes):
    return replace(GroupWitness(index=1, label="Main", gem_name="Glacial Lance", speed=2., average_damage=5e4,
                                charged_part_damage=15e4), **changes)


def test_one_engage_pays_for_three_charged_lances(gd, monkeypatch):
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle, with_all_parts
    skill, pair = gd.find_gem("Glacial Lance"), source(gem_name="Engage", mana_cost=60, life_cost=9)
    build = stats(speed=2., average_burst_hits=1, frenzy_capacity=3, effective_dps=1e5, mana_cost=40, life_cost=10,
                  removable_frenzy=0, mana_regen=1000)

    def paid(groups, st=build, **options):
        return evaluate_paid_boss_cycle(skill, options.pop("supports", []), st, groups, gd, **options)
    both = paid([lance(), pair])
    plan, busy = both.charge_cycle, 1 - both.utility_overhead_frac
    assert (plan.uses, plan.charges, plan.gain) == (1, 3, 3)
    assert (plan.setup, plan.attack, plan.mana, plan.life) == (.5, 1.5, 180, 39), "half a second of Engage and three lances"
    assert both.realized_paid_dps == pytest.approx(1e5 * 3 * 1.5 / 2 * busy)
    st, share = with_all_parts(build, skill, [lance(), pair], both.duty_cycle_mult)
    assert st.effective_dps * share == pytest.approx(both.realized_paid_dps, rel=1e-3), "the score sees the same damage"
    fight = encounter_stats(build, vars(plan), both.realized_paid_dps)
    assert fight.speed == pytest.approx(3 / plan.period), "every lance is a hit of its own"
    assert fight.speed * fight.mana_cost == pytest.approx(180 / plan.period)
    assert fight.speed * fight.life_cost == pytest.approx(39 / plan.period)

    ferocity = [gd.find_gem("Ferocity")]
    for name, other in dict(
            one_button=paid([lance(), pair], one_button=True), one_sword=paid([lance(), replace(pair, counts_as_consuming_parried=False)]),
            resonance=paid([lance(), pair], replace(build, resonance_keystone=True)),
            the_support_takes_them=paid([lance(), pair], supports=ferocity), no_charged_part=paid([lance(charged_part_damage=0), pair]),
            slower_than_plain=paid([lance(), replace(pair, speed=.2)])).items():
        assert other.charge_cycle is None, name
        assert other.realized_paid_dps == pytest.approx(1e5 * (1 - other.utility_overhead_frac)), name
    from poe2_engine import official_credit
    real = official_credit.allowed
    monkeypatch.setattr(official_credit, "allowed", lambda rule, part, **k: part != "single_charge" and real(rule, part, **k))
    assert paid([lance(), pair]).charge_cycle is None, "the part of the rule can be switched off apart from Eviscerate"


def test_a_cycle_without_a_pause_survives_rounding(gd):
    """0.1 + 0.2 + 0.7 is a hair more than 1. It ended a tuning try of a Rage build with an error."""
    from types import SimpleNamespace

    from poe2_engine.charge_cycle import ChargeCycle
    from poe2_engine.rage_actions import rage_schedule
    build = stats(maximum_rage=30, rage_regen=1.)
    groups = [GroupWitness(1, "", "Glacial Lance", speed=2, own_dps=1e5, hit_chance=100), source(gem_name="Engage")]
    for period, uses in ((0.1 + 0.2 + 0.7 + 2e-16, 3), (1.5, 4)):
        plan = ChargeCycle(index=2, uses=1, setup=0.2, swap=0.1, attack=0.7, mana=0, life=0, period=period)
        paid = SimpleNamespace(charge_cycle=plan, shatter_group_index=0, utility_overhead_frac=0., mana_throttle_mult=1.)
        schedule = rage_schedule(gd.find_gem("Glacial Lance"), build, groups, gd, paid=paid)
        assert len(schedule.actions) == uses + 1, "a pause only where there is one"


def test_a_question_about_freeze_does_without_the_game_data(gd):
    """This call has no game data. It ended ten of our training tries for this skill with an error."""
    from poe2_engine.optimizer import infer_earned_config
    from poe2_engine.verifier import compute_freeze_duty_cycle
    skill, supports, groups = gd.find_gem("Glacial Lance"), ["Rage III"], [lance(), source(gem_name="Engage")]
    build = stats(speed=2., average_burst_hits=1, frenzy_capacity=3, effective_dps=1e5)
    assert compute_freeze_duty_cycle(skill, supports, build, groups).duty_cycle_mult > 0
    assert infer_earned_config({}, skill, [], [], supports=supports, eval_stats=build, group_witnesses=groups) is not None


def test_the_pools_limit_the_lances_of_a_refill(gd):
    from poe2_engine.charge_cycle import single_cycle, single_pack_stats
    build = stats(speed=2., average_burst_hits=1, frenzy_capacity=3, effective_dps=1e5, mana_cost=40, mana_regen=1000)
    pair = source(mana_cost=60)
    for mana, uses in ((200, 3), (150, 2), (110, 1)):
        poor = replace(build, mana_unreserved=mana)
        assert single_cycle(poor, pair, 0., 0., lance()).charges == uses
        pack = single_pack_stats(poor, pair, 0., lance())
        assert pack.mana_cost == pytest.approx(40 + 60 / uses) and pack.use_setup_seconds == pytest.approx(.5 / uses)
        assert (pack.effective_dps, pack.average_burst_hits) == (3e5, 1)
    dry = replace(build, mana_regen=0, mana=200)
    waits, flows = single_cycle(dry, pair, 0., 0., lance()), single_cycle(build, pair, 0., 0., lance())
    assert waits.period > flows.period == 2, "empty Mana makes the refill and the lances wait"
    assert single_cycle(replace(build, mana_unreserved=90), pair, 0., 0., lance()) is None
    assert single_pack_stats(replace(build, mana_unreserved=90), pair, 0., lance()) is None
    assert single_cycle(replace(build, frenzy_capacity=2), pair, 0., 0., lance()).charges == 2
    assert single_cycle(replace(build, frenzy_duration=1.2), pair, 0., 0., lance()).charges == 1, "the charges run out"


def test_packs_choose_between_the_plain_and_the_refilled_lance(gd, monkeypatch):
    pair = source(gem_name="Engage", life_cost=30, mana_cost=0)
    options, asked = pack_options(gd, monkeypatch, "Glacial Lance", [lance(), pair], {})
    plain, refilled = [ev.stats for gem, ev, _ in options if gem is None]
    if plain.use_setup_seconds:
        plain, refilled = refilled, plain
    assert (plain.effective_dps, plain.use_setup_seconds, plain.life_cost) == (1e6, 0, 100)
    assert refilled.effective_dps == 3e6 and refilled.use_setup_seconds == pytest.approx(.5 / 3)
    assert refilled.life_cost == pytest.approx(110), "a third of an Engage with every lance"
    assert not any("overrideFrenzyCharges" in cfg or cfg.get("useFrenzyCharges") for cfg in asked.values()), "no charge is held"
    from poe2_engine.trainer import _pack_pair
    boss = object()
    assert _pack_pair(gd, gd.find_gem("Glacial Lance"), {}, boss) is boss
    assert _pack_pair(gd, gd.find_gem("Glacial Lance"), {}, boss, {"charges": 3}) is None, "not with the price of the boss"
    for groups, supports in (([lance()], ()), ([lance(), pair], [gd.find_gem("Ferocity")])):
        alone, _ = pack_options(gd, monkeypatch, "Glacial Lance", groups, {}, supports)
        assert [ev.stats.use_setup_seconds for gem, ev, _ in alone if gem is None] == [0]


def test_consumer_must_fund_itself_and_obey_cooldown():
    build = stats(life_cost=100, life_regen=0, total_dps=500, blood_loss_hit_dps=500)
    consumer = source(action_rate=2, cooldown=5, life_cost=10, blood_loss_consumed=1.,
                      blood_loss_consume_leech=.11, blood_loss_leech_duration=1.)
    paid = cycle(build, source(), .18, consumer=consumer)
    assert not paid.error and paid.life == 110 and paid.period == 5
    for change in (dict(life_cost=11), dict(hit_chance=90), dict(blood_loss_consumed=0)):
        assert cycle(build, source(), .18, consumer=replace(consumer, **change)).error == "unsustainable_life"


def test_rage_loss_uses_whole_steps():
    build = stats(life=2339, life_loss_percent_per_five_rage=1)
    assert [rage_loss_at(build, n) for n in (0, 4, 5, 30)] == [0, 0, 23, 140]


def test_periodic_boost_only_rearms_on_an_eligible_use():
    from poe2_engine.charge_cycle import periodic_share
    assert periodic_share(6, 6) == 1
    assert periodic_share(6, 3.08) == .5
    assert periodic_share(6, 3) == .5
    assert periodic_share(6, 2.99) == pytest.approx(1 / 3)
    assert periodic_share(6, 0) == 0
    assert periodic_share(0, 5) == 0


@pytest.fixture(scope="module")
def gd():
    from poe2_engine.data_extractor import load_game_data
    return load_game_data(auto_extract=False)


def test_only_spiral_volley_may_spend_all_charges_without_needing_them(gd):
    from poe2_engine.charge_cycle import may_spend_frenzy
    assert [g.name for g in gd.active_gems if g.tier > 0 and may_spend_frenzy(gd, g)] == ["Spiral Volley"]


def test_spiral_volley_is_charged_only_by_the_pair(gd):
    from poe2_engine.verifier import witness_earned_config
    volley = gd.find_gem("Spiral Volley")
    build = stats(speed=1.3, average_burst_hits=1, frenzy_capacity=3)
    pair = source(gem_name="Engage", weapon_set=2)

    def charges(st=build, groups=(pair,), **options):
        earned, _ = witness_earned_config({"useFrenzyCharges": True, "overrideFrenzyCharges": 3}, volley, [], [], st,
                                          group_witnesses=list(groups), game_data=gd, **options)
        assert bool(earned.get("useFrenzyCharges")) == bool(earned.get("overrideFrenzyCharges"))
        return earned.get("overrideFrenzyCharges")
    assert charges() == 3
    assert charges(replace(build, frenzy_capacity=2)) == 2, "no more than the character can hold"
    assert charges(groups=()) is None and charges(one_button=True) is None
    assert charges(replace(build, resonance_keystone=True)) is None, "Resonance turns them into Power Charges"
    assert charges(groups=[replace(pair, counts_as_consuming_parried=False)]) is None, "one sword is not enough"


def test_every_charged_volley_pays_for_its_own_refill(gd):
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
    volley = gd.find_gem("Spiral Volley")
    charged = stats(speed=1.25, average_burst_hits=1, effective_dps=1000, mana_regen=1000)
    main = GroupWitness(index=1, label="Main", gem_name=volley.name, speed=1.25)
    pair = source(gem_name="Engage", weapon_set=2)
    paid = evaluate_paid_boss_cycle(volley, [], charged, [main, pair], gd)
    # 0.8 s for the volley and 0.5 s for Engage. The two weapon swaps take no time.
    assert paid.charge_cycle.period * (1 - paid.utility_overhead_frac) == pytest.approx(.8 + .5)
    assert paid.duty_cycle_mult == pytest.approx(.8 / paid.charge_cycle.period)
    plain = evaluate_paid_boss_cycle(volley, [], replace(charged, removable_frenzy=0), [main], gd)
    assert plain.charge_cycle is None and plain.duty_cycle_mult > paid.duty_cycle_mult


def test_room_for_the_pair_comes_from_rivals_and_then_a_mark(gd):
    from poe2_engine.charge_discovery import _clear_the_way
    group = lambda name, label="": {"label": label, "gems": [{"name": name}]}
    volley = gd.find_gem("Spiral Volley")
    small = [group("Spiral Volley"), group("Charge Regulation"), group("Barrage"), group("Sniper's Mark", "Mark (Sniper's Mark)")]
    names = lambda skills: [g["gems"][0]["name"] for g in _clear_the_way(gd, {"skills": skills}, volley)["skills"]]
    assert names(small) == ["Spiral Volley", "Sniper's Mark"], "a free slot keeps the Mark"
    full = [group("Spiral Volley"), *[group("Blink")] * 7, group("Sniper's Mark", "Mark (Sniper's Mark)")]
    assert names(full) == ["Spiral Volley", *["Blink"] * 7]
    assert len(small) == 4, "the build itself is not changed"
