"""Ancestral Warrior Totems paid with the Spirit that Ancestral Bond reserves, rule `conditional_totem_placement_budget`."""
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import networkx as nx
import pytest

from poe2_engine import rotation_optimizer, totem_placement
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, GroupWitness, PoBWorker
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
from poe2_engine.trainer import BUDGET_TIERS, resolve_totem_limit
from poe2_engine.verifier import verify_build_spec

RATE = 0.7
PACE = 1 / 1.5  # a totem pauses for half of its attack time after every slam


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.fixture
def rule(monkeypatch):
    """Open or close the rule, whatever the registry says today."""
    def turn(on):
        monkeypatch.setattr(totem_placement, "allowed", lambda rule, part, **_: on and part == "reserved_spirit")
        monkeypatch.setattr(totem_placement, "cautious_rate", lambda _: RATE)
    turn(True)
    return turn


def stats(count=2, duration=8.0, placement=0.6, name=totem_placement.SKILL, **more):
    placed = dict(name=name, count=count, reserved=75 * count, duration=duration, placement=placement)
    return BuildStats.from_dict(dict(
        effectiveDPS=1000 * count, speed=0.5, manaCost=100, manaUnreserved=100000, activeTotemLimit=10,
        spiritUnreserved=0, totemReservation=placed) | more)


def price(st):
    return totem_placement.price(st, st.totem_reservation)


def test_damage_counts_for_the_time_the_totems_stand(rule):
    st = stats()
    paid = price(st)
    assert paid.effective_dps == pytest.approx(st.effective_dps * RATE * PACE)
    assert paid.speed == pytest.approx(st.speed * PACE)
    # ten totems at 0.6 s need 6 of 8 seconds, at 1.6 s only half of them can be kept up
    assert price(stats(10)).effective_dps == pytest.approx(10000 * RATE * PACE)
    assert price(stats(10, placement=1.6)).effective_dps == pytest.approx(5000 * PACE)
    assert price(stats(duration=0)).effective_dps == 0


def test_every_slam_costs_mana(rule):
    """Also the slams that miss, which the share of the damage leaves out."""
    assert price(stats(1)).mana_cost == pytest.approx(100)
    assert price(stats(10)).mana_cost == pytest.approx(1000)
    assert price(stats(10, placement=1.6)).mana_cost == pytest.approx(500), "only half of them stand"


def test_an_unproven_reservation_earns_nothing(rule, gd):
    """Only what the registry pays funds a totem, on both totems and in every caller."""
    gem, spell = gd.find_gem(totem_placement.SKILL), gd.find_gem("Spell Totem")
    other = stats(name=spell.name)
    assert price(other) is other
    assert rotation_optimizer.charge_totem_capacity(gem, stats()) == 2
    assert rotation_optimizer.charge_totem_capacity(spell, other) == 0  # has not been filmed
    assert evaluate_paid_boss_cycle(gem, [], price(stats()), [], gd).realized_paid_dps > 0
    rule(False)
    assert rotation_optimizer.charge_totem_capacity(gem, stats()) == 0
    assert evaluate_paid_boss_cycle(gem, [], stats(), [], gd).realized_paid_dps == 0
    assert rotation_optimizer.charge_totem_capacity(gd.find_gem("Shockwave Totem"), stats()) is None


def test_a_closed_rule_leaves_the_stats_alone(rule, gd):
    gem = gd.find_gem(totem_placement.SKILL)
    rule(False)
    st = stats()
    assert price(st) is st and not totem_placement.paid(gem)


def test_the_search_asks_for_as_many_as_the_spirit_pays(rule, gd):
    gem = gd.find_gem(totem_placement.SKILL)
    for spirit, expected in ((0, 2), (225, 5), (5000, 10)):
        assert resolve_totem_limit(gd, gem, stats(spiritUnreserved=spirit), [], []) == expected
    unpaid = replace(stats(), totem_reservation={})
    assert resolve_totem_limit(gd, gem, unpaid, [], []) == 1
    assert evaluate_paid_boss_cycle(gem, [], unpaid, [], gd).duty_cycle_mult == 0
    rule(False)
    assert resolve_totem_limit(gd, gem, stats(spiritUnreserved=5000), [], []) == 1


