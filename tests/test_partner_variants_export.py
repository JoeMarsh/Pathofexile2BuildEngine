"""Regression tests for MAP-Elites partner_elites tracking and 1b alternate-partner site export."""
from __future__ import annotations

import json
from pathlib import Path

from poe2_engine.artifact_check import attach_export_artifacts, verify_export
from poe2_engine.pob_xml import encode_pob_code
from poe2_engine.site_exporter import _collect_alt_partner_entries, _attach_evidence
from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive


def _make_entry(
    *,
    partner: str,
    fitness: float,
    playstyle: str = "hardcore",
    hc_pass: bool = True,
    one_button: bool = False,
    verified: bool = True,
    dps: float = 150_000.0,
) -> ArchiveEntry:
    return ArchiveEntry(
        archetype_key="Smith of Kitava::Shield Wall",
        class_id=4,
        class_name="Warrior",
        ascendancy_id=3,
        ascendancy_name="Smith of Kitava",
        main_skill="Shield Wall",
        supports=["Pure Brutality", "Close Combat II", "Heft"],
        spirit_gems=["Magma Barrier", "Berserk"],
        defense_profile="armour_life",
        offense_profile="hit_noncrit",
        main_nodes=[1, 2, 3],
        ascendancy_nodes=[9988],
        keystones=[],
        attribute_choices={},
        effective_dps=dps,
        total_ehp=360_000.0,
        pinnacle_kill_rate=1.0,
        pinnacle_ttk=100.0,
        map_survival_rate=1.0,
        maps_per_hour=10.5,
        mana_uptime=1.0,
        pob_score=62.0,
        sim_combined=72.0,
        sim_bosser=68.0,
        sim_mapper=60.0,
        sim_tank=97.0,
        fitness=fitness,
        behavior_cell="boss_fast|map_mid|tank_high",
        budget_tier="endgame",
        estimated_divines=65.5,
        playstyle=playstyle,
        one_button=one_button,
        combo_partner=partner,
        combo_mechanic="shatter_slam",
        verified=verified,
        hc_stress_passed=hc_pass,
    )


def test_partner_elites_roundtrip_and_legacy_load(tmp_path: Path) -> None:
    arch_path = tmp_path / "map_elites_endgame_hc.json"
    arch = MAPElitesArchive(arch_path)
    eq = _make_entry(partner="Earthquake", fitness=70.44, dps=193_826.0)
    su = _make_entry(partner="Sunder", fitness=68.34, dps=144_936.0)
    arch.record(eq)
    arch.record(su)
    arch.save()

    assert arch.archetypes["Smith of Kitava::Shield Wall"].combo_partner == "Earthquake"
    assert set(arch.partner_elites) == {
        "Smith of Kitava::Shield Wall::Earthquake",
        "Smith of Kitava::Shield Wall::Sunder",
    }

    reloaded = MAPElitesArchive(arch_path)
    assert reloaded.partner_elites["Smith of Kitava::Shield Wall::Sunder"].fitness == 68.34
    assert reloaded.partner_elites["Smith of Kitava::Shield Wall::Earthquake"].fitness == 70.44

    # Legacy archive JSON without partner_elites must still load cleanly.
    raw = json.loads(arch_path.read_text(encoding="utf-8"))
    raw.pop("partner_elites", None)
    legacy_path = tmp_path / "legacy.json"
    legacy_path.write_text(json.dumps(raw), encoding="utf-8")
    legacy = MAPElitesArchive(legacy_path)
    assert legacy.load_error is None
    assert legacy.partner_elites == {}


