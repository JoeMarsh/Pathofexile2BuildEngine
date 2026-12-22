from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine import trainer
from poe2_engine.lifecycle_curve import _campaign_paid_dps
from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine.rotation_optimizer import mana_sustainability_factor, melee_setup_costs
from poe2_engine.tree_optimizer import repair_attribute_choices


def test_travel_choices_have_one_key_per_node_before_fast_evaluation():
    gd = SimpleNamespace(nodes={42: {"isAttribute": True}})
    gem = SimpleNamespace(req_str=100, req_dex=0, req_int=0)
    worker = SimpleNamespace(evaluate_tree_fast=lambda *args: SimpleNamespace(ok=False))
    choices, _ = repair_attribute_choices(
        worker, gd, SimpleNamespace(id=1), SimpleNamespace(id=2), gem, [42], [],
        current_choices={42: 3}, stat_axis="strength",
    )
    assert choices == {"42": 3}


# A burst pays once. Since patch 1.0 every crossbow bolt pays, however many the clip holds.
@pytest.mark.parametrize("hits,bolts,expected", [(9, 1, 60), (0, 1, 540), (0, 9, 540)])
def test_sustained_mana_agrees_with_map_drain(hits, bolts, expected):
    st = replace(BuildStats.from_dict({}), mana_cost=60, speed=9, average_burst_hits=hits, mana_regen=60,
                 bolt_count=bolts, reload_time=1. if bolts > 1 else 0.)
    uptime, spend = mana_sustainability_factor(st.mana_cost, st.speed, st)
    assert spend == pytest.approx(expected)
    assert spend == pytest.approx(st.effective_mana_drain_per_sec())
    assert (uptime == 1) == (expected == 60)


def test_setup_paid_once_per_burst_and_channel_is_not_free():
    st = replace(BuildStats.from_dict({}), mana_cost=60, speed=9, average_burst_hits=9, mana_per_second_cost=540)
    opener = GroupWitness(2, "Combo", "Setup", speed=1, mana_cost=20)
    mult, costed = melee_setup_costs(st, SimpleNamespace(tags=[]), opener, 1, fully_broken=False)
    assert mult == pytest.approx(0.5)
    assert costed.effective_mana_drain_per_sec() == pytest.approx(40)
    channel = replace(st, mana_cost=0, mana_per_second_cost=20, average_burst_hits=0)
    assert mana_sustainability_factor(0, 9, channel)[1] == pytest.approx(13.6)


def test_archive_hc_stress_precedes_score_in_both_directions(tmp_path):
    archive = trainer.MAPElitesArchive(tmp_path / "test.json")
    def candidate(passed, score, style="hardcore"):
        return SimpleNamespace(archetype_key="A::B", main_skill="B", behavior_cell="fast",
                               verified=True, playstyle=style, hc_stress_passed=passed, fitness=score)
    assert archive.record(candidate(False, 90)) == (True, True)
    assert archive.record(candidate(True, 40)) == (True, True)
    assert archive.record(candidate(False, 95)) == (False, False)
    assert archive.record(candidate(True, 42)) == (True, True)
    sc = trainer.MAPElitesArchive(tmp_path / "sc.json")
    assert sc.record(candidate(True, 40, "softcore")) == (True, True)
    assert sc.record(candidate(False, 90, "softcore")) == (True, True)


def test_hc_repair_respects_locks_and_verification(monkeypatch):
    from poe2_engine import sim

    def stress(stats, *args, **kwargs):
        return SimpleNamespace(passed=stats, failed_checks=[] if stats else ["standing_life_degen"])
    monkeypatch.setattr(sim, "run_deterministic_hc_stress_test", stress)
    monkeypatch.setattr(trainer, "sync_main_skill_stat_set", lambda *args, **kwargs: None)
    spec = {"skills": [{"label": n, "gems": [{"name": n}]} for n in ("Main", "Locked", "Bad", "Drain")]}
    seen = []
    def verify(worker, gd, probe, *args, **kwargs):
        missing, = {g["label"] for g in spec["skills"]} - {g["label"] for g in probe["skills"]}
        seen.append(missing)
        return SimpleNamespace(valid=missing != "Bad", witnessed_effective_dps=100, witnessed_config={"ok": True})
    monkeypatch.setattr(trainer, "verify_build_spec", verify)
    worker = SimpleNamespace(evaluate_spec=lambda probe: SimpleNamespace(ok=True, stats=probe["config"]["ok"]))
    args = (worker, None, spec, None, SimpleNamespace(name="endgame"), False, "",
            [SimpleNamespace(name=n) for n in ("Locked", "Bad", "Drain")], ["locked"])
    assert trainer._repair_hc_reservations(*args, True) is None
    assert seen == []
    assert trainer._repair_hc_reservations(*args, False)[0] == "drain"
    assert seen == ["Bad", "Drain"]
    assert len(spec["skills"]) == 4


def test_carry_comparison_excludes_illegal_and_unsustainable_options():
    from poe2_engine.data_extractor import GemInfo
    gem = GemInfo("id", "game", "Carry", "effect", "active", 1, 1, 0, 0, 0, 20, [], [], 1, False, False, 0)
    def score(dps, cost, required=0):
        st = replace(BuildStats.from_dict({}), speed=2, effective_dps=dps, mana_cost=cost,
                     mana_regen=10, req_dex=required, dex_val=0)
        ev = SimpleNamespace(ok=True, stats=st, group_witnesses=[])
        return _campaign_paid_dps(ev, gem, [], None, True)
    assert score(100, 5) > score(150, 100)
    assert score(500, 5, 5) == 0
