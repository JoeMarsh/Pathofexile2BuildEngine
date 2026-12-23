"""Doedre's Undoing: a Curse whose toads deal the damage. Every expected number is worked out in the comment beside it."""
from contextlib import closing
from dataclasses import replace

import pytest

from poe2_engine import mechanic_primitives, official_credit, toads
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.optimizer import enumerate_archetypes, is_viable_main_skill
from poe2_engine.pob_runtime import BuildStats, PoBWorker
from poe2_engine.uniques import format_unique_for_pob

RATE = 1.35  # explosions a second for each area, below the low end of six filmed boss fights


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.fixture(params=["verified", "unverified_hypothesis"])
def rule(request, monkeypatch):
    """The rule with this status, whatever the registry says today."""
    status_of = official_credit.status_of
    row = replace(mechanic_primitives.load_verified_interactions().get(toads.RULE), status=request.param, credit_blockers=())
    monkeypatch.setattr(official_credit, "status_of", lambda r: (row, row.status) if r == toads.RULE else status_of(r))
    return request.param


opened = pytest.mark.parametrize("rule", ["verified"], indirect=True)
closed = pytest.mark.parametrize("rule", ["unverified_hypothesis"], indirect=True)

# Two areas for two casts a second. Path of Building lists 8 explosions of 1000 damage each and no price.
LISTED = BuildStats.from_dict(dict(effectiveDPS=9000, totalDPS=8000, averageDamage=1000, speed=8, chaosDPS=8000, life=2000,
                                   lifeLeechRate=80, esLostPctOnUse=0))
TOADS = dict(curse="Despair", areas=2, castRate=2, duration=5, delay=0, manaCost=100, lifeCost=30, esCost=0,
             lifePercentCost=0, dps=8000)


@opened
def test_toads_earn_the_filmed_rate_and_pay_for_every_cast(rule):
    assert official_credit.cautious_rate(toads.RULE) == RATE
    paid = toads.price(LISTED, TOADS)
    assert paid.speed == pytest.approx(2 * RATE)
    assert paid.effective_dps == pytest.approx(2 * RATE * 1000)  # the other 1000 of Full DPS belong to another skill
    assert paid.life_leech_rate == pytest.approx(80 * 2 * RATE / 8)
    assert paid.effective_mana_drain_per_sec() == pytest.approx(200)  # two casts of 100
    assert paid.effective_life_drain_per_sec() == pytest.approx(60)  # two casts of 30


@opened
def test_a_slow_curse_cannot_burst_more_toads_than_it_spawns(rule):
    """An area holds four toads. At one cast every two seconds that is two explosions a second at most."""
    paid = toads.price(LISTED, {**TOADS, "castRate": .5})
    assert (paid.speed, paid.effective_dps) == (2, 2000)
    assert paid.effective_mana_drain_per_sec() == pytest.approx(50)


@opened
def test_only_what_was_filmed_is_paid(rule):
    """A support raises the limit to four areas, 16 listed explosions a second. Two of them count."""
    four = toads.price(replace(LISTED, speed=16), {**TOADS, "areas": 4, "dps": 16000})
    assert (four.speed, four.effective_dps) == pytest.approx((2 * RATE, 2 * RATE * 1000))
    assert toads.price(LISTED, {**TOADS, "castRate": 4.1}).effective_dps == 0


@opened
def test_an_activation_delay_earns_nothing(rule):
    """The fights behind the rate remove it with Windscream."""
    assert toads.price(LISTED, {**TOADS, "delay": 1.5}).effective_dps == 0


def test_a_closed_rule_offers_nothing_and_pays_nothing(gd, rule):
    is_open = rule == "verified"
    curse, tier = gd.find_gem("Despair"), BUDGET_TIERS["endgame"]
    assert is_viable_main_skill(curse) is is_open
    links = [s.name for s in gd.get_compatible_supports(curse)]
    assert (toads.SUPPORT in links) is is_open and (not is_open or links[0] == toads.SUPPORT)
    linked = [s.name for s in toads.with_support(gd, curse, [], tier.support_slots)]
    assert linked[:1] == [toads.SUPPORT] * is_open and set(linked[1:]) <= set(toads.DOOM_LINKS)  # test_doom_blast.py
    pairs = {g.name for _, _, g in enumerate_archetypes(gd, ascendancy_filter="Blood Mage")}
    assert ({"Despair", "Elemental Weakness"} <= pairs) is is_open
    paid = toads.price(LISTED, TOADS)
    values = (paid.effective_dps, paid.total_dps, paid.full_dps, paid.chaos_dps, paid.average_damage, paid.life_leech_rate)
    assert all(v > 0 for v in values) if is_open else values == (0,) * 6


