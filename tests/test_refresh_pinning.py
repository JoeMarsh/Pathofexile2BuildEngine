"""A refresh campaign trains inside pinned run folders, so its results can be traced and later qualified."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

import run_refresh
from poe2_engine import input_manifest, run_context
from poe2_engine.config import CACHE_DIR, POB_ROOT, PROJECT_ROOT
from poe2_engine.run_context import RunContext, SharedPathError, StaleRunError
from poe2_engine.trainer import MAPElitesArchive
from test_run_integration import DB

pytestmark = pytest.mark.skipif(not DB.is_file(), reason="extracted game index not present")
SCORE = dict(archetype_key="A::B", main_skill="B", playstyle="softcore", fitness=1.0)


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    """The parts of a prepared campaign that identify its inputs. The large ones point at this checkout."""
    lane = tmp_path / "lanes" / "map_elites_endgame"
    (lane / "cache").mkdir(parents=True)
    for name in run_context.STATIC_CATALOGUES:
        shutil.copyfile(CACHE_DIR / name, lane / "cache" / name)
    (lane / "cache" / "economy_Standard.json").write_text('{"league": "Standard"}')
    (lane / "cache" / "discovered_combos.json").write_text('{"combos": []}')
    (lane / "candidates.jsonl").write_text("{}")
    info = dict(budget="endgame", playstyle="softcore", one_button=False, workers=1, repriced=False)
    meta = dict(lanes={lane.name: info})
    (tmp_path / "campaign.json").write_text(json.dumps(meta))
    original = RunContext.open.__func__

    def opened(cls, root, **kw):
        kw.update(engine_root=PROJECT_ROOT, preview_root=POB_ROOT, game_index_db=DB)
        return original(cls, root, **kw)

    monkeypatch.setattr(RunContext, "open", classmethod(opened))
    return tmp_path, lane, meta


def test_every_lane_gets_its_own_pinned_run(campaign):
    root, lane, meta = campaign
    run_refresh.pin_lanes(root, meta)
    run = RunContext.resume(lane / "run")
    assert run_refresh.archive_file(root, lane.name) == run.cache_dir / "map_elites_endgame.json"
    assert run_refresh.baseline_file(root, "experimental_" + lane.name).name == "map_elites_endgame.json"
    assert run.manifest["market"]["league"] == "Standard"
    assert (run.cache_dir / "discovered_combos.json").is_file()
    work = run.manifest["workload"]
    assert work["lane"] == lane.name and set(work["discoveries"]) == {"discovered_combos.json"}
    assert not run.current_production()  # nobody validated the installed client
    again = run_refresh.open_run(root, lane.name, meta)
    assert (again.run_id, again.manifest_id) == (run.run_id, run.manifest_id)


def test_a_changed_input_stops_the_campaign_before_any_lane_starts(campaign):
    root, lane, meta = campaign
    run_refresh.pin_lanes(root, meta)
    (lane / "run" / "cache" / "gems.json").write_text("{}")
    with pytest.raises(StaleRunError, match="catalogues"):
        run_refresh.pin_lanes(root, meta)


def test_a_seed_archive_joins_the_run_without_its_entries_claiming_it(campaign):
    root, lane, meta = campaign
    run = run_refresh.open_run(root, lane.name, meta)
    seed = lane / "initial.json"
    seed.write_text(json.dumps(dict(total_episodes=3, cells={"c": SCORE}, archetypes={"A::B": SCORE})))
    path = run_refresh.archive_file(root, lane.name)
    with pytest.raises(ValueError, match="checksum"):
        run_refresh.seed_lane(lane, path, dict(repriced=True, source_sha256="0"), run)
    assert not path.exists()
    run_refresh.seed_lane(lane, path, dict(repriced=True, source_sha256=run_refresh.digest(seed)), run)
    saved = json.loads(path.read_bytes())
    assert saved["inputs"] == run.identity() and saved["total_episodes"] == 3
    assert "inputs" not in saved["archetypes"]["A::B"]
    assert "inputs" not in json.loads(seed.read_bytes())


def test_the_replay_slice_only_continues_its_own_run(campaign, monkeypatch):
    import refresh_candidates

    root, lane, meta = campaign
    run = run_refresh.open_run(root, lane.name, meta)
    row = dict(arm_key="A::B", parent=dict(budget_tier="endgame"), playstyle="softcore", one_button=False)
    (lane / "candidates.jsonl").write_text(json.dumps(row))
    tasks = []

    class Pool:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *exc): pass

        def submit(self, fn, task):
            from concurrent.futures import Future
            tasks.append(task)
            done = Future()
            done.set_result(dict(ok=False, error="stub"))
            return done

    monkeypatch.setattr(refresh_candidates, "ProcessPoolExecutor", Pool)
    args = (lane / "candidates.jsonl", run.cache_dir, "endgame", "softcore", False, 1, float(2**40))
    assert refresh_candidates.run_refresh_slice(*args, run=run)["submitted"] == 1
    assert tasks[0]["inputs"] == run.fingerprint and tasks[0]["run_identity"] == run.identity()
    path = run_refresh.archive_file(root, lane.name)
    assert MAPElitesArchive(path).inputs == run.identity()
    path.write_text(json.dumps(dict(json.loads(path.read_bytes()), inputs=dict(manifest_id="another"))))
    with pytest.raises(ValueError, match="other inputs"):
        refresh_candidates.run_refresh_slice(*args, run=run)
    with pytest.raises(SharedPathError):
        refresh_candidates.run_refresh_slice(args[0], lane / "cache", *args[2:], run=run)


def test_a_frozen_copy_reports_its_recorded_revision_not_the_enclosing_repository(tmp_path):
    repo = tmp_path / "repo"
    copy = repo / "build" / "campaign"
    copy.mkdir(parents=True)

    def git(*args):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       check=True, capture_output=True)

    git("init")
    git("commit", "--allow-empty", "-m", "first")
    (repo / "changed.txt").write_text("x")
    git("add", "changed.txt")
    git("commit", "-m", "file")
    (repo / "changed.txt").write_text("y")
    here = input_manifest.git_identity(repo)
    assert len(here["commit"]) == 40 and here["dirty_paths"] == ["changed.txt"]
    assert input_manifest.git_identity(copy) == {"commit": "", "branch": "", "dirty_paths": []}
    (copy / input_manifest.REVISION_FILE).write_text(json.dumps(dict(commit="abc", branch="poeengine-1.0")))
    before = input_manifest.git_identity(copy)
    git("commit", "--allow-empty", "-m", "second")
    assert input_manifest.git_identity(copy) == before == {"commit": "abc", "branch": "poeengine-1.0", "dirty_paths": []}


def test_an_engine_without_pinned_runs_is_refused(tmp_path):
    from prepare_refresh import prepare

    old = tmp_path / "old"
    (old / "src/poe2_engine").mkdir(parents=True)
    with pytest.raises(ValueError, match="predates pinned runs"):
        prepare(tmp_path / "new", None, Path("unused"), None, repriced=tmp_path, replay_source=old)
    assert not (tmp_path / "new").exists()
