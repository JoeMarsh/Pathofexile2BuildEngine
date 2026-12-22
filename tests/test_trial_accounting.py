"""T1: finals reach their full budget, and every episode records what it asked for and what completed."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from poe2_engine import trainer
from poe2_engine.sim import simulate_build_suite
from poe2_engine.trainer import (
    FINALS_PROMOTION_TRIALS, PROMOTION_THRESHOLD, SCREEN_TRIALS, STANDARD_PROMOTION_TRIALS,
    PROMOTION_SEED, SCREEN_SEED, IncompleteTrialsError, is_finals_task, run_episode_trials,
)
from test_sim_v3 import _make_eval, _make_stats

SCREEN, STANDARD, FINALS = ((b["boss"], b["map"]) for b in
                            (SCREEN_TRIALS, STANDARD_PROMOTION_TRIALS, FINALS_PROMOTION_TRIALS))
SOURCE = Path(trainer.__file__).read_text(encoding="utf-8")


class FakeEncounter:
    """Returns a chosen screen score and honours (or shorts) the requested budget."""

    def __init__(self, score=80.0, short=None):
        self.score, self.short, self.calls = score, short or {}, []

    def simulate(self, *, seed, boss_runs, map_runs):
        self.calls.append((boss_runs, map_runs, seed))
        n = len(self.calls)
        boss = self.short.get((n, "boss"), boss_runs)
        maps = self.short.get((n, "map"), map_runs)
        return NS(combined_sim_score=self.score, pinnacle_boss=NS(runs=boss), t15_map=NS(runs=maps),
                  to_dict=lambda: {"screen": True})


def run(task, *, score=80.0, valid=True, stage1=False, short=None, ep=3):
    enc = FakeEncounter(score, short)
    rep, screen, acct = run_episode_trials(enc, task, ep_idx=ep, is_stage1_screen=stage1, valid=valid)
    return enc, rep, screen, acct


def dispatched(finals):
    """The flags exactly as the trainer's dispatcher writes them."""
    return {"is_finals_polish": finals, "is_stage1_screen": False}


# --- the flag ---------------------------------------------------------------------------------


def test_dispatcher_writes_the_flag_the_worker_reads():
    tree = ast.parse(SOURCE)
    make, = [f for f in ast.walk(tree) if isinstance(f, ast.FunctionDef) and f.name == "_make_task"]
    keys = {k.value for d in ast.walk(make) if isinstance(d, ast.Dict) for k in d.keys if isinstance(k, ast.Constant)}
    assert "is_finals_polish" in keys and "is_finals" not in keys
    assert is_finals_task({k: True for k in keys if k == "is_finals_polish"})


def test_only_one_function_reads_the_finals_budget_flag():
    reads = [n for n in ast.walk(ast.parse(SOURCE)) if isinstance(n, ast.Constant) and n.value == "is_finals"]
    assert len(reads) == 1, "is_finals may only be read inside is_finals_task"
    fn, = [f for f in ast.walk(ast.parse(SOURCE)) if isinstance(f, ast.FunctionDef) and f.name == "is_finals_task"]
    assert fn.lineno <= reads[0].lineno <= fn.end_lineno
    assert "(80, 80) if" not in SOURCE and "(24, 24)" not in SOURCE


def test_finals_flag_spellings_agree_or_raise():
    assert is_finals_task({"is_finals_polish": True}) and is_finals_task({"is_finals": True})
    assert is_finals_task({"is_finals_polish": True, "is_finals": True})
    assert not is_finals_task({}) and not is_finals_task({"is_finals_polish": False})
    with pytest.raises(ValueError):
        is_finals_task({"is_finals_polish": True, "is_finals": False})


# --- budgets ----------------------------------------------------------------------------------


def test_promoted_finalist_gets_the_full_finals_budget_through_the_dispatched_flag():
    enc, _, screen, acct = run(dispatched(True))
    assert [c[:2] for c in enc.calls] == [SCREEN, FINALS], "the review saw 24/24 here"
    assert acct["kind"] == "finals_promotion" and acct["finals"] is True
    assert acct["requested"] == acct["attempted"] == acct["completed"] == FINALS_PROMOTION_TRIALS
    assert acct["exit_reason"] == "completed" and acct["qualification"] is False and screen is None
    assert acct["screen"]["requested"] == acct["screen"]["completed"] == SCREEN_TRIALS


def test_standard_promotion_keeps_the_standard_budget():
    enc, _, _, acct = run(dispatched(False))
    assert [c[:2] for c in enc.calls] == [SCREEN, STANDARD]
    assert acct["kind"] == "standard_promotion" and acct["completed"] == STANDARD_PROMOTION_TRIALS
    assert acct["seed"] == PROMOTION_SEED and acct["screen"]["seed"] == SCREEN_SEED


@pytest.mark.parametrize("finals", [False, True])
@pytest.mark.parametrize("score,promoted", [(PROMOTION_THRESHOLD, True), (PROMOTION_THRESHOLD - 0.01, False),
                                            (0.0, False)])
