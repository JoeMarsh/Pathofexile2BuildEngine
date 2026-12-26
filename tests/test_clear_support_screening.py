"""Tests for Component 2D: data-driven map-clear & repeat-hit support screening."""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace as NS
from typing import Any

import pytest

from poe2_engine import spark_hits as sh
from poe2_engine.clear_support_screen import (
    CoverageDelta,
    classify_support_row_deltas,
    screen_clear_support_swaps,
    select_clear_and_repeat_candidates,
)
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.optimizer import HONEST_BOSS_CONFIG
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, PoBWorker
from poe2_engine.rotation_optimizer import (
    optimize_clear_rotation,
    rescore_main_supports_for_witnessed_state,
)


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def _pick_base(gd: Any, item_type: str) -> str:
    row = gd.bases_by_type[item_type][0]
    return row["name"] if isinstance(row, dict) else row.name


def _make_ev(stats: BuildStats, main_skill: str = "Fireball") -> EvaluationResult:
    return EvaluationResult(
        ok=True,
        character_level=90,
        class_name="Sorceress",
        ascendancy_name="Stormweaver",
        main_skill_name=main_skill,
        used_passives=0,
        used_ascendancy=0,
        stats=stats,
    )


def _caster_spec(
    gd: Any,
    skill_name: str,
    supports: list[str] = (),
    *,
    cast_speed_pct: int = 50,
    mana_regen: int = 400,
    extra_items: list[dict[str, str]] = (),
) -> dict[str, Any]:
    wand_base = _pick_base(gd, "Wand")
    body_base = _pick_base(gd, "Body Armour")
    gem = gd.gems_by_name[skill_name]
    gem_entries = [{"id": gem.id, "name": gem.name, "level": 20, "quality": 0, "enabled": True}]
    for sn in supports:
        sg = gd.gems_by_name[sn]
        gem_entries.append({"id": sg.id, "name": sg.name, "level": 1, "quality": 0, "enabled": True})
    items = [
        {
            "slot": "Weapon 1",
            "raw": (
                f"Rarity: RARE\nTest Wand\n{wand_base}\nImplicits: 0\n"
                f"{cast_speed_pct}% increased Cast Speed\n80% increased Spell Damage\n"
                "+3 to Level of all Spell Skills"
            ),
        },
        {
            "slot": "Body Armour",
            "raw": (
                f"Rarity: RARE\nTest Robe\n{body_base}\nImplicits: 0\n"
                "+120 to maximum Life\n+800 to maximum Mana\n"
                f"{mana_regen}% increased Mana Regeneration Rate\n"
                "+100 to Intelligence\n+100 to Dexterity\n+100 to Strength"
            ),
        },
        *extra_items,
    ]
    return {
        "level": 90,
        "classId": 7,
        "ascendancyId": 1,
        "nodes": [],
        "items": items,
        "skills": [
            {
                "label": "Main",
                "enabled": True,
                "includeInFullDPS": True,
                "gems": gem_entries,
            }
        ],
        "mainSocketGroup": 1,
        "config": dict(HONEST_BOSS_CONFIG),
        "includeExports": False,
    }


