from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from poe2_engine import rage_pricing, rotation_payments


def test_replay_prices_both_actions_once_and_restores_worker(monkeypatch):
    restored = []
    worker = SimpleNamespace(evaluate_spec=restored.append)
    ev = SimpleNamespace(stats=SimpleNamespace(wall_limit=1), group_witnesses=[], ok=True)
    spec = {"skills": [{"gems": [{}]}]}
    nominal = SimpleNamespace(shatter_group_index=3, realized_paid_dps=120)
    monkeypatch.setattr(rage_pricing, "evaluate_paid_boss_cycle", lambda *a, **k: nominal)
    data = dict(dps=80., mean_rage=9., wall_funded=.8, impact_funded=.5, cycles=10., stalled_fraction=0)
    monkeypatch.setattr(rotation_payments, "replay_rotation", lambda *a, **k: data)
    price = rage_pricing.price_spec(worker, None, None, (), spec, ev, restore=True)
    assert price.factor == pytest.approx(2/3)
    assert price.summary()["bonus_by_group"] == {"1": .8, "3": .5}
    assert restored == [spec]
    data["stalled_fraction"] = 1.
    price = rage_pricing.price_spec(worker, None, None, (), spec, ev, restore=True)
    assert price.rejection and not price.dps
    assert restored == [spec, spec]


def test_only_independently_verified_utility_can_reuse_a_pruned_gem():
    import importlib.util
    from pathlib import Path
    source = Path(__file__).resolve().parents[1] / "scripts/audit_conquerors.py"
    spec = importlib.util.spec_from_file_location("audit_conquerors", source)
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)
    saved = dict(enabled=True, includeInFullDPS=False, gems=[dict(name="Mark"), dict(name="Link")])
    entry = SimpleNamespace(pruned_partner="Mark", mark_herald_groups=[saved])
    spec = {"skills": [saved]}
    xml = ET.fromstring('<Skill><Gem nameSpec="Mark"/><Gem nameSpec="Link"/></Skill>')
    assert not audit.restored_partner(entry, spec, [xml])
    assert audit.restored_partner(entry, {"skills": []}, [xml])
    assert audit.restored_partner(entry, spec, [xml, xml])
    xml.set("includeInFullDPS", "true")
    assert audit.restored_partner(entry, spec, [xml])
    xml.set("includeInFullDPS", "false")
    xml[1].set("nameSpec", "Other")
    assert audit.restored_partner(entry, spec, [xml])