@opened
def test_only_a_curse_with_this_support_may_be_a_main_skill(gd, rule):
    may = {g.name for g in gd.active_gems if "curse" in g.tags and is_viable_main_skill(g)}
    assert may == {"Despair", "Elemental Weakness", "Enfeeble", "Temporal Chains", "Vulnerability"}
    assert not any(toads.carries(g) for g in gd.gems_by_name.values() if g.is_support or "mark" in g.tags)
    # The support is a lineage gem and the boots are a unique.
    assert {n for n, t in BUDGET_TIERS.items() if toads.in_budget(t)} == {"mid_game", "endgame"}


def test_toads_never_leak_into_a_curse(gd, rule):
    """Path of Building adds them to Full DPS of any curse that holds the support."""
    boots = next(u for u in gd.uniques if u["name"] == toads.BOOTS)

    def spec(links, boots=boots, part=1, curse="Despair"):
        gems = [dict(id=gd.find_gem(n).id, name=n, level=25 if n == curse else 1, quality=0) for n in (curse, *links)]
        return dict(className="Witch", ascendancyName="Blood Mage", level=95, nodes=[], config={},
                    items=[dict(slot="Boots", raw=format_unique_for_pob(boots["raw"]))] if boots else [],
                    skills=[dict(label="Main", enabled=True, includeInFullDPS=True, mainActiveSkill=part, gems=gems)])

    with closing(PoBWorker()) as worker:
        bare = worker.evaluate_spec(spec([])).stats
        assert bare.effective_dps == 0 and bare.speed > 0
        for part in (1, 2):  # whichever effect the import selects
            ev = worker.evaluate_spec(spec([toads.SUPPORT], part=part))
            assert ev.ok and ev.main_skill_name == "Despair"
            s = ev.stats
            if rule == "verified":
                assert s.speed == pytest.approx(2 * RATE)
                assert s.effective_dps == pytest.approx(s.average_damage * 2 * RATE, rel=1e-3)
                assert s.mana_cost * s.speed == pytest.approx(bare.mana_cost * bare.speed)
            else:
                assert (s.effective_dps, s.full_dps, s.average_damage) == (0, 0, 0)
        assert worker.evaluate_spec(spec([toads.SUPPORT], boots=None)).stats.effective_dps == 0  # activation delay
        # A quick trial of another link has to see the new price of the Curse, not that of the trial before.
        cheap = spec([toads.SUPPORT, "Efficiency II"])
        worker.evaluate_spec(spec([toads.SUPPORT]))
        fast, full = worker.evaluate_skills_fast(cheap["skills"], 1).stats, worker.evaluate_spec(cheap).stats
        assert fast.mana_cost * fast.speed == pytest.approx(full.mana_cost * full.speed)
        assert fast.mana_cost * fast.speed < .95 * bare.mana_cost * bare.speed
        # As a side skill the group is in Full DPS too, and its toads still earn nothing.
        beside = spec([toads.SUPPORT])
        fire = gd.find_gem("Fireball")
        main = dict(label="Fire", enabled=True, includeInFullDPS=True, mainActiveSkill=1,
                    gems=[dict(id=fire.id, name=fire.name, level=20, quality=0)])
        both = worker.evaluate_spec({**beside, "skills": [main, *beside["skills"]]}).stats
        plain = worker.evaluate_spec({**beside, "skills": [main, *spec([])["skills"]]}).stats
        assert both.effective_dps == pytest.approx(plain.effective_dps)


@opened
def test_the_fight_model_sees_the_burst_of_a_toad(gd, rule):
    from poe2_engine.sim import _burst_reach, _first_clear_seconds, _skill_coverage_factor
    from poe2_engine.skill_geometry import resolve_skill_geometry

    curse, stats = gd.find_gem("Despair"), toads.price(LISTED, TOADS)
    shape = resolve_skill_geometry("Despair", eval_stats=stats)
    assert shape.radius_m == pytest.approx(1.6)  # stat set 787
    assert shape.range_m == resolve_skill_geometry("Despair").range_m
    monsters = _skill_coverage_factor(curse, 1.0, stats, shape)
    assert monsters == pytest.approx(_burst_reach(1.6))
    assert _first_clear_seconds(curse, stats, monsters, shape, 0.0, "main") >= toads.FIRST_BURST
