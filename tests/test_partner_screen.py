from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine.mechanic_primitives import load_verified_interactions
from poe2_engine.partner_screen import _eligible, _measure, payment_pressure, repair_priority, weakest_slot


def test_pressure_only_proposes_repairs_for_the_limiting_pool():
    assert payment_pressure({"waiting": 5}) == (5, False, False)
    assert payment_pressure({"waiting": 11}) == (11, True, False)
    assert payment_pressure({"waiting": 12, "mana_waiting": 0, "life_waiting": 12}) == (12, False, True)
    assert payment_pressure({"waiting": 8, "mana_waiting": 3, "life_waiting": 5}) == (8, True, True)
    assert repair_priority(100, 30, 0) > repair_priority(110, 6, 0)
    assert weakest_slot([(0, 70, False), (1, 70, True), (2, 60, True)], None) == 1
    assert weakest_slot([], None) is None


@pytest.mark.parametrize("status", ["unverified_hypothesis", "disproved"])
def test_nonverified_rule_cannot_propose_a_partner(status):
    reg = load_verified_interactions()
    main = SimpleNamespace(name="Shield Wall", tags=())
    other = SimpleNamespace(name="Sunder", tags=("slam",))
    rule = _eligible(main, other, reg)
    assert rule.id == "shield_wall_slam_shatter"
    changed = replace(rule, status=status)
    local = replace(reg, interactions=(changed,), by_id={rule.id: changed})
    assert _eligible(main, other, local) is None


def test_blocked_or_misattributed_rotation_has_no_repair_score(monkeypatch):
    from poe2_engine import rotation_payments

    rule = load_verified_interactions().get("shield_wall_slam_shatter")
    payment = dict(partner="Stampede", dps=1000, cycles=22, stalled_fraction=0)

    def replay(*args, **kwargs):
        assert kwargs["overlap_hits"] == 1
        return payment

    monkeypatch.setattr(rotation_payments, "replay_rotation", replay)
    assert _measure(None, None, {}, None, "Sunder", rule) is None
    payment.update(partner="Sunder", stalled_fraction=0.25)
    assert _measure(None, None, {}, None, "Sunder", rule) is None
    payment.update(stalled_fraction=0)
    assert _measure(None, None, {}, None, "Sunder", rule) is payment
