"""Elemental Discharge on a spell. Every expected number is worked out in the comment beside it."""
from contextlib import closing
from dataclasses import replace

import pytest

from poe2_engine import discharge, mechanic_primitives, official_credit
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, GroupWitness, PoBWorker
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle

CAP = 0.41  # blasts a second, the low end of eight filmed blasts


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.fixture(params=["verified", "unverified_hypothesis"])
def rule(request, monkeypatch):
    """The rule with this status and its rate settled, whatever the registry says today."""
    status_of = official_credit.status_of
    row = mechanic_primitives.load_verified_interactions().get(discharge.RULE)
    parts = tuple(replace(p, state="supported") if p.id == discharge.PART else p for p in row.parts)
    row = replace(row, status=request.param, credit_blockers=(), parts=parts)
    monkeypatch.setattr(
        official_credit, "status_of", lambda r: (row, row.status) if r == discharge.RULE else status_of(r))
    return request.param


opened = pytest.mark.parametrize("rule", ["verified"], indirect=True)
closed = pytest.mark.parametrize("rule", ["unverified_hypothesis"], indirect=True)

# One Comet a second for 1000 damage, a blast of 5000 after an Ignite.
COMET = BuildStats.from_dict(dict(effectiveDPS=1000, totalDPS=1000, averageDamage=1000, speed=1, dischargeHit=5000,
                                  life=2000, mana=1e6, manaUnreserved=1e6, manaRegen=1e6, manaCost=10))
OWN = GroupWitness(index=1, label="Main Skill", gem_name="Comet", gems=["Comet", discharge.SUPPORT], speed=1)
FIRE = GroupWitness(index=2, label="Combo (Fireball)", gem_name="Fireball", gems=["Fireball"], speed=2, action_rate=2,
                    ignite_chance=50, mana_cost=30)


@opened
def test_a_round_pays_for_the_igniting_casts(gd, rule):
    # Two Fireballs of 0.5 s ignite, a Comet follows within 1 s, then 1 s of immunity: one blast every 3 s.
    found = discharge.blasts("Comet", COMET, [OWN, FIRE])
    assert (found.rate, found.main_share) == pytest.approx((1 / 3, 2 / 3))
    assert found.mana_per_second == pytest.approx(20)  # 60 Mana every 3 s
    assert (found.dps, found.gain) == pytest.approx((5000 / 3, 4000 / 3))
    comet = gd.find_gem("Comet")
    plain = evaluate_paid_boss_cycle(comet, [], replace(COMET, discharge_hit=0), [OWN, FIRE], gd)
    paid = evaluate_paid_boss_cycle(comet, [discharge.SUPPORT], COMET, [OWN, FIRE], gd)
    free = 1 - plain.utility_overhead_frac
    assert paid.realized_paid_dps == pytest.approx(plain.realized_paid_dps * 2 / 3 + 5000 / 3 * free, abs=.1)


@opened
def test_a_perfect_igniter_ends_at_the_filmed_rate(rule):
    # 0.05 s to ignite, 0.05 s until the next hit and 1 s of immunity would allow 0.91 blasts a second.
    found = discharge.blasts("Comet", replace(COMET, speed=20), [OWN, replace(FIRE, speed=20, action_rate=20, ignite_chance=100)])
    assert official_credit.cautious_rate(discharge.RULE) == found.rate == CAP


@opened
@pytest.mark.parametrize("groups", [
    [OWN],  # the spell cannot ignite for itself
    [OWN, replace(FIRE, ignite_chance=0)],
    [OWN, replace(FIRE, ignite_chance=1)],  # a hundred casts for one Ignite cost more than the blast brings
    [OWN, replace(FIRE, gems=["Fireball", discharge.SUPPORT])],
    [OWN, replace(FIRE, trigger_rate=1)],
    [OWN, replace(FIRE, label="Clear (Fireball)")],
])
def test_no_ignite_no_blast(rule, groups):
    assert discharge.blasts("Comet", COMET, groups) is None


@closed
def test_a_closed_rule_pays_nothing(gd, rule):
    assert discharge.blasts("Comet", COMET, [OWN, FIRE]) is None
    assert discharge.worth("Comet", COMET, [OWN, FIRE]) == 0
    comet = gd.find_gem("Comet")
    paid = evaluate_paid_boss_cycle(comet, [discharge.SUPPORT], COMET, [OWN, FIRE], gd)
    assert paid.realized_paid_dps == evaluate_paid_boss_cycle(
        comet, [], replace(COMET, discharge_hit=0), [OWN, FIRE], gd).realized_paid_dps


def test_the_support_is_offered_only_with_an_open_rule(gd, rule):
    links = {g: {s.name for s in gd.get_compatible_supports(gd.find_gem(g), limit=99)} for g in ("Comet", "Spell Totem")}
    assert (discharge.SUPPORT in links["Comet"]) is (rule == "verified")
    assert discharge.SUPPORT not in links["Spell Totem"]


def _spec(gd, links, config=None):
    comet = gd.find_gem("Comet")
    return dict(
        className="Witch", ascendancyName="Infernalist", level=90, nodes=[], items=[], config=config or {},
        mainSocketGroup=1, skills=[dict(
            label="Main Skill", enabled=True, includeInFullDPS=True, mainActiveSkill=1,
            gems=[dict(id=comet.id, name="Comet", level=20, quality=0),
                  *(dict(id=gd.find_gem(n).id, name=n, level=1, quality=0) for n in links)])])


def test_path_of_building_shows_the_blast_apart(gd):
    """The blast is read, but neither the spell nor Full DPS gets any of it."""
    with closing(PoBWorker()) as worker:
        plain = worker.evaluate_spec(_spec(gd, [])).stats
        linked = worker.evaluate_spec(_spec(gd, [discharge.SUPPORT]))
        more = worker.evaluate_spec(_spec(gd, [discharge.SUPPORT, "Concentrated Area"])).stats
    assert linked.main_skill_name == "Comet" and plain.discharge_hit == 0
    assert (linked.stats.average_damage, linked.stats.full_dps) == pytest.approx((plain.average_damage, plain.full_dps))
    assert 0 < linked.stats.discharge_hit < more.discharge_hit
    assert not linked.stats.consumes_freeze
