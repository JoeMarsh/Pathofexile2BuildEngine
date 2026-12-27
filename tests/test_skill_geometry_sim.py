"""Phase 2 tests: multi-part travel witnesses, 1-button payoff eligibility, PackClearOption, and partner swap."""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness, PoBWorker
from poe2_engine.sim import (
    MAP_PROFILES,
    PackClearOption,
    _select_best_pack_clear_option,
    simulate_build_suite,
    simulate_map_run,
)
from poe2_engine.synergy import ComboPair, candidate_clear_skills, is_one_button_skill
from poe2_engine.trainer import _build_pack_clear_options


def _resolve_cache_dir() -> Path:
    if (CACHE_DIR / "gems.json").exists():
        return CACHE_DIR
    sibling = Path(r"G:\Pathofexile2BuildEngine\data\cache")
    if (sibling / "gems.json").exists():
        return sibling
    return CACHE_DIR


def _load_gd():
    return load_game_data(cache_dir=_resolve_cache_dir(), auto_extract=False)


def _base_stats(**overrides: object) -> BuildStats:
    base = BuildStats.from_dict({
        "effectiveDPS": 400_000,
        "totalDPS": 400_000,
        "combinedDPS": 400_000,
        "fullDPS": 400_000,
        "physicalDPS": 400_000,
        "speed": 1.4,
        "mana": 900,
        "manaUnreserved": 750,
        "manaCost": 35,
        "manaRegen": 120,
        "life": 3_600,
        "lifeRegen": 250,
        "lifeLeechRate": 300,
        "physMaxHit": 6_500,
        "fireMaxHit": 18_000,
        "coldMaxHit": 18_000,
        "lightningMaxHit": 18_000,
        "minEleMaxHit": 18_000,
        "chaosMaxHit": 6_500,
        "fireRes": 75,
        "coldRes": 75,
        "lightningRes": 75,
        "chaosRes": 60,
        "armour": 14_000,
        "totalEHP": 55_000,
        "moveSpeedMod": 1.25,
        "areaOfEffectMod": 1.35,
    })
    return replace(base, **overrides)


def test_is_one_button_skill_allows_unconditional_payoffs_and_blocks_consumers():
    gd = _load_gd()
    # Unconditional base-hit attacks with optional bonus payoff tag (e.g. Sunder, Leap Slam)
    for name in ("Sunder", "Leap Slam", "Vaulting Impact", "Rending Dash"):
        gem = gd.find_gem(name)
        ok, reason = is_one_button_skill(gem, game_data=gd)
        assert ok, f"{name} should be 1-button clear capable (got {reason!r})"
        ok_no_gd, reason2 = is_one_button_skill(gem)
        assert ok_no_gd, f"{name} without game_data should still be 1-button (got {reason2!r})"

    # True setup/ailment/charge consumers MUST remain excluded
    for name in (
        "Fragmentation Rounds",
        "Snap",
        "Hexblast",
        "Elemental Sundering",
        "Snipe",
        "Lightning Conduit",
        "Shockburst Shards",
        "Blood Hunt",
        "Siphoning Strike",
        "Tempest Bell",
        "Detonate Dead",
    ):
        gem = gd.find_gem(name)
        ok, _ = is_one_button_skill(gem, game_data=gd)
        assert not ok, f"{name} requires setup and must NOT pass is_one_button_skill"

    # candidate_clear_skills for mace slams can now discover Sunder
    eq = gd.find_gem("Earthquake")
    clear_names = {g.name for g in candidate_clear_skills(eq, gd, limit=20)}
    assert "Sunder" in clear_names


def test_pack_clear_option_selects_best_of_main_partner_combo_for_trash():
    gd = _load_gd()
    sw = gd.find_gem("Shield Wall")
    sunder = gd.find_gem("Sunder")
    eq = gd.find_gem("Earthquake")

    # 1. Slow unslammed Shield Wall vs fast 1-button Sunder partner vs 2-button combo:
    #    1-button Sunder must win trash packs while combo stays active on Rares & Boss.
    st_main_solo = _base_stats(effective_dps=140_000, speed=1.35, mana_cost=120)
    st_partner_sunder = _base_stats(effective_dps=520_000, speed=1.05, mana_cost=55)
    st_combo = _base_stats(effective_dps=750_000, speed=1.20, mana_cost=140)

    opts = [
        PackClearOption(mode="main", gem=sw, stats=st_main_solo, label="Main (Shield Wall)"),
        PackClearOption(mode="partner", gem=sunder, stats=st_partner_sunder, label="Partner (Sunder)"),
        PackClearOption(mode="combo", gem=sw, stats=st_combo, combo_rotation_mult=0.55, label="Combo"),
    ]
    chosen = _select_best_pack_clear_option(opts, MAP_PROFILES["waystone_t15_juiced"], None, "softcore")
    assert chosen is not None and chosen.mode == "partner" and chosen.gem is sunder

    rep = simulate_map_run(
        st_main_solo,
        main_gem=sw,
        boss_stats=st_combo,
        rare_stats=st_combo,
        runs=4,
        seed=123,
        playstyle="softcore",
        pack_clear_options=opts,
    )
    assert rep.selected_pack_mode == "partner"
    assert rep.selected_pack_skill == "Sunder"

    # No automatic shatter when a wall is the only action.
    rep_main_only = simulate_map_run(
        st_main_solo,
        main_gem=sw,
        boss_stats=st_combo,
        rare_stats=st_combo,
        runs=4,
        seed=123,
        playstyle="softcore",
    )
    assert rep.pack_clear_seconds > 0
    assert rep_main_only.map_score == rep_main_only.completion_rate == 0

    # 2. Delayed partner (e.g. Earthquake with high action_delay_s and lower hit DPS) loses to strong main/combo
    st_eq_slow = _base_stats(effective_dps=120_000, speed=1.4)
    opts_delayed = [
        PackClearOption(mode="main", gem=sw, stats=_base_stats(effective_dps=450_000, speed=1.5)),
        PackClearOption(mode="partner", gem=eq, stats=st_eq_slow, action_delay_s=1.5),
        PackClearOption(mode="combo", gem=sw, stats=st_combo, combo_rotation_mult=0.55, shatter_group_index=2),
    ]
    chosen_d = _select_best_pack_clear_option(opts_delayed, MAP_PROFILES["waystone_t15_juiced"], None, "softcore")
    assert chosen_d is not None and chosen_d.mode != "partner"


