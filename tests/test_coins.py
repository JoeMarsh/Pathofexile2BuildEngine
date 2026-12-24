"""Prospero's Coins of an Assassin: which lines the tuning may try, and that a coin stays a legal item."""
import re
from types import SimpleNamespace as NS

import pytest

from poe2_engine import coins, tune_search

HEAD = "Rarity: MAGIC\nProspero's Coin\nProspero's Coin\nImplicits: 0\n"
WORN = [
    {"slot": "Prospero's Coin 1", "raw": HEAD + "26% increased Critical Damage Bonus\n+1 to Level of all Skills with an Intelligence requirement"},
    {"slot": "Prospero's Coin 2", "raw": HEAD + "23% increased Global Armour, Evasion and Energy Shield\n28% of Evasion Rating also grants Elemental Damage reduction"},
]


def test_each_change_touches_one_side_of_one_coin():
    seen = list(coins.variants(WORN, .8))
    assert {slot for slot, *_ in seen} == set(coins.SLOTS)
    for slot, old, new, raw in seen:
        before = next(i["raw"] for i in WORN if i["slot"] == slot)
        assert raw == before.replace(old, new) and raw.startswith(HEAD) and old != new
        assert "{" not in raw


def test_no_line_is_worn_twice():
    for slot, old, new, _ in coins.variants(WORN, .8):
        side = 0 if old in ("26% increased Critical Damage Bonus", "23% increased Global Armour, Evasion and Energy Shield") else 1
        worn = {coins.family(i["raw"].split("\n")[4 + side]) for i in WORN}
        assert coins.family(new) not in worn


def test_a_suffix_of_two_lines_is_replaced_whole():
    first = next(raw for _, _, new, raw in coins.variants(WORN, .8) if "\n" in new)
    worn = [dict(WORN[0], raw=first), WORN[1]]
    for slot, old, new, raw in coins.variants(worn, .8):
        assert raw.count("Spell Critical Hit Chance") == (1 if slot == "Prospero's Coin 1" and "Spell" not in old else 0) or "\n" in new


def test_rolls_stay_inside_the_client_range():
    for side in (coins.PREFIXES, coins.SUFFIXES):
        for text, low, high in side:
            assert low <= high
            for share in (0, .5, .8, 1):
                line = coins._filled([(text, low, high)], share)[0]
                rolls = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", line)]
                assert "{}" not in text or any(low <= x <= high for x in rolls), line


def test_lines_with_a_condition_are_left_out():
    text = " ".join(t for side in (coins.PREFIXES, coins.SUFFIXES) for t, *_ in side).lower()
    assert not re.search(r"\b(for each|while|when|recently|shade|heavy stunned|metres|low life|on kill|nearby)\b", text)


def test_the_tuning_ranks_coins_and_other_builds_have_none():
    class Worker:
        def score_candidate_mods(self, lines):
            return {"scores": {x: [.4 if "Elemental Damage" in x and "increased" in x else .01, 0, 0, 0, 0, 0] for x in lines}}

    tier = NS(rare_tier="endgame")
    found = sorted(tune_search._coin_edits(Worker(), {"items": WORN}, tier), key=lambda e: -e[0])
    assert found and all(e[1] == "coin" for e in found) and "increased Elemental Damage" in found[0][2]
    assert [i["slot"] for i in found[0][3]["items"]] == [i["slot"] for i in WORN]
    assert list(tune_search._coin_edits(Worker(), {"items": [{"slot": "Ring 1", "raw": "x"}]}, tier)) == []
