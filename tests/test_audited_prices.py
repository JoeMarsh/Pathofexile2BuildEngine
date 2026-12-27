"""Prices the skill and minion audits of 22 December 2026 corrected. Each effect needs its source."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine import official_credit
from poe2_engine.combat_mechanics import freeze_uptime, stays_frozen, trinity_affinity
from poe2_engine.data_extractor import load_game_data
from poe2_engine.optimizer import _default_stat_set_for_gem, resolve_stat_set_conditions_from_groups
from poe2_engine.pob_runtime import BuildStats, GroupWitness, PoBWorker
from poe2_engine.research_search import experiment
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle, requires_corpse
from poe2_engine.verifier import witness_earned_config


@pytest.fixture(scope="module")
def gd():
    return load_game_data()


@pytest.fixture(scope="module")
def worker():
    instance = PoBWorker()
    yield instance
    instance.close()


STAFF = {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Staff\nRazor Quarterstaff\n--------\nImplicits: 0\nAdds 100 to 200 Physical Damage\n"}


DAGGER = {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Knife\nGlass Shank\n--------\nImplicits: 0\nAdds 50 to 90 Physical Damage\n"}


def price(worker, *groups, level=90, items=(), nodes=(), config=None, class_id=2, **extra):
    result = worker.evaluate_spec(dict(
        classId=class_id, ascendancyId=0, level=level, nodes=list(nodes), items=list(items), mainSocketGroup=1,
        config={"enemyIsBoss": "Pinnacle", **(config or {})}, skills=list(groups), **extra))
    assert result.ok, result.error
    return result


def group(*names, **extra):
    return {"gems": [{"name": n, "level": 20, "quality": 0} for n in names], "includeInFullDPS": True, **extra}


def stats(**extra):
    return BuildStats.from_dict({"mana": 5000.0, "manaRegen": 500.0, "speed": 2.0, "effectiveDPS": 1e6, "totalDPS": 1e6, **extra})


def test_frozen_locus_needs_a_hit_that_breaks_the_crystal(gd):
    from poe2_engine.research_search import experiment
    gem, st = gd.find_gem("Frozen Locus"), stats()
    main = GroupWitness(index=1, label="Main", gem_name="Frozen Locus", speed=2.)
    strike = GroupWitness(index=2, label="Combo (Falling Thunder)", gem_name="Falling Thunder", speed=2., average_damage=50_000.)
    pay = lambda *groups, **kw: evaluate_paid_boss_cycle(gem, [], st, [main, *groups], gd, **kw).realized_paid_dps
    # Official mode: `frozen_locus_breaking_hit` is unverified -> zero unverified credit.
    assert pay() == 0 and pay(strike) == 0 and pay(strike, one_button=True) == 0
    with experiment({"frozen_locus_breaking_hit"}):
        assert pay() == 0 and pay(strike, one_button=True) == 0
        assert 0 < pay(strike) <= 5e5, "one leap and one strike for every explosion"
        for weak in (dict(average_damage=5_000.), dict(is_meta=True), dict(trigger_rate=1.), dict(is_minion=True),
                     dict(label="Travel (Falling Thunder)")):
            assert pay(replace(strike, **weak)) == 0


def test_eviscerate_without_a_counted_frenzy_source_earns_nothing(gd):
    main = GroupWitness(index=1, label="Main", gem_name="Eviscerate", speed=2.)
    engage = GroupWitness(index=2, label="Combo (Engage [frenzy_charge])", gem_name="Engage", speed=2., average_damage=9e4)
    for one_button in (True, False):
        paid = evaluate_paid_boss_cycle(gd.find_gem("Eviscerate"), [], stats(removableFrenzy=3), [main, engage], gd,
                                        one_button=one_button)
        assert paid.duty_cycle_mult == 0, "Engage needs a Parried enemy, which nothing supplies"


def test_infused_parts_need_a_verified_supply_of_infusions(gd):
    supply = [{"gems": [{"name": "Orb of Storms"}]}]
    for name in ("Ice Nova", "Spark", "Fireball", "Firestorm", "Ball Lightning"):
        gem = gd.find_gem(name)
        known = resolve_stat_set_conditions_from_groups({}, supply, game_data=gd)
        assert not known["has_infusion"] and (_default_stat_set_for_gem(gem, **known) or 1) == 1, name
    with experiment({"infusion_remnant_supply_rates"}):
        assert resolve_stat_set_conditions_from_groups({}, supply, game_data=gd)["has_infusion"]


def test_an_uninfused_part_is_not_cut_a_second_time(gd):
    main = GroupWitness(index=1, label="Main", gem_name="Ice Nova", speed=2., stat_set=1)
    orb = GroupWitness(index=2, label="Orb", gem_name="Orb of Storms", speed=1.)
    plain, supplied = (evaluate_paid_boss_cycle(gd.find_gem("Ice Nova"), [], stats(), groups, gd).realized_paid_dps
                       for groups in ([main], [main, replace(orb, index=1, gem_name="Ice Nova", stat_set=1)]))
    assert plain == supplied == pytest.approx(1e6)
    infused = evaluate_paid_boss_cycle(gd.find_gem("Ice Nova"), [], stats(), [replace(main, stat_set=2), orb], gd)
    assert infused.realized_paid_dps < .3e6


def test_a_frost_bomb_infuses_one_cast_of_a_cold_spender(gd, monkeypatch):
    bomb = GroupWitness(index=2, label="Combo (Frost Bomb)", gem_name="Frost Bomb", speed=.25, action_rate=2., cooldown=4.,
                        mana_cost=90.)

    def paid(name="Ice Nova", *groups, one_button=False, supports=(), **st):
        main = GroupWitness(index=1, label="Main", gem_name=name, speed=2., stat_set=1, own_dps=1e6,
                            infused_dps=0. if name == "Fireball" else 3e6)
        return evaluate_paid_boss_cycle(gd.find_gem(name), list(supports), stats(**st), [main, *groups], gd, one_button=one_button)

    fed = {name: paid(name, bomb) for name in ("Ice Nova", "Spark", "Fireball")}
    refused = {
        "keystone": paid("Ice Nova", bomb, allocatedKeystones=["Elemental Equilibrium"]),
        "never cast": paid("Ice Nova", replace(bomb, mana_cost=6000.)),
        "support": paid("Ice Nova", bomb, supports=["Infusion Inhibitor"]),
        "a supplier nobody looked at": paid("Ice Nova", bomb, GroupWitness(index=3, label="", gem_name="Powered by Verisium", speed=1.)),
        "another user": paid("Ice Nova", bomb, GroupWitness(index=3, label="Spell", gem_name="Shard of Winter", speed=1.)),
        "leaves Lightning": paid("Ice Nova", replace(bomb, gem_name="Orb of Storms")),
    }
    siphon = paid("Ice Nova", bomb, GroupWitness(index=3, label="Siphon Elements", gem_name="Siphon Elements", is_reservation=True))
    packs_only = paid("Ice Nova", bomb, GroupWitness(index=3, label="Clear (Spark)", gem_name="Spark", speed=1.))
    exposure = replace(bomb, label="Exposure (Frost Bomb)")
    other, second_set = paid("Ice Nova", exposure), paid("Ice Nova", replace(bomb, weapon_set=2))
    one_button = paid("Ice Nova", bomb, one_button=True).realized_paid_dps
    real = official_credit.allowed
    monkeypatch.setattr(official_credit, "allowed", lambda rule, *a, **k: rule != "frost_bomb_cold_pickup" and real(rule, *a, **k))
    closed = {name: paid(name, bomb) for name in fed}
    for name in ("Ice Nova", "Spark"):
        # A bomb every 4.5 seconds is one cast in nine, and 0.69 of the bombs count.
        assert fed[name].realized_paid_dps / closed[name].realized_paid_dps == pytest.approx(1 + .69 * 2 / 9), name
        assert fed[name].partner_mana == closed[name].partner_mana == pytest.approx(90 / 4.5), "its Mana is paid once"
        assert fed[name].infusion_mana_per_use == 0
    plain = closed["Ice Nova"].realized_paid_dps
    assert fed["Fireball"].realized_paid_dps == closed["Fireball"].realized_paid_dps, "takes Fire"
    assert {why: c.realized_paid_dps for why, c in refused.items() if c.realized_paid_dps > plain * 1.0001} == {}
    assert siphon.realized_paid_dps == fed["Ice Nova"].realized_paid_dps, "it only adds Infusions, which earn nothing"
    assert packs_only.realized_paid_dps == fed["Ice Nova"].realized_paid_dps, "a skill for packs is not cast at the boss"
    assert one_button == paid("Ice Nova", bomb, one_button=True).realized_paid_dps
    # Under another label nothing else charges the bomb, so the infused casts carry its time and Mana.
    assert other.infusion_mana_per_use == pytest.approx(10) and other.partner_mana == 0
    assert other.realized_paid_dps == pytest.approx(paid("Ice Nova", exposure).realized_paid_dps * (1 + .69 * 2 / 9) * .9, rel=.02)
    assert plain < second_set.realized_paid_dps <= fed["Ice Nova"].realized_paid_dps


def test_preview_prices_the_infused_part_only_next_to_a_frost_bomb(worker):
    def main(name, partner, part=1):
        skill = {"gems": [{"name": name, "level": 20, "quality": 0, "statSet": part}], "includeInFullDPS": True}
        found = price(worker, skill, group(partner), includeGroupWitness=True).group_witnesses
        return next(g for g in found if g.index == 1)

    for name in ("Ice Nova", "Spark"):
        fed, infused = main(name, "Frost Bomb"), main(name, "Frost Bomb", part=2)
        assert fed.infused_dps == pytest.approx(infused.own_dps, rel=.01) and fed.infused_dps > 1.8 * fed.own_dps, name
        assert main(name, "Orb of Storms").infused_dps == infused.infused_dps == 0, name
    assert main("Comet", "Frost Bomb").infused_dps == 0, "takes Fire"


def test_trinity_only_gains_affinity_for_the_highest_type():
    assert trinity_affinity({"Cold": (10, 20)}) == 100
    assert trinity_affinity({"Cold": (100, 150), "Fire": (1, 3), "Lightning": (1, 90)}) == 100, "lightning never wins"
    assert 180 < trinity_affinity({"Cold": (100, 150), "Lightning": (10, 240)}) < 200
    assert trinity_affinity({t: (1, 3) for t in ("Fire", "Cold", "Lightning")}) > 250
    assert trinity_affinity({}) == trinity_affinity({"Fire": (0, 0)}) == 0


def test_trinity_pays_three_steps_from_one_hit_a_second():
    from poe2_engine.combat_mechanics import paid_affinity
    even = {t: (1, 3) for t in ("Fire", "Cold", "Lightning")}
    pays = lambda speed, rolls=even, hit=100.0: paid_affinity(replace(stats(), speed=speed, hit_chance=hit, element_rolls=rolls))
    assert pays(1.0) == pays(5.0) == pays(2.0, {"Cold": (10, 20)}) == 90
    assert pays(0.9) == pays(1.0, hit=80.0) == pays(5.0, {}) == 0


def test_a_boss_is_not_frozen_all_the_time():
    # Preview's own Cast on Freeze formula gives about a third for a strong build.
    assert 0 == freeze_uptime(0) < freeze_uptime(10) < freeze_uptime(100) < .5
    once = SimpleNamespace(can_freeze_pinnacle=True, is_consume_payoff=False, primer_buildup_rate_pct_per_sec=60.)
    assert not stays_frozen(stats(), once)
    assert stays_frozen(stats(), SimpleNamespace(**{**vars(once), "is_consume_payoff": True})), "paid per Freeze"
    assert not stays_frozen(stats(), SimpleNamespace(**{**vars(once), "can_freeze_pinnacle": False}))


def test_flameblast_crits_once_per_release(gd):
    gem = gd.find_gem("Flameblast")
    st = stats(speed=8.0, critChance=22.0, skillFlags={"channel": True})
    main = GroupWitness(index=1, label="Main", gem_name="Flameblast", speed=8., max_stages=10)
    earned, _ = witness_earned_config({}, gem, [], [], st, group_witnesses=[main], game_data=gd)
    assert "conditionCritRecently" not in earned, "3.2 hits in four seconds, not 32"
    earned, _ = witness_earned_config({}, gem, [], [], replace(st, crit_chance=60.), group_witnesses=[main], game_data=gd)
    assert earned["conditionCritRecently"]


def test_flameblast_kills_packs_by_whole_blasts(gd):
    from poe2_engine.sim import PackClearOption, _prepare_clear_option, _use_seconds
    blast, ball = gd.find_gem("Flameblast"), gd.find_gem("Fireball")
    assert _use_seconds(blast, stats(speed=5.), 1.) == 2. and _use_seconds(ball, stats(speed=5.), 1.) == .2
    first = lambda gem: _prepare_clear_option(PackClearOption(gem=gem, stats=stats(speed=5.), geometry=None, mode="main"))[3]
    assert first(blast) == 1.45 and first(ball) < .5, "the choice between skills charges the first blast like the map does"


def test_oil_barrage_kills_packs_by_groups_of_three_shots(gd):
    from poe2_engine.scoring import realized_cycle_dps_multiplier
    from poe2_engine.sim import PackClearOption, _prepare_clear_option, _use_seconds
    oil, st = gd.find_gem("Oil Barrage"), stats(speed=5.)
    assert _use_seconds(oil, st, realized_cycle_dps_multiplier(oil, 5.)) == pytest.approx(5.5 / 5), "5.5 attack times for a group"
    prepared = _prepare_clear_option(PackClearOption(gem=oil, stats=st, geometry=None, mode="main"))
    assert prepared[3] == pytest.approx(3.5 / 5), "the first group needs its start"


def test_profane_ritual_needs_a_first_corpse_in_every_pack(gd):
    from poe2_engine.rotation_optimizer import requires_corpse
    from poe2_engine.sim import PackClearOption, _only_runs, _prepare_clear_option, _whole_uses, first_corpse_seconds
    from poe2_engine.trainer import _build_pack_clear_options
    ritual, drain, ball = (gd.find_gem(name) for name in ("Profane Ritual", "Essence Drain", "Fireball"))
    assert requires_corpse(ritual) and not requires_corpse(ball)
    slow, fast = stats(speed=2., effectiveDPS=1e4), stats(speed=2., effectiveDPS=1e6)
    assert first_corpse_seconds(slow) == pytest.approx(2.9) and first_corpse_seconds(fast) == .5
    ok = lambda st: SimpleNamespace(ok=True, stats=st, group_witnesses=[])
    pays = lambda gem: _build_pack_clear_options(drain, ok(slow), ok(fast), active_clear_gem=gem, game_data=gd)[0]
    assert pays(ritual).action_delay_s == pytest.approx(2.9) and pays(ball).action_delay_s == 0
    first = lambda gem, delay: _prepare_clear_option(
        PackClearOption(gem=gem, stats=fast, geometry=None, mode="partner", action_delay_s=delay))[3]
    assert first(ritual, 2.9) == pytest.approx(first(ritual, 0.) + 2.9), "the ritual starts after the kill"
    runs = stats(speed=2., totalDPS=0., totalDotDPS=1e6)
    assert _only_runs(runs) and not _only_runs(fast)
    assert _whole_uses(.4, 1., 3e4, 1e5, 1., True) == pytest.approx(.7), "damage over time takes its time"
    assert _whole_uses(.4, 1., 3e4, 1e5, 1.) == .4


def test_a_skill_that_shows_its_hit_is_paid_by_the_second(worker):
    # The client marks these skills to show the damage of one Hit. That is no rate.
    mace = {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Maul\nOak Greathammer\n--------\nImplicits: 0\nAdds 100 to 200 Physical Damage\n"}
    slam = price(worker, group("Sunder"), items=[mace], class_id=6).stats
    whirl = price(worker, group("Whirling Assault"), items=[STAFF]).stats
    for s in (slam, whirl):
        assert 0.1 < s.speed < 0.9, "slower than one use a second"
        assert s.total_dps == pytest.approx(s.average_damage * s.speed, rel=.02)
        assert s.effective_dps == pytest.approx(s.total_dps + s.total_dot_dps, rel=.01) and s.effective_dps < s.average_damage


def test_shattering_palm_explodes_once_for_two_strikes(worker):
    palm = price(worker, group("Shattering Palm"), items=[STAFF])
    strike = next(g for g in worker.witness_groups() if g.index == 1)
    # The explosion has 3.74 times the weapon damage at level 20, the strike 1.12 times.
    explosion = palm.stats.effective_dps - strike.average_damage * strike.speed
    assert 0 < explosion / strike.speed / strike.average_damage < 3.74 / 1.12 / 2 * 1.25


def test_gathering_storm_takes_two_attack_times(worker):
    from poe2_engine.sim import _use_seconds
    gems = load_game_data()
    flip = price(worker, group("Gathering Storm"), items=[STAFF]).stats
    assert flip.release_speed == pytest.approx(flip.speed / 2, rel=.01), "0.85 of the attack time is only the charge"
    assert flip.total_dps == pytest.approx(flip.average_damage * flip.release_speed, rel=.02)
    assert _use_seconds(gems.find_gem("Gathering Storm"), flip, 1.0) == pytest.approx(2 / flip.speed, rel=.01)
    whirl = price(worker, group("Whirling Assault"), items=[STAFF]).stats
    assert whirl.release_speed == 0 and _use_seconds(gems.find_gem("Whirling Assault"), whirl, 1.0) == pytest.approx(1 / whirl.speed)


def rare(slot, base, line):
    return {"slot": slot, "raw": f"Rarity: RARE\nTest Item\n{base}\n--------\nImplicits: 0\n{line}\n"}


def test_a_bonus_against_unpoisoned_targets_does_not_help_against_a_poisoned_boss(worker):
    burst = group("Poisonburst Arrow")
    burst["gems"][0]["statSet"] = 2
    line = "60% increased Magnitude of Poison you inflict on targets that are not Poisoned"  # as the passive Low Tolerance

    def poison(line, poisoned):
        items = [rare("Weapon 1", "Gemini Bow", "Adds 100 to 200 Physical Damage"), rare("Ring 1", "Iron Ring", line)]
        return price(worker, burst, items=items, config={"conditionEnemyPoisoned": poisoned}).stats.poison_dps
    plain = poison("", True)
    assert plain > 100 and poison(line, True) == pytest.approx(plain)
    assert poison(line, False) == pytest.approx(1.6 * plain, rel=.01), "control: the first poison gets it"


def test_an_open_weakness_counts_for_its_share_of_the_fight(worker):
    line = "25% more damage against enemies with an Open Weakness"  # as the Amazon's Predatory Instinct

    def damage(line, open_):
        return price(worker, group("Comet"), items=[rare("Ring 1", "Iron Ring", line)],
                     config={"conditionEnemyHasOpenWeakness": open_}).stats.effective_dps
    plain = damage("", True)
    assert damage(line, False) == pytest.approx(plain)
    # 45% of the life falls 25% faster: 1 / (0.55 + 0.45 / 1.25) = 1.099 at most
    assert 1.05 < damage(line, True) / plain < 1.1


def test_minion_commands_that_need_corpses_allies_or_a_stun_are_not_picked(worker):
    # Death Storm strikes fallen Skeletons, Explosive Demise spends a weakened ally, and Bonebreaker's second part is
    # the shockwave of a Heavy Stun. Nothing in the build supplies these.
    for name in ("Skeletal Storm Mage", "Skeletal Arsonist"):
        result = price(worker, group(name, autoBestMinionSkill=True), includeExports=True)
        assert result.stats.effective_dps > 0 and 'skillMinionSkill="1"' in result.pob_xml, name
    brute = group("Skeletal Brute", autoBestMinionSkill=True)
    assert price(worker, brute).stats.effective_dps == pytest.approx(123.5, rel=.02), "the strike, without its shockwave"


def test_controlled_destruction_helps_spells_only(worker):
    def ratio(skill, **extra):
        plain, linked = (price(worker, group(skill, *support, **extra)).stats.effective_dps
                         for support in ((), ("Controlled Destruction",)))
        return linked / plain
    assert ratio("Comet") > 1.05
    # Attack Tamed Companion (QuillCrab) has BOTH Attack & Spell in MinionActiveSkillTypes so Controlled Destruction
    # actually attaches — proving engine_bridge restricts +30% MORE hit damage to Spells only (ratio <= 1.0, never ~1.24x!).
    spec_base = {
        "classId": 1, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "config": {}, "mainSocketGroup": 1,
        "skills": [{"gems": [{"name": "Tamed Companion", "level": 20, "quality": 0,
                              "skillMinion": "Metadata/Monsters/QuillCrab/QuillCrab"}],
                    "includeInFullDPS": True, "autoBestMinionSkill": True}],
    }
    spec_cd = {
        **spec_base,
        "skills": [{"gems": [{"name": "Tamed Companion", "level": 20, "quality": 0,
                              "skillMinion": "Metadata/Monsters/QuillCrab/QuillCrab"},
                             {"name": "Controlled Destruction", "level": 1, "quality": 0}],
                    "includeInFullDPS": True, "autoBestMinionSkill": True}],
    }
    ev_base = worker.evaluate_spec(spec_base)
    ev_cd = worker.evaluate_spec(spec_cd)
    assert ev_base.ok and ev_cd.ok and ev_base.stats.effective_dps > 0.0
    assert "Controlled Destruction" in (ev_cd.applied_supports or ())
    assert ev_cd.stats.effective_dps <= ev_base.stats.effective_dps * 1.001, "attack companion must not get +30% MORE"


def test_ruzhan_keeps_three_brands(worker):
    plain, slower = (price(worker, group("Ruzhan, the Blazing Sword", *support, autoBestMinionSkill=True)).stats
                     for support in ((), ("Long Fuse I",)))
    assert plain.minion_speed == slower.minion_speed, "he casts as often"
    assert 0 < slower.effective_dps < .9 * plain.effective_dps, "but only three brands burn, now for longer"


def test_elemental_sundering_earns_only_the_ailments_it_consumes(gd):
    """"Each Ailment Consumed causes an explosion". The pulse itself deals no damage."""
    gem = gd.find_gem("Elemental Sundering")
    stats = BuildStats.from_dict({"effectiveDPS": 1e6, "speed": 2.0, "mana": 1000.0, "manaRegen": 200.0})
    main = GroupWitness(index=1, label="Main Skill", gem_name=gem.name, speed=2.0, stat_set=2)

    def paid(spd=2.0, **orb):
        orbs = [GroupWitness(index=2, label="Shocks", gem_name="Spark", speed=spd, **orb)] if orb else []
        return evaluate_paid_boss_cycle(gem, [], stats, [main, *orbs], game_data=gd)

    assert paid().realized_paid_dps == 0 and paid().duty_cycle_mult == 0
    assert paid(shock_chance=0.0).realized_paid_dps == 0
    some, more = paid(shock_chance=10.0), paid(shock_chance=40.0)
    assert 0 < some.realized_paid_dps < more.realized_paid_dps < 1e6
    # Fast primer (speed=4.0 -> 2 casts in 0.5s + 1 Sundering in 0.5s = 1.0s immunity ceiling):
    # An enemy is immune to a consumed Ailment for a second, so one type pays one explosion per second at most.
    assert paid(spd=4.0, shock_chance=100.0).realized_paid_dps == pytest.approx(paid(spd=4.0, shock_chance=50.0).realized_paid_dps)


@pytest.mark.parametrize("name,needs", [
    ("Detonate Dead", True), ("Volatile Dead", True), ("Decompose", True), ("Kelari's Malediction", True),
    ("Raise Zombie", True), ("Unearth", False), ("Fireball", False),
])
def test_a_lone_boss_leaves_no_corpse(gd, name, needs):
    gem = gd.find_gem(name)
    assert requires_corpse(gem) == needs
    if name == "Raise Zombie":
        assert requires_corpse(gem, has_power_charge_supply=True) is False
    stats = BuildStats.from_dict({"effectiveDPS": 1e6, "speed": 2.0, "mana": 1000.0, "manaRegen": 200.0})
    main = GroupWitness(index=1, label="Main Skill", gem_name=name, speed=2.0)
    paid = evaluate_paid_boss_cycle(gem, [], stats, [main], game_data=gd)
    assert (paid.realized_paid_dps == 0) == needs


def test_viper_strike_beside_a_boss_triggers_no_virulent_burst(worker):
    strike = price(worker, group("Viper Strike"), items=[DAGGER])
    stab = next(g for g in worker.witness_groups() if g.index == 1)
    assert strike.stats.poison_dps > 0 and any(i["name"] == "Virulent Burst" for i in worker.skill_instances())
    # Only the stab and its Poison are paid. The burst would add its own Hit.
    assert strike.stats.effective_dps == pytest.approx(stab.average_damage * stab.speed + strike.stats.poison_dps, rel=.01)


def test_ice_fragments_need_a_frozen_boss_and_the_backstab_an_engulfed_one(worker):
    from poe2_engine.research_search import experiment

    def paid(name, frozen=False, items=()):
        result = price(worker, group(name), items=items, class_id=1, config={"conditionEnemyFrozen": frozen})
        main = next(g for g in worker.witness_groups() if g.index == 1)
        return result.stats.effective_dps / (main.average_damage * main.speed)

    talisman = {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Talisman\nFamilial Talisman\n--------\nImplicits: 0\nAdds 50 to 90 Physical Damage\n"}
    claws = paid("Shred", items=[talisman])
    assert claws == pytest.approx(1, rel=.02)
    # Official mode: zero unverified Ice Fragments credit even if conditionEnemyFrozen=True!
    assert paid("Shred", True, [talisman]) == pytest.approx(1, rel=.02)
    with experiment({"conditional_triggered_parts"}):
        assert paid("Shred", True, [talisman]) > claws * 1.2, "experimental control: a Frozen boss gets the fragments"
        assert paid("Shred", False, [talisman]) == pytest.approx(1, rel=.02)
    assert paid("Shadow Extraction", items=[DAGGER]) == pytest.approx(2, rel=.02), "two Hits a use, no Backstab"


@pytest.mark.parametrize("name,weapon", [
    ("Earthquake", "Rarity: NORMAL\nFelled Greatclub\nImplicits: 0"), ("Explosive Spear", "Rarity: NORMAL\nHardwood Spear\nImplicits: 0"),
    ("Toxic Growth", "Rarity: NORMAL\nShortbow\nImplicits: 0")])
def test_long_fuse_raises_the_detonation_and_not_the_first_hit(worker, name, weapon):
    """"Detonations from supported Skills deal 35% more Damage"."""
    def hit(part, *supports):
        built = group(name, *supports)
        built["gems"][0]["statSet"] = part
        return price(worker, built, items=[{"slot": "Weapon 1", "raw": weapon}]).stats.average_damage

    assert hit(1) > 0 and hit(1, "Long Fuse II") == pytest.approx(hit(1))
    assert hit(2, "Long Fuse II") == pytest.approx(1.35 * hit(2), rel=.01)


CROSSBOW, TRAP = (f"Rarity: RARE\nTest Weapon\n{base}\n--------\nImplicits: 0\nAdds 1000 to 2000 Cold Damage\n"
                  for base in ("Tense Crossbow", "Heavy Trap"))


@pytest.mark.parametrize("name,weapon,support,more,raised,unraised", [
    ("Pestilent Volley", DAGGER["raw"], "Long Fuse II", 1.35, (), (1, 3)),
    ("Cluster Trap", TRAP, "Long Fuse II", 1.35, (2,), (1,)),
    ("Gas Grenade", CROSSBOW, "Planned Fuse", 1.4, (1,), (3,)),
    ("Oil Grenade", CROSSBOW, "Planned Fuse", 1.4, (1,), ()),
    ("Cluster Grenade", CROSSBOW, "Planned Fuse", 1.4, (1, 2), ())])
def test_fuse_supports_raise_only_parts_that_detonate(worker, name, weapon, support, more, raised, unraised):
    def hit(part, *supports, with_detonator=False):
        built = group(name, *supports)
        built["gems"][0]["statSet"] = part
        extra = (group("Explosive Shot"),) if with_detonator else ()
        return price(worker, built, *extra, items=[{"slot": "Weapon 1", "raw": weapon}]).stats.average_damage

    needs_det = (support == "Planned Fuse")
    for part in raised:
        base_h = hit(part)
        assert base_h > 0
        if needs_det:
            # Solo Planned Fuse grenades CANNOT detonate without a separate Detonator (`grenade_only_detonate_from_detonators`)!
            assert hit(part, support, with_detonator=False) == 0.0
            assert hit(part, support, with_detonator=True) == pytest.approx(more * base_h, rel=.01)
        else:
            assert hit(part, support) == pytest.approx(more * base_h, rel=.01)
    for part in unraised:
        assert hit(part, support, with_detonator=needs_det) == pytest.approx(hit(part)) and hit(part) > 0


def test_a_fuse_support_does_not_raise_the_poison_of_a_gas_cloud(worker):
    def poison(*supports):
        built = group("Gas Grenade", *supports)
        built["gems"][0]["statSet"] = 2
        return price(worker, built, items=[{"slot": "Weapon 1", "raw": CROSSBOW}]).stats.poison_dps

    assert poison() > 0 and poison("Planned Fuse") == pytest.approx(poison())


def test_grasp_of_darkness_does_not_explode_on_every_strike(worker):
    """"explode if they are killed or Immobilised, or if the Debuff is Consumed". A strike alone does none of it."""
    strike = price(worker, group("Blade of Night"), items=[DAGGER], class_id=1)
    main = next(g for g in worker.witness_groups() if g.index == 1)
    assert any(i["name"] == "Grasp of Darkness" for i in worker.skill_instances())
    assert strike.stats.effective_dps == pytest.approx(main.average_damage * main.speed, rel=.02)


def test_a_buried_blade_is_not_paid_on_every_use(worker, gd, monkeypatch):
    """It erupts where a fissure ends and can miss a lone boss. Its rule pays the share that films show, none for Earthrend."""
    from poe2_engine import official_credit
    sword = {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Sword\nCorroded Longsword\nImplicits: 0\nAdds 50 to 90 Physical Damage"}
    for name, part, share in (("Earthrend", "earthrend", 0.), ("Blade Plunge", "blade_plunge", .277)):
        ev = price(worker, group(name), items=[sword])
        main = next(g for g in worker.witness_groups() if g.index == 1)
        assert any(i["name"] == "Buried Blade" for i in worker.skill_instances()), name
        assert ev.stats.effective_dps > 0, name
        assert ev.stats.effective_dps == pytest.approx(main.average_damage * main.speed, rel=.02), name
        pay = lambda: evaluate_paid_boss_cycle(gd.find_gem(name), [], ev.stats, [main], gd).realized_paid_dps
        alone = pay()
        with monkeypatch.context() as opened:
            opened.setattr(official_credit, "allowed", lambda rule, c, **_: (rule, c) == ("own_parts_at_once", part))
            assert pay() == pytest.approx((1 + share) * alone, rel=1e-3), name


def rate(result):
    return result.stats.total_dps / result.stats.average_damage


def test_a_storm_drops_most_bolts_beside_a_lone_boss(worker):
    """Firestorm: a bolt every 0.2 s within 3 m, impact 1 m. Rain of Arrows: every 0.08 s within 3.6 m, impact 0.7 m."""
    from poe2_engine.research_search import experiment

    bow = {"slot": "Weapon 1", "raw": "Rarity: NORMAL\nShortbow\nImplicits: 0"}
    ring = lambda area: rare("Ring 1", "Iron Ring", area)
    storm = lambda *items: rate(price(worker, group("Firestorm"), items=items))
    assert storm() == pytest.approx(5 * (15 / 30) ** 2, rel=.01)
    assert rate(price(worker, group("Rain of Arrows"), items=[bow])) == pytest.approx(12.5 * (12 / 36) ** 2, rel=.01)
    # Official mode: Icestorm caps at 1 overlapping storm until `rain_bolt_spread` is verified; experimental allows 3!
    assert rate(price(worker, group("Icestorm"))) == pytest.approx(1 / .15 * (14 / 26) ** 2, rel=.01), "one storm officially"
    with experiment({"rain_bolt_spread"}):
        assert rate(price(worker, group("Icestorm"))) == pytest.approx(3 / .15 * (14 / 26) ** 2, rel=.01), "three experimentally"
    wide = storm(ring("300% increased Area of Effect"))
    assert 5 / 9 < wide < storm(), "a larger storm spreads the bolts, larger impacts bring back part of it"
    small = storm(ring("80% reduced Area of Effect"))
    assert storm() < small <= 5, "never more bolts than fall"
    comet = price(worker, group("Comet"))
    assert rate(comet) == pytest.approx(comet.stats.speed, rel=.01), "a single impact is not a storm"


def test_one_use_pays_for_as_long_as_the_storm_falls(worker):
    """Only one storm may fall at a time (Icestorm three experimentally), so a boss fight needs one use per storm. Each pack needs its own."""
    from poe2_engine.research_search import experiment
    from poe2_engine.rotation_optimizer import mana_sustainability_factor
    bow = {"slot": "Weapon 1", "raw": "Rarity: NORMAL\nShortbow\nImplicits: 0"}
    fire, ice = price(worker, group("Firestorm")).stats, price(worker, group("Icestorm")).stats
    assert fire.storm_seconds == pytest.approx(fire.skill_duration) and fire.skill_duration >= 6
    assert ice.storm_seconds == pytest.approx(ice.skill_duration)
    with experiment({"rain_bolt_spread"}):
        ice_exp = price(worker, group("Icestorm")).stats
        assert ice_exp.storm_seconds == pytest.approx(ice_exp.skill_duration / 3)
    assert fire.effective_mana_drain_per_sec() == pytest.approx(fire.mana_cost / fire.storm_seconds)
    assert fire.effective_mana_drain_per_sec(every_use=True) == pytest.approx(fire.mana_cost * fire.speed)
    curse = mana_sustainability_factor(fire.mana_cost + 10, fire.speed, fire)[1]
    assert curse == pytest.approx(fire.mana_cost / fire.storm_seconds + 10 * fire.speed), "a curse still costs every time"
    rain = price(worker, group("Rain of Arrows"), items=[bow]).stats
    assert 2 < rain.storm_seconds < 8 and rain.storm_seconds > 1 / rain.speed
    comet = price(worker, group("Comet")).stats
    assert comet.storm_seconds == 0 and comet.effective_mana_drain_per_sec() == pytest.approx(comet.mana_cost * comet.speed)


def test_quality_makes_the_arrows_of_a_rain_fall_faster(worker):
    bow = {"slot": "Weapon 1", "raw": "Rarity: NORMAL\nShortbow\nImplicits: 0"}
    rain = lambda quality: price(worker, {**group(), "gems": [{"name": "Rain of Arrows", "level": 20, "quality": quality}]}, items=[bow])
    plain, better = rain(0), rain(20)
    assert rate(better) == pytest.approx(1.2 * rate(plain), rel=.01)
    assert better.stats.storm_seconds == pytest.approx(plain.stats.storm_seconds / 1.2, rel=.01), "the same arrows, sooner"


def test_other_casts_fit_into_a_falling_storm(gd):
    from poe2_engine.research_search import experiment

    main = lambda name: GroupWitness(index=1, label="Main", gem_name=name, speed=2.)
    curse = GroupWitness(index=2, label="Curse", gem_name="Flammability", speed=1., is_curse=True)
    duty = lambda name, **kw: evaluate_paid_boss_cycle(
        gd.find_gem(name), [], stats(skillDuration=6., **kw), [main(name), curse], gd).duty_cycle_mult
    # Official mode: unverified `rain_bolt_spread` does NOT waive utility overhead!
    assert duty("Firestorm") == pytest.approx(duty("Comet"))
    with experiment({"rain_bolt_spread"}):
        assert duty("Firestorm") > duty("Comet"), "the storm goes on during the curse"
        assert duty("Firestorm", speed=.17) < duty("Firestorm"), "no time left when the storm must be recast all the time"
        assert duty("Rain of Arrows", stormSeconds=3.) > duty("Rain of Arrows"), "40 arrows also fall without the player"
        assert duty("Rain of Arrows", stormSeconds=.5) == duty("Rain of Arrows"), "the next rain needs all the time"


def test_only_splash_and_deadly_poison_spread_a_kill():
    from poe2_engine.research_search import experiment
    from poe2_engine.sim import PACK_LIFE, POISON_SECONDS, _skill_coverage_factor, _spread_reach
    strike = SimpleNamespace(name="", tags=["strike", "melee", "attack"])
    build = lambda *buffs, **kw: replace(
        stats(physicalDPS=1e6), active_buffs=list(buffs), freeze_buildup_avg=500., shock_chance=100., bleed_chance=100.,
        ignite_chance=100., **kw)
    deadly = PACK_LIFE / POISON_SECONDS
    plague = build("Herald of Plague", poison_dps=deadly)
    splash = build("Melee Splash")
    # Official mode: unverified herald_ailment_triggers grants ZERO spread credit!
    assert _spread_reach(strike, plague, 1.) == 0.0
    assert _spread_reach(strike, splash, 1.) == 0.0
    with experiment({"herald_ailment_triggers"}):
        for herald in ("Herald of Ice", "Herald of Thunder", "Herald of Ash", "Herald of Blood", "Plague Bearer", "Contagion"):
            assert _spread_reach(strike, build(herald, poison_dps=deadly), 1.) == 0, herald
        assert _spread_reach(strike, plague, 1.) == pytest.approx(1.25 * 1.8)
        assert _spread_reach(strike, plague, 4.5) == pytest.approx(1.25 * 1.8 / 2), "a wide skill gains less"
        assert _spread_reach(strike, plague, 9.) == 0
        assert _spread_reach(strike, build("Herald of Plague", poison_dps=.9 * deadly), 1.) == 0, "the poison has to kill"
        assert _spread_reach(strike, splash, 1.) == pytest.approx(1.25 * 1.5)
        assert _spread_reach(SimpleNamespace(name="", tags=["slam", "melee"]), splash, 1.) == 0
        assert _skill_coverage_factor(strike, stats=plague) > _skill_coverage_factor(strike, stats=build("Herald of Ice"))


def test_the_packs_of_one_button_and_minion_builds_are_no_bosses(gd, monkeypatch):
    from poe2_engine import optimizer, trainer
    from poe2_engine.pob_runtime import EvaluationResult
    from poe2_engine.rotation_optimizer import optimize_clear_rotation
    asked = []

    def evaluate(spec):
        asked.append(spec["config"])
        return EvaluationResult(True, 95, "", "", "", 0, 0, replace(stats(), effective_dps=3e6, minion_hit_dps=3e6))
    worker = SimpleNamespace(evaluate_spec=evaluate, score_supports=lambda **_: {})
    monkeypatch.setattr(optimizer, "_build_spec_dict", lambda *a, **k: {"skills": [], "config": a[11]})
    monkeypatch.setattr(trainer, "sync_main_skill_stat_set", lambda *a, **k: None)
    boss_cfg = {"enemyIsBoss": "Pinnacle", "enemyLevel": 82, "conditionEnemyFrozen": True, "conditionEnemyChilled": True}
    options = []
    gem, pack = optimize_clear_rotation(
        worker, gd, None, None,
        SimpleNamespace(character_level=95, support_slots=4, is_ssf=False, max_divines=500., gem_level=20, gem_quality=20),
        gd.find_gem("Incinerate"), [], [], SimpleNamespace(offense_profile=""),
        SimpleNamespace(main_nodes=[1], weapon_set1_nodes=[], weapon_set2_nodes=[], ascendancy_nodes=[],
                        attribute_choices={}, ws2_evaluation=None), boss_cfg, one_button=True, options=options)
    assert gem is None and pack.ok and options == [], "no other skill is tried"
    assert asked == [{"enemyIsBoss": "None", "enemyLevel": 82, "conditionEnemyChilled": True}]

    army = replace(stats(), effective_dps=2e6, minion_hit_dps=1e6, mana=500.)
    boss = EvaluationResult(True, 95, "", "", "", 0, 0, army)
    pack = trainer._army_against_packs(worker, gd.find_gem("Skeletal Frost Mage"), {"config": boss_cfg}, boss, boss).stats
    assert (pack.effective_dps, pack.minion_hit_dps, pack.mana) == (3e6, 1.5e6, 500.)
    assert asked[-1]["enemyIsBoss"] == "None" and boss_cfg["enemyIsBoss"] == "Pinnacle"


def test_elemental_focus_stops_the_ailments_a_herald_needs(worker):
    free = price(worker, group("Comet")).stats
    focus = price(worker, group("Comet", "Elemental Focus")).stats
    assert free.freeze_buildup_avg > 0 and not free.cannot_chill
    assert focus.cannot_chill and focus.freeze_buildup_avg == 0 and focus.freeze_chance == 0


def test_a_mark_behind_another_skill_is_suspended_as_well():
    from poe2_engine.verifier import suspend_mark_buffs
    host = [{"gems": [{"name": "Hand of Chayula"}, {"name": "Freezing Mark"}]}, {"gems": [{"name": "Voltaic Mark"}]},
            {"gems": [{"name": "Comet"}]}, {"gems": [{"name": "Freezing Mark"}], "enabled": False}]
    assert [g["name"] for g in suspend_mark_buffs(host)] == ["Freezing Mark", "Voltaic Mark"]
    assert "enableGlobal1" not in host[2]["gems"][0] and "enableGlobal1" not in host[3]["gems"][0]


def test_the_ordinary_oil_barrage_pays_for_every_group(gd, worker):
    """"Channelling ends after one group of Projectiles", and the next use waits for the start and the locked end."""
    from poe2_engine.rage_actions import _payoff
    from poe2_engine.scoring import OIL_BARRAGE_USE as use_time
    talisman = {"slot": "Weapon 1", "raw": "Rarity: NORMAL\nChangeling Talisman\nImplicits: 0"}
    st = price(worker, group("Oil Barrage"), items=[talisman]).stats
    assert st.mana_cost > 0
    assert st.effective_mana_drain_per_sec() == pytest.approx(st.mana_cost * st.speed / use_time, rel=.01)
    witness = GroupWitness(index=1, label="Main", gem_name="Oil Barrage", speed=6., rage_cost=10., rage_on_hit=2.,
                           hit_chance=100.)
    use = _payoff(gd.find_gem("Oil Barrage"), stats(speed=6.), witness, 1., 5.)
    assert use.duration == pytest.approx(use_time / 6) and use.cost == 10 and len(use.hits) == 3
    held = _payoff(gd.find_gem("Whirling Assault"), stats(speed=6.), witness, 1., 5.)
    assert held.duration < use.duration, "only the barrage has the long start"


def test_a_clip_bonus_counts_only_bolts_that_were_fired(worker):
    from poe2_engine.sim import _cold_clip
    bow = {"slot": "Weapon 1", "raw": "Rarity: NORMAL\nTense Crossbow\nImplicits: 0"}
    shot = lambda *extra: price(worker, group("Rapid Shot", *extra), items=[bow]).stats
    plain = shot()
    assert plain.clip_bonus == 0
    for support in ("Fresh Clip", "Rapid Clip"):
        fed = shot(support)
        assert fed.clip_bonus > .3
        assert fed.average_damage == pytest.approx(plain.average_damage * (1 + fed.clip_bonus), rel=.04)
    assert _cold_clip(2., 5., 0.) == 2. and _cold_clip(2., 0., 1.5) == 2., "no bonus, or no pause"
    assert 2. < _cold_clip(2., 1., 1.5) < _cold_clip(2., 20., 1.5) < 5., "at most the time without the bonus"
    t = _cold_clip(2., 5., 1.5)
    assert t * (1 + 1.5 * t / (t + 5)) == pytest.approx(2 * 2.5), "same monster life at the lower damage"


def test_nobody_stands_in_a_mana_tempest_for_the_whole_fight(worker, monkeypatch):
    """Official mode grants 0% unverified Mana Tempest credit; when explicitly allowed, 75% (div=4/3) applies to Spells only."""
    from poe2_engine import official_credit

    alone = price(worker, group("Arc")).stats.average_damage
    # Official mode (unverified_hypothesis): Mana Tempest MUST earn zero extra Lightning damage!
    official_storm = price(worker, group("Arc"), {"gems": [{"name": "Mana Tempest", "level": 20, "quality": 0}]}).stats
    assert official_storm.average_damage == pytest.approx(alone, rel=1e-4), "Official mode must not grant unverified Mana Tempest DPS"

    # Experimental/allowed mode: 75% (1s stay + 2s linger over 4s cycle) applies to Spells only.
    orig_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda rule_id, part="", **kw: True if rule_id == "mana_tempest_step_out" else orig_allowed(rule_id, part, **kw),
    )
    storm = price(worker, group("Arc"), {"gems": [{"name": "Mana Tempest", "level": 20, "quality": 0}]}).stats
    low = price(worker, group("Arc"), {"gems": [{"name": "Mana Tempest", "level": 1, "quality": 0}]}).stats
    assert low.average_damage / alone == pytest.approx(1 + .40 * .75, abs=.02), "level 1 gives 40% as Lightning"
    assert storm.average_damage > low.average_damage
    melee = lambda *g: price(worker, group("Falling Thunder"), *g, items=[STAFF]).stats.average_damage
    assert melee({"gems": [{"name": "Mana Tempest", "level": 20}]}) == pytest.approx(melee()), "Spells only"


def test_a_storm_counts_its_share_of_bolts_once_in_maps(gd):
    """Each monster takes the share of bolts that land near it, so the pack count uses the storm, not one impact."""
    from poe2_engine.sim import _skill_coverage_factor
    from poe2_engine.skill_geometry import resolve_skill_geometry
    shape = lambda name: resolve_skill_geometry(name)
    cover = lambda name, geo: _skill_coverage_factor(gd.find_gem(name), 1.0, stats(), geo)
    storm = shape("Firestorm")
    if storm is None:
        pytest.skip("needs the extracted game index")
    assert (storm.radius_m, storm.secondary_radius_m) == (1.0, 3.0)
    single = replace(storm, granted_effect_id="Other")
    assert cover("Firestorm", storm) > cover("Firestorm", single)
    assert cover("Firestorm", storm) == pytest.approx(cover("Firestorm", replace(single, radius_m=3., secondary_radius_m=0.)))
    assert shape("Rain of Arrows").range_m == shape("Toxic Growth").range_m == 7.5, "a bow does not shoot half a metre"


def test_every_support_that_blocks_elemental_ailments_is_known_to_the_search(gd):
    """"Supported Skills cannot themselves inflict Elemental Ailments." Elemental Confluence was missing in the search."""
    from poe2_engine.optimizer import _NO_ELE_AILMENT_SUPPORTS, infer_earned_config
    from poe2_engine.verifier import witness_earned_config as earned
    blocks = {n.lower() for n, g in gd.gems_by_name.items() if g.is_support
              and "inflict elemental ailments" in (g.description or "").lower()}
    assert {"elemental confluence", "elemental focus"} == blocks <= _NO_ELE_AILMENT_SUPPORTS
    gem, st = gd.find_gem("Ice Strike"), stats(coldDPS=1e6)
    main = GroupWitness(index=1, label="Main", gem_name="Ice Strike", speed=2., chill_chance=100.)
    for name, chills in (("Elemental Confluence", False), ("Elemental Focus", False), ("Close Combat II", True)):
        support = gd.find_gem(name)
        assert bool(infer_earned_config({}, gem, [], supports=[support], eval_stats=st).get("conditionEnemyChilled")) == chills
        flagged = replace(st, cannot_chill=not chills)
        cfg, _ = earned({}, gem, [support], [], flagged, group_witnesses=[main], game_data=gd)
        assert bool(cfg.get("conditionEnemyChilled")) == chills


FLASK = {"mana": dict(capacity=75, cost=10, duration=3, amount=600, gain=1, regen=0)}


def test_curses_and_offerings_pay_mana_from_the_same_budget_as_the_main_skill():
    from poe2_engine.rotation_optimizer import mana_income, mana_sustainability_factor, utility_upkeep
    curse = GroupWitness(index=2, label="Curse", gem_name="Despair", mana_cost=300, duration=10, is_curse=True)
    offering = GroupWitness(index=3, label="Utility", gem_name="Pain Offering", mana_cost=240, duration=8, is_minion=True)
    aura = replace(curse, index=4, is_reservation=True)
    clear = replace(curse, index=5, label="Clear (Other)")
    assert utility_upkeep([curse, offering, aura, clear]) == 60
    assert utility_upkeep([curse, offering], one_button=True) == 0
    st = stats(manaRegen=100, manaUnreserved=600, manaCost=60, speed=2)
    share = lambda s: mana_sustainability_factor(s.mana_cost, s.speed, s)[0]
    assert mana_income(st, 60) == 110 and share(st) == pytest.approx(110 / 120)
    cursed = replace(st, upkeep_mana=60)
    assert share(cursed) == pytest.approx(50 / 120)
    # Seven whole uses of 600 mana in a minute add 70 per second.
    assert mana_income(replace(cursed, recovery_flasks=FLASK), 60) == 120
    assert share(replace(cursed, recovery_flasks=FLASK)) == 1
    assert share(replace(cursed, recovery_flasks={})) == pytest.approx(50 / 120), "an empty slot helps nobody"


def test_the_boss_fight_charges_utility_casts_every_second():
    from poe2_engine.sim import simulate_boss_encounter
    st = stats(life=1e6, lifeUnreserved=1e6, mana=300, manaUnreserved=300, manaCost=50, speed=2, manaRegen=110, effectiveDPS=60_000)
    st = replace(st, recovery_flasks={})
    up = [simulate_boss_encounter(replace(st, upkeep_mana=u), "ladder_xesht", runs=6, seed=3).mana_uptime for u in (0, 60)]
    assert up[0] == 1 > up[1] + .2
    flask = replace(st, upkeep_mana=60, recovery_flasks=FLASK)
    assert simulate_boss_encounter(flask, "ladder_xesht", runs=6, seed=3).mana_uptime > up[1]


def test_kurgals_leash_needs_a_command_that_a_lone_boss_allows(worker):
    """Death Storm needs a fallen Skeleton and Explosive Demise a weakened Minion; Official mode gates unverified Kurgal's Leash."""
    from poe2_engine.research_search import experiment
    gems = lambda *names: dict(gems=[dict(name=n, level=20, quality=0) for n in names], includeInFullDPS=True)
    staff = [{"slot": "Weapon 1", "raw": "Rarity: NORMAL\nRattling Sceptre\nImplicits: 0"}]
    # Official mode: zero unverified credit across all minions
    for n in ("Skeletal Brute", "Skeletal Sniper", "Skeletal Storm Mage", "Skeletal Arsonist"):
        assert (price(worker, gems(n, "Kurgal's Leash"), items=staff).stats.effective_dps
                == price(worker, gems(n), items=staff).stats.effective_dps), n
    with experiment({"kurgals_leash_command_uptime"}):
        gain = {n: price(worker, gems(n, "Kurgal's Leash"), items=staff).stats.effective_dps
                / price(worker, gems(n), items=staff).stats.effective_dps
                for n in ("Skeletal Brute", "Skeletal Sniper", "Skeletal Storm Mage", "Skeletal Arsonist")}
        assert gain["Skeletal Brute"] > 1.1 and gain["Skeletal Sniper"] > 1.1
        assert gain["Skeletal Storm Mage"] == gain["Skeletal Arsonist"] == 1


