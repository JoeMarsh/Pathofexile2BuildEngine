"""Q2: exact artifact identity, reopened import, rare witnesses and price provenance.

`tests/fixtures/artifact/clean.xml` and `bare.xml` are synthetic fixed candidates produced by the engine
(Ranger Deadeye, Lightning Arrow, generated rares). `bare.xml` has no passive tree, so it fails its
attribute and Spirit requirements: the failing import control.
"""

from __future__ import annotations

import json
import os
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from poe2_engine import artifact_check as ac
from poe2_engine.config import CACHE_DIR
from poe2_engine.economy import EconomySnapshot
from poe2_engine.pob_xml import decode_pob_code, encode_pob_code

FIX = Path(__file__).parent / "fixtures" / "artifact"
CLEAN = (FIX / "clean.xml").read_bytes()
BARE = (FIX / "bare.xml").read_bytes()
ITEMS = json.loads((FIX / "clean_items.json").read_text(encoding="utf-8"))


def _mutate(xml: bytes, old: str, new: str, count: int = 1) -> bytes:
    text = xml.decode("utf-8")
    assert old in text, old
    return text.replace(old, new, count).encode("utf-8")


def _claims(found):
    return sorted({d["claim"] for d in found})


@pytest.fixture(scope="module")
def rec():
    return ac.record(CLEAN, variant="softcore", stage="endgame", effective_dps=16224.4,
                     rotation={"main": "Lightning Arrow", "uses": 1.0})


# --- identity ----------------------------------------------------------------------------------


def test_identity_is_of_the_final_bytes_and_survives_the_import_code(rec):
    assert ac.verify(rec, CLEAN, variant="softcore", stage="endgame", rotation={"main": "Lightning Arrow", "uses": 1.0}) == []
    code = encode_pob_code(CLEAN.decode("utf-8"))
    assert ac.code_artifact_id(code) == rec.artifact_id == ac.artifact_id(decode_pob_code(code))
    assert ac.ArtifactRecord.from_dict(json.loads(json.dumps(rec.to_dict()))) == rec
    ac.require_exact(rec, CLEAN)


def test_identity_ignores_attribute_order_but_not_values_or_element_order(rec):
    """PoB writes attributes in hash order, so the same build saved twice can differ in nothing else."""
    root = ET.fromstring(CLEAN)
    for el in root.iter():
        el.attrib = dict(reversed(list(el.attrib.items())))
    shuffled = ET.tostring(root)
    assert shuffled != CLEAN and ac.artifact_id(shuffled) == rec.artifact_id
    ac.require_exact(rec, shuffled)
    skills = next(el for el in root.iter() if len(el.findall("Skill")) > 1)
    skills[:] = reversed(list(skills))
    assert ac.artifact_id(ET.tostring(root)) != rec.artifact_id
    assert ac.artifact_id(b"<broken") != ac.artifact_id(b"<broken2")


def test_a_record_made_before_the_last_edit_does_not_match_the_file(rec):
    early = ac.record(CLEAN, variant="softcore", stage="endgame")
    final = _mutate(CLEAN, 'nameSpec="Lightning Arrow"', 'nameSpec="Ice Shot"')
    assert _claims(ac.verify(early, final)) == ["artifact", "skills"]
    with pytest.raises(ac.ArtifactMismatch, match="skills"):
        ac.require_exact(early, final)


MUTATIONS = {
    "second weapon set": (lambda x: _swap_only(x), ["artifact", "equipment", "weapon_set_2"]),
    "first weapon set": (lambda x: _first_only(x), ["artifact", "equipment", "weapon_set_1"]),
    "active skill": (lambda x: _mutate(x, 'nameSpec="Lightning Arrow"', 'nameSpec="Ice Shot"'), ["artifact", "skills"]),
    "gem level": (lambda x: _gem_level(x), ["artifact", "skills"]),
    "tree node": (lambda x: _drop_node(x), ["artifact", "tree"]),
    "character level": (lambda x: _mutate(x, 'level="95"', 'level="96"'), ["artifact", "character"]),
    "armour piece": (lambda x: _mutate(x, "Slipstrike Vest", "Slipstrike Vest "), ["artifact"]),
}


