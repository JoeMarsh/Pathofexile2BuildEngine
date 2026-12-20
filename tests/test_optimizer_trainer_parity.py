"""On-demand discovery must not read old fitness or rebuild approximate loadouts."""
from pathlib import Path
from types import SimpleNamespace
import pytest

from poe2_engine import pob_optimizer as opt


def _probe(tmp_path, monkeypatch, *, mode="softcore", episodes=1, cancel=False, disabled=False):
    shared = tmp_path / "inputs"
    shared.mkdir()
    (shared / "map_elites_endgame.json").write_text("stale")
    (shared / "constants.json").write_text("{}")
    calls = []
    exports = []

    def train(gd, econ, **kw):
        calls.append(kw)
        assert not kw["archive_path"].exists()
        assert kw["cache_dir"] != shared
        assert (kw["cache_dir"] / "constants.json").is_file()
        assert not (kw["cache_dir"] / "map_elites_endgame.json").exists()
        assert kw["char_level_override"] == 91
        for fitness, verified, safe, partner in [
            (100, False, True, "Invalid"), (54, True, False, "Sunder"), (45, True, True, "Earthquake")
        ]:
            entry = SimpleNamespace(verified=verified, hc_stress_passed=safe, main_skill="Shield Wall",
                                    ascendancy_name="Smith of Kitava", fitness=fitness,
                                    effective_dps=400000, combo_partner=partner)
            kw["candidate_cb"](entry, {"skills": [partner], "items": ["unchanged"], "config": {"earned": True}})

    def evaluate(spec):
        exports.append(spec)
        return SimpleNamespace(ok=True, pob_xml="exact", stats=SimpleNamespace(
            disabled_item_slots=["Weapon 2"] if disabled else []))

    monkeypatch.setattr(opt, "train_on_simulator", train)
    named = lambda name: SimpleNamespace(name=name)
    xml, result = opt._focused_candidate(
        SimpleNamespace(evaluate_spec=evaluate), None, None, shared,
        named("Warrior"), named("Smith of Kitava"), named("Shield Wall"), "endgame", mode,
        91, 40, episodes, 1, 42, lambda msg: None, lambda: cancel)
    assert not Path(calls[0]["cache_dir"]).exists()
    assert (shared / "map_elites_endgame.json").read_text() == "stale"
    return xml, result, exports, calls[0]


@pytest.mark.parametrize("mode,partner", [("softcore", "Sunder"), ("hardcore", "Earthquake")])
def test_exact_verified_contender(tmp_path, monkeypatch, mode, partner):
    xml, info, exports, kw = _probe(tmp_path, monkeypatch, mode=mode)
    assert xml == "exact" and info["partner"] == partner
    assert kw["search_policy"] == "packages"
    assert exports == [dict(skills=[partner], items=["unchanged"], config={"earned": True}, includeExports=True)]


def test_native_hybrid_rejects_disabled_items(tmp_path, monkeypatch):
    xml, info, _, kw = _probe(tmp_path, monkeypatch, episodes=3, disabled=True)
    assert not xml and info["status"] == "unverified"
    assert kw["search_policy"] == "hybrid"


def test_cancel_before_export(tmp_path, monkeypatch):
    xml, info, exports, _ = _probe(tmp_path, monkeypatch, cancel=True)
    assert not xml and not exports and info["status"] == "cancelled"


def test_sync_api_declines_offload_and_returns_result():
    events = []

    @opt._synchronous_optimizer
    def search():
        pending = yield {"skill": "Shield Wall"}
        if pending:
            pytest.fail("native caller must keep the trainer local")
        events.append("local")
        return {"ok": True}

    assert search() == {"ok": True}
    assert events == ["local"]


def test_browser_and_native_return_same_early_failure(monkeypatch):
    def invalid(_):
        raise ValueError("invalid test import")

    monkeypatch.setattr(opt, "load_xml_or_code", invalid)
    options = dict(game_data=object(), economy=object(), search_policy="hybrid")
    with pytest.raises(ValueError, match="invalid test import"):
        opt.optimize_pob_xml("invalid", **options)
    with pytest.raises(ValueError, match="invalid test import"):
        next(opt.optimize_pob_steps("invalid", **options))


def test_ordered_batch_retries_only_missing_item_and_keeps_witnesses():
    import json
    from dataclasses import asdict

    ev = opt.EvaluationResult.from_raw({"ok": True, "mainSkillName": "Shield Wall"})
    ev.group_witnesses = [opt.GroupWitness(1, "Main", "Shield Wall",
        nested_hazards=[opt.GroupWitness(2, "Partner", "Sunder")])]
    jobs = [{"kind": "price", "xml": x} for x in ("a", "b", "c")]
    calls = []

    def local(job):
        calls.append(job["xml"])
        return job["xml"]

    batch = opt._ordered_probes(jobs, local, True)
    assert next(batch) == {"batch": jobs}
    assert batch.send(2) == {"collect": True}
    assert calls == ["c"]
    row = dict(xml="a", ev=asdict(ev), dps=100, duty=0.8, summary={"mean": 5})
    with pytest.raises(StopIteration) as done:
        batch.send(json.loads(json.dumps([row, None])))
    assert calls == ["c", "b"]
    assert done.value.value == [("a", ev, 100, 0.8, {"mean": 5}), "b", "c"]


def test_sequential_batch_keeps_input_order():
    jobs = [{"xml": "b"}, {"xml": "a"}]
    with pytest.raises(StopIteration) as done:
        next(opt._ordered_probes(jobs, lambda job: job["xml"], False))
    assert done.value.value == ["b", "a"]


def test_anoint_shards_keep_all_ids_when_a_helper_fails():
    def score(node_ids, **kwargs):
        assert kwargs == dict(include_allocated=False, include_keystones=False, fast=True)
        return {"ok": True, "scores": {str(n): [n] for n in node_ids}}

    w = SimpleNamespace(score_passive_nodes=score)
    ids = list(range(103))
    scan = opt._anoint_scan(w, "xml", ids, 3)
    jobs = next(scan)["batch"]
    assert [n for job in jobs for n in job["ids"]] == ids
    assert scan.send(2) == {"collect": True}
    with pytest.raises(StopIteration) as done:
        scan.send([opt._anoint_scores(w, jobs[0]), None])
    assert list(done.value.value["scores"]) == list(map(str, ids))