def test_collect_alt_partner_entries_filters_gap_hc_and_unverified(tmp_path: Path) -> None:
    hc_arch = MAPElitesArchive(tmp_path / "hc.json")
    sc_arch = MAPElitesArchive(tmp_path / "sc.json")

    hc_eq = _make_entry(partner="Earthquake", fitness=70.44, playstyle="hardcore", hc_pass=True)
    hc_su = _make_entry(partner="Sunder", fitness=68.34, playstyle="hardcore", hc_pass=True)
    hc_risky = _make_entry(partner="Rolling Slam", fitness=69.50, playstyle="hardcore", hc_pass=False)
    hc_far = _make_entry(partner="Boneshatter", fitness=60.00, playstyle="hardcore", hc_pass=True)
    hc_arch.record(hc_eq)
    hc_arch.record(hc_su)
    hc_arch.record(hc_risky)
    hc_arch.record(hc_far)

    sc_eq = _make_entry(partner="Earthquake", fitness=59.64, playstyle="softcore", hc_pass=False)
    sc_su = _make_entry(partner="Sunder", fitness=59.37, playstyle="softcore", hc_pass=False)
    sc_arch.record(sc_eq)
    sc_arch.record(sc_su)

    bid = "smith_of_kitava_shield_wall"
    unique_builds = {bid: (sc_eq, "endgame", "balanced", False)}
    alts = {bid: {"softcore": sc_eq, "hardcore": hc_eq}}

    selected = _collect_alt_partner_entries(unique_builds, alts, sc_arch, sc_arch, hc_arch)
    assert bid in selected
    by_role = {(role, pname): round(ent.fitness, 2) for role, pname, ent in selected[bid]}
    assert by_role == {
        ("softcore", "Sunder"): 59.37,
        ("hardcore", "Sunder"): 68.34,
    }

    # Tier-scoped isolation: a mid_game build must NEVER inherit endgame trade partner variants,
    # and different primary partners across SC (Sunder) vs HC (Earthquake) must keep both alternates.
    mid_arch = MAPElitesArchive(tmp_path / "mid.json")
    mid_eq = _make_entry(partner="Earthquake", fitness=56.75, playstyle="softcore", hc_pass=False)
    mid_eq.budget_tier = "mid_game"
    mid_arch.record(mid_eq)
    raw_archives = {
        ("endgame", "softcore", False): sc_arch,
        ("endgame", "hardcore", False): hc_arch,
        ("mid_game", "softcore", False): mid_arch,
    }
    unique_mixed = {
        bid: (sc_su, "endgame", "balanced", False),
        "mid_game_smith_of_kitava_shield_wall": (mid_eq, "mid_game", "balanced", False),
    }
    alts_mixed = {bid: {"softcore": sc_su, "hardcore": hc_eq}}
    sel_mixed = _collect_alt_partner_entries(
        unique_mixed, alts_mixed, sc_arch, sc_arch, hc_arch, raw_archives=raw_archives,
    )
    assert "mid_game_smith_of_kitava_shield_wall" not in sel_mixed
    assert {(role, pname): round(ent.fitness, 2) for role, pname, ent in sel_mixed[bid]} == {
        ("softcore", "Earthquake"): 59.64,
        ("hardcore", "Sunder"): 68.34,
    }


def test_partner_variant_artifacts_and_evidence() -> None:
    xml_a = "<PathOfBuilding><Build className='Warrior' level='95'/><Tree activeSpec='1'><Spec nodes='1,2'/></Tree><Items/><Skills/><Config/></PathOfBuilding>"
    xml_b = "<PathOfBuilding><Build className='Warrior' level='95'/><Tree activeSpec='1'><Spec nodes='1,2,3'/></Tree><Items/><Skills/><Config/></PathOfBuilding>"
    payload = {
        "id": "smith_of_kitava_shield_wall",
        "pobCode": encode_pob_code(xml_a),
        "variants": {"balanced": {"pobCode": encode_pob_code(xml_a)}, "hardcore": {"pobCode": encode_pob_code(xml_a)}},
        "partnerVariants": {"hardcore": {"Sunder": {"pobCode": encode_pob_code(xml_b)}}},
    }
    build = {"variantsSummary": {"balanced": {}, "hardcore": {}}}
    _attach_evidence(build, payload, {"status": "official", "rules": []}, "softcore")
    assert payload["partnerVariants"]["hardcore"]["Sunder"]["evidence"]["status"] == "official"

    attach_export_artifacts(payload)
    art = payload["partnerVariants"]["hardcore"]["Sunder"]["artifact"]
    assert art["variant"] == "partner:hardcore:Sunder"
    assert len(art["id"]) == 64
    assert verify_export(payload) == []
