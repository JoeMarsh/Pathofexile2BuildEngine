"""Positive and negative controls for `spark_repeat_hits` (rules v3.36)."""
from contextlib import closing
from types import SimpleNamespace as NS

import pytest

from poe2_engine import energy_trigger as et
from poe2_engine import spark_hits as sh
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, GroupWitness, PoBWorker
from poe2_engine.trigger_rotation import triggered_stats


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def _ev(main="Spark", *, duration=3.5, proj_speed=2.5, proj_count=12.0, dps=1000.0, ignite_dps=0.0, witnesses=()):
    stats = BuildStats.from_dict({
        "effectiveDPS": dps,
        "igniteDPS": ignite_dps,
        "speed": 3.0,
        "manaCost": 50.0,
        "skillDuration": duration,
        "projectileSpeedMod": proj_speed,
        "projectileCount": proj_count,
    })
    main_w = GroupWitness(
        1, "", main, speed=3.0, action_rate=3.0,
        duration=duration, projectile_speed_mod=proj_speed, projectile_count=proj_count,
    )
    return NS(stats=stats, ok=True, active_weapon_set=1, group_witnesses=[main_w, *witnesses])


def test_boss_hit_multiplier_is_cautious_monotonic_and_bounded():
    # Base L20 Spark with no projectile speed investment cannot cross R=13m and return -> 1.0x
    assert sh.boss_hit_multiplier(2.0, 1.0, 9.0) == pytest.approx(1.0)
    # Investing in projectile speed (Vilenta's) and duration increases repeat hits monotonically
    m_base = sh.boss_hit_multiplier(2.0, 2.5, 12.0)
    m_mid = sh.boss_hit_multiplier(3.5, 2.5, 12.0)
    m_hi = sh.boss_hit_multiplier(5.16, 2.46, 12.0)
    assert 1.15 < m_base < m_mid < m_hi <= 3.0
    # Strict negative bounds: duration <= 1.0 s or zero speed gives zero repeat bonus
    assert sh.boss_hit_multiplier(1.0, 3.0, 12.0) == 1.0
    assert sh.boss_hit_multiplier(3.5, 0.0, 12.0) == 1.0


def test_spark_repeat_hits_applies_to_boss_hit_dps_only_and_never_packs(gd):
    ev = _ev("Spark", duration=3.5, proj_speed=2.5, proj_count=12.0, dps=1200.0, ignite_dps=200.0)
    mult = sh.boss_hit_multiplier(3.5, 2.5, 12.0)
    paid, note = triggered_stats(gd, gd.find_gem("Spark"), ev, lambda *_: ev, pack=False)
    # Only the 1000 hit DPS multiplies; 200 Ignite DoT stays unmultiplied
    expected_dps = 1000.0 * mult + 200.0
    assert paid.effective_dps == pytest.approx(expected_dps)
    assert "Spark repeat hits" in note
    # Pack share shrinks inversely so pack DPS stays identical; pack=True returns unmodified
    assert paid.pack_share * paid.effective_dps == pytest.approx(ev.stats.pack_share * ev.stats.effective_dps)
    pack_paid, pack_note = triggered_stats(gd, gd.find_gem("Spark"), ev, lambda *_: ev, pack=True)
    assert pack_paid.effective_dps == ev.stats.effective_dps and pack_note == ""


def test_non_spark_skill_and_closed_rule_earn_no_spark_repeat_credit(gd, monkeypatch):
    # Negative control 1: non-Spark projectile spell (Fireball) gets zero Spark repeat credit
    fb = _ev("Fireball", duration=3.5, proj_speed=2.5, proj_count=12.0, dps=1000.0)
    paid_fb, note_fb = triggered_stats(gd, gd.find_gem("Fireball"), fb, lambda *_: fb, pack=False)
    assert paid_fb.effective_dps == 1000.0 and note_fb == ""

    # Negative control 2: closing `spark_repeat_hits` immediately drops Spark back to 1.0x
    monkeypatch.setattr("poe2_engine.official_credit.allowed", lambda rule, *a, **k: rule != sh.RULE)
    sp = _ev("Spark", duration=3.5, proj_speed=2.5, proj_count=12.0, dps=1000.0)
    paid_off, note_off = triggered_stats(gd, gd.find_gem("Spark"), sp, lambda *_: sp, pack=False)
    assert paid_off.effective_dps == 1000.0 and note_off == ""


def test_spark_repeat_hits_scales_coea_trigger_rate_and_mana(gd):
    coea = "Cast on Elemental Ailment"
    trig_w = GroupWitness(
        2, f"Trigger (Comet by {coea})", coea, gems=[coea, "Comet", "Cold Mastery"],
        is_meta=True, average_damage=5000.0, trigger_rate=0.2, mana_cost=200.0,
        trigger_source="Spark_NO_SLOT_1_1_WS1",
    )
    ev = _ev("Spark", duration=3.5, proj_speed=2.5, proj_count=12.0, dps=1000.0, witnesses=(trig_w,))
    mult = sh.boss_hit_multiplier(3.5, 2.5, 12.0)
    paid, note = triggered_stats(gd, gd.find_gem("Spark"), ev, lambda *_: ev, pack=False)
    expected_rate = 0.2 * mult
    expected_dps = 1000.0 * mult + 5000.0 * expected_rate
    assert paid.effective_dps == pytest.approx(expected_dps)
    # Mana cost charges Comet at the FULL scaled trigger rate
    assert paid.mana_cost * paid.speed == pytest.approx(50.0 * 3.0 + 200.0 * expected_rate)
    assert "Spark repeat hits" in note and "Comet" in note


def test_bridge_exports_projectile_speed_mod_for_spark(gd):
    from poe2_engine.optimizer import HONEST_BOSS_CONFIG

    cls = next(c for c in gd.classes.values() if c.name == "Sorceress")
    spark = gd.gems_by_name["Spark"]
    accel = gd.gems_by_name.get("Projectile Acceleration")
    with closing(PoBWorker()) as worker:
        base_spec = dict(
            classId=cls.id, level=95, nodes=[], items=[],
            skills=[dict(label="Spark", enabled=True, includeInFullDPS=True,
                         gems=[dict(id=spark.id, name=spark.name, level=20, quality=0)])],
            mainSocketGroup=1, config=dict(HONEST_BOSS_CONFIG), includeGroupWitness=True,
        )
        ev_base = worker.evaluate_spec(base_spec)
        assert ev_base.ok and ev_base.stats.projectile_speed_mod == pytest.approx(1.0, abs=0.05)

        fast_gems = [dict(id=spark.id, name=spark.name, level=20, quality=20)]
        if accel is not None:
            fast_gems.append(dict(id=accel.id, name=accel.name, level=1, quality=0))
        fast_spec = dict(base_spec, skills=[dict(label="Spark", enabled=True, includeInFullDPS=True, gems=fast_gems)])
        ev_fast = worker.evaluate_spec(fast_spec)
        assert ev_fast.ok and ev_fast.stats.projectile_speed_mod > ev_base.stats.projectile_speed_mod + 0.25
