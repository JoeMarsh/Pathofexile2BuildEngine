"""Tests for Component 3C: Zero-Free-Energy time- and Mana-budgeted 2nd player-used skill feeding CoEA/CoC."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from poe2_engine import energy_trigger as et
from poe2_engine import spark_hits as sh
from poe2_engine.optimizer import HONEST_BOSS_CONFIG
from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine.trigger_rotation import triggered_stats

COEA = "Cast on Elemental Ailment"


def _disable_second_driver(monkeypatch):
    """Explicitly close `energy_triggered_spell.second_skill_budgeted` for negative-control checks."""
    from poe2_engine import official_credit

    orig_allowed = official_credit.allowed

    def _patched(rule_id, component, *a, **k):
        if rule_id == et.RULE and component == et.SECOND_DRIVER_PART:
            return False
        return orig_allowed(rule_id, component, *a, **k)

    monkeypatch.setattr("poe2_engine.official_credit.allowed", _patched)


def _enable_second_driver(monkeypatch):
    """Enable `energy_triggered_spell.second_skill_budgeted` (alongside verified rules) for positive-control tests."""
    from poe2_engine import official_credit

    orig_allowed = official_credit.allowed

    def _patched(rule_id, component, *a, **k):
        if rule_id == et.RULE and component == et.SECOND_DRIVER_PART:
            return True
        return orig_allowed(rule_id, component, *a, **k)

    monkeypatch.setattr("poe2_engine.official_credit.allowed", _patched)


def _ev(main_w: GroupWitness, *others: GroupWitness, stats_d: dict):
    st = BuildStats.from_dict(stats_d)
    return NS(stats=st, ok=True, active_weapon_set=1, group_witnesses=[main_w, *others])


def _coea(*, source: str, rate: float = 1.0, avg: float = 2000.0, mana: float = 100.0, payload: str = "Comet", **kw):
    return GroupWitness(
        **(
            dict(
                index=3,
                label=f"Trigger ({payload} by {COEA})",
                gem_name=COEA,
                gems=[COEA, payload, "Cold Mastery"],
                is_meta=True,
                average_damage=avg,
                trigger_rate=rate,
                mana_cost=mana,
                trigger_source=source,
            )
            | kw
        )
    )


def test_negative_controls_block_unverified_one_button_triggered_and_ineligible_drivers(game_data, monkeypatch):
    gd = game_data
    main_w = GroupWitness(1, "Comet", "Comet", speed=0.5, action_rate=0.5, mana_cost=100.0)
    fb_w = GroupWitness(2, "Trigger (Driver: Frost Bomb)", "Frost Bomb", speed=0.25, action_rate=2.0, cooldown=4.0, mana_cost=60.0)
    trig_w = _coea(source="FrostBomb_NO_SLOT_1_2_WS1", rate=0.5, avg=4000.0, mana=120.0)
    stats_d = dict(effectiveDPS=1000.0, speed=0.5, manaCost=100.0, mana=1500.0, manaUnreserved=1500.0, manaRegen=500.0)

    # 1. Closed `second_skill_budgeted` rule grants STRICTLY 0 credit!
    ev = _ev(main_w, fb_w, trig_w, stats_d=stats_d)
    # Default live verified registry has `second_skill_budgeted` supported and pays budgeted lift:
    paid_live, note_live = triggered_stats(gd, gd.find_gem("Comet"), ev, lambda *_: ev)
    assert paid_live.effective_dps > ev.stats.effective_dps and "Frost Bomb" in note_live

    # Explicitly closing `second_skill_budgeted` grants strictly 0 credit:
    _disable_second_driver(monkeypatch)
    assert triggered_stats(gd, gd.find_gem("Comet"), ev, lambda *_: ev) == (ev.stats, "")

    # Re-enable `second_skill_budgeted` for the remaining structural negative controls:
    _enable_second_driver(monkeypatch)

    # 2. 1-button mode strictly rejects 2nd driver (`0` lift), even when `second_skill_budgeted` is enabled!
    assert triggered_stats(gd, gd.find_gem("Comet"), ev, lambda *_: ev, one_button=True) == (ev.stats, "")
    assert et.paid_stats(gd, gd.find_gem("Comet"), ev, ev.stats, one_button=True) == (ev.stats, "")

    # Sanity: 1-button mode STILL allows the main skill itself to feed CoEA.
    ev_main = _ev(
        main_w,
        _coea(source="Comet_NO_SLOT_1_1_WS1", rate=0.5, avg=4000.0, mana=120.0),
        stats_d=stats_d,
    )
    paid_1b, note_1b = triggered_stats(gd, gd.find_gem("Comet"), ev_main, lambda *_: ev_main, one_button=True)
    assert paid_1b.effective_dps == pytest.approx(1000.0 + 0.5 * 4000.0) and "Comet" in note_1b

    # 3. Triggered skill as driver (`driver.trigger_rate > 0`) MUST be rejected (client KeywordPopups 153!).
    triggered_drv = GroupWitness(
        2, "Trigger (Driver: Spark)", "Spark", speed=2.0, action_rate=2.0, trigger_rate=0.5, mana_cost=40.0
    )
    ev_trig_drv = _ev(main_w, triggered_drv, _coea(source="Spark_NO_SLOT_1_2_WS1", rate=1.0, avg=4000.0), stats_d=stats_d)
    assert triggered_stats(gd, gd.find_gem("Comet"), ev_trig_drv, lambda *_: ev_trig_drv) == (ev_trig_drv.stats, "")

    # 4. Ineligible driver flags / labels / weapon sets / zero speed -> strictly 0 lift!
    for bad_kw in (
        dict(is_meta=True),
        dict(is_reservation=True),
        dict(is_herald=True),
        dict(is_minion=True),
        dict(is_curse=True),
        dict(is_mark=True),
        dict(included_in_full_dps=True),
        dict(weapon_set=2),
        dict(speed=0.0, action_rate=0.0),
        dict(label="Clear (Spark)"),
        dict(label="Set-2 Clear (Spark)"),
        dict(label="Travel (Spark)"),
    ):
        bad_drv = GroupWitness(
            **(dict(index=2, label="Spark", gem_name="Spark", speed=2.0, action_rate=2.0, mana_cost=40.0) | bad_kw)
        )
        ev_bad = _ev(main_w, bad_drv, _coea(source="Spark_NO_SLOT_1_2_WS1", rate=1.0, avg=4000.0), stats_d=stats_d)
        assert triggered_stats(gd, gd.find_gem("Comet"), ev_bad, lambda *_: ev_bad) == (ev_bad.stats, ""), bad_kw


def test_zero_free_energy_invariant_rejects_mana_starved_and_net_negative_drivers(game_data, monkeypatch):
    gd = game_data
    _enable_second_driver(monkeypatch)

    main_w = GroupWitness(1, "Comet", "Comet", speed=0.5, action_rate=0.5, mana_cost=60.0)
    spark_w = GroupWitness(2, "Trigger (Driver: Spark)", "Spark", speed=2.0, action_rate=2.0, mana_cost=50.0)

    # 1. Net-negative DPS trade-off: main skill deals 5000 DPS, Spark->CoEA triggers 1.0/s * 2000 = 2000 DPS (< 5000).
    # Any time share u > 0 loses 5000*u and gains only 2000*u -> strictly net loss -> returns 0 lift!
    ev_loss = _ev(
        main_w,
        spark_w,
        _coea(source="Spark_NO_SLOT_1_2_WS1", rate=1.0, avg=2000.0, mana=100.0),
        stats_d=dict(effectiveDPS=5000.0, speed=0.5, manaCost=60.0, mana=2000.0, manaUnreserved=2000.0, manaRegen=1000.0),
    )
    assert triggered_stats(gd, gd.find_gem("Comet"), ev_loss, lambda *_: ev_loss) == (ev_loss.stats, "")

    # 2. Mana-starved build: main spends 30 Mana/s (100% sustainable on 35 Mana/s income);
    # adding Spark (100/s) + Comet trigger (400/s) crashes Mana sustainability -> sustained DPS drops below baseline -> 0 lift!
    ev_starved = _ev(
        main_w,
        spark_w,
        _coea(source="Spark_NO_SLOT_1_2_WS1", rate=1.0, avg=2500.0, mana=400.0),
        stats_d=dict(effectiveDPS=1000.0, speed=0.5, manaCost=60.0, mana=300.0, manaUnreserved=300.0, manaRegen=30.0),
    )
    assert triggered_stats(gd, gd.find_gem("Comet"), ev_starved, lambda *_: ev_starved) == (ev_starved.stats, "")

    # 3. Severely Mana-starved build (already below 0.15 floor): must STILL reject massive Mana overspend (no 0.15-floor free Energy!).
    ev_deep_starved = _ev(
        main_w,
        spark_w,
        _coea(source="Spark_NO_SLOT_1_2_WS1", rate=1.0, avg=1500.0, mana=2000.0),
        stats_d=dict(effectiveDPS=1000.0, speed=0.5, manaCost=600.0, mana=100.0, manaUnreserved=100.0, manaRegen=10.0),
    )
    assert triggered_stats(gd, gd.find_gem("Comet"), ev_deep_starved, lambda *_: ev_deep_starved) == (ev_deep_starved.stats, "")


def test_positive_control_cooldown_driver_frost_bomb_pays_exact_time_and_mana(game_data, monkeypatch):
    """Frost Bomb (4s CD, 0.5s cast -> u_max = 0.125) deducts 12.5% main time and charges main + Frost Bomb + Comet Mana."""
    gd = game_data
    _enable_second_driver(monkeypatch)

    # Main skill: Fireball (hit skill, 1000 DPS, 2.0/s, 20 Mana/cast -> 40 Mana/s).
    # Frost Bomb: 4.0s CD, 0.5s cast (action_rate=2.0 -> u_max = 0.5 / 4.0 = 0.125, rate_src = 0.25/s), 80 Mana/cast.
    # CoEA + Comet: trigger_rate = 0.4/s at full Frost Bomb CD uptime, avg = 3000, mana = 200.
    main_w = GroupWitness(1, "Fireball", "Fireball", speed=2.0, action_rate=2.0, mana_cost=20.0)
    fb_w = GroupWitness(2, "Trigger (Driver: Frost Bomb)", "Frost Bomb", speed=0.25, action_rate=2.0, cooldown=4.0, mana_cost=80.0)
    trig_w = _coea(source="FrostBomb_NO_SLOT_1_2_WS1", rate=0.4, avg=3000.0, mana=200.0)
    ev = _ev(
        main_w,
        fb_w,
        trig_w,
        stats_d=dict(effectiveDPS=1000.0, speed=2.0, manaCost=20.0, mana=2000.0, manaUnreserved=2000.0, manaRegen=500.0),
    )

    paid, note = triggered_stats(gd, gd.find_gem("Fireball"), ev, lambda *_: ev)
    # Exact 12.5% time deducted from Fireball (share_main = 0.875) + 0.4/s * 3000 Comet
    expected_dps = 0.875 * 1000.0 + 0.4 * 3000.0
    # Exact combined Mana/s: 0.875 * 40 + 0.25 * 80 + 0.4 * 200 = 35 + 20 + 80 = 135 Mana/s
    expected_mana_ps = 0.875 * (20.0 * 2.0) + 0.25 * 80.0 + 0.4 * 200.0
    assert paid.effective_dps == pytest.approx(expected_dps)
    assert paid.mana_cost * paid.speed == pytest.approx(expected_mana_ps)
    assert paid.pack_share * paid.effective_dps == pytest.approx(1000.0)
    assert "Frost Bomb" in note and "Comet" in note and ("12%" in note or "13%" in note)

    # Boss-only: pack=True must leave stats unchanged!
    assert triggered_stats(gd, gd.find_gem("Fireball"), ev, lambda *_: ev, pack=True) == (ev.stats, "")


def test_positive_control_dot_main_essence_drain_preserves_dot_uptime_at_refresh_share(game_data, monkeypatch):
    """Essence Drain (5.87s duration, 1.7/s -> refresh_share ~0.10) preserves 100% DoT uptime while paying full driver+trigger Mana."""
    gd = game_data
    _enable_second_driver(monkeypatch)

    ed_speed = 1.7
    ed_dur = 5.87
    refresh_share = (1.0 / ed_speed) / ed_dur  # ~0.1002
    u_sweet = 1.0 - refresh_share  # ~0.8998

    ed_w = GroupWitness(1, "Essence Drain", "Essence Drain", speed=ed_speed, action_rate=ed_speed, duration=ed_dur, mana_cost=50.0)
    # 1. Fast Spark driver with verified Spark repeat-hit scaling (duration=3.5, proj_speed=2.5, proj_count=12)
    spark_w = GroupWitness(
        2,
        "Trigger (Driver: Spark)",
        "Spark",
        speed=2.5,
        action_rate=2.5,
        duration=3.5,
        projectile_speed_mod=2.5,
        projectile_count=12.0,
        mana_cost=40.0,
    )
    spark_mult = sh.boss_hit_multiplier(3.5, 2.5, 12.0)
    assert spark_mult > 1.25
    trig_spark = _coea(source="Spark_NO_SLOT_1_2_WS1", rate=0.5, avg=4000.0, mana=180.0)
    ev_ed_spark = _ev(
        ed_w,
        spark_w,
        trig_spark,
        stats_d=dict(
            effectiveDPS=10000.0,
            totalDotDPS=10000.0,
            speed=ed_speed,
            skillDuration=ed_dur,
            manaCost=50.0,
            mana=3000.0,
            manaUnreserved=3000.0,
            manaRegen=1000.0,
        ),
    )

    paid, note = triggered_stats(gd, gd.find_gem("Essence Drain"), ev_ed_spark, lambda *_: ev_ed_spark)
    # At u = 1 - refresh_share (~0.8998): 100% of 10,000 DoT DPS is preserved + u_sweet * 0.5 * spark_mult * 4000!
    expected_rate = u_sweet * 0.5 * spark_mult
    expected_dps = 10000.0 + expected_rate * 4000.0
    expected_mana_ps = refresh_share * (50.0 * ed_speed) + (u_sweet * 2.5) * 40.0 + expected_rate * 180.0
    assert paid.effective_dps == pytest.approx(expected_dps, rel=1e-4)
    assert paid.mana_cost * paid.speed == pytest.approx(expected_mana_ps, rel=1e-4)
    assert "Spark" in note and "Comet" in note

    # 2. Mixed Hit (20%) + DoT (80%) Essence Drain with Frost Bomb (u_max = 0.125):
    # Only the 20% hit portion scales down by (1 - 0.125 = 0.875); 80% DoT stays at 100% uptime!
    fb_w = GroupWitness(2, "Trigger (Driver: Frost Bomb)", "Frost Bomb", speed=0.25, action_rate=2.0, cooldown=4.0, mana_cost=80.0)
    trig_fb = _coea(source="FrostBomb_NO_SLOT_1_2_WS1", rate=0.4, avg=3000.0, mana=150.0)
    ev_ed_fb = _ev(
        ed_w,
        fb_w,
        trig_fb,
        stats_d=dict(
            effectiveDPS=10000.0,
            totalDotDPS=8000.0,
            speed=ed_speed,
            skillDuration=ed_dur,
            manaCost=50.0,
            mana=3000.0,
            manaUnreserved=3000.0,
            manaRegen=1000.0,
        ),
    )
    paid_fb, _ = triggered_stats(gd, gd.find_gem("Essence Drain"), ev_ed_fb, lambda *_: ev_ed_fb)
    expected_fb_dps = 10000.0 * (0.80 * 1.0 + 0.20 * 0.875) + 0.4 * 3000.0
    # Mana cost of main pays max(refresh_share, 1 - u) = 0.875
    expected_fb_mana = 0.875 * (50.0 * ed_speed) + 0.25 * 80.0 + 0.4 * 150.0
    assert paid_fb.effective_dps == pytest.approx(expected_fb_dps, rel=1e-4)
    assert paid_fb.mana_cost * paid_fb.speed == pytest.approx(expected_fb_mana, rel=1e-4)


def test_positive_control_hit_main_comet_trades_off_linearly_with_spark_driver(game_data, monkeypatch):
    """Non-DoT hit main skill (Comet) trades off cast share linearly (1 - u) for Spark driver share u."""
    gd = game_data
    _enable_second_driver(monkeypatch)

    # Comet: 1000 DPS, 0.5/s, 100 Mana/cast (50 Mana/s).
    # Spark (base 2.0s dur, 1.0x proj speed -> spark_mult=1.0): 2.0/s, 40 Mana/cast (80 Mana/s at u=1).
    # CoEA + Comet: trigger_rate = 1.0/s at u=1, avg = 3000, mana = 200 -> at u=1: 3000 DPS, 280 Mana/s.
    comet_w = GroupWitness(1, "Comet", "Comet", speed=0.5, action_rate=0.5, mana_cost=100.0)
    spark_w = GroupWitness(2, "Trigger (Driver: Spark)", "Spark", speed=2.0, action_rate=2.0, duration=2.0, projectile_speed_mod=1.0, projectile_count=9.0, mana_cost=40.0)
    trig_w = _coea(source="Spark_NO_SLOT_1_2_WS1", rate=1.0, avg=3000.0, mana=200.0)

    # Case A: Abundant Mana -> optimal u* = 1.0 (0% self-cast Comet + 100% Spark->CoEA = 3000 DPS, 280 Mana/s).
    ev_rich = _ev(
        comet_w,
        spark_w,
        trig_w,
        stats_d=dict(effectiveDPS=1000.0, speed=0.5, manaCost=100.0, mana=3000.0, manaUnreserved=3000.0, manaRegen=1000.0),
    )
    paid_rich, _ = triggered_stats(gd, gd.find_gem("Comet"), ev_rich, lambda *_: ev_rich)
    assert paid_rich.effective_dps == pytest.approx(3000.0)
    assert paid_rich.mana_cost * paid_rich.speed == pytest.approx(2.0 * 40.0 + 1.0 * 200.0)

    # Case B: Tight Mana (avail = 165 Mana/s): at u=0.50 -> mana_ps = 0.5*50 + 0.5*80 + 0.5*200 = 165 (100% sustainable!),
    # dps = 0.5*1000 + 0.5*3000 = 2000; whereas u=1.0 needs 280 Mana/s -> throttled to 165/280 * 3000 = 1767.9 < 2000!
    ev_tight = _ev(
        comet_w,
        spark_w,
        trig_w,
        stats_d=dict(effectiveDPS=1000.0, speed=0.5, manaCost=100.0, mana=900.0, manaUnreserved=900.0, manaRegen=150.0),
    )
    paid_tight, note_tight = triggered_stats(gd, gd.find_gem("Comet"), ev_tight, lambda *_: ev_tight)
    assert paid_tight.effective_dps == pytest.approx(0.5 * 1000.0 + 0.5 * 3000.0)
    assert paid_tight.mana_cost * paid_tight.speed == pytest.approx(165.0)
    assert "50%" in note_tight


def test_data_driven_second_driver_picker_and_live_pob2_witness(game_data, pob_worker, monkeypatch):
    gd = game_data
    # Data-driven picker finds fast repeatable elemental drivers for slow/DoT skills without hardcoded names
    drv_ed = et._pick_second_driver(gd, gd.find_gem("Essence Drain"), COEA, 95, {"Essence Drain"})
    drv_comet = et._pick_second_driver(gd, gd.find_gem("Comet"), COEA, 95, {"Comet"})
    assert drv_ed is not None and et.can_drive(drv_ed) and "spell" in drv_ed.tags
    assert drv_comet is not None and et.can_drive(drv_comet) and "spell" in drv_comet.tags
    assert drv_ed.name != "Essence Drain" and drv_comet.name != "Comet"

    # Live PoB2 Preview witness check: Essence Drain (statSet=2 Chaos DoT) + Spark + CoEA Comet
    cls = next(c for c in gd.classes.values() if c.name == "Witch")
    ed = gd.find_gem("Essence Drain")
    spark = gd.find_gem("Spark")
    coea = gd.find_gem(COEA)
    comet = gd.find_gem("Comet")
    items = [
        dict(
            slot="Weapon 1",
            raw=(
                "Rarity: RARE\nTest Staff\nRoaring Staff\nImplicits: 0\n"
                "80% more Spell Damage\n"
                "+4 to Level of all Spell Skills\n"
                "300% increased chance to Shock\n"
                "200% increased Mana Regeneration Rate\n"
                "+1000 to maximum Mana"
            ),
        )
    ]
    spec = dict(
        classId=cls.id,
        level=95,
        nodes=[],
        items=items,
        mainSocketGroup=1,
        config=dict(HONEST_BOSS_CONFIG),
        includeGroupWitness=True,
        skills=[
            dict(label="Essence Drain", enabled=True, includeInFullDPS=True, gems=[dict(id=ed.id, name=ed.name, level=20, quality=0, statSet=2)]),
            dict(label=f"{et.DRIVER_LABEL}Spark)", enabled=True, includeInFullDPS=False, gems=[dict(id=spark.id, name=spark.name, level=20, quality=0)]),
            dict(
                label=f"{et.LABEL}Comet by {COEA})",
                enabled=True,
                includeInFullDPS=False,
                mainActiveSkill=2,
                pinMainActiveSkill=True,
                gems=[dict(id=coea.id, name=coea.name, level=20, quality=0), dict(id=comet.id, name=comet.name, level=20, quality=0)],
            ),
        ],
    )
    # trigger_group must return the CoEA host group, never the DRIVER_LABEL group!
    assert et.trigger_group(spec) is spec["skills"][2]

    ev = pob_worker.evaluate_spec(spec)
    assert ev.ok, ev.error
    w_trig = next(w for w in ev.group_witnesses if w.gem_name == COEA)
    assert w_trig.trigger_rate > 0 and w_trig.trigger_source.startswith("Spark_")

    # Closed `second_skill_budgeted` -> strictly 0 lift on live PoB2 evaluation
    _disable_second_driver(monkeypatch)
    assert et.paid_stats(gd, ed, ev, ev.stats) == (ev.stats, "")

    # Open `second_skill_budgeted` -> paid budgeted lift (and 0 in 1-button mode)
    _enable_second_driver(monkeypatch)
    assert et.paid_stats(gd, ed, ev, ev.stats, one_button=True) == (ev.stats, "")
    paid, note = et.paid_stats(gd, ed, ev, ev.stats, one_button=False)
    assert paid.effective_dps > ev.stats.effective_dps
    assert "Spark" in note and "Comet" in note


def test_trials_screens_second_driver_for_dot_main_and_skips_in_one_button(game_data, pob_worker, monkeypatch):
    """trials() discovers a 2nd-skill driver for Chaos DoT Essence Drain when open, and skips it in 1-button mode."""
    gd = game_data
    ed = gd.find_gem("Essence Drain")
    cls = next(c for c in gd.classes.values() if c.name == "Witch")
    items = [
        dict(
            slot="Weapon 1",
            raw=(
                "Rarity: RARE\nTest Staff\nRoaring Staff\nImplicits: 0\n"
                "80% more Spell Damage\n"
                "+4 to Level of all Spell Skills\n"
                "300% increased chance to Shock\n"
                "200% increased Mana Regeneration Rate\n"
                "+1200 to maximum Mana\n"
                "+120 to Spirit"
            ),
        )
    ]
    base_spec = dict(
        classId=cls.id,
        level=95,
        nodes=[],
        items=items,
        mainSocketGroup=1,
        config=dict(HONEST_BOSS_CONFIG),
        skills=[
            dict(
                label="Essence Drain",
                enabled=True,
                includeInFullDPS=True,
                gems=[dict(id=ed.id, name=ed.name, level=20, quality=0, statSet=2)],
            )
        ],
    )
    b = NS(gem=ed, tier=NS(character_level=95, gem_level=20, gem_quality=0))
    # Narrow host/payload screen for fast deterministic test execution
    monkeypatch.setattr(et, "HOSTS", (COEA,))
    orig_is_payload = et.is_payload
    monkeypatch.setattr(et, "is_payload", lambda g_d, g: bool(g and g.name == "Comet" and orig_is_payload(g_d, g)))
    monkeypatch.setattr(et, "SWAPS", 0)
    monkeypatch.setattr(et, "LINKS", 2)

    # Closed `second_skill_budgeted` -> Essence Drain alone generates 0 elemental ailment Energy -> no trial yielded.
    _disable_second_driver(monkeypatch)
    assert list(et.trials(pob_worker, gd, b, base_spec, one_button=False)) == []

    # Open `second_skill_budgeted` -> 1-button still yields nothing, 2-button yields `Comet by CoEA via <driver>`!
    _enable_second_driver(monkeypatch)
    assert list(et.trials(pob_worker, gd, b, base_spec, one_button=True)) == []
    found = list(et.trials(pob_worker, gd, b, base_spec, one_button=False))
    assert len(found) == 1
    label, trial_spec = found[0]
    assert "Comet" in label and COEA in label and "via" in label
    assert any(str(g.get("label", "")).startswith(et.DRIVER_LABEL) for g in trial_spec["skills"])
    assert et.trigger_group(trial_spec) is not None

