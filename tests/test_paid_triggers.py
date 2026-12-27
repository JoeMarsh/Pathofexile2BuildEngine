"""A part of a skill that needs a trigger or a charge is priced only when the build supplies it."""
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from game_patch import since_1_0_1
from poe2_engine import sim
from poe2_engine.combat_mechanics import (
    BURN_FULL, BURN_TICK, CompoundingBurn, compounding_burn, illusion_charges, restrict_unproven_config,
    companions, last_skeleton_offerings, skewered_army,
)
from poe2_engine.offering import fit_offerings, missing_offering_targets
from poe2_engine.optimizer import (
    _default_stat_set_for_gem, _has_socketed_detonator, is_usable_detonator, resolve_stat_set_conditions_from_groups,
)
from poe2_engine.pob_runtime import BuildStats, GroupWitness, PoBWorker
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
from poe2_engine.scoring import realized_cycle_dps_multiplier
from poe2_engine.trainer import sync_main_skill_stat_set
from poe2_engine.verifier import witness_earned_config


@pytest.fixture(scope="module")
def gd():
    from poe2_engine.data_extractor import load_game_data
    return load_game_data(auto_extract=False)


@pytest.fixture(scope="module")
def worker():
    with closing(PoBWorker()) as w:
        yield w


def probe(worker, base, *gems, **group):
    skills = [{"gems": [{"name": n, "level": 20, "quality": 0}]} for n in gems]
    skills[0].update(group)
    items = [{"slot": "Weapon 1", "raw": f"Rarity: NORMAL\n{base}\nImplicits: 0"}]
    ev = worker.evaluate_spec(dict(classId=2, ascendancyId=0, level=90, nodes=[], items=items, skills=skills,
                                   mainSocketGroup=1, config={}))
    assert ev.ok, ev.error
    return ev.stats


def test_every_crossbow_bolt_pays_the_skill_cost(worker):
    """1.0.0: "Crossbow Ammo Skills now pay their costs on skill use (previously on reload)". 1.0.1 halved the cost."""
    st = probe(worker, "Tense Crossbow", "Rapid Shot")
    assert st.reload_time > 0 and st.mana_cost == pytest.approx(5 if since_1_0_1() else 10, abs=.5)
    assert st.speed > 5, "speed counts bolts and already includes the reload"
    assert st.effective_mana_drain_per_sec() == pytest.approx(st.mana_cost * st.speed, rel=.01)


def test_gas_arrow_explodes_only_with_a_detonator_the_weapon_allows(worker):
    from poe2_engine.research_search import experiment

    alone, magma, wall = (("Skeletal Sniper", *x) for x in ((), ("Rolling Magma",), ("Flame Wall",)))
    # Official mode: `gas_cloud_detonation` is unverified -> Skeletal Sniper cannot earn unpaid Rolling Magma Explosion.
    off_alone = probe(worker, "Changeling Talisman", *alone, autoBestMinionSkill=True, includeInFullDPS=True).effective_dps
    off_magma = probe(worker, "Changeling Talisman", *magma, autoBestMinionSkill=True, includeInFullDPS=True).effective_dps
    assert off_alone > 0 and off_magma == pytest.approx(off_alone)
    # Experimental mode: weapon-compatible Detonator unlocks Explosion, incompatible weapon / non-Detonator still blocked!
    with experiment({"gas_cloud_detonation"}):
        dps = {(base, gems): probe(worker, base, *gems, autoBestMinionSkill=True, includeInFullDPS=True).effective_dps
               for base in ("Rattling Sceptre", "Changeling Talisman")
               for gems in (alone, magma, wall)}
        assert dps["Rattling Sceptre", alone] > 0
        assert dps["Rattling Sceptre", magma] == dps["Rattling Sceptre", alone], "Rolling Magma needs a Talisman"
        assert dps["Rattling Sceptre", wall] == dps["Rattling Sceptre", alone], "Flame Wall is not a Detonator skill"
        assert dps["Changeling Talisman", magma] > 1.5 * dps["Changeling Talisman", alone]