def test_lua_bridge_score_supports_exports_projectile_speed_and_duration_live(gd):
    """Live PoB2 Preview test: ENGINE_SCORE_SUPPORTS exports projectileSpeedMod & skillDuration."""
    spark = gd.gems_by_name["Spark"]
    probe_names = [
        "Prolonged Duration II",
        "Projectile Acceleration",
        "Vilenta's Propulsion",
        "Controlled Destruction",
        "Chain III",
        "Pierce III",
        "Fork",
    ]
    probe_ids = [gd.gems_by_name[n].id for n in probe_names]
    spec = _caster_spec(gd, "Spark", cast_speed_pct=60)

    with closing(PoBWorker()) as worker:
        ev = worker.evaluate_spec(spec)
        assert ev.ok, ev.error
        base_dur = ev.stats.skill_duration
        base_pspd = ev.stats.projectile_speed_mod
        assert base_dur >= 1.9
        assert base_pspd == pytest.approx(1.0, abs=0.05)

        res = worker.score_supports(
            candidate_ids=probe_ids,
            socket_group_index=1,
            support_level=1,
            support_quality=0,
        )
        assert res.get("ok") and res.get("scores")
        by_name = {row["name"]: row for row in res["scores"].values()}

        assert by_name["Prolonged Duration II"]["skillDuration"] > base_dur + 0.45
        assert by_name["Projectile Acceleration"]["projectileSpeedMod"] > base_pspd + 0.25
        assert by_name["Vilenta's Propulsion"]["projectileSpeedMod"] > base_pspd + 0.25
        assert by_name["Controlled Destruction"]["skillDuration"] == pytest.approx(base_dur, rel=0.02)
        assert by_name["Controlled Destruction"]["projectileSpeedMod"] == pytest.approx(base_pspd, rel=0.02)

        # Data-driven classification directly on live PoB2 rows (zero hardcoded names)
        deltas = classify_support_row_deltas(spark, ev.stats, res["scores"], game_data=gd)
        d_by_name = {d.support_name: d for d in deltas}

        # Coverage supports automatically flagged
        for cov_name in ("Chain III", "Pierce III", "Fork"):
            d = d_by_name[cov_name]
            assert isinstance(d, CoverageDelta)
            assert d.is_coverage_support is True, f"{cov_name}: {d}"
            assert d.coverage_ratio > 1.05
            assert d.pack_throughput_ratio > 1.05

        # Spark repeat-hit supports automatically flagged via verified spark_repeat_hits
        for rep_name in ("Prolonged Duration II", "Projectile Acceleration", "Vilenta's Propulsion"):
            d = d_by_name[rep_name]
            assert d.is_repeat_hit_support is True, f"{rep_name}: {d}"
            assert d.spark_repeat_ratio > 1.02
            assert d.boss_effective_ratio > 1.02

        # Flat DPS support is neither coverage nor repeat-hit
        cd = d_by_name["Controlled Destruction"]
        assert cd.is_coverage_support is False
        assert cd.is_repeat_hit_support is False
        assert cd.dps_ratio > 1.10

        # Candidate selection returns both lists cleanly and keeps non-lineage fallback alongside Lineage
        repeat_gems, clear_gems = select_clear_and_repeat_candidates(
            spark, ev.stats, res["scores"], gd, max_clear=6, max_repeat=6
        )
        repeat_names = [g.name for g in repeat_gems]
        clear_names = [g.name for g in clear_gems]
        assert "Prolonged Duration II" in repeat_names
        assert "Projectile Acceleration" in repeat_names
        assert "Vilenta's Propulsion" in repeat_names
        assert clear_names[:2] == ["Chain III", "Fork"]
        assert "Pierce III" in clear_names


