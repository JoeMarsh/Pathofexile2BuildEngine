from types import SimpleNamespace
from unittest.mock import Mock

from poe2_engine.optimizer import _primer_evaluator


def test_primer_reuses_support_edits_only():
    worker = Mock()
    ev = SimpleNamespace(ok=True, group_witnesses=[1])
    worker.evaluate_spec.return_value = worker.evaluate_skills_fast.return_value = ev
    evaluate = _primer_evaluator(worker)
    group = {"gems": ["Sunder", "A"]}
    spec = dict(skills=[group], config={}, mainSocketGroup=1, nodes=[1])
    evaluate(spec)
    group["gems"][1] = "B"
    evaluate(spec)
    worker.evaluate_skills_fast.assert_called_once_with(
        [group], 1, {}, include_group_witness=True)
    spec["nodes"].append(2)
    evaluate(spec)
    spec["config"]["boss"] = True
    evaluate(spec)
    group["gems"][0] = "Stampede"
    evaluate(spec)
    group["grantSlot"] = "Weapon 1"
    evaluate(spec)
    evaluate(spec)
    del group["grantSlot"]
    evaluate(spec)
    spec["includeExports"] = True
    evaluate(spec)
    evaluate(spec)
    assert worker.evaluate_spec.call_count == 9
    assert worker.evaluate_skills_fast.call_count == 1


def test_primer_reloads_missing_witness_and_invalidates_failed_load():
    worker = Mock()
    good = SimpleNamespace(ok=True, group_witnesses=[1])
    bad = SimpleNamespace(ok=False)
    worker.evaluate_spec.side_effect = [good, bad, good]
    worker.evaluate_skills_fast.return_value = SimpleNamespace(ok=True, group_witnesses=[])
    evaluate = _primer_evaluator(worker)
    spec = dict(skills=[dict(gems=["Sunder"])], config={}, mainSocketGroup=1)
    assert evaluate(spec) is good
    assert evaluate(spec) is bad
    assert evaluate(spec) is good
    assert worker.evaluate_skills_fast.call_count == 1