def test_build_pack_clear_options_extracts_equipped_partner_witness():
    gd = _load_gd()
    sw = gd.find_gem("Shield Wall")
    st_boss = _base_stats(effective_dps=700_000, speed=1.35)
    gw_sunder = GroupWitness(
        index=2,
        label="Co-DPS (Sunder [wall_shatter])",
        gem_name="Sunder",
        own_dps=440_000.0,
        average_damage=440_000.0,
        speed=1.0,
        mana_cost=65.0,
        area_of_effect_mod=1.4,
    )
    ev_boss = EvaluationResult(
        ok=True,
        character_level=95,
        class_name="Warrior",
        ascendancy_name="Smith of Kitava",
        main_skill_name="Shield Wall",
        used_passives=118,
        used_ascendancy=8,
        stats=st_boss,
        group_witnesses=[
            GroupWitness(index=1, label="Main Skill", gem_name="Shield Wall", own_dps=600_000.0, speed=1.35),
            gw_sunder,
        ],
    )
    pair = ComboPair(
        main_skill="Shield Wall",
        partner_skill="Sunder",
        mechanic="wall_shatter",
        role="co_dps_payoff",
        include_partner_in_full_dps=True,
        rotation_dps_mult=0.55,
    )
    # Without a separate solo map_eval, a 2-button combo build must not fabricate
    # a 1-button "main" option from combo-buffed boss_eval; only partner & combo compete.
    opts_no_map = _build_pack_clear_options(sw, ev_boss, None, combo_rotation_mult=0.55, combo_pair=pair, game_data=gd)
    assert {o.mode for o in opts_no_map} == {"partner", "combo"}

    # Raw wall placement does not earn an independent pack option.
    ev_main_solo = replace(ev_boss, stats=_base_stats(effective_dps=140_000, speed=1.35))
    opts = _build_pack_clear_options(sw, ev_boss, ev_main_solo, combo_rotation_mult=0.55, combo_pair=pair, game_data=gd)
    modes = {o.mode: o for o in opts}
    assert set(modes.keys()) == {"partner", "combo"}
    assert modes["partner"].gem.name == "Sunder"
    assert modes["partner"].stats.effective_dps == pytest.approx(440_000.0)
    assert modes["partner"].stats.area_of_effect_mod == pytest.approx(1.4)

    suite = simulate_build_suite(
        ev_boss, main_gem=sw, boss_runs=4, map_runs=7, seed=42,
        combo_rotation_mult=0.55, playstyle="softcore", pack_clear_options=opts,
    )
    assert suite.t15_map.selected_pack_mode == "partner"
    assert suite.t15_map.selected_pack_skill == "Sunder"


def test_live_pob_witness_exposes_charge_slam_terminal_statset_generically():
    """Live PoBWorker test: Stampede partner witness resolves terminal Slam (statSet 2) generically via display_charge_speed_is_move_speed."""
    spec = {
        "classId": 6,
        "ascendancyId": 0,
        "level": 90,
        "nodes": [],
        "items": [
            {
                "slot": "Weapon 1",
                "raw": "Rarity: RARE\nTest Mace\nWooden Club\nQuality: 20\nImplicits: 0\nAdds 60 to 120 Physical Damage\n140% increased Physical Damage",
            },
            {
                "slot": "Weapon 2",
                "raw": "Rarity: RARE\nTest Shield\nSplintered Tower Shield\nQuality: 20\nImplicits: 0\n+250 to Armour\n+400 to Strength",
            },
        ],
        "skills": [
            {"label": "Main Skill", "enabled": True, "gems": [{"name": "Shield Wall", "level": 20, "quality": 20}]},
            {"label": "Co-DPS (Stampede [wall_shatter])", "enabled": True, "gems": [{"name": "Stampede", "level": 20, "quality": 20}]},
            {"label": "Co-DPS (Sunder [wall_shatter])", "enabled": True, "gems": [{"name": "Sunder", "level": 20, "quality": 20}]},
        ],
        "mainSocketGroup": 1,
        "activeWeaponSet": 1,
        "config": {"enemyIsBoss": "Pinnacle", "enemyLevel": 82},
        "includeGroupWitness": True,
        "includeExports": False,
    }
    with closing(PoBWorker()) as worker:
        ev = worker.evaluate_spec(spec)
        assert ev.ok, ev.error
        assert ev.stats.area_radius > 0.0
        assert ev.stats.skill_duration > 0.0
        by_name = {gw.gem_name: gw for gw in ev.group_witnesses}
        stampede = by_name["Stampede"]
        sunder = by_name["Sunder"]
        # Stampede carries display_charge_speed_is_move_speed -> terminal Slam (statSet 2) witnessed generically
        assert stampede.uses_charge_move_speed is True
        assert stampede.terminal_stat_set == 2
        assert stampede.terminal_average_damage > stampede.average_damage * 2.0
        assert stampede.terminal_dps > stampede.own_dps * 2.0
        assert stampede.terminal_area_radius > stampede.area_radius
        assert stampede.area_of_effect_mod > 0.0
        # Grounded slam Sunder does NOT trigger charge-move-speed terminal override
        assert sunder.uses_charge_move_speed is False
        assert sunder.terminal_stat_set == 0
        assert sunder.area_of_effect_mod > 0.0


def test_geometry_driven_coverage_scales_by_archetype_and_aoe():
    from poe2_engine.sim import _skill_coverage_factor
    from poe2_engine.skill_geometry import resolve_skill_geometry

    gd = _load_gd()
    st_base = _base_stats(area_of_effect_mod=1.0)
    st_big_aoe = _base_stats(area_of_effect_mod=1.8)

    sunder = gd.find_gem("Sunder")
    strike = gd.find_gem("Mace Strike")
    comet = gd.find_gem("Comet")
    sw = gd.find_gem("Shield Wall")
    stampede = gd.find_gem("Stampede")

    geo_sunder = resolve_skill_geometry("Sunder", eval_stats=st_base)
    geo_strike = resolve_skill_geometry("Mace Strike", eval_stats=st_base)
    geo_comet_1 = resolve_skill_geometry("Comet", eval_stats=st_base)
    geo_comet_2 = resolve_skill_geometry("Comet", eval_stats=st_big_aoe)
    geo_sw = resolve_skill_geometry("Shield Wall", eval_stats=st_base)
    geo_stampede = resolve_skill_geometry("Stampede", eval_stats=st_base)

    assert geo_sunder is not None and geo_strike is not None
    assert geo_comet_1 is not None and geo_comet_2 is not None
    assert geo_sw is not None and geo_stampede is not None

    cov_sunder = _skill_coverage_factor(sunder, aoe_mod=1.0, stats=st_base, geometry=geo_sunder)
    cov_strike = _skill_coverage_factor(strike, aoe_mod=1.0, stats=st_base, geometry=geo_strike)
    cov_comet_1 = _skill_coverage_factor(comet, aoe_mod=1.0, stats=st_base, geometry=geo_comet_1)
    cov_comet_2 = _skill_coverage_factor(comet, aoe_mod=1.8, stats=st_big_aoe, geometry=geo_comet_2)
    cov_sw = _skill_coverage_factor(sw, aoe_mod=1.0, stats=st_base, geometry=geo_sw)
    cov_stampede = _skill_coverage_factor(stampede, aoe_mod=1.0, stats=st_base, geometry=geo_stampede)

    # Expanding fissure cascade (Sunder) hits far more of a 3.2m pack than a narrow melee strike
    assert cov_sunder > cov_strike + 2.0
    # AoE investment increases Comet's geometric pack coverage monotonically
    assert cov_comet_2 > cov_comet_1
    # Shield Wall arc & Stampede terminal slam both resolve cleanly into valid pack coverage bounds
    assert 3.0 <= cov_sw <= 9.0
    assert cov_stampede > cov_strike + 2.0