def test_own_attacks_lose_the_placement_time(rule, gd, monkeypatch):
    """What the player adds with an attack of their own is paid for the time that the placements leave."""
    bonus = SimpleNamespace(active=True, tier=1, bonus_dps=1000.0, rule_id="x")
    monkeypatch.setattr(rotation_optimizer, "evaluate_tier1_proxy_rotation", lambda *a, **k: bonus)
    gem, own = gd.find_gem(totem_placement.SKILL), [GroupWitness(1, "Main", totem_placement.SKILL, speed=0.5)]
    paid = price(stats())
    assert paid.placement_share == pytest.approx(2 * 0.6 / 8)
    added = [evaluate_paid_boss_cycle(gem, [], st, own, gd).proxy_bonus_dps
             for st in (replace(paid, placement_share=0.0), paid, replace(paid, placement_share=1.0))]
    assert added == [1000, pytest.approx(1000 * (1 - 0.15)), 0]


def test_the_search_takes_the_keystone_only_for_the_paid_totem(rule, gd):
    totem, sunder = gd.find_gem(totem_placement.SKILL), gd.find_gem("Sunder")
    assert totem_placement.paid(totem) and not totem_placement.paid(sunder) and not totem_placement.paid(None)
    assert any(n.get("isKeystone") and n["name"] == totem_placement.KEYSTONE for n in gd.nodes.values())


def test_preview_builds(rule, gd):
    """With the keystone and enough Spirit a build is accepted and paid, without either it is refused."""
    gem = gd.find_gem(totem_placement.SKILL)
    bond = next(k for k, n in gd.nodes.items() if n.get("name") == totem_placement.KEYSTONE)
    path = nx.shortest_path(gd.main_graph, gd.find_class(2).start_node_id, bond)

    def build(allocated, count, bonus):
        weapon = ("Rarity: RARE\nEngine Weapon\nRuination Maul\nQuality: 20\nImplicits: 0\n"
                  f"220% increased Physical Damage\n+500 to all Attributes\n+{bonus} to Spirit")
        gems = [dict(name=n, id=gd.find_gem(n).id, level=20, quality=0, count=count) for n in (gem.name, "Sunder")]
        return dict(classId=2, level=95, nodes=path if allocated else path[:-1], mainSocketGroup=1,
                    items=[dict(slot="Weapon 1", raw=weapon)],
                    skills=[dict(gems=gems, includeInFullDPS=True, mainActiveSkill=2)],
                    config=dict(enemyIsBoss="Pinnacle", enemyLevel=82), includeExports=True, includeGroupWitness=True)

    with closing(PoBWorker()) as worker:
        for allocated, count, bonus, valid in ((True, 1, 0, True), (True, 4, 200, True), (True, 4, 199, False),
                                               (False, 1, 200, False)):
            spec = build(allocated, count, bonus)
            report = verify_build_spec(worker, gd, spec, gem, tier=BUDGET_TIERS["endgame"], one_button=False,
                                       run_partner_ablation=False, inspect_roundtrip_xml=True)
            assert report.valid == valid, report.hard_violations
            assert ("missing_paid_totem_placement" in report.hard_violations) != valid
        rule(False)
        closed = verify_build_spec(worker, gd, build(True, 4, 200), gem, tier=BUDGET_TIERS["endgame"], one_button=False,
                                   run_partner_ablation=False, inspect_roundtrip_xml=True)
        assert "missing_paid_totem_placement" in closed.hard_violations and closed.witnessed_effective_dps == 0
        free = worker.evaluate_spec(build(True, 4, 200)).stats
        by_hand = build(True, 1, 200)
        by_hand["skills"] = [dict(gems=by_hand["skills"][0]["gems"][1:], includeInFullDPS=True, mainActiveSkill=1)]
        hand = worker.evaluate_spec(by_hand).stats
        rule(True)
        paid = worker.evaluate_spec(build(True, 4, 200)).stats
    assert free.totem_reservation == dict(name=gem.name, count=4, reserved=300, duration=8, placement=pytest.approx(0.6))
    assert free.speed == hand.speed  # Preview leaves the pause out. Once it counts it, PAUSE has to go.
    assert paid.effective_dps == pytest.approx(free.effective_dps * RATE * PACE)
    assert paid.mana_cost == pytest.approx(free.mana_cost * 4)
    assert paid.placement_share == pytest.approx(4 * 0.6 / 8)
