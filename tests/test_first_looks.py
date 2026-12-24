"""Pairs many players use jump the queue. Order only, never a score."""
import csv
import json
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from poe2_engine import trainer
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.discovery_scheduler import PLAYED_LOOKS, DiscoveryScheduler, FirstLooks, played_pairs


def _archive(**scores):
    entry = lambda f: NS(fitness=f, verified=True, to_dict=lambda: {"fitness": f})
    return NS(discovery_state={}, archetypes={f"A::{k}": entry(f) for k, f in scores.items()}, arm_pulls={},
              experimental_search=False, selection=lambda e: e.fitness)


def test_played_pairs_come_first_until_they_have_a_sensible_build():
    # a is a failure that was rescored, b is fine, c is new and d is not in this lane.
    archive = _archive(a=-20, b=50)
    looks = FirstLooks(archive, ["A::a", "A::b", "A::c"], ["A::d", "A::a", "A::b", "A::c"])
    assert [looks.next(), looks.next(busy={"A::a"})] == ["A::a", "A::c"]
    looks.done("A::a", 25.0)
    assert looks.next(busy={"A::c"}) == "A::a", "nothing else is due while c is running"
    looks.done("A::a", 60.0)
    archive.archetypes["A::a"].fitness = 60.0
    looks.done("A::c")
    for _ in range(PLAYED_LOOKS - 1):
        looks.done("A::c", 5.0)  # a try of the ordinary search, which does not count
        assert looks.next() == "A::c"
        looks.done("A::c", 5.0)
    assert looks.next() is None, "four weak tries are an answer"


def test_every_played_pair_has_its_first_try_before_any_has_a_second():
    looks = FirstLooks(_archive(), ["A::a", "A::b"], ["A::a", "A::b"])
    order = []
    while key := looks.next():
        order.append(key)
        looks.done(key, 10.0)
    assert order == ["A::a", "A::b"] * PLAYED_LOOKS


def test_an_archive_from_before_v321_has_used_one_try():
    archive = _archive()
    archive.discovery_state["first_looks"] = {"started": {"A::a": 1}, "done": {"A::a": 12.0}}
    looks = FirstLooks(archive, ["A::a"], ["A::a"])
    assert looks.next() == "A::a"
    looks.done("A::a", 20.0)
    assert looks.state["done"] == {"A::a": [12.0, 20.0]}


def test_the_tuner_also_works_on_a_played_build_far_below_the_best():
    archive = _archive(top=70, played=16, other=52, weak=14)
    for e in archive.archetypes.values():
        e.priced_spec = {"nodes": []}
    keys = [f"A::{k}" for k in ("top", "played", "other", "weak")]
    tunable = lambda played: set(DiscoveryScheduler(archive, keys, [], "hybrid", 3, played=played)._tunable(keys))
    assert tunable(()) == {"A::top"} and tunable(["A::played", "A::weak"]) == {"A::top", "A::played"}


def test_a_lost_try_starts_once_more_and_a_restart_remembers(tmp_path):
    archive = _archive()
    assert FirstLooks(archive, ["A::a"], ["A::a"]).next() == "A::a"
    archive.discovery_state = json.loads(json.dumps(archive.discovery_state))
    again = FirstLooks(archive, ["A::a"], ["A::a"])
    assert again.next() == "A::a" and again.next() is None, "two lost tries of the same pair are enough"


def test_a_first_look_never_reaches_a_score_and_the_hybrid_books_its_time():
    archive = _archive(a=10)
    looks = FirstLooks(archive, ["A::a"], ["A::a"])
    scheduler = DiscoveryScheduler(archive, ["A::a"], [], "hybrid", 3)
    scheduler.adopt(7, looks.next())
    scheduler.finish(7, 90.)
    looks.done("A::a", 99.)
    assert scheduler.cost["evolution"] == 90 and scheduler.attempts["A::a"] == 1
    assert archive.archetypes["A::a"].fitness == 10