def test_ice_shot_reaches_what_its_shards_hit_and_no_more_is_paid_for_links():
    """Counted on simulated packs of eight: an arrow stops at the first monster and sprays seven shards from there. That a
    forked or chained arrow sprays again is not shown, so a link adds only the hits of the arrow itself."""
    from poe2_engine.sim import _ice_shot_reach, _skill_coverage_factor
    from poe2_engine.skill_geometry import resolve_skill_geometry

    geo = resolve_skill_geometry("Ice Shot")
    assert (geo.secondary["kind"], geo.secondary["count"], geo.secondary["radiusM"]) == ("shard_cone", 7, 4.5)
    reach = lambda **stats: _skill_coverage_factor(None, 1.0, _base_stats(**stats), geo)
    plain = [reach(projectile_count=float(n)) for n in (1, 2, 3, 5)]
    assert plain == sorted(plain) and 2.3 < plain[0] < 2.9 and 3.8 < plain[2] < 4.5 and 4.6 < plain[3] < 5.4
    assert reach(projectile_count=9.0) == plain[3], "more than five arrows are not counted"

    assert plain[2] < reach(projectile_count=3.0, fork_count=1.0) < plain[2] + 0.1
    assert plain[2] < reach(projectile_count=3.0, chain_count=1.0) < reach(projectile_count=3.0, chain_count=2.0) < 5.3
    assert reach(projectile_count=3.0, chain_count=1.0, chained_damage=0.4) < reach(projectile_count=3.0, chain_count=1.0)
    for links in (dict(chain=1, fork=False, pierce=0), dict(chain=0, fork=True, pierce=0), dict(chain=0, fork=False, pierce=1)):
        assert _ice_shot_reach(3, **links, spray="each") > _ice_shot_reach(3, **links) + 1.3, "what the open question is worth"
    assert _ice_shot_reach(5, 3, True, 3, spray="each") < 8.0


def test_storm_wave_reach_follows_its_width_not_its_length():
    """The wave is 8 m long but 1 m wide, 2 m with 20% quality, so it cuts a line through a pack."""
    from poe2_engine.sim import _skill_coverage_factor
    from poe2_engine.skill_geometry import resolve_skill_geometry

    geo = resolve_skill_geometry("Storm Wave")
    assert (geo.radius_m, geo.secondary_radius_m) == (8.0, 1.0)
    narrow = _skill_coverage_factor(None, geo.aoe_mod, _base_stats(secondary_area_radius_m=1.0), geo)
    wide = _skill_coverage_factor(None, geo.aoe_mod, _base_stats(secondary_area_radius_m=2.0), geo)
    assert 2.0 < narrow < 2.7 < wide < 4.0
    assert _skill_coverage_factor(None, geo.aoe_mod, None, geo) == narrow


@pytest.mark.parametrize("skill,length,counted", [
    # counted with standing packs and with packs that walk in, on packs of two clusters
    ("Wind Blast", 4.2, (2.1, 2.8)), ("Wave of Frost", 6.0, (3.8, 4.3)), ("Falling Thunder", 2.8, (1.7, 2.3)),
    ("Lightning Conduit", 7.1, (5.0, 5.9)), ("Cross Slash", 4.7, (1.6, 2.5)), ("Entangle", 5.6, (2.5, 3.5)),
])
def test_a_length_is_no_radius(skill, length, counted):
    from poe2_engine.sim import _burst_reach, _skill_coverage_factor
    from poe2_engine.skill_geometry import resolve_skill_geometry

    geo = resolve_skill_geometry(skill)
    scale = length / geo.radius_m
    geo = replace(geo, radius_m=length, secondary_radius_m=geo.secondary_radius_m * scale)
    reach = _skill_coverage_factor(None, geo.aoe_mod, None, geo)
    assert counted[0] <= reach <= counted[1] < _burst_reach(length)


def test_blade_plunge_hits_around_the_blade_and_not_along_its_fissures():
    from poe2_engine.sim import _burst_reach, _skill_coverage_factor
    from poe2_engine.skill_geometry import resolve_skill_geometry

    geo = resolve_skill_geometry("Blade Plunge")
    assert (geo.radius_m, geo.secondary_radius_m) == (8.0, 1.1)
    assert _skill_coverage_factor(None, geo.aoe_mod, None, geo) == pytest.approx(_burst_reach(1.1))


def test_every_length_in_the_client_text_has_a_shape():
    """A new skill whose first radius is a length must not count as a circle of that size."""
    import re
    from poe2_engine.config import POB_SRC
    from poe2_engine.sim import _CONE_DEG, _LENGTHS
    from poe2_engine.skill_geometry import resolve_skill_geometry

    elsewhere = {
        "SunderPlayer", "ShieldWallPlayer",  # own pattern
        "ThrashingVinesPlayer", "VoltaicBarrierPlayer",  # vines and beams reach out from the length
        "HaemorrhagePlayer", "WorldcutterPlayer",  # no radius in the data, so they count as a plain strike
        "ChargedStaffShockwavePlayer", "SpiritsOfSoleraiSpell",  # no gem of their own, so nothing prices them
    }
    data, missing = POB_SRC / "Data", []
    for file in (data / "Skills").glob("act_*.lua"):
        blocks = re.split(r'^skills\["([^"]+)"\] = \{', file.read_text(encoding="utf8"), flags=re.M)
        for effect, block in zip(blocks[1::2], blocks[2::2]):
            scope = re.search(r'statDescriptionScope = "([^"]+)"', block)
            text = scope and data / f"StatDescriptions/Specific_Skill_Stat_Descriptions/{scope[1]}.lua"
            if not text or not text.exists() or "fromItem = true" in block:
                continue
            entries = re.findall(r'text="([^"]*)"|stats=\{(.*?)\}', text.read_text(encoding="utf8"), re.S)
            words = []
            for line, stats_ in entries:
                if line:
                    words.append(line)
                    continue
                if '"active_skill_base_area_of_effect_radius"' in stats_ and any("length" in w for w in words):
                    geo = resolve_skill_geometry(re.search(r'name = "([^"]*)"', block)[1])
                    if (geo and geo.granted_effect_id == effect and not geo.spread_deg
                            and effect not in {*_LENGTHS, *_CONE_DEG, *elsewhere}):
                        missing.append(effect)
                words = []
    assert not missing