def test_classify_aoe_coverage_and_non_spark_negative_control_live(gd, monkeypatch):
    """Positive control for Magnified Area II on AoE skills + negative controls on non-Spark & closed rule."""
    ice_nova = gd.gems_by_name["Ice Nova"]
    fireball = gd.gems_by_name["Fireball"]
    spark = gd.gems_by_name["Spark"]

    with closing(PoBWorker()) as worker:
        # 1. AoE skill (Ice Nova): Magnified Area II automatically flagged as coverage support
        ev_nova = worker.evaluate_spec(_caster_spec(gd, "Ice Nova"))
        assert ev_nova.ok
        res_nova = worker.score_supports(
            candidate_ids=[
                gd.gems_by_name["Magnified Area II"].id,
                gd.gems_by_name["Controlled Destruction"].id,
            ],
            socket_group_index=1,
            support_level=1,
            support_quality=0,
        )
        nova_deltas = {
            d.support_name: d
            for d in classify_support_row_deltas(ice_nova, ev_nova.stats, res_nova["scores"], game_data=gd)
        }
        assert nova_deltas["Magnified Area II"].is_coverage_support is True
        assert nova_deltas["Magnified Area II"].coverage_ratio > 1.05
        assert nova_deltas["Magnified Area II"].spark_repeat_ratio == pytest.approx(1.0)
        assert nova_deltas["Controlled Destruction"].is_coverage_support is False

        # 2. Non-Spark projectile spell (Fireball): Chain/Pierce/Fork flagged as coverage,
        #    while Duration / ProjSpeed NEVER get spark_repeat_ratio credit!
        ev_fb = worker.evaluate_spec(_caster_spec(gd, "Fireball", cast_speed_pct=60))
        assert ev_fb.ok
        res_fb = worker.score_supports(
            candidate_ids=[
                gd.gems_by_name["Chain III"].id,
                gd.gems_by_name["Pierce III"].id,
                gd.gems_by_name["Fork"].id,
                gd.gems_by_name["Projectile Acceleration"].id,
                gd.gems_by_name["Vilenta's Propulsion"].id,
            ],
            socket_group_index=1,
            support_level=1,
            support_quality=0,
        )
        fb_deltas = {
            d.support_name: d
            for d in classify_support_row_deltas(fireball, ev_fb.stats, res_fb["scores"], game_data=gd)
        }
        for cov_name in ("Chain III", "Pierce III", "Fork"):
            assert fb_deltas[cov_name].is_coverage_support is True
        for speed_name in ("Projectile Acceleration", "Vilenta's Propulsion"):
            assert fb_deltas[speed_name].spark_repeat_ratio == pytest.approx(1.0)
            assert fb_deltas[speed_name].is_repeat_hit_support is False

    # 3. Negative control: closing `spark_repeat_hits` immediately zeroes Spark repeat ratio to 1.0
    monkeypatch.setattr("poe2_engine.official_credit.allowed", lambda rule, *a, **k: rule != sh.RULE)
    base_spark = BuildStats.from_dict({
        "effectiveDPS": 1000.0,
        "speed": 3.0,
        "skillDuration": 2.01,
        "projectileSpeedMod": 1.0,
        "projectileCount": 9.0,
    })
    synthetic_rows = {
        gd.gems_by_name["Prolonged Duration II"].id: {
            "id": gd.gems_by_name["Prolonged Duration II"].id,
            "name": "Prolonged Duration II",
            "dps": 1000.0,
            "skillDuration": 3.8,
            "projectileSpeedMod": 2.2,
            "projectileCount": 9.0,
            "speed": 3.0,
        },
    }
    closed_deltas = classify_support_row_deltas(spark, base_spark, synthetic_rows, game_data=gd)
    assert len(closed_deltas) == 1
    assert closed_deltas[0].spark_repeat_ratio == pytest.approx(1.0)
    assert closed_deltas[0].is_repeat_hit_support is False


