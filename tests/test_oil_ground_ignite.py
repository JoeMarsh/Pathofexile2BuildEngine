"""An Oil Grenade earns nothing before its rule is verified. After that it pays its time and Mana first."""
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine import mechanic_primitives, official_credit
from poe2_engine.data_extractor import load_game_data
from poe2_engine.oil_rotation import PART, RULE, oil_boss_stats, oil_ground_plan
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness, PoBWorker
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle, overlapped_dps
from poe2_engine.rotation_payments import scored_evaluation

MERGED = "overlap_single_ignite"
RATE = 0.5  # share of a fight with the large Ignite in these tests, whatever the registry says
MAIN = GroupWitness(1, "Main Skill", "Incendiary Shot", weapon_set=1)
OIL = GroupWitness(2, "", "Oil Grenade", weapon_set=1, action_rate=1.0, speed=0.25, cooldown=4.0, mana_cost=50,
                   average_damage=5000, oil_ignite_damage=1000, oil_seconds=6.0)


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.fixture
def settle(monkeypatch):
    """Give rules a status and a rate, whatever the registry says today."""
    rules = {}
    status_of = official_credit.status_of
    monkeypatch.setattr(official_credit, "status_of", lambda r: rules.get(r) or status_of(r))

    def put(status, rule=RULE, rate=RATE):
        row = mechanic_primitives.load_verified_interactions().get(rule)
        row = replace(row, status=status, credit_blockers=(), parts=(), validation={"rate": {"value": rate}})
        rules[rule] = row, status
    return put


@pytest.fixture
def opened(settle):
    settle("verified")


def stats(**changes):
    return BuildStats.from_dict({
        "speed": 1.0, "effectiveDPS": 1000, "totalDPS": 400, "igniteDPS": 600, "totalDotDPS": 600, "ailmentDPS": 600,
        "firstAilmentDPS": 600, "ailmentSeconds": 5, "ignitePerDamage": 2, "igniteDuration": 5, "igniteChance": 100,
        "manaCost": 10, "mana": 5000, "manaUnreserved": 5000, "manaRegen": 500, **changes})


def merging():
    return replace(stats(projectileCount=14), skill_flags={"merging": True}, spread_std_dev=9.0)


def pay(gd, st, *groups, **kw):
    return evaluate_paid_boss_cycle(gd.find_gem("Incendiary Shot"), [], st, [MAIN, *groups], gd, **kw)


@pytest.mark.parametrize("status", ["unverified_hypothesis", "disproved"])
def test_no_credit_while_the_rule_is_closed(gd, settle, status):
    settle(status)
    for st in (stats(), merging()):
        with official_credit.trace() as rows:
            paid = pay(gd, st, OIL)
        assert paid == pay(gd, st, replace(OIL, oil_ignite_damage=0)) and not paid.oil_burn_dps
        assert [(r.component, r.allowed) for r in rows if r.rule_id == RULE] == [(PART, False)]


def test_the_burn_is_paid_and_the_throw_is_charged(gd, opened):
    st = stats()
    paid = pay(gd, st, OIL)
    # One throw of a second every five seconds. The burn of 1000 x 2 lasts as long and burns for half of the fight.
    assert (paid.oil_group_index, paid.oil_period) == (2, 5.0)
    assert paid.oil_burn_dps == pytest.approx(2000 * RATE)
    assert paid.realized_paid_dps == pytest.approx(1000 * 4 / 5 + 2000 * RATE)
    assert paid.duty_cycle_mult == pytest.approx(0.8), "the duty of the main skill knows no oil"
    bow = pay(gd, replace(st, skill_flags={"crossbow": True}), OIL)
    late = pay(gd, st, replace(OIL, cooldown=10))
    slow = pay(gd, st, replace(OIL, action_rate=0.5))
    assert bow.duty_cycle_mult == pytest.approx(1 - 1.72 / 5, abs=1e-4), "two ammo switches"
    assert late.oil_burn_dps == pytest.approx(1000 * RATE), "half the time without a grenade"
    assert slow.realized_paid_dps == pytest.approx(1000 * 3 / 5 + 2000 * RATE)


def test_a_grenade_that_costs_more_than_it_brings_stays_in_the_bag(gd, opened):
    weak = pay(gd, stats(), replace(OIL, oil_ignite_damage=100))  # 0.2 of a second lost for 100 damage a second
    assert not weak.oil_burn_dps and weak == pay(gd, stats(), replace(OIL, oil_ignite_damage=0))


def test_the_grenade_pays_its_mana(gd, opened):
    poor = stats(manaRegen=0, mana=900, manaUnreserved=900, manaCost=8)
    free, dear = (pay(gd, poor, replace(OIL, mana_cost=cost)) for cost in (0, 100))
    # 900 Mana for a minute are 15 a second. Four shots and one grenade in five seconds take 26.4.
    assert free.mana_throttle_mult == 1 and not dear.own_mana_only
    assert dear.mana_throttle_mult == pytest.approx(15 / 26.4, abs=1e-3)
    assert dear.oil_burn_dps == pytest.approx(free.oil_burn_dps * dear.mana_throttle_mult, rel=1e-3)


