"""Combat states that last a whole boss fight come from the build's own numbers or from a verified rule."""
from dataclasses import replace

import pytest

from poe2_engine import official_credit
from poe2_engine.boss_states import armour_stays_broken, exposure_lasts, smelting_stacks, two_active
from poe2_engine.data_extractor import load_game_data
from poe2_engine.optimizer import infer_earned_config
from poe2_engine.pob_runtime import BuildStats, GroupWitness, PoBWorker
from poe2_engine.sim import simulate_boss_encounter
from poe2_engine.verifier import witness_earned_config


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def stats(**extra):
    return BuildStats.from_dict({"mana": 5000.0, "manaRegen": 500.0, "speed": 2.0, "effectiveDPS": 1e5, "totalDPS": 1e5,
                                 "life": 2000.0, **extra})


def group(name, *supports, index=2, **values):
    return GroupWitness(index, name, name, gems=[name, *supports], **{"speed": 2.0, "hit_chance": 100.0, **values})


def earned(gd, name, st, *groups):
    with official_credit.trace() as asked:
        cfg, _ = witness_earned_config({}, gd.find_gem(name), [], [], st, group_witnesses=list(groups), game_data=gd)
    return cfg, {row.rule_id for row in asked}


BREAK = dict(armour_break_duration=15.0, enemy_base_armour=8063.0)


@pytest.fixture
def worker_groups():
    worker = PoBWorker()

    def first(items, *names):
        result = worker.evaluate_spec(dict(
            classId=2, ascendancyId=0, level=90, nodes=[], items=items, mainSocketGroup=1, config={"enemyIsBoss": "Pinnacle"},
            includeGroupWitness=True, skills=[{"gems": [{"name": n, "level": 20, "quality": 0} for n in names], "includeInFullDPS": True}]))
        assert result.ok, result.error
        return next(w for w in result.group_witnesses if w.index == 1)
    yield first
    worker.close()


def test_smelting_counts_full_breaks_of_the_linked_skill(gd, monkeypatch):
    breaker = dict(armour_break_per_hit=9000.0, **BREAK)
    linked = lambda **values: group("Armour Breaker", "Uruk's Smelting", **{**breaker, **values})
    stacks = lambda skill, *groups: smelting_stacks(gd.find_gem(skill), stats(), groups)
    # Official mode: `uruks_smelting_stacks` is unverified -> zero unverified stacks.
    assert stacks("Perfect Strike", linked()) == 0
    assert stacks("Sunder", linked()) == 0
    with monkeypatch.context() as m:
        m.setattr("poe2_engine.boss_states.allowed", lambda *a, **k: True)
        # The enemy stays broken for 15 seconds, so the four stacks come 15.5 seconds apart.
        assert stacks("Perfect Strike", linked()) == 2
        assert stacks("Sunder", linked()) == 1, "Sundered Armour cannot be broken again"
        assert stacks("Shield Wall", linked(armour_break_per_hit=0.0)) == 0
        assert stacks("Shield Wall", linked(consumes_armour_break=True)) == 0
        assert stacks("Perfect Strike", group("Armour Breaker", **breaker)) == 0, "another skill's break adds nothing"


def test_broken_armour_needs_a_measured_break_that_lasts():
    wall = group("Shield Wall", index=1)
    breaker = lambda amount: group("Armour Breaker", armour_break_per_hit=amount, **BREAK)
    assert not armour_stays_broken([wall, group("Earthquake")]), "a flag without an amount"
    assert armour_stays_broken([wall, breaker(9000.0)])
    assert armour_stays_broken([wall, breaker(800.0)]), "11 hits, 5.5 of 20.5 seconds"
    assert not armour_stays_broken([wall, breaker(500.0)]), "17 hits, 8.5 of 23.5 seconds"
    assert armour_stays_broken([]), "the search has no numbers yet"


def test_styrns_ferocity_breaks_ten_percent_of_physical_damage(worker_groups):
    mace = {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Mace\nFortified Hammer\n--------\nImplicits: 0\n"
                                       "Adds 100 to 200 Physical Damage\n"}
    shield = {"slot": "Weapon 2", "raw": "Rarity: RARE\nTest Shield\nEffigial Tower Shield\n--------\nImplicits: 0\n"}
    plain, linked = (worker_groups([mace, shield], "Shield Wall", *support)
                     for support in ((), ("Styrn's Ferocity",)))
    assert plain.armour_break_per_hit == 0
    landed = linked.average_damage / (linked.hit_chance / 100)
    assert linked.armour_break_per_hit == pytest.approx(.1 * landed), "all of it is Physical here"