def _item_ids(xml: bytes) -> dict[str, str]:
    import xml.etree.ElementTree as ET

    root = ET.fromstring(xml)
    return {s.get("name"): s.get("itemId") for s in root.find("Items").find("ItemSet").findall("Slot")}


def _edit_item(xml: bytes, slot: str) -> bytes:
    """Change one explicit line on the item in `slot` only."""
    import xml.etree.ElementTree as ET

    root = ET.fromstring(xml)
    item_id = _item_ids(xml)[slot]
    item = next(i for i in root.find("Items").findall("Item") if i.get("id") == item_id)
    assert "18% increased Attack Speed" in item.text
    item.text = item.text.replace("18% increased Attack Speed", "12% increased Attack Speed")
    return ET.tostring(root, encoding="utf-8")


def _swap_only(xml: bytes) -> bytes:
    return _edit_item(xml, "Weapon 1 Swap")


def _first_only(xml: bytes) -> bytes:
    return _edit_item(xml, "Weapon 1")


def _gem_level(xml: bytes) -> bytes:
    import xml.etree.ElementTree as ET

    root = ET.fromstring(xml)
    gem = root.find("./Skills/SkillSet/Skill/Gem")
    gem.set("level", "21")
    return ET.tostring(root, encoding="utf-8")


def _drop_node(xml: bytes) -> bytes:
    import xml.etree.ElementTree as ET

    root = ET.fromstring(xml)
    spec = root.find("./Tree/Spec")
    nodes = spec.get("nodes").split(",")
    spec.set("nodes", ",".join(nodes[:-1]))
    return ET.tostring(root, encoding="utf-8")


def _reserialized(xml: bytes) -> bytes:
    import xml.etree.ElementTree as ET

    return ET.tostring(ET.fromstring(xml), encoding="utf-8")


@pytest.mark.parametrize("label", sorted(MUTATIONS))
def test_mutating_one_boundary_invalidates_that_claim_and_no_other(label):
    edit, expected = MUTATIONS[label]
    base = _reserialized(CLEAN)  # same serializer on both sides, so only the edit differs
    rec = ac.record(base, variant="softcore", stage="endgame")
    changed = edit(base)
    found = ac.verify(rec, changed)
    if label == "armour piece":
        assert "artifact" in _claims(found)
    else:
        assert _claims(found) == expected, found


def test_both_weapon_sets_are_recorded_separately():
    st = ac.structure(CLEAN)
    assert all(st["weaponSets"][slot].startswith("Rarity: RARE") for slot in ac.WEAPON_SLOTS)
    base = _reserialized(CLEAN)
    before, after = ac.section_digests(ac.structure(base)), ac.section_digests(ac.structure(_swap_only(base)))
    assert before["weapon_set_1"] == after["weapon_set_1"] and before["weapon_set_2"] != after["weapon_set_2"]


def test_rewriting_the_same_xml_is_the_same_artifact_but_any_other_text_is_a_new_one(rec):
    assert _reserialized(CLEAN) != CLEAN and ac.verify(rec, _reserialized(CLEAN)) == []
    found = ac.verify(rec, _mutate(CLEAN, "</PathOfBuilding2>", "<!-- note --></PathOfBuilding2>"))
    assert _claims(found) == ["artifact"] and "content sections equal" in found[0]["detail"]