def test_a_detonator_in_a_mirage_does_not_set_off_every_bolt(gd):
    shot, bolts = {"name": "Explosive Shot"}, gd.find_gem("Stormblast Bolts")
    for groups, expected in (([{"gems": [shot]}], True), ([{"gems": [{"name": "Projected Mirage"}, shot]}], False)):
        assert _has_socketed_detonator(groups, gd) is expected
        assert resolve_stat_set_conditions_from_groups({}, groups, game_data=gd)["has_detonator"] is expected
        assert _default_stat_set_for_gem(bolts, has_detonator=expected) == (2 if expected else 1)


def test_detonators_that_need_a_corpse_or_a_minion_are_not_assumed(gd):
    usable = {n: is_usable_detonator(gd.find_gem(n)) for n in (
        "Rolling Magma", "Explosive Grenade", "Detonating Arrow", "Skeletal Arsonist", "Detonate Dead", "Detonate", "Fireball")}
    assert [n for n, ok in usable.items() if ok] == ["Rolling Magma", "Explosive Grenade", "Detonating Arrow"]
    for name in ("Skeletal Arsonist", "Detonate Dead"):
        groups = [{"gems": [{"name": name}]}]
        assert not _has_socketed_detonator(groups, gd) and not _has_socketed_detonator(groups, None)
        assert not resolve_stat_set_conditions_from_groups({}, groups, game_data=gd)["has_detonator"]


def test_pestilent_volley_gas_needs_a_poisoned_enemy(gd):
    gem = gd.find_gem("Pestilent Volley")
    spec = {"skills": [{"gems": [{"name": gem.name, "statSet": 3}]}, {"gems": [{"name": "Explosive Spear"}]}], "config": {}}
    sync_main_skill_stat_set(spec, gem, game_data=gd)
    assert spec["skills"][0]["gems"][0]["statSet"] == 1, "only the knives"
    assert _default_stat_set_for_gem(gem, has_detonator=True, has_poison_enabler=True) == 3
    assert _default_stat_set_for_gem(gd.find_gem("Gas Arrow"), has_detonator=True) == 3, "Gas Arrow makes its own cloud"


def test_incinerate_compounds_its_own_ignites_and_earns_no_ground(gd, worker):
    gem = gd.find_gem("Incinerate")
    assert _default_stat_set_for_gem(gem, "ignite", has_infusion=True) == 1, "the ground needs a Fire Infusion"
    cfg = {"conditionInfusionConsumedRecently": True}
    restrict_unproven_config(cfg, gem)
    assert not cfg
    one = {"name": "Incinerate", "level": 20, "quality": 0, "statSet": 1}
    spec = dict(classId=1, ascendancyId=0, level=90, nodes=[], items=[], config={}, mainSocketGroup=1, skills=[
        {"gems": [one], "includeInFullDPS": True}, {"gems": [{"name": "Flame Wall", "level": 20, "quality": 0}]}])
    ev = worker.evaluate_spec(spec)
    main = next(g for g in worker.witness_groups() if g.index == 1)
    out = worker.skill_output()["stats"]
    assert out["IgniteStackPotential"] == 1, "not the strongest of all overlapping Ignites"
    assert out["CritChance"] > 0
    hit = (out["FireStoredHitMin"] + out["FireStoredHitMax"]) / 2  # nobody has shown a critical Ignite yet
    # A full tank compounds 67 average Ignites of 20% each.
    assert ev.stats.ignite_dps == pytest.approx(BURN_FULL * .2 * hit * out["IgniteEffMult"], rel=.01)
    assert main.flammability == pytest.approx(16 * hit / out["EnemyAilmentThreshold"], rel=.01) and main.mana_fuel == 2
    assert compounding_burn(ev.stats, worker.witness_groups(), 60., .18) is None, "too weak for 50% Flammability"