EXPOSABLE = {f"canApply{e}Exposure": True for e in ("Fire", "Cold", "Lightning")}


def exposed(cfg):
    return {k[14:-8] for k, v in cfg.items() if k.startswith("conditionEnemy") and k.endswith("Exposure") and v}


def test_a_linked_exposure_needs_its_ailment(gd, monkeypatch):
    burning = group("Fireball", "Fire Exposure", ignite_chance=80.0, average_damage=500.0)
    fake_wall = group("Flame Wall", "Fire Exposure", ignite_chance=80.0, average_damage=0.0)
    assert exposure_lasts([group("Molten Blast")]), "no support, so the flag of the skill counts"
    assert not exposure_lasts([burning]), "the rule of the supports is open"
    assert not exposure_lasts([burning, group("Frost Bomb")]), "Preview pays the bomb by itself, without a flag"
    cfg, rules = earned(gd, "Arc", stats(**EXPOSABLE), group("Skeletal Frost Mage", "Cold Exposure"))
    assert not exposed(cfg) and "exposure_support_ailment" in rules, "one Exposure lowers all three, so no way round"
    with monkeypatch.context() as m:
        m.setattr("poe2_engine.boss_states.allowed", lambda *_: True)
        assert exposed(earned(gd, "Arc", stats(**EXPOSABLE), burning)[0]) == {"Fire", "Cold", "Lightning"}
        assert not exposure_lasts([fake_wall]), "fakeHit (average_damage == 0) cannot trigger Exposure"
        assert not exposure_lasts([group("Orb of Storms", "Lightning Exposure", shock_chance=5.0, average_damage=500.0)])
        assert exposure_lasts([group("Comet", "Cold Exposure", index=1, freeze_buildup_per_use=200.0, average_damage=500.0)])
        assert not exposure_lasts([group("Eye of Winter", "Cold Exposure", freeze_buildup_per_use=.02, average_damage=500.0),
                                   group("Comet", index=1, freeze_buildup_per_use=200.0, average_damage=500.0)]), "the linked skill has to Freeze"


def test_exposure_of_a_skill_that_never_meets_the_boss_pays_nothing(gd, monkeypatch):
    monkeypatch.setattr("poe2_engine.boss_states.allowed", lambda *_: True)
    bolt = group("Fireball", "Fire Exposure", ignite_chance=80.0, average_damage=500.0)
    assert exposed(earned(gd, "Arc", stats(**EXPOSABLE), bolt)[0])
    assert not exposed(earned(gd, "Arc", stats(**EXPOSABLE), replace(bolt, label="Clear (Fireball)"))[0])
    assert not exposed(earned(gd, "Arc", stats(**EXPOSABLE), replace(bolt, is_herald=True))[0])
    cfg, _ = witness_earned_config({}, gd.find_gem("Arc"), [], [], stats(**EXPOSABLE), group_witnesses=[bolt],
                                   one_button=True, game_data=gd)
    assert not exposed(cfg), "one button never casts the secondary utility"


def test_the_search_gives_an_unproven_exposure_support_no_credit(gd):
    flags = stats(**EXPOSABLE)
    config = lambda **more: infer_earned_config({}, gd.find_gem("Arc"), [], eval_stats=flags, **more)
    linked = [{"gems": [{"name": "Skeletal Frost Mage"}, {"name": "Cold Exposure"}]}]
    assert exposed(config())
    assert not exposed(config(utility_groups=linked)), "a trial of a partner has no witnesses"
    assert not exposed(config(supports=["Lightning Exposure"]))


def test_exposure_in_the_presence_needs_the_boss_inside(gd):
    distance = lambda skill, *notables, base=None, **values: witness_earned_config(
        base or {}, gd.find_gem(skill), [], [], stats(allocatedAscNotables=[*notables], **values), group_witnesses=[],
        game_data=gd)[0].get("enemyDistance")
    season = "Turning of the Seasons"
    assert distance("Rapid Shot") == 35
    assert distance("Rapid Shot", season) == distance("Skeletal Storm Mage", season) == 41, "the Presence ends at 40"
    assert distance("Rapid Shot", season, presenceRadius=47.0) == 48, "a larger Presence brings nothing back"
    assert distance("Maul", season) == distance("Maul") == 10, "a melee skill keeps the boss inside"
    assert distance("Rapid Shot", base={"enemyDistance": 48}) == 35, "nothing stays after the notable is gone"
    searched = infer_earned_config({}, gd.find_gem("Rapid Shot"), [], eval_stats=stats(
        allocatedAscNotables=[season], presenceRadius=47.0))
    assert searched["enemyDistance"] == 48, "the search stands where the final price does"