def test_bombs_of_a_skeletal_arsonist_do_not_explode_gas_clouds(worker):
    from poe2_engine.research_search import experiment
    gems = lambda name: dict(gems=[dict(name=name, level=20, quality=0)], includeInFullDPS=name == "Skeletal Sniper", autoBestMinionSkill=True)
    talisman = [{"slot": "Weapon 1", "raw": "Rarity: NORMAL\nChangeling Talisman\nImplicits: 0"}]
    sniper = lambda *others: price(worker, gems("Skeletal Sniper"), *map(gems, others), items=talisman).stats.effective_dps
    alone = sniper()
    assert alone > 0 and sniper("Skeletal Arsonist") == alone and sniper("Rolling Magma") == alone
    with experiment({"gas_cloud_detonation"}):
        assert sniper("Skeletal Arsonist") == alone and sniper("Rolling Magma") > 1.5 * alone


def test_hand_of_chayula_is_a_strike_that_breaks_the_crystal(gd):
    """"Dash to an enemy and Strike them". Other Meta skills only trigger what sits in their sockets; gated behind official_credit."""
    from poe2_engine.research_search import experiment
    from poe2_engine.rotation_optimizer import crystal_breaker
    gem, st = gd.find_gem("Frozen Locus"), stats(speed=2)
    hand = GroupWitness(index=2, label="Curse", gem_name="Hand of Chayula", speed=1.4, average_damage=45_000, is_meta=True)
    assert crystal_breaker(gem, st, [hand]) is None, "unverified rule earns zero Official credit"
    with experiment({"frozen_locus_breaking_hit"}):
        assert crystal_breaker(gem, st, [hand]) is hand
        assert crystal_breaker(gem, st, [replace(hand, average_damage=15_000)]) is None, "the crystal survives a weak hit"
        assert crystal_breaker(gem, st, [replace(hand, gem_name="Cast on Freeze")]) is None
        assert crystal_breaker(gem, st, [hand], one_button=True) is None


