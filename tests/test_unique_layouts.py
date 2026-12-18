from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from poe2_engine.config import BUDGET_TIERS
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import GearPlan
from poe2_engine.uniques import (
    UniqueCandidate, _dual_unique_trials, _rare_slot_credit, _replace_slot_item,
    _trim_unusable_charms, _unique_quote, unique_search_tier,
)


def test_explicit_total_can_raise_only_a_matching_per_item_cap():
    endgame = BUDGET_TIERS["endgame"]
    assert unique_search_tier(endgame, None) is endgame
    rich = unique_search_tier(endgame, 800)
    assert rich.max_unique_divines == rich.max_divines == 800
    strict = replace(endgame, max_unique_divines=25)
    assert unique_search_tier(strict, 800).max_unique_divines == 25
    assert unique_search_tier(strict, 0).max_unique_divines == 0
    assert endgame.max_divines == 150


def test_unique_price_by_base_and_no_resale_credit_from_expensive_uniques():
    economy = EconomySnapshot("test", 0, unique_prices_divine={"Token": .5, "Token|Special": 12})
    assert _unique_quote(economy, "Token", "Special") == 12
    assert _unique_quote(economy, "Token", "Other") == .5
    gear = GearPlan([], 440, "One Hand Sword", "life_armour", equipped_uniques=[{"divines": 390}])
    assert _rare_slot_credit(gear) == pytest.approx(6)


def _weapon_gear():
    items = [{"slot": f"Weapon {i}", "raw": f"Rarity: RARE\nExample\nMesser\nSockets: S\nRune: Rune {i}"}
             for i in (1, 2)]
    items.append({"slot": "Weapon 1 Swap", "raw": items[0]["raw"]})
    items.append({"slot": "Weapon 2 Swap", "raw": "Rarity: NORMAL\nMesser"})
    return GearPlan(items, 50, "One Hand Sword", "life_armour", dual_wield=True)


def _layouts(gear, budget=100, protected=()):
    tier = unique_search_tier(BUDGET_TIERS["endgame"], budget)
    cand = UniqueCandidate("Test", "Messer", "sword", "Weapon 1", 10, 1, "Test\nMesser\nImplicits: 0")
    return list(_dual_unique_trials(gear, [cand], set(protected), tier, 5., NS(name="Test Skill"), "", ""))


def test_repeated_unique_inherits_separate_hand_runes_and_prices_two_copies():
    gear = _weapon_gear()
    trials = _layouts(gear)
    assert len(trials) == 3
    pair, slots = trials[-1]
    assert slots == {"Weapon 1", "Weapon 2"}
    assert pair.estimated_divines == 60
    assert len(pair.equipped_uniques) == 2
    assert {u["slot"] for u in pair.equipped_uniques} == slots
    items = {i["slot"]: i["raw"] for i in pair.items}
    assert "Rune: Rune 1" in items["Weapon 1"]
    assert "Rune: Rune 2" in items["Weapon 2"]
    assert items["Weapon 1"] == items["Weapon 1 Swap"]
    assert items["Weapon 2 Swap"] == "Rarity: NORMAL\nMesser"
    assert not gear.equipped_uniques and gear.estimated_divines == 50
    assert len(_layouts(gear, 59)) == 2
    assert not _layouts(gear, 54)
    assert [slots for _, slots in _layouts(gear, protected=["Weapon 1"])] == [{"Weapon 2"}]
    assert not _layouts(replace(gear, dual_wield=False))


def test_locked_charm_prevents_reducing_belt_capacity():
    gear = _weapon_gear()
    gear.items = _replace_slot_item(gear.items, "Belt", "Rarity: UNIQUE\nToken\nHeavy Belt\nCharm Slots: 2")
    gear.items.append({"slot": "Charm 3", "raw": "example"})
    assert not _trim_unusable_charms(gear, {"Charm 3"}, False)
    assert not _trim_unusable_charms(gear, set(), True)
    assert gear.items[-1]["slot"] == "Charm 3"
    assert _trim_unusable_charms(gear, set(), False)
    assert all(i["slot"] != "Charm 3" for i in gear.items)


def test_native_search_reaches_matched_pair_even_after_a_losing_single(monkeypatch):
    """A simulated scoring surface with each single worse and the pair better."""
    from poe2_engine import uniques
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.pob_runtime import BuildStats
    gd = load_game_data(auto_extract=False)
    name = "Test sword"
    sword = dict(name=name, base="Messer", category="sword", raw=name + "\nMesser\nImplicits: 0")
    monkeypatch.setattr(gd, "uniques", [sword])
    monkeypatch.setattr(gd, "uniques_by_name", {name: sword})
    monkeypatch.setattr(uniques, "rank_candidate_uniques", lambda **kwargs: [])
    monkeypatch.setattr(uniques, "_needs_suffix_rebalance", lambda *args: False)
    monkeypatch.setattr("poe2_engine.optimizer.infer_earned_config", lambda *args, **kwargs: {})
    monkeypatch.setattr(uniques, "score_evaluation", lambda ev, *a, **kw: NS(overall=ev.score))
    seen = set()

    def evaluate(spec):
        hands = tuple(it["slot"] for it in spec["items"] if it["slot"] in ("Weapon 1", "Weapon 2")
                      and name in it["raw"])
        seen.add(hands)
        return NS(ok=True, stats=BuildStats.from_dict({}), score=[10, 8, 12][len(hands)])

    def screen(payload):
        assert [p["id"] for p in payload] == [name]
        return {"ok": True, "baseline": {"dps": 100, "ehp": 100},
                "scores": {name: {"dps": 80, "ehp": 100}}}

    gear = _weapon_gear()
    econ = EconomySnapshot("test", 0, unique_prices_divine={name: 200})
    trace = {}
    result, _, score = uniques.optimize_unique_synergies(
        NS(evaluate_spec=evaluate, score_items=screen), gd, econ, None, NS(name="Test"),
        gd.find_gem("Eviscerate"), [], [], gear, [], {}, BUDGET_TIERS["endgame"],
        NS(ok=True), NS(overall=10), lambda *a, **kw: {"items": a[6].items, "skills": []},
        max_divines_override=800, screen_trace=trace)
    assert trace["single"] == [] and trace["dual"] == [name]
    assert len(seen) == 4 and score.overall == 12
    assert result.estimated_divines == 438 and len(result.equipped_uniques) == 2
