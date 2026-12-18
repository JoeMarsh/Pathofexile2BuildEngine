from types import SimpleNamespace as NS
import pytest
from poe2_engine.economy import EconomySnapshot
from poe2_engine.market_quotes import appraisal, identity, listing_book

RARE = "Rarity: RARE\nUnique name\nSword\nImplicits: 0\n+4 to Level of all Melee Skills"
JEWEL = "Rarity: UNIQUE\nJewel A\nDiamond\nImplicits: 0\n+2 to Level of all Test Skills"
MARKET = EconomySnapshot("League", 1, divine_in_exalts=250, unique_prices_divine={"Jewel A|Diamond": .01})


def listing(item, num=1, **changes):
    row = dict(league="League", listing_id=str(num), raw=item, amount=750, currency="exalted")
    return {**row, **changes}


def test_rare_names_are_cosmetic_but_rolls_and_corruption_must_match():
    assert identity(RARE) == identity(RARE.replace("Unique name","Any name"))
    assert identity(RARE) != identity(RARE.replace("+4","+5"))
    assert identity(JEWEL) != identity(JEWEL+"\nCorrupted")
    assert identity(JEWEL) == identity(JEWEL.replace("\n","\r\n"))


def test_same_league_exact_roll_dedup_price_and_finite_supply():
    econ, book = listing_book(MARKET, [listing(JEWEL), listing(RARE,2),
                                       listing(RARE,3,amount=4,currency="divine")], {"Diamond"})
    assert econ.jewel_offers == [dict(raw=JEWEL, divines=3)]
    assert not MARKET.jewel_offers
    rows = appraisal({"A": RARE, "B": RARE, "C": RARE, "D": JEWEL.replace("+2","+1")}, [], NS(), econ, book)
    assert rows["subtotal"] == 7.01 and rows["exact_items"] == 2
    assert rows["unquoted_rares"] == 1 and rows["base_only"] == 1


@pytest.mark.parametrize("bad", [dict(league="Another"), dict(amount=-1),dict(currency="unknown"),
                                 dict(raw=JEWEL.replace("+2","+(1-3)")),dict(amount=float("inf"))])
def test_bad_listing_cannot_enter_training(bad):
    with pytest.raises(ValueError):
        listing_book(MARKET, [listing(JEWEL, **bad)], {"Diamond"})