def test_embers_wait_until_the_player_stops_casting(worker):
    """"Recasting this spell resets the duration for all active Embers". Each Ember fired strengthens the next."""
    plain = price(worker, group("Ember Fusillade")).stats
    better = price(worker, {"gems": [{"name": "Ember Fusillade", "level": 20, "quality": 20}]}).stats
    assert plain.speed == pytest.approx(1.613, abs=.002), "2.5 casts per second without the pause"
    # 261.08 before resistance. The ladder bosses average 24% to fire.
    assert plain.average_damage == pytest.approx(261.08 * .76 * (1 + .05 * 9 / 2), rel=.01)
    assert better.speed == plain.speed and better.average_damage > 1.05 * plain.average_damage


def test_the_strongest_poison_is_rarely_both_the_best_roll_and_a_critical_one(worker):
    """One Poison counts, and four or five shots are active, of which one in five misses. Preview's own estimate shows with a typed stack count."""
    import random
    shot = group("Lightning Arrow")
    bow = {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Bow\nWarmonger Bow\n--------\nImplicits: 0\n"
           "Adds 50 to 450 Physical Damage\n+30% to Critical Hit Chance\n100% chance to Poison on Hit\n"}

    def poison(count=0):
        s = price(worker, shot, items=[bow], config={"multiplierPoisonOnEnemy": count} if count else {}).stats
        return s.poison_dps, s
    exact, s = poison()
    crit, active = s.crit_chance / 100, s.speed * 4
    assert crit == pytest.approx(.28) and active == pytest.approx(4.8) and s.hit_chance == 80
    # Preview: middle roll for one Poison, 6/7 of the range for the best of six, each with its share of double damage.
    middle, high = poison(1)[0] / (1 + crit), poison(6)[0] / (2 - (1 - crit) ** 6)
    width = (high - middle) / (6 / 7 - 1 / 2)
    r = random.Random(1)
    one = lambda: (middle + width * (r.random() - .5)) * (2 if r.random() < crit else 1)
    best = [max((one() for _ in range(5 if r.random() < .8 else 4) if r.random() < .8), default=0) for _ in range(60_000)]
    assert exact == pytest.approx(sum(best) / len(best), rel=.01)


