from contextlib import closing
from dataclasses import replace

from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.sim import _recovery_flask
from poe2_engine.lifecycle_curve import build_combat_sim_bundle


def test_preview_local_flask_values_slots_and_removal():
    with closing(PoBWorker()) as w:
        def probe(roll=None):
            items = [] if roll is None else [
                {"slot": f"Flask {i}",
                 "raw": f"Rarity: MAGIC\nSaturated Ultimate {k} Flask\nUltimate {k} Flask\nQuality: 20\nImplicits: 0\n{roll}% increased Amount Recovered"}
                for i, k in enumerate(("Life", "Mana"), 1)]
            ev = w.evaluate_spec(dict(classId=2, ascendancyId=0, level=90, nodes=[], items=items,
                                      skills=[{"gems": [{"name": "Fireball", "level": 1}]}], mainSocketGroup=1))
            assert ev.ok, ev.error
            return ev.stats
        base = probe(0)
        rolled = probe(78)
        removed = probe()
        assert build_combat_sim_bundle(rolled)["flasks"] == rolled.recovery_flasks
        for kind, amount, expected in (("life", 1104, 1965.12), ("mana", 372, 662.16)):
            assert _recovery_flask(base, kind).amount == amount
            f = _recovery_flask(rolled, kind)
            assert (f.amount, f.duration, f.capacity, f.cost) == (expected, 3, 75, 10)
            assert divmod(f.capacity, f.cost) == (7, 5)
            assert f.fraction(1.5) == .5
            assert not _recovery_flask(removed, kind).capacity
        assert not _recovery_flask(replace(rolled, blood_magic=True), "mana").capacity
        assert not _recovery_flask(replace(rolled, no_life_flask_recovery=True), "life").capacity


def test_belt_and_passive_charge_stats_reach_the_simulator():
    """Charges per second come from the belt implicit. They refill flasks during a boss fight."""
    from poe2_engine import sim
    flasks = [{"slot": f"Flask {i}", "raw": f"Rarity: NORMAL\nUltimate {k} Flask\nImplicits: 0"}
              for i, k in enumerate(("Life", "Mana"), 1)]
    belt = ("Rarity: RARE\nTest Belt\nFine Belt\nImplicits: 2\nHas 1 Charm Slot\n"
            "Flasks gain 0.32 charges per Second\n20% increased Flask Charges gained\n10% reduced Flask Charges used")
    with closing(PoBWorker()) as w:
        def probe(items):
            ev = w.evaluate_spec(dict(classId=2, ascendancyId=0, level=90, nodes=[], items=items,
                                      skills=[{"gems": [{"name": "Fireball", "level": 1}]}], mainSocketGroup=1))
            assert ev.ok, ev.error
            return ev.stats
        plain, belted = probe(flasks), probe([*flasks, {"slot": "Belt", "raw": belt}])
    for kind in ("life", "mana"):
        a, b = _recovery_flask(plain, kind), _recovery_flask(belted, kind)
        assert (a.regen, a.gain, a.cost) == (0, 1, 10)
        assert (round(b.regen, 4), round(b.gain, 4), b.cost) == (.32, 1.2, 9)
    starved = replace(belted, life=1_000_000, life_unreserved=1_000_000, mana=300, mana_unreserved=300, mana_cost=120, speed=2, mana_regen=0, effective_dps=60_000)
    dry = replace(starved, recovery_flasks={**belted.recovery_flasks,
                                            "mana": {**belted.recovery_flasks["mana"], "regen": 0}})
    up = [sim.simulate_boss_encounter(s, "ladder_xesht", runs=6, seed=3).mana_uptime for s in (dry, starved)]
    assert up[1] > up[0]


def test_recovery_rates_change_what_a_flask_gives_over_time():
    """The sum of the item tooltip. Half the rate halves the part over time and leaves the instant part alone."""
    def flasks(line=""):
        return [{"slot": f"Flask {i}", "raw": f"Rarity: MAGIC\nUltimate {k} Flask\nUltimate {k} Flask\nQuality: 20\nImplicits: 0\n{line}"}
                for i, k in enumerate(("Life", "Mana"), 1)]
    with closing(PoBWorker()) as w:
        def probe(items, mods=""):
            ev = w.evaluate_spec(dict(classId=2, ascendancyId=0, level=90, nodes=[], items=items + [
                {"slot": "Amulet", "raw": "Rarity: RARE\nTest\nGold Amulet\nImplicits: 0\n" + mods}],
                                      skills=[{"gems": [{"name": "Fireball", "level": 1}]}], mainSocketGroup=1))
            assert ev.ok, ev.error
            return {k: _recovery_flask(ev.stats, k) for k in ("life", "mana")}
        plain = probe(flasks())
        slow = probe(flasks(), "50% less Mana Recovery Rate")
        assert (slow["mana"].amount, slow["life"].amount) == (plain["mana"].amount / 2, plain["life"].amount)
        part = "30% of Recovery applied Instantly"
        mixed = probe(flasks(part), "50% less Mana Recovery Rate")["mana"]
        assert round(mixed.amount, 6) == round(plain["mana"].amount * (0.3 + 0.7 / 2), 6)
        assert round(mixed.instant * mixed.amount, 6) == round(plain["mana"].amount * 0.3, 6)
        more = probe(flasks(), "20% increased Mana Recovery from Flasks\n50% increased Flask Mana Recovery rate")["mana"]
        assert round(more.amount / plain["mana"].amount, 6) == 1.2 and round(more.duration, 6) == round(plain["mana"].duration / 1.5, 6)