def test_boss_sim_separates_evasive_mobility_from_offensive_melee_travel():
    """Phase 2.3 (#32/#33): travel tag on offensive melee-commitment skills must NOT grant evasive dodge bonus."""
    from poe2_engine.sim import _build_telegraph_dodge_profile
    from poe2_engine.skill_geometry import resolve_skill_geometry

    gd = _load_gd()
    st = _base_stats(speed=1.35, move_speed_mod=1.20)
    st_blink = replace(st, active_buffs=["Blink"], blink_cooldown=3.5)

    stampede = gd.find_gem("Stampede")
    shield_charge = gd.find_gem("Shield Charge")
    leap_slam = gd.find_gem("Leap Slam")
    flicker = gd.find_gem("Flicker Strike")
    comet = gd.find_gem("Comet")
    arc = gd.find_gem("Arc")
    sunder = gd.find_gem("Sunder")
    sw = gd.find_gem("Shield Wall")
    strike = gd.find_gem("Mace Strike")

    geo_stampede = resolve_skill_geometry("Stampede", eval_stats=st)
    geo_sc = resolve_skill_geometry("Shield Charge", eval_stats=st)
    geo_leap = resolve_skill_geometry("Leap Slam", eval_stats=st)
    geo_flicker = resolve_skill_geometry("Flicker Strike", eval_stats=st)
    geo_comet = resolve_skill_geometry("Comet", eval_stats=st)
    geo_arc = resolve_skill_geometry("Arc", eval_stats=st)
    geo_sunder = resolve_skill_geometry("Sunder", eval_stats=st)
    geo_sw = resolve_skill_geometry("Shield Wall", eval_stats=st)
    geo_strike = resolve_skill_geometry("Mace Strike", eval_stats=st)

    # 1. With ResolvedSkillGeometry: offensive melee travel skills get LOWER dodge_p than even basic melee strike
    #    (never +0.03/+0.05 bonus, never skip melee exposure), including Flicker Strike despite travel=="blink"!
    dp_strike, _ = _build_telegraph_dodge_profile(st, strike, geometry=geo_strike)
    for g, geo in (
        (stampede, geo_stampede),
        (shield_charge, geo_sc),
        (leap_slam, geo_leap),
        (flicker, geo_flicker),
    ):
        assert geo is not None
        dp_off, pause_off = _build_telegraph_dodge_profile(st, g, geometry=geo)
        assert dp_off < dp_strike, f"{g.name} offensive travel must have lower dodge_p than plain strike ({dp_off} vs {dp_strike})"
        assert pause_off >= 0.65, f"{g.name} offensive travel must pay commitment pause ({pause_off})"

    # 2. Tag-only fallback (geometry=None): melee+travel skills MUST NOT get +0.03 bonus or skip is_pure_melee
    dp_strike_fb, _ = _build_telegraph_dodge_profile(st, strike, geometry=None)
    for g in (stampede, shield_charge, leap_slam):
        dp_fb, _ = _build_telegraph_dodge_profile(st, g, geometry=None)
        assert dp_fb < dp_strike_fb, f"Fallback {g.name} must NOT get travel dodge bonus ({dp_fb} vs {dp_strike_fb})"
    dp_flicker_fb, _ = _build_telegraph_dodge_profile(st, flicker, geometry=None)
    assert dp_flicker_fb <= dp_strike_fb

    # 3. Conditional aim thresholds do not grant dodge credit. Blink remains independent.
    assert geo_comet is not None and geo_comet.backflip_m >= 2.5
    dp_comet, pause_comet = _build_telegraph_dodge_profile(st, comet, geometry=geo_comet)
    dp_comet_nobf, pause_comet_nobf = _build_telegraph_dodge_profile(
        st, comet, geometry=replace(geo_comet, travel="", backflip_m=0.0)
    )
    assert (dp_comet, pause_comet) == (dp_comet_nobf, pause_comet_nobf)

    dp_arc, _ = _build_telegraph_dodge_profile(st, arc, geometry=geo_arc)
    dp_arc_blink, _ = _build_telegraph_dodge_profile(st_blink, arc, geometry=geo_arc)
    # Blink is `blink_roll_availability`, an unverified hypothesis: no official dodge credit from the name.
    assert dp_arc_blink == dp_arc
    from poe2_engine.research_search import experiment as _experiment
    with _experiment({"blink_roll_availability"}):
        dp_arc_blink_x, _ = _build_telegraph_dodge_profile(st_blink, arc, geometry=geo_arc)
    assert dp_arc_blink_x > dp_arc + 0.02

    # 4. 2-button boss rotation partner commitment: Shield Wall + Sunder beats Shield Wall + Stampede
    dp_sw_sunder, pause_sw_sunder = _build_telegraph_dodge_profile(
        st, sw, geometry=geo_sw, partner_geometry=geo_sunder,
    )
    dp_sw_stampede, pause_sw_stampede = _build_telegraph_dodge_profile(
        st, sw, geometry=geo_sw, partner_geometry=geo_stampede,
    )
    assert dp_sw_sunder > dp_sw_stampede + 0.03
    assert pause_sw_sunder < pause_sw_stampede


def test_geometry_driven_exposure_and_telegraph_dodge_safety():
    from poe2_engine.sim import _build_telegraph_dodge_profile, _compute_exposure_profile
    from poe2_engine.skill_geometry import resolve_skill_geometry

    gd = _load_gd()
    st = _base_stats(speed=1.4, move_speed_mod=1.20)

    comet = gd.find_gem("Comet")
    arc = gd.find_gem("Arc")
    grenade = gd.find_gem("Explosive Grenade")
    escape_shot = gd.find_gem("Escape Shot")
    stampede = gd.find_gem("Stampede")

    geo_comet = resolve_skill_geometry("Comet", eval_stats=st)
    geo_arc = resolve_skill_geometry("Arc", eval_stats=st)
    geo_grenade = resolve_skill_geometry("Explosive Grenade", eval_stats=st)
    geo_escape = resolve_skill_geometry("Escape Shot", eval_stats=st)
    geo_stampede = resolve_skill_geometry("Stampede", eval_stats=st)
    assert all(g is not None for g in (geo_comet, geo_arc, geo_grenade, geo_escape, geo_stampede))

    exp_comet = _compute_exposure_profile(st, comet, 5.5, geometry=geo_comet)
    exp_arc = _compute_exposure_profile(st, arc, 5.5, geometry=geo_arc)
    exp_grenade = _compute_exposure_profile(st, grenade, 5.5, geometry=geo_grenade)
    exp_escape = _compute_exposure_profile(st, escape_shot, 4.5, geometry=geo_escape)
    exp_stampede = _compute_exposure_profile(st, stampede, 5.5, geometry=geo_stampede)

    # Fall delay (Comet) and fuse delay (Explosive Grenade) strictly increase time-to-first-hit
    assert exp_comet["first_hit_s"] > exp_arc["first_hit_s"] + 0.5
    assert exp_grenade["first_hit_s"] > exp_arc["first_hit_s"] + 1.0
    # Charge dive (Stampede) compresses range_buffer_s to 0, while backflip (Escape Shot) adds safety standoff
    assert exp_stampede["range_buffer_s"] == 0.0
    assert exp_escape["range_buffer_s"] >= 0.45

    # Telegraph dodge: backflip beats forward charge commitment in both dodge probability and pause time
    dp_escape, pause_escape = _build_telegraph_dodge_profile(st, escape_shot, geometry=geo_escape)
    dp_stampede, pause_stampede = _build_telegraph_dodge_profile(st, stampede, geometry=geo_stampede)
    assert dp_escape > dp_stampede
    assert pause_escape < pause_stampede

    # Higher move_mult while performing action reduces dodge DPS pause
    geo_slow_move = replace(geo_arc, move_mult=0.10)
    geo_fast_move = replace(geo_arc, move_mult=0.90)
    _, pause_slow = _build_telegraph_dodge_profile(st, arc, geometry=geo_slow_move)
    _, pause_fast = _build_telegraph_dodge_profile(st, arc, geometry=geo_fast_move)
    assert pause_fast < pause_slow