def test_a_part_that_poisons_without_a_hit_is_never_critical(worker):
    """The burst of Poisonburst Arrow carries the same flag as gas clouds, whose panel shows no critical section."""
    bow = lambda crit: {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Bow\nWarmonger Bow\n--------\nImplicits: 0\n"
                        f"Adds 50 to 450 Physical Damage\n+{crit}% to Critical Hit Chance\n"}
    burst, arrow = group("Poisonburst Arrow"), group("Poisonburst Arrow")
    burst["gems"][0]["statSet"] = 2
    cloudy = [price(worker, burst, items=[bow(c)]).stats for c in (1, 40)]
    assert cloudy[0].poison_dps > 0 and cloudy[0].poison_dps == pytest.approx(cloudy[1].poison_dps)
    assert cloudy[1].crit_chance == 0
    hits = [price(worker, arrow, items=[bow(c)]).stats for c in (1, 40)]
    assert hits[1].crit_chance > 30 and hits[1].average_damage > 1.2 * hits[0].average_damage, "the arrow hits"


def test_pustules_grow_only_on_a_paid_cloud_and_a_verified_rule(gd, worker, monkeypatch):
    from poe2_engine import official_credit
    from poe2_engine.verifier import verify_build_spec
    bow = {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Bow\nWarmonger Bow\n--------\nImplicits: 0\n"
                                      "Adds 100 to 300 Physical Damage\n"}

    def check(*others, **extra):
        spec = {"classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": [bow], "mainSocketGroup": 1,
                "offenseProfile": "poison", "config": {"enemyIsBoss": "Pinnacle"},
                "skills": [{**group("Toxic Growth"), "label": "Main"}, *others], **extra}
        r = verify_build_spec(worker, gd, spec, gd.find_gem("Toxic Growth"), one_button=bool(extra.get("one_button")))
        return r.witnessed_config.get("pustuleDamageTaken"), r.raw_pob_dps, r.freeze_duty_cycle.duty_cycle_mult
    cloud = {**group("Gas Arrow"), "label": "Combo (Gas Arrow)"}
    grown, alone = check(cloud), check()
    real = official_credit.allowed
    with monkeypatch.context() as m:
        m.setattr(official_credit, "allowed", lambda rule, *a, **k: rule != "toxic_growth_outside_poison" and real(rule, *a, **k))
        closed = check(cloud)
    assert closed[0] is None and grown[0] == 100 and grown[1] > 4 * closed[1], "an unverified rule earns nothing"
    assert grown[2] < .9 * alone[2], "the cloud costs time and mana"
    spare = {**bow, "slot": "Weapon 1 Swap"}
    main = {**group("Toxic Growth"), "label": "Main", "set1": True, "set2": False}
    other_set = check(items=[bow, spare], activeWeaponSet=1, skills=[main, {**cloud, "set1": False, "set2": True}])
    assert other_set[0] is None, "a cloud of the other weapon set is not assumed under the pustules"
    for idle in (alone, check({**cloud, "enabled": False}), check(cloud, one_button=True),
                 check({**cloud, "label": "Spirit (Gas Arrow)"})):
        assert idle[0] is None and idle[1] < closed[1] * 1.01


def test_a_part_of_a_skill_is_paid_only_with_what_it_needs(gd):
    from poe2_engine.optimizer import _default_stat_set_for_gem
    part = lambda name, **k: _default_stat_set_for_gem(gd.find_gem(name), "lightning", **k)
    assert part("Falling Thunder") == 1, "it fires no projectile without Power Charges"
    assert part("Falling Thunder", has_power_charges=True) == 2
    assert part("Shockwave Totem") == 1, "the totem cannot create the Jagged Ground that would erupt"
    assert part("Siege Ballista") == 2
    assert part("Rapid Assault") == 2 and part("Rapid Assault", has_detonator=True) == 3, "one of six stabs is not a use"
    assert part("Cluster Grenade") == 1, "the grenade itself, not one of the small ones it throws out"


def test_perfect_timing_is_paid_by_one_rule(gd, monkeypatch):
    from poe2_engine import official_credit
    part = lambda name, **k: _default_stat_set_for_gem(gd.find_gem(name), **k)
    names = ("Snipe", "Perfect Strike", "Gathering Storm", "Glacial Cascade")
    assert [part(n, has_freeze_enabler=True) for n in names] == [3, 1, 2, 1], "no 1.0 film counts Perfect Strike"
    monkeypatch.setattr(official_credit, "allowed", lambda *_, **__: False)
    assert [part(n, has_freeze_enabler=True) for n in names] == [1, 1, 1, 1]
    monkeypatch.setattr(official_credit, "allowed", lambda rule, *_, **__: rule == "perfect_timing_release")
    assert [part(n) for n in names] == [2, 2, 2, 1] and part("Snipe", has_freeze_enabler=True) == 3
    monkeypatch.setattr(official_credit, "allowed", lambda rule, *_, **__: rule == "own_parts_at_once")
    assert [part(n) for n in names] == [1, 1, 1, 1]


def test_only_the_counted_share_of_releases_lands_the_timed_part(gd, monkeypatch):
    from types import SimpleNamespace as S
    from poe2_engine import official_credit, rotation_optimizer as rot
    snipe, bow = gd.find_gem("Snipe"), gd.find_gem("Ice Shot")
    factor = lambda ratio, gem=snipe, target="boss": rot.timed_release_factor(gem, S(untimed_ratio=ratio), target)
    assert factor(1.0) == 1.0, "a plain release is paid as before"
    monkeypatch.setattr(official_credit, "allowed", lambda *_, **__: False)
    assert factor(0.25) == 0.25, "until the rule is verified a timed part earns no more than the plain one"
    monkeypatch.setattr(official_credit, "allowed", lambda rule, *_, **__: rule == "perfect_timing_release")
    monkeypatch.setitem(rot.TIMED_RELEASES, "Snipe", (0.6, 0.2))
    assert factor(0.25) == pytest.approx(0.7) and factor(0.25, target="pack") == pytest.approx(0.4)
    assert factor(0.0) == 0.6, "an unmeasured plain release pays nothing"
    assert factor(0.25, bow) == 0.25, "a skill without a count has no share"


def test_one_snipe_for_each_freeze_waits_for_its_rules(gd, monkeypatch):
    from poe2_engine import official_credit, rotation_optimizer as rot
    from poe2_engine.combat_mechanics import freeze_interval
    gem, st = gd.find_gem("Ice Shot"), stats()
    main = GroupWitness(index=1, label="Main", gem_name="Ice Shot", speed=2., freeze_buildup_per_use=10.)
    snipe = GroupWitness(index=2, label="Boss Payoff (Snipe)", gem_name="Snipe", speed=1., channel_time=1., mana_cost=20.,
                         average_damage=5e5, frozen_part_damage=4e6, consumes_freeze=True)
    pay = lambda *groups, bow=main, **kw: evaluate_paid_boss_cycle(gem, [], st, [bow, *groups], gd, **kw)
    plain = pay(replace(snipe, frozen_part_damage=0.))
    assert pay(snipe).freeze_release_index == 2, "both rules are verified"
    spell = replace(main, gem_name="Frostbolt")
    assert rot.frozen_snipe(gd.find_gem("Frostbolt"), [spell, snipe]) is None, "films show bow attacks only"
    real = official_credit.allowed
    monkeypatch.setattr(official_credit, "allowed", lambda rule, part, **k: real(rule, part, **k) and rule not in (
        "boss_frozen_uptime", "perfect_timing_release"))
    with official_credit.trace() as asked:
        assert pay(snipe) == plain, "nothing is paid with both rules closed"
    assert {row.rule_id for row in asked} & {"boss_frozen_uptime", "perfect_timing_release"}
    for closed in ("boss_frozen_uptime", "perfect_timing_release"):
        monkeypatch.setattr(official_credit, "allowed", lambda rule, *_, closed=closed, **__: rule != closed)
        assert pay(snipe).freeze_release_index == 0

    monkeypatch.setattr(official_credit, "allowed", lambda rule, *_, **__: rule in (
        "boss_frozen_uptime", "perfect_timing_release"))
    paid = pay(snipe)
    every = freeze_interval(20.)
    assert paid.freeze_release_index == 2 and paid.freeze_release_seconds == pytest.approx(every, abs=.01)
    hit = rot.CONSUMED_FREEZES * 4e6
    assert paid.realized_paid_dps == pytest.approx(1e6 * (1 - 1 / every) + hit / every, rel=1e-3)
    assert pay(snipe, replace(snipe, index=3)).realized_paid_dps <= paid.realized_paid_dps, "one Freeze is paid once"
    assert pay(snipe, bow=replace(main, freeze_buildup_per_use=1e4)).freeze_release_seconds > 4, "the threshold grows"
    for bow, group, kw in (
            (replace(main, freeze_buildup_per_use=0.), snipe, {}),  # cannot Freeze
            (main, snipe, {"one_button": True}), (main, replace(snipe, channel_time=3.8), {}),
            (main, replace(snipe, trigger_rate=1.), {}), (replace(main, weapon_set=1), replace(snipe, weapon_set=2), {}),
            (main, replace(snipe, average_damage=0., frozen_part_damage=1e4), {})):  # weaker than what the main skill deals meanwhile
        assert pay(group, bow=bow, **kw).freeze_release_index == 0
    bomb = GroupWitness(index=4, label="Combo (Frost Bomb)", gem_name="Frost Bomb", speed=1., freeze_buildup_per_use=60.)
    assert pay(snipe, bomb).freeze_release_seconds == paid.freeze_release_seconds, "only the main skill's own Freeze counts"
    own = GroupWitness(index=1, label="Main", gem_name="Snipe", speed=1., channel_time=1., consumes_freeze=True)
    both = evaluate_paid_boss_cycle(gd.find_gem("Snipe"), [], replace(st, consumes_freeze=True), [
        own, snipe, replace(main, index=3)], gd)
    assert both.freeze_release_index == 0, "a main skill that Consumes the Freeze leaves none"

    share = paid.duty_cycle_mult
    more, rest = rot.with_all_parts(st, gem, [main, snipe], share)
    assert share > 1 == rest and more.effective_dps == pytest.approx(1e6 * share)
    assert rot.with_all_parts(st, gem, [main], share)[0].effective_dps == 1e6, "nobody else gets more than the whole time"


def test_a_payoff_never_comes_faster_than_the_boss_can_be_frozen_again(gd):
    from poe2_engine.combat_mechanics import freeze_interval
    snipe = GroupWitness(index=1, label="Main", gem_name="Snipe", speed=1., channel_time=1., consumes_freeze=True)
    primer = GroupWitness(index=2, label="Primer", gem_name="Escape Shot", speed=2., average_damage=1e4)
    for buildup in (5., 20., 60., 100.):
        paid = evaluate_paid_boss_cycle(gd.find_gem("Snipe"), [], stats(consumesFreeze=True, averageDamage=5e6), [
            snipe, replace(primer, freeze_buildup_per_use=buildup)], gd)
        cycle, every = paid.setup_seconds + paid.payoff_seconds + paid.plain_seconds, freeze_interval(2 * buildup)
        assert every <= cycle + 1e-6 < every + 1, "at most one use of the primer longer"
        assert paid.setup_seconds >= every - 4 - 1e-6, "a Frozen boss collects no buildup"
        assert paid.plain_hit < 5e6 and paid.plain_seconds == 3, "the main skill goes on, without the bonus"


def test_the_bridge_reports_what_a_second_snipe_does_to_a_frozen_enemy(worker):
    bow = {"slot": "Weapon 1", "raw": "Rarity: NORMAL\nShortbow\nImplicits: 0"}
    found = price(worker, group("Ice Shot"), group("Snipe"), items=[bow], includeGroupWitness=True)
    first, second = sorted(found.group_witnesses, key=lambda g: g.index)
    assert first.frozen_part_damage == 0 and second.gem_name == "Snipe"
    assert second.frozen_part_damage > 6 * second.average_damage > 0
    alone = price(worker, group("Snipe"), items=[bow], includeGroupWitness=True).group_witnesses[0]
    assert alone.frozen_part_damage == 0


def test_the_bridge_reports_what_a_frenzy_charge_does_to_a_lance(worker):
    spear = {"slot": "Weapon 1", "raw": "Rarity: NORMAL\nHardwood Spear\nImplicits: 0"}
    lance = lambda *more: price(worker, group("Glacial Lance"), *more, items=[spear], includeGroupWitness=True).group_witnesses
    main = next(g for g in lance(group("Combat Frenzy")) if g.index == 1)
    assert 1.5 < main.charged_part_damage / main.average_damage < 3.5
    assert 6 < main.frenzy_cooldown < 8.1, "8 s at level 1, 6.1 s at level 20"
    alone = lance()[0]
    assert alone.charged_part_damage == alone.frenzy_cooldown == 0


def test_a_timed_part_brings_the_damage_of_its_plain_release():
    from poe2_engine.pob_runtime import EvaluationResult
    def ratio(stats, *witnesses):
        return EvaluationResult.from_raw({"ok": True, "mainSkillName": "Snipe", "stats": stats,
                                          "groupWitnesses": list(witnesses)}).stats.untimed_ratio
    timed = {"index": 1, "label": "", "gemName": "Snipe", "averageDamage": 400, "timedPart": True, "untimedDamage": 100}
    assert ratio({}) == 1.0 and ratio({"timedPart": False}, dict(timed, index=2)) == 1.0
    assert ratio({"timedPart": True}, timed) == 0.25
    assert ratio({"timedPart": True}, dict(timed, index=3)) == 0.25, "an import keeps its own order of groups"
    assert ratio({"timedPart": True}) == 0.0, "a fast evaluation has no witness"
    assert ratio({"timedPart": True}, dict(timed, untimedDamage=0)) == 0.0
    assert ratio({"timedPart": True}, dict(timed, untimedDamage=900)) == 0.0, "a stronger plain part is not a timed one"


# Skills that a plain build is paid for with less than their strongest part, and why. A new entry needs a reason.
WEAKER_PART = {
    "needs a prepared enemy or ground": """Blood Hunt, Boneshatter, Concussive Trap, Cross Slash, Cyclone, Earthshatter,
        Engage, Ethereal Knives, Fangs of Frost, Fragmentation Rounds, Glacial Bolt, High Velocity Rounds, Magnetic Salvo,
        Pestilent Volley, Shockchain Arrow, Shockwave Totem, Siphoning Strike, Wing Blast""",
    "spends Rage or a charge": "Furious Slam, Glacial Lance, Oil Barrage",
    "needs a Detonator": "Gas Arrow, Rapid Assault, Storm Lance, Stormblast Bolts",
    "lands later, waits for own_second_part": """Earthquake, Explosive Spear, Ice Shards, Siege Cascade, Stormcaller Arrow,
        Toxic Growth""",
    "waits for perfect_timing_release, or for a Freeze": "Perfect Strike, Snipe",
    "ends a series, waits for own_parts_at_once": "Ice Strike, Perforate, Primal Strikes, Tempest Flurry",
    "only at the end of its reach, waits for own_parts_at_once": "Glacial Cascade",
    "comes once per charge, waits for own_parts_at_once": "Stampede",
    "another part is paid that has no base damage": "Essence Drain, Molten Forge",
}
# The part list holds the triggered second effect of these gems. No code can pick a part of the first one.
UNSEEN_PARTS = {"Blade Plunge", "Blade of Night", "Bloodied Blade", "Earthrend", "Sand Scour"}


