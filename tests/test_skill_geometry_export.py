"""Tests for Phase 4.1 site-export `skillGeometry`, `combatSim`, and `catalog.json` gem `geo`."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from poe2_engine import site_exporter
from poe2_engine.config import CACHE_DIR
from poe2_engine.lifecycle_curve import build_combat_sim_bundle, build_skill_geometry_preview
from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive, archive_path_for_budget

REQUIRED_COMBAT_SIM_KEYS = {
    "mana",
    "manaSpend",
    "lifeSpend",
    "lifeLeech",
    "manaLeech",
    "esRegen",
    "esRecharge",
    "esDelay",
    "manaShield",
    "packDps",
    "aoeMod",
    "projectiles",
}

BENCHMARK_SKILLS = (
    "Comet",
    "Frost Wall",
    "Lightning Spear",
    "Explosive Grenade",
    "Leap Slam",
    "Tempest Flurry",
    "Ice Shot",
    "Sunder",
    "Stampede",
    "Shield Wall",
    "Shockwave Totem",
    "Skeletal Arsonist",
)


def _mk_stats(**overrides) -> BuildStats:
    base = dict(
        effective_dps=420_000.0,
        total_dps=420_000.0,
        combined_dps=420_000.0,
        full_dps=420_000.0,
        total_dot_dps=0.0,
        average_damage=140_000.0,
        speed=3.0,
        crit_chance=35.0,
        crit_multiplier=2.8,
        hit_chance=100.0,
        mana_cost=42.0,
        life=2800.0,
        energy_shield=1200.0,
        mana=1050.0,
        mana_unreserved=980.0,
        spirit=160.0,
        spirit_unreserved=10.0,
        total_ehp=35_000.0,
        phys_max_hit=8000.0,
        fire_max_hit=22_000.0,
        cold_max_hit=22_000.0,
        lightning_max_hit=22_000.0,
        chaos_max_hit=14_000.0,
        min_ele_max_hit=22_000.0,
        fire_res=75.0,
        cold_res=75.0,
        lightning_res=75.0,
        chaos_res=75.0,
        armour=4000.0,
        evasion=6000.0,
        block_chance=20.0,
        life_regen=120.0,
        mana_regen=85.0,
        es_regen=65.0,
        es_recharge_rate=310.0,
        es_recharge_delay=3.2,
        life_leech_rate=180.0,
        life_on_hit_rate=25.0,
        mana_leech_rate=60.0,
        mana_on_hit_rate=10.0,
        mind_over_matter_pct=30.0,
        area_of_effect_mod=1.44,
        projectile_count=3.0,
        move_speed_mod=1.25,
        str_val=150.0,
        dex_val=150.0,
        int_val=150.0,
        req_str=80.0,
        req_dex=80.0,
        req_int=80.0,
    )
    base.update(overrides)
    return BuildStats(**base)


def test_build_combat_sim_bundle_from_live_build_stats_and_dict():
    st = _mk_stats()
    bundle = build_combat_sim_bundle(st, paid_dps=380_000.0, pob_dps=420_000.0)
    assert set(bundle.keys()) == REQUIRED_COMBAT_SIM_KEYS
    assert bundle["mana"] == 980.0
    assert bundle["manaSpend"] == pytest.approx(126.0, abs=0.2)
    assert bundle["lifeSpend"] == 0.0
    assert bundle["lifeLeech"] == pytest.approx(205.0, abs=0.2)
    assert bundle["manaLeech"] == pytest.approx(70.0, abs=0.2)
    assert bundle["esRegen"] == 65.0
    assert bundle["esRecharge"] == 310.0
    assert bundle["esDelay"] == 3.2
    assert bundle["manaShield"] == pytest.approx(0.3, abs=0.001)
    assert bundle["packDps"] == 420_000.0
    assert bundle["aoeMod"] == pytest.approx(1.44, abs=0.001)
    assert bundle["projectiles"] == 3

    # Blood Magic zeroes manaSpend and routes cost into lifeSpend
    st_bm = _mk_stats(blood_magic=True, mana_cost=50.0, speed=2.0)
    bm_bundle = build_combat_sim_bundle(st_bm, paid_dps=250_000.0, pob_dps=250_000.0)
    assert bm_bundle["manaSpend"] == 0.0
    assert bm_bundle["lifeSpend"] == pytest.approx(100.0, abs=0.2)

    # Standalone partner pack-clear selection overrides packDps with witnessed partner DPS (matching sim.py mode="partner")
    sim_rep = SimpleNamespace(
        t15_map=SimpleNamespace(selected_pack_mode="partner", selected_pack_skill="Sunder")
    )
    witnesses = [GroupWitness(2, "Combo", "Sunder", own_dps=515_000.0, speed=1.2)]
    pack_bundle = build_combat_sim_bundle(st, sim_report=sim_rep, group_witnesses=witnesses, paid_dps=380_000.0)
    assert pack_bundle["packDps"] == 515_000.0

    # Dict fallback (cached ev_stats) produces identical schema
    cached_dict = {
        "mana": 900.0,
        "mana_spend": 84.5,
        "life_spend": 12.0,
        "life_leech": 90.0,
        "life_on_hit": 10.0,
        "mana_leech": 40.0,
        "es_regen": 55.0,
        "es_recharge": 240.0,
        "es_delay": 3.5,
        "mana_shield": 0.15,
        "aoe_mod": 1.2,
        "projectiles": 2,
    }
    dict_bundle = build_combat_sim_bundle(cached_dict, paid_dps=300_000.0, pob_dps=340_000.0)
    assert set(dict_bundle.keys()) == REQUIRED_COMBAT_SIM_KEYS
    assert dict_bundle["mana"] == 900.0
    assert dict_bundle["manaSpend"] == 84.5
    assert dict_bundle["lifeLeech"] == 100.0
    assert dict_bundle["manaShield"] == 0.15
    assert dict_bundle["packDps"] == 340_000.0
    assert dict_bundle["aoeMod"] == 1.2
    assert dict_bundle["projectiles"] == 2


def test_benchmark_skill_geometry_preview_byte_budgets_and_partner_nesting():
    st = _mk_stats(area_of_effect_mod=1.25, projectile_count=1.0, speed=2.5)
    solo_sizes: list[int] = []
    for skill in BENCHMARK_SKILLS:
        proj_override = 2 if skill in ("Ice Shot", "Explosive Grenade", "Lightning Spear") else None
        preview = build_skill_geometry_preview(
            skill,
            eval_stats=st,
            projectiles=proj_override,
            summon_count=6 if skill in ("Shockwave Totem", "Skeletal Arsonist") else 1,
        )
        assert preview is not None, f"Missing preview for {skill}"
        raw = json.dumps(preview, separators=(",", ":"))
        solo_sizes.append(len(raw))
        assert len(raw) <= 290, f"{skill} solo skillGeometry exceeded compact budget: {len(raw)} B ({raw})"
        assert preview["archetype"]
        assert preview["element"]
        assert preview["weapon"]
        # Null/false/empty values must be omitted
        for k, v in preview.items():
            assert v not in (None, False, ""), f"{skill}.{k} had default/empty value {v!r}"
    assert sum(solo_sizes) / len(solo_sizes) <= 230, f"Avg solo size too large: {sum(solo_sizes)/len(solo_sizes):.1f} B"

    # Non-summon skills must never emit summonCount even if summon_count is passed
    ice_prev = build_skill_geometry_preview("Ice Shot", eval_stats=st, summon_count=3)
    assert ice_prev is not None and "summonCount" not in ice_prev
    # Summon skills emit their solved summonCount
    skel_prev = build_skill_geometry_preview("Skeletal Arsonist", eval_stats=st, summon_count=8)
    assert skel_prev is not None and skel_prev["summonCount"] == 8

    # Partner nesting on Shield Wall + Sunder stays compact (~300-360 B)
    sw_witnesses = [GroupWitness(2, "Combo", "Sunder", speed=1.32, area_of_effect_mod=1.25)]
    sw_combo = build_skill_geometry_preview(
        "Shield Wall",
        eval_stats=_mk_stats(area_of_effect_mod=1.25, speed=1.45, equipped_weapon1_type="Two Hand Mace"),
        group_witnesses=sw_witnesses,
        combo_partner="Sunder",
        combo_mechanic="wall_shatter",
        one_button=False,
    )
    assert sw_combo is not None
    assert sw_combo["archetype"] == "wall_arc"
    assert sw_combo["partner"]["name"] == "Sunder"
    assert sw_combo["partner"]["mech"] == "wall_shatter"
    assert sw_combo["partner"]["archetype"] == "fissure_line"
    assert sw_combo["partner"]["cascadeSteps"] == 5
    sw_bytes = len(json.dumps(sw_combo, separators=(",", ":")))
    assert 220 <= sw_bytes <= 420, f"Shield Wall + Sunder size out of expected range: {sw_bytes} B"

    # 1-button mode omits partner
    sw_1b = build_skill_geometry_preview(
        "Shield Wall",
        eval_stats=st,
        combo_partner="Sunder",
        combo_mechanic="wall_shatter",
        one_button=True,
    )
    assert sw_1b is not None and "partner" not in sw_1b


def test_partner_no_main_eval_stats_bleed_and_variant_aoe_override():
    # Defect #1 regression: when partner_gw is None, main skill's area_radius/speed/cold_dps must NOT bleed into partner
    enriched_main_stats = {
        "area_radius": 40.0,
        "speed": 1.45,
        "cold_dps": 500_000.0,
        "skill_cooldown": 3.0,
        "skill_duration": 8.0,
        "move_speed_pct": 25.0,
    }
    sw_cached = build_skill_geometry_preview(
        "Shield Wall",
        eval_stats=enriched_main_stats,
        group_witnesses=None,
        combo_partner="Sunder",
        combo_mechanic="wall_shatter",
        weapon_type="Two Hand Mace",
        one_button=False,
    )
    assert sw_cached is not None
    partner = sw_cached["partner"]
    assert partner["name"] == "Sunder"
    assert partner["element"] == "physical"
    assert partner["radiusM"] < 2.0  # Sunder's own base wave radius (~0.9m), NOT Shield Wall's 4.0m
    assert partner["attackRate"] != 1.45  # Must not inherit Shield Wall's speed

    # Defect #2 regression: explicit variant aoe_mod override must not be shadowed by cached ev_stats["area_radius"]
    comet_base_stats = {
        "aoe_mod": 0.51,
        "area_radius": 19.0,  # 1.9m from Concentrated Area SC variant
        "cold_dps": 800_000.0,
        "speed": 0.77,
    }
    comet_hc = build_skill_geometry_preview(
        "Comet",
        eval_stats=comet_base_stats,
        aoe_mod=1.44,
        speed=0.75,
    )
    assert comet_hc is not None
    assert comet_hc["aoeMod"] == pytest.approx(1.44, abs=0.01)
    assert comet_hc["baseRadiusM"] == pytest.approx(2.8, abs=0.05)
    assert comet_hc["radiusM"] == pytest.approx(3.3, abs=0.05)  # calc_poe2_radius_m(2.8, 1.44) == 3.3m, NOT 1.9m!

    # Same protection when eval_stats is a BuildStats object with area_radius set
    comet_st = _mk_stats(area_of_effect_mod=0.51, area_radius=19.0, cold_dps=800_000.0, speed=0.77)
    comet_st_hc = build_skill_geometry_preview("Comet", eval_stats=comet_st, aoe_mod=1.44)
    assert comet_st_hc is not None
    assert comet_st_hc["radiusM"] == pytest.approx(3.3, abs=0.05)


def _copy_static_cache_files(dst_cache: Path) -> None:
    dst_cache.mkdir(parents=True, exist_ok=True)
    src_cache = CACHE_DIR if (CACHE_DIR / "gems.json").exists() else Path(r"G:\Pathofexile2BuildEngine\data\cache")
    for fname in ("bases.json", "beasts_spectres.json", "constants.json", "gems.json", "tree.json", "uniques.json"):
        src = src_cache / fname
        if src.exists():
            shutil.copyfile(src, dst_cache / fname)


def test_export_static_site_emits_skill_geometry_combat_sim_and_catalog_geo(tmp_path, monkeypatch):
    cache_dir = tmp_path / "cache"
    out_dir = tmp_path / "site"
    _copy_static_cache_files(cache_dir)

    # Avoid network calls, live PoB worker spawning, loadout search, and heavy WASM packaging during unit test
    monkeypatch.setattr(site_exporter, "fetch_poe2_trade_leagues", lambda: ["Standard"])
    monkeypatch.setattr(site_exporter, "_fresh_site_evaluation", lambda rec, sig: isinstance(rec, dict) and bool(rec.get("variants")))
    import poe2_engine.loadout_catalog as lc
    import poe2_engine.wasm_packager as wp

    monkeypatch.setattr(lc, "enrich_loadouts", lambda *args, **kwargs: 0)
    monkeypatch.setattr(wp, "build_wasm_bundles", lambda out_dir, cache_dir: {"ok": True})

    # Create a tiny synthetic 4-build archive (solo, sky_drop, wall_shatter combo, unearned freeze combo)
    from poe2_engine.data_extractor import load_game_data

    gd = load_game_data(cache_dir, auto_extract=False)
    arch = MAPElitesArchive(path=archive_path_for_budget("endgame", cache_dir, one_button=False, playstyle="softcore"))

    def _mk_entry(class_name: str, ascendancy_name: str, main_skill: str, **kw) -> ArchiveEntry:
        cls_obj = gd.classes_by_name[class_name]
        asc_obj = gd.find_ascendancy(cls_obj, ascendancy_name)
        base = {
            "archetype_key": f"{ascendancy_name}::{main_skill}",
            "behavior_cell": "0_0",
            "class_id": cls_obj.id,
            "class_name": cls_obj.name,
            "ascendancy_id": asc_obj.id,
            "ascendancy_name": asc_obj.name,
            "main_skill": main_skill,
            "supports": [],
            "spirit_gems": [],
            "main_nodes": [],
            "ascendancy_nodes": [],
            "attribute_choices": {},
            "budget_tier": "endgame",
            "estimated_divines": 15.0,
            "fitness": 80.0,
            "pob_score": 80.0,
            "sim_combined": 80.0,
            "sim_bosser": 80.0,
            "sim_mapper": 80.0,
            "sim_tank": 80.0,
            "effective_dps": 500_000.0,
            "total_ehp": 30_000.0,
            "pinnacle_kill_rate": 1.0,
            "pinnacle_ttk": 9.0,
            "maps_per_hour": 20.0,
            "map_survival_rate": 0.98,
            "mana_uptime": 0.98,
            "offense_profile": "hit_crit",
            "defense_profile": "life_armour",
            "character_level": 95,
            "verified": True,
            "verification_violations": [],
        }
        base.update(kw)
        return ArchiveEntry.from_dict(base)

    entries = [
        _mk_entry(
            "Ranger",
            "Deadeye",
            "Ice Shot",
            supports=["Rapid Attacks II", "Elemental Armament II"],
            fitness=78.5,
            effective_dps=410_000.0,
            total_ehp=24_000.0,
            pinnacle_ttk=11.0,
            maps_per_hour=22.0,
            offense_profile="elemental_hit",
            defense_profile="evasion_es",
        ),
        _mk_entry(
            "Sorceress",
            "Stormweaver",
            "Comet",
            supports=["Concentrated Area", "Considered Casting"],
            fitness=82.1,
            effective_dps=780_000.0,
            total_ehp=21_000.0,
            pinnacle_ttk=7.5,
            maps_per_hour=18.5,
            defense_profile="es_ci",
        ),
        _mk_entry(
            "Warrior",
            "Smith of Kitava",
            "Shield Wall",
            supports=["Brutality II", "Heavy Swing"],
            fitness=85.0,
            effective_dps=920_000.0,
            total_ehp=42_000.0,
            pinnacle_ttk=6.8,
            maps_per_hour=21.5,
            combo_partner="Sunder",
            combo_mechanic="wall_shatter",
        ),
        _mk_entry(
            "Ranger",
            "Deadeye",
            "Snipe",
            supports=["Brutality II"],
            fitness=70.0,
            effective_dps=500_000.0,
            total_ehp=20_000.0,
            pinnacle_ttk=10.0,
            maps_per_hour=15.0,
            defense_profile="evasion_es",
            combo_partner="Escape Shot",
            combo_mechanic="freeze",
        ),
    ]
    for e in entries:
        arch.archetypes[e.archetype_key] = e
    arch.save()

    # Seed site_eval_cache.json for Shield Wall (SC=Sunder, HC=Earthquake) and Snipe (unearned freeze)
    def _mk_cached_variant(dps: float, speed: float, groups: list[dict], evidence: dict, combat_sim: dict | None = None):
        v = {
            "dps": dps,
            "pobDps": dps * 1.1,
            "ehp": 40_000.0,
            "physMaxHit": 9000.0,
            "eleMaxHit": 22_000.0,
            "chaosMaxHit": 14_000.0,
            "life": 3100.0,
            "es": 500.0,
            "fireRes": 75.0,
            "coldRes": 75.0,
            "lightningRes": 75.0,
            "chaosRes": 75.0,
            "evadePct": 0.0,
            "blockPct": 45.0,
            "deflectPct": 0.0,
            "critChance": 15.0,
            "critMult": 2.2,
            "speed": speed,
            "moveSpeedPct": 25.0,
            "lifeRegen": 150.0,
            "manaRegen": 65.0,
            "spirit": 140.0,
            "spiritUnreserved": 10.0,
            "bossKillPct": 100.0,
            "bossTtk": 7.0,
            "oneShotDeaths": 0,
            "mapsPerHour": 20.0,
            "mapSurvivalPct": 99.0,
            "manaPct": 95.0,
            "score": 80.0,
            "pobCode": "dummy-pob-code",
            "skillGroups": groups,
            "mainNodes": [],
            "ascNodes": [],
            "mechanicEvidence": evidence,
        }
        if combat_sim is not None:
            v["combatSim"] = combat_sim
        return v

    sc_sw_groups = [
        {"role": "main", "gems": [{"n": "Shield Wall", "l": 20, "q": 20}]},
        {"role": "combo", "gems": [{"n": "Sunder", "l": 20, "q": 20}]},
    ]
    hc_sw_groups = [
        {"role": "main", "gems": [{"n": "Shield Wall", "l": 20, "q": 20}]},
        {"role": "combo", "gems": [{"n": "Earthquake", "l": 20, "q": 20}]},
    ]
    snipe_groups = [
        {"role": "main", "gems": [{"n": "Snipe", "l": 20, "q": 20}]},
        {"role": "combo", "gems": [{"n": "Escape Shot", "l": 20, "q": 20}]},
    ]
    sw_sc_cs = {
        "mana": 680.0,
        "manaSpend": 95.0,
        "lifeSpend": 0.0,
        "lifeLeech": 140.0,
        "manaLeech": 55.0,
        "esRegen": 0.0,
        "esRecharge": 80.0,
        "esDelay": 4.0,
        "manaShield": 0.0,
        "packDps": 640_000.0,
        "aoeMod": 1.35,
        "projectiles": 1,
    }
    sw_hc_cs = {**sw_sc_cs, "aoeMod": 1.15, "packDps": 390_000.0}
    eval_cache = {
        "smith_of_kitava_shield_wall": {
            "sig": "cached-test",
            "pob_verified": True,
            "stats": {
                "effective_dps": 920_000.0,
                "pob_configured_dps": 980_000.0,
                "total_ehp": 42_000.0,
                "phys_max_hit": 9000.0,
                "ele_max_hit": 22_000.0,
                "chaos_max_hit": 14_000.0,
                "life": 3100.0,
                "es": 500.0,
                "mana": 680.0,
                "mana_unreserved": 680.0,
                "mana_spend": 95.0,
                "life_spend": 0.0,
                "life_leech": 140.0,
                "mana_leech": 55.0,
                "es_regen": 0.0,
                "es_recharge": 80.0,
                "es_delay": 4.0,
                "mana_shield": 0.0,
                "aoe_mod": 1.35,
                "area_radius": 40.0,
                "cold_dps": 500_000.0,
                "projectiles": 1,
                "spirit": 140.0,
                "spirit_unreserved": 10.0,
                "evade_pct": 0.0,
                "block_pct": 45.0,
                "deflect_pct": 0.0,
                "fire_res": 75.0,
                "cold_res": 75.0,
                "lightning_res": 75.0,
                "chaos_res": 75.0,
                "crit_chance": 15.0,
                "crit_mult": 2.2,
                "speed": 1.45,
                "move_speed_pct": 25.0,
                "life_regen": 150.0,
                "mana_regen": 65.0,
            },
            "pob_code": "dummy-pob-code",
            "variants": {
                "balanced": _mk_cached_variant(920_000.0, 1.45, sc_sw_groups, {"shock": False}, sw_sc_cs),
                "softcore": _mk_cached_variant(920_000.0, 1.45, sc_sw_groups, {"shock": False}, sw_sc_cs),
                "hardcore": _mk_cached_variant(410_000.0, 1.15, hc_sw_groups, {"shock": False}, sw_hc_cs),
            },
            "lifecycle": {},
        },
        "deadeye_snipe": {
            "sig": "cached-test",
            "pob_verified": True,
            "stats": {
                "effective_dps": 500_000.0,
                "pob_configured_dps": 520_000.0,
                "total_ehp": 20_000.0,
                "phys_max_hit": 6000.0,
                "ele_max_hit": 16_000.0,
                "chaos_max_hit": 10_000.0,
                "life": 2200.0,
                "es": 800.0,
                "mana": 800.0,
                "mana_spend": 60.0,
                "life_spend": 0.0,
                "life_leech": 50.0,
                "mana_leech": 20.0,
                "es_regen": 10.0,
                "es_recharge": 160.0,
                "es_delay": 4.0,
                "mana_shield": 0.08,
                "aoe_mod": 1.0,
                "projectiles": 1,
                "spirit": 100.0,
                "spirit_unreserved": 10.0,
                "evade_pct": 65.0,
                "block_pct": 0.0,
                "deflect_pct": 0.0,
                "fire_res": 75.0,
                "cold_res": 75.0,
                "lightning_res": 75.0,
                "chaos_res": 75.0,
                "crit_chance": 40.0,
                "crit_mult": 3.0,
                "speed": 1.2,
                "move_speed_pct": 30.0,
                "life_regen": 20.0,
                "mana_regen": 70.0,
            },
            "pob_code": "dummy-pob-code",
            "variants": {
                "balanced": _mk_cached_variant(
                    500_000.0,
                    1.2,
                    snipe_groups,
                    {"freeze": False, "consumesFreeze": True, "freezeSource": "Escape Shot", "shock": False},
                ),
                "softcore": _mk_cached_variant(
                    500_000.0,
                    1.2,
                    snipe_groups,
                    {"freeze": False, "consumesFreeze": True, "freezeSource": "Escape Shot", "shock": False},
                ),
                "hardcore": _mk_cached_variant(
                    450_000.0,
                    1.2,
                    snipe_groups,
                    {"freeze": False, "consumesFreeze": True, "freezeSource": "Escape Shot", "shock": False},
                ),
            },
            "lifecycle": {},
        },
        "deadeye_ice_shot": {
            "sig": "cached-test",
            "pob_verified": True,
            "stats": {
                "effective_dps": 410_000.0,
                "pob_configured_dps": 495_000.0,
                "total_ehp": 24_000.0,
                "phys_max_hit": 6500.0,
                "ele_max_hit": 18_000.0,
                "chaos_max_hit": 11_000.0,
                "life": 2400.0,
                "es": 0.0,
                "mana": 1056.0,
                "mana_spend": 144.8,
                "life_spend": 0.0,
                "life_leech": 0.0,
                "mana_leech": 2.0,
                "es_regen": 0.0,
                "es_recharge": 0.0,
                "es_delay": 4.0,
                "mana_shield": 0.08,
                "aoe_mod": 1.0,
                "projectiles": 2,
                "spirit": 120.0,
                "spirit_unreserved": 10.0,
                "evade_pct": 67.0,
                "block_pct": 0.0,
                "deflect_pct": 0.0,
                "fire_res": 75.0,
                "cold_res": 75.0,
                "lightning_res": 75.0,
                "chaos_res": 75.0,
                "crit_chance": 35.0,
                "crit_mult": 2.8,
                "speed": 3.08,
                "move_speed_pct": 30.0,
                "life_regen": 0.0,
                "mana_regen": 71.8,
            },
            "pob_code": "dummy-pob-code",
            "variants": {
                "balanced": _mk_cached_variant(410_000.0, 3.08, [{"role": "main", "gems": [{"n": "Ice Shot", "l": 20, "q": 20}]}], {"shock": False}),
                "softcore": _mk_cached_variant(410_000.0, 3.08, [{"role": "main", "gems": [{"n": "Ice Shot", "l": 20, "q": 20}]}], {"shock": False}),
                "hardcore": _mk_cached_variant(360_000.0, 2.9, [{"role": "main", "gems": [{"n": "Ice Shot", "l": 20, "q": 20}]}], {"shock": False}),
            },
            "lifecycle": {},
        },
        "stormweaver_comet": {
            "sig": "cached-test",
            "pob_verified": True,
            "stats": {
                "effective_dps": 780_000.0,
                "pob_configured_dps": 832_000.0,
                "total_ehp": 21_000.0,
                "phys_max_hit": 7000.0,
                "ele_max_hit": 19_000.0,
                "chaos_max_hit": 21_000.0,
                "life": 1.0,
                "es": 5800.0,
                "mana": 1600.0,
                "mana_spend": 262.2,
                "life_spend": 0.0,
                "life_leech": 0.0,
                "mana_leech": 0.0,
                "es_regen": 120.0,
                "es_recharge": 507.4,
                "es_delay": 3.2,
                "mana_shield": 0.0,
                "aoe_mod": 0.51,
                "area_radius": 19.0,
                "cold_dps": 800_000.0,
                "projectiles": 1,
                "spirit": 100.0,
                "spirit_unreserved": 10.0,
                "evade_pct": 0.0,
                "block_pct": 0.0,
                "deflect_pct": 0.0,
                "fire_res": 75.0,
                "cold_res": 75.0,
                "lightning_res": 75.0,
                "chaos_res": 100.0,
                "crit_chance": 45.0,
                "crit_mult": 3.2,
                "speed": 0.77,
                "move_speed_pct": 25.0,
                "life_regen": 0.0,
                "mana_regen": 306.9,
            },
            "pob_code": "dummy-pob-code",
            "variants": {
                "balanced": _mk_cached_variant(780_000.0, 0.77, [{"role": "main", "gems": [{"n": "Comet", "l": 20, "q": 20}]}], {"shock": False}),
                "softcore": _mk_cached_variant(780_000.0, 0.77, [{"role": "main", "gems": [{"n": "Comet", "l": 20, "q": 20}]}], {"shock": False}),
                "hardcore": _mk_cached_variant(
                    620_000.0,
                    0.75,
                    [{"role": "main", "gems": [{"n": "Comet", "l": 20, "q": 20}]}],
                    {"shock": False},
                    {
                        "mana": 1600.0,
                        "manaSpend": 220.0,
                        "lifeSpend": 0.0,
                        "lifeLeech": 0.0,
                        "manaLeech": 0.0,
                        "esRegen": 150.0,
                        "esRecharge": 540.0,
                        "esDelay": 3.2,
                        "manaShield": 0.0,
                        "packDps": 680_000.0,
                        "aoeMod": 1.44,
                        "projectiles": 1,
                    },
                ),
            },
            "lifecycle": {},
        },
    }
    # Also seed 1b_ aliases for 1-button-eligible builds
    for base_k in ("deadeye_ice_shot", "stormweaver_comet", "smith_of_kitava_shield_wall", "deadeye_snipe"):
        eval_cache[f"1b_{base_k}"] = json.loads(json.dumps(eval_cache[base_k]))
    (cache_dir / "site_eval_cache.json").write_text(json.dumps(eval_cache), encoding="utf-8")

    res = site_exporter.export_static_site(
        out_dir=out_dir,
        cache_dir=cache_dir,
        enrich_pob=False,
        workers=1,
        loadout_depth=0,
    )
    assert res["ok"] is True
    assert res["exported_builds"] >= 4

    data_dir = out_dir / "data"
    builds_index = json.loads((data_dir / "builds_index.json").read_text(encoding="utf-8"))
    catalog = json.loads((data_dir / "catalog.json").read_text(encoding="utf-8"))

    # 1. builds_index.json: compact skillGeometry on every build, NOT duplicated in variantsSummary
    for bid, row in builds_index["builds"].items():
        geo = row.get("skillGeometry")
        assert isinstance(geo, dict), f"Missing skillGeometry on builds_index[{bid}]"
        raw_geo = json.dumps(geo, separators=(",", ":"))
        limit = 420 if "partner" in geo else 280
        assert len(raw_geo) <= limit, f"{bid} skillGeometry too large: {len(raw_geo)} B ({raw_geo})"
        for ps_k, vs in (row.get("variantsSummary") or {}).items():
            assert "skillGeometry" not in vs, f"Do not duplicate skillGeometry inside variantsSummary.{ps_k}"
            assert "combatSim" not in vs, f"Do not duplicate combatSim inside variantsSummary.{ps_k}"

    # Ice Shot solo & Comet sky_drop
    assert builds_index["builds"]["deadeye_ice_shot"]["skillGeometry"]["archetype"] == "straight_projectile"
    comet_geo = builds_index["builds"]["stormweaver_comet"]["skillGeometry"]
    assert comet_geo["archetype"] == "sky_drop"
    assert comet_geo["fallDelayS"] == pytest.approx(0.55, abs=0.05)

    # Shield Wall combo has nested Sunder partner in builds_index, and SC vs HC partners in exports/{id}.json
    sw_row_geo = builds_index["builds"]["smith_of_kitava_shield_wall"]["skillGeometry"]
    assert sw_row_geo["archetype"] == "wall_arc"
    assert sw_row_geo["partner"]["name"] == "Sunder"
    assert sw_row_geo["partner"]["mech"] == "wall_shatter"

    sw_exp = json.loads((data_dir / "exports" / "smith_of_kitava_shield_wall.json").read_text(encoding="utf-8"))
    for ps_k in ("balanced", "softcore", "hardcore"):
        v = sw_exp["variants"][ps_k]
        assert isinstance(v.get("skillGeometry"), dict)
        assert set(v["combatSim"].keys()) == REQUIRED_COMBAT_SIM_KEYS
    assert sw_exp["variants"]["softcore"]["skillGeometry"]["partner"]["name"] == "Sunder"
    assert sw_exp["variants"]["softcore"]["skillGeometry"]["partner"]["element"] == "physical"
    assert sw_exp["variants"]["softcore"]["skillGeometry"]["partner"]["radiusM"] < 2.0
    assert sw_exp["variants"]["hardcore"]["skillGeometry"]["partner"]["name"] == "Earthquake"
    assert sw_exp["variants"]["softcore"]["combatSim"]["aoeMod"] == 1.35
    assert sw_exp["variants"]["hardcore"]["combatSim"]["aoeMod"] == 1.15

    # Comet HC variant has aoeMod=1.44 vs SC aoeMod=0.51 (area_radius=19.0) -> HC radiusM must scale to 3.3m!
    comet_exp = json.loads((data_dir / "exports" / "stormweaver_comet.json").read_text(encoding="utf-8"))
    assert comet_exp["variants"]["softcore"]["skillGeometry"]["radiusM"] == pytest.approx(1.9, abs=0.05)
    assert comet_exp["variants"]["hardcore"]["skillGeometry"]["aoeMod"] == pytest.approx(1.44, abs=0.01)
    assert comet_exp["variants"]["hardcore"]["skillGeometry"]["radiusM"] == pytest.approx(3.3, abs=0.05)

    # Snipe had unearned freeze -> apply_variant_mechanics cleared comboPartner -> partner stripped from skillGeometry
    snipe_row_geo = builds_index["builds"]["deadeye_snipe"]["skillGeometry"]
    assert "partner" not in snipe_row_geo
    snipe_exp = json.loads((data_dir / "exports" / "deadeye_snipe.json").read_text(encoding="utf-8"))
    assert "partner" not in snipe_exp["variants"]["softcore"]["skillGeometry"]
    assert snipe_exp["variants"]["softcore"]["combatSim"]["manaShield"] == pytest.approx(0.08, abs=0.001)

    # 2. catalog.json: unscaled base `geo` on active gems (including off-meta skills), omitted on supports
    gems_cat = catalog["gems"]
    for skill in ("Ice Shot", "Comet", "Shield Wall", "Sunder", "Explosive Grenade", "Tempest Flurry", "Leap Slam"):
        assert skill in gems_cat, f"Missing playable active skill {skill} in catalog.json"
        assert isinstance(gems_cat[skill].get("geo"), dict), f"Missing base geo for {skill} in catalog.json"
        assert "partner" not in gems_cat[skill]["geo"]
        assert len(json.dumps(gems_cat[skill]["geo"], separators=(",", ":"))) <= 260

    support_gems = [g for g in gems_cat.values() if g.get("isSup")]
    assert support_gems, "Expected referenced support gems in catalog.json"
    assert all("geo" not in g for g in support_gems)

    # Builds trained for league start get a page in that lens, with their own numbers. Endgame builds step back there,
    # because their early stage is measured on easier content. The one of the same pair is linked as the next step.
    low = MAPElitesArchive(path=archive_path_for_budget("league_start", cache_dir))
    only = _mk_entry("Ranger", "Deadeye", "Lightning Arrow", budget_tier="league_start", fitness=71.0, character_level=88)
    shared = _mk_entry("Ranger", "Deadeye", "Ice Shot", budget_tier="league_start", fitness=99.0)
    low.archetypes = {e.archetype_key: e for e in (only, shared)}
    low.save()
    low_id, twin_id = "league_start_deadeye_lightning_arrow", "league_start_deadeye_ice_shot"
    eval_cache[low_id] = eval_cache[twin_id] = eval_cache["deadeye_ice_shot"]
    (cache_dir / "site_eval_cache.json").write_text(json.dumps(eval_cache), encoding="utf-8")
    site_exporter.export_static_site(out_dir=tmp_path / "low", cache_dir=cache_dir, enrich_pob=False, workers=1, loadout_depth=0)
    budget = json.loads((tmp_path / "low" / "data" / "builds_index.json").read_text(encoding="utf-8"))
    assert budget["builds"].keys() - builds_index["builds"].keys() == {low_id, twin_id}
    row = budget["builds"][low_id]
    assert (row["budgetOnly"], row["budgetTier"], row["charLevel"], row["scalesToEndgame"]) == ("league_start", "league_start", 88, False)
    assert row["checkpoints"]["starter"]["score"] == row["variantsSummary"]["balanced"]["score"]
    assert (row["endgameBuildId"], row["endgameDps"]) == (None, None)
    twin = budget["builds"][twin_id]
    assert (twin["endgameBuildId"], twin["endgameDps"]) == ("deadeye_ice_shot", budget["builds"]["deadeye_ice_shot"]["dps"])
    listed = {key: [r["id"] for r in view["entries"]] for key, view in budget["views"].items()}
    assert {key for key, ids in listed.items() if {low_id, twin_id} & set(ids)} == {
        "league_start__balanced__all", "league_start__softcore__all"}
    assert set(listed["league_start__softcore__all"]) == {low_id, twin_id}
    assert listed["league_start__hardcore__all"] == [r["id"] for r in builds_index["views"]["league_start__hardcore__all"]["entries"]]
    for key, view in budget["views"].items():
        if key.startswith("endgame__"):
            assert view["entries"] == builds_index["views"][key]["entries"]
    last = json.loads((tmp_path / "low" / "data" / "exports" / f"{low_id}.json").read_text(encoding="utf-8"))["levelingStages"][-1]
    assert (last["level"], last["budgetKey"]) == (88, "starter")
    low.path.unlink()

    # A higher hypothetical score may coexist with the same archetype but never
    # change the official view, rank, variant stats or power curve.
    research = tmp_path / "experimental"
    research.mkdir()
    trial = MAPElitesArchive(path=archive_path_for_budget("endgame", research))
    trial.experimental_search = True
    candidate = _mk_entry("Warrior", "Smith of Kitava", "Shield Wall",
                          combo_partner="Sunder", experimental_fitness=99.5,
                          experimental_rules=["shield_wall_blast_shape", "sunder_cascade_contact"])
    trial.archetypes[candidate.archetype_key] = candidate
    trial.archetypes[entries[0].archetype_key] = entries[0]  # no scenario reached
    small = replace(candidate, archetype_key="Titan::Shield Wall", ascendancy_name="Titan",
                    experimental_fitness=candidate.fitness + .9)  # says no more than the official build
    trial.archetypes[small.archetype_key] = small
    trial.save()
    exp_id = "experiment_endgame_softcore_std_smith_of_kitava_shield_wall"
    eval_cache[exp_id] = eval_cache["smith_of_kitava_shield_wall"]
    (cache_dir / "site_eval_cache.json").write_text(json.dumps(eval_cache), encoding="utf-8")
    site_exporter.export_static_site(out_dir=out_dir, cache_dir=cache_dir, enrich_pob=False,
                                     workers=1, loadout_depth=0, experimental_cache_dir=research)
    mixed = json.loads((data_dir / "builds_index.json").read_text(encoding="utf-8"))
    assert mixed["builds"].keys() - builds_index["builds"].keys() == {exp_id}
    for key, original in builds_index["builds"].items():
        assert original["evidence"]["status"] == "official"
        assert original == mixed["builds"][key]
    for key, view in mixed["views"].items():
        assert view["entries"] == builds_index["views"][key]["entries"]
        rows = view["experimentalEntries"]
        if key in ("endgame__softcore__all", "endgame__balanced__all"):
            assert [r["id"] for r in rows] == [exp_id]
            assert rows[0]["viewScore"] != 99.5
        else:
            assert not rows
    record = mixed["builds"][exp_id]
    data = json.loads((data_dir / "exports" / f"{exp_id}.json").read_text(encoding="utf-8"))
    pair = record["evidence"]
    assert pair == data["evidence"] == record["variantsSummary"]["softcore"]["evidence"]
    assert pair == data["variants"]["softcore"]["evidence"]
    assert pair["experimentalScore"] == 99.5 and pair["officialScore"] == candidate.fitness
    assert [r["id"] for r in pair["rules"]] == candidate.experimental_rules
    assert "experimentalScore" not in data["variants"]["hardcore"]["evidence"]
    with pytest.raises(ValueError, match="Expected an experimental"):
        list(site_exporter._experimental_candidates(cache_dir, 20))
    candidate.experimental_rules = ["unknown_rule"]
    trial.save()
    with pytest.raises(ValueError, match="Invalid or stale"):
        list(site_exporter._experimental_candidates(research, 20))

    # Q1: official lists only take entries with explicit, complete verification. Everything else is
    # kept out with a reason, and the counts reconcile.
    first = json.loads((data_dir / "qualification.json").read_text(encoding="utf-8"))
    assert first["summary"]["softcore"] == {
        "considered": 4, "qualified": 4, "excluded": 0, "by_status": {"qualified": 4}, "exclusion_reasons": {}}
    legacy = _mk_entry("Ranger", "Deadeye", "Lightning Arrow", fitness=99.0, effective_dps=9e6)
    legacy.verified = None  # as loaded from a row written before the flag existed
    failed = _mk_entry("Ranger", "Deadeye", "Tornado Shot", fitness=98.0, verified=False)
    flagged = _mk_entry("Ranger", "Deadeye", "Rain of Arrows", fitness=97.0, verification_violations=["illegal_support"])
    hypo = _mk_entry("Ranger", "Deadeye", "Gas Arrow", fitness=96.0, experimental_rules=["shield_wall_blast_shape"])
    for extra in (legacy, failed, flagged, hypo):
        arch.archetypes[extra.archetype_key] = extra
    arch.save()
    out2 = tmp_path / "site2"
    site_exporter.export_static_site(out_dir=out2, cache_dir=cache_dir, enrich_pob=False, workers=1, loadout_depth=0)
    again = json.loads((out2 / "data" / "builds_index.json").read_text(encoding="utf-8"))
    assert again["builds"].keys() == builds_index["builds"].keys(), "the top-scoring unknown row never appears"
    for key, view in again["views"].items():
        assert view["entries"] == builds_index["views"][key]["entries"]
    q = json.loads((out2 / "data" / "qualification.json").read_text(encoding="utf-8"))
    assert q["summary"]["softcore"]["considered"] == 8 and q["summary"]["softcore"]["qualified"] == 4
    assert q["summary"]["softcore"]["by_status"] == {"experimental": 1, "failed": 2, "qualified": 4, "unknown": 1}
    reasons = {r["key"].split("::", 1)[1]: r["reasons"] for r in q["exclusions"]}
    assert reasons == {
        "Deadeye::Lightning Arrow": ["verification_not_recorded"],
        "Deadeye::Tornado Shot": ["verification_failed"],
        "Deadeye::Rain of Arrows": ["unresolved_violations(1)"],
        "Deadeye::Gas Arrow": ["experimental_rules:shield_wall_blast_shape"],
    }
    manifest = json.loads((out2 / "data" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["totalArchiveEntries"] == 8 and manifest["qualifiedArchiveEntries"] == 4
    assert manifest["qualification"] == q["summary"]
    stored = json.loads(arch.path.read_text(encoding="utf-8"))["archetypes"]
    assert len(stored) == 8 and stored["Deadeye::Lightning Arrow"]["verified"] is None, "raw history is untouched"

    # Previously the Spectre fallback referenced the nonexistent main_gem.
    from poe2_engine.economy import load_economy_snapshot
    from poe2_engine.data_extractor import is_unviable_sustained_captured_minion
    spectre = _mk_entry("Witch", "Infernalist", "Summon Spectre",
                        skill_minion_id="Metadata/Monsters/TerracottaGuardians/TerracottaGuardianSceptreAmbush__")
    if gd.resolve_captured_minion_id(spectre.skill_minion_id):
        _, gear, *_ = site_exporter._reconstruct_spec_and_gear(
            gd, load_economy_snapshot(allow_network=False), spectre, "endgame", False, include_exports=False)
        assert gear.skill_minion_id != spectre.skill_minion_id
        assert not is_unviable_sustained_captured_minion(gd.captured_minions_by_id[gear.skill_minion_id])


def test_leveling_roadmap_stage2_keeps_unlocked_sunder_without_duplicate_earthquake():
    from poe2_engine.data_extractor import load_game_data

    cache_dir = CACHE_DIR if (CACHE_DIR / "gems.json").exists() else Path(r"G:\Pathofexile2BuildEngine\data\cache")
    gd = load_game_data(cache_dir, auto_extract=False)
    cls_obj = gd.classes_by_name["Warrior"]
    asc_obj = gd.find_ascendancy(cls_obj, "Smith of Kitava")
    target_gem = gd.active_gems_by_name["Shield Wall"]

    entry = ArchiveEntry.from_dict(
        {
            "archetype_key": "Smith of Kitava::Shield Wall",
            "behavior_cell": "0_0",
            "class_id": cls_obj.id,
            "class_name": cls_obj.name,
            "ascendancy_id": asc_obj.id,
            "ascendancy_name": asc_obj.name,
            "main_skill": "Shield Wall",
            "supports": ["Fortress", "Magnified Area II", "Brutality II", "Heavy Swing"],
            "spirit_gems": ["Herald of Ash"],
            "main_nodes": [],
            "ascendancy_nodes": [],
            "attribute_choices": {},
            "budget_tier": "endgame",
            "estimated_divines": 10.0,
            "fitness": 80.0,
            "pob_score": 80.0,
            "sim_combined": 80.0,
            "sim_bosser": 80.0,
            "sim_mapper": 80.0,
            "sim_tank": 80.0,
            "effective_dps": 400_000.0,
            "total_ehp": 30_000.0,
            "pinnacle_kill_rate": 1.0,
            "pinnacle_ttk": 10.0,
            "maps_per_hour": 16.0,
            "map_survival_rate": 0.98,
            "mana_uptime": 0.98,
            "offense_profile": "hit_phys",
            "defense_profile": "life_armour",
            "character_level": 95,
            "one_button": False,
        }
    )

    final_skills = [
        {
            "role": "main",
            "gems": [
                {"n": "Shield Wall", "l": 20, "q": 20},
                {"n": "Fortress", "l": 20, "q": 0},
                {"n": "Magnified Area II", "l": 20, "q": 0},
                {"n": "Brutality II", "l": 20, "q": 0},
                {"n": "Heavy Swing", "l": 20, "q": 0},
            ],
        },
        {
            "role": "co_dps",
            "gems": [
                {"n": "Sunder", "l": 20, "q": 20},
                {"n": "Brutality II", "l": 20, "q": 0},
                {"n": "Heavy Swing", "l": 20, "q": 0},
                {"n": "Heft", "l": 20, "q": 0},
                {"n": "Fist of War II", "l": 20, "q": 0},
            ],
        },
        {
            "role": "spirit",
            "gems": [{"n": "Herald of Ash", "l": 20, "q": 0}],
        },
    ]

    stages = site_exporter._build_leveling_roadmap(
        gd,
        cls_obj,
        asc_obj,
        target_gem,
        entry,
        "endgame",
        final_skills,
    )

    stage1 = next(st for st in stages if st["level"] <= 16)
    stage2 = next(st for st in stages if st["level"] == 31)

    # Stage 1 (Act 1, Lv <= 16): Sunder unlocks at Lv 31, so Act 1 still gets an early companion
    s1_groups = stage1["skillGroups"]
    s1_names = [g["name"] for g in s1_groups]
    assert "Sunder" not in s1_names
    assert any(g["role"] in ("combo", "co_dps") for g in s1_groups)

    # Stage 2 (Act 2, Lv 31): Sunder is unlocked, keeps co_dps role + active_sec_sup_cap (2) supports,
    # and does NOT inject a duplicate Earthquake companion alongside it.
    s2_groups = stage2["skillGroups"]
    s2_names = [g["name"] for g in s2_groups]
    assert "Sunder" in s2_names, f"Expected Sunder at Stage 2 Lv 31, got {s2_names}"
    assert "Earthquake" not in s2_names, f"Unexpected duplicate Earthquake alongside Sunder at Stage 2: {s2_names}"
    sunder_grp = next(g for g in s2_groups if g["name"] == "Sunder")
    assert sunder_grp["role"] == "co_dps"
    assert len(sunder_grp["supports"]) == 2
    partner_grps = [g for g in s2_groups if g["role"] in ("combo", "co_dps")]
    assert [g["name"] for g in partner_grps] == ["Sunder"]