def test_charge_slam_shatter_period_and_payment_replay_use_effective_action_time():
    from poe2_engine.rotation_payments import simulate_payments
    from poe2_engine.shatter_timing import partner_action_time_s, shatter_period

    gw_stampede = GroupWitness(
        index=2,
        label="Co-DPS (Stampede [wall_shatter])",
        gem_name="Stampede",
        own_dps=100_000.0,
        average_damage=55_000.0,
        speed=1.80,
        mana_cost=40.0,
        uses_charge_move_speed=True,
        terminal_stat_set=2,
        terminal_average_damage=175_000.0,
    )
    gw_shield_charge = GroupWitness(
        index=2,
        label="Co-DPS (Shield Charge [wall_shatter])",
        gem_name="Shield Charge",
        own_dps=90_000.0,
        average_damage=50_000.0,
        speed=1.80,
        mana_cost=30.0,
        uses_charge_move_speed=True,
    )
    gw_wall = GroupWitness(
        index=1,
        label="Main Skill",
        gem_name="Shield Wall",
        own_dps=300_000.0,
        average_damage=200_000.0,
        speed=1.50,
        mana_cost=40.0,
        duration=8.0,
    )
    gw_grounded = GroupWitness(
        index=2,
        label="Co-DPS (Rolling Slam [wall_shatter])",
        gem_name="Mace Strike",
        own_dps=100_000.0,
        average_damage=55_000.0,
        speed=1.80,
        mana_cost=40.0,
    )

    t_stampede = partner_action_time_s(gw_stampede, move_speed_mod=1.20)
    t_shield_charge = partner_action_time_s(gw_shield_charge, move_speed_mod=1.20)
    assert t_stampede > (1.0 / gw_stampede.speed) + 0.30
    assert t_shield_charge > (1.0 / gw_shield_charge.speed) + 0.25

    cyc_st, _ = shatter_period(1.0 / 1.5, 8.0, gw_stampede, "attack", move_speed_mod=1.20)
    cyc_gr, _ = shatter_period(1.0 / 1.5, 8.0, gw_grounded, "attack", move_speed_mod=1.20)
    assert cyc_st > cyc_gr + 0.30

    st = _base_stats(move_speed_mod=1.20, mana_unreserved=1200, mana_regen=300)
    pay_st = simulate_payments(st, gw_wall, gw_stampede, overhead=0.05, seconds=60.0)
    pay_gr = simulate_payments(st, gw_wall, gw_grounded, overhead=0.05, seconds=60.0)
    assert len(pay_st["events"]) < len(pay_gr["events"])


def test_tier1_proxy_rotation_hook_enforces_strict_tier_gate():
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle

    gd = _load_gd()
    st_fw = _base_stats(effective_dps=180_000, speed=1.4, average_damage=128_000, mana_cost=40, mana_regen=200)

    # 1. Tier 2 unverified hypothesis (Frost Wall + Herald of Chayula) MUST get strictly 0 bonus DPS
    fw = gd.find_gem("Frost Wall")
    gws_t2 = [
        GroupWitness(index=1, label="Main Skill", gem_name="Frost Wall", own_dps=180_000.0, average_damage=128_000.0, speed=1.4, mana_cost=40.0),
        GroupWitness(index=2, label="Herald", gem_name="Herald of Chayula", own_dps=500_000.0, average_damage=250_000.0, speed=1.0, is_herald=True, is_reservation=True),
    ]
    m_t2 = evaluate_paid_boss_cycle(fw, [], st_fw, gws_t2, gd, one_button=False)
    assert m_t2.proxy_tier == 0
    assert m_t2.proxy_bonus_dps == 0.0
    assert m_t2.proxy_rule_id == ""

    # 2. Tier 3 disproved interaction (Shield Wall multi-segment shotgun) gets 0 bonus DPS and overlap=1.0
    sw = gd.find_gem("Shield Wall")
    st_sw = _base_stats(effective_dps=220_000, speed=1.3, average_damage=169_000, mana_cost=45, mana_regen=200)
    gws_sw = [
        GroupWitness(index=1, label="Main Skill", gem_name="Shield Wall", own_dps=220_000.0, average_damage=169_000.0, speed=1.3, mana_cost=45.0),
    ]
    m_sw = evaluate_paid_boss_cycle(sw, [], st_sw, gws_sw, gd, one_button=False)
    assert m_sw.proxy_tier == 0
    assert m_sw.proxy_bonus_dps == 0.0
    assert m_sw.shotgun_overlap == 1.0

    # 3. Verified Tier 1 proxy (Ice Strike + Tempest Bell) receives bounded Tier 1 credit
    ice_strike = gd.find_gem("Ice Strike")
    st_is = _base_stats(effective_dps=260_000, speed=3.2, average_damage=81_250, mana_cost=18, mana_regen=220)
    gws_bell = [
        GroupWitness(index=1, label="Main Skill", gem_name="Ice Strike", own_dps=260_000.0, average_damage=81_250.0, speed=3.2, mana_cost=18.0),
        GroupWitness(index=2, label="Co-DPS (Tempest Bell)", gem_name="Tempest Bell", own_dps=200_000.0, average_damage=95_000.0, speed=2.0, mana_cost=30.0),
    ]
    m_bell = evaluate_paid_boss_cycle(ice_strike, [], st_is, gws_bell, gd, one_button=False)
    assert m_bell.proxy_tier == 1
    assert m_bell.proxy_bonus_dps > 0.0
    assert "tempest_bell" in m_bell.proxy_rule_id

    # 4. What Fragmentation Rounds do to a Frost Wall is proven, how often is not, so the pair earns nothing
    st_fw_big = _base_stats(effective_dps=300_000, speed=1.4, average_damage=900_000, mana_cost=40, mana_regen=200)
    gws_frag = [
        GroupWitness(index=1, label="Main Skill", gem_name="Frost Wall", own_dps=300_000.0, average_damage=900_000.0, speed=1.4, mana_cost=40.0),
        GroupWitness(index=2, label="Co-DPS (Fragmentation Rounds)", gem_name="Fragmentation Rounds", own_dps=240_000.0, average_damage=160_000.0, speed=1.5, mana_cost=30.0),
    ]
    m_frag = evaluate_paid_boss_cycle(fw, [], st_fw_big, gws_frag, gd, one_button=False)
    assert m_frag.proxy_tier == 0
    assert m_frag.proxy_bonus_dps == 0.0


