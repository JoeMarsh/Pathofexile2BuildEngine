"""EV1 queue and evidence records, and the OPT1/S1 saved candidate stream."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from poe2_engine import candidate_stream as cs
from poe2_engine import evidence_queue as eq
from poe2_engine.mechanic_primitives import DEFAULT_INTERACTIONS_PATH

ROOT = Path(__file__).resolve().parents[1]
RAW = json.loads(DEFAULT_INTERACTIONS_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def queue():
    return eq.build(RAW)


# --- queue -------------------------------------------------------------------------------------


def test_queue_is_repeatable_deduplicated_and_ignores_coverage_edits(queue):
    assert eq.build(copy.deepcopy(RAW)) == queue
    ids = [q["id"] for q in queue["questions"]]
    assert len(ids) == len(set(ids)) and queue["counts"]["questions"] <= queue["counts"]["raw_question_slots"]
    blink = next(q for q in queue["questions"] if q["rule_ids"] == ["blink_roll_availability"])
    assert len(blink["parts"]) == 3, "three parts asking one question are one row"
    edited = copy.deepcopy(RAW)
    edited["interactions"][0]["coverage"]["next"] = "bookkeeping only"
    assert eq.build(edited)["registry_content_sha256"] == queue["registry_content_sha256"]
    edited["interactions"][0]["summary"] += " changed"
    assert eq.build(edited)["registry_content_sha256"] != queue["registry_content_sha256"]
    assert queue["training_credit"] is False and all(q["favourable_credit"] == "excluded" for q in queue["questions"])


def test_queue_covers_every_open_item_and_no_disproved_rule(queue):
    listed = {r for q in queue["questions"] for r in q["rule_ids"]}
    expected = {r["id"] for r in RAW["interactions"] if r["status"] == "unverified_hypothesis"}
    expected |= {r["id"] for r in RAW["interactions"] if r["status"] == "verified" and (
        not r.get("parts") or any(p["state"] == "unresolved" for p in r["parts"].values()))}
    assert listed == expected
    assert not listed & {r["id"] for r in RAW["interactions"] if r["status"] == "disproved"}
    orb = [q for q in queue["questions"] if "orb_of_storms_cast_trigger" in q["rule_ids"]]
    assert {p for q in orb for p in q["parts"]} == {"orb_of_storms_cast_trigger/cast_trigger_frequency",
                                                    "orb_of_storms_cast_trigger/realised_benefit"}
    assert all(set(q["suggested_sources"]) <= {"E3", "E4"} for q in orb), "frequency and benefit need footage or play"


def test_shared_question_across_rules_is_one_row_with_dependencies():
    raw = copy.deepcopy(RAW)
    a = next(r for r in raw["interactions"] if r["id"] == "blink_roll_availability")
    b = next(r for r in raw["interactions"] if r["id"] == "ghost_dance_shroud_recovery")
    b["verification_questions"] = list(a["verification_questions"])
    b["parts"]["opening_stock"]["next"] = a["verification_questions"][0].upper() + "  "
    b["coverage"]["depends_on"] = ["blink_roll_availability"]
    row = next(q for q in eq.build(raw)["questions"] if "blink_roll_availability" in q["rule_ids"])
    assert row["rule_ids"] == ["blink_roll_availability", "ghost_dance_shroud_recovery"]
    assert "blink_roll_availability" in row["depends_on"] and row["merged"] >= 4


# --- evidence records --------------------------------------------------------------------------

E1 = dict(question_id="", source="E1", minutes=12, result="supports", summary="values read",
          patch="poe2_1.0", effect="BlinkPlayer", stat_set=536, level=20, quality=0, supports=[],
          stats=["blink_travel_distance"], units="decimetres", links=["https://poe2db.tw/us/Blink"])
E3 = dict(question_id="", source="E3", minutes=25, result="supports", summary="two rolls inside one cooldown",
          patch="poe2_1.0", link="https://example.invalid/video", timestamp_range="03:10-03:24", visible_loadout="Blink in both sets",
          action="two dodge inputs", predicted_event="second input rolls", competing_cause="cooldown recovery support",
          control="same fight without Blink", attempts=3, observed="second input produced a roll in 3 of 3")


def _for(queue, rule, **rec):
    qid = next(q["id"] for q in queue["questions"] if rule in q["rule_ids"])
    return {**rec, "question_id": qid}


def test_complete_records_pass_and_each_missing_field_is_named(queue):
    good = _for(queue, "blink_roll_availability", **E3)
    assert eq.validate_record(good, queue) == []
    for field in eq.SOURCES["E3"]["required"] + ("minutes", "summary"):
        broken = {k: v for k, v in good.items() if k != field}
        assert any(field in p for p in eq.validate_record(broken, queue)), field
    assert "source must be one of" in eq.validate_record({**good, "source": "E9"}, queue)[-1]
    assert any("result must be" in p for p in eq.validate_record({**good, "result": "probably"}, queue))
    assert any("not in the queue" in p for p in eq.validate_record({**good, "question_id": "q-none"}, queue))


def test_a_source_cannot_establish_what_it_cannot_show(queue):
    desc = _for(queue, "blink_roll_availability", **{**E3, "observed": "see description"})
    assert "a video description alone is not footage evidence" in eq.validate_record(desc, queue)
    orb_q = next(q for q in queue["questions"] if q["parts"] == ["orb_of_storms_cast_trigger/cast_trigger_frequency"])
    client_only = {**E1, "question_id": orb_q["id"]}
    assert any("cannot establish a frequency question" in p for p in eq.validate_record(client_only, queue))
    assert eq.validate_record({**client_only, "result": "inconclusive"}, queue) == [], "it may still be logged as a lead"


def test_summary_proposes_dispositions_counts_shared_sources_once_and_grants_nothing(queue):
    blink = _for(queue, "blink_roll_availability", **E3)
    same_clip = {**blink, "link": E3["link"] + "?t=190", "minutes": 5}
    ghost = _for(queue, "ghost_dance_shroud_recovery", **{**E3, "result": "inconclusive", "minutes": 40})
    flask = _for(queue, "recovery_flask_charge_income", **{**E3, "result": "contradicts", "link": "https://example.invalid/b"})
    bad = _for(queue, "blink_roll_availability", **{**E3, "timestamp_range": ""})
    out = eq.summarize(queue, [blink, same_clip, ghost, flask, bad])
    d = {tuple(v["rule_ids"]): v for v in out["dispositions"].values() if v["records"]}
    assert d[("blink_roll_availability",)]["state"].startswith("reviewed: propose supported")
    assert d[("blink_roll_availability",)]["independent_sources"] == 1 and d[("blink_roll_availability",)]["records"] == 2
    assert d[("ghost_dance_shroud_recovery",)]["state"] == "unresolved: keep excluded"
    assert d[("recovery_flask_charge_income",)]["state"].startswith("reviewed: propose disproved")
    assert all(v["favourable_credit"] == "excluded" for v in out["dispositions"].values()) and out["training_credit"] is False
    assert out["states"]["reviewed"] == 2 and out["states"]["unresolved"] == 1 and out["states"]["open"] == out["questions"] - 3
    assert out["by_source"]["E3"] == {"records": 4, "minutes": 95.0, "decisive": 3} and len(out["rejected_records"]) == 1
    both = eq.summarize(queue, [blink, {**blink, "result": "contradicts", "link": "https://example.invalid/c"}])
    assert next(v for v in both["dispositions"].values() if v["records"] == 2)["state"] == "conflicting: keep excluded"
    assert json.loads(DEFAULT_INTERACTIONS_PATH.read_text(encoding="utf-8")) == RAW, "the registry is never edited"


def test_cli_builds_the_same_queue(tmp_path, queue):
    out = tmp_path / "queue.json"
    done = subprocess.run([sys.executable, str(ROOT / "scripts/evidence_queue.py"), "build", "--out", str(out)],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert json.loads(out.read_text(encoding="utf-8")) == json.loads(json.dumps(queue))
    recs = tmp_path / "records.jsonl"
    recs.write_text(json.dumps(_for(queue, "blink_roll_availability", **{**E3, "attempts": 0})) + "\n", encoding="utf-8")
    bad = subprocess.run([sys.executable, str(ROOT / "scripts/evidence_queue.py"), "check", "--queue", str(out), str(recs)],
                         capture_output=True, text=True)
    assert bad.returncode == 1 and "attempts must be at least 1" in bad.stdout


# --- candidate stream --------------------------------------------------------------------------


def _obj(m, b, d, f):
    return dict(maps_per_hour=m, boss_kills_per_hour=b, deathless_map_rate=d, first_attempt_kill_rate=f)


def _stream():
    def ident(n, skill="Lightning Arrow"):
        return {"ascendancy": "Deadeye", "skill": skill, "tree": [1, 2, n], "set": 1}
    common = dict(seeds={"search": 7, "sim": 424242}, resources={"worker_seconds": 2.5, "pob_calls": 3})
    return [
        cs.row(0, ident(1), group="deadeye/la/softcore", proposal={"operator": "seed"}, objectives=_obj(20, 30, .98, .9),
               qualified=True, scalar=70.0, artifact_id="a1", manifest_id="m1", **common),
        cs.row(1, ident(2), group="deadeye/la/softcore", proposal={"operator": "mutate_tree", "parent": 0},
               objectives=_obj(26, 22, .97, .85), qualified=True, scalar=68.0, **common),
        cs.row(2, ident(3), group="deadeye/la/softcore", proposal={"operator": "mutate_tree", "parent": 0},
               objectives=_obj(18, 25, .95, .8), qualified=True, scalar=60.0, **common),
        cs.row(3, ident(4), group="deadeye/la/softcore", proposal={"operator": "swap_support", "parent": 1},
               objectives=None, qualified=False, rejection="verification_failed", **common),
        cs.row(4, ident(5, "Ice Shot"), group="deadeye/ice_shot/softcore", proposal={"operator": "seed"},
               objectives=_obj(15, 15, .9, .7), qualified=False, rejection="screen_below_threshold", scalar=38.0, **common),
    ]


def test_tiny_stream_is_saved_reconstructed_and_compared_deterministically(tmp_path):
    rows = _stream()
    path = tmp_path / "stream.jsonl"
    digest = cs.write(path, rows)
    again = cs.read(path, digest)
    assert again == json.loads(json.dumps(rows)), "identities, proposals, rejections, objectives, resources and seeds survive"
    first, second = cs.compare(again), cs.compare(cs.read(path, digest))
    assert first == second
    assert first["resources_equal"] and first["candidates"] == 5 and first["groups"] == 2
    la = first["per_group"]["deadeye/la/softcore"]
    assert la["a"] == [rows[0]["candidate_id"]]
    assert la["b"] == [rows[0]["candidate_id"], rows[1]["candidate_id"]], "the dominated third variant is dropped"
    assert first["a_winner_on_b_frontier"] == 2 and first["groups_with_extra_choice"] == 1 and first["empty_groups"] == 1
    replayed = cs.replay(again, cs.select_scalar)
    assert replayed["rejections"] == {"verification_failed": 1, "screen_below_threshold": 1}
    assert replayed["resources"] == {"worker_seconds": 12.5, "pob_calls": 15.0}
    assert cs.replay(list(reversed(again)), cs.select_frontier)["selected"] == cs.replay(again, cs.select_frontier)["selected"]


def test_stream_refuses_overwrite_tampering_gaps_and_incomplete_rows(tmp_path):
    rows = _stream()
    path = tmp_path / "stream.jsonl"
    digest = cs.write(path, rows)
    with pytest.raises(cs.StreamError, match="never rewritten"):
        cs.write(path, rows)
    with pytest.raises(cs.StreamError, match="digest"):
        cs.read(path, "0" * 64)
    lines = path.read_text(encoding="utf-8").splitlines()
    (tmp_path / "gap.jsonl").write_text("\n".join(lines[:2] + lines[3:]) + "\n", encoding="utf-8")
    with pytest.raises(cs.StreamError, match="gap, a duplicate or was reordered"):
        cs.read(tmp_path / "gap.jsonl")
    forged = json.loads(lines[0])
    forged["identity"]["tree"] = [9, 9, 9]
    (tmp_path / "forged.jsonl").write_text(json.dumps(forged) + "\n", encoding="utf-8")
    with pytest.raises(cs.StreamError, match="identity does not match"):
        cs.read(tmp_path / "forged.jsonl")
    ident = {"skill": "x"}
    kw = dict(group="g", proposal={}, seeds={}, resources={})
    with pytest.raises(cs.StreamError, match="needs its reason"):
        cs.row(0, ident, objectives=None, qualified=False, **kw)
    with pytest.raises(cs.StreamError, match="no rejection reason"):
        cs.row(0, ident, objectives=_obj(1, 1, 1, 1), qualified=True, rejection="x", **kw)
    with pytest.raises(cs.StreamError, match="every objective"):
        cs.row(0, ident, objectives={"maps_per_hour": 1.0}, qualified=True, **kw)
    with pytest.raises(cs.StreamError, match="finite"):
        cs.row(0, ident, objectives=_obj(float("nan"), 1, 1, 1), qualified=True, **kw)
    assert cs.candidate_id({"a": 1, "b": 2}) == cs.candidate_id({"b": 2, "a": 1}) != cs.candidate_id({"a": 1, "b": 3})
    assert digest == cs.write(tmp_path / "copy.jsonl", cs.read(path))


def test_the_queue_puts_questions_that_touch_more_good_builds_first():
    from poe2_engine import evidence_queue as eq
    rule = lambda i, name, q: dict(id=i, status="unverified_hypothesis", producer=dict(kind="skill", name=name),
                                   consumer=dict(kind="state", name="x"), verification_questions=[q], coverage=dict(priority=1))
    raw = dict(interactions=[rule("a_rare", "Rare Gem", "Is it rare?"), rule("b_common", "Common Gem|Other", "Is it common?")])
    build = lambda fit, *gems, nodes=(): dict(verified=True, fitness=fit, main_skill=gems[0], supports=list(gems[1:]), main_nodes=nodes)
    entries = [build(70, "Common Gem"), build(65, "Comet", "Common gem"), build(80, "Comet", nodes=[7]), build(10, "Rare Gem"),
               dict(build(90, "Rare Gem"), verified=False)]
    used = eq.exposure(raw, entries, {7: "Other"})
    assert used == {"a_rare": 0, "b_common": 3}
    queue = eq.rank(eq.build(raw), used)
    assert [q["rule_ids"][0] for q in queue["questions"]] == ["b_common", "a_rare"]
    text = eq.brief(raw, queue, "b_common", "C:/batch")
    assert queue["questions"][0]["id"] in text and "C:/batch/b_common.evidence.jsonl" in text and "timestamp_range" in text


def test_batch_status_names_missing_and_broken_evidence(tmp_path):
    from poe2_engine import evidence_queue as eq
    raw = dict(interactions=[dict(id="r", status="unverified_hypothesis", verification_questions=["One?", "Two?"])])
    queue = eq.build(raw)
    one, two = [q["id"] for q in queue["questions"]]
    (tmp_path / "r.json").write_text(json.dumps(dict(agent="x", rule_id="r", state="claimed", time="2026-12-22T00:00:00+00:00")))
    (tmp_path / "r.evidence.jsonl").write_text(json.dumps(dict(question_id=one, source="E1", minutes=3, result="supports", summary="s")))
    now = 1797897600 + 7200
    row = eq.batch_status(tmp_path, queue, now)["tickets"][0]
    assert row["unanswered"] == [two] and any("missing patch" in p for p in row["problems"]) and row["hours"] == 2.0
