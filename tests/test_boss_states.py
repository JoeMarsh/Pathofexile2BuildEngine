"""Combat states that last a whole boss fight come from the build's own numbers or from a verified rule."""
from dataclasses import replace

import pytest

from poe2_engine import official_credit
from poe2_engine.boss_states import armour_stays_broken, exposure_lasts, smelting_stacks, two_active
from poe2_engine.data_extractor import load_game_data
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


def test_smelting_counts_full_breaks_of_the_linked_skill(gd):
    breaker = dict(armour_break_per_hit=9000.0, **BREAK)
    linked = lambda **values: group("Armour Breaker", "Uruk's Smelting", **{**breaker, **values})
    stacks = lambda skill, *groups: smelting_stacks(gd.find_gem(skill), stats(), groups)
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


def test_a_linked_exposure_needs_its_ailment(monkeypatch):
    burning = group("Flame Wall", "Fire Exposure", ignite_chance=60.0)
    assert exposure_lasts("Cold", [group("Frost Bomb")]), "no support, so the flag of the skill counts"
    assert not exposure_lasts("Fire", [burning]), "the rule of the supports is open"
    assert exposure_lasts("Cold", [burning]), "the support of another element"
    with monkeypatch.context() as m:
        m.setattr("poe2_engine.boss_states.allowed", lambda *_: True)
        assert exposure_lasts("Fire", [burning])
        assert not exposure_lasts("Lightning", [group("Orb of Storms", "Lightning Exposure", shock_chance=5.0)])
        assert exposure_lasts("Cold", [group("Comet", "Cold Exposure", freeze_buildup_per_use=200.0)])
        assert not exposure_lasts("Cold", [group("Eye of Winter", "Cold Exposure", freeze_buildup_per_use=.02),
                                           group("Comet", index=1, freeze_buildup_per_use=200.0)]), "the linked skill has to Freeze"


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
        ev = worker.evaluate_spec(dict(
            className="Witch", ascendancyName=lich.name, level=90, nodes=[int(node)], items=[], mainSocketGroup=1,
            skills=[{"label": "Main", "gems": [{"name": "Frostbolt", "level": 1, "quality": 0}]}],
            config={"enemyIsBoss": "Pinnacle", "enemyLevel": 82}, includeGroupWitness=True))
        assert ev.ok, ev.error
        if "Eldritch Empowerment" in ev.stats.allocated_asc_notables:
            assert (ev.stats.es_sacrifice_pct_on_cast, ev.stats.es_sacrifice_more) == (5, 30)
        assert ev.stats.cold_dps > 0 and ev.group_witnesses[0].chill_chance == 0
    finally:
        worker.close()