def test_live_pob_smith_of_kitava_shield_wall_sunder_and_eq_beat_stampede_organically():
    """Live PoBWorker end-to-end verification on Smith of Kitava — Shield Wall (same tree/gear/EHP).

    Verifies that with real multi-part witness + ResolvedSkillGeometry + best(main, partner, combo):
    - Stampede gets full honest credit for its terminal Slam (statSet 2) at real charge+slam timing.
    - Sunder organically beats Stampede on paid boss shatter DPS, T15 maps/hr, and combined_sim_score,
      selecting 1-button Sunder partner clear on white/magic packs.
    - Earthquake beats Stampede on paid boss shatter DPS without inflating instant pack clear.
    """
    import copy
    import json

    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
    from poe2_engine.skill_geometry import resolve_skill_geometry
    from poe2_engine.trainer import _resolve_geo

    gd = _load_gd()
    sw = gd.find_gem("Shield Wall")

    fixture = Path(__file__).parent / "fixtures" / "shield_wall_lineage_build.json"
    base_spec = {**json.loads(fixture.read_text(encoding="utf-8"))["spec"], "includeGroupWitness": True}

    results: dict[str, dict[str, object]] = {}
    with closing(PoBWorker()) as worker:
        for partner_name in ("Stampede", "Sunder", "Earthquake"):
            sp = copy.deepcopy(base_spec)
            for grp in sp["skills"]:
                if grp["gems"][0]["name"] == "Stampede":
                    grp["label"] = f"Co-DPS ({partner_name} [wall_shatter])"
                    grp["gems"][0] = {"name": partner_name, "level": 20, "quality": 20, "enabled": True}
            ev = worker.evaluate_spec(sp)
            assert ev.ok, ev.error
            paid = evaluate_paid_boss_cycle(sw, [], ev.stats, ev.group_witnesses, gd, one_button=False)
            pair = ComboPair(
                main_skill="Shield Wall",
                partner_skill=partner_name,
                mechanic="wall_shatter",
                role="co_dps_payoff",
                include_partner_in_full_dps=True,
                rotation_dps_mult=paid.duty_cycle_mult,
            )
            pack_opts = _build_pack_clear_options(
                sw, ev, None,
                combo_rotation_mult=paid.duty_cycle_mult,
                combo_pair=pair,
                game_data=gd,
                one_button=False,
                geometry_resolver=_resolve_geo,
            )
            main_geo = _resolve_geo(sw, ev.stats)
            p_gw = next(g for g in ev.group_witnesses if g.gem_name == partner_name)
            p_geo = resolve_skill_geometry(partner_name, witness=p_gw, move_speed_mod=ev.stats.move_speed_mod)
            # A single 14-map roll can reverse the ranking on retry-limited maps.
            # Compare the same ten final-budget samples for every partner and mode.
            def trials(mode):
                return [
                    simulate_build_suite(
                        ev, main_gem=sw, boss_runs=80, map_runs=80, seed=seed,
                        combo_rotation_mult=paid.duty_cycle_mult, playstyle=mode,
                        main_geometry=main_geo, partner_geometry=p_geo, pack_clear_options=pack_opts,
                    )
                    for seed in range(202601, 202611)
                ]

            suite_sc = trials("softcore")
            suite_hc = trials("hardcore")
            from poe2_engine.sim import _build_telegraph_dodge_profile
            boss_dodge_p, boss_pause_s = _build_telegraph_dodge_profile(
                ev.stats, sw, geometry=main_geo, partner_geometry=p_geo,
            )
            results[partner_name] = {
                "witness": p_gw,
                "geo": p_geo,
                "paid": paid,
                "suite": suite_sc,
                "suite_hc": suite_hc,
                "boss_dodge_p": boss_dodge_p,
                "boss_pause_s": boss_pause_s,
            }

    st_w = results["Stampede"]["witness"]
    st_geo = results["Stampede"]["geo"]
    assert st_w.uses_charge_move_speed is True
    assert st_w.terminal_stat_set == 2
    assert st_w.terminal_average_damage > st_w.average_damage * 2.0
    assert st_geo.effective_action_time_s(1.25, 4.0) > (1.0 / st_w.speed) + 0.25

    from statistics import mean

    def average(skill, metric, mode="suite_hc"):
        return mean(metric(r) for r in results[skill][mode])

    assert results["Sunder"]["paid"].realized_paid_dps > results["Stampede"]["paid"].realized_paid_dps
    assert all(r.t15_map.selected_pack_mode == "partner" and r.t15_map.selected_pack_skill == "Sunder"
               for r in results["Sunder"]["suite"])
    for metric in (lambda r: r.t15_map.maps_per_hour, lambda r: r.combined_sim_score):
        assert average("Sunder", metric, "suite") > average("Stampede", metric, "suite")
    assert results["Sunder"]["boss_dodge_p"] > results["Stampede"]["boss_dodge_p"] + 0.03
    for metric in (lambda r: r.pinnacle_boss.deathless_rate, lambda r: r.combined_sim_score):
        assert average("Sunder", metric) >= average("Stampede", metric)
    for metric in (lambda r: r.bosser_sim_score, lambda r: r.mapper_sim_score, lambda r: r.tank_sim_score):
        assert average("Sunder", metric) > average("Stampede", metric)

    # Earthquake earns 0 unverified delayed Aftershock damage officially (`own_second_part`) while beating Stampede
    # on HC boss dodge safety without inflating instant pack clear; experimental `own_second_part` restores Aftershock DPS.
    assert results["Earthquake"]["paid"].shatter_delayed_dps == 0.0
    assert results["Earthquake"]["boss_dodge_p"] > results["Stampede"]["boss_dodge_p"]
    assert all(r.t15_map.selected_pack_mode != "partner" for r in results["Earthquake"]["suite"])
    from poe2_engine.research_search import experiment
    with experiment({"own_second_part"}):
        sp_eq = copy.deepcopy(base_spec)
        for grp in sp_eq["skills"]:
            if grp["gems"][0]["name"] == "Stampede":
                grp["label"] = "Co-DPS (Earthquake [wall_shatter])"
                grp["gems"][0] = {"name": "Earthquake", "level": 20, "quality": 20, "enabled": True}
        with closing(PoBWorker()) as w_eq:
            ev_eq = w_eq.evaluate_spec(sp_eq)
            assert ev_eq.ok
            paid_eq_exp = evaluate_paid_boss_cycle(sw, [], ev_eq.stats, ev_eq.group_witnesses, gd, one_button=False)
            assert paid_eq_exp.shatter_delayed_dps > 0.0
            assert paid_eq_exp.realized_paid_dps > results["Stampede"]["paid"].realized_paid_dps