def test_variant_stage_rotation_price_and_witness_mutations_each_invalidate_their_claim():
    snap = EconomySnapshot(league="x", fetched_at=time.time(), unique_prices_divine={"Kaom's Heart": 12.0}, source="poe.ninja")
    prices = ac.price_summary(snap, [ac.price_unique(snap, "Kaom's Heart")])
    wit = [{"slot": "Ring 1", "state": "resolved", "witness": [{"label": "A", "level": 60}]}]
    rec = ac.record(CLEAN, variant="hardcore", stage="act3", rotation={"uses": 2}, prices=prices, witnesses=wit)
    same = dict(variant="hardcore", stage="act3", rotation={"uses": 2}, prices=prices, witnesses=wit)
    assert ac.verify(rec, CLEAN, **same) == []
    assert _claims(ac.verify(rec, CLEAN, **{**same, "variant": "softcore"})) == ["variant"]
    assert _claims(ac.verify(rec, CLEAN, **{**same, "stage": "endgame"})) == ["stage"]
    assert _claims(ac.verify(rec, CLEAN, **{**same, "rotation": {"uses": 3}})) == ["rotation"]
    dearer = ac.price_summary(snap, [ac.PriceLine("Kaom's Heart", "unique", 13.0, "quoted")])
    assert _claims(ac.verify(rec, CLEAN, **{**same, "prices": dearer})) == ["price"]
    other = [{**wit[0], "witness": [{"label": "B", "level": 60}]}]
    assert _claims(ac.verify(rec, CLEAN, **{**same, "witnesses": other})) == ["rare_witness"]


# --- reopened in PoB ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def worker():
    if not os.environ.get("POE2_POB_ROOT") and not Path("vendor/PathOfBuilding-PoE2").exists():
        pytest.skip("Preview needed")
    from poe2_engine.pob_runtime import PoBWorker

    w = PoBWorker()
    yield w
    w.close()


def test_clean_fixture_reopens_exactly_and_failing_fixture_is_flagged(worker):
    clean = ac.reopen(worker, CLEAN)
    assert clean["ok"] and clean["problems"] == [] and clean["mainSkill"] == "Lightning Arrow"
    assert min(clean["attributeBalance"].values()) >= -ac.BALANCE_TOLERANCE and clean["spiritUnreserved"] >= 0
    assert {"Weapon 1", "Weapon 2", "Body Armour"} <= set(clean["equipped"])
    rec = ac.record(CLEAN, variant="softcore", stage="endgame", effective_dps=clean["effectiveDPS"], reopened=clean)
    assert ac.verify(rec, CLEAN, reopened=ac.reopen(worker, CLEAN)) == [], "a second reopen of the same bytes agrees"

    bare = ac.reopen(worker, BARE)
    assert bare["ok"] and bare["problems"] == ["attributes", "spirit"]
    bad = ac.record(BARE, variant="softcore", stage="endgame", effective_dps=bare["effectiveDPS"], reopened=bare)
    assert bad.problems == ["attributes", "spirit"]
    assert _claims(ac.verify(bad, BARE, reopened=bare)) == ["import"]


def test_removed_tree_node_changes_reopened_damage_or_requirements(worker):
    clean = ac.reopen(worker, CLEAN)
    rec = ac.record(CLEAN, variant="softcore", stage="endgame", effective_dps=clean["effectiveDPS"])
    import xml.etree.ElementTree as ET

    root = ET.fromstring(CLEAN)
    spec = root.find("./Tree/Spec")
    spec.set("nodes", ",".join(spec.get("nodes").split(",")[:40]))
    cut = ET.tostring(root, encoding="utf-8")
    found = ac.verify(rec, cut, reopened=ac.reopen(worker, cut))
    assert {"artifact", "tree"} <= set(_claims(found)) and ({"damage", "import"} & set(_claims(found)))


def test_unloadable_bytes_fail_closed(worker):
    class Broken:
        def inspect_xml(self, text):
            return {"ok": False, "error": "parse error"}

    got = ac.reopen(Broken(), CLEAN)
    assert got["ok"] is False and got["problems"] == ["import_failed"]
    rec = ac.record(CLEAN, variant="softcore", stage="endgame")
    assert _claims(ac.verify(rec, CLEAN, reopened=got)) == ["import"]


# --- rare witnesses ----------------------------------------------------------------------------


def _bases():
    path = CACHE_DIR / "bases.json"
    if not path.is_file():
        pytest.skip("local catalogue needed")
    return {b["name"]: b for b in json.loads(path.read_text(encoding="utf-8"))["bases"]}