def test_screen_clear_support_swaps_accepts_clear_and_repeat_swaps_and_rejects_bad_swaps(gd):
    """Live + controlled tests for screen_clear_support_swaps acceptance & rejection gates."""
    tier = BUDGET_TIERS["endgame"]
    fireball = gd.gems_by_name["Fireball"]
    spark = gd.gems_by_name["Spark"]
    chain3 = gd.gems_by_name["Chain III"]
    fork_gem = gd.gems_by_name["Fork"]
    cd_gem = gd.gems_by_name["Controlled Destruction"]
    fire_mast = gd.gems_by_name["Fire Mastery"]
    cons_cast = gd.gems_by_name["Considered Casting"]
    rapid_cast = gd.gems_by_name["Rapid Casting II"]
    l_mast = gd.gems_by_name["Lightning Mastery"]
    l_attune = gd.gems_by_name["Lightning Attunement"]
    prolonged2 = gd.gems_by_name["Prolonged Duration II"]
    vilenta = gd.gems_by_name["Vilenta's Propulsion"]

    with closing(PoBWorker()) as worker:
        # Positive control 1: Fireball with 5 supports swaps the weakest non-required support
        # (Arcane Surge) for Chain III (+39% pack clear lift, full boss DPS retention, beats Fork)
        arcane_surge = gd.gems_by_name["Arcane Surge"]
        fb_cur = [cd_gem, rapid_cast, cons_cast, fire_mast, arcane_surge]
        fb_spec = _caster_spec(gd, "Fireball", [g.name for g in fb_cur])
        ev_fb = worker.evaluate_spec(fb_spec)
        assert ev_fb.ok
        swapped = screen_clear_support_swaps(
            worker,
            gd,
            fb_spec,
            fireball,
            fb_cur,
            [chain3, fork_gem],
            tier=tier,
            boss_threshold=0.80,
            pack_gain_threshold=1.25,
        )
        assert swapped is not None
        new_sups, info = swapped
        assert len(new_sups) == len(fb_cur)
        assert any(g.name == "Chain III" for g in new_sups)
        assert info["replaced"] == "Arcane Surge"
        assert info["reason"] == "pack_clear_lift"
        assert info["pack_ratio"] >= 1.25
        assert info["boss_ratio"] >= 0.80

        # Negative control 1a: Default boss_threshold (0.80) rejects Multishot II (-40% less damage -> ~0.60x boss DPS)
        rejected_multishot = screen_clear_support_swaps(
            worker,
            gd,
            fb_spec,
            fireball,
            fb_cur,
            [gd.gems_by_name["Multishot II"]],
            tier=tier,
            boss_threshold=0.80,
            pack_gain_threshold=1.25,
        )
        assert rejected_multishot is None

        # Negative control 1b: 5 strong DPS supports — replaces lowest-marginal DPS support (Rapid Casting II)
        # when boss_threshold=0.80 allows 0.88x retention, and REJECTS when boss_threshold=0.95 is violated!
        fb_heavy = [cd_gem, rapid_cast, cons_cast, fire_mast, gd.gems_by_name["Fire Attunement"]]
        fb_heavy_spec = _caster_spec(gd, "Fireball", [g.name for g in fb_heavy])
        assert worker.evaluate_spec(fb_heavy_spec).ok
        heavy_ok = screen_clear_support_swaps(
            worker,
            gd,
            fb_heavy_spec,
            fireball,
            fb_heavy,
            [chain3],
            tier=tier,
            boss_threshold=0.80,
            pack_gain_threshold=1.20,
        )
        assert heavy_ok is not None
        assert heavy_ok[1]["replaced"] == "Rapid Casting II"
        assert 0.80 <= heavy_ok[1]["boss_ratio"] < 0.95
        heavy_rejected = screen_clear_support_swaps(
            worker,
            gd,
            fb_heavy_spec,
            fireball,
            fb_heavy,
            [chain3],
            tier=tier,
            boss_threshold=0.95,
            pack_gain_threshold=1.20,
        )
        assert heavy_rejected is None

        # Negative control 2: All current supports marked required prevents illegal replacement
        rejected_req = screen_clear_support_swaps(
            worker,
            gd,
            fb_spec,
            fireball,
            fb_cur,
            [chain3],
            tier=tier,
            required_supports=[g.name for g in fb_cur],
        )
        assert rejected_req is None

        # Positive control 2: Spark with an open slot / cast speed accepts Prolonged Duration II as a
        # boss effective DPS improvement via verified `spark_repeat_hits`!
        sp_cur = [cd_gem, rapid_cast, l_mast, l_attune]  # 4 of 5 slots -> open 5th slot
        sp_spec = _caster_spec(gd, "Spark", [g.name for g in sp_cur], cast_speed_pct=60)
        ev_sp = worker.evaluate_spec(sp_spec)
        assert ev_sp.ok
        sp_swap = screen_clear_support_swaps(
            worker,
            gd,
            sp_spec,
            spark,
            sp_cur,
            [prolonged2],
            tier=tier,
        )
        assert sp_swap is not None
        sp_new, sp_info = sp_swap
        assert any(g.name == "Prolonged Duration II" for g in sp_new)
        assert sp_info["reason"] == "boss_effective_dps"
        assert sp_info["boss_ratio"] > 1.005

        # Negative control 3: Budget / support_allowance rejects expensive Lineage support (Vilenta's Propulsion)
        expensive_econ = EconomySnapshot(
            league="Test",
            fetched_at=0.0,
            source="test",
            unique_prices_divine={"Vilenta's Propulsion": 45.0},
        )
        rejected_budget = screen_clear_support_swaps(
            worker,
            gd,
            sp_spec,
            spark,
            sp_cur,
            [vilenta],
            tier=tier,
            economy=expensive_econ,
            support_allowance=5.0,
        )
        assert rejected_budget is None

        # Positive control 3: Callable payoff_ctx override is respected for boss DPS evaluation
        sp_payoff = screen_clear_support_swaps(
            worker,
            gd,
            sp_spec,
            spark,
            sp_cur,
            [prolonged2],
            tier=tier,
            payoff_ctx=lambda ev, sups: (
                ev.stats.effective_dps * (1.20 if any(s.name == "Prolonged Duration II" for s in sups) else 1.0),
                1.0,
            ),
        )
        assert sp_payoff is not None
        assert sp_payoff[1]["boss_ratio"] >= 1.18


