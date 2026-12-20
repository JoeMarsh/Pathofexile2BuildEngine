"""Unit and live PoBWorker tests for PoE2 1.0 SkillGeometry indexing and resolution."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from poe2_engine.skill_geometry import (
    DELIVERY_ARCHETYPES,
    SkillGeometryIndex,
    calc_poe2_radius_m,
    default_game_index_path,
    get_skill_geometry_index,
)


@pytest.fixture(scope="module")
def geo_index() -> SkillGeometryIndex:
    db = default_game_index_path()
    if not db.exists():
        pytest.skip(f"game.sqlite not available at {db}")
    return get_skill_geometry_index(db)


def test_enriched_game_sqlite_tables_and_units(geo_index: SkillGeometryIndex):
    con = sqlite3.connect(geo_index.db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        counts = dict(con.execute("SELECT source, count(*) FROM records GROUP BY source").fetchall())
        for table in (
            "Projectiles",
            "GeometryProjectiles",
            "BallisticBounceBehaviour",
            "BallisticBounceOverride",
            "AlternateSkillTargetingBehaviours",
            "GroundEffects",
            "GroundEffectTypes",
            "ActiveSkillType",
            "ActionTypes",
            "GrantedEffectLabels",
            "MinionType",
            "CrossbowSkillBoltOverride",
            "ProjectileOverrides",
        ):
            assert counts.get(table, 0) > 0, f"Missing indexed table {table}"

        # Verify unit conversion in projectiles helper table (raw * 0.0092 = m/s, dm / 10 = m)
        row = con.execute(
            "SELECT speed_raw, speed_mps, collision_radius_m, bounce_override_id "
            "FROM projectiles WHERE id='Metadata/Projectiles/ExplosiveGrenade'"
        ).fetchone()
        assert row is not None
        assert row[0] == 800
        assert row[1] == pytest.approx(7.36, abs=1e-3)
        assert row[2] == pytest.approx(0.2, abs=1e-3)
        assert row[3] == "Basic Grenade"

        arrow = con.execute(
            "SELECT speed_raw, speed_mps FROM projectiles WHERE id='Metadata/Projectiles/IceShot'"
        ).fetchone()
        assert arrow is not None
        assert arrow[0] == 3260
        assert arrow[1] == pytest.approx(29.992, abs=1e-3)
    finally:
        con.close()


def test_poe2_decimetre_radius_scaling():
    assert calc_poe2_radius_m(2.8, 1.0) == 2.8
    # floor(100 * sqrt(1.44)) = 120 -> floor(28 * 120 / 100) = 33 dm -> 3.3 m
    assert calc_poe2_radius_m(2.8, 1.44) == 3.3
    # floor(100 * sqrt(0.51)) = 71 -> floor(28 * 71 / 100) = 19 dm -> 1.9 m
    assert calc_poe2_radius_m(2.8, 0.51) == 1.9
    assert calc_poe2_radius_m(0.0, 2.0) == 0.0


def test_twelve_benchmark_skills_geometry(geo_index: SkillGeometryIndex):
    # 1. Comet
    comet = geo_index.resolve("Comet")
    assert comet is not None
    assert comet.archetype == "sky_drop"
    assert comet.element == "cold"
    assert comet.base_radius_m == pytest.approx(2.8)
    assert comet.fall_delay_s == pytest.approx(0.55)
    assert comet.backflip_m == pytest.approx(3.0)
    assert comet.travel == "backflip"

    # 2. Frost Wall
    fw = geo_index.resolve("Frost Wall")
    assert fw is not None
    assert fw.archetype == "wall_arc"
    assert fw.element == "cold"
    assert fw.base_radius_m == pytest.approx(2.0)
    assert fw.wall_length_m == pytest.approx(5.6)
    assert fw.wall_delay_s == pytest.approx(0.15)
    assert fw.wall_segments >= 5
    assert fw.cooldown_s == pytest.approx(3.0)
    assert fw.duration_s == pytest.approx(8.0)
    assert fw.range_m >= 5.0
    assert fw.move_mult == pytest.approx(0.3)

    # 3. Lightning Spear
    ls = geo_index.resolve("Lightning Spear")
    assert ls is not None
    assert ls.archetype == "straight_projectile"
    assert ls.element == "lightning"
    assert ls.weapon == "spear"
    assert ls.base_radius_m == pytest.approx(5.0)
    assert ls.proj_speed_mps == pytest.approx(23.0, abs=0.1)
    assert ls.move_mult == pytest.approx(0.5)
    assert ls.secondary is not None and ls.secondary["count"] == 5

    # 4. Explosive Grenade
    eg = geo_index.resolve("Explosive Grenade")
    assert eg is not None
    assert eg.archetype == "ballistic_grenade"
    assert eg.element == "fire"
    assert eg.weapon == "crossbow"
    assert eg.base_radius_m == pytest.approx(2.4)
    assert eg.fuse_s == pytest.approx(3.0)
    assert eg.cooldown_s == pytest.approx(5.0)
    assert eg.spread_deg == pytest.approx(30.0)
    assert eg.proj_speed_mps == pytest.approx(7.36, abs=0.05)
    assert eg.bounces >= 1

    # 5. Leap Slam
    leap = geo_index.resolve("Leap Slam")
    assert leap is not None
    assert leap.archetype == "leap_travel"
    assert leap.travel == "leap"
    assert leap.base_radius_m == pytest.approx(2.5)
    assert leap.added_time_by_dist_s == pytest.approx(0.5)
    assert leap.min_use_time_s == pytest.approx(0.65)
    assert leap.effective_action_time_s(1.0, 8.0) > leap.effective_action_time_s(1.0, 2.0)

    # 6. Tempest Flurry
    tf = geo_index.resolve("Tempest Flurry")
    assert tf is not None
    assert tf.archetype == "melee_strike_step"
    assert tf.element == "lightning"
    assert tf.weapon == "quarterstaff"
    assert tf.combo_steps == 4
    assert tf.terminal_stat_set == 3

    # 7. Ice Shot
    ice = geo_index.resolve("Ice Shot")
    assert ice is not None
    assert ice.archetype == "straight_projectile"
    assert ice.element == "cold"
    assert ice.weapon == "bow"
    assert ice.proj_speed_mps == pytest.approx(30.0, abs=0.1)
    assert ice.secondary is not None
    assert ice.secondary["kind"] == "shard_cone"
    assert ice.secondary["count"] == 7
    assert ice.secondary["radiusM"] == pytest.approx(4.5)

    # 8. Sunder
    sunder = geo_index.resolve("Sunder")
    assert sunder is not None
    assert sunder.archetype == "fissure_line"
    assert sunder.base_radius_m == pytest.approx(0.9)
    assert sunder.cascade_steps == 5
    assert sunder.step_radius_m == pytest.approx(0.2)
    assert sunder.shockwave_cap == 7
    assert sunder.lunge_m == pytest.approx(1.1)
    assert sunder.range_m >= 8.0

    # 9. Stampede
    stampede = geo_index.resolve("Stampede", speed=1.89)
    assert stampede is not None
    assert stampede.archetype == "charge_slam"
    assert stampede.travel == "charge"
    assert stampede.base_radius_m == pytest.approx(1.2)
    assert stampede.secondary_radius_m == pytest.approx(3.2)
    assert stampede.charge_speed_mps == pytest.approx(7.0)
    assert stampede.extra_dist_m == pytest.approx(5.3)
    assert stampede.terminal_stat_set == 2
    # Charge action time must realistically exceed raw weapon swing (~0.53s) and scale with move speed
    t_slow = stampede.effective_action_time_s(move_speed_mod=1.0, engage_dist_m=4.0)
    t_fast = stampede.effective_action_time_s(move_speed_mod=1.4, engage_dist_m=4.0)
    assert t_slow > 0.95
    assert t_fast < t_slow

    # 10. Shield Wall
    sw = geo_index.resolve("Shield Wall")
    assert sw is not None
    assert sw.archetype == "wall_arc"
    assert sw.weapon == "shield"
    assert sw.base_radius_m == pytest.approx(4.0)
    assert sw.secondary_radius_m == pytest.approx(1.4)
    assert sw.wall_length_m == pytest.approx(7.0)
    assert sw.wall_delay_s == pytest.approx(0.04)
    assert sw.wall_limit == 2
    assert sw.duration_s == pytest.approx(6.0)

    # 11. Shockwave Totem
    totem = geo_index.resolve("Shockwave Totem")
    assert totem is not None
    assert totem.archetype == "totem_summon"
    assert totem.base_radius_m == pytest.approx(3.0)
    assert totem.range_m == pytest.approx(8.0)
    assert totem.duration_s == pytest.approx(12.0)
    assert totem.summon_count == 1
    assert totem.weapon == "mace2h"

    # 12. Skeletal Arsonist
    skelly = geo_index.resolve("Skeletal Arsonist")
    assert skelly is not None
    assert skelly.archetype == "minion_pack"
    assert skelly.element == "fire"
    assert skelly.weapon == "sceptre"
    assert skelly.range_m == pytest.approx(8.0)
    assert skelly.summon_count >= 1


def test_multistatset_and_special_archetypes(geo_index: SkillGeometryIndex):
    # Fireball SS0 range (12.0m) must NOT be clobbered by secondary StatSet negative override
    fb = geo_index.resolve("Fireball")
    assert fb is not None
    assert fb.archetype == "straight_projectile"
    assert fb.range_m == pytest.approx(12.0)

    # Flicker Strike classified as flicker_blink via ActionType/stats (zero skill-name hardcoding)
    flicker = geo_index.resolve("Flicker Strike")
    assert flicker is not None
    assert flicker.archetype == "flicker_blink"
    assert flicker.travel == "blink"
    assert flicker.hits_per_charge >= 3

    # Flameblast stage-growing AoE resolves non-zero radius
    fb_chan = geo_index.resolve("Flameblast")
    assert fb_chan is not None
    assert fb_chan.radius_m > 0.0

    # Shield Charge respects min_channel_s floor (1.3s) even if PoB reports fast weapon swing
    sc = geo_index.resolve("Shield Charge", speed=2.32)
    assert sc is not None
    assert sc.archetype == "charge_slam"
    assert sc.effective_action_time_s(1.0, 4.0) >= 1.3


def test_full_coverage_audit_all_archetypes_populated(geo_index: SkillGeometryIndex):
    cov = geo_index.audit_coverage()
    assert cov["total_player_skills"] >= 250
    assert cov["archetypes_populated"] == len(DELIVERY_ARCHETYPES)
    assert cov["damaging_radius_coverage_pct"] >= 97.0
    assert cov["damaging_timing_coverage_pct"] >= 93.0
    for arch in DELIVERY_ARCHETYPES:
        assert cov["archetype_counts"].get(arch, 0) > 0, f"Empty archetype: {arch}"


def test_estimated_fields_tracking_and_preview_emission(geo_index: SkillGeometryIndex):
    # Authoritative skills with direct game.sqlite / Projectiles data omit estimatedFields completely
    for auth_name in ("Comet", "Lightning Spear", "Leap Slam", "Stampede", "Shockwave Totem"):
        geo = geo_index.resolve(auth_name)
        assert geo is not None
        assert geo.estimated_fields == (), f"{auth_name} unexpectedly had estimated_fields={geo.estimated_fields}"
        pd = geo.to_preview_dict()
        assert "estimatedFields" not in pd

    # Skills using genuine fallback values tag those exact fields in estimatedFields
    wave = geo_index.resolve("Sunder")
    assert wave.to_preview_dict()["estimatedFields"] == ["rangeM"]
    ice = geo_index.resolve("Ice Shot")
    assert ice is not None
    assert "rangeM" in ice.estimated_fields
    assert "projSpeedMps" not in ice.estimated_fields  # exact Projectiles/IceShot row
    assert ice.to_preview_dict()["estimatedFields"] == ["rangeM"]

    ap_rounds = geo_index.resolve("Armour Piercing Rounds")
    assert ap_rounds is not None
    assert "projSpeedMps" in ap_rounds.estimated_fields  # shared bolt fallback
    assert "projSpeedMps" in ap_rounds.to_preview_dict()["estimatedFields"]

    sw = geo_index.resolve("Shield Wall")
    assert sw is not None
    assert sw.estimated_fields == ("wallSegments",)
    # Compact preview omits ungrounded wallSegments (keeps authoritative wallLengthM)
    sw_pd = sw.to_preview_dict()
    assert "wallSegments" not in sw_pd and "estimatedFields" not in sw_pd

    eg = geo_index.resolve("Explosive Grenade")
    assert eg is not None
    assert "bounces" in eg.estimated_fields
    assert "projSpeedMps" not in eg.estimated_fields  # exact Projectiles/ExplosiveGrenade row
    assert eg.to_preview_dict()["estimatedFields"] == ["bounces"]

    fb_chan = geo_index.resolve("Flameblast")
    assert fb_chan is not None
    assert "radiusM" in fb_chan.estimated_fields  # stage-average radius fallback
    assert "radiusM" in fb_chan.to_preview_dict()["estimatedFields"]

    # Providing live PoB2 summon_count clears the estimated "summonCount" tag
    skelly_base = geo_index.resolve("Skeletal Arsonist")
    skelly_live = geo_index.resolve("Skeletal Arsonist", summon_count=7)
    assert skelly_base is not None and skelly_live is not None
    assert "summonCount" in skelly_base.estimated_fields
    assert "summonCount" not in skelly_live.estimated_fields

    # Coverage audit reports estimated field breakdown
    cov = geo_index.audit_coverage()
    assert cov["skills_with_estimated_fields"] > 0
    assert cov["estimated_field_counts"]["rangeM"] > 0
    assert cov["estimated_field_counts"]["projSpeedMps"] > 0


def test_preview_dict_compact_byte_budget(geo_index: SkillGeometryIndex):
    benchmarks = (
        "Comet", "Frost Wall", "Lightning Spear", "Explosive Grenade",
        "Leap Slam", "Tempest Flurry", "Ice Shot", "Sunder",
        "Stampede", "Shield Wall", "Shockwave Totem", "Skeletal Arsonist",
    )
    sizes = []
    for name in benchmarks:
        geo = geo_index.resolve(name)
        assert geo is not None
        d = geo.to_preview_dict()
        assert d["archetype"] in DELIVERY_ARCHETYPES
        # Ensure no null/empty/false defaults leak into compact preview payload
        for k, v in d.items():
            assert v not in (None, False, "", 0, 0.0, []), f"{name}.{k} leaked default {v!r}"
        raw = json.dumps(d, separators=(",", ":"))
        sizes.append(len(raw))
        assert len(raw) <= 300, f"{name} preview dict too large: {len(raw)}B"
    assert sum(sizes) / len(sizes) <= 230.0

    sw = geo_index.resolve("Shield Wall")
    su = geo_index.resolve("Sunder")
    assert sw is not None and su is not None
    combo = sw.to_preview_dict(partner=su, partner_mech="wall_shatter")
    combo_raw = json.dumps(combo, separators=(",", ":"))
    assert combo["partner"]["name"] == "Sunder"
    assert combo["partner"]["mech"] == "wall_shatter"
    assert len(combo_raw) <= 400


def test_live_pob_worker_geometry_resolution(geo_index: SkillGeometryIndex):
    from poe2_engine.pob_runtime import PoBWorker

    with closing(PoBWorker()) as worker:
        # 1. Comet with +44% Area of Effect -> PoB AreaOfEffectMod ~1.44 -> radius 2.8m -> 3.3m
        ev_comet = worker.evaluate_spec(
            dict(
                classId=1, ascendancyId=0, level=90, nodes=[],
                skills=[{"gems": [{"name": "Comet", "level": 20, "quality": 0}]}],
                items=[{"slot": "Weapon 1", "raw": "Rarity: Normal\nVoltaic Staff"}],
                activeWeaponSet=1, mainSocketGroup=1,
                config={"customMods": "44% increased Area of Effect"},
            )
        )
        assert ev_comet.ok and ev_comet.main_skill_name == "Comet"
        geo_comet = geo_index.resolve("Comet", eval_stats=ev_comet.stats)
        assert geo_comet is not None
        assert geo_comet.aoe_mod == pytest.approx(1.44, abs=0.02)
        assert geo_comet.radius_m == pytest.approx(3.3, abs=0.1)
        assert geo_comet.attack_rate == pytest.approx(ev_comet.stats.speed, abs=0.01)

        # 2. Explosive Grenade with +2 Projectiles & Crossbow
        ev_gren = worker.evaluate_spec(
            dict(
                classId=2, ascendancyId=0, level=90, nodes=[],
                skills=[{"gems": [{"name": "Explosive Grenade", "level": 20, "quality": 0}]}],
                items=[{"slot": "Weapon 1", "raw": "Rarity: Normal\nBombard Crossbow"}],
                activeWeaponSet=1, mainSocketGroup=1,
                config={"customMods": "Skills fire 2 additional Projectiles"},
            )
        )
        assert ev_gren.ok and ev_gren.main_skill_name == "Explosive Grenade"
        geo_gren = geo_index.resolve("Explosive Grenade", eval_stats=ev_gren.stats)
        assert geo_gren is not None
        assert geo_gren.archetype == "ballistic_grenade"
        assert geo_gren.projectiles >= 3

        # 3. Stampede statSet 1 (Footsteps) vs statSet 2 (Slam) + movement speed scaling
        ev_stamp_1 = worker.evaluate_spec(
            dict(
                classId=4, ascendancyId=0, level=90, nodes=[],
                skills=[{"gems": [{"name": "Stampede", "level": 20, "quality": 0, "statSet": 1}]}],
                items=[{"slot": "Weapon 1", "raw": "Rarity: Normal\nFelled Greatclub"}],
                activeWeaponSet=1, mainSocketGroup=1,
                config={"customMods": "30% increased Movement Speed"},
            )
        )
        ev_stamp_2 = worker.evaluate_spec(
            dict(
                classId=4, ascendancyId=0, level=90, nodes=[],
                skills=[{"gems": [{"name": "Stampede", "level": 20, "quality": 0, "statSet": 2}]}],
                items=[{"slot": "Weapon 1", "raw": "Rarity: Normal\nFelled Greatclub"}],
                activeWeaponSet=1, mainSocketGroup=1,
                config={"customMods": "30% increased Movement Speed"},
            )
        )
        assert ev_stamp_1.ok and ev_stamp_2.ok
        # StatSet 2 (StampedeSlamPlayer) deals ~3x higher average hit than StatSet 1 (Footsteps)
        assert ev_stamp_2.stats.average_damage > ev_stamp_1.stats.average_damage * 2.5
        geo_stamp = geo_index.resolve("Stampede", eval_stats=ev_stamp_1.stats)
        assert geo_stamp is not None
        assert geo_stamp.terminal_stat_set == 2
        assert geo_stamp.charge_speed_mps > 7.0  # scaled by +30% Movement Speed
        assert geo_stamp.effective_action_time_s(ev_stamp_1.stats.move_speed_mod, 4.0) > (
            1.0 / max(0.1, ev_stamp_1.stats.speed)
        )

        # 4. Shield Wall + Sunder live resolution
        ev_sw = worker.evaluate_spec(
            dict(
                classId=4, ascendancyId=0, level=90, nodes=[],
                skills=[
                    {"gems": [{"name": "Shield Wall", "level": 20, "quality": 0}]},
                    {"gems": [{"name": "Sunder", "level": 20, "quality": 0}]},
                ],
                items=[
                    {"slot": "Weapon 1", "raw": "Rarity: Normal\nSmithing Hammer"},
                    {"slot": "Weapon 2", "raw": "Rarity: Normal\nSplintered Tower Shield"},
                ],
                activeWeaponSet=1, mainSocketGroup=1,
            )
        )
        assert ev_sw.ok and ev_sw.main_skill_name == "Shield Wall"
        geo_sw = geo_index.resolve("Shield Wall", eval_stats=ev_sw.stats)
        assert geo_sw is not None
        assert geo_sw.wall_length_m == pytest.approx(7.0, abs=0.1)
        assert geo_sw.wall_delay_s == pytest.approx(0.04, abs=0.01)

        # 5. Frost Wall with +50% Skill Effect Duration -> live BuildStats.skill_duration scales duration_s (~12.0s)
        ev_fw = worker.evaluate_spec(
            dict(
                classId=1, ascendancyId=0, level=90, nodes=[],
                skills=[{"gems": [{"name": "Frost Wall", "level": 20, "quality": 0}]}],
                items=[{"slot": "Weapon 1", "raw": "Rarity: Normal\nVoltaic Staff"}],
                activeWeaponSet=1, mainSocketGroup=1,
                config={"customMods": "50% increased Skill Effect Duration"},
            )
        )
        assert ev_fw.ok and ev_fw.main_skill_name == "Frost Wall"
        assert ev_fw.stats.skill_duration == pytest.approx(12.0, abs=0.1)
        geo_fw = geo_index.resolve("Frost Wall", eval_stats=ev_fw.stats)
        assert geo_fw is not None
        assert geo_fw.duration_s == pytest.approx(12.0, abs=0.1)


def test_pyodide_no_sqlite3_imports_and_json_geometry_fallback(geo_index: SkillGeometryIndex, tmp_path: Path):
    # 1. Dump compact skill_geometry.json and verify exact SQLite <-> JSON parity
    json_path = geo_index.dump_json(tmp_path / "skill_geometry.json", level=20)
    assert json_path.is_file()
    json_idx = SkillGeometryIndex.from_json_file(json_path)
    assert not json_idx.is_sqlite_backed

    for name in ("Stampede", "Sunder", "Shield Wall", "Comet", "Explosive Grenade", "Frost Wall"):
        g_sql = geo_index.resolve(name)
        g_json = json_idx.resolve(name)
        assert g_sql is not None and g_json is not None
        assert g_json.archetype == g_sql.archetype
        assert g_json.base_radius_m == g_sql.base_radius_m
        assert g_json.range_m == g_sql.range_m
        assert g_json.terminal_stat_set == g_sql.terminal_stat_set
        assert g_json.effective_action_time_s(1.0, 4.0) == g_sql.effective_action_time_s(1.0, 4.0)
        assert g_json.to_preview_dict() == g_sql.to_preview_dict()

    # 2. Simulate Pyodide 3.12 (sqlite3 / _sqlite3 blocked by MetaPathFinder) in a fresh subprocess
    script = """