def test_the_paid_part_is_the_strongest_or_has_a_reason(gd):
    """Compares base damage at level 20. A wrong pick makes a whole skill look weak and the search drops it unseen."""
    import re
    from poe2_engine.config import POB_SRC
    from poe2_engine.optimizer import is_viable_main_skill
    data, effects = POB_SRC / "Data", {}
    number = r"[^\n]*?baseMultiplier = ([\d.]+)"
    for attribute in ("dex", "int", "str"):
        text = (data / "Skills" / f"act_{attribute}.lua").read_text(encoding="utf-8")
        for block in re.split(r'\nskills\["', text)[1:]:
            name, _, block = block.partition('"]')
            head, _, sets = block.partition("\n\tstatSets = {")
            own = re.search(r"\n\t\t\[20\] = \{" + number, head)
            effects[name] = parts = []
            for part in re.split(r"\n\t\t\[\d+\] = \{\n", sets)[1:]:
                spell = "spell_minimum_base_" in part and re.search(r"\n\t{4}\[20\] = \{ ([\d.]+), ([\d.]+)", part)
                found = re.search(r"\n\t{4}\[20\] = \{" + number, part) or own
                size = sum(map(float, spell.groups())) if spell else float(found[1]) if found else 0.
                parts.append((re.search(r'label = "([^"]*)"', part)[1], 0. if '"base_deal_no_damage"' in part else size))
    second = dict(re.findall(r'grantedEffectId = "(\w+)",\s*additionalGrantedEffectId1 = "(\w+)"',
                             (data / "Gems.lua").read_text(encoding="utf-8")))
    weaker, unseen, checked = set(), set(), 0
    for gem in gd.gems_by_name.values():
        if gem.is_support or not is_viable_main_skill(gem):
            continue
        labels = [s["label"] for s in gem.stat_sets or ()]
        first = effects.get(gem.granted_effect_id, [])
        if len(first) > 1 and [name for name, _ in first] != labels and any(size for _, size in first):
            unseen.add(gem.name)
        parts = next((p for p in (first, effects.get(second.get(gem.granted_effect_id), []))
                      if len(p) > 1 and [name for name, _ in p] == labels), None)
        if parts:
            checked += 1
            if max(size for _, size in parts) > 1.1 * parts[(_default_stat_set_for_gem(gem) or 1) - 1][1]:
                weaker.add(gem.name)
    assert checked > 80
    assert weaker == {name.strip() for names in WEAKER_PART.values() for name in names.split(",")}
    assert unseen == UNSEEN_PARTS


def test_twelve_pustules_are_alive_at_most(gd):
    from poe2_engine.gas_rotation import pustules_kept
    gem, burst = gd.find_gem("Toxic Growth"), GroupWitness(index=1, label="Main", gem_name="Toxic Growth", stat_set=2)
    kept = lambda speed, count, main=burst: pustules_kept(
        gem, replace(stats(), speed=speed, projectile_count=1.), [replace(main, projectile_count=count)])
    assert kept(1., 4.) == 1 and kept(5., 6.) == pytest.approx(12 / 48)
    assert kept(5., 6., replace(burst, stat_set=1)) == 1, "the impact needs no fuse"


def test_shield_recharges_from_the_last_hit_and_not_only_on_the_way(gd):
    """A pack that dies without hitting back gives the shield time. A shield paid out by the skill gets none."""
    from poe2_engine.sim import simulate_map_run
    gem = gd.find_gem("Ice Nova")
    st = replace(stats(speed=1.0), effective_dps=3e5, life=800., energy_shield=6000., es_recharge_rate=900., es_recharge_delay=3.,
                 fire_res=75., cold_res=75., lightning_res=75., chaos_res=60., phys_max_hit=6800., min_ele_max_hit=27200.)
    run = lambda s: simulate_map_run(s, main_gem=gem, runs=120, seed=3)
    free, paid, never = run(st), run(replace(st, es_per_second_cost=300.0)), run(replace(st, es_recharge_rate=0.))
    assert free.travel_seconds < .9 * paid.travel_seconds, "no pause on the way for a shield that refills in the fight"
    assert free.deathless_rate > .95 and never.deathless_rate < .5


def test_an_energy_shield_cost_is_paid_from_the_pool_and_its_recharge():
    from poe2_engine.rotation_optimizer import energy_shield_plan, energy_shield_share
    from poe2_engine.sim import simulate_boss_encounter
    from test_sim_v3 import _make_stats
    pool = dict(energy_shield=3000., es_recharge_rate=1000., es_recharge_delay=2., speed=2., skill_flags={"channel": True})
    free, paid = BuildStats.from_dict({}), BuildStats.from_dict({})
    free, paid = replace(free, **pool), replace(paid, es_per_second_cost=250., **pool)
    assert energy_shield_plan(free) == (1., 0.)
    share, pause = energy_shield_plan(paid)
    assert .5 < share < .9 and pause > 2, "a pause lasts longer than the delay"
    # The pause pays exactly for the rest: pool + recharge = cost x time in use.
    rests = round(60 * (1 - share) / pause)
    assert 3000 + 1000 * rests * (pause - 2) == pytest.approx(250 * 60 * share, rel=.01)
    assert energy_shield_plan(replace(paid, es_recharge_rate=0.))[0] == pytest.approx(3000 / 250 / 60)
    assert energy_shield_plan(replace(paid, es_regen=300.))[0] == 1
    assert energy_shield_share(paid, share / 2) == 1, "a pause for mana refills the shield as well"
    fights = [simulate_boss_encounter(
        _make_stats(effective_dps=500_000, energy_shield=9000., es_recharge_rate=1500., es_per_second_cost=cost,
                    skill_flags={"channel": True}), "pinnacle_boss", runs=60, seed=5) for cost in (0., 400.)]
    assert fights[1].avg_ttk_seconds > 1.1 * fights[0].avg_ttk_seconds
    assert fights[1].survival_rate < fights[0].survival_rate, "the shield that pays does not protect"


def test_a_living_bomb_needs_another_hit_that_sets_it_off(gd):
    from poe2_engine.research_search import experiment

    gem, st = gd.find_gem("Living Bomb"), stats()
    main = GroupWitness(index=1, label="Main", gem_name="Living Bomb", speed=2.)
    bolt = GroupWitness(index=2, label="Combo (Comet)", gem_name="Comet", speed=1., average_damage=50_000.)
    pay = lambda *groups, **kw: evaluate_paid_boss_cycle(gem, [], st, [main, *groups], gd, **kw)
    assert pay().realized_paid_dps == pay(bolt, one_button=True).realized_paid_dps == 0
    # Official mode: unverified `living_bomb_fire_pickup` boss threshold detonation earns 0 until verified!
    assert pay(bolt).realized_paid_dps == 0.0
    # Experimental mode: 142,606 damage take three hits: half a second to plant, three to fill, for one blast and the three hits.
    with experiment({"living_bomb_fire_pickup"}):
        assert pay(bolt).realized_paid_dps == pytest.approx((5e5 + 1.5e5) / 3.5, rel=.02)
        assert pay(replace(bolt, average_damage=5_000.)).realized_paid_dps == 0, "the seed is gone after 15 seconds"


def test_a_burn_outlasts_the_release_of_flameblast(gd):
    from poe2_engine.scoring import lasting_share, realized_cycle_dps_multiplier
    gem = gd.find_gem("Flameblast")
    hits = realized_cycle_dps_multiplier(gem, 5.)
    assert hits == pytest.approx(2 / 2.6)
    burning = replace(stats(), effective_dps=1e6, total_dot_dps=6e5)
    assert realized_cycle_dps_multiplier(gem, 5., lasting_share(burning)) == pytest.approx(.6 + .4 * hits)


def test_a_boss_fight_starts_with_one_reloaded_clip():
    from poe2_engine.sim import _ClipClock
    gun = replace(stats(), clip_bonus=1.65, clip_parts=[[8., 1.]], bolt_count=100., firing_rate=22., effective_reload_time=.33)
    assert _ClipClock.of(replace(gun, clip_bonus=0.)) is None
    clock = _ClipClock.of(gun)
    steps = [clock.advance(.1, 1.) for _ in range(4000)]
    assert sum(steps[2000:]) / 2000 == pytest.approx(1, abs=.05), "steady fire is what the price holds"
    assert sum(steps[:50]) / 50 < .85
    for _ in range(100):
        clock.advance(.1, 0.)
    assert sum(clock.advance(.1, 1.) for _ in range(30)) / 30 < .6, "nothing was reloaded while the boss was immune"


def test_the_price_uses_the_affinity_of_the_final_build(worker, gd, monkeypatch):
    from poe2_engine import combat_mechanics
    from poe2_engine.verifier import verify_build_spec
    counts = iter([187, 101])
    monkeypatch.setattr(combat_mechanics, "paid_affinity", lambda *_: next(counts, 101))
    spec = dict(classId=2, ascendancyId=0, level=90, nodes=[], items=[STAFF], mainSocketGroup=1, activeWeaponSet=1,
                config={"enemyIsBoss": "Pinnacle"}, skills=[group("Falling Thunder"), group("Trinity", label="Spirit (Trinity)")])
    report = verify_build_spec(worker, gd, spec, gd.find_gem("Falling Thunder"))
    assert report.witnessed_config["configResonanceCount"] == 101


@pytest.mark.parametrize("final, paid", [(18., True), (14., False), (0., False)])
def test_shock_is_checked_again_with_the_earned_conditions(gd, final, paid):
    """Exposure and charges raise the chance to Shock. At 0.8 uses a second 18% keep the boss Shocked for 72% of the time."""
    from poe2_engine.pob_runtime import EvaluationResult
    from poe2_engine.verifier import verify_build_spec
    seen = []

    def evaluate(spec, **_):
        cfg = spec["config"]
        seen.append(dict(cfg))
        shocked = bool(cfg.get("conditionEnemyShocked"))
        st = replace(BuildStats.from_dict({}), equipped_weapon1_type="Wand", life=1500, energy_shield=4000, speed=.8,
                     effective_dps=60000. if shocked else 50000., shock_chance=final if len(seen) > 1 else min(final, 10.))
        return EvaluationResult(ok=True, character_level=90, class_name="Witch", ascendancy_name="Infernalist",
                                main_skill_name="Comet", used_passives=90, used_ascendancy=8, stats=st)

    spec = {"nodes": [], "items": [], "mainSocketGroup": 1, "activeWeaponSet": 1, "skills": [{"gems": [{"name": "Comet"}]}]}
    report = verify_build_spec(SimpleNamespace(evaluate_spec=evaluate), gd, spec, gd.find_gem("Comet"),
                               run_partner_ablation=False, inspect_roundtrip_xml=False)
    assert not seen[0].get("conditionEnemyShocked") and bool(report.witnessed_config.get("conditionEnemyShocked")) is paid
    assert report.witnessed_effective_dps == pytest.approx((60000 if paid else 50000) * report.freeze_duty_cycle.duty_cycle_mult)


def test_maps_decide_between_the_best_clear_skills():
    from dataclasses import dataclass
    from poe2_engine.trainer import CLEAR_GROUP_COST, _fastest_clear

    @dataclass
    class Encounter:
        active_clear_gem: object
        map_eval_for_sim: object
        clear_geometry: object = None
        pack_clear_options: object = None

        def simulate(self, **_):
            return SimpleNamespace(combined_sim_score=self.map_eval_for_sim.score, mapper_sim_score=0.)
    skill = lambda name, score, extra: (name and SimpleNamespace(name=name), SimpleNamespace(stats=None, score=score), extra)
    pick = lambda *options: _fastest_clear(Encounter(None, None), options, lambda clear, solo: [solo]).map_eval_for_sim.score
    assert pick(skill(None, 50, False), skill("Volcano", 60, True), skill("Fireball", 55, True)) == 60
    assert pick(skill(None, 50, False), skill("Volcano", 50 + CLEAR_GROUP_COST / 2, True)) == 50, "not worth another button"


def test_a_partner_that_needs_the_same_hands_adds_no_full_rate_damage():
    from poe2_engine.rotation_optimizer import share_partner_time
    skills = lambda: [{"label": f"Co-DPS ({n})", "includeInFullDPS": True} for n in (
        "Lightning Rod [lightning_rod]", "Sunder [wall_shatter]", "Tempest Bell [tempest_bell]", "Dark Effigy [chaos_dot]")]
    added = {}
    for main in ("Forge Hammer", "Shield Wall"):
        groups = skills()
        share_partner_time(SimpleNamespace(name=main), groups)
        added[main] = [g["includeInFullDPS"] for g in groups]
        assert [g["label"][:6] == "Co-DPS" for g in groups] == added[main]
    assert added == {"Forge Hammer": [False, False, True, True], "Shield Wall": [False, True, True, True]}


def test_a_clear_skill_has_to_be_usable_and_gets_no_free_lineage_support(gd, monkeypatch):
    from poe2_engine import optimizer, trainer
    from poe2_engine.pob_runtime import EvaluationResult
    from poe2_engine.rotation_optimizer import optimize_clear_rotation
    linked = {}

    def spec(cls, asc, level, main, supports, *_, **__):
        linked.setdefault(main.name, []).extend(supports)
        return {"skills": [{"gems": [{"name": g.name} for g in (main, *supports)]}]}

    def evaluate(s):
        needs = 86.0 if s["skills"][0]["gems"][0]["name"] in ("Volcano", "Fireball") else 0.0
        return EvaluationResult(True, 95, "", "", "", 0, 0, replace(stats(), str_val=17.0, req_str=needs))
    monkeypatch.setattr(optimizer, "_build_spec_dict", spec)
    monkeypatch.setattr(trainer, "sync_main_skill_stat_set", lambda *a, **k: None)
    options = []
    optimize_clear_rotation(
        SimpleNamespace(evaluate_spec=evaluate, score_supports=lambda **_: {}), gd, None, None,
        SimpleNamespace(character_level=95, support_slots=4, is_ssf=False, max_divines=500., gem_level=20, gem_quality=20),
        gd.find_gem("Incinerate"), [], [], SimpleNamespace(offense_profile=""),
        SimpleNamespace(main_nodes=[1], weapon_set1_nodes=[], weapon_set2_nodes=[], ascendancy_nodes=[],
                        attribute_choices={}, ws2_evaluation=None), {}, options=options)
    names = [o[0].name for o in options if o[0]]
    assert len(names) == 3 and not {"Volcano", "Fireball"} & set(names), "others take the free places"
    assert all(linked[n] for n in names) and not any(s.is_lineage for n in names for s in linked[n])


def test_a_pack_skill_needs_its_weapon_and_its_own_charges(gd, monkeypatch):
    """Blade Plunge needs a two-handed sword, and Falling Thunder spends all Power Charges with every use."""
    from poe2_engine import melee_cadence, optimizer, trainer
    from poe2_engine.pob_runtime import EvaluationResult
    from poe2_engine.rotation_optimizer import optimize_clear_rotation
    asked = {}

    def evaluate(s):
        name = s["skills"][0]["gems"][0]["name"]
        asked[name] = s["config"]
        return EvaluationResult(True, 95, "", "", "", 0, 0, stats(speed=0. if name == "Blade Plunge" else 1.5))
    monkeypatch.setattr(optimizer, "_build_spec_dict", lambda cls, asc, level, main, supports, *a, **k: {
        "skills": [{"gems": [{"name": main.name}]}], "config": a[6]})
    monkeypatch.setattr(trainer, "sync_main_skill_stat_set", lambda *a, **k: None)
    monkeypatch.setattr(melee_cadence, "spec_attack", lambda worker, spec, ev, *a, **k: (ev, None))

    def priced(main, partner):
        options = []
        optimize_clear_rotation(
            SimpleNamespace(evaluate_spec=evaluate, score_supports=lambda **_: {}), gd, None, None,
            SimpleNamespace(character_level=95, support_slots=4, is_ssf=False, max_divines=500., gem_level=20, gem_quality=20),
            gd.find_gem(main), [], [], SimpleNamespace(offense_profile=""),
            SimpleNamespace(main_nodes=[1], weapon_set1_nodes=[], weapon_set2_nodes=[], ascendancy_nodes=[],
                            attribute_choices={}, ws2_evaluation=None), {"usePowerCharges": True},
            kept_partner_gem=gd.find_gem(partner), options=options)
        return {o[0].name for o in options if o[0]}
    assert "Blade Plunge" not in priced("Skewer", "Blade Plunge") and "Blade Plunge" in asked
    assert "Falling Thunder" in priced("Tempest Flurry", "Falling Thunder")
    assert "usePowerCharges" not in asked["Falling Thunder"] and asked["Tempest Flurry"]["usePowerCharges"]


def test_a_pack_dies_after_whole_uses():
    from poe2_engine.sim import _use_seconds, _whole_uses
    fireball, minion = SimpleNamespace(tags=["spell", "projectile"]), SimpleNamespace(tags=["minion"])
    assert _use_seconds(fireball, stats(speed=2.), .5) == 1.0
    assert _use_seconds(minion, stats(), 1.) == _use_seconds(fireball, stats(skillFlags={"paid_contact_cycle": True}), 1.) == 0
    assert _whole_uses(.4, 1., 29e3, 1e6, 1.) == .4, "one use for the whole pack"
    assert _whole_uses(.4, 1., 29e3, 1e6, 8 / 3) == pytest.approx(.4 + 5 / 3), "the rest of the damage helps nobody else"
    assert _whole_uses(.4, 1., 29e3, 28e3, 1.) == 1.4
    # An ordinary Hit deals two thirds of the mean and leaves the monster alive, a critical one kills it.
    assert _whole_uses(.4, 1., 28e3, 29e3, 1., crit=(.25, 2., 1)) == pytest.approx(1.15)
    assert _whole_uses(.4, 1., 15e3, 29e3, 1., crit=(.25, 2., 1)) == .4, "even an ordinary Hit kills"
    # Two knives in the same monster roll one by one, and one critical of the two is enough.
    assert _whole_uses(.4, 1., 28e3, 29e3, 1., crit=(.25, 2., 2)) == pytest.approx(.4 + .75 ** 2)