def test_an_empty_life_flask_slot_earns_nothing_in_the_hardcore_check():
    from poe2_engine import sim
    from poe2_engine.pob_runtime import BuildStats
    base = BuildStats.from_dict(dict(life=4000, mana=500, manaUnreserved=500, speed=2, effectiveDPS=300_000,
                                     physMaxHit=9_000, fireMaxHit=9_000, minEleMaxHit=9_000, chaosMaxHit=6_000))
    empty = sim.run_deterministic_hc_stress_test(replace(base, recovery_flasks={"equipped": True}))
    full = sim.run_deterministic_hc_stress_test(replace(base, recovery_flasks={
        "equipped": True, "life": dict(capacity=75, cost=10, duration=3, amount=1965., gain=1, instant=0)}))
    assert empty.margin_score <= full.margin_score and set(full.failed_checks) <= set(empty.failed_checks)


def test_a_full_resource_ends_a_flask_unless_an_effect_keeps_it():
    """The client marks the exceptions, such as Enduring Elixirs, as not removed when life is filled."""
    flask = {"slot": "Flask 1", "raw": "Rarity: NORMAL\nUltimate Life Flask\nImplicits: 0"}
    keeps = {"slot": "Ring 1", "raw": "Rarity: RARE\nTest Ring\nPrismatic Ring\nImplicits: 0\n"
                                      "Life Flask Effects are not removed when Unreserved Life is Filled"}
    with closing(PoBWorker()) as w:
        def lasts(items):
            ev = w.evaluate_spec(dict(classId=2, ascendancyId=0, level=90, nodes=[], items=items,
                                      skills=[{"gems": [{"name": "Fireball", "level": 1}]}], mainSocketGroup=1))
            assert ev.ok, ev.error
            return _recovery_flask(ev.stats, "life").lasts
        assert [lasts([flask]), lasts([flask, keeps])] == [False, True]


def test_kill_charges_follow_the_client_text():
    from poe2_engine.sim import FLASK_CHARGES
    # Half the Power for a normal kill, all of it for a magic one, twice for rares and uniques.
    power = {"normal": 1, "magic": 2, "rare": 5, "unique": 20}
    share = {"normal": 0.5, "magic": 1, "rare": 2, "unique": 2}
    assert FLASK_CHARGES == {k: power[k] * share[k] for k in power}


def test_charm_slots_come_from_the_belt_and_the_act_2_quest():
    """A 1.0 belt gives one or two slots. The quest gives another, and the calculator must agree."""
    from poe2_engine.config import CACHE_DIR
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.gear import _resolve_base_implicits, cap_charms_to_belt

    gd = load_game_data(CACHE_DIR, auto_extract=False)
    for tier in ("endgame", "mid", "starter", "campaign_early"):
        text = " ".join(_resolve_base_implicits(gd, "Heavy Belt", tier))
        assert "Has 1 Charm Slot" in text or "Has 2 Charm Slots" in text, (tier, text)
    ring = {"slot": "Ring 1", "raw": "Rarity: RARE\nT\nPrismatic Ring\nImplicits: 0\n"
                                     "+10 to Spirit for each of your empty Charm slots"}
    quest = "questAct 2Valley of the TitansMedallion"
    with closing(PoBWorker()) as w:
        def spirit(level, slots, **config):
            belt = {"slot": "Belt", "raw": f"Rarity: RARE\nT\nHeavy Belt\nImplicits: 1\nHas {slots} Charm Slots"}
            ev = w.evaluate_spec(dict(classId=2, ascendancyId=0, level=level, nodes=[], items=[belt, ring],
                                      skills=[{"gems": [{"name": "Fireball", "level": 1}]}], mainSocketGroup=1,
                                      config=config, includeExports=True))
            assert ev.ok, ev.error
            return ev
        base = spirit(90, 1, **{quest: "None"}).stats.spirit - 10
        full = spirit(90, 1)
        assert full.stats.spirit == base + 20 and spirit(90, 2).stats.spirit == base + 30
        assert w.evaluate_xml(full.pob_xml).stats.spirit == full.stats.spirit
    items = [{"slot": "Belt", "raw": "Rarity: RARE\nT\nHeavy Belt\nImplicits: 1\nHas 1 Charm Slot"},
             *({"slot": f"Charm {i}", "raw": "x"} for i in (1, 2, 3))]
    assert [len(cap_charms_to_belt(items, level)) - 1 for level in (20, 26, 90)] == [1, 2, 2]