def test_path_of_building_reports_the_presence_and_pays_the_exposure_only_inside():
    """40% more area makes the Presence larger than the 41 tenths that would do without it."""
    larger = {"slot": "Amulet", "raw": "Rarity: RARE\nTest Charm\nStellar Amulet\n--------\nImplicits: 0\n"
                                       "40% increased Presence Area of Effect\n"}
    worker = PoBWorker()

    def price(distance, *items):
        result = worker.evaluate_spec(dict(
            classId=11, ascendancyId=2, level=90, nodes=[28022, 62523], items=[*items], mainSocketGroup=1,
            config={"enemyIsBoss": "Pinnacle", "enemyDistance": distance},
            skills=[{"gems": [{"name": "Arc", "level": 20, "quality": 0}], "includeInFullDPS": True}]))
        assert result.ok, result.error
        return result.stats
    try:
        plain, large = price(41), price(41, larger)
        assert plain.presence_radius == 40 and large.presence_radius == 47
        assert large.effective_dps > 1.1 * plain.effective_dps, "41 is inside the larger Presence"
        assert price(48, larger).effective_dps == pytest.approx(plain.effective_dps, rel=.01)
    finally:
        worker.close()


def test_exposing_cry_has_to_be_ready_before_its_five_seconds_end():
    cry = lambda **values: group("Seismic Cry", "Exposing Cry", **{
        **dict(warcry_cast_time=.8, average_damage=70.0, cooldown=6.0), **values})
    assert exposure_lasts([cry()]), "5 of 6.8 seconds"
    assert not exposure_lasts([cry(cooldown=8.0)]), "5 of 8.8 seconds"
    assert not exposure_lasts([cry(average_damage=0.0)]), "it Exposes on Hit"
    assert not exposure_lasts([cry(cooldown=0.0)]), "nobody knows how often it is shouted"
    assert exposure_lasts([cry(), group("Flame Wall", "Fire Exposure")]), "a source of its own next to the open rule"


def test_tailwind_grows_between_hits(gd):
    stacks = lambda **values: earned(gd, "Ice Shot", stats(allocatedAscNotables=["Gathering Winds"], **values))[0].get(
        "multiplierTailwind")
    assert stacks(speed=1.0) == 1
    assert stacks(speed=1.0) < stacks(speed=2.0) <= stacks(speed=12.0) == 3, "six players on film hold at least three"
    assert "tailwind_between_hits" in earned(gd, "Ice Shot", stats(allocatedAscNotables=["Gathering Winds"]))[1]


def test_withering_presence_needs_a_skill_that_ends_within_four_metres(gd):
    aura = GroupWitness(5, "Withering Presence", "Withering Presence", is_reservation=True, wither_period=1.4, duration=6.0)
    rule = "withering_presence_boss_contact"
    for name, area, contact in (("Viper Strike", 0.0, True), ("Soul Extraction", 38.0, True), ("Soul Extraction", 45.0, False),
                                ("Flameblast", 25.0, True), ("Flameblast", 60.0, False), ("Incinerate", 58.0, False),
                                ("Poisonburst Arrow", 0.0, False), ("Dark Effigy", 0.0, False), ("Poison Trap", 16.0, False)):
        cfg, rules = earned(gd, name, stats(areaRadius=area), aura)
        assert (cfg.get("multiplierWitheredStackCount") == 4, rule not in rules) == (contact, contact), name
    assert rule not in earned(gd, "Dark Effigy", stats())[1], "nobody asks without the aura"