def test_a_skill_rolls_its_criticals_as_the_client_says(gd):
    from poe2_engine.sim import _crits
    st = stats(critChance=25., critMultiplier=3.)
    rolls = lambda name, overlap=1.: _crits(gd.find_gem(name), st, overlap)
    assert rolls("Sunder") == (.25, 2., 1), "one roll for a use"
    assert rolls("Rain of Arrows", 3.) == rolls("Oil Barrage") == (0., 0., 1), "Sustained skills roll each time they hit"
    assert rolls("Ethereal Knives", 5.7) == (.25, 2., 6), "projectiles of a player roll one by one"
    assert rolls("Incendiary Shot", 8.4) == (.25, 2., 1), "merged fragments are one Hit"
    assert _crits(gd.find_gem("Skeletal Brute"), replace(st, minion_hit_dps=st.effective_dps, minion_speed=1.), 1.)[0] == 0.


def test_a_burn_needs_its_time_on_a_fresh_pack():
    from poe2_engine.sim import _fresh_burn, _hit_and_burn, _whole_uses
    wall = stats(effectiveDPS=30e3, ailmentDPS=30e3, firstAilmentDPS=12e3, ailmentSeconds=5., critChance=5., critMultiplier=9.)
    hit, burns = _fresh_burn(wall, 1.)
    assert hit == 0 and burns[0] * 30e3 == pytest.approx(12e3 / 1.4 / (.95 + .05 / 9), rel=1e-3), "few Ignites are critical"
    assert burns == sorted(burns) and burns[-1] <= 1, "more uses give the strongest of more Ignites"
    assert _fresh_burn(stats(), 1.) is None and _fresh_burn(replace(wall, burn=object()), 1.) is None
    assert _fresh_burn(replace(wall, effective_dps=60e3), 2.)[0] == .75, "projectiles that overlap leave one Ignite"

    flat = [10e3] * 40
    assert _hit_and_burn(.4, .7, 20e3, 0., flat, 5., 1.) == (2.4, .4), "one use, then two seconds of burning"
    assert _hit_and_burn(.4, .7, 20e3, 0., flat, 5., 2.) == (pytest.approx(3.1), pytest.approx(1.1)), "both halves burn at once"
    assert _hit_and_burn(.4, .7, 20e3, 1e6, flat, 5., 2.)[0] == _whole_uses(.4, .7, 20e3, 1e6, 2.), "the Hit kills"
    assert _hit_and_burn(.4, .1, 20e3, 9e3, flat, 5., 1.) == (pytest.approx(.6), pytest.approx(.5)), "a fast skill hits again"
    assert _hit_and_burn(.4, .7, 60e3, 0., flat, 2., 1.)[1] > .4 + 4 * .7, "an Ignite that runs out has to be renewed"
    assert _hit_and_burn(.4, .1, 1e6, 1e3, [1.] * 40, 5., 1.)[0] == pytest.approx(_whole_uses(.4, .1, 1e6, 1e3, 1.)), "a trace of burning"
    assert _hit_and_burn(.4, 2., 20e3, 21e3, [1.] * 40, 5., 1., 1.9) == (1.9, 1.9), "and it does not shorten a slow attack"
    # A quarter of the Hits is critical and deals three times as much. The mean Hit kills, an ordinary one of 14e3 does not.
    crits = (.25, 2., 1)
    assert _hit_and_burn(.4, 1., 20e3, 21e3, [1.] * 40, 5., 1., 0., crits)[0] == pytest.approx(_whole_uses(.4, 1., 20e3, 21e3, 1., crit=crits)) == pytest.approx(1.15)
    # With an ordinary burn of 12e3 a second the three quarters that took no critical Hit wait half a second.
    burns = [12e3 / ((1 - none) / 3 + none) for none in (.75 ** uses for uses in range(1, 41))]
    assert _hit_and_burn(.4, 1., 20e3, 21e3, burns, 5., 1., 0., crits) == (pytest.approx(.4 + .75 * .5), .4)
    assert _hit_and_burn(.4, .7, 20e3, 0., flat, 5., 1., 0., (0., 2., 1)) == (2.4, .4)


def test_a_burning_pack_takes_longer_than_a_struck_one(gd):
    from poe2_engine.sim import MAP_PROFILES, PackClearOption, _select_best_pack_clear_option, simulate_map_run
    gem = gd.find_gem("Fireball")
    struck = replace(stats(effectiveDPS=60e3, totalDPS=60e3), life=1e6, phys_max_hit=1e6, min_ele_max_hit=1e6, chaos_res=60.,
                     fire_res=75., cold_res=75., lightning_res=75.)
    burning = replace(struck, total_dps=0., total_dot_dps=60e3, ignite_dps=60e3, ailment_dps=60e3, first_ailment_dps=25e3, ailment_seconds=5.)
    seconds = lambda s: simulate_map_run(s, main_gem=gem, profile="waystone_t10", runs=60, seed=3).pack_clear_seconds
    assert seconds(burning) > 1.2 * seconds(struck)
    best = _select_best_pack_clear_option([PackClearOption(gem=gem, stats=s, geometry=None, mode="main") for s in (burning, struck)],
                                          MAP_PROFILES["waystone_t10"], None, "softcore")
    assert best.stats is struck


def test_the_first_ignite_is_weaker_than_the_strongest_of_many(worker):
    s = price(worker, group("Flame Wall"), config={"conditionEnemyIgnited": True}).stats
    assert 0 < s.first_ailment_dps <= s.ailment_dps == pytest.approx(s.ignite_dps, rel=.01) and s.ailment_seconds >= 4


def test_a_bolt_that_bursts_on_terrain_does_not_burst_in_a_pack(gd):
    from poe2_engine.sim import _first_met_reach, _skill_coverage_factor
    from poe2_engine.skill_geometry import resolve_skill_geometry
    piercing = stats(pierceCount=100)
    reach = lambda name, s: _skill_coverage_factor(gd.find_gem(name), 1., s, resolve_skill_geometry(name, eval_stats=s))
    assert reach("Frostbolt", piercing) == reach("Plasma Blast", piercing) == pytest.approx(2.2)
    assert reach("Frostbolt", stats(pierceCount=100, projectileCount=3)) > 2.2, "more bolts reach more"
    assert reach("Fireball", stats()) == pytest.approx(_first_met_reach(1.7)), "Fireball explodes on impact"


def test_a_chained_or_forked_hit_counts_for_what_it_still_deals(gd):
    from poe2_engine.sim import _skill_coverage_factor
    from poe2_engine.skill_geometry import resolve_skill_geometry
    knives = gd.find_gem("Ethereal Knives")
    for by_geometry in (True, False):
        def reach(**kw):
            s = stats(projectileCount=5, **kw)
            return _skill_coverage_factor(knives, 1., s, resolve_skill_geometry(knives.name, eval_stats=s) if by_geometry else None)
        for count, share in (("chainCount", "chainedDamage"), ("forkCount", "forkedDamage")):
            none, full, less = reach(), reach(**{count: 1}), reach(**{count: 1, share: .6})
            assert none < less < full
            assert less - none == pytest.approx(.6 * (full - none))


def test_the_calculator_tells_what_a_later_hit_deals(worker):
    read = lambda *links: price(worker, group("Spark", *links), class_id=7).stats
    plain, chain, fork = read(), read("Chain III"), read("Fork")
    assert (plain.chained_damage, plain.forked_damage) == (1., 1.)
    assert chain.chain_count == 2 and chain.chained_damage == pytest.approx(.6)
    assert fork.fork_count >= 1 and fork.forked_damage == pytest.approx(.7)


def test_monsters_walk_up_and_hit_as_in_the_client():
    from poe2_engine import sim
    assert sim._closing_seconds(1.0) == 0, "nobody has to walk to a melee fighter"
    assert sim._closing_seconds(5.0) == pytest.approx(3.5 / 3.2)
    assert sim._closing_seconds(30.0) == sim._closing_seconds(10.5) == pytest.approx(9 / 3.2), "they notice at 10.5 m"
    assert sim._pack_attacks(8, 1., 1.) == pytest.approx(8 * .8 / 1.56)
    assert sim._pack_attacks(32, 1., 0.) == pytest.approx(2 * sim._pack_attacks(8, 1., 0.)), "not all find room"
    t15 = sim.MAP_PROFILES["waystone_t15"]
    mean = t15.pack_hit * 1.025 * (sim.PHYSICAL_SHARE + sim.ELEMENTAL_SHARE * sim.ELEMENTAL_HIT + .02)
    assert mean == pytest.approx(471, rel=.02)
    boss = t15.boss_profile
    assert 562 <= boss.base_phys_hit <= boss.base_ele_hit <= 1_700 and 1_764 <= boss.slam_phys <= boss.slam_ele <= 4_290


def test_an_ordinary_life_build_survives_t15_and_a_fragile_one_does_not(gd):
    """A filmed 1.0 player with 3,006 life farms T15 maps. With the old hits such a build died in 97 of 100."""
    from poe2_engine.sim import simulate_map_suite
    alive = {}
    for life in (1_000., 3_000.):
        st = replace(stats(), effective_dps=3e5, physical_dps=3e5, life=life, life_regen=.02 * life, energy_shield=0.,
                     fire_res=75., cold_res=75., lightning_res=75., phys_max_hit=life, min_ele_max_hit=4 * life,
                     fire_max_hit=4 * life, cold_max_hit=4 * life, lightning_max_hit=4 * life, chaos_max_hit=life)
        alive[life] = simulate_map_suite(st, main_gem=gd.find_gem("Sunder"), profile="waystone_t15", runs=140, seed=7).deathless_rate
    assert alive[3_000.] > .9 and alive[1_000.] < .4, alive


def test_dead_monsters_stop_attacking():
    from poe2_engine.sim import _attackers_left
    assert _attackers_left(.3, 3., 1.) == 1.0, "a skill that reaches all of them kills them all at the end"
    assert _attackers_left(.3, .2, 4.) == 1.0
    assert _attackers_left(0., 3., 2.) == pytest.approx(.75)
    assert 0.5 < _attackers_left(.3, 3., 100.) < .56


def test_projectiles_that_share_a_target_reach_no_other(gd):
    from poe2_engine.sim import _skill_coverage_factor
    from poe2_engine.skill_geometry import resolve_skill_geometry
    st = stats(projectileCount=10)
    shape = resolve_skill_geometry("Incendiary Shot", eval_stats=st)
    reach = lambda s: _skill_coverage_factor(gd.find_gem("Incendiary Shot"), 1.0, s, shape)
    assert reach(replace(st, can_shotgun=True)) == reach(replace(st, projectile_count=1, can_shotgun=True)) < reach(st)


def test_embers_reach_a_pack_only_after_their_pause():
    from poe2_engine.skill_geometry import resolve_skill_geometry
    assert resolve_skill_geometry("Ember Fusillade").fuse_s == 1.3
    assert resolve_skill_geometry("Ember Fusillade", eval_stats=stats(skillDuration=.9)).fuse_s == .9


def test_an_orb_fires_every_four_seconds_however_fast_it_is_cast(gd):
    from poe2_engine.scoring import realized_cycle_dps_multiplier
    orb = gd.find_gem("Orb of Storms")
    assert [2 * realized_cycle_dps_multiplier(orb, 2.), 3 * realized_cycle_dps_multiplier(orb, 3.)] == [.25, .25]


def test_maps_charge_a_skill_that_is_paid_with_energy_shield(gd):
    from poe2_engine.sim import simulate_map_run
    gem = gd.find_gem("Soul Extraction")
    st = replace(stats(speed=3.0), effective_dps=3e5, life=500., energy_shield=1500., es_recharge_rate=700., es_recharge_delay=2.,
                 fire_res=75., cold_res=75., lightning_res=75., chaos_res=60., phys_max_hit=2000., min_ele_max_hit=8000.)
    run = lambda s: simulate_map_run(s, main_gem=gem, runs=200, seed=3)
    free, paid = run(st), run(replace(st, es_per_second_cost=200.0))
    assert paid.deathless_rate < free.deathless_rate - .2, "a shield that is paid out and not recharged protects less"


def test_a_boss_takes_little_damage_when_the_fight_begins():
    """GGG's 0.4.0 notes: bosses have an anti-burst mechanic that fades. Its size is measured on 1.0 film."""
    from poe2_engine.sim import BOSS_PROFILES, _fresh_boss, simulate_boss_encounter
    assert _fresh_boss(0) == pytest.approx(.14) and _fresh_boss(4.25) == _fresh_boss(60) == 1
    boss = replace(BOSS_PROFILES["pinnacle_boss"], hp=1e6)
    strong = replace(stats(speed=2.0), life=5000., energy_shield=15000., effective_dps=1e7, life_regen=500., fire_res=75., cold_res=75.,
                     lightning_res=75., chaos_res=60., phys_max_hit=1e5, min_ele_max_hit=1e5, chaos_max_hit=1e5, total_ehp=2e5)
    quick, slow = (simulate_boss_encounter(replace(strong, effective_dps=d), boss, runs=30, seed=3).avg_ttk_seconds for d in (1e7, 1e5))
    assert quick > .4, "no boss dies in a tenth of a second"
    plain = 1e6 / 1e5
    assert plain < slow, "a long fight loses about two seconds"


@pytest.mark.parametrize("skill, part, hits", [
    ("Eviscerate", 1, 2), ("Perforate", 1, 1.5), ("Perforate", 2, 1), ("Haemorrhage", 1, 1.5), ("Haemorrhage", 2, 2),
    ("Haemorrhage", 3, 1), ("Charged Slash", 1, 2), ("Charged Slash", 2, 5 / 3)])
def test_both_weapons_hit_only_where_the_client_says_so(worker, gd, skill, part, hits):
    """Client: "Second and third Attack Hit separately with both weapons", "Performs 2 additional Hits while Dual Wielding"."""
    sword = "Rarity: RARE\nTest\nMesser\nQuality: 20\nLevelReq: 0\nImplicits: 0"
    shield = "Rarity: RARE\nTest\nBlacksteel Tower Shield\nQuality: 0\nLevelReq: 0\nImplicits: 0"

    def per_use(second):
        gem = gd.find_gem(skill)
        r = worker.evaluate_spec(dict(
            classId=2, level=95, nodes=[], mainSocketGroup=1, config=dict(enemyIsBoss="None", enemyDistance=100),
            items=[dict(slot="Weapon 1", raw=sword), dict(slot="Weapon 2", raw=second)],
            skills=[dict(enabled=True, includeInFullDPS=True, gems=[dict(id=gem.id, name=gem.name, level=20, statSet=part)])]))
        assert r.ok, r.error
        return r.stats.total_dps / r.stats.average_damage / r.stats.speed
    assert per_use(sword) / per_use(shield) == pytest.approx(hits, rel=.02)


@pytest.mark.parametrize("skill, base, part, one, two", [
    ("Bloodied Blade", "Messer", "strikes_per_use", 2, 3), ("Shadow Extraction", "Glass Shank", "strikes_per_use", 2, 3),
    ("Shadow Assault", "Glass Shank", "shadow_assault", 1, 5 / 3)])
def test_strikes_beyond_the_first_wait_for_their_rule(worker, gd, monkeypatch, skill, base, part, one, two):
    """Client: "perform two slashing Strikes", "targets around you twice", "an additional main hand Hit while Dual Wielding",
    "First and third Attack Hit separately with both weapons"."""
    from poe2_engine import official_credit

    weapon = f"Rarity: RARE\nTest\n{base}\nQuality: 20\nLevelReq: 0\nImplicits: 0"
    shield = "Rarity: RARE\nTest\nBlacksteel Tower Shield\nQuality: 0\nLevelReq: 0\nImplicits: 0"
    gem = gd.find_gem(skill)

    def strikes(second):
        r = worker.evaluate_spec(dict(
            classId=2, level=95, nodes=[], mainSocketGroup=1, config=dict(enemyIsBoss="None", enemyDistance=100),
            items=[dict(slot="Weapon 1", raw=weapon), dict(slot="Weapon 2", raw=second)],
            skills=[dict(enabled=True, includeInFullDPS=True, gems=[dict(id=gem.id, name=gem.name, level=20, statSet=1)])]))
        assert r.ok, r.error
        return r.stats.total_dps / r.stats.average_damage / r.stats.speed

    def rule(on):
        monkeypatch.setattr(official_credit, "allowed", lambda rule, p="", **_: on and (rule, p) == (
            "dual_wield_hits_per_attack", part))
    rule(False)
    assert strikes(shield) == strikes(weapon) == pytest.approx(1, rel=.02)
    rule(True)
    assert strikes(shield) == pytest.approx(one, rel=.02) and strikes(weapon) == pytest.approx(two, rel=.02)
    rule(False)
    assert strikes(shield) == strikes(weapon) == pytest.approx(1, rel=.02), "closing the rule takes the strikes back"


@pytest.mark.parametrize("skill, base, main, off", [
    ("Bloodied Blade", "Messer", 2, 1), ("Shadow Extraction", "Glass Shank", 2, 1), ("Shadow Assault", "Glass Shank", 1, 2 / 3)])
