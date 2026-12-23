"""Imminent Doom on a Curse with toads: Doom Blast on top of them. Every expected number is worked out beside it."""
from contextlib import closing
from dataclasses import replace

import pytest

from poe2_engine import mechanic_primitives, official_credit, toads
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, PoBWorker
from poe2_engine.uniques import format_unique_for_pob

TOAD_RATE, PER_CAST = 1.35, 0.7  # toads a second for each area, blasts for each cast


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.fixture(params=["verified", "unverified_hypothesis"])
def rule(request, monkeypatch):
    """The toads are open, Doom Blast has this status, whatever the registry says today."""
    registry, rows = mechanic_primitives.load_verified_interactions(), {}
    for rid, status in ((toads.RULE, "verified"), (toads.DOOM_RULE, request.param)):
        row = registry.get(rid)
        parts = tuple(replace(p, state="supported") if p.id == toads.DOOM_PART else p for p in row.parts)
        rows[rid] = replace(row, status=status, credit_blockers=(), parts=parts)
    status_of = official_credit.status_of
    monkeypatch.setattr(official_credit, "status_of", lambda r: (rows[r], rows[r].status) if r in rows else status_of(r))
    return request.param


opened = pytest.mark.parametrize("rule", ["verified"], indirect=True)

# Two areas for two casts a second. Path of Building lists 8 toads of 1000 damage. A Doom Blast deals 1750.
LISTED = BuildStats.from_dict(dict(effectiveDPS=8000, totalDPS=8000, averageDamage=1000, speed=8, chaosDPS=8000, life=2000,
                                   lifeLeechRate=80))
CURSE = dict(curse="Despair", areas=2, castRate=2, duration=5, delay=0, manaCost=100, lifeCost=30, esCost=0,
             lifePercentCost=0, dps=8000, doomHit=1750, areaLimit=2, otherCurses=0)
TOADS_ONLY = 2 * TOAD_RATE * 1000


@opened
def test_blasts_come_on_top_of_the_toads_without_another_cost(rule):
    assert official_credit.cautious_rate(toads.DOOM_RULE) == PER_CAST
    paid, plain = toads.price(LISTED, CURSE), toads.price(LISTED, {**CURSE, "doomHit": 0})
    assert plain.effective_dps == pytest.approx(TOADS_ONLY)
    assert paid.effective_dps == pytest.approx(TOADS_ONLY + 2 * PER_CAST * 1750)  # two casts
    assert paid.chaos_dps == pytest.approx(paid.effective_dps) == pytest.approx(paid.average_damage * paid.speed)
    assert paid.effective_mana_drain_per_sec() == pytest.approx(200) and paid.speed == plain.speed  # two casts of 100
    assert paid.life_leech_rate == plain.life_leech_rate


def test_a_closed_rule_changes_nothing(rule):
    paid, plain = toads.price(LISTED, CURSE), toads.price(LISTED, {**CURSE, "doomHit": 0})
    assert (paid == plain) is (rule != "verified")


@opened
@pytest.mark.parametrize("change", [dict(areaLimit=3), dict(areaLimit=3, areas=1.5), dict(otherCurses=1), dict(delay=.5),
                                    dict(castRate=4.1), dict(doomHit=0)])
def test_only_what_was_filmed_is_paid(rule, change):
    """A higher limit leaves the old areas standing, also with slow casts. A second Curse, a delay and a faster Curse were
    never filmed. No hit: no Spell Cascade."""
    assert toads.price(LISTED, {**CURSE, **change}) == toads.price(LISTED, {**CURSE, **change, "doomHit": 0})


@opened
def test_more_casts_than_filmed_earn_no_more_blasts(rule):
    at = {c: toads.price(LISTED, {**CURSE, "castRate": c}).effective_dps for c in (2.7, 3.9)}
    assert at[3.9] == pytest.approx(at[2.7]) == pytest.approx(TOADS_ONLY + 2.7 * PER_CAST * 1750)