@pytest.mark.parametrize("skill", ["Comet", "Lightning Conduit", "Toxic Growth"])
def test_conditional_backflip_is_not_a_defensive_witness(skill):
    from poe2_engine.skill_geometry import resolve_skill_geometry
    from poe2_engine.sim import _compute_exposure_profile, _single_skill_dodge_profile

    stats = _base_stats()
    geo = resolve_skill_geometry(skill, eval_stats=stats)
    assert geo.backflip_trigger_m == (4.6 if skill == "Toxic Growth" else 3.0)
    assert geo.backflip_displacement_m is None
    doc = geo.to_preview_dict(partner=geo)
    for row in (doc, doc["partner"]):
        assert row["backflipM"] == row["backflipTriggerM"] == geo.backflip_trigger_m
        assert "backflipDisplacementM" not in row
    neutral = replace(geo, travel="", backflip_m=0.0)
    for distance in (2., 3., 5.5):
        assert geo.effective_action_time_s(engage_dist_m=distance) == neutral.effective_action_time_s(engage_dist_m=distance)
    for candidate in (geo, replace(geo, backflip_displacement_m=2.0)):
        assert _single_skill_dodge_profile(stats, None, geometry=candidate) == _single_skill_dodge_profile(stats, None, geometry=neutral)
        assert _compute_exposure_profile(stats, None, 1, geometry=candidate) == _compute_exposure_profile(stats, None, 1, geometry=neutral)


def test_a_burst_around_the_player_reaches_the_near_side_of_the_pack(monkeypatch):
    from poe2_engine import official_credit
    from poe2_engine.sim import _burst_reach, _pack_range, _skill_coverage_factor
    from poe2_engine.skill_geometry import PACK_FROM_PLAYER_M, resolve_skill_geometry

    def reached(name, aoe=1.0, **stats):
        geo = resolve_skill_geometry(name, aoe_mod=aoe)
        return _skill_coverage_factor(None, aoe, _base_stats(area_of_effect_mod=aoe, **stats) if stats else None, geo)

    # Eight over the uses until the monsters of 58 filmed 1.0 fights are dead, standing still and stepping up to 1.4 m.
    nova = resolve_skill_geometry("Ice Nova", aoe_mod=1.0)
    for radius, still, stepping in ((2.5, 1.97, 2.51), (3.2, 2.19, 2.90), (4.0, 2.67, 3.23), (5.0, 3.43, 4.01),
                                    (6.0, 4.46, 4.99), (8.0, 6.90, 7.04)):
        monsters = _skill_coverage_factor(None, 1.0, None, replace(nova, radius_m=radius))
        assert still <= monsters <= stepping, radius
        assert radius > 6 or monsters < _burst_reach(radius), "no better than a burst on the best place"

    # Ten stages of 0.6 m, like the damage. The player still walks up to the pack.
    blast = resolve_skill_geometry("Flameblast", aoe_mod=1.0)
    assert (blast.radius_m, blast.range_m, _pack_range(blast)) == (6.0, 6.0, PACK_FROM_PLAYER_M)
    assert reached("Ice Nova") < reached("Flameblast") and reached("Ice Nova") < reached("Ice Nova", 2.0)
    # Bone Cage walk-in expansion (bone_cage_walk_in) is gated officially to direct ring reach (_burst_around_player(2.8))
    # and grants walk-in expansion only when official_credit.allowed permits burst_around_player_contact/bone_cage_walk_in.
    assert reached("Bone Cage", speed=1.0) == pytest.approx(reached("Bone Cage", speed=4.0))
    orig_allowed = official_credit.allowed
    monkeypatch.setattr(official_credit, "allowed", lambda r, c, **kw: True if (r == "burst_around_player_contact" and c == "bone_cage_walk_in") else orig_allowed(r, c, **kw))
    assert reached("Bone Cage", speed=1.0) == pytest.approx(2.95, abs=0.15), "a ring of 2.8 m that monsters walk into"
    assert reached("Bone Cage", speed=4.0) < reached("Bone Cage", speed=1.0), "a new ring replaces the last one"

    # An orb bursts where it was put: these reach what they did before.
    for name, before in (("Frost Bomb", 2.91), ("Orb of Storms", 9.2)):
        assert reached(name) == pytest.approx(before, abs=0.01), name


def test_a_burst_at_the_first_monster_reaches_less_than_one_put_on_a_place(monkeypatch):
    from poe2_engine import official_credit
    from poe2_engine.sim import PIERCED_IN_A_PACK, _burst_reach, _first_met_reach, _skill_coverage_factor
    from poe2_engine.skill_geometry import FIRST_MONSTER_BURSTS, resolve_skill_geometry

    def reached(name, **change):
        geo = resolve_skill_geometry(name, aoe_mod=1.0)
        return _skill_coverage_factor(None, 1.0, None, replace(geo, **change)), geo

    # Counted on 44 filmed 1.0 fights: 2.98 to 3.34 at 2.4 m and 3.17 to 3.40 at 2.5 m.
    for name, low, high in (("Poisonburst Arrow", 2.98, 3.34), ("Snipe", 3.17, 3.40)):
        monsters, geo = reached(name)
        assert geo.granted_effect_id in FIRST_MONSTER_BURSTS and low <= monsters <= high, name
        assert monsters == pytest.approx(_first_met_reach(geo.radius_m or geo.secondary_radius_m))
    # Its bolt is fired at the ground, so the player chooses the place. Counted 4.35 to 4.63 when monsters block the way.
    assert reached("Explosive Shot")[0] == pytest.approx(_burst_reach(3.0))
    # Paid is the projectile. The area belongs to a part that earns nothing.
    for name in ("Ice Shards", "Stormcaller Arrow", "Whirlwind Lance"):
        assert reached(name)[0] == reached(name, secondary_radius_m=9.0)[0] == 1.0, name
    assert reached("Frost Darts", projectiles=1)[0] == 1.0
    for name in ("Glacial Lance", "Explosive Spear", "Storm Lance", "Fragmentation Rounds"):
        assert reached(name)[0] == reached(name, secondary_radius_m=9.0)[0] == PIERCED_IN_A_PACK, name
    # The fragments already pay most of their volley on each monster, so neither their number nor their Pierce adds reach.
    volley = _base_stats(projectile_count=12.0, pierce_count=4.0, can_shotgun=True)
    assert _skill_coverage_factor(None, 1.0, volley, resolve_skill_geometry("Fragmentation Rounds", aoe_mod=1.0)) == PIERCED_IN_A_PACK
    # With a paid refill every lance has its Frenzy Charge: officially charged_lance_explosion is gated (stays at PIERCED_IN_A_PACK);
    # when allowed() enables charged_lance_explosion, the fragments explode over 2.6 m.
    lance = resolve_skill_geometry("Glacial Lance", aoe_mod=1.0)
    plain = _base_stats(pierce_count=100.0)
    assert _skill_coverage_factor(None, 1.0, plain, lance) == PIERCED_IN_A_PACK
    assert _skill_coverage_factor(None, 1.0, replace(plain, use_setup_seconds=0.4), lance) == PIERCED_IN_A_PACK
    orig_allowed = official_credit.allowed
    monkeypatch.setattr(official_credit, "allowed", lambda r, c, **kw: True if (r == "pack_reach_per_use" and c == "charged_lance_explosion") else orig_allowed(r, c, **kw))
    assert _skill_coverage_factor(None, 1.0, replace(plain, use_setup_seconds=0.4), lance) == pytest.approx(_burst_reach(2.6) + 0.5)
    # Where the calculator prices the part with the area, it reports the radius of that part, and the reach stays.
    for name, radius in (("Ice Shards", 2.5), ("Explosive Spear", 2.8), ("Stormcaller Arrow", 2.5), ("Frost Darts", 1.8),
                         ("Glacial Lance", 2.6), ("Fragmentation Rounds", 2.0)):
        assert reached(name, radius_m=radius)[0] > 3.0, name
    # The impacts scatter over 3.5 m, so the best place for one of 0.8 m is already generous (counted 0.5 to 1.7).
    assert reached("Stormblast Bolts")[0] == pytest.approx(_burst_reach(0.8))


