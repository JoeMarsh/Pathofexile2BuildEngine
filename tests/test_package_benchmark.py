import json
import pytest
from compare_package_runs import compare, metrics


def test_leaders_deduplicate_polish_and_require_five_for_mean():
    rows = [dict(verified=True, elapsed=1, fitness=i, ascendancy_name=str(i % 5),
                 combo_partner="", main_skill="x", pinnacle_kill_rate=1,
                 maps_per_hour=12, map_survival_rate=1) for i in range(7)]
    assert metrics(rows[:4], 1)["top_five_mean"] is None
    report = metrics(rows, 1)
    assert report["top_five_mean"] == 4
    assert [r["fitness"] for r in report["leaders"]] == [6, 5, 4, 3, 2]


def write_run(root, policy, elapsed, *, profile="one", seed=42):
    folder = root / f"{policy}-{seed}"
    folder.mkdir()
    m = dict(preview="p", files={}, hash_seed="0", cohort=[profile], episodes=2,
             iterations=12, seconds=0, workers=1, seed=seed, policy=policy)
    (folder / "manifest.json").write_text(json.dumps(m))
    (folder / "completed.json").write_text(json.dumps(dict(elapsed_seconds=elapsed, episodes_run=2)))
    with (folder / "trials.jsonl").open("w") as out:
        for index, t in enumerate((1, elapsed)):
            r = dict(elapsed=t, verified=index == 0 or policy == "hybrid", main_skill=profile,
                     ascendancy_name=str(index), combo_partner="", fitness=40 + index * 20,
                     pinnacle_kill_rate=0.7, maps_per_hour=12, map_survival_rate=0.9)
            print(json.dumps(r), file=out)


def test_same_wall_clock_and_legal_winners(tmp_path):
    write_run(tmp_path, "current", 8)
    write_run(tmp_path, "hybrid", 10)
    results = compare(tmp_path)["seeds"][42]
    assert results["matched_seconds"] == 8
    control, hybrid = [results["policies"][p] for p in ("current", "hybrid")]
    assert control["invalid"] == 1 and control["peak"] == 40
    assert hybrid["completed"] == 1 and hybrid["paired_fitness_deltas"] == {"one": 0}
    assert hybrid["whole_run"]["peak"] == 60
    assert hybrid["whole_run"]["skills_at_fitness"]["40"] == 1
    assert control["skills_at_fitness"]["50"] == 0
    assert hybrid["paired_median_delta"] == 0 and hybrid["paired_wins"] == 0
    with pytest.raises(ValueError, match="horizon"):
        compare(tmp_path, seconds=9)


def test_unpaired_inputs_are_refused(tmp_path):
    write_run(tmp_path, "current", 8)
    write_run(tmp_path, "hybrid", 10, profile="another")
    with pytest.raises(ValueError, match="Unmatched"):
        compare(tmp_path)