def test_blackflame_covenant_keeps_the_flammability_of_the_converted_fire(gd, worker):
    """Four of five real Incinerate characters use the keystone. Their Chaos Damage counted as no Flammability at all."""
    spec = dict(classId=1, ascendancyId=0, level=90, nodes=[], items=[], mainSocketGroup=1, skills=[
        {"gems": [{"name": "Incinerate", "level": 20, "quality": 0, "statSet": 1}], "includeInFullDPS": True}])
    seen = {}
    for mods in ("", "Blackflame Covenant"):
        assert worker.evaluate_spec(dict(spec, config={"customMods": mods})).ok
        out = worker.skill_output()["stats"]
        seen[mods] = next(g for g in worker.witness_groups() if g.index == 1).flammability
        assert (out.get("ChaosStoredHitMin", 0) > 0) == (out.get("FireStoredHitMin", 0) == 0) == bool(mods)
    assert seen["Blackflame Covenant"] == pytest.approx(seen[""], rel=.02) and seen[""] > 0


def _burn(**kw):
    return CompoundingBurn(**{**dict(flammability=10., duration=4., mana=1200., regen=95., fuel_per_mana=.002,
                                     cost=300., cast=.5), **kw})


def test_the_flame_ramps_up_burns_on_and_counts_from_one_again():
    # Official mode starts with an empty fuel tank (0 free pre-fight Mana fuel).
    cold = _burn(channel=2.1).fight()
    assert cold.fuel == 0.0 and not cold.channelling
    fight = _burn(channel=2.1).fight(start_full=True)
    seen = [fight.tick() for _ in range(28)]
    assert seen[:6] == [0, 0, 0, 0, 1, 2], "it ignites from 50% Flammability"
    assert seen[-1] == 24 and fight.count == 0
    after = [fight.tick() for _ in range(round(4 / BURN_TICK))]
    assert after[:24] == [24] * 24 and after[25:28] == [25, 26, 27], "it burns on until the next use beats it"
    empty = _burn(mana=0.).fight(start_full=True)
    seen = [empty.tick() for _ in range(round(10 / BURN_TICK))]
    assert max(seen) == 62 and seen[66 + round(3.9 / BURN_TICK)] == 62 and seen[-1] == 0, "no mana, no second use"
    rolled = _burn().fight(start_full=True)
    for _ in range(28):
        rolled.tick()
    assert [rolled.tick(free=False) for _ in range(4)] == [24] * 4 and rolled.count == 0
    assert [rolled.tick() for _ in range(3)][-1] == 24 and 0 < rolled.count < 4, "a dodge restarts the count"


def test_incinerate_waits_for_the_mana_and_the_casts_that_make_its_fuel():
    main = GroupWitness(index=1, label="Main", gem_name="Incinerate", mana_fuel=2., ignite_duration=4.,
                        flammability=10., weapon_set=1)
    filler = GroupWitness(index=2, label="Curse", gem_name="Flame Wall", mana_cost=300., speed=2., weapon_set=2)
    st = BuildStats.from_dict({"mana": 1200.0, "manaRegen": 95.0})
    burn = compounding_burn(st, [main, filler], 60., .18)
    assert burn.swap == .18 and burn.mean == pytest.approx(burn.average(60.)) and 0 < burn.mean < BURN_FULL
    assert burn.mean == max(replace(burn, channel=c).average(60.) for c in (1., 2.1, 3., 4., 5.))
    assert compounding_burn(st, [main], 60., .18) is None, "nothing to spend mana on"
    assert compounding_burn(st, [main, replace(filler, mana_cost=1300.)], 60., .18) is None, "never affordable"
    for worse in (replace(filler, mana_cost=20., speed=1.),):
        assert compounding_burn(st, [main, worse], 60., .18).mean < burn.mean
    richer = BuildStats.from_dict({"mana": 1200.0, "manaRegen": 400.0})
    assert compounding_burn(richer, [main, filler], 60., .18).mean > burn.mean
    assert compounding_burn(st, [replace(main, flammability=.5), filler], 60., .18) is None, "never reaches 50%"


