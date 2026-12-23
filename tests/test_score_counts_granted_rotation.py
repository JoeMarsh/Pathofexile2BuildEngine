"""The calculator's part of the score sees the same paid rotation as the fights."""

from types import SimpleNamespace as NS

import pytest

from poe2_engine import archive_reprice as reprice
from poe2_engine import trainer


@pytest.mark.parametrize("granted", [None, NS(ok=True, stats=NS(effective_dps=300.))])
def test_a_repriced_build_is_scored_with_its_paid_rotation(monkeypatch, granted):
    raw = NS(ok=True, stats=NS(effective_dps=100.))
    monkeypatch.setattr(reprice, "TreeSolution", lambda *a: NS(evaluation=a[3], score=a[4]))
    monkeypatch.setattr(reprice, "scored_evaluation", lambda ev, report, mult: (ev, mult))
    monkeypatch.setattr(reprice, "score_evaluation", lambda ev, *a, **k: ev.stats.effective_dps)
    monkeypatch.setattr(trainer, "price_encounter", lambda *a, **k: NS(granted=granted))
    entry = NS(one_button=False, weapon_set2_nodes=[], estimated_divines=1., playstyle="softcore", main_nodes=[],
               ascendancy_nodes=[], attribute_choices={}, weapon_set1_nodes=[], budget_tier="endgame", pruned_partner="")
    build = NS(spec={"config": {}}, evaluation=raw, mult=1., gem=NS(tags=set()), report=None, tier=None, cls=None,
               asc=None, supports=[], spirits=[], gear=None, combo=None)
    ev, _ = reprice._priced_encounter(None, None, entry, build)
    assert build.score == (300. if granted else 100.)
    assert ev is raw, "the saved damage of the skill itself stays the calculator's"


def test_fights_with_another_payment_do_not_lend_theirs_to_the_score():
    def report(**change):
        return NS(**{**dict(detonation_cycle=None, charge_payment={}, rage_price={}), **change})

    assert trainer._granted_for_score(report(), "paid", "600 Decay every 15.00s") == "paid"
    assert trainer._granted_for_score(report(rage_price={"factor": .9}), "paid", "note") == "paid"
    assert trainer._granted_for_score(report(), "plain", "") is None
    for change in (dict(detonation_cycle="cycle"), dict(charge_payment={"uses": 1}), dict(rage_price={"payment": {"dps": 1}})):
        assert trainer._granted_for_score(report(**change), "paid", "note") is None
