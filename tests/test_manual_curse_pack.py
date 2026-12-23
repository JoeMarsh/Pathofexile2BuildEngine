"""Unpaid manual curse comparison for pack-only alternatives."""
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass
from types import SimpleNamespace as Record

import pytest

from poe2_engine import trainer, rotation_optimizer
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.verifier import verify_build_spec


def _group(*names, **kwargs):
    return dict(gems=[dict(name=n, level=1 if i else 20, quality=0) for i, n in enumerate(names)], **kwargs)


def _spec():
    return dict(classId=2, level=95, nodes=[], items=[], mainSocketGroup=1,
                skills=[_group("Comet"), _group("Elemental Weakness", "Heightened Curse", "Focused Curse",
                                                label="Curse (Elemental Weakness)", set1=False, set2=True)],
                config=dict(enemyIsBoss="Pinnacle", conditionEnemyCursed=True,
                            conditionCursedEnemyRecently=True, conditionEnemyFrozen=True))


def test_unpaid_spec_preserves_input():
    spec = _spec()
    original = deepcopy(spec)
    result = trainer._manual_curse_pack_spec(spec)
    assert original == spec
    assert result["skills"][1]["enabled"] is False
    assert result["config"] == {"enemyIsBoss": "Pinnacle"}
    assert trainer._manual_curse_pack_spec(result) is None


@pytest.mark.parametrize("group", [
    _group("Blasphemy", "Elemental Weakness"),
    _group("Hand of Chayula", "Elemental Weakness"),
    _group("Cast on Critical", "Elemental Weakness"),
    _group("Elemental Weakness", label="Curse (Elemental Weakness)", enabled=False),
    _group("Elemental Weakness", label="Curse (Elemental Weakness)", grantSlot="Weapon 1"),
    _group("Elemental Weakness", label="Curse (Elemental Weakness)", trigger=True),
    _group("Elemental Weakness", label="Curse (Elemental Weakness)", grantNode=1),
])
def test_unpaid_protects_other_sources(group):
    spec = _spec()
    spec["skills"][1] = group
    assert trainer._manual_curse_pack_spec(spec) is None


@pytest.mark.parametrize("valid,has_solo", [(False, False), (False, True), (True, True)])
def test_only_packs_use_verified_witness(monkeypatch, valid, has_solo):
    spec = _spec()
    before = deepcopy(spec)
    raw = Record(stats=Record(active_buffs=[]))
    paid = Record(stats=Record(active_buffs=[]))
    solo = Record(ok=True, stats=Record(active_buffs=[]))
    @dataclass
    class Stats:
        effective_dps: float = 900.

    @dataclass
    class Eval:
        stats: Stats

    boss, rare = Eval(Stats()), object()

    @dataclass
    class Tree:
        evaluation: object
        ws2_evaluation: object = None

    def fake_rotation(*args, **kwargs):
        assert args[10] == spec["config"]
        return None, solo if has_solo else None

    def fake_verify(*args, rotation_witness, **kwargs):
        assert not args[2]["skills"][1]["enabled"]
        if valid:
            rotation_witness.update(evaluation=paid, spec=args[2])
        return Record(valid=valid, freeze_duty_cycle=Record(duty_cycle_mult=0.7))

    def fake_price(*args):
        return Record(boss_for_sim=boss if args[4].evaluation is raw else object(),
                      rare_stats=rare if args[4].evaluation is raw else object(),
                      pack_clear_options=[solo, args[4].evaluation])

    monkeypatch.setattr(rotation_optimizer, "optimize_clear_rotation", fake_rotation)
    monkeypatch.setattr(trainer, "verify_build_spec", fake_verify)
    monkeypatch.setattr(trainer, "_price_routes", fake_price)
    monkeypatch.setattr(trainer, "_build_pack_clear_options", lambda *a, **k: [a[2]] if a[2] else [])
    result = trainer.price_encounter(None, Record(gems_by_name={}), None, None, None, None, [], [],
                                    None, Tree(raw), spec["config"], one_button=False,
                                    enable_weapon_sets=True, combo_pair=Record(partner_skill="Foo"),
                                    pruned_partner_name="", ver_rep=Record(valid=True, charge_payment={}), final_spec=spec,
                                    has_melee_setup=False, eff_combo_mult=1, playstyle="softcore",
                                    budget_name="endgame")
    assert result.boss_for_sim is boss and result.rare_stats is rare
    if has_solo:
        assert result.pack_clear_options == ([solo, paid] if valid else [solo])
    else:
        assert result.pack_clear_options == []
        assert result.map_eval_for_sim.stats.effective_dps == 0.
        assert result.boss_for_sim.stats.effective_dps == 900.
    assert before == spec


def test_unpaid_matches_uncursed_preview():
    spec = _spec()
    spec["items"] = [{"slot": "Weapon 1", "raw": "Rarity: RARE\nEngine Weapon\nRuination Maul\nImplicits: 0\n+500 to all Attributes"}]
    gd = load_game_data(auto_extract=False)
    witness = {}
    trial = trainer._manual_curse_pack_spec(spec)
    with closing(PoBWorker()) as worker:
        result = verify_build_spec(worker, gd, trial, gd.find_gem("Comet"),
                                   tier=trainer.BUDGET_TIERS["endgame"], rotation_witness=witness)
        assert result.valid, result.hard_violations
        assert not result.witnessed_config.get("conditionEnemyCursed")
        off = worker.evaluate_spec(dict(witness["spec"], skills=trial["skills"][:1]))
        on = worker.evaluate_spec(dict(witness["spec"], skills=spec["skills"]))
        assert off.ok and on.ok
        assert witness["evaluation"].stats.effective_dps == pytest.approx(off.stats.effective_dps)
        assert off.stats.effective_dps < on.stats.effective_dps


def test_imported_manual_group_can_precede_main():
    spec = _spec()
    spec["skills"].reverse()
    spec["skills"][0].pop("label")
    spec["mainSocketGroup"] = 2
    assert trainer._manual_curse_pack_spec(spec) is None
    imported = trainer._manual_curse_pack_spec(spec, imported=True)
    assert imported["skills"][0]["enabled"] is False
    assert "enabled" not in imported["skills"][1]
    assert trainer._manual_curse_pack_spec(dict(spec, mainSocketGroup=1), imported=True) is None
    spec["skills"].append(deepcopy(spec["skills"][0]))
    assert trainer._manual_curse_pack_spec(spec, imported=True) is None
    spec["skills"][2]["enabled"] = False
    spec["skills"][0]["source"] = "Item"
    assert trainer._manual_curse_pack_spec(spec, imported=True) is None
