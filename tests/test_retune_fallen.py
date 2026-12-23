import hashlib
import json

import pytest
import retune_fallen
from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive
from test_tune_search import TRAP, entry


def _archive(folder, builds):
    folder.mkdir(exist_ok=True)
    archive = MAPElitesArchive(folder / "map_elites_endgame.json")
    for key, score, extra in builds:
        raw = entry(TRAP).to_dict()
        raw.update(archetype_key=f"{key}::Trap", fitness=score, behavior_cell=key, **extra)
        archive.record(ArchiveEntry.from_dict(raw))
    archive.save()
    return folder


@pytest.fixture
def folders(tmp_path):
    exact = dict(priced_spec={"version": 1})
    before = _archive(tmp_path / "before", [("Strong", 70, exact), ("Weak", 40, exact), ("Steady", 66, exact), ("Listed", 65, {}),
                                            ("Trial", 64, exact), ("Good", 60, exact)])
    after = _archive(tmp_path / "after", [("Strong", 50, exact), ("Weak", 20, exact), ("Steady", 65, exact), ("Listed", 40, dict(priced_spec=None)),
                                          ("Trial", 40, dict(exact, experimental_rules=["x"])), ("Good", 55, exact), ("New", 50, exact)])
    file = after / "map_elites_endgame.json"
    (after / "repriced.json").write_text(json.dumps(dict(
        sim="v", replay={}, archives={file.name: dict(sha256=hashlib.sha256(file.read_bytes()).hexdigest(), archetypes=7)})))
    return before, after


def test_only_builds_that_were_good_and_fell_are_tuned(folders, tmp_path):
    before, after = folders
    rows = retune_fallen.fallen([before], after, drop=3.0, floor=45.0)
    # A build that fell with an earlier change counts as well.
    older = _archive(tmp_path / "older", [("Steady", 72, dict(priced_spec={"version": 1}))])
    assert [r["before"] for r in retune_fallen.fallen([before, older], after, drop=3.0, floor=45.0)] == [72, 70, 60]
    assert [(r["key"].split("::")[0], r["before"], r["now"]) for r in rows] == [("Strong", 70, 50), ("Good", 60, 55)]


def test_better_versions_enter_a_copy_with_new_checksums(folders, tmp_path):
    before, after = folders
    rows = retune_fallen.fallen([before], after, drop=3.0, floor=45.0)
    strong, good = [{k: r[k] for k in ("lane", "key", "before", "now")} | dict(status="ok", after=score, steps=[], entry=dict(r["entry"], fitness=score))
                    for r, score in zip(rows, (62.0, 55.0))]
    old = (after / "map_elites_endgame.json").read_bytes()
    out = tmp_path / "tuned"
    assert retune_fallen.apply(after, out, [strong, good, dict(strong, status="error")]) == dict(tried=3, better=1, errors=1)
    assert (after / "map_elites_endgame.json").read_bytes() == old
    file = out / "map_elites_endgame.json"
    found = MAPElitesArchive(file)
    assert found.archetypes[strong["key"]].fitness == 62.0 and found.archetypes[good["key"]].fitness == 55
    meta = json.loads((out / "repriced.json").read_text())["archives"][file.name]
    assert meta["sha256"] == hashlib.sha256(file.read_bytes()).hexdigest() and meta["archetypes"] == 7
    assert not list(out.glob("*.bak"))