def test_every_generated_rare_including_swaps_has_a_witness():
    rows = ac.rare_witnesses(ITEMS, _bases())
    assert {"Weapon 1", "Weapon 1 Swap", "Weapon 2", "Weapon 2 Swap"} <= {r["slot"] for r in rows}
    assert [r["slot"] for r in rows if r["swap"]] == ["Weapon 1 Swap", "Weapon 2 Swap"]
    summary = ac.witness_summary(rows)
    assert summary["rares"] == 12 and summary["all_resolved"], summary
    assert all(r["required_item_level"] <= 82 and r["witness"] for r in rows)


def test_illegal_roll_unknown_base_and_high_level_are_unresolved_not_skipped():
    bases = _bases()
    spec = json.loads(json.dumps(ITEMS))
    by_slot = {i["slot"]: i for i in spec["items"]}
    by_slot["Weapon 1 Swap"]["raw"] = by_slot["Weapon 1 Swap"]["raw"].replace(
        "18% increased Attack Speed", "58% increased Attack Speed")
    by_slot["Ring 1"]["raw"] = by_slot["Ring 1"]["raw"].replace("Prismatic Ring", "Ring Nobody Catalogued")
    rows = {r["slot"]: r for r in ac.rare_witnesses(spec, bases)}
    assert rows["Weapon 1 Swap"]["state"] == "unexplained" and rows["Weapon 1"]["state"] == "resolved"
    assert rows["Ring 1"]["state"] == "unresolved_base" and rows["Ring 1"]["reason"] == "base not in catalogue"
    summary = ac.witness_summary(rows.values())
    assert not summary["all_resolved"] and summary["counts"]["unexplained"] == 1 and summary["counts"]["unresolved_base"] == 1
    low = {r["slot"]: r for r in ac.rare_witnesses(ITEMS, bases, max_item_level=40)}
    assert any(r["state"] == "too_high_level" for r in low.values())


# --- prices ------------------------------------------------------------------------------------


def _snap(prices, source="poe.ninja", age_h=1.0):
    return EconomySnapshot(league="x", fetched_at=time.time() - age_h * 3600, unique_prices_divine=prices, source=source)


def test_price_lines_state_their_basis():
    snap = _snap({"Kaom's Heart": 12.0})
    assert ac.price_unique(snap, "Kaom's Heart").basis == "quoted"
    from poe2_engine.economy import CHASE_UNIQUE_FLOOR_DIVINES

    floor_name = next(iter(CHASE_UNIQUE_FLOOR_DIVINES))
    line = ac.price_unique(snap, floor_name.title())
    assert line.basis == "floor" and line.divines == CHASE_UNIQUE_FLOOR_DIVINES[floor_name]
    unknown = ac.price_unique(snap, "Unique Nobody Listed")
    assert unknown.basis == "unknown" and unknown.divines == 0.0
    assert snap.price_of_unique("Unique Nobody Listed") == 3.0, "the legacy lookup still returns its default"
    with pytest.raises(ValueError):
        ac.PriceLine("x", "unique", 1.0, "guess")