def test_screen_clear_support_swaps_rejects_mana_starved_swap(gd):
    """Negative control: swap that collapses Mana sustainability is rejected even with high coverage."""
    tier = BUDGET_TIERS["endgame"]
    fireball = gd.gems_by_name["Fireball"]
    chain3 = gd.gems_by_name["Chain III"]
    cd_gem = gd.gems_by_name["Controlled Destruction"]

    base_stats = BuildStats.from_dict({
        "effectiveDPS": 100_000.0,
        "speed": 3.0,
        "manaCost": 20.0,
        "mana": 500.0,
        "manaRegen": 120.0,
        "areaOfEffectMod": 1.0,
        "projectileCount": 1.0,
        "life": 3000.0,
        "spiritUnreserved": 20.0,
    })
    starved_chain_stats = replace(base_stats, chain_count=2.0, mana_cost=350.0)

    class _FakeWorker:
        def evaluate_skills_fast(self, skills, main_socket_group=1, config=None, **_kw):
            names = {g["name"] for g in skills[main_socket_group - 1]["gems"][1:]}
            st = starved_chain_stats if "Chain III" in names else base_stats
            return _make_ev(st, "Fireball")

    spec = _caster_spec(gd, "Fireball", ["Controlled Destruction"])
    res = screen_clear_support_swaps(
        _FakeWorker(),  # type: ignore[arg-type]
        gd,
        spec,
        fireball,
        [cd_gem],
        [chain3],
        tier=replace(tier, support_slots=1),
        boss_threshold=0.80,
        pack_gain_threshold=1.25,
    )
    assert res is None


def test_optimize_clear_rotation_ranks_coverage_supports_by_pack_throughput(gd):
    """Positive control: optimize_clear_rotation selects high-coverage clear supports over flat-only DPS supports."""
    tier = BUDGET_TIERS["endgame"]
    main_gem = gd.gems_by_name["Comet"]
    clear_cand = gd.gems_by_name["Fireball"]
    chain3 = gd.gems_by_name["Chain III"]
    fork_gem = gd.gems_by_name["Fork"]
    cd_gem = gd.gems_by_name["Controlled Destruction"]
    fire_mast = gd.gems_by_name["Fire Mastery"]
    fire_attune = gd.gems_by_name["Fire Attunement"]
    cons_cast = gd.gems_by_name["Considered Casting"]

    base_clear = BuildStats.from_dict({
        "effectiveDPS": 80_000.0,
        "speed": 2.0,
        "manaCost": 25.0,
        "mana": 800.0,
        "manaRegen": 150.0,
        "life": 3000.0,
        "areaOfEffectMod": 1.0,
        "projectileCount": 1.0,
        "str": 150.0,
        "dex": 150.0,
        "int": 250.0,
        "reqStr": 50.0,
        "reqDex": 50.0,
        "reqInt": 150.0,
    })
    main_stats = replace(base_clear, effective_dps=40_000.0, speed=0.6)

    class _MockClearWorker:
        def evaluate_spec(self, spec):
            return self._eval(spec["skills"])

        def evaluate_skills_fast(self, skills, main_socket_group=1, config=None, **_kw):
            return self._eval(skills)

        def _eval(self, skills):
            gems = skills[0]["gems"]
            active = gems[0]["name"]
            if active == "Comet":
                return _make_ev(main_stats, "Comet")
            sup_names = {g["name"] for g in gems[1:]}
            dps = base_clear.effective_dps
            if "Controlled Destruction" in sup_names:
                dps *= 1.18
            if "Considered Casting" in sup_names:
                dps *= 1.15
            if "Fire Mastery" in sup_names:
                dps *= 1.12
            if "Fire Attunement" in sup_names:
                dps *= 1.10
            st = replace(
                base_clear,
                effective_dps=dps,
                chain_count=2.0 if "Chain III" in sup_names else 0.0,
                fork_count=1.0 if "Fork" in sup_names else 0.0,
            )
            return _make_ev(st, active)

        def score_supports(self, candidate_ids=None, **_kw):
            # Chain III and Fork give 1.00x raw DPS (would lose under old DPS-only sort!)
            # but huge coverage_ratio (1.66x / 1.47x) -> highest pack_throughput_ratio!
            rows = {
                chain3.id: {"id": chain3.id, "name": chain3.name, "dps": 80_000.0, "chainCount": 2, "projectileCount": 1},
                fork_gem.id: {"id": fork_gem.id, "name": fork_gem.name, "dps": 80_000.0, "forkCount": 1, "projectileCount": 1},
                cd_gem.id: {"id": cd_gem.id, "name": cd_gem.name, "dps": 94_400.0, "projectileCount": 1},
                cons_cast.id: {"id": cons_cast.id, "name": cons_cast.name, "dps": 92_000.0, "projectileCount": 1},
                fire_mast.id: {"id": fire_mast.id, "name": fire_mast.name, "dps": 89_600.0, "projectileCount": 1},
                fire_attune.id: {"id": fire_attune.id, "name": fire_attune.name, "dps": 88_000.0, "projectileCount": 1},
            }
            chosen = {cid: rows[cid] for cid in (candidate_ids or ()) if cid in rows}
            return {"ok": True, "scores": chosen}

    cls = gd.classes[7]
    asc = cls.ascendancies[0]
    gear = NS(items=[], offense_profile="elemental_hit", jewel_raw="", unique_jewel_raw="", character_runes=[])
    tree_sol = NS(
        main_nodes=[],
        weapon_set1_nodes=[],
        weapon_set2_nodes=[],
        ascendancy_nodes=[],
        attribute_choices={},
        evaluation=_make_ev(main_stats, "Comet"),
        ws2_evaluation=_make_ev(main_stats, "Comet"),
    )
    verified_spec = _caster_spec(gd, "Comet")
    links_out: dict[str, dict[str, Any]] = {}

    best_gem, best_eval = optimize_clear_rotation(
        _MockClearWorker(),  # type: ignore[arg-type]
        gd,
        cls,
        asc,
        tier,
        main_gem,
        [],
        [],
        gear,
        tree_sol,
        dict(HONEST_BOSS_CONFIG),
        one_button=False,
        enable_weapon_sets=True,
        kept_partner_gem=clear_cand,
        verified_spec=verified_spec,
        links=links_out,
    )
    assert best_gem is not None and best_gem.name == "Fireball"
    assert best_eval is not None and best_eval.ok
    fb_sup_names = [g["name"] for g in links_out["Fireball"]["gems"][1:]]
    assert "Chain III" in fb_sup_names
    assert "Fork" in fb_sup_names
    assert fb_sup_names[:2] == ["Chain III", "Fork"]