@opened
def test_packs_and_rares_see_only_the_toads(rule):
    from poe2_engine.rotation_optimizer import rare_rotation_stats
    from poe2_engine.sim import _skill_boss_uptime_factor, _skill_pack_uptime_factor

    paid = toads.price(LISTED, CURSE)
    assert paid.effective_dps * paid.pack_share == pytest.approx(TOADS_ONLY)
    assert _skill_pack_uptime_factor(None, paid) == pytest.approx(_skill_boss_uptime_factor(None, paid) * paid.pack_share)
    assert BuildStats.from_dict({}).pack_share == 1
    alone = toads.price(LISTED, {**CURSE, "doomHit": 0})
    for witnessed in (0.0, 3000.0):  # the paid rotation of the boss holds the blasts as well
        rare = rare_rotation_stats(paid, None, 1.0, witnessed * paid.effective_dps / alone.effective_dps)
        assert rare.effective_dps == pytest.approx(rare_rotation_stats(alone, None, 1.0, witnessed).effective_dps)
        assert rare.pack_share == 1  # taken off once


def test_the_search_links_both_supports_only_with_an_open_rule(gd, rule):
    curse, is_open = gd.find_gem("Despair"), rule == "verified"
    linked = [s.name for s in toads.with_support(gd, curse, [], 5)]
    assert linked == [toads.SUPPORT, *(toads.DOOM_LINKS if is_open else ())]
    assert [s.name for s in toads.with_support(gd, curse, [], 2)] == [toads.SUPPORT]  # no room for both
    assert ("Imminent Doom" in [s.name for s in gd.get_compatible_supports(curse)]) is is_open
    assert "Imminent Doom" not in [s.name for s in gd.get_compatible_supports(gd.find_gem("Fireball"))]


def test_blasts_never_leak_into_another_skill(gd, rule):
    """Path of Building adds them to Full DPS of every build with a Curse that holds the support."""
    boots = next(u for u in gd.uniques if u["name"] == toads.BOOTS)

    def group(label, names, part=1):
        return dict(label=label, enabled=True, includeInFullDPS=True, mainActiveSkill=part,
                    gems=[dict(id=gd.find_gem(n).id, name=n, level=1 if i else 25, quality=0) for i, n in enumerate(names)])

    def stats(*groups):
        ev = worker.evaluate_spec(dict(
            className="Witch", ascendancyName="Blood Mage", level=95, nodes=[], config={}, skills=list(groups),
            items=[dict(slot="Boots", raw=format_unique_for_pob(boots["raw"]))]))
        assert ev.ok
        return ev.stats

    with closing(PoBWorker()) as worker:
        casts = stats(group("Main", ["Despair"])).speed
        plain = stats(group("Main", ["Despair", toads.SUPPORT]))
        for part in (1, 2, 3):  # whichever effect the import selects
            both = stats(group("Main", ["Despair", toads.SUPPORT, *toads.DOOM_LINKS], part))
            alone = stats(group("Main", ["Despair", toads.SUPPORT, "Imminent Doom"], part))
            assert alone.effective_dps == pytest.approx(plain.effective_dps)  # no Spell Cascade
            if rule == "verified":  # the base hits have the ratio (5681 + 10551) / (3246 + 6029), 1.75
                blast = (both.effective_dps - plain.effective_dps) / (PER_CAST * casts)
                assert blast == pytest.approx(1.75 * plain.average_damage, rel=.01)
            else:
                assert both.effective_dps == pytest.approx(plain.effective_dps)
            assert both.mana_cost * both.speed == pytest.approx(plain.mana_cost * plain.speed)
        full = ["Despair", toads.SUPPORT, *toads.DOOM_LINKS]
        single = stats(group("Main", full)).effective_dps
        for extra in ([group("Main", [*full, "Overabundance I"])], [group("Main", full), group("Curse", ["Enfeeble"])]):
            assert stats(*extra).effective_dps <= plain.effective_dps * 1.001 <= single * 1.001  # higher limit, second Curse
        for links in (["Imminent Doom"], ["Cursed Ground", *toads.DOOM_LINKS]):
            for part in (1, 2):
                assert stats(group("Main", ["Despair", *links], part)).effective_dps == 0
            fire = group("Fire", ["Fireball"])
            beside = stats(fire, group("Curse", ["Despair", *links])).effective_dps
            assert beside == pytest.approx(stats(fire, group("Curse", ["Despair"])).effective_dps)