def test_a_slam_reaches_what_stands_in_front_of_the_player():
    from poe2_engine.sim import _burst_reach, _skill_coverage_factor
    from poe2_engine.skill_geometry import LEAPS_TO_A_PLACE, SLAM_CONTACT_M, resolve_skill_geometry

    def reached(name, aoe=1.0, radius=0.0):
        geo = resolve_skill_geometry(name, aoe_mod=aoe)
        return _skill_coverage_factor(None, aoe, None, replace(geo, radius_m=radius) if radius else geo), geo

    slams = ("Furious Slam", "Earthquake", "Rolling Slam", "Supercharged Slam")
    assert {reached(name)[1].granted_effect_id for name in slams} == set(SLAM_CONTACT_M)
    # Uses until the monsters of filmed 1.0 fights are dead, with the contact points of the client. Between a player who
    # stands still and one who steps for the best place before each use.
    for name, radius, low, high in (("Earthquake", 1.8, 1.9, 2.7), ("Supercharged Slam", 1.6, 1.9, 2.6),
                                    ("Furious Slam", 2.0, 2.0, 2.7), ("Furious Slam", 3.0, 2.6, 3.3),
                                    ("Furious Slam", 3.6, 3.0, 3.6)):
        assert low <= reached(name, radius=radius)[0] <= high, (name, radius)
    for name in slams:
        small, wide = reached(name, 0.6), reached(name, 1.5)
        assert 1.0 < small[0] < wide[0], "more area still reaches more"
        for monsters, geo in (small, wide):
            assert monsters < _burst_reach(geo.radius_m or geo.secondary_radius_m) + 0.1, "no better than any place"

    second = resolve_skill_geometry("Rolling Slam", aoe_mod=1.0)
    assert (second.radius_m or second.secondary_radius_m) == 1.8, "paid for the second slam, not the first of 1.4 m"

    # A leap lands on the place it is aimed at, like any burst on a place.
    for name in ("Leap Slam", "Molten Crash"):
        monsters, geo = reached(name)
        assert geo.granted_effect_id in LEAPS_TO_A_PLACE and monsters == pytest.approx(_burst_reach(geo.radius_m))

    # These do not burst at one contact in front of the player or were not checked: they reach what they did before.
    for name, before in (("Sunder", 4.14), ("Shield Wall", 6.36), ("Volcanic Fissure", 4.18), ("Boneshatter", 1.75),
                         ("Perfect Strike", 1.75), ("Hammer of the Gods", 5.38), ("Detonate Dead", 5.8),
                         ("Shield Charge", 4.80), ("Thunderous Leap", 5.1)):
        assert reached(name)[0] == pytest.approx(before, abs=0.01), name


def test_a_second_skill_for_packs_reaches_what_one_use_hits(monkeypatch):
    from poe2_engine import official_credit
    from poe2_engine.sim import _burst_reach, _skill_coverage_factor
    from poe2_engine.skill_geometry import AIMED_BURSTS, resolve_skill_geometry

    def reached(name, radius=0.0, stats=None, **change):
        geo = resolve_skill_geometry(name, aoe_mod=1.0)
        if radius:
            change["radius_m" if geo.radius_m else "secondary_radius_m"] = radius
        return _skill_coverage_factor(None, 1.0, stats, replace(geo, **change))

    # Eight over the uses until the monsters of 58 filmed 1.0 fights are dead, for hits that kill.
    # Rolling Magma's multi-bounce (rolling_magma_bounces) is gated officially to single-impact _burst_reach
    # and earns multi-bounce reach when allowed() permits pack_reach_per_use/rolling_magma_bounces.
    for name, radius, low, high in (
            ("Comet", 1.8, 3.2, 3.4), ("Comet", 2.8, 4.2, 4.6), ("Fireball", 1.2, 1.8, 2.15), ("Fireball", 1.7, 2.25, 2.65),
            ("Fireball", 2.3, 2.9, 3.2), ("Oil Barrage", 1.4, 2.4, 3.3), ("Oil Barrage", 2.1, 3.1, 4.1),
            ("Molten Blast", 1.2, 2.2, 3.15), ("Molten Blast", 1.6, 2.65, 3.55)):
        assert low <= reached(name, radius) <= high, (name, radius)
    assert reached("Rolling Magma", 1.4) == pytest.approx(_burst_reach(1.4))
    orig_allowed = official_credit.allowed
    monkeypatch.setattr(official_credit, "allowed", lambda r, c, **kw: True if (r == "pack_reach_per_use" and c == "rolling_magma_bounces") else orig_allowed(r, c, **kw))
    for name, radius, low, high in (
            ("Rolling Magma", 1.1, 3.2, 3.35), ("Rolling Magma", 1.4, 3.6, 3.8), ("Rolling Magma", 1.8, 4.2, 4.35)):
        assert low <= reached(name, radius) <= high, (name, radius)
    monkeypatch.setattr(official_credit, "allowed", orig_allowed)

    # Less area reaches less, also below the 1.3 m that Rolling Magma got for free. Half of the builds use Concentrated Area.
    for name in ("Comet", "Fireball", "Oil Barrage", "Rolling Magma", "Molten Blast"):
        assert reached(name, 1.0) < reached(name, 1.2) < reached(name, 1.6), name
        assert reached(name, 1.2) < reached(name), name

    assert {resolve_skill_geometry(n).granted_effect_id for n in ("Comet", "Oil Barrage", "Molten Blast")} == AIMED_BURSTS
    assert reached("Comet", secondary_radius_m=9.0) == reached("Comet"), "the Fire-infused area is another use"
    shots = [reached("Oil Barrage", projectiles=n) for n in (1, 3, 5)]
    assert shots == [pytest.approx(_burst_reach(2.1))] * 3, "every shot hits the same monsters and is in the damage"
    assert reached("Oil Barrage", stats=_base_stats(projectile_count=3.0, chain_count=1.0)) > shots[0], "a chain moves on"

    # Ball Lightning no longer earns unpaid 2.6 m Fire-Infused explosion radius (uses base 1.6 m arc radius -> 3.25).
    for name, before in (("Ball Lightning", 3.25), ("Explosive Shot", 4.75), ("Firestorm", 6.72), ("Explosive Grenade", 5.33),
                         ("Rain of Arrows", 7.48), ("Volcano", 2.5)):
        assert reached(name) == pytest.approx(before, abs=0.01), name
