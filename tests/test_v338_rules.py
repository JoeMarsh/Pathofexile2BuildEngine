"""Regression controls for Rules v3.38 (Phase 4 Batches 4-6 official leak closures & pricing fixes).

Covers positive and negative controls for all 11 Batch 4-6 audited rules:
1.  `alchemists_boon_passive_charge_income` — closed official modDB leak & >2x experimental double-count.
2.  `combat_frenzy_supply` — closed official non-consuming bypass + Resonance & rival-consumer guards.
3.  `teleport_strike_map_travel` — closed official Flicker Strike range leak & tightened Eviscerate speed.
4.  `waystone_adjacent_pack_exposure` — PoE2 1.0.1 City reduced-effect tablet rounding (`math.ceil`).
5.  `fire_spell_on_hit_trigger_credit` — deleted flat 1.15x; requires melee attack + MetaCastFireSpellOnHitPlayer witness; never on packs.
6.  `mirage_archer_uptime_credit` — deleted flat 1.28x; requires non-empty witness; excludes Blink & incompatible crossbows; never on packs.
7.  `infusion_remnant_supply_rates` — removed Solar Orb; strict element match; clear-rotation isolation; 1.0.1 ceilings & Elemental Focus lockout.
8.  `blink_roll_availability` — replaced flat 1.22x with 1.0.1 kinematics; no 3.5s fallback when disabled.
9.  `army_draws_pack_attacks` — excludes untargetable minions (Ravenous Swarm, Mist Raven) & single non-taunting totems.
10. `dart_traps_on_hazards` (`rearm`) — DEFAULT_REARM_TIME=0.75 fallback, Heavy Trap 4.0s boss decay, Spearfield boss_share < 1.0.
11. `own_parts_at_once` — 1.0.1 Blade Plunge 0.830 ratio (0.277) and tightened Rolling Slam (0.214) / Tempest Flurry (0.25).
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from poe2_engine import (
    charge_cycle,
    hazard_rotation,
    map_device,
    mechanic_primitives as mp,
    official_credit,
    optimizer,
    research_search,
    rotation_optimizer,
    scoring,
    sim,
    sim_native,
    verifier,
)
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, GroupWitness, PoBWorker
from poe2_engine.skill_geometry import resolve_skill_geometry


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def _stats(**overrides) -> BuildStats:
    base = BuildStats.from_dict({
        "effectiveDPS": 200_000.0,
        "totalDPS": 200_000.0,
        "combinedDPS": 200_000.0,
        "fullDPS": 200_000.0,
        "averageDamage": 100_000.0,
        "speed": 2.0,
        "hitChance": 100.0,
        "life": 3500.0,
        "lifeUnreserved": 3500.0,
        "energyShield": 1000.0,
        "mana": 1000.0,
        "manaUnreserved": 900.0,
        "manaCost": 25.0,
        "manaRegen": 150.0,
        "lifeRegen": 100.0,
        "totalEHP": 35_000.0,
        "physMaxHit": 6000.0,
        "fireMaxHit": 18_000.0,
        "coldMaxHit": 18_000.0,
        "lightningMaxHit": 18_000.0,
        "minEleMaxHit": 18_000.0,
        "chaosMaxHit": 6000.0,
        "fireRes": 75.0,
        "coldRes": 75.0,
        "lightningRes": 75.0,
        "chaosRes": 40.0,
        "moveSpeedMod": 1.30,
    })
    return replace(base, **overrides)


# ---------------------------------------------------------------------------
# 0. Version bump & strict zero-promotion invariant
# ---------------------------------------------------------------------------


def test_v338_sim_version_and_zero_unverified_promotions():
    assert tuple(int(p) for p in sim.SIM_VERSION.lstrip("v").split(".")) >= (3, 38)
    assert tuple(int(p) for p in sim.ENCOUNTER_RULES_VERSION.lstrip("v").split(".")) >= (3, 38)
    reg = mp.load_verified_interactions()
    assert len(reg.verified()) == 30
    assert len(reg.by_status("disproved")) == 2
    batch4_6_unverified = (
        "alchemists_boon_passive_charge_income",
        "infusion_remnant_supply_rates",
        "blink_roll_availability",
        "teleport_strike_map_travel",
        "own_parts_at_once",
        "waystone_adjacent_pack_exposure",
        "army_draws_pack_attacks",
        "fire_spell_on_hit_trigger_credit",
        "mirage_archer_uptime_credit",
        "combat_frenzy_supply",
    )
    for rid in batch4_6_unverified:
        rule = reg.get(rid)
        assert rule is not None and rule.status == "unverified_hypothesis" and rule.tier == 2, rid
    darts = reg.get("dart_traps_on_hazards")
    assert darts is not None and darts.status == "verified"
    assert next(p for p in darts.parts if p.id == "rearm").state == "unresolved"
    assert not official_credit.allowed("dart_traps_on_hazards", "rearm")


# ---------------------------------------------------------------------------
# 1. Alchemist's Boon official leak closure & single gem-scaled experimental credit
# ---------------------------------------------------------------------------


def test_alchemists_boon_official_zero_leak_and_single_gem_scaled_experimental_credit(gd, monkeypatch):
    # Live PoB2 bridge witness: Alchemist's Boon is cleanly separated from belt/passive regen.
    belt = {"slot": "Belt", "raw": "Rarity: Magic\nFine Belt\nFlasks gain 0.32 Charges per Second\n"}
    lflask = {"slot": "Flask 1", "raw": "Rarity: Normal\nUltimate Life Flask\n"}
    mflask = {"slot": "Flask 2", "raw": "Rarity: Normal\nUltimate Mana Flask\n"}
    base_spec = dict(
        classId=2, ascendancyId=1, level=95, nodes=[], items=[belt, lflask, mflask],
        skills=[
            {"gems": [{"name": "Lightning Arrow", "level": 20, "quality": 20}], "includeInFullDPS": True},
            {"gems": [{"name": "Alchemist's Boon", "level": 20, "quality": 20}], "enabled": True},
        ],
        config={"customMods": "+200 to Spirit\n+200 to Dexterity"},
        mainSocketGroup=1, activeWeaponSet=1,
    )
    with closing(PoBWorker()) as w:
        ev_l20 = w.evaluate_spec(base_spec)
        assert ev_l20.ok
        rf20 = ev_l20.stats.recovery_flasks
        assert rf20["life"]["regen"] == pytest.approx(0.32, abs=1e-4)
        assert rf20["mana"]["regen"] == pytest.approx(0.32, abs=1e-4)
        assert rf20["alchemistsBoonRegen"] == pytest.approx(46.0 / 60.0, abs=1e-4)

        ev_l4 = w.evaluate_spec(dict(base_spec, skills=[
            base_spec["skills"][0],
            {"gems": [{"name": "Alchemist's Boon", "level": 4, "quality": 0}], "enabled": True},
        ]))
        assert ev_l4.ok
        assert ev_l4.stats.recovery_flasks["life"]["regen"] == pytest.approx(0.32, abs=1e-4)
        assert ev_l4.stats.recovery_flasks["alchemistsBoonRegen"] == pytest.approx(24.0 / 60.0, abs=1e-4)

        # Inactive weapon set, insufficient Dexterity, and over-reserved Spirit must export 0.0 boon regen & 0 leak.
        ev_set2 = w.evaluate_spec(dict(base_spec, skills=[
            base_spec["skills"][0],
            {"gems": [{"name": "Alchemist's Boon", "level": 20, "quality": 20}], "enabled": True, "set1": False, "set2": True},
        ]))
        ev_dex = w.evaluate_spec(dict(base_spec, config={"customMods": "+200 to Spirit"}))
        ev_spirit = w.evaluate_spec(dict(base_spec, config={"customMods": "-100 to Spirit\n+200 to Dexterity"}))
        for bad_ev in (ev_set2, ev_dex, ev_spirit):
            assert bad_ev.ok
            assert bad_ev.stats.recovery_flasks["life"]["regen"] == pytest.approx(0.32, abs=1e-4)
            assert bad_ev.stats.recovery_flasks["alchemistsBoonRegen"] == 0.0

    # Simulator official vs experimental parity (boss & map + Python vs C bit-exact).
    la = gd.find_gem("Lightning Arrow")
    rf_boon = {
        "equipped": True,
        "alchemistsBoonRegen": 46.0 / 60.0,
        "life": {"capacity": 75.0, "cost": 10.0, "duration": 3.0, "amount": 1200.0, "gain": 1.4,
                 "instant": 0.0, "regen": 0.32, "alchemistsBoonRegen": 46.0 / 60.0, "lasts": False},
        "mana": {"capacity": 75.0, "cost": 10.0, "duration": 3.0, "amount": 400.0, "gain": 1.2,
                 "instant": 0.0, "regen": 0.32, "alchemistsBoonRegen": 46.0 / 60.0, "lasts": False},
    }
    rf_plain = {
        "equipped": True,
        "alchemistsBoonRegen": 0.0,
        "life": {**rf_boon["life"], "alchemistsBoonRegen": 0.0},
        "mana": {**rf_boon["mana"], "alchemistsBoonRegen": 0.0},
    }
    st_boon = _stats(active_buffs=["Alchemist's Boon"], recovery_flasks=rf_boon)
    st_plain = _stats(active_buffs=[], recovery_flasks=rf_plain)

    # Official mode: Alchemist's Boon adds 0.0 regen in both boss and map setups.
    bp_off = sim._PreparedBossSetup(st_boon, la, 1.0, "hardcore", False, "competent", None, None, None)
    assert bp_off.has_alchemist_boon is False
    assert bp_off.lf_regen == pytest.approx(0.32)
    assert bp_off.mf_regen == pytest.approx(0.32)
    boss_boon_off = sim.simulate_boss_encounter(st_boon, "pinnacle_arbiter", runs=12, seed=41, main_gem=la, playstyle="hardcore")
    boss_plain_off = sim.simulate_boss_encounter(st_plain, "pinnacle_arbiter", runs=12, seed=41, main_gem=la, playstyle="hardcore")
    assert boss_boon_off == boss_plain_off
    map_boon_off = sim.simulate_map_run(st_boon, main_gem=la, runs=6, seed=41, playstyle="hardcore")
    map_plain_off = sim.simulate_map_run(st_plain, main_gem=la, runs=6, seed=41, playstyle="hardcore")
    assert map_boon_off == map_plain_off

    # Experimental mode: real gem-scaled 46/60 added ONCE (not >2x double-counted, not hardcoded 40/60).
    real_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda rule, *a, **k: rule == "alchemists_boon_passive_charge_income" or real_allowed(rule, *a, **k),
    )
    bp_exp = sim._PreparedBossSetup(st_boon, la, 1.0, "hardcore", False, "competent", None, None, None)
    assert bp_exp.has_alchemist_boon is True
    assert bp_exp.lf_regen == pytest.approx(0.32 + 46.0 / 60.0)
    assert bp_exp.mf_regen == pytest.approx(0.32 + 46.0 / 60.0)
    assert not hasattr(sim, "ALCHEMISTS_BOON_CHARGES"), "hardcoded L20 constant must be removed"

    # Bit-exact parity between C kernel and pure-Python sim under experimental Alchemist's Boon.
    c_boss = sim.simulate_boss_encounter(st_boon, "pinnacle_arbiter", runs=12, seed=41, main_gem=la, playstyle="hardcore")
    c_map = sim.simulate_map_run(st_boon, main_gem=la, runs=6, seed=41, playstyle="hardcore")
    monkeypatch.setattr(sim_native, "is_available", lambda: False)
    py_boss = sim.simulate_boss_encounter(st_boon, "pinnacle_arbiter", runs=12, seed=41, main_gem=la, playstyle="hardcore")
    py_map = sim.simulate_map_run(st_boon, main_gem=la, runs=6, seed=41, playstyle="hardcore")
    assert c_boss == py_boss
    assert c_map == py_map


# ---------------------------------------------------------------------------
# 2. Combat Frenzy official bypass closure + Resonance & rival-consumer guards
# ---------------------------------------------------------------------------


def test_combat_frenzy_official_bypass_closed_and_resonance_rival_guards(gd, monkeypatch):
    frag = gd.find_gem("Fragmentation Rounds")
    cf = [gd.find_gem("Combat Frenzy")]
    st_plain = _stats(pin_buildup_avg=60.0, frenzy_capacity=3)
    st_res = _stats(pin_buildup_avg=60.0, frenzy_capacity=3, resonance_keystone=True)

    # Official mode: 0 credit for both normal and Resonance builds in verifier AND optimizer.
    for st in (st_plain, st_res):
        w_cfg, _ = verifier.witness_earned_config({}, frag, cf, [], st, group_witnesses=[], game_data=gd)
        i_cfg = optimizer.infer_earned_config({}, frag, cf, [], st)
        for cfg in (w_cfg, i_cfg):
            assert not cfg.get("useFrenzyCharges")
            assert not cfg.get("usePowerCharges")

    # Experimental mode: positive control enables useFrenzyCharges (or usePowerCharges with Resonance).
    real_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda rule, *a, **k: rule == "combat_frenzy_supply" or real_allowed(rule, *a, **k),
    )
    w_exp, _ = verifier.witness_earned_config({}, frag, cf, [], st_plain, group_witnesses=[], game_data=gd)
    i_exp = optimizer.infer_earned_config({}, frag, cf, [], st_plain)
    assert w_exp.get("useFrenzyCharges") is True and i_exp.get("useFrenzyCharges") is True
    w_res_exp, _ = verifier.witness_earned_config({}, frag, cf, [], st_res, group_witnesses=[], game_data=gd)
    i_res_exp = optimizer.infer_earned_config({}, frag, cf, [], st_res)
    assert w_res_exp.get("usePowerCharges") is True and i_res_exp.get("usePowerCharges") is True

    # found_charge_gain guards: Resonance and rival consumers (Ferocity, Tumult, Charge Regulation, Barrage) return 1.0.
    main = GroupWitness(
        index=1, label="Main", gem_name="Glacial Lance", gems=["Glacial Lance"],
        speed=2.0, average_damage=50_000.0, charged_part_damage=150_000.0, frenzy_cooldown=6.1,
    )
    assert charge_cycle.found_charge_gain(main, 2.0, 6.1, stats=st_plain, game_data=gd) > 1.0
    assert charge_cycle.found_charge_gain(main, 2.0, 6.1, stats=st_res, game_data=gd) == 1.0
    for rival_sup in ("Ferocity", "Tumult"):
        assert charge_cycle.found_charge_gain(main, 2.0, 6.1, stats=st_plain, supports=[rival_sup], game_data=gd) == 1.0
        assert charge_cycle.found_charge_gain(
            replace(main, gems=["Glacial Lance", rival_sup]), 2.0, 6.1, stats=st_plain, game_data=gd
        ) == 1.0
    for rival_buff in ("Charge Regulation", "Barrage"):
        assert charge_cycle.found_charge_gain(
            main, 2.0, 6.1, stats=replace(st_plain, active_buffs=[rival_buff]), game_data=gd
        ) == 1.0
        rival_grp = GroupWitness(index=2, label="Buff", gem_name=rival_buff, gems=[rival_buff])
        assert charge_cycle.found_charge_gain(
            main, 2.0, 6.1, stats=st_plain, groups=[main, rival_grp], game_data=gd
        ) == 1.0


# ---------------------------------------------------------------------------
# 3. Teleport-strike official Flicker Strike leak closure & Eviscerate tightening
# ---------------------------------------------------------------------------


def test_flicker_strike_official_leak_closed_and_eviscerate_tightened(gd, monkeypatch):
    flicker = gd.find_gem("Flicker Strike")
    evis = gd.find_gem("Eviscerate")
    geo_flicker = resolve_skill_geometry("Flicker Strike")
    geo_evis = resolve_skill_geometry("Eviscerate")
    assert geo_flicker is not None and geo_flicker.range_m >= 7.0
    st = _stats(move_speed_mod=1.30)

    def _prep(gem, geo):
        setup = sim._PackSetup()
        return sim._PreparedMapOption(
            st, gem, None, None, None, 1.0, gem, geo, 0.0, "main", None, None, 0, setup, 82, 1.0,
        )

    # Official mode: BOTH Flicker Strike and Eviscerate get ordinary melee 1.04 engage_dist_mult and 1.0x move_mps.
    f_off = _prep(flicker, geo_flicker)
    e_off = _prep(evis, geo_evis)
    base_mps = 3.7 * 1.30
    assert f_off.engage_dist_mult == pytest.approx(1.04)
    assert e_off.engage_dist_mult == pytest.approx(1.04)
    assert f_off.base_move_mps == pytest.approx(base_mps)
    assert e_off.base_move_mps == pytest.approx(base_mps)

    # Experimental mode: strictly gated; Eviscerate tightened (0.92, no stacked 1.12x move speed).
    real_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda rule, *a, **k: rule == "teleport_strike_map_travel" or real_allowed(rule, *a, **k),
    )
    f_exp = _prep(flicker, geo_flicker)
    e_exp = _prep(evis, geo_evis)
    assert f_exp.engage_dist_mult == pytest.approx(0.85)
    assert e_exp.engage_dist_mult == pytest.approx(0.92)
    assert f_exp.base_move_mps == pytest.approx(base_mps), "no stacked 1.12x move speed"
    assert e_exp.base_move_mps == pytest.approx(base_mps), "no stacked 1.12x move speed"


# ---------------------------------------------------------------------------
# 4. PoE2 1.0.1 City Tablet rounding
# ---------------------------------------------------------------------------


def test_city_tablet_rounding_poe2_101():
    assert map_device._scale_tablet_value(1, 0.75) == 1
    assert map_device._scale_tablet_value(5, 0.75) == 4
    assert map_device._scale_tablet_value(4, 0.75) == 3
    assert not official_credit.allowed("waystone_adjacent_pack_exposure", "")


# ---------------------------------------------------------------------------
# 5. Fire Spell on Hit: melee + MetaCastFireSpellOnHitPlayer witness only, never on packs
# ---------------------------------------------------------------------------


def test_fire_spell_on_hit_requires_melee_and_triggered_fire_spell_witness(gd):
    sunder = gd.find_gem("Sunder")
    rapid = gd.find_gem("Rapid Shot")
    incin = gd.find_gem("Incinerate")
    arsonist = gd.find_gem("Skeletal Arsonist")

    st_melee = _stats(active_buffs=["Fire Spell on Hit"], effective_dps=1000.0, skill_flags={"melee": True, "attack": True})
    st_nonmelee = _stats(active_buffs=["Fire Spell on Hit"], effective_dps=1000.0, skill_flags={"melee": False, "attack": False})

    valid_w = [GroupWitness(
        index=2, label="Fire Spell on Hit", gem_name="Fire Spell on Hit",
        granted_effect_id="MetaCastFireSpellOnHitPlayer", gems=["Fire Spell on Hit", "Fireball"],
        own_dps=120.0, average_damage=240.0, trigger_rate=0.5,
    )]
    empty_w = [GroupWitness(
        index=2, label="Fire Spell on Hit", gem_name="Fire Spell on Hit",
        granted_effect_id="MetaCastFireSpellOnHitPlayer", gems=["Fire Spell on Hit"],
        own_dps=0.0, trigger_rate=0.0,
    )]
    untriggered_w = [GroupWitness(
        index=2, label="Fire Spell on Hit", gem_name="Fire Spell on Hit",
        granted_effect_id="MetaCastFireSpellOnHitPlayer", gems=["Fire Spell on Hit", "Fireball"],
        own_dps=1200.0, average_damage=1400.0, trigger_rate=0.0,
    )]

    # Official mode: always 1.0.
    assert scoring.honest_meta_dps_multiplier(sunder, st_melee, group_witnesses=valid_w) == 1.0

    with research_search.experiment({"fire_spell_on_hit_trigger_credit"}):
        # Negative controls: non-melee builds, empty group, trigger_rate==0, and map packs ALL get 1.0.
        for nm_gem in (rapid, incin, arsonist):
            assert scoring.honest_meta_dps_multiplier(nm_gem, st_nonmelee, group_witnesses=valid_w) == 1.0
            assert scoring.honest_meta_dps_multiplier(nm_gem, st_nonmelee, group_witnesses=empty_w) == 1.0
        assert scoring.honest_meta_dps_multiplier(sunder, st_melee, group_witnesses=empty_w) == 1.0
        assert scoring.honest_meta_dps_multiplier(sunder, st_melee, group_witnesses=None) == 1.0
        assert scoring.honest_meta_dps_multiplier(sunder, st_melee, group_witnesses=untriggered_w) == 1.0
        assert scoring.honest_meta_dps_multiplier(sunder, st_melee, group_witnesses=valid_w, for_pack=True) == 1.0
        # Positive control: legal melee + triggered Fire Spell witness on boss.
        assert scoring.honest_meta_dps_multiplier(sunder, st_melee, group_witnesses=valid_w) == pytest.approx(1.12)

    # Live PoBWorker bridge check: Sunder + Fireball gets trigger_rate > 0; Rapid Shot gets trigger_rate == 0.
    mace = {"slot": "Weapon 1", "raw": "Rarity: Rare\nTest Mace\nCultist Greathammer\nAdds 100 to 200 Physical Damage\n"}
    xbow = {"slot": "Weapon 1", "raw": "Rarity: Rare\nTest Xbow\nGemini Crossbow\nAdds 100 to 200 Physical Damage\n"}
    with closing(PoBWorker()) as w:
        ev_m = w.evaluate_spec(dict(
            classId=3, ascendancyId=3, level=95, nodes=[5852, 5386, 22541], items=[mace],
            skills=[
                {"gems": [{"name": "Sunder", "level": 20, "quality": 20}], "includeInFullDPS": True},
                {"label": "Fire Spell on Hit", "gems": [
                    {"name": "Fire Spell on Hit", "level": 20, "quality": 0},
                    {"name": "Fireball", "level": 20, "quality": 0},
                ], "includeInFullDPS": False},
            ],
            config={"customMods": "+200 to Spirit\n+200 to Strength\n+200 to Intelligence"},
            mainSocketGroup=1, activeWeaponSet=1, includeGroupWitness=True,
        ))
        assert ev_m.ok
        gw_m = ev_m.group_witnesses[1]
        assert gw_m.granted_effect_id == "MetaCastFireSpellOnHitPlayer"
        assert gw_m.trigger_rate > 0.0 and gw_m.own_dps > 0.0

        ev_r = w.evaluate_spec(dict(
            classId=3, ascendancyId=3, level=95, nodes=[5852, 5386, 22541], items=[xbow],
            skills=[
                {"gems": [{"name": "Rapid Shot", "level": 20, "quality": 20}], "includeInFullDPS": True},
                {"label": "Fire Spell on Hit", "gems": [
                    {"name": "Fire Spell on Hit", "level": 20, "quality": 0},
                    {"name": "Fireball", "level": 20, "quality": 0},
                ], "includeInFullDPS": False},
            ],
            config={"customMods": "+200 to Spirit\n+200 to Strength\n+200 to Dexterity\n+200 to Intelligence"},
            mainSocketGroup=1, activeWeaponSet=1, includeGroupWitness=True,
        ))
        assert ev_r.ok
        with research_search.experiment({"fire_spell_on_hit_trigger_credit"}):
            assert scoring.honest_meta_dps_multiplier(rapid, ev_r.stats, group_witnesses=ev_r.group_witnesses) == 1.0
            assert scoring.honest_meta_dps_multiplier(sunder, ev_m.stats, group_witnesses=ev_m.group_witnesses) > 1.0


# ---------------------------------------------------------------------------
# 6. Projected Mirage: witness ceiling, Blink exclusion, empty-group & pack guards
# ---------------------------------------------------------------------------


def test_projected_mirage_witness_ceiling_blink_and_crossbow_guards(gd):
    bolts = gd.find_gem("Stormblast Bolts")
    st_pm = _stats(active_buffs=["Projected Mirage"], effective_dps=1000.0)
    st_pm_blink = _stats(active_buffs=["Projected Mirage", "Blink"], effective_dps=1000.0, blink_cooldown=3.5)

    valid_w = [GroupWitness(
        index=2, label="Mirage Archer (Explosive Shot)", gem_name="Projected Mirage",
        granted_effect_id="MetaMirageArcherPlayer", gems=["Projected Mirage", "Explosive Shot"],
        own_dps=400.0, duration=7.0, cooldown=10.0,
    )]
    empty_w = [GroupWitness(
        index=2, label="Mirage Archer", gem_name="Projected Mirage",
        granted_effect_id="MetaMirageArcherPlayer", gems=["Projected Mirage"],
        own_dps=0.0, duration=7.0, cooldown=10.0,
    )]

    # Official mode: always 1.0.
    assert scoring.honest_meta_dps_multiplier(bolts, st_pm, group_witnesses=valid_w) == 1.0

    with research_search.experiment({"mirage_archer_uptime_credit"}):
        assert scoring.honest_meta_dps_multiplier(bolts, st_pm, group_witnesses=empty_w) == 1.0
        assert scoring.honest_meta_dps_multiplier(bolts, st_pm, group_witnesses=None) == 1.0
        assert scoring.honest_meta_dps_multiplier(bolts, st_pm_blink, group_witnesses=valid_w) == 1.0, "Blink replaces Dodge Roll"
        assert scoring.honest_meta_dps_multiplier(bolts, st_pm, group_witnesses=valid_w, for_pack=True) == 1.0, "never on packs"
        assert scoring.honest_meta_dps_multiplier(bolts, st_pm, group_witnesses=valid_w) == pytest.approx(1.0 + 400.0 * 0.7 / 1000.0)

    # Crossbow secondary picker avoids the 6 primary-lacking *AmmoPlayer gems.
    excluded_ammo = {
        "shockburst shards", "galvanic shards", "galvanic rounds",
        "fragmentation rounds", "armour piercing rounds", "incendiary shot", "ice shards",
    }
    picked = optimizer._pick_mirage_secondary_ranged_gem(gd, gd.find_gem("High Velocity Rounds"), {"high velocity rounds"})
    assert picked is not None and picked.name.lower() not in excluded_ammo


# ---------------------------------------------------------------------------
# 7. Infusion remnant supply rates: Solar Orb removed, element match, clear isolation, 1.0.1 ceilings
# ---------------------------------------------------------------------------


def test_infusion_element_matching_solar_orb_clear_isolation_and_ceilings(gd):
    assert "solar orb" not in optimizer._INFUSION_GENERATOR_SKILLS
    spark = gd.find_gem("Spark")
    arc = gd.find_gem("Arc")
    volcano = gd.find_gem("Volcano")
    assert optimizer.consumed_infusion_elements(spark) == frozenset({"cold"})
    assert optimizer.consumed_infusion_elements(arc) == frozenset({"lightning"})
    assert optimizer.consumed_infusion_elements(volcano) == frozenset()

    oos_group = [{"gems": [{"name": "Orb of Storms"}]}]
    siphon_gem = [gd.find_gem("Siphon Elements")]

    # Official mode: strictly False.
    assert not optimizer.resolve_stat_set_conditions_from_groups({}, oos_group, game_data=gd, main_gem=arc)["has_infusion"]

    with research_search.experiment({"infusion_remnant_supply_rates"}):
        # 1. Volcano consumes 0 infusions -> False even with Siphon Elements.
        assert not optimizer.resolve_stat_set_conditions_from_groups(
            {"conditionEnemyShocked": True}, [], spirit_gems=siphon_gem, game_data=gd, main_gem=volcano
        )["has_infusion"]
        # 2. Map-clear pack specs (for_pack=True) NEVER unlock unthrottled infused statSets.
        assert not optimizer.resolve_stat_set_conditions_from_groups(
            {"conditionEnemyFrozen": True}, [], spirit_gems=siphon_gem, game_data=gd, main_gem=spark, for_pack=True
        )["has_infusion"]
        # 3. Element mismatch: Lightning-only Orb of Storms does NOT unlock Cold-only Spark without Elemental Equilibrium.
        assert not optimizer.resolve_stat_set_conditions_from_groups(
            {}, oos_group, game_data=gd, main_gem=spark
        )["has_infusion"]
        # Positive controls: matches Lightning consumer Arc, or matches Spark with Elemental Equilibrium.
        assert optimizer.resolve_stat_set_conditions_from_groups(
            {}, oos_group, game_data=gd, main_gem=arc
        )["has_infusion"]
        assert optimizer.resolve_stat_set_conditions_from_groups(
            {}, oos_group, game_data=gd, main_gem=spark, allocated_keystones=["Elemental Equilibrium"]
        )["has_infusion"]
        # 4. Elemental Focus locks out Siphon/Snap ailments.
        assert not optimizer.resolve_stat_set_conditions_from_groups(
            {"conditionEnemyFrozen": True}, [{"gems": [{"name": "Snap"}]}],
            game_data=gd, main_gem=spark, main_supports=["Elemental Focus"]
        )["has_infusion"]

        # 5. Boss cycle enforcement: Orb of Storms gives 0 supply to Cold-only Spark; Elemental Focus blocks Snap.
        st_cold = _stats(effective_dps=1_000_000.0, total_dps=1_000_000.0, speed=2.0, freeze_chance=40.0)
        main_spark = GroupWitness(index=1, label="Main", gem_name="Spark", speed=2.0, stat_set=2)
        gw_oos = GroupWitness(index=2, label="Orb", gem_name="Orb of Storms", speed=1.0, duration=12.0)
        gw_snap = GroupWitness(index=2, label="Snap", gem_name="Snap", speed=1.0)

        m_mismatch = rotation_optimizer.evaluate_paid_boss_cycle(spark, [], st_cold, [main_spark, gw_oos], gd)
        m_ef_snap = rotation_optimizer.evaluate_paid_boss_cycle(
            spark, ["Elemental Focus"], replace(st_cold, cannot_freeze=True), [main_spark, gw_snap], gd
        )
        m_valid_snap = rotation_optimizer.evaluate_paid_boss_cycle(spark, [], st_cold, [main_spark, gw_snap], gd)
        assert m_mismatch.realized_paid_dps < m_valid_snap.realized_paid_dps
        assert m_ef_snap.realized_paid_dps < m_valid_snap.realized_paid_dps


# ---------------------------------------------------------------------------
# 8. Blink kinematic ceiling & no 3.5s fallback when disabled
# ---------------------------------------------------------------------------


def test_blink_kinematic_speed_ceiling_and_no_disabled_fallback(gd):
    la = gd.find_gem("Lightning Arrow")
    # Disabled Blink (blink_cooldown=0.0): must NOT fall back to 3.5s and must give 1.0x speed.
    st_disabled = _stats(active_buffs=["Blink"], blink_cooldown=0.0, move_speed_mod=1.30)
    bp_dis = sim._PreparedBossSetup(st_disabled, la, 1.0, "softcore", False, "competent", None, None, None)
    assert bp_dis.has_blink is False and bp_dis.blink_cd == 0.0
    assert sim._blink_map_move_speed_mult(st_disabled) == 1.0

    # 1.0.1 kinematic upper bounds (d_blink=4.9m, cast_time=0.70s, base_move=3.7 m/s).
    st_l20_q0 = _stats(active_buffs=["Blink"], blink_cooldown=3.5, blink_cast_time=0.70, move_speed_mod=1.30)
    st_cdr2 = _stats(active_buffs=["Blink"], blink_cooldown=3.5 / 1.5, blink_cast_time=0.70, move_speed_mod=1.30)
    st_fast = _stats(active_buffs=["Blink"], blink_cooldown=3.5, blink_cast_time=0.70, move_speed_mod=2.00)
    r_l20 = sim._blink_map_move_speed_mult(st_l20_q0, 3.7)
    r_cdr = sim._blink_map_move_speed_mult(st_cdr2, 3.7)
    assert 1.07 < r_l20 < 1.08, f"expected ~1.076 at 1.30x MS, got {r_l20}"
    assert 1.10 < r_cdr < 1.11, f"expected ~1.105 with CDR II at 1.30x MS, got {r_cdr}"
    assert r_cdr < 1.22, "must strictly beat disproved flat 1.22x overpay"
    assert sim._blink_map_move_speed_mult(st_fast, 3.7) == 1.0, "walking faster than Blink clamps to 1.0"

    # Official mode: enabled Blink gets 0 map speed lift.
    st_no_blink = replace(st_l20_q0, active_buffs=[], blink_cooldown=0.0)
    assert sim.simulate_map_run(st_l20_q0, main_gem=la, runs=4, seed=9).maps_per_hour == sim.simulate_map_run(
        st_no_blink, main_gem=la, runs=4, seed=9
    ).maps_per_hour


# ---------------------------------------------------------------------------
# 9. Army draws pack attacks: exclude untargetable minions & single non-taunting totems
# ---------------------------------------------------------------------------


def test_army_draws_pack_attacks_excludes_untargetable_minions_and_single_totems(gd, monkeypatch):
    st = _stats(active_totem_limit=1.0)
    reaver = gd.find_gem("Skeletal Reaver")
    swarm = gd.find_gem("Ravenous Swarm")
    raven = gd.find_gem("Mist Raven")
    effigy = gd.find_gem("Dark Effigy")
    mortar = gd.find_gem("Mortar Cannon")
    spell_totem = gd.find_gem("Spell Totem")

    # Official mode: 0 meatshield credit for every skill.
    for g in (reaver, swarm, raven, effigy, mortar, spell_totem):
        prof = sim._compute_exposure_profile(st, g, 5.0)
        assert prof["cc_pack_frac"] == 0.0 and prof["cc_rare_frac"] == 0.0, g.name

    # Experimental mode: untargetable minions and single stationary non-taunting totems STILL get 0.0!
    real_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda rule, *a, **k: rule == "army_draws_pack_attacks" or real_allowed(rule, *a, **k),
    )
    for excluded in (swarm, raven, effigy, mortar, spell_totem):
        prof = sim._compute_exposure_profile(st, excluded, 5.0)
        assert prof["cc_pack_frac"] == 0.0 and prof["cc_rare_frac"] == 0.0, f"{excluded.name} must not get meatshield credit"

    # Positive control: frontline targetable Skeletal Reaver receives experimental credit.
    prof_reaver = sim._compute_exposure_profile(st, reaver, 5.0)
    assert prof_reaver["cc_pack_frac"] == pytest.approx(0.50)
    assert prof_reaver["cc_rare_frac"] == pytest.approx(0.30)


# ---------------------------------------------------------------------------
# 10. Hazard rearm: DEFAULT_REARM_TIME=0.75, Heavy Trap 4.0s boss decay, Spearfield boss_share
# ---------------------------------------------------------------------------


def test_hazard_rearm_fallback_heavy_trap_decay_and_spearfield_boss_share(gd):
    assert hazard_rotation.DEFAULT_REARM_TIME == pytest.approx(0.75)
    # 1. Non-zero fallback caps pack & trap-limit repeats when hazard_rearm_time == 0.0.
    w_zero = GroupWitness(index=1, label="", gem_name="Spearfield", speed=1.0, average_damage=100.0,
                          hazard_rearm_chance=150.0, hazard_rearm_time=0.0)
    assert hazard_rotation._rearm_time(w_zero) == pytest.approx(0.75)
    assert hazard_rotation._events(w_zero, 1.0, pack=True) == pytest.approx(2.0), "floor(1.0 / 0.75) = 1 repeat max on 1s pack"

    # 2. Heavy Trap 4.0s rearm delay decays moving-boss rearm hit rate (WAIT / 4.0 = 0.25).
    assert hazard_rotation._rearm_boss_decay(0.75) == pytest.approx(1.0)
    assert hazard_rotation._rearm_boss_decay(4.0) == pytest.approx(0.25)
    st_heavy = _stats(effective_dps=200.0, total_dps=200.0, speed=1.0)
    w_heavy = GroupWitness(index=1, label="", gem_name="Shrapnel Trap", speed=1.0, average_damage=100.0,
                           hazard_rearm_chance=100.0, hazard_rearm_time=4.0)
    decayed = hazard_rotation.pack_hazard_stats(st_heavy, w_heavy, pack=False, share=1.0)
    assert decayed.effective_dps == pytest.approx(125.0), "100 initial + 25% of 100 4s-delayed rearm"

    # 3. Non-trap Spearfield no longer gets boss_share == 1.0.
    w_spear = GroupWitness(index=1, label="", gem_name="Spearfield", speed=1.0)
    assert hazard_rotation.boss_share(gd, w_spear) == pytest.approx(official_credit.cautious_rate(hazard_rotation.IN_TURN))
    assert hazard_rotation.boss_share(gd, w_spear) < 1.0


# ---------------------------------------------------------------------------
# 11. own_parts_at_once 1.0.1 ratios & tightened bounds
# ---------------------------------------------------------------------------


def test_own_parts_at_once_101_ratios_and_tightened_bounds(gd):
    assert rotation_optimizer.PARTS_AT_ONCE["Blade Plunge"] == ("blade_plunge", 1, pytest.approx(0.277))
    assert rotation_optimizer.PARTS_AT_ONCE["Rolling Slam"] == ("rolling_slam", 3, pytest.approx(0.214))
    assert rotation_optimizer.PARTS_AT_ONCE["Tempest Flurry"] == ("tempest_flurry", 1, pytest.approx(0.25))
    st = _stats()
    for name, (_, ss, _) in rotation_optimizer.PARTS_AT_ONCE.items():
        gem = gd.find_gem(name)
        gw = [GroupWitness(index=1, label="Main", gem_name=name, speed=2.0, stat_set=ss)]
        assert rotation_optimizer.parts_at_once(gem, st, gw) == 1.0, f"{name} must pay 1.0 officially"
