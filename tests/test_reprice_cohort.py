import json

import pytest

from poe2_engine.trainer import ArchiveEntry
from poe2_engine.qualification import is_official
from reprice_cohort import SIM_VERSION, collect, digest, identity, reduce_results
from run_refresh import seed_lane


def setup_queue(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    entry = ArchiveEntry("Deadeye::A", "test", 2, "Ranger", 1, "Deadeye", "A",
                         [], [], [456], [], {}, "endgame", *([100.] * 13), verified=True,
                         playstyle="hardcore").to_dict()
    doc = dict(total_episodes=200, archetypes={"Deadeye::A": entry}, cells={"test": entry})
    name = "map_elites_endgame_hc.json"
    (source / name).write_text(json.dumps(doc))
    snapshot = tmp_path / "snapshots" / "hour-01" / "lane"
    snapshot.mkdir(parents=True)
    rival = dict(entry, main_nodes=[123])
    (snapshot / name).write_text(json.dumps(dict(doc, cells={"test": rival})))
    (snapshot / "snapshot.json").write_text(json.dumps(
        dict(archive=name, sha256=digest((snapshot / name).read_bytes()))))
    cohort = tmp_path / "cohort"
    summary = collect(source, [tmp_path / "snapshots"], cohort)
    assert summary["entries"] == 2 and summary["observations"] == 4
    settings = dict(seed=1, map_runs=24, boss_runs=24)
    (tmp_path / "manifest.json").write_text(json.dumps(
        dict(sim=SIM_VERSION, inputs=[dict(sha256=summary["sha256"])], **settings)))
    return cohort, name, [dict(id=identity(e), status="accepted", xml_roundtrip_checked=True,
                               xml_roundtrip_ok=True, **settings,
                               entry=dict(e, fitness=score, hc_stress_passed=passed))
                          for e, score, passed in [(entry, 80., False), (rival, 55., True)]]


def test_rebuild_uses_new_scores_and_hardcore_eligibility(tmp_path):
    cohort, name, rows = setup_queue(tmp_path)
    results = tmp_path / "results.jsonl"
    results.write_text("\n".join(map(json.dumps, rows)))
    dest = tmp_path / "rebuilt"
    summary = reduce_results(cohort, results, dest)
    doc = json.loads((dest / name).read_bytes())
    assert doc["cells"]["test"]["fitness"] == 55
    assert doc["archetypes"]["Deadeye::A"]["main_nodes"] == [123]
    assert doc["arm_reward_sum"]["Deadeye::A"] == 135
    assert doc["total_episodes"] == 2
    lane = tmp_path / "lane"
    lane.mkdir()
    (lane / "initial.json").write_bytes((dest / name).read_bytes())
    info = dict(repriced=True, source_sha256=summary["archives"][name]["sha256"])
    seed_lane(lane, lane / name, info)
    assert json.loads((lane / name).read_bytes()) == doc
    (lane / name).write_text("newer")
    seed_lane(lane, lane / name, info)
    assert (lane / name).read_text() == "newer"


@pytest.mark.parametrize("kind", ["duplicate", "missing", "error", "wrong_lane", "unverified", "stale", "xml", "seed"])
def test_failed_reduction_never_publishes_partial_archive(tmp_path, kind):
    cohort, name, rows = setup_queue(tmp_path)
    if kind == "duplicate":
        rows.append(rows[1])
    elif kind == "missing":
        rows.pop()
    elif kind == "error":
        rows[0]["status"] = "error"
    elif kind == "wrong_lane":
        rows[0]["entry"]["one_button"] = True
    elif kind == "unverified":
        rows[1]["entry"]["verified"] = False
    elif kind == "stale":
        (cohort / "entries.jsonl").write_text("")
    elif kind == "xml":
        rows[0]["xml_roundtrip_ok"] = False
    elif kind == "seed":
        rows[0]["seed"] = 2
    results = tmp_path / "results.jsonl"
    results.write_text("\n".join(map(json.dumps, rows)))
    with pytest.raises(ValueError):
        reduce_results(cohort, results, tmp_path / "rebuilt")
    assert not (tmp_path / "rebuilt").exists()


def test_paired_reduction_keeps_independent_winners_and_baseline(tmp_path):
    cohort, name, rows = setup_queue(tmp_path)
    pin = tmp_path / "manifest.json"
    pin.write_text(json.dumps(dict(json.loads(pin.read_bytes()), paired=True)))
    for row, score in zip(rows, (51., 90.)):
        row["entry"].update(hc_stress_passed=True, experimental_fitness=score,
                            experimental_rules=["waystone_adjacent_pack_exposure"])
    results = tmp_path / "results.jsonl"
    results.write_text("\n".join(map(json.dumps, rows)))
    output = tmp_path / "paired"
    reduce_results(cohort, results, output)
    base = json.loads((output / name).read_bytes())
    trial = json.loads((output / "experimental" / name).read_bytes())
    assert not base.get("experimental_search")
    assert base["cells"]["test"]["fitness"] == 80
    # The scenario leaves no mark on the official entry, which would keep it out of every official list.
    assert base["cells"]["test"]["experimental_rules"] == [] and base["cells"]["test"]["experimental_fitness"] is None
    assert is_official(ArchiveEntry.from_dict(base["cells"]["test"]))
    assert not is_official(ArchiveEntry.from_dict(trial["cells"]["test"]))
    assert trial["experimental_search"] is True
    assert trial["cells"]["test"]["fitness"] == 55
    assert trial["cells"]["test"]["experimental_fitness"] == 90
    rows[0]["entry"]["experimental_rules"] = ["unsupported_rule"]
    results.write_text("\n".join(map(json.dumps, rows)))
    with pytest.raises(ValueError, match="Untraceable"):
        reduce_results(cohort, results, tmp_path / "bad")


def test_a_build_from_an_experimental_search_keeps_its_mark(tmp_path):
    cohort, name, rows = setup_queue(tmp_path)
    lines = [json.loads(line) for line in (cohort / "entries.jsonl").read_text().splitlines()]
    for line in lines:
        line["entry"].update(experimental_fitness=90., experimental_rules=["waystone_adjacent_pack_exposure"])
    raw = "\n".join(map(json.dumps, lines)).encode()
    (cohort / "entries.jsonl").write_bytes(raw)
    meta = dict(json.loads((cohort / "sources.json").read_bytes()), sha256=digest(raw))
    (cohort / "sources.json").write_text(json.dumps(meta))
    pin = tmp_path / "manifest.json"
    pin.write_text(json.dumps(dict(json.loads(pin.read_bytes()), paired=True, inputs=[dict(sha256=digest(raw))])))
    for row in rows:
        row["entry"].update(hc_stress_passed=True, experimental_fitness=90.,
                            experimental_rules=["waystone_adjacent_pack_exposure"])
    results = tmp_path / "results.jsonl"
    results.write_text("\n".join(map(json.dumps, rows)))
    reduce_results(cohort, results, tmp_path / "marked")
    base = json.loads((tmp_path / "marked" / name).read_bytes())
    assert not is_official(ArchiveEntry.from_dict(base["cells"]["test"]))
