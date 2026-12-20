import json
from types import SimpleNamespace

from poe2_engine.discovery_review import observe_attempt, observed_loadout
from poe2_engine.mechanic_primitives import PrimitiveCatalog
from training_review import report, rows


def gd():
    return SimpleNamespace(nodes={9: {"name": "Rupture the Flesh", "isNotable": True}},
                           gems_by_name={}, support_gems_by_name={"Ice Bite II": object()})


def test_observe_actual_link_grants_and_pruned():
    data = gd()
    spec = dict(nodes=[9], skills=[
        dict(gems=[dict(name="Comet", level=20), dict(name="Ice Bite II")]),
        dict(grantNode=9, gems=[dict(name="On Kill Monster Explosion")]),
        dict(enabled=False, gems=[dict(name="Mana Remnants")]),
    ])
    task = dict(main_skill="Comet")
    observed = observed_loadout(data, spec, pruned="Living Bomb")
    got = observe_attempt(data, task, dict(observed_loadout=observed, verification={"valid": False}))
    ids = {r.get("rule_id"): r for r in got}
    assert observed["grants"] == [dict(skill="On Kill Monster Explosion", grantNode=9)]
    assert observed["active"][0]["level"] == 20
    assert ids["living_bomb_fire_pickup"]["reason"] == "pruned_partner"
    assert "ice_bite_linked_freeze_buff" in ids and "rupture_cursed_kill_chain" in ids
    assert "mana_remnants_boss_collection" not in ids
    spec["skills"][1]["gems"].append(spec["skills"][0]["gems"].pop())
    assert not any(r.get("rule_id") == "ice_bite_linked_freeze_buff"
                   for r in observe_attempt(data, task, {"audit_spec": spec}))


def test_rule_attempt_counts_do_not_assign_credit(tmp_path):
    skip = dict(main_skill="Comet", partner_skill="", rule_id="comet_close_cast_control", reason="skipped")
    got = observe_attempt(gd(), dict(main_skill="Comet"), dict(observations=[skip]))
    f = tmp_path / "test.discovery.jsonl"
    f.write_text('{"event":"manifest"}\n' + json.dumps(dict(
        arm="Invoker::Comet", seed=4, status="failed", observations=got)) + "\n")
    output = report(rows([tmp_path, f]))
    assert not output["training_credit"] and output["attempts"] == 1
    row = next(r for r in output["rules"] if r["rule_id"] == skip["rule_id"])
    assert row["attempts"] == 1 and row["statuses"] == {"failed": 1}
    assert row["examples"][0]["log_path"] == str(f.resolve())
    assert row["examples"][0]["log_line"] == 2
    assert output["outcomes"] == {"failed": 1} and len(output["registry_sha256"]) == 64
    assert row["reasons"] == {"skipped": 1} and row["next_evidence"]


def test_emergent_candidate_from_index(monkeypatch):
    candidate = SimpleNamespace(rule_id="unknown_pair", producer="Frost Wall", consumer="Charm (unique)",
                                summary="check", verification_questions=("Test?",), stat_ids=("stat",))
    monkeypatch.setattr("training_review.generate_hypotheses", lambda *a, **kw: [candidate])
    obs = observe_attempt(gd(), dict(main_skill="Frost Wall"),
                          dict(entry=dict(equipped_uniques=[dict(name="Charm")])))
    output = report([dict(arm="Test", observations=obs)], PrimitiveCatalog())
    row = next(r for r in output["rules"] if r["rule_id"] == "unknown_pair")
    assert row["registry_status"] == "unregistered" and row["stat_ids"] == ["stat"]