def test_the_boss_simulator_follows_the_ramp_and_the_price_keeps_its_average(gd, monkeypatch):
    from test_sim_v3 import _make_stats
    gem = gd.find_gem("Incinerate")
    main = GroupWitness(index=1, label="Main", gem_name="Incinerate", mana_fuel=2., ignite_duration=6., flammability=15.)
    filler = GroupWitness(index=2, label="Curse", gem_name="Elemental Weakness", mana_cost=400., speed=2.5)
    raw = 6_000_000.
    st = _make_stats(effective_dps=raw, total_dot_dps=raw, mana=1200., mana_unreserved=1200., mana_regen=120.)
    st = replace(st, ignite_dps=raw)
    ev = SimpleNamespace(stats=st, group_witnesses=[main, filler])
    ramped, share = sim._with_burn(ev, gem, 1.)
    assert share == pytest.approx(ramped.burn.mean / BURN_FULL), "an unpaid full burn is charged"
    assert sim._with_burn(ev, gem, .3)[1] == .3, "a paid share is kept"
    assert sim._with_burn(ev, gd.find_gem("Spark"), 1.) == (st, 1.)
    # A fresh boss takes little damage in the same seconds, which would hide part of the ramp.
    monkeypatch.setattr(sim, "_fresh_boss", lambda seconds: 1.0)
    flat = [sim.simulate_boss_encounter(s, "map_boss_t15", runs=30, seed=5, main_gem=gem, combo_rotation_mult=share)
            for s in (st, ramped)]
    assert flat[1].avg_ttk_seconds > flat[0].avg_ttk_seconds + 1, "the first seconds deal little damage"


def test_a_cone_reaches_as_far_as_its_area():
    from poe2_engine.skill_geometry import resolve_skill_geometry
    wide, narrow = (resolve_skill_geometry("Incinerate", eval_stats=SimpleNamespace(area_of_effect_mod=a)) for a in (1., .5))
    assert (wide.range_m, narrow.range_m) == (5.8, 4.0)


def test_a_channel_with_a_cost_per_second_does_not_pay_the_start_cost_for_every_shot(gd):
    st = BuildStats.from_dict({"mana": 900.0, "manaCost": 38.0, "manaPerSecondCost": 57.0, "speed": 7.3,
                               "skillFlags": {"channel": True}})
    assert st.effective_mana_drain_per_sec() == 57
    assert replace(st, skill_flags={}).effective_mana_drain_per_sec() == pytest.approx(38 * 7.3)
    assert realized_cycle_dps_multiplier(gd.find_gem("Oil Barrage"), 7.3) == pytest.approx(3 / 5.5)


def test_blink_replaces_the_roll_that_lingering_illusion_needs():
    assert illusion_charges({"lingering illusion"}) and not illusion_charges({"lingering illusion", "blink"})


def test_a_second_slam_inside_blinks_cooldown_is_not_dodged(monkeypatch):
    from test_sim_v3 import _make_stats
    boss = replace(sim.BOSS_PROFILES["pinnacle_arbiter"], script="")
    monkeypatch.setitem(sim.BOSS_PROFILES, "pinnacle_arbiter", boss)
    rates = []
    for buffs, cooldown in ((), 3.5), (("Blink",), 0.), (("Blink",), 3.5), (("Blink",), 60.):
        build = _make_stats(active_buffs=list(buffs), blink_cooldown=cooldown, effective_dps=100_000)
        r = sim.simulate_boss_encounter(build, "pinnacle_arbiter", runs=60, seed=3)
        rates.append((r.survival_rate, r.avg_ttk_seconds))
    assert rates[0] == rates[1], "disabled Blink (blink_cooldown=0) is neutral"
    assert rates[3] != rates[1], "a used Blink cannot dodge again"