import sys
from importlib.abc import MetaPathFinder

class BlockSqlite(MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname in ("sqlite3", "_sqlite3") or fullname.startswith("sqlite3."):
            raise ModuleNotFoundError(f"No module named {fullname!r}")
        return None

sys.meta_path.insert(0, BlockSqlite())
sys.modules.pop("sqlite3", None)
sys.modules.pop("_sqlite3", None)

import poe2_engine.game_index
import poe2_engine.skill_geometry as sg
import poe2_engine.mechanic_primitives
import poe2_engine.proxy_rotation
import poe2_engine.sim
import poe2_engine.rotation_optimizer
import poe2_engine.lifecycle_curve
import poe2_engine.pob_optimizer

idx = sg.get_skill_geometry_index()
assert not idx.is_sqlite_backed
for name, expected_arch in (
    ("Stampede", "charge_slam"),
    ("Sunder", "fissure_line"),
    ("Shield Wall", "wall_arc"),
    ("Comet", "sky_drop"),
):
    g = sg.resolve_skill_geometry(name)
    assert g is not None, f"Missing {name} in JSON-backed no-sqlite3 mode"
    assert g.archetype == expected_arch, f"{name}: {g.archetype} != {expected_arch}"

stampede = sg.resolve_skill_geometry("Stampede", speed=1.89)
assert stampede.terminal_stat_set == 2
assert stampede.effective_action_time_s(1.0, 4.0) > 0.95
print("PYODIDE_JSON_OK")
"""
    env = dict(os.environ)
    env["POE2_SKILL_GEOMETRY_JSON"] = str(json_path)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Pyodide no-sqlite3 check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "PYODIDE_JSON_OK" in proc.stdout

    # 3. Verify empty fallback when neither sqlite3 nor skill_geometry.json exists
    empty_script = """
import sys
from importlib.abc import MetaPathFinder

class BlockSqlite(MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname in ("sqlite3", "_sqlite3") or fullname.startswith("sqlite3."):
            raise ModuleNotFoundError(f"No module named {fullname!r}")
        return None

sys.meta_path.insert(0, BlockSqlite())
import poe2_engine.skill_geometry as sg
sg._DEFAULT_JSON_CANDIDATES = ()
idx = sg.get_skill_geometry_index()
assert not idx.is_sqlite_backed
assert sg.resolve_skill_geometry("Comet") is None
print("PYODIDE_EMPTY_OK")
"""
    env2 = dict(os.environ)
    env2.pop("POE2_SKILL_GEOMETRY_JSON", None)
    proc2 = subprocess.run(
        [sys.executable, "-c", empty_script],
        env=env2,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc2.returncode == 0, f"Empty fallback failed:\n{proc2.stderr}"
    assert "PYODIDE_EMPTY_OK" in proc2.stdout

    # 4. Verify wasm_packager bundles verified_interactions.json + skill_geometry.json
    from poe2_engine.wasm_packager import _collect_meta_python_bundle

    py_files, cache_files = _collect_meta_python_bundle(tmp_path)
    assert "poe2_engine/verified_interactions.json" in py_files
    assert "skill_geometry.json" in cache_files
    bundled_payload = json.loads(cache_files["skill_geometry.json"])
    assert bundled_payload["skillCount"] >= 250
