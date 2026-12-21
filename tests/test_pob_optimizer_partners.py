"""The XML optimizer and trainer must compare paid partners on the same basis."""
from types import SimpleNamespace

import pytest

from poe2_engine.pob_optimizer import (
    _PartnerRetry,
    _check_partner_payment,
    _partner_comparison,
    _prefer_partner,
)
from poe2_engine.trainer import _partner_sample_summary, _partner_seeds


def test_paid_alternatives_use_common_samples_and_trainer_objective():
    samples = [SimpleNamespace(combined_sim_score=s, t15_map=SimpleNamespace(maps_per_hour=10))
               for s in (60, 32, 54, 41, 79)]
    for _ in range(2):
        calls = []

        def simulate(**kwargs):
            calls.append(kwargs)
            return samples[len(calls) - 1]

        score = _partner_comparison(simulate, 44, paid=True, seed=70042)
        assert calls == [dict(seed=n, boss_runs=10, map_runs=14)
                         for n in _partner_seeds(70042, paid=True)]
        assert len(calls) == 5
        assert score == _partner_sample_summary(samples, 44, valid=True)[0]


def test_ordinary_comparison_retains_single_sample():
    def simulate(**kwargs):
        assert kwargs == dict(boss_runs=8, map_runs=7, seed=202601)
        return SimpleNamespace(combined_sim_score=60)

    assert _partner_comparison(simulate, 40, paid=False, seed=70042) == 51


def test_paid_margin_and_dps_tiebreak():
    incumbent = dict(joint=50, dps=100)
    assert not _prefer_partner(dict(joint=50.1, dps=102), incumbent, True)
    assert _prefer_partner(dict(joint=49.9, dps=103), incumbent, True)
    assert not _prefer_partner(dict(joint=49.8, dps=200), incumbent, True)
    assert _prefer_partner(dict(joint=50.2, dps=80), incumbent, True)
    assert _prefer_partner(dict(joint=50.1, dps=100), incumbent, False)


def test_unpaid_or_wrong_partner_cannot_win_or_trigger_generic_repairs():
    paid = dict(partner="Sunder", cycles=4, stalled_fraction=0)
    _check_partner_payment(paid, "Sunder", 100)
    for payment, dps, valid in (
        (None, 100, True),
        (dict(partner="Sunder"), 100, True),
        (dict(paid, partner="Stampede", cycles=0), 100, True),
        (paid, 100, False),
        (paid, 0, True),
        (paid, float("nan"), True),
        (paid, float("inf"), True),
    ):
        with pytest.raises(ValueError) as err:
            _check_partner_payment(payment, "Sunder", dps, valid=valid)
        assert not isinstance(err.value, _PartnerRetry)


@pytest.mark.parametrize("cycles,stall,mana,life", [(0, 0, 9, 0), (1, 0.1, 0, 9), (0, 1, 7, 7)])
def test_resource_failure_is_a_retry_only(cycles, stall, mana, life):
    payment = dict(partner="Sunder", cycles=cycles, stalled_fraction=stall,
                   waiting=mana + life, mana_waiting=mana, life_waiting=life)
    with pytest.raises(_PartnerRetry) as err:
        _check_partner_payment(payment, "Sunder", 100)
    assert (err.value.partner, err.value.mana, err.value.life) == ("Sunder", bool(mana), bool(life))