def test_extra_strikes_belong_to_their_hand(worker, gd, monkeypatch, skill, base, main, off):
    """The animations strike main, off, main, and Shadow Assault 3 times with the main and 2 times with the off hand."""
    from poe2_engine import official_credit

    monkeypatch.setattr(official_credit, "allowed", lambda rule, p="", **_: rule == "dual_wield_hits_per_attack")
    strong = f"Rarity: RARE\nTest\n{base}\nQuality: 20\nLevelReq: 0\nImplicits: 0\n200% increased Physical Damage"
    weak = f"Rarity: RARE\nTest\n{base}\nQuality: 20\nLevelReq: 0\nImplicits: 0"
    gem = gd.find_gem(skill)

    def use(first, second):
        r = worker.evaluate_spec(dict(
            classId=2, level=95, nodes=[], mainSocketGroup=1, config=dict(enemyIsBoss="None", enemyDistance=100),
            items=[dict(slot="Weapon 1", raw=first), dict(slot="Weapon 2", raw=second)],
            skills=[dict(enabled=True, includeInFullDPS=True, gems=[dict(id=gem.id, name=gem.name, level=20, statSet=1)])]))
        assert r.ok, r.error
        return r.stats.total_dps / r.stats.speed
    a, b = use(strong, strong) / (main + off), use(weak, weak) / (main + off)
    assert a > 1.5 * b
    assert use(strong, weak) == pytest.approx(main * a + off * b, rel=.02)
    assert use(weak, strong) == pytest.approx(main * b + off * a, rel=.02), "a strong off hand earns only its own strikes"


@pytest.mark.parametrize("part, hits", [(1, 1), (2, 2)])
def test_blade_of_night_hits_with_both_daggers_only_from_an_ambush(worker, gd, part, hits):
    """Client, Ambushing: "While Dual Wielding, both weapons Hit separately with 35% less damage"."""
    gem = gd.find_gem("Blade of Night")
    dagger = "Rarity: RARE\nTest\nGlass Shank\nQuality: 20\nLevelReq: 0\nImplicits: 0"
    shield = "Rarity: RARE\nTest\nBlacksteel Tower Shield\nQuality: 0\nLevelReq: 0\nImplicits: 0"

    def price_with(second):
        r = worker.evaluate_spec(dict(
            classId=1, level=95, nodes=[], mainSocketGroup=1, config=dict(enemyIsBoss="None", enemyDistance=100),
            items=[dict(slot="Weapon 1", raw=dagger), dict(slot="Weapon 2", raw=second)],
            skills=[dict(enabled=True, includeInFullDPS=True, gems=[dict(id=gem.id, name=gem.name, level=20, statSet=part)])]))
        assert r.ok, r.error
        return r.stats
    one, two = price_with(shield), price_with(dagger)
    assert two.total_dps / two.average_damage / two.speed == pytest.approx(hits, rel=.02)
    assert two.average_damage / one.average_damage == pytest.approx(.65 if part == 2 else 1, abs=.06)


def test_life_counts_before_a_build_waits_for_its_shield(gd):
    """No filmed player stands still for the shield, and those with life run on when it is empty."""
    from poe2_engine.sim import simulate_map_run
    gem = gd.find_gem("Fireball")
    st = replace(stats(speed=2.0), effective_dps=3e5, energy_shield=2200., es_recharge_rate=700., es_recharge_delay=2.5, fire_res=75.,
                 cold_res=75., lightning_res=75., chaos_res=60., phys_max_hit=2800., min_ele_max_hit=11200.)
    seconds = lambda life: simulate_map_run(replace(st, life=life), main_gem=gem, runs=300, seed=3).avg_clear_seconds
    # A shield under 80% of life never waits. Just above that line the wait must not cost more than a moment.
    assert seconds(2740.) < seconds(2760.) + 5


def test_a_build_without_damage_gives_up_instead_of_fighting_for_days(gd):
    import time
    from poe2_engine.sim import simulate_map_run
    gem = gd.find_gem("Eviscerate")
    st = replace(stats(speed=3.0), effective_dps=1., life=2500., energy_shield=9000., evasion=30000., life_regen=900.,
                 fire_res=75., cold_res=75., lightning_res=75., chaos_res=60., phys_max_hit=2800., min_ele_max_hit=11200.)
    begin = time.perf_counter()
    rep = simulate_map_run(st, main_gem=gem, runs=40, seed=3)
    assert time.perf_counter() - begin < 5
    assert rep.completion_rate == rep.deathless_rate == 0 and rep.first_failure_counts["boss_timeout"] == 40


def partner(name, **extra):
    return GroupWitness(index=2, label=f"Combo ({name})", gem_name=name, **{"speed": 2., "action_rate": 2., **extra})


def test_projectiles_that_overlap_do_not_multiply_the_ignite(gd):
    """Several projectiles hit one boss together, but only the strongest Ignite burns."""
    gem = gd.find_gem("Fragmentation Rounds")
    st = stats(canShotgun=True, projectileCount=6)
    pay = lambda s: evaluate_paid_boss_cycle(gem, [], s, [], gd)
    hits, half = pay(st), pay(replace(st, ignite_dps=5e5))
    assert hits.shotgun_overlap > 1.5
    assert half.realized_paid_dps == pytest.approx(hits.realized_paid_dps * (1 + 1 / hits.shotgun_overlap) / 2, rel=1e-3)
    assert pay(replace(st, ignite_dps=1e6)).realized_paid_dps == pytest.approx(hits.realized_paid_dps / hits.shotgun_overlap, rel=1e-3)


def test_merged_fragments_are_one_hit_with_one_large_ignite(gd, monkeypatch):
    """Merging bolts combine their damage into a single Hit, and an Ignite takes its size from the Hit."""
    from poe2_engine import official_credit
    from poe2_engine.sim import PackClearOption, _prepare_clear_option, simulate_boss_encounter
    from test_sim_v3 import _make_stats
    gem = gd.find_gem("Incendiary Shot")
    apart = stats(canShotgun=True, projectileCount=6, igniteDPS=5e5, totalDotDPS=5e5)
    merged = replace(apart, skill_flags={**apart.skill_flags, "merging": True})
    pay = lambda s: evaluate_paid_boss_cycle(gem, [], s, [], gd)
    monkeypatch.setattr(official_credit, "allowed", lambda *_, **__: False)
    assert pay(apart).realized_paid_dps == pay(merged).realized_paid_dps, "one fragment sizes it while the rule is open"
    monkeypatch.setattr(official_credit, "allowed", lambda *_, **__: True)
    # The film shows less than half of the fired fragments in the largest Hit of a shot. That many size the Ignite.
    rate = official_credit.cautious_rate("overlap_single_ignite")
    full = pay(replace(merged, ignite_dps=0.))
    assert 0 < rate < 0.5 and pay(apart).realized_paid_dps < pay(merged).realized_paid_dps < full.realized_paid_dps
    hit, growth = full.shotgun_overlap, rate * 6
    assert pay(merged).realized_paid_dps == pytest.approx(full.realized_paid_dps * (hit + growth) / 2 / hit, rel=1e-3)
    monkeypatch.setattr(official_credit, "cautious_rate", lambda _: 1.0)
    assert pay(merged).realized_paid_dps == pytest.approx(full.realized_paid_dps)
    damage = lambda s: _prepare_clear_option(PackClearOption(gem=gem, stats=s, geometry=None, mode="main"))[1]
    assert damage(apart) < damage(merged)
    boss = lambda flags: simulate_boss_encounter(
        replace(_make_stats(), effective_dps=5e5, total_dot_dps=4e5, ignite_dps=4e5, can_shotgun=True, projectile_count=6,
                skill_flags=flags), main_gem=gem, runs=30, seed=5).avg_ttk_seconds
    assert boss({"merging": True}) < boss({})


def test_the_first_slam_of_rolling_slam_waits_for_its_rule(gd, monkeypatch):
    """One use slams twice. The second slam is paid, the first at half its damage earns only behind the rule."""
    from poe2_engine import official_credit
    gem, st = gd.find_gem("Rolling Slam"), stats()
    main = GroupWitness(index=1, label="Main", gem_name=gem.name, speed=2., stat_set=3)
    pay = lambda s=st, g=main: evaluate_paid_boss_cycle(gem, [], s, [g], gd)
    with official_credit.trace() as asked:
        one = pay()
    assert one.realized_paid_dps <= st.effective_dps and one.duty_cycle_mult <= 1
    assert [(d.rule_id, d.allowed) for d in asked if d.rule_id == "own_parts_at_once"] == [("own_parts_at_once", False)]
    monkeypatch.setattr(official_credit, "allowed", lambda rule, *_, **__: rule == "own_parts_at_once")
    both = pay()
    assert both.realized_paid_dps == pytest.approx(1.214 * one.realized_paid_dps)
    assert both.duty_cycle_mult == pytest.approx(1.214 * one.duty_cycle_mult, abs=1e-4)
    assert pay(g=replace(main, stat_set=2)).realized_paid_dps == one.realized_paid_dps, "only next to the second slam"
    assert pay(replace(st, ignite_dps=1e6)).realized_paid_dps == one.realized_paid_dps, "two slams leave one Ignite"
    comet = GroupWitness(index=1, label="Main", gem_name="Comet", speed=2., stat_set=3)
    assert evaluate_paid_boss_cycle(gd.find_gem("Comet"), [], st, [comet], gd).duty_cycle_mult <= 1


def test_the_series_of_tempest_flurry_waits_for_its_rule(gd, monkeypatch):
    from poe2_engine import official_credit
    gem, main = gd.find_gem("Tempest Flurry"), GroupWitness(1, "Main", "Tempest Flurry", speed=2., stat_set=1)
    pay = lambda g=main: evaluate_paid_boss_cycle(gem, [], stats(), [g], gd).realized_paid_dps
    one = pay()
    assert one <= stats().effective_dps
    monkeypatch.setattr(official_credit, "allowed", lambda rule, *_, **__: rule == "own_parts_at_once")
    assert pay() == pytest.approx(1.25 * one) and pay(replace(main, stat_set=2)) == one


def test_the_final_spike_of_glacial_cascade_waits_for_its_rule(gd, monkeypatch):
    """It is paid next to the wave for the share of uses on film, and only to a player at the end of the line."""
    from poe2_engine import official_credit
    from poe2_engine.optimizer import engage_distance
    gem, main = gd.find_gem("Glacial Cascade"), GroupWitness(1, "Main", "Glacial Cascade", speed=2., stat_set=1)
    pay = lambda: evaluate_paid_boss_cycle(gem, [], stats(), [main], gd).realized_paid_dps
    wave = pay()
    assert wave <= stats().effective_dps and engage_distance(gem) == 10
    monkeypatch.setattr(official_credit, "allowed", lambda rule, part, **_: (rule, part) == ("own_parts_at_once", "glacial_cascade"))
    assert pay() == pytest.approx(1.7 * wave)
    assert engage_distance(gem) == 48, "Close Combat ends at 3.5 m"
    assert engage_distance(gd.find_gem("Ice Strike")) == 10


def test_the_other_hits_of_a_use_reach_the_fight_and_the_score(gd, monkeypatch):
    """Both end a share at 1, which is right for time and wrong for a second hit."""
    from poe2_engine import official_credit
    from poe2_engine.optimizer import BUDGET_TIERS
    from poe2_engine.pob_runtime import EvaluationResult
    from poe2_engine.scoring import score_evaluation
    from poe2_engine.sim import simulate_build_suite
    from test_sim_v3 import _make_stats
    gem, st = gd.find_gem("Tempest Flurry"), replace(_make_stats(), effective_dps=1e5, total_dps=1e5)
    ev = EvaluationResult(ok=True, main_skill_name=gem.name, character_level=95, class_name="Duelist",
                          ascendancy_name="Master at Arms", used_passives=119, used_ascendancy=8, stats=st,
                          group_witnesses=[GroupWitness(1, "Main", gem.name, speed=2., stat_set=1)])
    fight = lambda share: simulate_build_suite(
        ev, gem, boss_runs=4, map_runs=1, seed=5, combo_rotation_mult=share, tier_name="league_start").pinnacle_boss
    score = lambda share: score_evaluation(ev, BUDGET_TIERS["league_start"], gem, 50., combo_rotation_mult=share).bosser
    shown, one = score(1.), fight(1.).avg_ttk_seconds
    assert score(1.25) == shown and fight(1.25).avg_ttk_seconds == one, "closed, nothing changes"
    monkeypatch.setattr(official_credit, "allowed", lambda rule, *_, **__: rule == "own_parts_at_once")
    assert score(1.) == shown < score(1.25) and fight(1.25).avg_ttk_seconds < .88 * one


def test_the_slam_of_stampede_comes_once_per_charge(gd, monkeypatch):
    """Preview shows it at the rate of the attack. A charge of 4 m takes about 1.1 seconds, on film 1.15 to 1.25."""
    from poe2_engine import official_credit
    gem = gd.find_gem("Stampede")
    pay = lambda part, **k: evaluate_paid_boss_cycle(
        gem, [], stats(**k), [GroupWitness(1, "Main", "Stampede", speed=2., stat_set=part)], gd).realized_paid_dps
    assert .4 < pay(2) / pay(1) < .5
    assert pay(2) < pay(2, moveSpeedMod=1.2) < pay(1), "it follows the movement speed"
    assert _default_stat_set_for_gem(gem) == 1
    monkeypatch.setattr(official_credit, "allowed", lambda rule, part, **_: (rule, part) == ("own_parts_at_once", "stampede"))
    assert _default_stat_set_for_gem(gem) == 2


def test_only_the_skills_own_mana_leaves_the_throttle(gd):
    """The encounter pays the main skill's mana from the live pool. It charges no partner, so that throttle has to stay."""
    st = stats(mana=300., manaRegen=20., manaCost=400.)
    pay = lambda name, *g, **kw: evaluate_paid_boss_cycle(gd.find_gem(name), [], st, list(g), gd, **kw)
    alone = pay("Comet", GroupWitness(index=1, label="Main", gem_name="Comet", speed=2.))
    assert alone.mana_throttle_mult < 1 and alone.own_mana_only
    activator = GroupWitness(index=2, label="Trigger activator (Spark)", gem_name="Spark", speed=2., mana_cost=400.)
    triggered = pay("Comet", activator)
    assert triggered.mana_throttle_mult < 1 and not triggered.own_mana_only
    supplied = pay("Snap", GroupWitness(index=1, label="Main", gem_name="Snap", speed=2.),
                   partner("Ball Lightning", shock_chance=100., mana_cost=400.))
    assert supplied.mana_throttle_mult < 1 and not supplied.own_mana_only


def test_a_partner_costs_the_time_of_its_action_and_not_its_cooldown(gd):
    gem = gd.find_gem("Rolling Slam")
    pay = lambda *g: evaluate_paid_boss_cycle(gem, [], stats(), [GroupWitness(index=1, label="Main", gem_name=gem.name, speed=2.), *g], gd).realized_paid_dps
    often, waits = partner("Boneshatter"), partner("Boneshatter", speed=.1, cooldown=10.)
    assert pay(often) == pytest.approx(pay() * 4 / 4.5, rel=.01)
    assert pay(waits) == pytest.approx(pay() * 10 / 10.5, rel=.01)


def test_a_storm_keeps_falling_while_the_partner_is_cast(gd):
    from poe2_engine.research_search import experiment

    storm = stats(speed=1., skillDuration=6.)
    pay = lambda s, *g: evaluate_paid_boss_cycle(gd.find_gem("Firestorm"), [], s, list(g), gd).realized_paid_dps
    # Official mode: unverified `rain_bolt_spread` bills the partner cast time!
    assert pay(storm, partner("Fireball")) < pay(storm)
    with experiment({"rain_bolt_spread"}):
        assert pay(storm, partner("Fireball")) == pay(storm)
        short = replace(storm, skill_duration=.9)
        assert pay(short, partner("Fireball")) < pay(short), "a storm that ends sooner loses the time of the cast"


def test_snap_is_paid_for_the_ailments_its_partner_supplies(gd):
    """Orb of Storms fires a bolt every four seconds, not one and a half a second."""
    pay = lambda *g: evaluate_paid_boss_cycle(gd.find_gem("Snap"), [], stats(), [GroupWitness(index=1, label="Main", gem_name="Snap", speed=2.), *g], gd).realized_paid_dps
    orb = partner("Orb of Storms", duration=12., shock_chance=100.)
    ball = partner("Ball Lightning", shock_chance=100.)
    assert pay() == 0, "no Ailment, no damage"
    assert 0 < pay(orb) < .15 * 1e6 < pay(ball) < .5 * 1e6


def test_the_activator_pays_the_mana_of_a_triggered_main_skill(gd):
    gem, st = gd.find_gem("Comet"), stats(mana=300., manaRegen=20., manaCost=400.)
    cheap = GroupWitness(index=2, label="Trigger activator (Spark)", gem_name="Spark", speed=2., mana_cost=5.)
    pay = lambda *g, **kw: evaluate_paid_boss_cycle(gem, [], st, list(g), gd, **kw).mana_throttle_mult
    assert pay(cheap) == 1 > pay()
    assert pay(cheap, one_button=True) == pay(), "one button has no second skill to press"
    assert pay(replace(cheap, mana_cost=400.)) < 1