def test_oil_barrage_is_never_permanently_empowered(gd):
    gem = gd.find_gem("Oil Barrage")
    st = BuildStats.from_dict({"mana": 500.0, "speed": 7.0})
    cfg, _ = witness_earned_config({"usePowerCharges": True}, gem, [], [{"label": "x", "gems": [{"name": "Lingering Illusion"}]}],
                                   st, game_data=gd)
    assert "usePowerCharges" not in cfg
    assert _default_stat_set_for_gem(gem, has_power_charges=False) == 1


def test_an_offering_takes_skeletons_out_of_the_army(gd, worker):
    army = GroupWitness(index=1, label="Main", gem_name="Skeletal Sniper", skeletons=9, revival_time=6.)
    other = GroupWitness(index=2, label="Cleric", gem_name="Skeletal Cleric", skeletons=1, revival_time=6.)
    spike = GroupWitness(index=3, label="Pain Offering", gem_name="Pain Offering", skewered=2, duration=8.)
    assert skewered_army([army, other]) == 1
    assert skewered_army([army, other, spike]) == pytest.approx(1 - 2 * (1 + 6 / 8) / 10), "on the spike and reviving"
    assert skewered_army([replace(army, skeletons=1), other, spike]) == 0
    assert skewered_army([replace(army, skeletons=0), other, spike]) == 1, "a companion loses nothing"
    djinn = GroupWitness(index=1, label="Main", gem_name="Navira, the Last Mirage", own_dps=3000.)
    beside = replace(army, index=2, skeletons=4, own_dps=250., included_in_full_dps=True, minion_area_radius=20.)
    lost = 2 * (1 + 6 / 8) / 4
    assert skewered_army([djinn, beside, spike]) == pytest.approx(1 - .25 * lost), "only the army's quarter of the damage"
    assert skewered_army([djinn, beside]) == skewered_army([djinn, replace(beside, included_in_full_dps=False), spike]) == 1
    assert companions([djinn, beside]) == {"companion_share": .25, "companion_area": 2.}
    assert companions([djinn, beside, spike])["companion_share"] == pytest.approx(.25 * (1 - lost) / (1 - .25 * lost))
    assert companions([army, beside]) == companions([djinn]) == {}
    offering = [{"name": "Pain Offering", "level": 20, "quality": 0}]
    for supports, taken in (([], 1), ([{"name": "Danse Macabre", "level": 1, "quality": 0}], 2)):
        spec = dict(classId=1, ascendancyId=0, level=90, nodes=[], items=[], config={}, mainSocketGroup=1, skills=[
            {"gems": [{"name": "Skeletal Sniper", "level": 20, "quality": 0, "count": 5}], "includeInFullDPS": True},
            {"label": "Pain Offering", "gems": offering + supports}])
        ev = worker.evaluate_spec(spec)
        groups = worker.witness_groups()
        assert [(g.skeletons, g.skewered) for g in groups] == [(5, 0), (0, taken)]
        share = 1 - taken * (1 + groups[0].revival_time / groups[1].duration) / 5
        assert skewered_army(groups) == pytest.approx(share) and share < 1
        paid = evaluate_paid_boss_cycle(gd.find_gem("Skeletal Sniper"), [], ev.stats, groups, gd)
        alone = evaluate_paid_boss_cycle(gd.find_gem("Skeletal Sniper"), [], ev.stats, groups[:1], gd)
        # Rules v3.39: Pain Offering now bills its 0.6s cast-time overhead in addition to skewered Skeleton loss.
        assert paid.utility_overhead_frac > 0.05
        assert paid.realized_paid_dps == pytest.approx(
            share * (1.0 - paid.utility_overhead_frac) * alone.realized_paid_dps, rel=.02
        )