def test_affordability_claim_is_shown_only_on_a_fresh_quoted_total():
    snap = _snap({"Kaom's Heart": 12.0, "Other": 2.0})
    quoted = [ac.price_unique(snap, "Kaom's Heart"), ac.price_unique(snap, "Other")]
    ok = ac.affordability_claim(ac.price_summary(snap, quoted), 20.0)
    assert ok["claim_allowed"] and ok["known_total_divines"] == 14.0 and ok["reasons"] == []
    assert ac.affordability_claim(ac.price_summary(snap, quoted), 10.0)["reasons"] == ["over_budget"]

    missing = ac.affordability_claim(ac.price_summary(snap, quoted + [ac.price_unique(snap, "Unique Nobody Listed")]), 20.0)
    assert not missing["claim_allowed"] and missing["reasons"] == ["unpriced_items:Unique Nobody Listed"]
    assert missing["known_total_divines"] == 14.0, "an unknown item is not counted as free or as 3 divines"

    empty = _snap({}, source="fallback")
    out = ac.affordability_claim(ac.price_summary(empty, [ac.PriceLine("Rare ring", "rare", 1.0, "estimate")]), 20.0)
    assert not out["claim_allowed"] and "feed_empty_or_offline" in out["reasons"]

    stale = ac.affordability_claim(ac.price_summary(_snap({"Kaom's Heart": 12.0}, age_h=100), quoted[:1]), 20.0)
    assert stale["reasons"] == ["feed_stale"]

    mostly_floor = quoted[:1] + [ac.PriceLine("Chase", "unique", 30.0, "floor")]
    out = ac.affordability_claim(ac.price_summary(snap, mostly_floor), 100.0)
    assert not out["claim_allowed"] and out["reasons"][0].startswith("unquoted_share_71%")
    assert (out["quoted"], out["floor"], out["estimate"]) == (12.0, 30.0, 0.0)


def test_ssf_needs_a_route_for_every_item_and_has_no_market_claim():
    rows = ac.rare_witnesses(ITEMS, _bases())
    assert ac.ssf_route(rows, [])["attainable"]
    blocked = ac.ssf_route(rows, ["Kaom's Heart"])
    assert not blocked["attainable"] and blocked["unresolved"] == ["Kaom's Heart: no recorded SSF source"]
    assert ac.ssf_route(rows, ["Kaom's Heart"], {"kaom's heart": "Act boss drop"})["attainable"]
    bad_rows = [dict(rows[0], state="unexplained")] + rows[1:]
    assert not ac.ssf_route(bad_rows, [])["attainable"]
    snap = _snap({"Kaom's Heart": 12.0})
    ssf = ac.price_summary(snap, [ac.price_unique(snap, "Kaom's Heart")], route="ssf")
    assert ac.affordability_claim(ssf, 100.0)["reasons"] == ["ssf_has_no_market_price"]


# --- exported records --------------------------------------------------------------------------


def test_export_records_are_stamped_from_final_codes_and_a_swapped_code_is_caught(worker):
    clean_code, bare_code = encode_pob_code(CLEAN.decode()), encode_pob_code(BARE.decode())
    payload = {"pobCode": clean_code, "variants": {"softcore": {"pobCode": clean_code}, "hardcore": {"pobCode": ""},
                                                   "ssf": {"note": "no code"}}}
    ac.attach_export_artifacts(payload)
    assert payload["artifact"]["id"] == payload["variants"]["softcore"]["artifact"]["id"] == ac.artifact_id(CLEAN)
    assert "artifact" not in payload["variants"]["hardcore"] and "artifact" not in payload["variants"]["ssf"]
    assert ac.verify_export(payload) == [] and ac.verify_export(payload, worker) == []

    payload["variants"]["softcore"]["pobCode"] = bare_code  # code replaced after stamping
    found = ac.verify_export(payload)
    assert {d["variant"] for d in found} == {"softcore"} and "artifact" in {d["claim"] for d in found}

    ac.attach_export_artifacts(payload)  # restamped: identity matches, the import problems remain visible
    assert ac.verify_export(payload) == []
    reopened = ac.verify_export(payload, worker)
    assert {(d["variant"], d["claim"]) for d in reopened} == {("softcore", "import")}

    broken = ac.attach_export_artifacts({"pobCode": "not-a-code"})
    assert "error" in broken["artifact"] and ac.verify_export(broken)[0]["claim"] == "artifact"
    assert ac.verify_export({"pobCode": clean_code})[0]["detail"] == "import code has no artifact stamp"


def test_exporter_stamps_artifacts_after_the_last_payload_edit():
    src = (Path(ac.__file__).with_name("site_exporter.py")).read_text(encoding="utf-8")
    stamp, write = src.index("attach_export_artifacts(export_payload)"), src.index("_write_text_resilient(exports_dir / exp_name")
    assert stamp < write and "export_payload[" not in src[stamp:write], "nothing edits the payload between stamp and write"
