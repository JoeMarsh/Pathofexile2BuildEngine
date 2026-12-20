from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine import comet_sensitivity as model
from poe2_engine.pob_runtime import BuildStats
from poe2_engine.score_sensitivity import ResearchScores, competition_ranks, compare_ranks
from poe2_engine.scoring import joint_fitness


def test_selection_does_not_use_research_or_relax_validity():
    assert joint_fitness(40, 80) == 62
    assert joint_fitness(40, 80, valid=False) == 5
    assert ResearchScores(62, 80, 95).selection_score == 62
    with pytest.raises(ValueError):
        ResearchScores(62, 80, 65)
    with pytest.raises(ValueError):
        ResearchScores(62, float("nan"), 65)


def test_strict_reversals_exclude_ties_and_cutoff_keeps_ties():
    old = dict(a=2, b=2, c=0)
    assert competition_ranks(old) == dict(a=1, b=1, c=3)
    delta = compare_ranks(old, dict(a=1, b=2, c=3), 1)
    assert delta["reversals"] == 2 and delta["winner_changed"]
    assert set(delta["top_changes"]) == set(old)
    with pytest.raises(ValueError):
        compare_ranks(old, {"a": 1})


def test_envelope_prices_supplied_effects_and_ablates_without_mutating(monkeypatch):
    from poe2_engine.pob_runtime import EvaluationResult
    ev = EvaluationResult(True, 95, "Monk", "Acolyte", "Comet", 100, 8, replace(
        BuildStats.from_dict({}), effective_dps=100, speed=1))
    calls = []
    def score(row, *args, **kwargs):
        calls.append(row.stats.effective_dps)
        return {"score": row.stats.effective_dps}
    monkeypatch.setattr(model, "score_counterfactual", score)
    trials = {model.BREACH: [], "estimated": [
        dict(mode="boss", time=5, casts=5, purple=.2), dict(mode="pack", time=5, casts=1, purple=1)]}
    result = model.evaluate_scenarios(ev, None, {"purple1":110,"purple10":200},
                                      dict(actions={}, params={}), trials, seeds=[1])
    assert result["selection"] == ev.stats.effective_dps == 100
    assert result["estimated"]["score"] == 102 and result["potential"]["score"] == 200
    assert result["without"][model.BREACH]["potential"]["score"] == 100
    assert sorted(calls) == [100,102,200]


def test_no_siphon_without_ignite_or_mana_without_ailment():
    stats = replace(BuildStats.from_dict({}), effective_dps=500, speed=1, crit_chance=100,
                    mana_remnants={"mana":321,"period":2000,"ailments":[]})
    ev = SimpleNamespace(stats=stats, group_witnesses=[
        SimpleNamespace(gem_name="Siphon Elements", siphon_fire=7)])
    for high in (False,True):
        row, notes = model.scenario(ev, {"fire":1000}, dict(actions={},params={}),
                                    [dict(casts=1,time=1,infused=1,manaGain=321)],
                                    {model.SIPHON,model.MANA}, high)
        assert row is ev and notes["siphon"] == notes["mana_per_second"] == 0

def test_favourable_envelope_can_skip_costly_setup(monkeypatch):
    from poe2_engine.pob_runtime import EvaluationResult, GroupWitness
    ev = EvaluationResult(True, 95, "Monk", "Acolyte", "Comet", 100, 8,
        replace(BuildStats.from_dict({}), effective_dps=100, speed=1, mana=500, average_damage=50),
        group_witnesses=[GroupWitness(index=2,label="Combo",gem_name="Living Bomb",duration=15,
                                     action_rate=1,mana_cost=100)])
    monkeypatch.setattr(model,"score_counterfactual",lambda row,*a,**kw: {"score":row.stats.effective_dps})
    trials = {model.BREACH: [], model.BOMB: [], "estimated": [
        dict(mode="boss",time=5,casts=5,purple=0,planted=2,infused=1)]}
    mechanics = dict(actions={"bomb":{"threshold":100}},
                     params={"Comet":{"delay":550},"Living Bomb":{"threshold":200}})
    result = model.evaluate_scenarios(ev, None, {"purple1":110,"purple10":200,"fire":110},
                                      mechanics, trials, seeds=[1])
    assert result["estimated"]["score"] < result["selection"]
    assert result["potential"]["score"] == 200
    assert result["without"][model.BREACH]["potential"]["score"] == 100
    assert ev.stats.mana_cost == 0