def test_an_offering_that_empties_the_army_is_not_cast(gd):
    army = GroupWitness(index=1, label="Main", gem_name="Skeletal Sniper", skeletons=1, revival_time=6.)
    spike = GroupWitness(index=2, label="Pain Offering", gem_name="Pain Offering", skewered=1, duration=8.)
    assert last_skeleton_offerings([army, spike]) == [spike]
    assert last_skeleton_offerings([replace(army, skeletons=3), spike]) == [spike]
    assert last_skeleton_offerings([replace(army, skeletons=4), spike]) == []
    assert last_skeleton_offerings([replace(army, skeletons=0), spike]) == [], "a companion build pays elsewhere"
    groups = [{"gems": [{"name": "Skeletal Sniper", "count": 1}]}, {"gems": [{"name": "Pain Offering"}]}]
    assert missing_offering_targets(gd, groups) == {1: (1, 3)}
    groups[0]["gems"][0]["count"] = 3
    assert not missing_offering_targets(gd, groups)


def test_the_offering_fits_the_army(gd):
    """Each Skeleton stands on the spike and then revives, so every cast needs others than the one before."""
    def fitted(name, count, *links):
        groups = [{"gems": [{"name": name, "count": count}]},
                  {"gems": [{"name": "Pain Offering"}, *({"name": n} for n in links)]}]
        before = repr(groups)
        kept = fit_offerings(gd, groups)
        assert repr(groups) == before, "the caller's groups stay as they are"
        return [g["name"] for g in kept[1]["gems"][1:]] if len(kept) > 1 else None
    both = ("Danse Macabre", "Prolonged Duration II")
    assert fitted("Skeletal Sniper", 12, *both) == ["Prolonged Duration II"]
    assert fitted("Skeletal Sniper", 5, *both) is None and fitted("Skeletal Sniper", 6) == []
    army = {"gems": [{"name": "Skeletal Warrior", "count": 4}]}
    groups = [{"gems": [{"name": "Tamed Companion"}]}, army, {"gems": [{"name": "Pain Offering"}, {"name": "Danse Macabre"}]}]
    assert fit_offerings(gd, groups) == groups, "four Skeletons take turns in pairs"
    army["gems"][0]["count"] = 2
    assert fit_offerings(gd, groups) == [*groups[:2], {"gems": [{"name": "Pain Offering"}]}]
    army["gems"][0]["count"] = 1
    assert fit_offerings(gd, groups) == groups[:2]
    paid = {**army, "gems": [{"name": "Skeletal Reaver", "count": 8}], "includeInFullDPS": True}
    assert fit_offerings(gd, [groups[0], paid, groups[2]])[2] == {"gems": [{"name": "Pain Offering"}]}, "the army fights too"


def test_map_monsters_burn_with_the_ramp_and_other_skills_do_not(gd):
    burn = _burn().planned(60.)
    ticks = 20  # 1 + 2 + ... + 20 Ignites, one tick each
    average = ticks * (ticks + 1) / 2 * BURN_TICK / burn.mean
    assert burn.fresh_target(average) == pytest.approx(ticks * BURN_TICK) and ticks * BURN_TICK > average
    long = burn.fresh_target(60.)
    assert 60 <= long < 63 and burn.fresh_target(0.) == 0
    stats = SimpleNamespace(burn=burn)
    assert sim._map_burn(gd.find_gem("Incinerate"), SimpleNamespace(burn=None), stats) is burn
    assert sim._map_burn(gd.find_gem("Fireball"), stats) is None


def test_an_army_beside_the_main_skill_keeps_its_own_reach():
    st = replace(BuildStats.from_dict({"mana": 500.}), minion_hit_dps=1e5, minion_speed=1., average_damage=0.)
    swarm = SimpleNamespace(archetype="minion_pack", granted_effect_id="RavenousSwarmPlayer", radius_m=4., aoe_mod=1.)

    def reach(**army):
        return sim._skill_coverage_factor(None, 1., replace(st, **army), swarm)

    assert reach() == pytest.approx(6.)
    assert reach(companion_share=.5) == pytest.approx(3.5), "half of the damage comes from attacks that hit one monster"
    assert reach(companion_share=.5, companion_area=2.) == pytest.approx(4.75)