def test_no_credit_without_a_grenade_that_can_be_thrown(gd, opened):
    broken = {
        "no grenade": [],
        "wrong weapon, Preview prices no damage": [replace(OIL, oil_ignite_damage=0)],
        "cannot be used": [replace(OIL, speed=0, action_rate=0)],
        "a grenade of the clear set": [replace(OIL, label="Clear (Oil Grenade)")],
        "thrown by a minion": [replace(OIL, is_minion=True)],
    }
    with official_credit.trace() as rows:
        for case, groups in broken.items():
            assert pay(gd, stats(), *groups).oil_burn_dps == 0, case
        assert pay(gd, stats(), OIL, one_button=True).oil_burn_dps == 0
        assert pay(gd, stats(igniteDPS=0, ignitePerDamage=0), OIL).oil_burn_dps == 0
    assert RULE not in {r.rule_id for r in rows}


def test_only_the_fragments_that_size_the_ignite_bring_oil(gd, opened, settle):
    settle("verified", MERGED, 0.46)
    each = pay(gd, merging(), OIL)
    settle("unverified_hypothesis", MERGED)
    once = pay(gd, merging(), OIL)
    assert once.oil_burn_dps == pytest.approx(2000 * RATE)
    assert each.oil_burn_dps == pytest.approx(2000 * RATE * 0.46 * 14, rel=1e-3)
    assert each.shotgun_overlap > 0.46 * 14, "the Hit lands more fragments than the Ignite is paid for"


@pytest.mark.parametrize("merged", ["verified", "unverified_hypothesis"])
def test_boss_stats_deliver_what_the_rotation_pays(gd, opened, settle, merged):
    settle(merged, MERGED, 0.46)
    st = merging()
    paid = pay(gd, st, OIL)
    boss = oil_boss_stats(st, paid)
    assert paid.oil_burn_dps > 0
    assert overlapped_dps(boss, paid.shotgun_overlap) * paid.duty_cycle_mult == pytest.approx(
        paid.realized_paid_dps, rel=2e-3)
    assert st.effective_dps == 1000, "the stats for packs stay as they were"


def test_the_sheet_score_rates_the_same_damage(gd, opened, settle):
    settle("verified", MERGED, 0.46)
    st = merging()
    paid = pay(gd, st, OIL)
    report = SimpleNamespace(valid=True, witnessed_effective_dps=paid.realized_paid_dps, rage_price=None,
                             charge_payment=None, freeze_duty_cycle=paid)
    ev, share = scored_evaluation(EvaluationResult(True, 95, "", "", "", 0, 0, st), report, paid.duty_cycle_mult)
    assert overlapped_dps(ev.stats, paid.shotgun_overlap) * share == pytest.approx(paid.realized_paid_dps, rel=2e-3)


@pytest.fixture(scope="module")
def worker():
    with closing(PoBWorker()) as w:
        yield w


def test_preview_supplies_the_fire_damage_of_the_oil(gd, worker, opened):
    """The part that covers the ground converts everything to Fire. It counts at 150%, on a crossbow only."""
    def groups(raw, level=20):
        spec = dict(className="Mercenary", ascendName="", level=90, nodes=[], includeGroupWitness=True, mainSocketGroup=1,
                    items=[dict(slot="Weapon 1", raw=raw)], config={"enemyIsBoss": "Pinnacle"},
                    skills=[dict(gems=[dict(id=gd.gems_by_name[n].id, name=n, level=lv, quality=0)])
                            for n, lv in (("Incendiary Shot", 20), ("Oil Grenade", level))])
        ev = worker.evaluate_spec(spec)
        assert ev.ok
        return ev.stats, next(w for w in ev.group_witnesses if w.gem_name == "Oil Grenade")

    bow = "Rarity: Rare\nTest\nTense Crossbow\nCrafted: true\nImplicits: 0\nAdds 100 to 100 Physical Damage"
    st, oil = groups(bow)
    assert st.ignite_per_damage > 0 and st.ignite_duration > 0
    assert oil.oil_ignite_damage > 1.4 * oil.average_damage > 0 and oil.oil_seconds == pytest.approx(6, abs=0.1)
    assert oil.oil_ignite_damage > groups(bow, 10)[1].oil_ignite_damage > 0
    staff = "Rarity: Rare\nTest\nAshen Staff\nCrafted: true\nImplicits: 0"
    assert groups(staff)[1].oil_ignite_damage == 0
    assert oil_ground_plan(gd.find_gem("Incendiary Shot"), st, [MAIN, oil])


@pytest.mark.parametrize("main", ["Incendiary Shot", "Explosive Shot"])
def test_the_search_offers_the_grenade_only_with_an_open_rule(gd, settle, main):
    from poe2_engine.synergy import get_synergy_graph

    def partners():
        return [p.partner_skill for p in get_synergy_graph(gd).candidate_combo_partners(
            gd.find_gem(main), weapon_type="Crossbow", limit=6)]

    settle("unverified_hypothesis")
    closed = partners()
    assert closed and "Oil Grenade" not in closed and len(set(closed)) == len(closed)
    settle("verified")
    assert partners() == [closed[0], "Oil Grenade", *closed[1:]]


def test_the_search_offers_no_grenade_without_fire_or_a_crossbow(gd, opened):
    from poe2_engine.oil_rotation import oil_partner

    for name in ("Galvanic Rounds", "Oil Grenade", "Siege Ballista", "Fireball", "Rolling Magma", "Herald of Ash"):
        assert oil_partner(gd, gd.find_gem(name)) is None, name