def test_a_pack_is_not_counted_once_for_every_minion(gd):
    """The damage is the army's. The client gives a Brute's strike one target and a Fire Bomb a radius of 1.6 m."""
    from poe2_engine.sim import _skill_coverage_factor, _use_seconds
    from poe2_engine.skill_geometry import resolve_skill_geometry
    army = stats(speed=0., minionHitDPS=2e4, minionSpeed=1.)
    reach = lambda name, s: _skill_coverage_factor(gd.find_gem(name), 1., s, resolve_skill_geometry(name, eval_stats=s))
    assert reach("Skeletal Brute", army) == reach("Skeletal Sniper", army) == 1
    assert reach("Skeletal Arsonist", replace(army, minion_area_radius=16.)) == pytest.approx(3)
    assert reach("Skeletal Storm Mage", replace(army, minion_chains=2.)) == pytest.approx(2.7)
    assert _skill_coverage_factor(gd.find_gem("Tamed Companion"), 1., army) == 1, "no shape is no reason for a pack"
    # Fifty Minions with one attack a second each: whole attacks, one after the other.
    assert _use_seconds(gd.find_gem("Skeletal Brute"), army, 1.) == pytest.approx(1 / 50)


def test_a_cone_and_a_bolt_reach_what_their_shape_covers(gd):
    from poe2_engine.sim import _skill_coverage_factor
    from poe2_engine.skill_geometry import resolve_skill_geometry
    shape = lambda name: resolve_skill_geometry(name)
    if shape("Incinerate") is None:
        pytest.skip("needs the extracted game index")
    reach = lambda name, geo=None: _skill_coverage_factor(gd.find_gem(name), 1., stats(), geo or shape(name))
    flame = shape("Incinerate")
    assert flame.spread_deg == 20 and 2 < reach("Incinerate") < 3.5
    assert reach("Incinerate", replace(flame, spread_deg=100.)) > reach("Incinerate")
    assert reach("Rapid Shot") == reach("Essence Drain") == 1, "a plain bolt hits one monster"
    assert reach("Fireball") > 2 and reach("Explosive Shot") > reach("Fireball"), "the explosion counts by its radius"


def test_the_bridge_reports_the_radius_of_the_minions_own_skill(worker):
    sceptre = {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Sceptre\nRattling Sceptre\n--------\nImplicits: 0\n"}
    read = lambda name: price(worker, group(name), items=[sceptre]).stats
    assert read("Skeletal Arsonist").minion_area_radius == pytest.approx(16, abs=1)
    assert read("Skeletal Brute").minion_area_radius == 0
    assert read("Skeletal Storm Mage").minion_chains >= 1


def test_maps_do_not_multiply_the_burn_of_overlapping_projectiles(gd):
    from poe2_engine.sim import PackClearOption, _prepare_clear_option
    st = stats(canShotgun=True, projectileCount=6)
    damage = lambda s: _prepare_clear_option(PackClearOption(gem=gd.find_gem("Fragmentation Rounds"), stats=s, geometry=None, mode="main"))[1]
    assert damage(replace(st, ignite_dps=1e6)) == pytest.approx(damage(replace(st, projectile_count=1.)))
    assert damage(replace(st, ignite_dps=5e5)) < damage(st)


def test_a_rotation_that_cannot_be_paid_kills_nothing(gd):
    """The factor had a minimum of 2%. With 12 million damage per second that alone killed bosses."""
    from poe2_engine.optimizer import BUDGET_TIERS
    from poe2_engine.pob_runtime import EvaluationResult
    from poe2_engine.scoring import score_evaluation
    from poe2_engine.sim import simulate_boss_encounter
    from test_sim_v3 import _make_stats
    gem, st = gd.find_gem("Eviscerate"), replace(_make_stats(), effective_dps=12e6, total_dps=12e6)
    fight = lambda share: simulate_boss_encounter(st, main_gem=gem, combo_rotation_mult=share, runs=40, seed=5)
    assert fight(1.).kill_rate > .5 and fight(0.).kill_rate == 0
    ev = EvaluationResult(ok=True, main_skill_name=gem.name, character_level=95, class_name="Duelist",
                          ascendancy_name="Master at Arms", used_passives=119, used_ascendancy=8, stats=st)
    score = lambda share: score_evaluation(ev, BUDGET_TIERS["endgame"], gem, 50., combo_rotation_mult=share)
    assert any("Very low DPS 0 " in v for v in score(0.).violations) and score(0.).overall < score(.02).overall < score(1.).overall


def test_empty_mana_never_pays_more_than_the_paid_rotation(gd):
    """Without mana for a cast the simulator dealt 65% of what the mana covered, whatever share the rotation was paid."""
    from poe2_engine.sim import simulate_boss_encounter
    from test_sim_v3 import _make_stats
    gem = gd.find_gem("Comet")
    rich = replace(_make_stats(), effective_dps=1.5e6, total_dps=1.5e6, mana_cost=0., life=9000., energy_shield=9000.)
    poor = replace(rich, mana_cost=400., mana_regen=60., mana_unreserved=300.)
    time = lambda st, share: simulate_boss_encounter(st, main_gem=gem, combo_rotation_mult=share, runs=40, seed=5)
    assert time(poor, 0.).kill_rate == 0, "an unpaid rotation deals nothing with empty mana either"
    assert time(poor, .3).avg_ttk_seconds > time(rich, .3).avg_ttk_seconds


def test_ladder_bosses_resist_what_the_client_gives_them(worker):
    """The Pinnacle preset assumed 50% to every element. The five bosses average 24 fire, 0 cold and 12 lightning."""
    def dps(skill, **config):
        spec = {"classId": 1, "ascendancyId": 0, "level": 90, "nodes": [], "mainSocketGroup": 1, "skills": [group(skill)],
                "items": [{"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Staff\nChiming Staff\n--------\nImplicits: 0\n"}],
                "config": {"enemyLevel": 82, **config}}
        r = worker.evaluate_spec(spec)
        assert r.ok, r.error
        return r.stats.total_dps
    ask = dict(enemyIsBoss="Pinnacle")
    assert dps("Comet", **ask) == pytest.approx(2 * dps("Comet", **ask, enemyColdResist=50), rel=.02)
    assert dps("Fireball", **ask) == pytest.approx(.76 / .5 * dps("Fireball", **ask, enemyFireResist=50), rel=.02)
    assert dps("Arc", **ask) == pytest.approx(.88 / .5 * dps("Arc", **ask, enemyLightningResist=50), rel=.02)
    pack = dps("Fireball", enemyIsBoss="None")
    assert pack == pytest.approx(dps("Fireball", enemyIsBoss="None", enemyFireResist=0), rel=1e-6), "nothing leaks into packs"


def test_an_instant_skill_takes_no_time_from_the_rotation(gd):
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
    main = GroupWitness(index=1, label="Main", gem_name="Rapid Shot", speed=10.)
    share = lambda *names: evaluate_paid_boss_cycle(
        gd.find_gem("Rapid Shot"), [], stats(speed=10.), [main, *(GroupWitness(index=i + 2, label="Utility", gem_name=n, speed=1.)
                                                                for i, n in enumerate(names))], gd).utility_overhead_frac
    assert share("Emergency Reload") == share() == 0
    assert share("Flame Wall") == share("Flame Wall", "Emergency Reload") > .04


def test_an_irradiated_map_is_one_level_higher_once():
    from poe2_engine.sim import T15_MAP_SCENARIOS, _device_profile
    effects = dict.fromkeys(("life", "potency", "pack", "speed", "damage", "recovery"), 1.) | dict.fromkeys(
        ("bossMods", "rarity", "resistance", "shock", "burn"), 0)
    life = lambda tablets: _device_profile(dict(effects=effects, irradiated=tablets, overseers=0, preset="", packs=[1] * 50, rares=5),
                                           T15_MAP_SCENARIOS[0])[0].boss_profile.hp
    assert life(1) / life(0) == pytest.approx(1.25, abs=.001) and life(3) == life(1)


def test_a_strong_life_flask_helps_to_pay_life_costs():
    from poe2_engine.verifier import has_unfunded_life_cost_drain
    blood = replace(stats(), speed=1., life_cost=650., life_regen=0., life_leech_rate=0., life_on_hit_rate=0.)
    flask = lambda amount, cost: replace(blood, recovery_flasks={"life": dict(capacity=75, cost=cost, duration=3., amount=amount, gain=1)})
    assert not has_unfunded_life_cost_drain(flask(2175, 6))
    assert has_unfunded_life_cost_drain(flask(1104, 10)) and has_unfunded_life_cost_drain(blood)


def test_burgeon_counts_the_full_seconds_of_a_release(gd):
    """Official mode grants zero unverified Burgeon credit; experimental mode counts the full release seconds."""
    from poe2_engine.research_search import experiment

    burgeon = gd.find_gem("Burgeon II")

    def seconds(skill, speed, stages, supports=(burgeon,)):
        main = GroupWitness(index=1, label="Main", gem_name=skill, speed=speed, max_stages=stages)
        earned, _ = witness_earned_config({"multiplierChannelling": 3}, gd.find_gem(skill), [], [], stats(speed=speed),
                                          group_witnesses=[main], supports=list(supports), game_data=gd)
        return earned.get("multiplierChannelling")
    # Official mode: `burgeon_channel_seconds` is unverified -> never injects multiplierChannelling.
    assert seconds("Flameblast", 4.44, 10) is None
    with experiment({"burgeon_channel_seconds"}):
        assert seconds("Flameblast", 4.44, 10) == 2 and seconds("Flameblast", 8.8, 10) == 1
        assert seconds("Flameblast", 11., 10) == 0, "released before the first second is over"
        assert seconds("Flameblast", 4.44, 10, ()) is None and seconds("Fireball", 1., 0) is None


def test_burgeon_raises_the_damage_of_a_paid_channel(worker, gd):
    burgeon = gd.find_gem("Burgeon II")
    link = {"name": burgeon.name, "id": burgeon.id, "gemId": burgeon.id, "level": 1, "quality": 0}

    def dps(channel, support=True):
        skill = group("Flameblast")
        skill["gems"] = [*skill["gems"], *([link] if support else [])]
        spec = {"classId": 1, "ascendancyId": 0, "level": 90, "nodes": [], "mainSocketGroup": 1, "skills": [skill],
                "items": [], "config": {"enemyLevel": 82, "enemyIsBoss": "Pinnacle", "multiplierChannelling": channel}}
        r = worker.evaluate_spec(spec)
        assert r.ok, r.error
        return r.stats.total_dps
    assert dps(1) / dps(0) == pytest.approx(1.2, rel=.01) and dps(2) / dps(0) == pytest.approx(1.4, rel=.01) == dps(5) / dps(0)
    assert dps(2, support=False) == pytest.approx(dps(0, support=False))


def burning(**extra):
    """An Ignite of five seconds. One use pays half of what many of them do."""
    return replace(stats(), **{**dict(effective_dps=1e6, total_dps=1e6, total_dot_dps=9e5, ailment_dps=9e5, first_ailment_dps=4.5e5,
                                      ignite_dps=9e5, ignite_chance=100., ailment_seconds=5., crit_chance=0., crit_multiplier=1.), **extra})


def clock(gem, st, ailments, seed=1):
    import random
    from poe2_engine.sim import CHARGED_SKILLS, _UseClock
    uses = _UseClock(gem, st, ailments, gem.name in CHARGED_SKILLS, .25)
    uses.begin(random.Random(seed))
    return uses


def test_a_burn_on_a_boss_starts_weak_and_outlasts_a_dodge(gd):
    uses = clock(gd.find_gem("Fireball"), burning(), 9e5)
    assert uses.advance(1.)[1] == 0 and uses.advance(1.)[1] == pytest.approx(.25), "nothing burns before the first use lands"
    early = uses.advance(1.)[1]
    for _ in range(40):
        full = uses.advance(1.)[1]
    assert early == pytest.approx(.5) and full == pytest.approx(1.)
    assert all(uses.advance(0.)[1] > .85 for _ in range(12)), "it burns on for a dodge of three seconds"
    for _ in range(10):
        last = uses.advance(0.)[1]
    assert last == 0, "and ends with its duration"


def test_an_immune_boss_does_not_burn_and_only_a_long_phase_puts_it_out(gd):
    def back_after(seconds):
        uses = clock(gd.find_gem("Fireball"), burning(), 9e5)
        for _ in range(40):
            uses.advance(1.)
        assert all(uses.advance(0., target=False) == (0., 0.) for _ in range(int(seconds * 4)))
        return uses.advance(0.)[1]
    assert back_after(2.5) > .8 and back_after(6.) == 0


@pytest.mark.parametrize("kind", ["poison", "bleed", "ignite"])
def test_every_ailment_pays_its_steady_price_in_the_long_run(gd, kind):
    parts = dict(ignite_dps=0., ignite_chance=0., poison_stacks_max=4 if kind == "poison" else 1)
    parts.update({f"{kind}_dps": 9e5, f"{kind}_chance": 60.})
    first = 1.9e5 if kind == "poison" else 5e5  # four Poisons add up
    uses = clock(gd.find_gem("Fireball"), burning(crit_chance=30., crit_multiplier=3., first_ailment_dps=first, **parts), 9e5)
    paid = [uses.advance(1.)[1] for _ in range(40_000)]
    assert sum(paid) / len(paid) == pytest.approx(1., abs=.03)


def test_a_dodge_costs_a_boss_fight_hits_but_not_the_burn(gd, monkeypatch):
    from poe2_engine import sim
    fireball = gd.find_gem("Fireball")

    def seconds(st, pause):
        monkeypatch.setattr(sim, "_build_telegraph_dodge_profile", lambda *a, **k: (1., pause))
        tough = replace(st, life=1e6, phys_max_hit=1e7, fire_max_hit=1e7, cold_max_hit=1e7, lightning_max_hit=1e7, chaos_max_hit=1e7)
        return sim.simulate_boss_encounter(tough, runs=300, seed=1, main_gem=fireball).kill_ttk_seconds
    hits = replace(burning(), total_dot_dps=0., ailment_dps=0., ignite_dps=0., first_ailment_dps=0.)
    assert seconds(hits, 5.) > 1.25 * seconds(hits, .3)
    assert seconds(burning(), 5.) < 1.1 * seconds(burning(), .3)


def test_a_build_without_ailments_keeps_the_even_stream(gd, monkeypatch):
    from poe2_engine import sim
    monkeypatch.setattr(sim, "_UseClock", None)
    plain = replace(burning(), ailment_dps=0., ignite_dps=0., first_ailment_dps=0.)
    assert sim.simulate_boss_encounter(plain, runs=4, main_gem=gd.find_gem("Fireball")).kill_ttk_seconds > 0
    with pytest.raises(TypeError):
        sim.simulate_boss_encounter(burning(), runs=4, main_gem=gd.find_gem("Fireball"))


def test_a_charged_hit_lands_at_its_release_and_a_roll_can_cost_the_charge(gd, monkeypatch):
    from poe2_engine import sim
    plain = replace(burning(), ailment_dps=0., first_ailment_dps=0., speed=10.)

    def released(name, lost, st=plain):
        monkeypatch.setattr(sim, "CHARGE_LOST", {name: lost})
        uses = clock(gd.find_gem(name), st, 0.)
        out = [uses.advance(1.)[0] for _ in range(3)]
        uses.interrupt()
        return out + [uses.advance(1.)[0] for _ in range(4)]
    assert released("Flameblast", 0.) == [0, 0, 0, 4, 0, 0, 0], "ten stages take one second"
    assert released("Flameblast", 1.) == [0, 0, 0, 0, 0, 0, 4]
    slow = replace(plain, speed=1.)
    assert released("Fireball", 1., slow) == released("Fireball", 0., slow), "a cast is no charge"


def test_poisons_of_different_uses_add_up_on_a_fresh_monster():
    """Each arrow leaves one Poison, and Poisons of different Hits count together up to a limit."""
    from poe2_engine.sim import _fresh_burn, _hit_and_burn

    bow = replace(stats(), effective_dps=40e3, ailment_dps=40e3, first_ailment_dps=10e3, ailment_seconds=5., poison_dps=40e3,
                  poison_stacks_max=4., poison_chance=100., crit_chance=0., crit_multiplier=1.)
    hit, burns = _fresh_burn(bow, 1.)
    assert hit == 0. and burns[:5] == pytest.approx([.25, .5, .75, 1., 1.])
    assert _fresh_burn(replace(bow, poisons_per_use=2), 1.)[1][:3] == pytest.approx([.5, 1., 1.]), "two daggers, two Poisons"
    single = replace(bow, poison_dps=0., ignite_dps=40e3)
    assert _fresh_burn(single, 1.)[1][:3] == pytest.approx([.25] * 3), "only the strongest Ignite burns"
    # 5e3 from the first half second, then two Poisons of 10e3.
    assert _hit_and_burn(.4, .5, 25e3, 0., [10e3, 20e3, 20e3], 5., 1.) == (pytest.approx(1.9), pytest.approx(.9))


def test_a_strike_with_a_triggered_second_part_pays_whole_uses(gd):
    from poe2_engine.sim import _use_seconds

    twice = stats(speed=2.)
    strike = next(g for g in gd.active_gems if g.name == "Viper Strike")
    assert "trigger" in strike.tags and _use_seconds(strike, twice, 1.) == .5
    assert _use_seconds(replace(strike, skill_types=strike.skill_types | {37}), twice, 1.) == 0., "others use it"


def test_a_fixed_fan_angle_sets_the_spread(worker, gd):
    """The client fixes the fan of Ethereal Knives at 60 degrees. Without it the engine guessed a fan twice as wide."""
    from poe2_engine.rotation_optimizer import shotgun_overlap_factor

    knives = price(worker, group("Ethereal Knives"), items=(DAGGER,)).stats
    assert knives.can_shotgun and knives.spread_std_dev == pytest.approx(60 / 12 ** .5)
    assert price(worker, group("Viper Strike"), items=(DAGGER,)).stats.spread_std_dev == 0
    gem = gd.find_gem("Ethereal Knives")
    hits = lambda spread, target: shotgun_overlap_factor(15, True, False, spread, target, gem)
    assert hits(0, "pinnacle") < 3 < 5 < hits(knives.spread_std_dev, "pinnacle") < hits(knives.spread_std_dev, "pack") < 15
