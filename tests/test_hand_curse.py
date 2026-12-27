"""A damage curse that the player casts by hand is on a boss for only part of the fight."""
from contextlib import closing

import pytest

from poe2_engine import official_credit, sim
from poe2_engine.pob_runtime import BuildStats, PoBWorker

RULE = "manual_curse_boss_uptime"


def spec(*curse, main="Lightning Bolt", sets=(True, True), **config):
    skills = [{"gems": [{"name": main, "level": 20}]}]
    if curse:
        skills.append({"gems": [{"name": n, "level": 20} for n in curse], "set1": sets[0], "set2": sets[1]})
    return dict(classId=2, ascendancyId=0, level=90, nodes=[], items=[], mainSocketGroup=1, skills=skills,
                config={"enemyIsBoss": "Pinnacle", **config})


def test_a_curse_cast_by_hand_counts_for_its_share(monkeypatch):
    with closing(PoBWorker()) as w:
        def dps(*curse, share=None, **more):
            if share is not None:
                monkeypatch.setattr(official_credit, "cautious_rate", lambda rule: share)
            ev = w.evaluate_spec(spec(*curse, **more))
            assert ev.ok, ev.error
            return ev.stats
        paid, none = dps("Elemental Weakness"), dps()
        full = dps("Elemental Weakness", share=1.0)
        half = dps("Elemental Weakness", share=0.5)
        assert none.effective_dps < paid.effective_dps < half.effective_dps < full.effective_dps
        assert half.effective_dps == pytest.approx((none.effective_dps + full.effective_dps) / 2, rel=.02)
        assert half.curse_by_hand and not full.curse_by_hand and not none.curse_by_hand
        # The curse of the second weapon set is calculated apart.
        assert dps("Elemental Weakness", sets=(False, True), share=0.5).effective_dps < full.effective_dps
        # A pack is priced on its own and holds the whole curse there.
        pack = [dps("Elemental Weakness", share=s, enemyIsBoss="None") for s in (0.5, 1.0)]
        assert pack[0].effective_dps == pack[1].effective_dps and not pack[0].curse_by_hand


def test_packs_lose_the_curse_once():
    stats = BuildStats.from_dict({"curseByHand": True})
    # Rules v3.39: boss-discounted manual curses still keep 49% shred, so unstripped packs take 0.90 (not 1.0).
    assert (sim._hand_curse_on_packs(stats), sim._hand_curse_on_packs(BuildStats.from_dict({}))) == (0.90, 0.82)


def test_open_rules_pay_nothing():
    assert official_credit.allowed(RULE, "uptime")
    for rule, part in (("exposure_support_ailment", "own_ailment_uptime"), ("trinity_affinity_balance", "above_one_element"),
                       ("alchemists_boon_passive_charge_income", "income"), ("tailwind_between_hits", "fast_uses")):
        assert not official_credit.allowed(rule, part), rule