def test_rescore_main_supports_uses_spark_repeat_and_preserves_coverage(gd, monkeypatch):
    """rescore_main_supports_for_witnessed_state ranks Spark repeat-hit supports & retains equipped coverage."""
    tier = BUDGET_TIERS["endgame"]
    spark = gd.gems_by_name["Spark"]
    fireball = gd.gems_by_name["Fireball"]
    cd_gem = gd.gems_by_name["Controlled Destruction"]
    rapid_cast = gd.gems_by_name["Rapid Casting II"]
    l_mast = gd.gems_by_name["Lightning Mastery"]
    l_attune = gd.gems_by_name["Lightning Attunement"]
    cons_cast = gd.gems_by_name["Considered Casting"]
    chain3 = gd.gems_by_name["Chain III"]
    prolonged2 = gd.gems_by_name["Prolonged Duration II"]

    base_spark = BuildStats.from_dict({
        "effectiveDPS": 100_000.0,
        "speed": 3.0,
        "skillDuration": 2.4,
        "projectileSpeedMod": 1.6,
        "projectileCount": 9.0,
    })

    class _MockRescoreWorker:
        def __init__(self, base_st: BuildStats, rows: dict[str, dict[str, Any]]):
            self._base = base_st
            self._rows = rows

        def evaluate_spec(self, _spec):
            return _make_ev(self._base, "Spark")

        def score_supports(self, candidate_ids=None, **_kw):
            return {
                "ok": True,
                "scores": {cid: self._rows[cid] for cid in (candidate_ids or ()) if cid in self._rows},
            }

    # 1. Spark rescore: Prolonged Duration II has 1.00x raw tooltip DPS but ~1.25x spark_repeat_ratio ->
    #    ranked ahead of weaker flat supports, AND already-equipped Chain III is preserved!
    spark_rows = {
        cd_gem.id: {"id": cd_gem.id, "name": cd_gem.name, "dps": 122_000.0, "skillDuration": 2.4, "projectileSpeedMod": 1.6, "projectileCount": 9},
        rapid_cast.id: {"id": rapid_cast.id, "name": rapid_cast.name, "dps": 118_000.0, "skillDuration": 2.4, "projectileSpeedMod": 1.6, "projectileCount": 9},
        l_mast.id: {"id": l_mast.id, "name": l_mast.name, "dps": 112_000.0, "skillDuration": 2.4, "projectileSpeedMod": 1.6, "projectileCount": 9},
        l_attune.id: {"id": l_attune.id, "name": l_attune.name, "dps": 110_000.0, "skillDuration": 2.4, "projectileSpeedMod": 1.6, "projectileCount": 9},
        cons_cast.id: {"id": cons_cast.id, "name": cons_cast.name, "dps": 108_000.0, "skillDuration": 2.4, "projectileSpeedMod": 1.6, "projectileCount": 9},
        prolonged2.id: {"id": prolonged2.id, "name": prolonged2.name, "dps": 100_000.0, "skillDuration": 3.4, "projectileSpeedMod": 1.6, "projectileCount": 9},
        chain3.id: {"id": chain3.id, "name": chain3.name, "dps": 100_000.0, "chainCount": 2, "skillDuration": 2.4, "projectileSpeedMod": 1.6, "projectileCount": 9},
    }
    spark_spec = _caster_spec(gd, "Spark", [cd_gem.name, rapid_cast.name, l_mast.name, l_attune.name, chain3.name])
    rescored_spark = rescore_main_supports_for_witnessed_state(
        _MockRescoreWorker(base_spark, spark_rows),  # type: ignore[arg-type]
        gd,
        spark_spec,
        spark,
        [cd_gem, rapid_cast, l_mast, l_attune, chain3],
        tier,
    )
    rescored_names = [g.name for g in rescored_spark]
    assert "Prolonged Duration II" in rescored_names
    assert "Chain III" in rescored_names
    assert len(rescored_names) == 5

    # 2. Negative control: when weakest picked support is 1.45x boss DPS (retaining Chain III drops boss
    #    DPS to 1.00 / 1.45 = 0.69 < 0.80), Chain III is NOT preserved!
    huge_dps_rows = {
        cd_gem.id: {"id": cd_gem.id, "name": cd_gem.name, "dps": 160_000.0, "projectileCount": 1},
        rapid_cast.id: {"id": rapid_cast.id, "name": rapid_cast.name, "dps": 155_000.0, "projectileCount": 1},
        cons_cast.id: {"id": cons_cast.id, "name": cons_cast.name, "dps": 150_000.0, "projectileCount": 1},
        gd.gems_by_name["Fire Mastery"].id: {"id": gd.gems_by_name["Fire Mastery"].id, "name": "Fire Mastery", "dps": 148_000.0, "projectileCount": 1},
        gd.gems_by_name["Fire Attunement"].id: {"id": gd.gems_by_name["Fire Attunement"].id, "name": "Fire Attunement", "dps": 145_000.0, "projectileCount": 1},
        chain3.id: {"id": chain3.id, "name": chain3.name, "dps": 100_000.0, "chainCount": 2, "projectileCount": 1},
    }
    base_fb = BuildStats.from_dict({"effectiveDPS": 100_000.0, "speed": 2.0, "projectileCount": 1.0})
    fb_spec = _caster_spec(gd, "Fireball", [cd_gem.name, rapid_cast.name, cons_cast.name, "Fire Mastery", chain3.name])
    rescored_fb = rescore_main_supports_for_witnessed_state(
        _MockRescoreWorker(base_fb, huge_dps_rows),  # type: ignore[arg-type]
        gd,
        fb_spec,
        fireball,
        [cd_gem, rapid_cast, cons_cast, gd.gems_by_name["Fire Mastery"], chain3],
        tier,
    )
    assert "Chain III" not in [g.name for g in rescored_fb]

    # 3. Negative control: closing `spark_repeat_hits` stops Prolonged Duration II from earning repeat-hit rank
    monkeypatch.setattr("poe2_engine.official_credit.allowed", lambda rule, *a, **k: rule != sh.RULE)
    rescored_closed = rescore_main_supports_for_witnessed_state(
        _MockRescoreWorker(base_spark, spark_rows),  # type: ignore[arg-type]
        gd,
        spark_spec,
        spark,
        [cd_gem, rapid_cast, l_mast, l_attune, cons_cast],
        tier,
    )
    assert "Prolonged Duration II" not in [g.name for g in rescored_closed]
