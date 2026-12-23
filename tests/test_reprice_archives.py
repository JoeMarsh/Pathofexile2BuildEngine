"""Regression controls for offline archive repricing."""
import json
from types import SimpleNamespace as NS

import pytest

import reprice_archives as cli
from poe2_engine import archive_reprice as reprice, trainer
from poe2_engine.verifier import _missing_xml_allocations


def test_preview_drops_passives_before_saving_xml():
    gd = NS(nodes={1: {"isClassStart": True}, 2: {"type": "AscendClassStart"},
                   3: {"isFreeAllocate": True, "isGrantedPassive": True}})
    # Preview removed an obsolete connection to Greatsword. A second load
    # succeeds, so checking only the XML against itself would miss this.
    spec = {"nodes": [1, 2, 3, 58815, 37084, 10048, 24912, 81, 82, 83],
            "weaponSets": {"81": 1, "82": 2, "83": 3}}
    xml = """<PathOfBuilding><Tree activeSpec="2">
        <Spec nodes="58815,37084,10048,24912"/>
        <Spec nodes="58815,81,82,83"><WeaponSet1 nodes="81"/>
          <WeaponSet2 nodes="82"/><WeaponSet3 nodes="83"/></Spec>
        </Tree></PathOfBuilding>"""
    assert _missing_xml_allocations(gd, spec, xml) == {37084, 10048, 24912}
    # Accept an allocation retained by PoB (e.g. From Nothing) even if an
    # ordinary graph traversal cannot prove connectivity.
    retained = xml.replace("58815,81", "58815,37084,10048,24912,81")
    assert not _missing_xml_allocations(gd, spec, retained)
    assert _missing_xml_allocations(gd, spec, retained.replace('nodes="82"', 'nodes=""')) == {82}
    with pytest.raises(ValueError):
        _missing_xml_allocations(gd, spec, "<PathOfBuilding/>")


def test_reprice_cannot_restore_an_unverified_source_branch():
    gd = NS(nodes={})
    original = NS(main_nodes=[10, 11], ascendancy_nodes=[12], weapon_set1_nodes=[11],
                  weapon_set2_nodes=[13])
    spec = {"nodes": [10, 11, 12, 13], "weaponSets": {"11": 1, "13": 2}}
    reprice._require_saved_allocations(gd, original, spec)
    with pytest.raises(reprice.Rejected, match="archive_dropped_nodes:12"):
        reprice._require_saved_allocations(gd, original, dict(spec, nodes=[10, 11, 13]))
    with pytest.raises(reprice.Rejected, match="archive_dropped_nodes:11,13"):
        reprice._require_saved_allocations(gd, original, dict(spec, weaponSets={}))


def test_derived_one_button_keeps_only_the_actual_primary_tree(monkeypatch):
    row = NS(one_button=True, main_nodes=[10, 11], weapon_set1_nodes=[11], weapon_set2_nodes=[13])
    monkeypatch.setattr(reprice, "replace", lambda a, **kw: NS(**(vars(a) | kw)))
    assert reprice._single_set_source(row, False) is row
    single = reprice._single_set_source(row, True)
    assert single.main_nodes == [10, 11]
    assert single.weapon_set1_nodes == single.weapon_set2_nodes == []
    assert row.weapon_set1_nodes == [11] and row.weapon_set2_nodes == [13]
    row.one_button = False
    assert reprice._single_set_source(row, True) is row


def test_utility_swap_checks_reservation_without_claiming_clear_damage():
    from poe2_engine.pob_runtime import BuildStats

    calls = []
    stats = BuildStats.from_dict({})
    def evaluate(spec):
        calls.append(spec["mainSocketGroup"])
        return NS(ok=True, active_weapon_set=2, stats=stats)

    worker = NS(evaluate_spec=evaluate)
    spec = dict(mainSocketGroup=1, skills=[
        dict(set2=False, gems=[dict(name="Summon Spectre")]),
        dict(set2=True, gems=[dict(name="Grim Feast")]),
    ])
    assert reprice._set_two_clear(worker, spec) is None
    assert calls == [2] and spec["mainSocketGroup"] == 1
    stats.spirit_unreserved = -1
    with pytest.raises(reprice.Rejected, match="spirit_deficit"):
        reprice._set_two_clear(worker, spec)
    spec["skills"][1]["enabled"] = False
    with pytest.raises(reprice.Rejected, match="missing_weapon_set_2"):
        reprice._set_two_clear(worker, spec)


def test_training_reads_set_two_of_a_minion_build_as_the_archive_does():
    import inspect
    from poe2_engine.pob_runtime import BuildStats

    read = []
    def evaluate(spec):
        read.append((spec["mainSocketGroup"], spec["activeWeaponSet"]))
        return NS(ok=True, active_weapon_set=spec["activeWeaponSet"], stats=BuildStats.from_dict({}))
    worker, minion = NS(evaluate_spec=evaluate), NS(tags=["minion"])

    def refreshed(gem=minion, nodes=(13,), **main):
        spec = dict(mainSocketGroup=1, activeWeaponSet=1, skills=[
            dict(gems=[dict(name="Skeletal Reaver")], **main), dict(set2=True, gems=[dict(name="Despair")])])
        tree = NS(weapon_set2_nodes=list(nodes), ws2_evaluation="from the choice of the split")
        trainer._refresh_set_two(worker, gem, tree, spec)
        return tree.ws2_evaluation
    assert refreshed(set2=False) is None, "the army fights in set one, so set two only holds the curse"
    assert read[-1] == (1, 1), "the next reader finds the first set again"
    assert refreshed().active_weapon_set == 2
    assert refreshed(nodes=()) == refreshed(NS(tags=["attack"])) == "from the choice of the split"
    body = inspect.getsource(trainer._run_loadout)
    assert 0 < body.index("_refresh_set_two(") < body.index("encounter = price_encounter("), "before the maps are priced"