def _table(name, league):
    with open(Path(__file__).parents[1] / "docs/research" / name, encoding="utf-8") as file:
        return sorted((r for r in csv.DictReader(file) if r["league"] == league), key=lambda r: -int(r["characters"]))


def test_the_played_pairs_match_the_shared_tables():
    softcore = [f"{r['ascendancy']}::{r['trained_as']}" for r in _table("ninja-top50.csv", "SC") if r["trained_as"]]
    hardcore = [f"{r['ascendancy']}::{r['main_skill']}" for r in _table("ninja-top20.csv", "HC")]
    for playstyle, pairs in (("softcore", softcore), ("hardcore", hardcore)):
        assert played_pairs(playstyle)[:len(pairs)] == pairs
        assert {f"{a}::Shield Wall" for a in ("Knight", "Smith of Kitava", "Warbringer", "Titan")} <= set(played_pairs(playstyle))


def test_training_can_choose_every_played_pair():
    """A renamed skill would drop out of the queue without a word."""
    gd = load_game_data(auto_extract=False)
    ascendancies = {a.name for c in gd.classes.values() for a in c.ascendancies}
    for pair in {*played_pairs("softcore"), *played_pairs("hardcore")}:
        ascendancy, _, skill = pair.partition("::")
        assert ascendancy in ascendancies and skill in gd.gems_by_name, pair


class _Pool:
    def __init__(self, max_workers):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def terminate(self):
        pass

    def submit(self, fn, task):
        future = Future()
        future.set_result(fn(task))
        return future


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("policy", ["evolution", "hybrid"])
@pytest.mark.parametrize("budget", ["endgame", "ssf"])
def test_the_training_loop_starts_with_the_first_looks_under_both_policies(tmp_path, monkeypatch, workers, policy, budget):
    gd, tasks = load_game_data(auto_extract=False), []

    def episode(task):
        tasks.append(task)
        entry = trainer.ArchiveEntry(task["arm_key"], "cell", task["class_id"], "x", 1, task["ascendancy_name"],
                                     task["main_skill"], [], [], [1], [], {}, "endgame", *([55.] * 13), verified=True)
        return dict(ok=True, entry=entry.to_dict(), sim={}, trials={}, label="", blueprint_id="",
                    verification=dict(valid=True, hard_violations=[], requested_uniques=[]))
    monkeypatch.setattr(trainer, "_execute_episode_core", lambda worker, data, task: episode(task))
    monkeypatch.setattr(trainer, "_parallel_episode_entrypoint", episode)
    monkeypatch.setattr(trainer, "PoBWorker", lambda: NS(close=lambda: None))
    monkeypatch.setattr(trainer, "PoBWorkerPool", _Pool)
    monkeypatch.setattr(trainer, "_export_elites", lambda *a, **k: tmp_path / "export")
    eviscerate, shot = "Master at Arms::Eviscerate", "Deadeye::Ice Shot"
    summary = trainer.train_on_simulator(
        gd, load_economy_snapshot(allow_network=False), episodes=6, workers=workers, budget_name=budget, top_n=0, all_skills=True,
        search_policy=policy, archive_path=tmp_path / "a.json", experience_path=tmp_path / "e.jsonl", out_dir=tmp_path,
        played_pairs=[eviscerate, shot])
    looks = [(t["arm_key"], t["parent"], t["is_stage1_screen"]) for t in tasks if t.get("search_lane") == "first_look"]
    # SSF cannot buy the pair of uniques that supplies Frenzy Charges, so no try is spent on it there.
    played = [shot] if budget == "ssf" else [eviscerate, shot]
    assert looks == [(k, None, False) for k in played]
    assert [t["arm_key"] for t in tasks[:len(looks)]] == played
    assert summary.episodes_run == 6 and len(tasks) == 6
    saved = json.loads((tmp_path / "a.json").read_text(encoding="utf-8"))["discovery_state"]["first_looks"]
    assert saved["done"] == {k: [55.] for k in played}, "a sensible build needs no second try"