def test_states_without_numbers_ask_their_rule(gd):
    def asks(rule, key, skill, st, *groups):
        cfg, rules = earned(gd, skill, st, *groups)
        return rule in rules and not cfg.get(key)

    cfg, _ = earned(gd, "Maul", stats(allocatedAscNotables=["Predatory Instinct"]))
    assert cfg["conditionEnemyHasOpenWeakness"], "verified, the bridge counts it for 34%"
    assert "conditionEnemyHasOpenWeakness" not in earned(gd, "Maul", stats())[0]
    assert asks("critical_weakness_from_mark", "enemyCriticalWeaknessStacks", "Ice Shot",
                stats(allocatedAscNotables=["Bullseye"], canApplyCriticalWeakness=True))
    slam = group("Earthquake", "Exploit Weakness", consumes_armour_break=True)
    assert asks("armour_between_consumptions", "conditionEnemyArmourBroken", "Shield Wall", stats(canArmourBreak=True), slam)
    cfg, _ = earned(gd, "Shield Wall", stats(canArmourBreak=True),
                    group("Earthquake", armour_break_per_hit=9000.0, **BREAK))
    assert cfg["conditionEnemyArmourBroken"]


def test_a_second_shock_needs_two_within_eight_seconds(gd):
    assert two_active(22, 2.3, 8) == pytest.approx(.93, abs=.01)
    shocks = lambda chance: earned(gd, "Wind Blast", stats(allocatedAscNotables=["Strike Twice"], shockChance=chance), group(
        "Wind Blast", index=1, shock_chance=chance))[0]
    assert shocks(22.0)["ShockStacks"] == 2
    once = shocks(9.0)
    assert once["conditionEnemyShocked"] and "ShockStacks" not in once


def test_a_skill_that_roots_the_player_is_not_used_on_the_move(gd):
    moving = lambda name, speed: earned(gd, name, stats(movingSkillSpeed=speed))[0]["conditionMoving"]
    assert moving("Ice Shot", .7) and not moving("Maul", 0.0) and moving("Skeletal Brute", 0.0)


def test_only_a_full_sacrifice_strengthens_a_spell(gd):
    gem = gd.find_gem("Arc")
    tough = {f"{kind}_max_hit": 1e8 for kind in ("phys", "fire", "cold", "lightning", "chaos", "min_ele")}
    base = replace(stats(life=1e6, energyShield=4000.0, esSacrificePctOnCast=5.0, esSacrificeMore=30.0,
                         skillFlags={"spell": True}), **tough)
    realized = lambda st: simulate_boss_encounter(st, runs=40, main_gem=gem).realized_dps
    assert base.es_sacrifice_per_sec(2.0) == 400
    assert replace(base, skill_flags={"attack": True}).es_sacrifice_per_sec(2.0) == 0, "only a Spell sacrifices"
    # Without a recharge the pool is empty after twenty casts.
    assert realized(base) < .93 * realized(replace(base, es_sacrifice_more=0.0))


def test_the_bridge_reads_the_sacrifice_and_ignores_weak_chills(gd):
    worker = PoBWorker()
    try:
        lich = next(a for c in gd.classes.values() for a in c.ascendancies if a.name == "Lich")
        node = next(n for n, v in gd.nodes.items() if v.get("name") == "Eldritch Empowerment")
        ev_off = worker.evaluate_spec(dict(
            className="Witch", ascendancyName=lich.name, level=90, nodes=[int(node)], items=[], mainSocketGroup=1,
            skills=[{"label": "Main", "gems": [{"name": "Frostbolt", "level": 1, "quality": 0}]}],
            config={"enemyIsBoss": "Pinnacle", "enemyLevel": 82}, includeGroupWitness=True))
        assert ev_off.ok, ev_off.error
        if "Eldritch Empowerment" in ev_off.stats.allocated_asc_notables:
            assert (ev_off.stats.es_sacrifice_pct_on_cast, ev_off.stats.es_sacrifice_more) == (5, 0)
        ev = worker.evaluate_spec(dict(
            className="Witch", ascendancyName=lich.name, level=90, nodes=[int(node)], items=[], mainSocketGroup=1,
            skills=[{"label": "Main", "gems": [{"name": "Frostbolt", "level": 1, "quality": 0}]}],
            config={"enemyIsBoss": "Pinnacle", "enemyLevel": 82, "eldritchEmpowermentSacrifice": True},
            includeGroupWitness=True))
        assert ev.ok, ev.error
        if "Eldritch Empowerment" in ev.stats.allocated_asc_notables:
            assert (ev.stats.es_sacrifice_pct_on_cast, ev.stats.es_sacrifice_more) == (5, 30)
        assert ev.stats.cold_dps > 0 and ev.group_witnesses[0].chill_chance == 0
    finally:
        worker.close()