def test_canonical_identity_and_deduplication(tmp_path):
    entry = {"main_skill": "Sündér", "fitness": 12}
    file = tmp_path / "source.json"
    file.write_text(json.dumps({"cells": {"fast": entry}, "archetypes": {"hero": entry}}))
    uid = cli.canonical_id(entry)
    assert uid == cli.canonical_id(dict(reversed(list(entry.items()))))
    result = cli.read_inputs([file])
    assert list(result) == [uid]
    assert [origin[2] for origin in result[uid]["origins"]] == ["hero", "fast"]
    source = tmp_path / "entries.jsonl"
    source.write_text(json.dumps(result[uid]) + "\n")
    assert cli.read_inputs([source]) == result
    source.write_text(json.dumps(dict(result[uid], id="wrong")))
    with pytest.raises(ValueError, match="canonical id"):
        cli.read_inputs([source])


def test_resume_preserves_verified_records_and_recovers_partial_tail(tmp_path):
    rows = {"first": {}, "second": {}, "third": {}}
    pin = dict(seed=17, game="data")
    assert cli.resume(tmp_path, pin, rows)[0] == set()
    log = tmp_path / "results.jsonl"
    accepted = dict(id="first", entry={"verified": True}, status="accepted",
                    xml_roundtrip_checked=True, xml_roundtrip_ok=True)
    records = [accepted, dict(id="second", status="error"), dict(id="third", status="rejected")]
    data = b"".join(json.dumps(r).encode() + b"\n" for r in records)
    log.write_bytes(data + b'{"incomplete"')
    done, counts = cli.resume(tmp_path, pin, rows)
    assert done == set(rows) and counts["accepted"] == 1
    assert log.read_bytes() == data
    with pytest.raises(ValueError, match="seed"):
        cli.resume(tmp_path, dict(pin, seed=18), rows)
    assert cli.resume(tmp_path, pin, rows, retry_errors=True)[0] == {"first", "third"}
    assert cli.resume(tmp_path, pin, rows)[0] == {"first", "third"}
    with log.open("ab") as f:
        f.write(json.dumps(accepted).encode()+b"\n")
    with pytest.raises(ValueError, match="duplicate|Unexpected"):
        cli.resume(tmp_path, pin, rows)


@pytest.mark.parametrize("valid,checked,ok,reason", [
    (True, False, True, "missing_xml_roundtrip"),
    (True, True, False, "failed_xml_roundtrip"),
    (False, True, True, "unverified"),
])
def test_verification_fails_closed(valid, checked, ok, reason):
    report = NS(valid=valid, hard_violations=[], xml_roundtrip_checked=checked, xml_roundtrip_ok=ok)
    with pytest.raises(reprice.Rejected, match=reason):
        reprice._require_verified(report)


@pytest.mark.parametrize("payment, lift", [({"uses": 1}, None), ({}, 12.5)])
def test_a_paid_charge_source_has_no_percentage(monkeypatch, payment, lift):
    monkeypatch.setattr(reprice, "replace", lambda a, **kw: NS(to_dict=lambda: {}, **kw))
    monkeypatch.setattr(trainer, "_behavior_cell", lambda sim: "")
    monkeypatch.setattr(trainer, "preserve_verified_loadout", lambda *a: None)

    class Any:
        def __getattr__(self, name):
            return 1.0
    report = NS(charge_payment=payment, partner_lift_pct=12.5, witnessed_effective_dps=1.0, valid=True)
    entry = reprice._repriced_entry(NS(main_skill="Eviscerate"), report, NS(stats=Any()), {}, Any(),
                                    NS(active_clear_gem=None, eff_combo_mult=1.0),
                                    NS(pinnacle_boss=Any(), t15_map=Any(), hc_stress=None, combined_sim_score=1.0,
                                       bosser_sim_score=1.0, mapper_sim_score=1.0, tank_sim_score=1.0))
    assert entry.partner_lift_pct == lift


def test_empty_socket_choice_and_late_combo():
    report = NS(charge_payment=None)
    entry = NS(mark_herald_groups=None, combo_partner="")
    assert reprice._socket_choice(entry, report) is None
    entry.mark_herald_groups = []
    assert reprice._socket_choice(entry, report) == ("", "")
    entry.combo_partner = "Sunder"
    assert reprice._socket_choice(entry, report) is None
    entry.mark_herald_groups = [{"gems": [{"name": "Sniper's Mark"}]}]
    assert reprice._socket_choice(entry, report) == ("Sniper's Mark", "")
    report.charge_payment = {"period": 2}
    assert reprice._socket_choice(entry, report) is None


def test_shared_encounter_keeps_spatial_inputs_and_run_budget(monkeypatch):
    captured = []
    def simulate(boss, **kwargs):
        captured.append((boss, kwargs))
    monkeypatch.setattr(trainer, "simulate_build_suite", simulate)
    context = trainer.PricedEncounter(
        "boss", "map", "clear", "rare", .73, "rotation", "main", "hardcore", "endgame",
        "main_geo", "clear_geo", "partner_geo", ["option"])
    for seed, bosses, maps in [(1001, 10, 6), (50017, 24, 24), (1701, 4, 5)]:
        context.simulate(seed=seed, boss_runs=bosses, map_runs=maps)
        assert captured[-1] == ("boss", dict(
            seed=seed, boss_runs=bosses, map_runs=maps, rare_stats="rare", main_gem="main",
            map_evaluation="map", combo_rotation_mult=.73, clear_gem="clear", playstyle="hardcore",
            tier_name="endgame", main_geometry="main_geo", clear_geometry="clear_geo",
            partner_geometry="partner_geo", pack_clear_options=["option"]))
