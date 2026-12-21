from copy import deepcopy
from types import SimpleNamespace
import json

import pytest

from poe2_engine.discovery_log import RunLog
from poe2_engine.trainer import _paid_partner


def test_swap_inventory_persists_without_trace_mode(tmp_path):
    log = RunLog(tmp_path / "builds.json", "hybrid", 1)
    task = dict(ep_idx=4, seed=3, arm_key="sample", main_skill="main")
    trace = [dict(partner="other", scores=[5, 6], seeds=[42, 43], role="challenger")]
    log.begin(task)
    gd = SimpleNamespace(gems_by_name={}, support_gems_by_name={})
    log.finish(4, gd, dict(partner_swap=trace), None)
    row = json.loads(log.path.read_text())
    assert log.errors == 0
    assert row["observations"][0]["partner_swap"] == trace
    assert not row["verified"] and row["fitness"] is None


def test_paid_alternate_requires_matching_complete_witness():
    payment = dict(partner="partner", cycles=1, stalled_fraction=0)
    report = SimpleNamespace(valid=True, witnessed_effective_dps=5, rage_price={"payment": payment})
    assert _paid_partner(report, "partner")
    assert not _paid_partner(report, "other")
    for field, value in (("cycles", 0), ("stalled_fraction", 0.1)):
        report.rage_price["payment"] = dict(payment, **{field: value})
        assert not _paid_partner(report, "partner")
    report.rage_price.clear()
    assert not _paid_partner(report, "partner")
    report.rage_price["payment"] = payment
    report.witnessed_effective_dps = float("nan")
    assert not _paid_partner(report, "partner")
    report.witnessed_effective_dps = 5
    report.valid = False
    assert not _paid_partner(report, "partner")


@pytest.mark.parametrize("failure,expected", [
    ("blocked", True), ("stalled", True), ("zero_cycles", True), ("missing_schedule", False),
    ("different_partner", False), ("always_stalled", False),
])
def test_unpaid_proposal_only_has_value_after_earned_retry(monkeypatch, failure, expected):
    from contextlib import closing
    from test_pob_optimizer_geometry import _mana_starved_wall_spec, _resolve_cache_dir
    from poe2_engine import rotation_payments
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.partner_screen import screen_partner
    from poe2_engine.pob_runtime import PoBWorker
    from poe2_engine.synergy import get_synergy_graph

    gd = load_game_data(cache_dir=_resolve_cache_dir(), auto_extract=False)
    spec = _mana_starved_wall_spec()
    original = deepcopy(spec)
    main = gd.find_gem("Shield Wall")
    pool = get_synergy_graph(gd).candidate_combo_partners(main, weapon_type="One Hand Mace", limit=6)
    pair = next(p for p in pool if p.partner_skill == "Sunder")
    links = [gd.find_gem(s["name"]) for s in spec["skills"][0]["gems"][1:]]
    replay = rotation_payments.replay_rotation
    calls = []

    def provisional(*args, **kwargs):
        calls.append(True)
        if len(calls) > 1 and failure != "always_stalled":
            return replay(*args, **kwargs)
        if failure == "blocked":
            raise rotation_payments.UnaffordableAction("blocked")
        if failure == "missing_schedule":
            return None
        return dict(partner="other" if failure == "different_partner" else "Sunder",
                    cycles=0 if failure == "zero_cycles" else 1, waiting=40,
                    stalled_fraction=float(failure in ("stalled", "always_stalled")), dps=1e15)

    monkeypatch.setattr(rotation_payments, "replay_rotation", provisional)
    trace = {}
    with closing(PoBWorker()) as worker:
        result = screen_partner(worker, gd, spec, main, links, [gd.find_gem("Eternal Rage")], None,
                                [spec["skills"][-1]], pair, pool, 1, fixed_partner=True, trace=trace)
    rows = trace["partner_screen"]
    assert spec == original and bool(result) == expected
    assert "dps" not in rows[0] and "rejected" in rows[0]
    assert len(rows) == len(calls) <= 3
    if expected:
        assert result[0] == pair
        assert len(result[2]) == len(rows[0]["links"])
        assert any(row.get("sustain_retry") and row["links"] == result[2] and
                   0 < row["dps"] < 1e15 for row in rows)
    elif failure == "always_stalled":
        assert len(rows) > 1 and all("dps" not in row for row in rows)
    else:
        assert len(rows) == 1


def test_paid_swaps_have_bounded_repeatable_common_seeds():
    from poe2_engine.trainer import _partner_seeds
    seeds = _partner_seeds(55, paid=True)
    assert 55 == seeds[0]
    assert len(set(seeds)) == len(seeds) == 5
    assert _partner_seeds(55, paid=True) == seeds
    assert _partner_seeds(55, paid=False) == (55,)


def test_second_pressure_group_can_win_after_repricing(monkeypatch):
    """Keep the real Preview group builder and link probes. Control just the replay."""
    from contextlib import closing
    from test_pob_optimizer_geometry import _mana_starved_wall_spec, _resolve_cache_dir
    from poe2_engine import partner_screen
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.pob_runtime import PoBWorker
    from poe2_engine.synergy import get_synergy_graph

    gd = load_game_data(cache_dir=_resolve_cache_dir(), auto_extract=False)
    spec = _mana_starved_wall_spec()
    main = gd.find_gem("Shield Wall")
    pool = get_synergy_graph(gd).candidate_combo_partners(main, weapon_type="One Hand Mace", limit=8)
    by_name = {p.partner_skill: p for p in pool}
    pairs = [by_name[name] for name in ("Earthquake", "Stampede")]
    links = [gd.find_gem(s["name"]) for s in spec["skills"][0]["gems"][1:]]
    trace = {}

    def replay(worker, gd, trial, main, partner, rule, *, diagnostic):
        if diagnostic.get("sustain_retry"):
            return dict(dps={"Earthquake": 300, "Sunder": 400}[partner], waiting=0)
        return dict(dps={"Sunder": 100, "Earthquake": 120, "Stampede": 50}[partner], waiting=30)

    monkeypatch.setattr(partner_screen, "_measure", replay)
    with closing(PoBWorker()) as worker:
        result = partner_screen.screen_partner(
            worker, gd, spec, main, links, [gd.find_gem("Eternal Rage")], None,
            [spec["skills"][-1]], by_name["Sunder"], pairs, 1, trace=trace,
        )
    retries = [r for r in trace["partner_screen"] if r.get("sustain_retry")]
    assert 2 <= len(retries) <= 4
    assert [*dict.fromkeys(r["partner"] for r in retries)] == ["Earthquake", "Sunder"]
    assert result[0].partner_skill == "Sunder"
    assert result[2] == next(r["links"] for r in retries if r["partner"] == "Sunder")


def test_common_samples_change_a_lucky_first_seed_decision_only_when_valid():
    from poe2_engine.trainer import _partner_sample_summary

    def summary(scores, valid=True):
        samples = [SimpleNamespace(combined_sim_score=s, t15_map=SimpleNamespace(maps_per_hour=s/4))
                   for s in scores]
        return _partner_sample_summary(samples, 60, valid=valid)

    favorite = summary([40, 60, 60, 60, 60])
    lucky = summary([70, 30, 30, 30, 30])
    assert lucky[1][0] > favorite[1][0]
    assert favorite[0] > lucky[0]
    assert favorite[2] == 14
    assert summary([100]*5, valid=False)[0] <= 5
