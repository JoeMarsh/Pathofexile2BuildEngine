"""I2, I3 and I5: run identity and isolation, persisted qualification and trainer stream recording.

The episode itself is replaced by a fixed result so these run without PoB. Real-path coverage of the
same hooks is in scripts/phase_a1_acceptance.py.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import threading
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

import pytest

from poe2_engine import candidate_stream as cs
from poe2_engine import finalist_qualification as fq
from poe2_engine import qualification, run_context, trainer
from poe2_engine.certification import CertificationCache, PROGRESSIVE_BUDGETS
from poe2_engine.config import CACHE_DIR, PROJECT_ROOT
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.mechanic_primitives import DEFAULT_INTERACTIONS_PATH
from poe2_engine.run_context import RunContext, RunError, RunLockedError, SharedPathError, StaleRunError
from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive
from test_certification import TANK, WEAK, ev

MAPS, BOSSES = PROGRESSIVE_BUDGETS["sc_finalist"]

DB = Path(os.environ.get("POE2_GAME_INDEX_DB") or PROJECT_ROOT / "build" / "game-index" / "game.sqlite")
pytestmark = pytest.mark.skipif(not DB.is_file(), reason="extracted game index not present")


@pytest.fixture(scope="module")
def gd():
    return load_game_data(CACHE_DIR, auto_extract=False)


@pytest.fixture(scope="module")
def econ():
    return load_economy_snapshot(allow_network=False)


def new_run(root: Path, **kw) -> RunContext:
    kw.setdefault("historical_reason", "unit test on stored inputs")
    kw.setdefault("game_index_db", DB)
    return RunContext.create(root, **kw)


# --- I2 run folder rules -----------------------------------------------------------------------------


def test_run_folder_must_be_fresh_private_and_not_a_live_location(tmp_path, monkeypatch):
    used = tmp_path / "used"
    used.mkdir()
    (used / "map_elites_endgame.json").write_text("{}", encoding="utf-8")
    with pytest.raises(SharedPathError, match="not empty"):
        new_run(used)
    with pytest.raises(SharedPathError, match="protected location"):
        new_run(CACHE_DIR / "experiments" / "nope")
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    monkeypatch.setenv(run_context.PROTECTED_ENV, str(campaign))
    with pytest.raises(SharedPathError, match="protected location"):
        new_run(campaign / "lanes" / "a")
    link = tmp_path / "innocent-name"
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(campaign)], capture_output=True) if os.name == "nt" else None
    if made is not None and made.returncode == 0:
        with pytest.raises(SharedPathError, match="protected location"):
            new_run(link / "run")  # a junction into a protected folder is followed before the check
    with pytest.raises(RunError, match="states why"):
        RunContext.create(tmp_path / "noreason", game_index_db=DB)
    ctx = new_run(tmp_path / "ok")
    paths = ctx.resolved_paths()
    assert set(paths) == {"cache", "experience", "stream", "output", "site", "qualification", "feedback"}
    assert all(run_context.inside(p, ctx.root) for p in paths.values())
    with pytest.raises(SharedPathError, match="outside the run folder"):
        ctx.require_path("archive", tmp_path / "elsewhere.json")


def test_resume_refuses_changed_inputs_and_labels_a_historical_replay(tmp_path):
    registry = tmp_path / "registry.json"
    registry.write_bytes(DEFAULT_INTERACTIONS_PATH.read_bytes())
    ctx = new_run(tmp_path / "run", registry_path=registry)
    same = RunContext.resume(ctx.root)
    assert same.manifest_id == ctx.manifest_id and same.changes == [] and same.run_id == ctx.run_id
    raw = json.loads(registry.read_text(encoding="utf-8"))
    raw["interactions"][0]["summary"] += " (edited)"
    registry.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(StaleRunError, match="registry"):
        RunContext.resume(ctx.root)
    replay = RunContext.resume(ctx.root, purpose="historical_replay")
    assert replay.historical and replay.label == "historical replay of pinned inputs"
    assert [c["component"] for c in replay.changes] == ["registry"] and not replay.current_production()
    assert replay.identity()["historical"] is True
    registry.write_bytes(DEFAULT_INTERACTIONS_PATH.read_bytes())
    (ctx.root / "cache" / "gems.json").write_text("{}", encoding="utf-8")
    with pytest.raises(StaleRunError, match="catalogues"):
        RunContext.resume(ctx.root)


def test_manifest_cannot_be_swapped_and_a_folder_without_a_record_is_not_a_run(tmp_path):
    ctx = new_run(tmp_path / "run")
    other = new_run(tmp_path / "other", workload={"note": "different"})
    assert other.manifest_id != ctx.manifest_id
    (ctx.root / "manifest.json").write_bytes((other.root / "manifest.json").read_bytes())
    with pytest.raises(StaleRunError, match="not the one this run pinned"):
        RunContext.resume(ctx.root)
    with pytest.raises(RunError, match="no readable run record"):
        RunContext.resume(tmp_path / "missing")


def test_one_folder_cannot_be_used_by_two_runs_at_once(tmp_path):
    ctx = new_run(tmp_path / "run")
    again = RunContext.resume(ctx.root)
    with ctx:
        with pytest.raises(RunLockedError):
            again.lock()
    again.lock().unlock()
    (ctx.root / "run.lock").write_text(json.dumps({"pid": 2 ** 22 + 12345, "run_id": "gone"}), encoding="utf-8")
    ctx.lock()  # the recorded holder no longer exists
    ctx.unlock()
    assert not (ctx.root / "run.lock").exists()


def test_worker_rejects_a_task_pinned_to_other_inputs(tmp_path, monkeypatch):
    ctx = new_run(tmp_path / "run")
    run_context.require_worker_inputs(ctx.fingerprint)
    wrong = dict(ctx.fingerprint, registry="0" * 64)
    with pytest.raises(StaleRunError, match="registry"):
        trainer._execute_episode_core(None, None, {"inputs": wrong, "discovery_base_source": False})
    monkeypatch.setattr(run_context, "_PROCESS_FINGERPRINT", dict(ctx.fingerprint, package="another checkout"))
    with pytest.raises(StaleRunError, match="package"):
        run_context.require_worker_inputs(ctx.fingerprint)


# --- a fixed episode so the real coordinator loops can run without PoB ---------------------------------

ARM = "Deadeye::Lightning Arrow"


def _entry(gd, *, fitness=50.0, verified=True, violations=(), nodes=(1, 2, 3), uniques=()):
    cls = gd.find_class("Ranger")
    asc = gd.find_ascendancy(cls, "Deadeye")
    return ArchiveEntry(
        archetype_key=ARM, behavior_cell="b|m|t", class_id=cls.id, class_name=cls.name, ascendancy_id=asc.id,
        ascendancy_name=asc.name, main_skill="Lightning Arrow", supports=["Martial Tempo"], spirit_gems=[],
        main_nodes=list(nodes), ascendancy_nodes=[], attribute_choices={}, budget_tier="endgame", estimated_divines=3.0,
        pob_score=60.0, sim_combined=45.0, sim_bosser=40.0, sim_mapper=50.0, sim_tank=45.0, effective_dps=250000.0,
        total_ehp=30000.0, pinnacle_ttk=20.0, pinnacle_kill_rate=1.0, maps_per_hour=14.0, map_survival_rate=1.0,
        fitness=fitness, verified=verified, verification_violations=list(violations),
        equipped_uniques=[{"name": u} for u in uniques], playstyle="softcore", character_level=95, updated_at=0.0)


def fixed_episode(gd, plan):
    """plan maps the episode index to ("ok" | "invalid" | "error" | "none", fitness)."""
    def run(worker, game_data, task):
        if task.get("inputs"):
            run_context.require_worker_inputs(task["inputs"])
        kind, fitness = plan[task["ep_idx"] % len(plan)]
        if kind == "error":
            raise RuntimeError("calculator crashed")
        if kind == "none":
            return {"ok": False, "arm_key": task["arm_key"], "error": "worker failed"}
        e = _entry(gd, fitness=fitness, verified=kind != "invalid", nodes=(1, 2, 3 + task["ep_idx"]),
                   violations=("spirit_deficit",) if kind == "invalid" else (), uniques=("Widowhail",) if kind == "invalid" else ())
        e.trial_account = {"kind": "standard_promotion", "exit_reason": "completed", "seed": 50_000 + task["ep_idx"] * 17,
                           "requested": {"boss": 24, "map": 24}, "completed": {"boss": 24, "map": 24},
                           "screen": {"seed": 1000 + task["ep_idx"], "promoted": True, "score": 45.0,
                                      "completed": {"boss": 10, "map": 6}}}
        e.inputs = task.get("run_identity")
        sim = {"pinnacle_boss": {"kills_per_hour": 100.0 + task["ep_idx"], "first_attempt_rate": 0.9},
               "t15_map": {"maps_per_hour": 14.0, "deathless_rate": None if kind == "invalid" else 0.99}}
        return {"ok": True, "entry": e.to_dict(), "sim": sim, "trials": e.trial_account, "label": "fixed",
                "blueprint_id": "bp-1" if kind == "invalid" else "",
                "verification": {"valid": kind != "invalid", "hard_violations": list(e.verification_violations),
                                 "requested_uniques": ["Widowhail"]}}
    return run


class InlinePool:
    """Stands in for the process pool: same submit and futures interface, runs in the caller."""

    def __init__(self, max_workers):
        self.max_workers = max_workers

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def terminate(self):
        pass

    def submit(self, fn, task):
        fut: Future = Future()
        try:
            fut.set_result(fn(task))
        except Exception as exc:  # the real pool also delivers the exception through the future
            fut.set_exception(exc)
        return fut


@pytest.fixture
def stub(monkeypatch, gd):
    def install(plan):
        core = fixed_episode(gd, plan)
        monkeypatch.setattr(trainer, "_execute_episode_core", core)
        monkeypatch.setattr(trainer, "_parallel_episode_entrypoint", lambda task: core(None, gd, task))
        monkeypatch.setattr(trainer, "PoBWorker", lambda: SimpleNamespace(close=lambda: None))
        monkeypatch.setattr(trainer, "PoBWorkerPool", InlinePool)
        monkeypatch.setattr(trainer, "_export_elites", lambda *a, **k: Path(a[7]) / "export")
    return install


def train(gd, econ, *, episodes=4, workers=1, seed=7, **kw):
    return trainer.train_on_simulator(
        gd, econ, episodes=episodes, budget_name="endgame", top_n=0, tree_iterations=2, workers=workers,
        ascendancy_filter="Deadeye", skill_filter="Lightning Arrow", tournament=False, use_discovered_combos=False,
        rng_seed=seed, **kw)


OK4 = [("ok", 50.0), ("invalid", 70.0), ("ok", 55.0), ("ok", 52.0)]


def _archive_content(path: Path) -> dict:
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw.pop("inputs", None)
    for table in ("cells", "archetypes"):
        for e in raw[table].values():
            e.pop("inputs", None)
    return raw


# --- I2 through the real training entry point --------------------------------------------------------------


def test_pinned_training_writes_only_inside_its_run_and_stamps_what_it_makes(tmp_path, gd, econ, stub):
    stub(OK4)
    ctx = new_run(tmp_path / "run")
    live_before = {p.name: p.stat().st_mtime_ns for p in CACHE_DIR.iterdir() if p.is_file()}
    summary = train(gd, econ, run=ctx)
    assert summary.episodes_run == 4
    archive_file = ctx.cache_dir / "map_elites_endgame.json"
    archive = MAPElitesArchive(path=archive_file)
    assert archive.inputs == ctx.identity() and archive.total_episodes == 4
    assert all(e.inputs == ctx.identity() and e.trial_account["completed"] == {"boss": 24, "map": 24}
               for e in archive.archetypes.values())
    assert (ctx.cache_dir / "sim_experience.jsonl").is_file()
    assert (ctx.cache_dir / "mechanism_verifier_feedback_v2.json").is_file(), "verifier feedback stays in the run"
    assert (ctx.stream_dir / "map_elites_endgame.jsonl").is_file()
    assert {p.name: p.stat().st_mtime_ns for p in CACHE_DIR.iterdir() if p.is_file()} == live_before
    assert not (ctx.root / "run.lock").exists(), "the lock is released when training returns"
    for name, outside in (("archive_path", tmp_path / "a.json"), ("experience_path", tmp_path / "e.jsonl"),
                          ("out_dir", tmp_path / "out"), ("stream_path", tmp_path / "s.jsonl"), ("cache_dir", tmp_path / "c")):
        with pytest.raises(SharedPathError, match="outside the run folder"):
            train(gd, econ, run=RunContext.resume(ctx.root), **{name: outside})


def test_results_from_other_inputs_cannot_enter_a_run_and_a_pinned_archive_needs_its_run(tmp_path, gd, econ, stub):
    stub(OK4)
    a = new_run(tmp_path / "a")
    train(gd, econ, run=a)
    archive_a = a.cache_dir / "map_elites_endgame.json"
    with pytest.raises(RunError, match="belongs to a pinned run"):
        train(gd, econ, archive_path=archive_a, experience_path=tmp_path / "x.jsonl", out_dir=tmp_path / "o")
    b = new_run(tmp_path / "b", workload={"cohort": "b"})
    (b.cache_dir / "map_elites_endgame.json").write_bytes(archive_a.read_bytes())
    with pytest.raises(StaleRunError, match="not this run's manifest"):
        train(gd, econ, run=b)
    unpinned = tmp_path / "unpinned.json"
    train(gd, econ, archive_path=unpinned, experience_path=tmp_path / "u.jsonl", out_dir=tmp_path / "uo")
    c = new_run(tmp_path / "c", workload={"cohort": "c"})
    (c.cache_dir / "map_elites_endgame.json").write_bytes(unpinned.read_bytes())
    with pytest.raises(StaleRunError, match="no manifest"):
        train(gd, econ, run=c)
    before = archive_a.read_bytes()
    resumed = train(gd, econ, run=RunContext.resume(a.root))
    assert resumed.total_archive_episodes == 8 and archive_a.read_bytes() != before


def test_two_simultaneous_runs_do_not_exchange_state(tmp_path, gd, econ, stub):
    stub(OK4)
    runs = [new_run(tmp_path / n, workload={"cohort": n}) for n in ("one", "two")]
    errors: list[BaseException] = []

    def go(ctx, seed):
        try:
            train(gd, econ, run=ctx, seed=seed, episodes=6)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=go, args=(ctx, 11 + i)) for i, ctx in enumerate(runs)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    for ctx, other in (runs, runs[::-1]):
        files = [p for p in ctx.root.rglob("*") if p.is_file()]
        text = b"".join(p.read_bytes() for p in files if p.suffix in (".json", ".jsonl") and p.parent.name != "cache"
                        or p.name.startswith(("map_elites", "sim_experience")))
        assert ctx.manifest_id.encode() in text and other.manifest_id.encode() not in text
        assert other.run_id.encode() not in text
        rows = cs.read(ctx.stream_dir / "map_elites_endgame.jsonl")
        assert len(rows) == 6 and {r["manifest_id"] for r in rows} == {ctx.manifest_id}
    busy = RunContext.resume(runs[0].root).lock()
    with pytest.raises(RunLockedError):
        train(gd, econ, run=RunContext.resume(runs[0].root))
    busy.unlock()


# --- I5 trainer recording -------------------------------------------------------------------------------------


def test_stream_records_every_proposal_including_rejects_and_failures(tmp_path, gd, econ, stub):
    plan = [("ok", 50.0), ("invalid", 70.0), ("none", 0.0), ("ok", 55.0)]
    stub(plan)
    ctx = new_run(tmp_path / "run")
    train(gd, econ, run=ctx, workers=2, episodes=4)
    rows = cs.read(ctx.stream_dir / "map_elites_endgame.jsonl")
    assert [r["seq"] for r in rows] == [0, 1, 2, 3] and sorted(r["episode"] for r in rows) == [0, 1, 2, 3]
    by_ep = {r["episode"]: r for r in rows}
    ok, invalid, failed = by_ep[0], by_ep[1], by_ep[2]
    assert ok["qualified"] and ok["rejection"] == "" and ok["scalar"] == 50.0
    assert ok["objectives"] == {"maps_per_hour": 14.0, "boss_kills_per_hour": 100.0, "deathless_map_rate": 0.99,
                                "first_attempt_kill_rate": 0.9}
    assert ok["resources"]["boss_trials"] == 34 and ok["resources"]["map_trials"] == 30, "screen plus promotion"
    assert ok["seeds"]["screen"] == 1000 and ok["seeds"]["trials"] == 50_000 and ok["seeds"]["run"] == 7
    assert ok["screening"]["kind"] == "standard_promotion" and ok["independent_qualification"] == {"state": "not_run"}
    assert ok["proposal"]["operator"] == "bandit" and ok["proposal"]["arm"] == ARM
    assert not invalid["qualified"] and invalid["rejection"] == "violations:spirit_deficit" and invalid["scalar"] == 70.0
    assert invalid["objectives"]["deathless_map_rate"] is None, "a missing measurement stays missing"
    assert not failed["qualified"] and failed["rejection"] == "failed:worker failed" and failed["objectives"] == {}
    later = by_ep[3]
    assert later["proposal"]["parent"] == ok["candidate_id"], "the parent is the elite the proposal started from"
    assert len({r["candidate_id"] for r in rows}) == 4
    assert {r["manifest_id"] for r in rows} == {ctx.manifest_id}


def test_a_killed_run_continues_after_the_last_streamed_episode(tmp_path, gd, econ, stub):
    """The archive is saved every few episodes and the stream every one, so a killed run leaves the stream ahead."""
    stub([("ok", 50.0), ("ok", 55.0)])
    ctx = new_run(tmp_path / "run")
    train(gd, econ, run=ctx, episodes=4)
    path = next(ctx.root.rglob("map_elites_endgame.json"))
    saved = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**saved, "total_episodes": 2}), encoding="utf-8")
    train(gd, econ, run=RunContext.resume(ctx.root), episodes=2, seed=8)
    rows = cs.read(ctx.stream_dir / "map_elites_endgame.jsonl")
    assert [r["episode"] for r in rows] == list(range(6))


def test_serial_crash_is_recorded_before_it_propagates(tmp_path, gd, econ, stub):
    stub([("ok", 50.0), ("error", 0.0)])
    ctx = new_run(tmp_path / "run")
    with pytest.raises(RuntimeError, match="calculator crashed"):
        train(gd, econ, run=ctx, episodes=3)
    rows = cs.read(ctx.stream_dir / "map_elites_endgame.jsonl")
    assert [r["rejection"] for r in rows] == ["", "failed:RuntimeError: calculator crashed"]
    assert not (ctx.root / "run.lock").exists()


def test_recording_leaves_selection_unchanged_and_replays_identically(tmp_path, gd, econ, stub):
    stub(OK4)
    plain = tmp_path / "plain.json"
    train(gd, econ, archive_path=plain, experience_path=tmp_path / "p.jsonl", out_dir=tmp_path / "po", episodes=8)
    recorded = tmp_path / "recorded.json"
    train(gd, econ, archive_path=recorded, experience_path=tmp_path / "r.jsonl", out_dir=tmp_path / "ro", episodes=8,
          stream_path=tmp_path / "r.stream.jsonl")
    ctx = new_run(tmp_path / "run")
    train(gd, econ, run=ctx, episodes=8)
    pinned = ctx.cache_dir / "map_elites_endgame.json"
    assert _archive_content(plain) == _archive_content(recorded) == _archive_content(pinned)
    again = new_run(tmp_path / "again")
    train(gd, econ, run=again, episodes=8)
    one = cs.read(ctx.stream_dir / "map_elites_endgame.jsonl")
    two = cs.read(again.stream_dir / "map_elites_endgame.jsonl")
    strip = lambda rows: [dict(r, manifest_id="") for r in rows]
    assert cs.content_digest(strip(one)) == cs.content_digest(strip(two))
    assert cs.compare(one) == cs.compare(cs.read(ctx.stream_dir / "map_elites_endgame.jsonl"))
    assert cs.replay(one, cs.select_scalar)["selected"] == cs.replay(two, cs.select_scalar)["selected"]


def test_resumed_and_pooled_runs_leave_no_gap_or_duplicate(tmp_path, gd, econ, stub):
    stub(OK4)
    ctx = new_run(tmp_path / "run")
    train(gd, econ, run=ctx, episodes=3)
    train(gd, econ, run=RunContext.resume(ctx.root), episodes=4, workers=3)
    train(gd, econ, run=RunContext.resume(ctx.root), episodes=2)
    path = ctx.stream_dir / "map_elites_endgame.jsonl"
    rows = cs.read(path)
    assert [r["seq"] for r in rows] == list(range(9)) and sorted(r["episode"] for r in rows) == list(range(9))
    digest = cs.Recorder(path, manifest_id=ctx.manifest_id).digest()
    assert digest == cs.Recorder(path, manifest_id=ctx.manifest_id).digest()
    rec = cs.Recorder(path, manifest_id=ctx.manifest_id)
    with pytest.raises(cs.StreamError, match="already in the stream"):
        rec.append({"x": 1}, group="g", proposal={}, seeds={}, resources={}, objectives=None, qualified=False,
                   rejection="dup", episode=4)
    with pytest.raises(cs.StreamError, match="other inputs"):
        cs.Recorder(path, manifest_id="someone-else")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write('{"schema": 1, "seq": 9, "cand')
    with pytest.raises(cs.StreamError, match="interrupted write"):
        cs.Recorder(path, manifest_id=ctx.manifest_id)


# --- I3 qualification record ----------------------------------------------------------------------------------


def encounter(stats, gem, map_stats=None):
    return SimpleNamespace(boss_for_sim=ev(stats), map_eval_for_sim=ev(map_stats or stats), main_gem=gem,
                           active_clear_gem=gem, eff_combo_mult=1.0, budget_name="endgame", rare_stats=None,
                           main_geometry=None, clear_geometry=None, partner_geometry=None, pack_clear_options=None)


@pytest.fixture(scope="module")
def gem(gd):
    return gd.gems_by_name["Lightning Arrow"]


INPUTS = {"run_id": "r", "manifest_id": "m-1", "mode": "production", "historical": False, "label": "current"}


@pytest.fixture(scope="module")
def passed(gem, tmp_path_factory):
    cache = CertificationCache(path=tmp_path_factory.mktemp("q") / "c.json")
    return fq.assess(encounter(TANK, gem), ev(TANK), role="softcore", inputs=INPUTS, cache=cache)


def test_full_pass_at_the_qualifying_stage_confers_qualification(passed):
    r = passed["report"]
    assert passed["qualifying"] and passed["stage"] == "sc_finalist" and passed["stage_minima"] == {"map": MAPS, "boss": BOSSES}
    assert (r["map_runs_requested"], r["map_runs_completed"], r["boss_runs_requested"], r["boss_runs_completed"]) == (MAPS, MAPS, BOSSES, BOSSES)
    assert r["failed_gates"] == [] and r["exposure"] and passed["seeds"]["held_out"] == 710_391
    assert fq.problems(passed, role="softcore", manifest_id="m-1") == []
    assert fq.problems(passed, role="softcore", manifest_id="m-1", reopened_fingerprint=fq.build_fingerprint(ev(TANK))) == []


def test_everything_short_of_that_confers_nothing(passed, gem):
    assert fq.problems(None, role="softcore") == ["qualification_not_recorded"]
    assert fq.problems({"certified": True}, role="softcore") == ["qualification_record_unreadable"]
    contender = fq.assess(encounter(TANK, gem), ev(TANK), role="softcore", stage="contender", inputs=INPUTS)
    assert contender["report"]["certified"] and not contender["qualifying"]
    assert "stage_contender_is_not_qualifying" in fq.problems(contender, role="softcore", manifest_id="m-1")
    assert "assessed_for_softcore_not_hardcore" in fq.problems(passed, role="hardcore", manifest_id="m-1")
    assert fq.problems(passed, role="softcore", manifest_id="m-2") == ["assessed_under_other_inputs"]
    assert fq.problems(dict(passed, inputs=None), role="softcore") == ["assessed_without_a_manifest"]
    assert fq.problems(dict(passed, inputs=dict(INPUTS, historical=True)), role="softcore", manifest_id="m-1") == [
        "assessed_in_a_historical_or_analysis_run"]
    small = fq.assess(encounter(TANK, gem), ev(TANK), role="softcore", inputs=INPUTS, map_runs_override=40, boss_runs_override=20)
    assert not small["qualifying"] and any("below_stage_minimum" in p for p in fq.problems(small, role="softcore"))
    weak = fq.assess(encounter(WEAK, gem), ev(WEAK), role="softcore", inputs=INPUTS)
    assert not weak["qualifying"] and any(p.startswith("gate:sc_") for p in fq.problems(weak, role="softcore"))
    weak_maps = fq.assess(encounter(TANK, gem, WEAK), ev(TANK), role="softcore", inputs=INPUTS)
    assert not weak_maps["qualifying"], "a strong boss evaluation does not cover a weak map evaluation"
    forged = copy.deepcopy(passed)
    forged["report"]["map_runs_completed"] = 100
    assert any(p.startswith("report_defect") for p in fq.problems(forged, role="softcore"))
    promoted = copy.deepcopy(contender)
    promoted["stage"] = "sc_finalist"
    assert "stage_disagrees_with_report" in fq.problems(promoted, role="softcore")
    relabelled = copy.deepcopy(weak)
    relabelled["qualifying"] = True
    assert fq.problems(relabelled, role="softcore", manifest_id="m-1")
    other_build = fq.build_fingerprint(ev(dict(TANK, effective_dps=421000.)))
    changed = fq.problems(passed, role="softcore", manifest_id="m-1", reopened_fingerprint=other_build)
    assert len(changed) == 1 and changed[0].startswith("assessment_is_for_a_different_build(effective_dps")


def test_qualification_and_trial_history_survive_archive_reload_and_gate_the_role(tmp_path, gd, passed):
    entry = _entry(gd)
    entry.qualification, entry.inputs, entry.certified, entry.certification_stage = passed, INPUTS, True, "sc_finalist"
    entry.trial_account = {"kind": "finals_promotion", "requested": {"boss": 80, "map": 80}, "completed": {"boss": 80, "map": 80},
                           "seed": 50_000, "exit_reason": "completed"}
    legacy = _entry(gd, nodes=(4, 5, 6))
    legacy.archetype_key, legacy.certified, legacy.certification_stage = "Deadeye::Legacy", True, "sc_finalist"
    archive = MAPElitesArchive(path=tmp_path / "a.json")
    archive.archetypes = {entry.archetype_key: entry, legacy.archetype_key: legacy}
    archive.inputs = INPUTS
    archive.save()
    back = MAPElitesArchive(path=tmp_path / "a.json")
    back.require_loaded()
    got = back.archetypes[entry.archetype_key]
    assert got.qualification == json.loads(json.dumps(passed)) and got.trial_account == entry.trial_account
    assert got.inputs == INPUTS and back.inputs == INPUTS
    assert qualification.role_qualification(got, manifest_id="m-1").qualified
    assert qualification.role_qualification(got, role="hardcore", manifest_id="m-1").status != qualification.QUALIFIED
    stale = qualification.role_qualification(got, manifest_id="m-2")
    assert not stale.qualified and "assessed_under_other_inputs" in stale.reasons
    old = qualification.role_qualification(back.archetypes["Deadeye::Legacy"], manifest_id="m-1")
    assert old.status == qualification.UNKNOWN and "qualification_not_recorded" in old.reasons, "a bare flag is not evidence"
    assert qualification.entry_evidence(back.archetypes["Deadeye::Legacy"]).qualified, "it may still be listed as research"
    got.verification_violations = ["spirit_deficit"]
    assert not qualification.role_qualification(got, manifest_id="m-1").qualified
    raw = json.loads((tmp_path / "a.json").read_text(encoding="utf-8"))
    raw["archetypes"][entry.archetype_key]["qualification"] = "passed"
    (tmp_path / "bad.json").write_text(json.dumps(raw), encoding="utf-8")
    bad = MAPElitesArchive(path=tmp_path / "bad.json")
    assert bad.load_error is not None and "qualification must be an object" in str(bad.load_error)


# --- I4 claims on final exported bytes ----------------------------------------------------------------------

FIX = Path(__file__).parent / "fixtures" / "artifact"


@pytest.fixture(scope="module")
def files():
    from poe2_engine.pob_xml import encode_pob_code

    clean, bare = (FIX / "clean.xml").read_text(encoding="utf-8"), (FIX / "bare.xml").read_text(encoding="utf-8")
    return {"clean": encode_pob_code(clean), "bare": encode_pob_code(bare)}


@pytest.fixture(scope="module")
def bases():
    return {b["name"]: b for b in json.loads((CACHE_DIR / "bases.json").read_text(encoding="utf-8"))["bases"]}


class Gate:
    """A stand-in for Preview: reports a fixed fingerprint per file, and counts how often it was asked."""

    def __init__(self, monkeypatch, files, overrides=None):
        from poe2_engine import artifact_check as ac

        self.calls = 0
        self.ids = {ac.artifact_id(ac.decode_pob_code(code)): name for name, code in files.items()}
        self.overrides = overrides or {}
        monkeypatch.setattr(fq, "xml_fingerprint", self.fingerprint)
        monkeypatch.setattr(ac, "reopen", lambda worker, xml: {"ok": True, "problems": [], "effectiveDPS": 0.0})

    def fingerprint(self, worker, xml):
        from poe2_engine import artifact_check as ac

        self.calls += 1
        name = self.ids[ac.artifact_id(xml)]
        base = fq.build_fingerprint(ev(TANK if name == "clean" else dict(TANK, effective_dps=300000.)))
        base.update(structure={k: [name] for k in fq.STRUCTURE_FIELDS}, import_problems=[], artifact_id=ac.artifact_id(xml))
        base.update(self.overrides.get(name, {}))
        return base

    def worker(self):
        return object()


def qualified_entry(gd, passed, gate, files, *, code="clean"):
    from poe2_engine import artifact_check as ac

    entry = _entry(gd)
    entry.inputs = INPUTS
    entry.qualification = copy.deepcopy(passed)
    entry.qualification["build_fingerprint"] = Gate.fingerprint(gate, None, ac.decode_pob_code(files[code]))
    entry.qualification["assessed_code"] = files[code]
    gate.calls = 0
    return entry


def payload_with(files, softcore="clean", hardcore="bare", divines=3.0):
    from poe2_engine.artifact_check import attach_export_artifacts

    return attach_export_artifacts({"id": "deadeye_lightning_arrow", "pobCode": files[softcore], "variants": {
        "balanced": {"pobCode": files[softcore], "divines": divines}, "softcore": {"pobCode": files[softcore], "divines": divines},
        "hardcore": {"pobCode": files[hardcore], "divines": divines}, "hc_viable": {"ok": False}}})


def claims_for(payload, entry, gate, bases, **kw):
    kw.setdefault("manifest_id", "m-1")
    kw.setdefault("budget_divines", 5.0)
    return fq.export_claims(payload, {"softcore": entry, "hardcore": None}, get_worker=gate.worker, bases=bases, **kw)


def test_final_bytes_of_the_assessed_build_are_admitted_and_siblings_keep_their_own_state(monkeypatch, gd, passed, files, bases):
    gate = Gate(monkeypatch, files)
    entry = qualified_entry(gd, passed, gate, files)
    payload = payload_with(files)
    claims = claims_for(payload, entry, gate, bases)
    assert claims["softcore"]["claim"] == "qualified" and claims["softcore"]["reasons"] == []
    assert claims["softcore"]["assessment"]["map_runs_completed"] == MAPS and claims["softcore"]["rare_witnesses"]["rares"] >= 1
    assert claims["softcore"]["price"] == {"divines": 3.0, "assessed_divines": 3.0, "budget_divines": 5.0,
                                           "basis": "engine estimate, not a market quote"}
    assert claims["hardcore"] == {"claim": "research", "role": "hardcore", "reasons": ["no_source_entry_for_role"],
                                  "artifact_id": payload["variants"]["hardcore"]["artifact"]["id"], "manifest_id": "m-1"}
    assert payload["qualification"]["reasons"] == payload["variants"]["balanced"]["qualification"]["reasons"] == ["alias_record_carries_no_claim"]
    assert "qualifiedArtifact" not in payload["variants"]["softcore"] and "qualification" not in payload["variants"]["hc_viable"]
    rows = fq.claim_rows(payload["id"], payload)
    assert [(r["variant"], r["file"], r["claim"]) for r in rows] == [("softcore", "variant", "qualified"), ("hardcore", "variant", "research")]


@pytest.mark.parametrize("case, expect", [
    ("unpinned", "no_current_manifest"), ("analysis", "analysis_or_historical_run"), ("fallback", "fallback_variant_not_evaluated"),
    ("derived", "derived_variant_not_assessed"), ("experimental", "experimental_build"), ("missing", "qualification_not_recorded"),
    ("contender", "stage_contender_is_not_qualifying"), ("other_inputs", "assessed_under_other_inputs"),
    ("entry_other_inputs", "entry_from_other_or_unpinned_inputs"), ("violations", "unresolved_violations"),
])
def test_claims_without_standing_never_reach_the_calculator(monkeypatch, gd, passed, files, bases, case, expect):
    gate = Gate(monkeypatch, files)
    entry = qualified_entry(gd, passed, gate, files)
    kw = {}
    if case in ("unpinned", "analysis"):
        kw = {"unpinned_reason": expect, "manifest_id": None if case == "unpinned" else "m-1"}
    elif case in ("fallback", "derived", "experimental"):
        kw = {"blanket_reasons": (expect,)}
    elif case == "missing":
        entry.qualification, entry.certified, entry.certification_stage = None, True, "sc_finalist"
    elif case == "contender":
        entry.qualification["stage"] = entry.qualification["report"]["stage"] = "contender"
    elif case == "other_inputs":
        kw = {"manifest_id": "m-2"}
        entry.inputs = dict(INPUTS, manifest_id="m-2")
    elif case == "entry_other_inputs":
        entry.inputs = None
    elif case == "violations":
        entry.verification_violations = ["spirit_deficit"]
    payload = payload_with(files)
    claim = claims_for(payload, entry, gate, bases, **kw)["softcore"]
    assert claim["claim"] == "research" and any(expect in r for r in claim["reasons"]), claim["reasons"]
    assert gate.calls == 0 and "qualifiedArtifact" not in payload["variants"]["softcore"]


def test_tampered_changed_or_unimportable_bytes_are_quarantined_with_reasons(monkeypatch, gd, passed, files, bases):
    gate = Gate(monkeypatch, files)
    entry = qualified_entry(gd, passed, gate, files)
    entry.qualification["assessed_code"] = None  # only the variant's own bytes are on offer in this test
    stale_stamp = payload_with(files)
    stale_stamp["variants"]["softcore"]["pobCode"] = files["bare"]  # bytes changed after the stamp
    claim = claims_for(stale_stamp, entry, gate, bases)["softcore"]
    assert claim["claim"] == "research" and any(r.startswith("artifact:content differs") for r in claim["reasons"])
    other_build = payload_with(files, softcore="bare")  # freshly stamped, but not the assessed build
    claim = claims_for(other_build, entry, gate, bases)["softcore"]
    assert claim["claim"] == "research" and any(r.startswith("assessment_is_for_a_different_build") for r in claim["reasons"])
    undecodable = payload_with(files)
    undecodable["variants"]["softcore"]["pobCode"] = "not-a-build-code"
    assert claims_for(undecodable, entry, gate, bases)["softcore"]["claim"] == "research"
    for override, expect in (({"import_problems": ["nodes", "spirit"]}, "import:nodes"), ({"error": "PoB refused the file"}, "reopen_failed")):
        gate = Gate(monkeypatch, files, {"clean": override})
        claim = claims_for(payload_with(files), entry, gate, bases)["softcore"]
        assert claim["claim"] == "research" and any(r.startswith(expect) for r in claim["reasons"]), claim["reasons"]
    gate = Gate(monkeypatch, files)
    for kw, row_price, expect in (({}, 4.2, "price:exported_4.2_assessed_3.0"), ({"budget_divines": 2.0}, 3.0, "price:over_budget"),
                                  ({}, None, "price:missing"), ({"bases": {}}, 3.0, "rare_witness:"), ({"bases": None}, 3.0, "rare_witness:no_base_catalogue")):
        args = dict(kw)
        claim = claims_for(payload_with(files, divines=row_price), entry, gate, args.pop("bases", bases), **args)["softcore"]
        assert claim["claim"] == "research" and any(r.startswith(expect) for r in claim["reasons"]), (expect, claim["reasons"])


def test_assessed_file_is_offered_beside_a_different_guide_and_a_forged_one_is_refused(monkeypatch, gd, passed, files, bases):
    gate = Gate(monkeypatch, files)
    entry = qualified_entry(gd, passed, gate, files)
    payload = payload_with(files, softcore="bare")  # the exporter derived another build for the guide
    claim = claims_for(payload, entry, gate, bases)["softcore"]
    offered = payload["variants"]["softcore"]["qualifiedArtifact"]
    assert claim["claim"] == "research", "the guide variant is not the assessed build and stays research"
    assert offered["claim"] == "qualified" and offered["pobCode"] == files["clean"] and offered["artifact"]["id"] == offered["artifact_id"]
    assert offered["guide_variant_differs"] == claim["reasons"] and offered["assessment"]["boss_runs_completed"] == BOSSES
    rows = fq.claim_rows(payload["id"], payload)
    assert [(r["file"], r["claim"]) for r in rows if r["variant"] == "softcore"] == [("variant", "research"), ("assessed", "qualified")]
    forged = qualified_entry(gd, passed, gate, files)
    forged.qualification["assessed_code"] = files["bare"]  # another file slipped in under the assessment
    payload = payload_with(files, softcore="bare")
    claim = claims_for(payload, forged, gate, bases)["softcore"]
    assert "qualifiedArtifact" not in payload["variants"]["softcore"]
    assert claim["assessed_file_reasons"] == ["artifact:stored file is not the assessed artifact"]
    forged.qualification["build_fingerprint"]["artifact_id"] = payload["variants"]["softcore"]["artifact"]["id"]  # and restamped
    payload = payload_with(files, softcore="bare")
    claim = claims_for(payload, forged, gate, bases)["softcore"]
    assert "qualifiedArtifact" not in payload["variants"]["softcore"]
    assert any(r.startswith("assessment_is_for_a_different_build") for r in claim["assessed_file_reasons"])


def test_written_site_cannot_reintroduce_a_claim_through_cards_lists_or_aliases(monkeypatch, tmp_path, gd, passed, files, bases):
    gate = Gate(monkeypatch, files)
    entry = qualified_entry(gd, passed, gate, files)
    good = payload_with(files)
    claims_for(good, entry, gate, bases)
    sibling = dict(payload_with(files, softcore="bare"), id="sibling_build")
    claims_for(sibling, qualified_entry(gd, passed, gate, files), gate, bases)  # qualifies through its assessed file

    def write(root, edit=None):
        data = root / "data"
        (data / "exports").mkdir(parents=True)
        payloads = {p["id"]: copy.deepcopy(p) for p in (good, sibling)}
        rows = [r for bid, p in payloads.items() for r in fq.claim_rows(bid, p)]
        index = {"builds": {bid: {"qualifiedRoles": sorted(r["role"] for r in rows if r["build"] == bid and r["file"] == "variant" and r["claim"] == "qualified"),
                                  "qualifiedFiles": sorted({r["role"] for r in rows if r["build"] == bid and r["claim"] == "qualified"}),
                                  "variantsSummary": {"softcore": {"qualification": {"claim": p["variants"]["softcore"]["qualification"]["claim"]}}}}
                            for bid, p in payloads.items()}}
        listed = {"variants": [r for r in rows if r["claim"] == "qualified"]}
        if edit:
            edit(payloads, index, listed)
        for bid, p in payloads.items():
            (data / "exports" / f"{bid}.json").write_text(json.dumps(p), encoding="utf-8")
        (data / "builds_index.json").write_text(json.dumps(index), encoding="utf-8")
        (data / "qualified.json").write_text(json.dumps(listed), encoding="utf-8")
        return fq.check_site(data, worker=object())

    assert write(tmp_path / "clean") == []
    cases = {
        "card": lambda p, i, l: i["builds"]["sibling_build"].update(qualifiedRoles=["softcore"]),
        "card_without_export": lambda p, i, l: i["builds"].update(ghost={"qualifiedRoles": ["softcore"], "qualifiedFiles": ["softcore"]}),
        "summary": lambda p, i, l: i["builds"]["sibling_build"]["variantsSummary"]["softcore"]["qualification"].update(claim="qualified"),
        "alias": lambda p, i, l: p["deadeye_lightning_arrow"]["variants"]["balanced"].update(qualification={"claim": "qualified"}),
        "research_variant": lambda p, i, l: p["sibling_build"]["variants"]["hardcore"]["qualification"].update(claim="qualified"),
        "unlisted": lambda p, i, l: l.update(variants=l["variants"][:1]),
        "listed_only": lambda p, i, l: l["variants"].append(dict(l["variants"][0], build="ghost")),
        "bytes": lambda p, i, l: p["deadeye_lightning_arrow"]["variants"]["softcore"].update(pobCode=files["bare"]),
        "assessed_bytes": lambda p, i, l: p["sibling_build"]["variants"]["softcore"]["qualifiedArtifact"].update(pobCode=files["bare"]),
        "corrupt": lambda p, i, l: p["deadeye_lightning_arrow"]["variants"]["softcore"].update(pobCode="AAAA"),
    }
    for name, edit in cases.items():
        assert write(tmp_path / name, edit), name
    valid = write(tmp_path / "one_bad", cases["bytes"])
    assert valid and all(v.startswith("deadeye_lightning_arrow") for v in valid), "the valid sibling is untouched"
    assert fq.check_site(tmp_path / "nothing-here") and fq.check_site(tmp_path / "nothing-here")[0].startswith("site_unreadable")


def test_gate_reopens_real_bytes_in_preview(gd, passed, bases):
    """The same gate on real files and the real calculator. The assessment is the synthetic fixture above:
    this checks the reopen, identity, witness and price machinery on real bytes, not a build's strength."""
    from poe2_engine import artifact_check as ac
    from poe2_engine.config import POB_ROOT
    from poe2_engine.pob_runtime import PoBWorker

    if not POB_ROOT.exists():
        pytest.skip("Preview calculator not present")
    clean, bare = (FIX / "clean.xml").read_text(encoding="utf-8"), (FIX / "bare.xml").read_text(encoding="utf-8")
    worker = PoBWorker()
    try:
        fp = fq.xml_fingerprint(worker, clean)
        assert fp["import_problems"] == [] and fp["artifact_id"] == ac.artifact_id(clean) and fp["stats"]["effective_dps"] > 0
        assert fq.xml_fingerprint(worker, clean) == fp, "reopening the same bytes gives the same fingerprint"
        assessment = dict(copy.deepcopy(passed), build_fingerprint=fp)
        kw = dict(role="softcore", manifest_id="m-1", bases=bases, price=3.0, assessed_price=3.0, budget_divines=5.0)
        reasons, details = fq._file_gate(worker, clean, assessment, **kw)
        assert reasons == [] and details["rare_witnesses"]["rares"] == details["rare_witnesses"]["resolved"] >= 1
        assert details["reopened"]["artifact_id"] == fp["artifact_id"]
        reasons, _ = fq._file_gate(worker, bare, assessment, **kw)
        assert any(r.startswith("assessment_is_for_a_different_build") for r in reasons)
        edited = clean.replace("18% increased Attack Speed", "58% increased Attack Speed", 1)
        assert edited != clean
        reasons, _ = fq._file_gate(worker, edited, assessment, **kw)
        assert any(r.startswith("rare_witness:") for r in reasons) and any(r.startswith("assessment_is_for_a_different_build") for r in reasons)
        reasons, _ = fq._file_gate(worker, "<PathOfBuilding2><Build", assessment, **kw)
        assert reasons and reasons[0].startswith("reopen_failed")
    finally:
        worker.close()