def test_threshold_boundary(finals, score, promoted):
    enc, rep, _, acct = run(dispatched(finals), score=score)
    assert acct["screen"]["promoted"] is promoted and acct["screen"]["threshold"] == PROMOTION_THRESHOLD
    assert len(enc.calls) == (2 if promoted else 1)
    if not promoted:
        assert acct["kind"] == "screen" and acct["exit_reason"] == "screen_rejected_below_threshold"
        assert acct["completed"] == SCREEN_TRIALS, "a rejected screen is recorded as a screen, never as finals"


def test_every_attempt_meets_the_same_fights():
    """A second try at the same build may not win by drawing easier fights."""
    seeds = [[c[2] for c in run(dispatched(True), ep=ep)[0].calls] for ep in (0, 3, 900)]
    assert seeds[0] == seeds[1] == seeds[2] == [SCREEN_SEED, PROMOTION_SEED]
    from poe2_engine.certification import HELD_OUT_SEED_HC, HELD_OUT_SEED_SC
    assert not {SCREEN_SEED, PROMOTION_SEED} & {HELD_OUT_SEED_SC, HELD_OUT_SEED_HC}


def test_invalid_build_is_rejected_at_the_screen_whatever_its_score():
    enc, _, _, acct = run(dispatched(True), score=99.0, valid=False)
    assert len(enc.calls) == 1 and acct["exit_reason"] == "screen_rejected_invalid"
    assert acct["screen"]["promoted"] is False and acct["finals"] is True and acct["kind"] == "screen"


def test_stage1_screen_never_promotes():
    enc, _, _, acct = run(dispatched(False), stage1=True)
    assert len(enc.calls) == 1 and acct["exit_reason"] == "stage1_screen_only" and acct["kind"] == "screen"


def test_resumed_and_pooled_tasks_are_plain_dicts_and_behave_the_same():
    # Resumed runs rebuild tasks from saved rows. Pooled workers receive a pickled copy.
    import json
    import pickle

    task = dispatched(True)
    for copy in (json.loads(json.dumps(task)), pickle.loads(pickle.dumps(task))):
        enc, _, _, acct = run(copy)
        assert [c[:2] for c in enc.calls] == [SCREEN, FINALS] and acct["kind"] == "finals_promotion"
    # A task saved by an older run that only has the old spelling still gets the full budget.
    assert run({"is_finals": True})[3]["completed"] == FINALS_PROMOTION_TRIALS
    assert run({})[3]["completed"] == STANDARD_PROMOTION_TRIALS


def test_audit_keeps_its_map_count_and_returns_the_screen():
    enc, _, screen, acct = run(dict(dispatched(False), audit_map_runs=100), score=1.0, valid=False)
    assert [c[:2] for c in enc.calls] == [SCREEN, (STANDARD[0], 100)]
    assert acct["kind"] == "audit" and acct["completed"] == {"boss": STANDARD[0], "map": 100} and screen == {"screen": True}


@pytest.mark.parametrize("short", [{(1, "map"): 5}, {(1, "boss"): 0}, {(2, "boss"): 24}, {(2, "map"): 79}])
def test_incomplete_runs_raise_instead_of_scoring_a_smaller_budget(short):
    with pytest.raises(IncompleteTrialsError) as err:
        run(dispatched(True), short=short)
    assert "requested" in str(err.value) and "completed" in str(err.value)


# --- the real simulator -----------------------------------------------------------------------


class RealEncounter:
    def __init__(self):
        self.ev = _make_eval(_make_stats(), "Deadeye", "Lightning Arrow")
        self.calls = []

    def simulate(self, *, seed, boss_runs, map_runs):
        self.calls.append((boss_runs, map_runs))
        return simulate_build_suite(self.ev, boss_runs=boss_runs, map_runs=map_runs, seed=seed)


@pytest.mark.parametrize("finals,budget", [(False, STANDARD_PROMOTION_TRIALS), (True, FINALS_PROMOTION_TRIALS)])
def test_real_simulator_completes_exactly_the_requested_trials(finals, budget):
    enc = RealEncounter()
    rep, _, acct = run_episode_trials(enc, dispatched(finals), ep_idx=1, is_stage1_screen=False, valid=True)
    if acct["screen"]["promoted"]:
        assert enc.calls == [SCREEN, (budget["boss"], budget["map"])]
        assert rep.pinnacle_boss.runs == budget["boss"] and rep.t15_map.runs == budget["map"]
        assert acct["completed"] == budget
    else:
        assert enc.calls == [SCREEN] and acct["completed"] == SCREEN_TRIALS


def test_real_simulator_screen_and_audit_counts():
    enc = RealEncounter()
    rep, screen, acct = run_episode_trials(enc, {"audit_map_runs": 30}, ep_idx=2, is_stage1_screen=True, valid=True)
    assert enc.calls == [SCREEN, (STANDARD[0], 30)] and rep.t15_map.runs == 30 and screen is not None
    assert acct["completed"] == {"boss": STANDARD[0], "map": 30}
