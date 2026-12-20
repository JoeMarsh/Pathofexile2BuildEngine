from contextlib import closing
from dataclasses import asdict
from types import SimpleNamespace

from poe2_engine.pob_runtime import PoBWorker, PoBRuntimeError
from poe2_engine.uniques import _reprice_loaded_unique


def _trial():
    return dict(
        classId=2, ascendancyId=0, level=90, nodes=[], mainSocketGroup=1,
        config={"conditionEnemyShocked": True}, includeGroupWitness=True,
        items=[{"slot": "Ring 1", "raw": "Rarity: MAGIC\nGold Ring\nImplicits: 0\n+60 to maximum Life"}],
        skills=[{"gems": [{"name": "Comet", "level": 15}], "includeInFullDPS": True}],
    )


def test_loaded_gear_condition_repricing_matches_full_preview_and_restores_defaults():
    first = _trial()
    second = dict(first, config={"conditionEnemyIgnited": True})
    with closing(PoBWorker()) as w:
        before = w.evaluate_spec(first)
        assert before.ok
        fast = _reprice_loaded_unique(w, first, second)
        assert fast and fast.group_witnesses
        assert before.stats.effective_dps != fast.stats.effective_dps
        again = _reprice_loaded_unique(w, second, first)
        assert asdict(before) == asdict(again)
        assert asdict(fast) == asdict(w.evaluate_spec(second))


def test_loaded_gear_repricing_requires_same_build_and_known_conditions():
    def forbidden(*args, **kwargs):
        raise AssertionError("A full rebuild is required")

    w = SimpleNamespace(evaluate_skills_fast=forbidden)
    spec = _trial()
    for edit in (dict(items=[]), dict(nodes=[1]), dict(skills=[]), dict(includeExports=True),
                 dict(config={"enemyLevel": 80}), dict(includeGroupWitness=False),
                 dict(activeWeaponSet=2), dict(mainSocketGroup=2)):
        assert _reprice_loaded_unique(w, spec, dict(spec, **edit)) is None


def test_loaded_gear_repricing_falls_back_on_failure_or_disabled_slots():
    def failed(*args, **kwargs):
        raise PoBRuntimeError("failed")

    spec = _trial()
    disabled = SimpleNamespace(ok=True, stats=SimpleNamespace(disabled_item_slots=["Body Armour"]))
    for fn in (failed, lambda *a, **k: disabled, lambda *a, **k: SimpleNamespace(ok=False)):
        w = SimpleNamespace(evaluate_skills_fast=fn)
        assert _reprice_loaded_unique(w, spec, dict(spec, config={})) is None
