from types import SimpleNamespace as NS
from dataclasses import replace

import pytest

from poe2_engine.economy import EconomySnapshot
from poe2_engine.jewel_search import challenge_jewels, verify_sockets, jewel_offers
from poe2_engine.rage import RageHit, RageRules, RageAction, simulate_rage
from poe2_engine.uniques import format_unique_for_pob


def test_rolls_must_exist_and_a_base_quote_is_not_a_perfect_skill_roll():
    raw = ("Prism of Belief\nDiamond\nLimited to: 1\nVariant: Test Spell\n"
           "{variant:1}+(1-3) to Level of all Test Spell Skills\nCorrupted")
    gd = NS(uniques=[dict(name="Prism of Belief",base="Diamond",raw=raw)])
    econ = EconomySnapshot("Fixture", 0, unique_prices_divine={"Prism of Belief":.01})
    assert not format_unique_for_pob(raw, main_gem_name="Missing", slot="Unique Jewel")
    [(item, cost, source)] = jewel_offers(gd, NS(name="Test Spell"), econ)
    assert cost >= 25 and "+1 to Level" in item and source.startswith("estimated")
    assert not list(jewel_offers(gd, NS(name="Missing"), econ))
    with pytest.raises(ValueError):
        format_unique_for_pob(raw, main_gem_name="Test Spell", slot="Unique Jewel", skill_level_roll=4)


def test_real_offer_preserves_raw_roll_and_price_across_worker_boundary():
    item = "Rarity: UNIQUE\nTest\nDiamond\n+2 to Level of all Test Spell Skills"
    econ = EconomySnapshot("Fixture", 0, jewel_offers=[dict(raw=item,divines=99.5)])
    replay = EconomySnapshot.from_dict(econ.to_dict())
    assert list(jewel_offers(NS(uniques=[]), NS(name="Test Spell"), replay)) == [(item,99.5,"inventory")]


def test_active_tree_jewel_identity_is_required():
    xml = ('<PathOfBuilding><Tree activeSpec="2"><Spec/><Spec><Sockets><Socket nodeId="3" itemId="1"/>'
           '</Sockets></Spec></Tree><Items><Item id="1">Rarity: UNIQUE\nTest\nRuby</Item></Items></PathOfBuilding>')
    item = "Rarity: UNIQUE\nTest\nRuby"
    assert verify_sockets(xml, {"3":item})
    assert not verify_sockets(xml, {"4":item})
    assert not verify_sockets(xml, {"3":item.replace("Ruby", "Diamond")})


def test_socket_decisions_compare_rolls_and_recheck_conditional_effects(monkeypatch):
    def result(dps):
        return NS(valid=True, charge_payment=True, witnessed_effective_dps=dps, total_ehp=100,
                  xml_roundtrip_checked=True, xml_roundtrip_ok=True, dropped_nodes=[], dropped_slots=[],
                  warnings=[], hard_violations=[], witnessed_config={})

    def verify(_worker, _gd, trial, *_args, **_kwargs):
        rolls = [r.splitlines()[-1] for r in trial["socketJewels"].values()]
        bonus = (80 if "5" in rolls else 50) if len(rolls) == 2 and "0" in rolls else 0
        return result(100 + sum(int(r) for r in rolls) + bonus)

    monkeypatch.setattr("poe2_engine.jewel_search.verify_build_spec", verify)
    monkeypatch.setattr("poe2_engine.jewel_search.verify_sockets", lambda *_: True)
    worker = NS(evaluate_spec=lambda _: NS(ok=True, pob_xml="xml"))
    gd = NS(uniques=[], nodes={n: {"isJewelSocket": True} for n in (1, 2)})
    spec = dict(nodes=[1, 2], config={})
    tier = NS(is_ssf=False, allow_uniques=True, max_unique_divines=10)
    offers = [dict(raw=f"Rarity: UNIQUE\n{name}\nRuby\n{roll}", divines=5)
              for name, roll in (("First", 5), ("First", 20), ("Other", 0), ("Third", 10))]
    for pool in (offers, offers[::-1]):
        econ = EconomySnapshot("Fixture", 0, jewel_offers=pool)
        log = []
        trial, report, price = challenge_jewels(worker, gd, spec, NS(), tier, econ, 10, result(100), log)
        assert any(row["status"] == "upgraded" for row in log)
        assert report.witnessed_effective_dps == 185 and price == 10
        assert trial["socketJewels"] == {"1": offers[0]["raw"], "2": offers[2]["raw"]}
    assert "socketJewels" not in spec


def test_fill_chance_only_applies_to_a_funded_hit_outside_the_hit_cooldown():
    normal = RageHit(.05, 1)
    full = replace(normal, fill_chance=1)
    def total(*hits):
        return simulate_rage(RageRules(), [RageAction(1, hits=hits)], seconds=.99).end
    assert total(normal) == 1
    assert total(full) == 30
    assert total(replace(full, chance=0)) == 0
    assert total(replace(full, gain=0)) == 0
    assert total(normal, replace(full,offset=.2)) == 1
    assert total(normal, replace(full,offset=.6)) == 30
    with pytest.raises(ValueError):
        replace(normal, fill_chance=1.1)
