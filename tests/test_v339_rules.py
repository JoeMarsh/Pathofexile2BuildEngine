"""Regression controls for Rules v3.39 (Option 3, Audit Wave A, Wave D, and Wave E fixes).

Covers positive and negative controls for all 19 v3.39 fixes across Commit 1 (1-11) and Commit 2 (12-19):
1.  Totem Mana/Life/ES billing with `placement_share` (`scoring.py`, `optimizer.py`, `totem_placement.COSTS`).
2.  Unpaid secondary totem buff leak closure (`totem_placement.has_paid_totem`, `verifier.py`, `optimizer.py`, `pob_optimizer.py`).
3.  Trinity `one_element_full` legality guards (`gem_level >= 9`, proxy/fakeHit/Spirit exclusions, `optimizer.py` `allowed()`).
4.  Official `incendiaryShotConsumedHeat` leak closure (`synergy.py`, `combat_mechanics.py`, `pob_optimizer.py`).
5.  Official `Demon Magus` gate (`FullDPS` + auto-enabled minion curses/buffs) & `MinionManaPaidPerSecond` single debit.
6.  Broadened `presenceExposes` (all offensive `EnemyInPresence` uniques/mods) + `Cospri's Will` `witherPeriod`.
7.  Exposure: drop dead `Flame Wall + Fire Exposure` injection, preserve native Exposure (`has_native_exposure`), bill unlabeled XML upkeep.
8.  Trinity pre-resistance `elementRolls` (`StoredHitMin`/`StoredHitMax` invariant to boss resists).
9.  Perfect Timing `untimed_ignite_ratio` preventing 4x-5.7x pack/untimed `IgniteDPS` overpayment.
10. Mirage Deadeye map-boss witness forwarding, `MirageDeadeyeSpawnPlayer` duration/cooldown, and primary-lacking Crossbow block.
11. Sunder `shockwave_average_damage` & single-hit wave + Lightning Rod `GroupWitness.chain_count` (`StatSet 2` Beam).
12. Lich `Eternal Life` + `Event Horizon` Life Loss vs Life Cost separation + `es_sacrifice_per_sec` in HC `es_burn_total`.
13. `Sacred Flow` charm slot reconciliation in `probeCandidateOutput` & 6-slot cap alignment (`gear.py`, `audit.py`).
14. `leech_outlives_its_target` overkill asymmetry closure across Python/C/Rust + `Immortal Ambition` ES leech duration fallback.
15. `Shield Wall` `conditionShieldWallSlammed` `official_credit` & non-totem guards across all 5 helper paths.
16. `Earthshatter` StatSet 2 Explosion pricer, `k`-slam/8s duration cap, `pillars_on_enemy` clamp & `Overwhelming Presence` `boss_contact`.
17. `Critical Weakness` source separation (Assassin Coin, `Malice`/Presence, `Effigy of Cruelty`, cross-skill scan, experimental Mark check).
18. `Ghost Dance` cap-timer pause, gem-level + CDR + Map Less-CDR interval, `activeBuffs` validation, portal death reset & Python/C parity.
19. `Armour Between Consumptions` main-skill consumer (`Leap Slam`, `Armour Implosion`) & `synergy.py` guards.
"""

from __future__ import annotations

from types import SimpleNamespace

from contextlib import closing
from dataclasses import replace

import pytest

from poe2_engine import (
    boss_states,
    combat_mechanics,
    mechanic_primitives as mp,
    official_credit,
    optimizer,
    pob_optimizer,
    research_search,
    rotation_optimizer,
    scoring,
    sim,
    totem_placement,
    verifier,
)
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness, PoBWorker
from poe2_engine.synergy import ProducerConsumerGraph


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


def test_v339_sim_version_and_zero_unverified_promotions():
    assert sim.SIM_VERSION == "v3.39"
    assert sim.ENCOUNTER_RULES_VERSION == "v3.39"
    reg = mp.load_verified_interactions()
    assert len(reg.verified()) == 30
    assert len(reg.by_status("disproved")) == 2
    v339_unverified = (
        "exposure_support_ailment",
        "sunder_cascade_contact",
        "withering_presence_boss_contact",
        "mirage_deadeye_uptime_credit",
        "mirage_archer_uptime_credit",
        "fire_spell_on_hit_trigger_credit",
        "lightning_rod_chain_burst",
        "incendiary_shot_heat_supply",
        "demon_magus_casts_socketed_spells",
        "event_horizon_use_cost",
        "sacred_flow_empty_charm_spirit",
        "leech_outlives_its_target",
        "earthshatter_warcry_shatter",
        "overwhelming_presence_threshold",
        "critical_weakness_from_mark",
        "ghost_dance_shroud_recovery",
        "armour_between_consumptions",
    )
    for rid in v339_unverified:
        rule = reg.get(rid)
        assert rule is not None and rule.status == "unverified_hypothesis" and rule.tier == 2, rid
    # Verified rules with unresolved parts must keep those parts strictly unresolved & unpaid officially.
    for rid, part in (
        ("conditional_totem_placement_budget", "spell_totem"),
        ("trinity_affinity_balance", "above_one_element"),
        ("perfect_timing_release", "perfect_strike"),
        ("shield_wall_slam_shatter", "totem_slam"),
    ):
        rule = reg.get(rid)
        assert rule is not None and rule.status == "verified"
        assert next(p for p in rule.parts if p.id == part).state == "unresolved"
        assert not official_credit.allowed(rid, part)


# ---------------------------------------------------------------------------
# 1. Totem Mana/Life/ES billing (`scoring.py`, `totem_placement.COSTS`)
# ---------------------------------------------------------------------------


def test_totem_mana_life_es_billing_and_costs_with_placement_share(gd):
    awt = gd.find_gem("Ancestral Warrior Totem")
    tier = BUDGET_TIERS["endgame"]

    # Active PoE2 1.0 totem with placement_share > 0 (e.g. paid AWT at speed=2.0, mana_cost=100 -> 200/s drain,
    # mana_regen=50 -> 25% mana ratio -> Severe Mana Deficit!). Previously capped at 0.45/s (45/s drain -> 100%!).
    st_active = _stats(
        speed=2.0, mana_cost=100.0, mana_regen=50.0, placement_share=0.20,
        active_totem_limit=4.0,
    )
    ev_active = EvaluationResult(
        ok=True, character_level=95, class_name="Warrior", ascendancy_name="Titan",
        main_skill_name="Ancestral Warrior Totem", used_passives=100, used_ascendancy=8,
        stats=st_active,
    )
    sc_active = scoring.score_evaluation(ev_active, tier, awt, estimated_divines=20.0)
    assert any("Severe Mana Deficit" in v for v in sc_active.violations), sc_active.violations

    # Compare against placement_share=0.0 refresh cadence: active placement_share must score strictly lower.
    ev_idle = replace(ev_active, stats=replace(st_active, placement_share=0.0))
    sc_idle = scoring.score_evaluation(ev_idle, tier, awt, estimated_divines=20.0)
    assert sc_active.overall < sc_idle.overall

    # totem_placement.COSTS scales *_per_second_cost and mana_percent_cost as well as flat costs.
    st_costs = BuildStats.from_dict({
        "effectiveDPS": 20_000.0,
        "totalDPS": 20_000.0,
        "speed": 1.0,
        "mana": 1000.0,
        "manaCost": 50.0,
        "manaPerSecondCost": 20.0,
        "manaPercentCost": 5.0,
        "lifePerSecondCost": 15.0,
        "esPerSecondCost": 10.0,
        "activeTotemLimit": 4.0,
        "spiritUnreserved": 0.0,
        "totemReservation": {"name": "Ancestral Warrior Totem", "count": 2, "reserved": 150.0, "duration": 8.0, "placement": 0.6},
    })
    paid_awt = totem_placement.price(st_costs, st_costs.totem_reservation)
    assert paid_awt.mana_cost == pytest.approx(100.0)
    assert paid_awt.mana_per_second_cost == pytest.approx(40.0)
    assert paid_awt.mana_percent_cost == pytest.approx(10.0)
    assert paid_awt.life_per_second_cost == pytest.approx(30.0)
    assert paid_awt.es_per_second_cost == pytest.approx(20.0)
    assert paid_awt.effective_mana_drain_per_sec(1.0) == pytest.approx(200.0)  # 100 flat + 10% of 1000 = 200


# ---------------------------------------------------------------------------
# 2. Unpaid secondary totem buff leak closure
# ---------------------------------------------------------------------------


def test_unpaid_secondary_totem_never_leaks_have_totem_buffs(gd, monkeypatch):
    arc = gd.find_gem("Arc")
    awt = gd.find_gem("Ancestral Warrior Totem")
    shock_totem = gd.find_gem("Shockwave Totem")

    st_no_ab = _stats(active_totem_limit=2.0, spirit_unreserved=100.0, allocated_keystones=[])
    st_ab_paid = _stats(
        active_totem_limit=2.0, spirit_unreserved=50.0, allocated_keystones=["Ancestral Bond"],
        totem_reservation={"name": "Ancestral Warrior Totem", "count": 2, "reserved": 150.0, "duration": 8.0, "placement": 0.6},
    )

    # Negative controls: unpaid secondary Spell Totem or unpaid secondary AWT (no Ancestral Bond) must NOT set HaveTotem!
    for sec_name in ("Spell Totem", "Ancestral Warrior Totem"):
        sec_util = [{"label": "Utility", "enabled": True, "gems": [{"name": sec_name, "enabled": True}]}]
        sec_w = [GroupWitness(2, "Utility", sec_name, gems=[sec_name], totem_spirit_reserved=0.0)]
        w_cfg, _ = verifier.witness_earned_config({}, arc, [], sec_util, st_no_ab, group_witnesses=sec_w, game_data=gd)
        i_cfg = optimizer.infer_earned_config({}, arc, [], sec_util, st_no_ab, group_witnesses=sec_w)
        assert not w_cfg.get("conditionHaveTotem"), f"verifier leaked HaveTotem for unpaid {sec_name}"
        assert not w_cfg.get("conditionSummonedTotemRecently"), f"verifier leaked SummonedTotemRecently for unpaid {sec_name}"
        assert not i_cfg.get("conditionHaveTotem"), f"optimizer leaked HaveTotem for unpaid {sec_name}"

    # Unpaid main-skill AWT (no Ancestral Bond / zero reservation) must NOT set HaveTotem either!
    w_awt_unpaid, _ = verifier.witness_earned_config({}, awt, [], [], st_no_ab, group_witnesses=[], game_data=gd)
    assert not w_awt_unpaid.get("conditionHaveTotem")

    # Positive controls:
    # (a) Paid main-skill AWT (Ancestral Bond + Spirit reservation) -> sets HaveTotem & SummonedTotemRecently.
    w_awt_paid, _ = verifier.witness_earned_config({}, awt, [], [], st_ab_paid, group_witnesses=[], game_data=gd)
    assert w_awt_paid.get("conditionHaveTotem") is True
    assert w_awt_paid.get("conditionSummonedTotemRecently") is True

    # (b) Paid secondary AWT (Ancestral Bond + positive totem_spirit_reserved witness) -> sets HaveTotem.
    sec_awt_paid = [{"label": "Totem", "enabled": True, "gems": [{"name": "Ancestral Warrior Totem", "enabled": True}]}]
    sec_awt_w = [GroupWitness(2, "Totem", "Ancestral Warrior Totem", gems=["Ancestral Warrior Totem"], totem_spirit_reserved=75.0)]
    w_sec_paid, _ = verifier.witness_earned_config({}, arc, [], sec_awt_paid, st_ab_paid, group_witnesses=sec_awt_w, game_data=gd)
    assert w_sec_paid.get("conditionHaveTotem") is True

    # (c) Ordinary non-conditional totem (Shockwave Totem main or secondary) -> still sets HaveTotem!
    w_ord, _ = verifier.witness_earned_config({}, shock_totem, [], [], st_no_ab, group_witnesses=[], game_data=gd)
    assert w_ord.get("conditionHaveTotem") is True

    # (d) Spell Totem stays blocked in Official mode EVEN WITH Ancestral Bond, and works only when part is allowed.
    st_st_ab = replace(st_ab_paid, totem_reservation={"name": "Spell Totem", "count": 2, "reserved": 150.0, "duration": 8.0, "placement": 0.6})
    sec_st = [{"label": "Totem", "enabled": True, "gems": [{"name": "Spell Totem", "enabled": True}]}]
    sec_st_w = [GroupWitness(2, "Totem", "Spell Totem", gems=["Spell Totem"], totem_spirit_reserved=75.0)]
    w_st_off, _ = verifier.witness_earned_config({}, arc, [], sec_st, st_st_ab, group_witnesses=sec_st_w, game_data=gd)
    assert not w_st_off.get("conditionHaveTotem")


# ---------------------------------------------------------------------------
# 3 & 8. Trinity legality guards + pre-resistance StoredHitMin/Max elementRolls
# ---------------------------------------------------------------------------


def test_trinity_legality_guards_and_pre_resist_element_rolls(gd, monkeypatch):
    arc = gd.find_gem("Arc")
    flame_wall = gd.find_gem("Flame Wall")
    shock_totem = gd.find_gem("Shockwave Totem")
    trinity = gd.find_gem("Trinity")

    rolls_bal = {"Fire": (80.0, 120.0), "Cold": (80.0, 120.0), "Lightning": (80.0, 120.0)}
    st_ok = _stats(element_rolls=rolls_bal, trinity_level=20, trinity_gain=13, spirit_unreserved=20.0)

    # Positive control: active L20 Trinity on player-hit Arc -> official 90 Affinity.
    assert combat_mechanics.paid_affinity(st_ok, 2.0, main_gem=arc) == 90
    # L9 boundary passes (gain=9); L8 and L5 fail the verified gem_level >= 9 floor!
    assert combat_mechanics.paid_affinity(replace(st_ok, trinity_level=9, trinity_gain=9), 2.0, main_gem=arc) == 90
    assert combat_mechanics.paid_affinity(replace(st_ok, trinity_level=8, trinity_gain=8), 2.0, main_gem=arc) == 0
    assert combat_mechanics.paid_affinity(replace(st_ok, trinity_level=5, trinity_gain=7), 2.0, main_gem=arc) == 0
    assert combat_mechanics.paid_affinity(replace(st_ok, trinity_level=0, trinity_gain=0), 2.0, main_gem=arc) == 0

    # Negative controls: Spirit deficit, proxy main skill (Totem/Trap/Minion), and fakeHit (Flame Wall) -> 0!
    assert combat_mechanics.paid_affinity(replace(st_ok, spirit_unreserved=-10.0), 2.0, main_gem=arc) == 0
    assert combat_mechanics.paid_affinity(replace(st_ok, skill_flags={"totem": True}), 2.0, main_gem=arc) == 0
    assert combat_mechanics.paid_affinity(replace(st_ok, skill_flags={"trap": True}), 2.0, main_gem=arc) == 0
    assert combat_mechanics.paid_affinity(replace(st_ok, skill_flags={"minion": True}), 2.0, main_gem=arc) == 0
    assert combat_mechanics.paid_affinity(replace(st_ok, skill_flags={"fakeHit": True}), 2.0, main_gem=arc) == 0
    assert combat_mechanics.paid_affinity(st_ok, 2.0, main_gem=shock_totem) == 0
    assert combat_mechanics.paid_affinity(st_ok, 2.0, main_gem=flame_wall) == 0

    # optimizer.py `eval_stats is None` fallback respects proxy/fakeHit exclusion AND official_credit.allowed()!
    assert optimizer.infer_earned_config({}, flame_wall, [trinity], [], None).get("configResonanceCount", 0) == 0
    assert optimizer.infer_earned_config({}, shock_totem, [trinity], [], None).get("configResonanceCount", 0) == 0
    assert optimizer.infer_earned_config({}, arc, [trinity], [], None).get("configResonanceCount") == 90
    real_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda r, *a, **k: False if r == "trinity_affinity_balance" else real_allowed(r, *a, **k),
    )
    assert optimizer.infer_earned_config({}, arc, [trinity], [], None).get("configResonanceCount", 0) == 0
    monkeypatch.setattr(official_credit, "allowed", real_allowed)

    # Live PoBWorker bridge check:
    # (a) elementRolls reads pre-resistance StoredHitMin/Max (100% invariant across 75 Fire / -50 Cold boss resists!)
    # (b) Trinity L5 exports trinity_level=5, trinity_gain=7 (blocked); L20 exports 20, 13 (paid=90)
    # (c) Flame Wall exports skill_flags["fakeHit"] == True -> paid_affinity == 0!
    wand = {"slot": "Weapon 1", "raw": "Rarity: Rare\nTest Wand\nAttuned Wand\n"}
    with closing(PoBWorker()) as w:
        base_cfg = "+200 to Spirit\n+200 to Intelligence\n+200 to Dexterity\n50% increased Cast Speed\nAdds 100 to 100 Fire Damage to Spells\nAdds 100 to 100 Cold Damage to Spells"
        ev_norm = w.evaluate_spec(dict(
            classId=6, ascendancyId=1, level=95, nodes=[], items=[wand],
            skills=[
                {"gems": [{"name": "Arc", "level": 20}], "includeInFullDPS": True},
                {"gems": [{"name": "Trinity", "level": 20}], "enabled": True},
            ],
            config={"enemyIsBoss": "Pinnacle", "customMods": base_cfg},
            mainSocketGroup=1, activeWeaponSet=1,
        ))
        ev_skew = w.evaluate_spec(dict(
            classId=6, ascendancyId=1, level=95, nodes=[], items=[wand],
            skills=[
                {"gems": [{"name": "Arc", "level": 20}], "includeInFullDPS": True},
                {"gems": [{"name": "Trinity", "level": 20}], "enabled": True},
            ],
            config={"enemyIsBoss": "Pinnacle", "enemyFireResist": 75, "enemyColdResist": -50, "customMods": base_cfg},
            mainSocketGroup=1, activeWeaponSet=1,
        ))
        assert ev_norm.ok and ev_skew.ok
        assert ev_norm.stats.element_rolls == ev_skew.stats.element_rolls, "elementRolls must be pre-resistance StoredHitMin/Max"
        assert ev_norm.stats.trinity_level == 20 and ev_norm.stats.trinity_gain == 13
        assert combat_mechanics.paid_affinity(ev_norm.stats, main_gem=arc) == 90

        ev_l5 = w.evaluate_spec(dict(
            classId=6, ascendancyId=1, level=95, nodes=[], items=[wand],
            skills=[
                {"gems": [{"name": "Arc", "level": 20}], "includeInFullDPS": True},
                {"gems": [{"name": "Trinity", "level": 5}], "enabled": True},
            ],
            config={"enemyIsBoss": "Pinnacle", "customMods": base_cfg},
            mainSocketGroup=1, activeWeaponSet=1,
        ))
        assert ev_l5.ok and ev_l5.stats.trinity_level == 5 and ev_l5.stats.trinity_gain == 7
        assert combat_mechanics.paid_affinity(ev_l5.stats, main_gem=arc) == 0

        ev_fw = w.evaluate_spec(dict(
            classId=6, ascendancyId=1, level=95, nodes=[], items=[wand],
            skills=[
                {"gems": [{"name": "Flame Wall", "level": 20}], "includeInFullDPS": True},
                {"gems": [{"name": "Trinity", "level": 20}], "enabled": True},
            ],
            config={"enemyIsBoss": "Pinnacle", "customMods": base_cfg},
            mainSocketGroup=1, activeWeaponSet=1,
        ))
        assert ev_fw.ok and ev_fw.stats.skill_flags.get("fakeHit") is True
        assert combat_mechanics.paid_affinity(ev_fw.stats, main_gem=flame_wall) == 0


# ---------------------------------------------------------------------------
# 4. Official `incendiaryShotConsumedHeat` leak closure
# ---------------------------------------------------------------------------


def test_incendiary_shot_heat_official_leak_closed_across_synergy_and_pob_optimizer(gd):
    inc = gd.find_gem("Incendiary Shot")
    sg = ProducerConsumerGraph(gd)
    cp = sg.resolve_combo_partner(inc)
    assert cp is not None and cp.partner_skill == "Rapid Shot"
    # Official mode: synergy.py must NOT inject unverified incendiaryShotConsumedHeat!
    assert not cp.earned_config.get("incendiaryShotConsumedHeat")

    # Even if a caller passes incendiaryShotConsumedHeat=True, restrict_unproven_config strips it officially.
    cfg = {"conditionEnemyIgnited": True, "incendiaryShotConsumedHeat": True}
    combat_mechanics.restrict_unproven_config(cfg, inc)
    assert "incendiaryShotConsumedHeat" not in cfg

    # _price_own_rotation strips imported XML incendiaryShotConsumedHeat=true in Official mode!
    xbow = {
        "slot": "Weapon 1",
        "raw": "Rarity: Rare\nTest Xbow\nGemini Crossbow\n+200 to Strength\n+200 to Dexterity\nAdds 100 to 200 Physical Damage\n",
    }
    with closing(PoBWorker()) as w:
        ev_plain = w.evaluate_spec(dict(
            classId=2, ascendancyId=1, level=95, nodes=[], items=[xbow],
            skills=[
                {"gems": [{"name": "Incendiary Shot", "level": 20}], "includeInFullDPS": True},
                {"label": "Combo (Rapid Shot)", "gems": [{"name": "Rapid Shot", "level": 20}], "includeInFullDPS": False},
            ],
            config={"enemyIsBoss": "Pinnacle", "incendiaryShotConsumedHeat": False},
            mainSocketGroup=1, activeWeaponSet=1, includeExports=True,
        ))
        ev_leaked = w.evaluate_spec(dict(
            classId=2, ascendancyId=1, level=95, nodes=[], items=[xbow],
            skills=[
                {"gems": [{"name": "Incendiary Shot", "level": 20}], "includeInFullDPS": True},
                {"label": "Combo (Rapid Shot)", "gems": [{"name": "Rapid Shot", "level": 20}], "includeInFullDPS": False},
            ],
            config={"enemyIsBoss": "Pinnacle", "incendiaryShotConsumedHeat": True},
            mainSocketGroup=1, activeWeaponSet=1, includeExports=True,
        ))
        assert ev_plain.ok and ev_leaked.ok and ev_leaked.pob_xml
        # Verify the leaked XML actually had higher raw Ignite DPS before stripping
        assert ev_leaked.stats.ignite_dps > ev_plain.stats.ignite_dps * 1.5
        clean_xml, clean_ev, _, _, _ = pob_optimizer._price_own_rotation(w, gd, inc, [], ev_leaked.pob_xml, 1)
        assert clean_ev.stats.ignite_dps == pytest.approx(ev_plain.stats.ignite_dps, rel=1e-3)
        assert 'name="incendiaryShotConsumedHeat" boolean="false"' in clean_xml


# ---------------------------------------------------------------------------
# 5. Official Demon Magus gate + MinionManaPaidPerSecond single debit
# ---------------------------------------------------------------------------


def test_demon_magus_official_gate_and_minion_mana_paid_per_second(gd, monkeypatch):
    arc = gd.find_gem("Arc")
    dm_spec = dict(
        classId=6, ascendancyId=1, level=95, nodes=[13174], items=[],
        skills=[
            {"gems": [{"name": "Arc", "level": 20}], "includeInFullDPS": True},
            {"label": "Demon Magus", "gems": [
                {"name": "Demon Magus", "level": 20},
                {"name": "Fireball", "level": 20},
                {"name": "Flammability", "level": 20},
            ], "enabled": True, "includeInFullDPS": True},
        ],
        config={"customMods": "+200 to Spirit\n+200 to Intelligence"},
        mainSocketGroup=1, activeWeaponSet=1,
    )
    arc_only_spec = dict(dm_spec, skills=[dm_spec["skills"][0]])

    with closing(PoBWorker()) as w:
        ev_arc = w.evaluate_spec(arc_only_spec)
        ev_off = w.evaluate_spec(dm_spec)
        assert ev_arc.ok and ev_off.ok
        # Official mode: Demon Magus adds 0.0 FullDPS, leaks 0 Flammability/Fireball into activeBuffs, and 0 minion mana!
        assert ev_off.stats.full_dps == pytest.approx(ev_arc.stats.full_dps, rel=1e-4)
        assert ev_off.stats.effective_dps == pytest.approx(ev_arc.stats.effective_dps, rel=1e-4)
        assert ev_off.stats.minion_mana_paid_per_second == 0.0
        assert "Flammability" not in ev_off.stats.active_buffs
        assert "Fireball" not in ev_off.stats.active_buffs

        # verifier & optimizer must NOT grant conditionEnemyCursed from a Flammability trapped inside Demon Magus!
        dm_util = [{"label": "Demon Magus", "enabled": True, "gems": [
            {"name": "Demon Magus", "enabled": True}, {"name": "Flammability", "enabled": True},
        ]}]
        w_cfg, _ = verifier.witness_earned_config({}, arc, [], dm_util, ev_off.stats, group_witnesses=[], game_data=gd)
        i_cfg = optimizer.infer_earned_config({}, arc, [], dm_util, ev_off.stats)
        assert not w_cfg.get("conditionEnemyCursed")
        assert not i_cfg.get("conditionEnemyCursed")

        # Experimental mode: Demon Magus calculates FullDPS AND exports live MinionManaPaidPerSecond > 0!
        real_allowed = official_credit.allowed
        monkeypatch.setattr(
            official_credit, "allowed",
            lambda r, *a, **k: r == "demon_magus_casts_socketed_spells" or real_allowed(r, *a, **k),
        )
        ev_exp = w.evaluate_spec(dm_spec)
        assert ev_exp.ok
        assert ev_exp.stats.full_dps > ev_arc.stats.full_dps + 50.0
        assert ev_exp.stats.minion_mana_paid_per_second > 10.0

        # Leaving experimental mode immediately re-closes Lua bridge gate!
        monkeypatch.setattr(official_credit, "allowed", real_allowed)
        ev_reclosed = w.evaluate_spec(dm_spec)
        assert ev_reclosed.ok and ev_reclosed.stats.full_dps == pytest.approx(ev_arc.stats.full_dps, rel=1e-4)
        assert ev_reclosed.stats.minion_mana_paid_per_second == 0.0

    # Single-debit check (zero double-counting across effective_mana_drain_per_sec, mana_sustainability_factor, sim):
    st_dm = _stats(speed=2.0, mana_cost=20.0, minion_mana_paid_per_second=60.0, mana_regen=50.0)
    assert st_dm.effective_mana_drain_per_sec(2.0) == pytest.approx(20.0 * 2.0 + 60.0)
    _, spend_std = rotation_optimizer.mana_sustainability_factor(20.0, 2.0, st_dm)
    _, spend_alt = rotation_optimizer.mana_sustainability_factor(10.0, 2.0, st_dm)
    assert spend_std == pytest.approx(100.0)
    assert spend_alt == pytest.approx(80.0)
    bp = sim._PreparedBossSetup(st_dm, arc, 1.0, "softcore", False, "competent", None, None, None)
    assert bp.raw_skill_cost == pytest.approx(100.0 * bp.dt)
    assert bp.upkeep == 0.0, "minion_mana_paid_per_second must not also be billed in upkeep (no double-counting)"


# ---------------------------------------------------------------------------
# 6. Broadened `presenceExposes` + `Cospri's Will` `witherPeriod`
# ---------------------------------------------------------------------------


def test_presence_offense_broadened_and_cospris_will_wither_period(gd):
    la = gd.find_gem("Lightning Arrow")
    presence_uniques = [
        ("Amulet", "Rarity: Unique\nXoph's Blood\nAmber Amulet\nEnemies in your Presence have -25% to Fire Resistance\n"),
        ("Body Armour", "Rarity: Unique\nDoryani's Prototype\nIronclad Vestments\nEnemies in your Presence have Lightning Resistance equal to yours\n"),
        ("Helmet", "Rarity: Unique\nThe Deepest Tower\nSpiritbone Crown\nEnemies in your Presence count as being on Low Life\n"),
        ("Ring 1", "Rarity: Unique\nOriginal Sin\nAmethyst Ring\nChaos Resistance of Enemies in your Presence is 0\n"),
        ("Body Armour", "Rarity: Unique\nThe Coming Calamity\nHeroic Armour\nEnemies in your Presence have no Elemental Resistances\n"),
        ("Body Armour", "Rarity: Unique\nPerfidy\nKnight Armour\nEnemies in your Presence are Intimidated\n"),
        ("Helmet", "Rarity: Unique\nBlood Price\nFierce Greathelm\nEnemies in your Presence have at least 10% of Life Reserved\n"),
    ]
    with closing(PoBWorker()) as w:
        for slot, raw in presence_uniques:
            ev = w.evaluate_spec(dict(
                classId=2, ascendancyId=1, level=95, nodes=[], items=[{"slot": slot, "raw": raw}],
                skills=[{"gems": [{"name": "Lightning Arrow", "level": 20}], "includeInFullDPS": True}],
                config={"customMods": "+200 to Strength\n+200 to Dexterity\n+200 to Intelligence"},
                mainSocketGroup=1, activeWeaponSet=1,
            ))
            assert ev.ok and ev.stats.presence_exposes is True, f"missed presence offense for {raw.splitlines()[1]}"
            cfg = {"enemyDistance": 35}
            boss_states.distance_for_presence(cfg, la, ev.stats)
            assert cfg["enemyDistance"] > max(40, ev.stats.presence_radius), f"ranged distance not pushed past presence for {raw.splitlines()[1]}"

        # Direct hit_damage_+%_against_enemies_in_presence custom mod
        ev_hit = w.evaluate_spec(dict(
            classId=2, ascendancyId=1, level=95, nodes=[], items=[],
            skills=[{"gems": [{"name": "Lightning Arrow", "level": 20}], "includeInFullDPS": True}],
            config={"customMods": "+200 to Dexterity\n30% increased Damage with Hits against targets in your Presence"},
            mainSocketGroup=1, activeWeaponSet=1,
        ))
        assert ev_hit.ok and ev_hit.stats.presence_exposes is True

        # Negative control: plain build without presence offense -> presence_exposes is False
        ev_plain = w.evaluate_spec(dict(
            classId=2, ascendancyId=1, level=95, nodes=[], items=[],
            skills=[{"gems": [{"name": "Lightning Arrow", "level": 20}], "includeInFullDPS": True}],
            config={"customMods": "+200 to Dexterity"},
            mainSocketGroup=1, activeWeaponSet=1,
        ))
        assert ev_plain.ok and ev_plain.stats.presence_exposes is False

        # Cospri's Will (UniqueWitheringPresencePlayer): witherPeriod must be ~1.42s at L20 (never 0!)
        cospri = {"slot": "Body Armour", "raw": "Rarity: Unique\nCospri's Will\nAssassin Garb\nImplicits: 1\nGrants Skill: Level 20 Withering Presence\n"}
        ev_cw = w.evaluate_spec(dict(
            classId=2, ascendancyId=1, level=95, nodes=[], items=[cospri],
            skills=[{"gems": [{"name": "Lightning Arrow", "level": 20}], "includeInFullDPS": True}],
            config={"customMods": "+200 to Dexterity\n+200 to Intelligence"},
            mainSocketGroup=1, activeWeaponSet=1, includeGroupWitness=True,
        ))
        assert ev_cw.ok
        wp_gw = next((g for g in ev_cw.group_witnesses if g.granted_effect_id == "UniqueWitheringPresencePlayer"), None)
        assert wp_gw is not None
        assert wp_gw.wither_period == pytest.approx(1.42, abs=0.05)


# ---------------------------------------------------------------------------
# 7. Exposure: no dead Flame Wall injection, native preservation, unlabeled upkeep
# ---------------------------------------------------------------------------


def test_exposure_no_dead_flame_wall_injection_no_native_suppression_and_unlabeled_upkeep(gd, monkeypatch):
    fireball = gd.find_gem("Fireball")

    # (a) optimizer.py no longer auto-injects dead ("Flame Wall", "Fire Exposure") for Fire spells.
    groups = optimizer._pick_utility_skill_groups(gd, fireball, offense_profile="elemental_hit")
    for grp in groups:
        gnames = {str(g.get("name", "")).strip().lower() for g in (grp.get("gems") or ())}
        assert not ({"flame wall", "fire exposure"}.issubset(gnames)), f"dead Flame Wall + Fire Exposure auto-injected: {grp}"

    # (b) Unpaid Exposure support in `every` must NOT suppress a separate legitimate native Exposure source!
    fw_exp = GroupWitness(2, "Exposure (Flame Wall)", "Flame Wall", gems=["Flame Wall", "Fire Exposure"],
                          speed=2.0, average_damage=0.0, ignite_chance=100.0, mana_cost=300.0, duration=6.0)
    assert not boss_states.exposure_lasts([fw_exp], [fw_exp], has_native_exposure=False)
    assert boss_states.exposure_lasts([fw_exp], [fw_exp], has_native_exposure=True)

    st_native = _stats(can_apply_fire_exposure=True, has_native_exposure=True)
    cfg_nat: dict = {}
    boss_states.boss_states(cfg_nat, fireball, st_native, [fw_exp], 2.0, [fw_exp])
    assert cfg_nat.get("conditionEnemyFireExposure") is True

    st_sup_only = _stats(can_apply_fire_exposure=True, has_native_exposure=False)
    cfg_sup: dict = {}
    boss_states.boss_states(cfg_sup, fireball, st_sup_only, [fw_exp], 2.0, [fw_exp])
    assert not cfg_sup.get("conditionEnemyFireExposure")

    # (c) Unlabeled XML Exposure utility group pays 0 officially and real Mana/s when exposure_support_ailment is enabled.
    unlabeled_oos = GroupWitness(
        3, "", "Orb of Storms", gems=["Orb of Storms", "Lightning Exposure"],
        speed=2.0, average_damage=500.0, shock_chance=60.0, mana_cost=240.0, duration=12.0,
    )
    assert rotation_optimizer.utility_upkeep([unlabeled_oos]) == 0.0
    monkeypatch.setattr(official_credit, "allowed", lambda *a, **k: True)
    assert rotation_optimizer.utility_upkeep([unlabeled_oos]) == pytest.approx(240.0 / 12.0)


# ---------------------------------------------------------------------------
# 9. Perfect Timing `untimed_ignite_ratio` prevents 4x-5.7x Ignite overpayment
# ---------------------------------------------------------------------------


def test_perfect_timing_untimed_ignite_ratio_prevents_pack_ignite_overpayment(gd):
    ps = gd.find_gem("Perfect Strike")
    # Synthetic: 80% Ignite DPS, Hit untimed_ratio=0.185 (1/5.42), Ignite untimed_ignite_ratio=0.032 (1/31.1).
    # Pack share=0 -> must yield 0.20*0.185 + 0.80*0.032 = 0.0626, NOT 0.185!
    st_ign = _stats(
        effective_dps=100_000.0, ignite_dps=80_000.0,
        untimed_ratio=0.185, untimed_ignite_ratio=0.032,
    )
    fac_pack = rotation_optimizer.timed_release_factor(ps, st_ign, "pack")
    assert fac_pack == pytest.approx(0.20 * 0.185 + 0.80 * 0.032, abs=1e-4)
    assert fac_pack < st_ign.untimed_ratio * 0.4

    # Live PoBWorker witness: Perfect Strike SS=2 + WoO II reports untimed_ignite_ratio << untimed_ratio.
    mace = {"slot": "Weapon 1", "raw": "Rarity: Rare\nTest Mace\nCultist Greathammer\nAdds 100 to 200 Physical Damage\n"}
    with closing(PoBWorker()) as w:
        ev = w.evaluate_spec(dict(
            classId=3, ascendancyId=1, level=95, nodes=[], items=[mace],
            skills=[{"gems": [
                {"name": "Perfect Strike", "level": 20, "statSet": 2},
                {"name": "Window of Opportunity II", "level": 20},
            ], "includeInFullDPS": True}],
            config={"customMods": "+200 to Strength"},
            mainSocketGroup=1, activeWeaponSet=1, includeGroupWitness=True,
        ))
        assert ev.ok
        assert 0.0 < ev.stats.untimed_ratio < 0.4
        assert ev.stats.untimed_ignite_ratio is not None
        assert 0.0 < ev.stats.untimed_ignite_ratio < ev.stats.untimed_ratio * 0.5


# ---------------------------------------------------------------------------
# 10. Mirage Deadeye map-boss witness, spawn duration/cooldown, crossbow block
# ---------------------------------------------------------------------------


def test_mirage_deadeye_map_boss_witness_spawn_duration_and_crossbow_block(gd):
    bolts = gd.find_gem("Stormblast Bolts")
    st_md = _stats(active_buffs=["Mirage Deadeye"], effective_dps=100_000.0)
    legal_w = [GroupWitness(
        2, "Mirage Deadeye (Explosive Shot)", "Mirage Deadeye",
        gems=["Mirage Deadeye", "Explosive Shot", "Cooldown Recovery II"],
        own_dps=40_000.0, duration=6.0, cooldown=7.16,
    )]
    blocked_w = [GroupWitness(
        2, "Mirage Deadeye (Shockburst Shards)", "Mirage Deadeye",
        gems=["Mirage Deadeye", "Shockburst Shards"],
        own_dps=40_000.0, duration=5.0, cooldown=10.0,
    )]

    # Official mode: strictly 1.0x.
    assert scoring.honest_meta_dps_multiplier(bolts, st_md, group_witnesses=legal_w) == 1.0

    # Experimental mode: legal Explosive Shot works; blocked Shockburst Shards gets 1.0x!
    with research_search.experiment({"mirage_deadeye_uptime_credit"}):
        assert scoring.honest_meta_dps_multiplier(bolts, st_md, group_witnesses=blocked_w) == 1.0
        assert scoring.honest_meta_dps_multiplier(bolts, st_md, group_witnesses=legal_w) > 1.25

        # Interleaved map-boss route must forward group_witnesses to honest_meta_dps_multiplier!
        route = {
            "level": 79,
            "required_through": 1,
            "steps": [{
                "index": 1,
                "kind": "boss",
                "incoming_m": 0.0,
                "enemies": [{"count": 1, "life": 500_000.0, "attack_test_min": 50.0, "attack_test_max": 100.0}],
            }],
        }
        r_with = sim._simulate_interleaved_waystone_route(
            st_md, route, main_gem=bolts, runs=2, seed=7, group_witnesses=legal_w,
        )
        r_without = sim._simulate_interleaved_waystone_route(
            st_md, route, main_gem=bolts, runs=2, seed=7, group_witnesses=None,
        )
        assert r_with.boss_defeat_seconds < r_without.boss_defeat_seconds

    # Live PoBWorker: Mirage Deadeye reads MirageDeadeyeSpawnPlayer duration/cooldown (6s/7.16s)
    # and blocks Shockburst Shards (*AmmoPlayer lacking MirageArcherCanUse -> own_dps == 0.0)!
    xbow = {"slot": "Weapon 1", "raw": "Rarity: Rare\nTest Xbow\nGemini Crossbow\nAdds 100 to 200 Physical Damage\n"}
    with closing(PoBWorker()) as w:
        ev_ok = w.evaluate_spec(dict(
            classId=2, ascendancyId=1, level=95, nodes=[5817], items=[xbow],
            skills=[
                {"gems": [{"name": "Stormblast Bolts", "level": 20}], "includeInFullDPS": True},
                {"label": "Mirage Deadeye", "gems": [
                    {"name": "Mirage Deadeye", "level": 20, "quality": 20},
                    {"name": "Explosive Shot", "level": 20},
                    {"name": "Cooldown Recovery II", "level": 20},
                ], "enabled": True, "includeInFullDPS": False},
            ],
            config={"customMods": "+200 to Strength\n+200 to Dexterity"},
            mainSocketGroup=1, activeWeaponSet=1, includeGroupWitness=True,
        ))
        md_ok = next(g for g in ev_ok.group_witnesses if g.gem_name == "Mirage Deadeye")
        assert md_ok.duration == pytest.approx(6.0, abs=0.1)
        assert md_ok.cooldown == pytest.approx(7.16, abs=0.15)
        assert md_ok.own_dps > 0.0

        ev_bad = w.evaluate_spec(dict(
            classId=2, ascendancyId=1, level=95, nodes=[5817], items=[xbow],
            skills=[
                {"gems": [{"name": "Stormblast Bolts", "level": 20}], "includeInFullDPS": True},
                {"label": "Mirage Deadeye", "gems": [
                    {"name": "Mirage Deadeye", "level": 20, "quality": 0},
                    {"name": "Shockburst Shards", "level": 20},
                ], "enabled": True, "includeInFullDPS": False},
            ],
            config={"customMods": "+200 to Strength\n+200 to Dexterity"},
            mainSocketGroup=1, activeWeaponSet=1, includeGroupWitness=True,
        ))
        md_bad = next(g for g in ev_bad.group_witnesses if g.gem_name == "Mirage Deadeye")
        assert md_bad.duration == pytest.approx(5.0, abs=0.1)
        assert md_bad.cooldown == pytest.approx(10.0, abs=0.15)
        assert md_bad.own_dps == 0.0


# ---------------------------------------------------------------------------
# 11. Sunder Shockwave witness & single-hit wave + Lightning Rod chainCount witness
# ---------------------------------------------------------------------------


def test_sunder_shockwave_witness_and_lightning_rod_chain_count_witness(gd):
    # (a) Sunder _cascade_reach: 0 official shockwave credit; experimental uses single Wave Hit (no DoT inflation)
    #     or witnessed shockwave_average_damage (reflecting Armour & missing melee flag).
    assert sim.SHOCKWAVE_DAMAGE == pytest.approx(0.28)
    st_dot_heavy = _stats(
        effective_dps=400_000.0, total_dot_dps=350_000.0, average_damage=20_000.0, speed=1.0,
        shockwave_average_damage=0.0,
    )
    wave_only = sim._cascade_reach(0.5, st_dot_heavy)
    with research_search.experiment({"sunder_cascade_contact"}):
        reach_hit = sim._cascade_reach(0.5, st_dot_heavy)
        # Adding massive DoT/FullDPS while average_damage stays 20_000 must NOT inflate shockwave reach!
        reach_more_dot = sim._cascade_reach(0.5, replace(st_dot_heavy, effective_dps=4_000_000.0, total_dot_dps=3_950_000.0))
        assert reach_more_dot == pytest.approx(reach_hit)
        # Witnessed shockwave_average_damage overrides the fallback directly.
        reach_small_sw = sim._cascade_reach(0.5, replace(st_dot_heavy, shockwave_average_damage=1_000.0))
        assert wave_only < reach_small_sw < reach_hit

    # Live PoBWorker: Sunder shockwave_average_damage reflects Armour (<0.30 bare) and omits Melee scaling!
    mace = {"slot": "Weapon 1", "raw": "Rarity: Rare\nTest Mace\nCultist Greathammer\nAdds 100 to 200 Physical Damage\n"}
    bow = {"slot": "Weapon 1", "raw": "Rarity: Rare\nTest Bow\nDualstring Bow\nAdds 100 to 200 Physical Damage\n"}
    with closing(PoBWorker()) as w:
        ev_bare = w.evaluate_spec(dict(
            classId=3, ascendancyId=1, level=95, nodes=[], items=[mace],
            skills=[{"gems": [{"name": "Sunder", "level": 20}], "includeInFullDPS": True}],
            config={"customMods": "+200 to Strength"},
            mainSocketGroup=1, activeWeaponSet=1,
        ))
        ev_melee = w.evaluate_spec(dict(
            classId=3, ascendancyId=1, level=95, nodes=[], items=[mace],
            skills=[{"gems": [{"name": "Sunder", "level": 20}], "includeInFullDPS": True}],
            config={"customMods": "+200 to Strength\n500% increased Melee Damage"},
            mainSocketGroup=1, activeWeaponSet=1,
        ))
        assert ev_bare.ok and ev_melee.ok
        assert 0.0 < ev_bare.stats.shockwave_average_damage < ev_bare.stats.average_damage * 0.35
        assert ev_melee.stats.average_damage > ev_bare.stats.average_damage * 4.0
        assert ev_melee.stats.shockwave_average_damage == pytest.approx(ev_bare.stats.shockwave_average_damage, rel=1e-3)

        # (b) Lightning Arrow + Chain II exports StatSet 2 Beam chainCount == 4.0 on GroupWitness
        #     while keeping stats.chain_count == 0.0 (preserving Official map coverage!).
        ev_la = w.evaluate_spec(dict(
            classId=2, ascendancyId=1, level=95, nodes=[], items=[bow],
            skills=[{"gems": [{"name": "Lightning Arrow", "level": 20}, {"name": "Chain II", "level": 20}], "includeInFullDPS": True}],
            config={"customMods": "+200 to Dexterity"},
            mainSocketGroup=1, activeWeaponSet=1, includeGroupWitness=True,
        ))
        assert ev_la.ok and ev_la.group_witnesses
        assert ev_la.stats.chain_count == 0.0
        assert ev_la.group_witnesses[0].chain_count == pytest.approx(4.0)


# ---------------------------------------------------------------------------
# 12. Lich Eternal Life + Event Horizon separation & ES sacrifice HC burn
# ---------------------------------------------------------------------------


def test_event_horizon_eternal_life_not_rejected_and_es_sacrifice_charged(gd):
    ed = gd.find_gem("Essence Drain")
    tier = BUDGET_TIERS["endgame"]

    # Lich Eternal Life + Event Horizon (Life Loss = 3%, true Life Cost = 0%):
    # MUST NOT trigger eternal_life_cannot_pay_life_cost, unfunded_life_cost_drain, or +220 scoring penalty!
    st_eh_lich = _stats(
        life=2000.0, life_unreserved=2000.0, energy_shield=4000.0, es_regen=500.0,
        life_regen=0.0, eternal_life=True, speed=2.0,
        life_cost=0.0, life_percent_cost=0.0,
        life_lost_pct_on_use=3.0, es_lost_pct_on_use=3.0,
    )
    assert st_eh_lich.effective_life_cost_per_sec(2.0) == 0.0
    assert st_eh_lich.life_loss_per_sec(2.0) == pytest.approx(120.0)
    assert not verifier.has_unfunded_life_cost_drain(st_eh_lich)
    ev_eh_lich = EvaluationResult(
        ok=True, character_level=95, class_name="Witch", ascendancy_name="Lich",
        main_skill_name="Essence Drain", used_passives=100, used_ascendancy=8,
        stats=st_eh_lich,
    )
    sc_eh_lich = scoring.score_evaluation(ev_eh_lich, tier, ed, estimated_divines=20.0)
    assert not any("Uncastable Life-cost" in v for v in sc_eh_lich.violations), sc_eh_lich.violations
    assert not any("Unfunded Life Cost" in v for v in sc_eh_lich.violations), sc_eh_lich.violations

    # Negative controls: TRUE Life costs MUST STILL be banned on both Eternal Life AND 1-Life CI!
    for label, overrides in (
        ("eternal_life", dict(eternal_life=True, energy_shield=4000.0, life_cost=40.0, life_lost_pct_on_use=0.0)),
        ("ci", dict(chaos_immune=True, life=1.0, life_unreserved=1.0, energy_shield=6000.0, life_cost=40.0, life_lost_pct_on_use=0.0)),
    ):
        st_bad = _stats(**overrides)
        sc_bad = scoring.score_evaluation(replace(ev_eh_lich, stats=st_bad), tier, ed, estimated_divines=20.0)
        assert any("Uncastable Life-cost" in v for v in sc_bad.violations), (label, sc_bad.violations)

    # HC ES sacrifice billing: 6000 ES * 3% * 3 casts/s = 540 ES/s burn must reduce HC sustained recovery!
    st_hc_eh = _stats(
        chaos_immune=True, life=1.0, life_unreserved=1.0, energy_shield=6000.0,
        es_regen=250.0, es_recharge_rate=0.0, speed=3.0,
        es_lost_pct_on_use=3.0, life_lost_pct_on_use=3.0,
    )
    sc_hc_eh = scoring.score_evaluation(
        replace(ev_eh_lich, stats=st_hc_eh), tier, ed, estimated_divines=20.0, playstyle="hardcore"
    )
    assert any("Low HC Sustained Recovery" in v for v in sc_hc_eh.violations), sc_hc_eh.violations
    # Same build without Event Horizon passes HC recovery cleanly.
    sc_hc_plain = scoring.score_evaluation(
        replace(ev_eh_lich, stats=replace(st_hc_eh, es_lost_pct_on_use=0.0, life_lost_pct_on_use=0.0)),
        tier, ed, estimated_divines=20.0, playstyle="hardcore",
    )
    assert not any("Low HC Sustained Recovery" in v for v in sc_hc_plain.violations), sc_hc_plain.violations


# ---------------------------------------------------------------------------
# 13. Sacred Flow charm slot reconciliation & 6-slot cap alignment
# ---------------------------------------------------------------------------


def test_sacred_flow_charm_reconciliation_and_six_slot_cap(gd):
    from poe2_engine import gear

    assert gear.MAX_CHARMS == 6
    belt_5 = (
        "Rarity: RARE\nTest Belt\nUtility Belt\n--------\n"
        "Has 3 Charm Slots\n+2 to Charm Slots\n"
    )
    assert gear.resolve_belt_charm_slots(belt_5) == 5
    items = [{"slot": "Belt", "raw": belt_5}] + [{"slot": f"Charm {i}", "raw": ""} for i in range(1, 7)]
    capped = gear.cap_charms_to_belt(items, level=90)
    assert len([it for it in capped if it["slot"].startswith("Charm ")]) == 6

    # Live PoBWorker: evaluate_spec invokes probeCandidateOutput() — verify ReconcileCharmSlots
    # reconciles a 1-slot belt with 3 supplied charms so Sacred Flow EmptyCharms matches XML open!
    belt_3 = "Rarity: RARE\nThree Belt\nFine Belt\n--------\nImplicits: 1\nHas 3 Charm Slots\n"
    belt_1 = "Rarity: RARE\nOne Belt\nFine Belt\n--------\nImplicits: 1\nHas 1 Charm Slot\n"
    charm = "Rarity: MAGIC\nThawing Charm\nThawing Charm\n"
    import networkx as nx
    shaman = next(a for c in gd.classes.values() for a in c.ascendancies if a.name == "Shaman")
    druid = next(k for k, c in gd.classes.items() if c.name == "Druid")
    sg_shaman = gd.ascendancy_graphs["Shaman"]
    sh_start = next(n for n in sg_shaman if gd.nodes[n].get("isAscendancyStart"))
    sf_node = next(int(nid) for nid, n in gd.nodes.items() if n.get("name") == "Sacred Flow")
    sf_path = [int(n) for n in nx.shortest_path(sg_shaman, sh_start, sf_node) if n != sh_start]
    with closing(PoBWorker()) as w:
        spec_3 = dict(
            classId=druid, ascendancyId=shaman.id, level=90, nodes=sf_path,
            items=[{"slot": "Belt", "raw": belt_3}, {"slot": "Charm 1", "raw": charm}],
            skills=[{"gems": [{"name": "Arc", "level": 20}], "includeInFullDPS": True}],
            config={}, mainSocketGroup=1, activeWeaponSet=1,
        )
        spec_1 = dict(
            spec_3,
            items=[
                {"slot": "Belt", "raw": belt_1},
                {"slot": "Charm 1", "raw": charm},
                {"slot": "Charm 2", "raw": charm},
                {"slot": "Charm 3", "raw": charm},
            ],
            includeExports=True,
        )
        ev3 = w.evaluate_spec(spec_3)
        ev1 = w.evaluate_spec(spec_1)
        assert ev3.ok and ev1.ok and ev1.pob_xml
        ev1_xml = w.evaluate_xml(ev1.pob_xml)
        assert ev1_xml.ok
        # Fast probe (`probeCandidateOutput`) MUST match XML open (`probeMainWithCharms`) exactly!
        assert ev1.stats.spirit == pytest.approx(ev1_xml.stats.spirit, abs=1e-4)
        # 3-slot belt + 1 quest - 1 charm = 3 empty (+120 Spirit) vs 1-slot belt + 1 quest - 2 reconciled charms = 0 empty!
        assert ev3.stats.spirit - ev1.stats.spirit == pytest.approx(120.0, abs=1.0)


# ---------------------------------------------------------------------------
# 14. Leech overkill closure (Python/C bit-exact parity) & Immortal Ambition ES leech
# ---------------------------------------------------------------------------


def test_leech_overkill_closed_officially_with_parity_and_immortal_ambition(gd, monkeypatch):
    boneshatter = gd.find_gem("Boneshatter")
    # Official mode: _RunningLeech.runs is False, after() is 0, AND share(29_000) clamps to 29_000/40_000 = 0.725!
    st_leech = _stats(
        life=3000.0, life_unreserved=3000.0, energy_shield=0.0,
        effective_dps=300_000.0, total_dps=300_000.0, average_damage=100_000.0, speed=3.0,
        life_leech_rate=600.0, mana_leech_rate=120.0, life_regen=20.0,
        running_leech={"life": (600.0, 1.0), "mana": (120.0, 1.0)},
    )
    rl = sim._RunningLeech(st_leech)
    assert not rl.runs
    assert rl.after("life", 2.0) == 0.0
    assert rl.share(29_000.0) == pytest.approx(29_000.0 / 40_000.0)

    # Bit-exact Python vs C parity on simulate_map_run with pack leech in Official mode!
    monkeypatch.setenv("POE2_DISABLE_NATIVE_SIM", "1")
    py_rep = sim.simulate_map_run(st_leech, main_gem=boneshatter, profile="waystone_t15", runs=20, seed=42)
    monkeypatch.delenv("POE2_DISABLE_NATIVE_SIM", raising=False)
    from poe2_engine import sim_native
    assert sim_native.is_available(), "_sim_kernel.dll must be built and ABI-matched"
    c_rep = sim.simulate_map_run(st_leech, main_gem=boneshatter, profile="waystone_t15", runs=20, seed=42)
    assert py_rep.survival_rate == c_rep.survival_rate
    assert py_rep.completion_rate == c_rep.completion_rate
    assert py_rep.avg_clear_seconds == c_rep.avg_clear_seconds
    assert py_rep.mana_starved_contacts == c_rep.mana_starved_contacts

    # Live PoBWorker: Immortal Ambition (Soul Tether) transfers Life Leech to ES runningLeech without dropping duration!
    mace = "Rarity: RARE\nTest Mace\nWooden Club\nImplicits: 0\nAdds 80 to 120 Physical Damage\nLeeches 8% of Physical Damage as Life\n"
    soul_tether = "Rarity: UNIQUE\nSoul Tether\nLong Belt\nImplicits: 0\nLife Leech effects recover Energy Shield instead while on Full Life\n"
    with closing(PoBWorker()) as w:
        ev_ia = w.evaluate_spec(dict(
            classId=3, ascendancyId=0, level=90, nodes=[],
            items=[{"slot": "Weapon 1", "raw": mace}, {"slot": "Belt", "raw": soul_tether}],
            skills=[{"gems": [{"name": "Boneshatter", "level": 20}], "includeInFullDPS": True}],
            config={
                "customMods": "+500 to maximum Energy Shield",
                "conditionFullLife": True,
                "conditionLeechingLife": True,
            },
            mainSocketGroup=1, activeWeaponSet=1,
        ))
        assert ev_ia.ok
        assert ev_ia.stats.es_leech_rate > 0.0
        assert "es" in ev_ia.stats.running_leech
        es_rate, es_secs = ev_ia.stats.running_leech["es"]
        assert es_rate > 0.0 and es_secs == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 15. Shield Wall conditionShieldWallSlammed official_credit & non-totem guards
# ---------------------------------------------------------------------------


def test_shield_wall_slammed_guards_exclude_totem_and_respect_official_credit(gd, monkeypatch):
    from poe2_engine import progression_skills, rotation_import

    sw = gd.find_gem("Shield Wall")
    sunder = gd.find_gem("Sunder")
    shock_totem = gd.find_gem("Shockwave Totem")
    seismic = gd.find_gem("Seismic Cry")

    # Official mode: player Slam & Warcry allowed; Shockwave Totem (totem + slam) strictly blocked!
    assert boss_states.shield_wall_shatter_allowed(sunder.name, sunder.tags) is True
    assert boss_states.shield_wall_shatter_allowed(seismic.name, seismic.tags) is True
    assert boss_states.shield_wall_shatter_allowed(shock_totem.name, shock_totem.tags) is False

    # Optimizer: Shockwave Totem must NOT set conditionShieldWallSlammed; Sunder DOES!
    st_sw = _stats(speed=1.5)
    util_totem = [{"label": "Totem", "enabled": True, "gems": [{"name": "Shockwave Totem", "enabled": True}]}]
    util_slam = [{"label": "Combo (Sunder)", "enabled": True, "gems": [{"name": "Sunder", "enabled": True}]}]
    assert not optimizer.infer_earned_config({}, sw, [], util_totem, st_sw).get("conditionShieldWallSlammed")
    assert optimizer.infer_earned_config({}, sw, [], util_slam, st_sw).get("conditionShieldWallSlammed") is True

    # Synergy: toggling shield_wall_slam_shatter off blocks conditionShieldWallSlammed across synergy & optimizer!
    real_allowed = boss_states.allowed
    monkeypatch.setattr(
        boss_states, "allowed",
        lambda r, *a, **k: False if r == "shield_wall_slam_shatter" else real_allowed(r, *a, **k),
    )
    assert not optimizer.infer_earned_config({}, sw, [], util_slam, st_sw).get("conditionShieldWallSlammed")
    sg = ProducerConsumerGraph(gd)
    cp_sw = sg.resolve_combo_partner(sw)
    if cp_sw is not None:
        assert not cp_sw.earned_config.get("conditionShieldWallSlammed")
    # rotation_import helper check (synthetic XML with Shield Wall + Shockwave Totem vs Sunder while rule disabled)
    monkeypatch.setattr(boss_states, "allowed", real_allowed)
    xml_totem = (
        '<PathOfBuilding><Build level="90" mainSocketGroup="1">'
        '<PlayerStat stat="Level" value="90"/></Build>'
        '<Tree activeSpec="1"><Spec classId="3" ascendClassId="0" nodes=""/></Tree>'
        '<Items activeItemSet="1"><ItemSet id="1"/></Items>'
        '<Skills activeSkillSet="1"><SkillSet id="1">'
        '<Skill enabled="true" slot="" mainActiveSkill="1" includeInFullDPS="true"><Gem nameSpec="Shield Wall" level="20" quality="0" enabled="true"/></Skill>'
        '<Skill enabled="true" slot="" mainActiveSkill="1" includeInFullDPS="false"><Gem nameSpec="Shockwave Totem" level="20" quality="0" enabled="true"/></Skill>'
        '</SkillSet></Skills><Config><ConfigSet id="1"/></Config></PathOfBuilding>'
    )
    import xml.etree.ElementTree as ET
    imported = rotation_import._seed(gd, ET.fromstring(xml_totem))
    assert not imported["config"].get("conditionShieldWallSlammed")
    assert hasattr(progression_skills, "select_stage_skills")


# ---------------------------------------------------------------------------
# 16. Earthshatter experimental pricer & Overwhelming Presence boss_contact
# ---------------------------------------------------------------------------


def test_earthshatter_pricer_statset2_and_overwhelming_presence_part_name(gd):
    from poe2_engine import proxy_rotation

    # (a) Overwhelming Presence checks real part `boss_contact` (not nonexistent `"threshold"`)!
    arc = gd.find_gem("Arc")
    with official_credit.trace() as rows:
        is_zero = optimizer._spirit_gem_zero_official_credit("Overwhelming Presence", arc, eval_stats=_stats())
    assert is_zero is True
    op_rows = [r for r in rows if r.rule_id == "overwhelming_presence_threshold"]
    assert op_rows and all(r.component == "boss_contact" for r in op_rows)

    # (b) Earthshatter experimental pricer: 0 official credit; experimental prices StatSet 2 (507%/140%),
    #     clamps unresolved `pillars_on_enemy` to 1, and bills k slams within 8.0s when overlap supported!
    obj = mp.DestructibleObjectSpec(
        skill_name="Earthshatter", granted_effect_id="EarthshatterPlayer", object_kind="spike",
        max_active=9, per_cast_count=None, wall_length_m=None, object_hp=None, hit_limit=None,
        shockwave_cd_s=0.0, ailment_threshold=None, blast_radius_m=1.0, secondary_radius_m=0.0,
        duration_s=8.0, cast_time_s=1.0, cooldown_s=0.0, mana_cost=51.0, expand_delay_s=0.0,
    )
    spawner = proxy_rotation.ProxyActor(
        name="Earthshatter", average_hit=10_000.0, own_dps=10_000.0, speed=1.0, mana_cost=51.0, tags=("attack", "slam"),
    )
    consumer = proxy_rotation.ProxyActor(
        name="Seismic Cry", average_hit=0.0, own_dps=0.0, speed=1.25, cast_time_s=0.8, mana_cost=40.0, tags=("warcry",),
    )
    res_off = proxy_rotation.price_proxy_rotation(obj, spawner, consumer, allow_tier2=False)
    assert not res_off.active and res_off.bonus_dps == 0.0

    res_exp = proxy_rotation.price_proxy_rotation(obj, spawner, consumer, allow_tier2=True)
    assert res_exp.active and res_exp.k_overlap == 1
    assert any(d.component == "pillars_on_enemy" and not d.allowed for d in res_exp.decisions)
    expected_exp_hit = 10_000.0 * proxy_rotation.EARTHSHATTER_EXPLOSION_TO_SLAM_RATIO
    assert res_exp.cycle_seconds == pytest.approx(1.8)
    assert res_exp.cycle_mana == pytest.approx(51.0 + 40.0)
    assert res_exp.realized_dps == pytest.approx((expected_exp_hit + 10_000.0) / 1.8, rel=1e-3)

    # With pillars_on_enemy supported: base R=1.0m overlaps 2 pillars (2*51+40 mana, 2.8s);
    # expanded AoE (aoe_mod=2.25 -> R=1.5m) overlaps 3 pillars (3*51+40 mana, 3.8s);
    # slow slam (4.5s) inside 8.0s pillar duration clamps to 1 pillar!
    reg = mp.load_verified_interactions()
    base_rule = reg.get("earthshatter_warcry_shatter")
    assert base_rule is not None
    sup_parts = tuple(
        replace(p, state="supported") if p.id == "pillars_on_enemy" else p
        for p in base_rule.parts
    )
    sup_rule = replace(base_rule, parts=sup_parts)
    res_k2 = proxy_rotation.price_proxy_rotation(obj, spawner, consumer, interaction=sup_rule, allow_tier2=True)
    assert res_k2.k_overlap == 2
    assert res_k2.cycle_seconds == pytest.approx(2.8)
    assert res_k2.cycle_mana == pytest.approx(2 * 51.0 + 40.0)
    aoe_spawner = replace(spawner, aoe_mod=2.25)
    res_k3 = proxy_rotation.price_proxy_rotation(obj, aoe_spawner, consumer, interaction=sup_rule, allow_tier2=True)
    assert res_k3.k_overlap == 3
    assert res_k3.cycle_seconds == pytest.approx(3.8)
    assert res_k3.cycle_mana == pytest.approx(3 * 51.0 + 40.0)
    slow_spawner = replace(aoe_spawner, speed=1.0 / 4.5)
    res_slow = proxy_rotation.price_proxy_rotation(obj, slow_spawner, consumer, interaction=sup_rule, allow_tier2=True)
    assert res_slow.k_overlap == 1

    # Live PoBWorker: Earthshatter GroupWitness exports StatSet 2 explosion_average_damage
    # (exact 5.07 / 1.40 = 3.621x StatSet 1 with zero enemy Armour, and higher ratio against boss Armour)!
    mace = {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Mace\nCultist Greathammer\nAdds 100 to 200 Physical Damage\n"}
    with closing(PoBWorker()) as w:
        ev_es = w.evaluate_spec(dict(
            classId=3, ascendancyId=0, level=90, nodes=[], items=[mace],
            skills=[{"gems": [{"name": "Earthshatter", "level": 20}], "includeInFullDPS": True}],
            config={"customMods": "+200 to Strength\n+10000 to Accuracy Rating", "enemyArmour": 0},
            mainSocketGroup=1, activeWeaponSet=1, includeGroupWitness=True,
        ))
        assert ev_es.ok and ev_es.group_witnesses
        gw_es = ev_es.group_witnesses[0]
        assert gw_es.explosion_average_damage == pytest.approx(
            gw_es.average_damage * proxy_rotation.EARTHSHATTER_EXPLOSION_TO_SLAM_RATIO, rel=0.01
        )


# ---------------------------------------------------------------------------
# 17. Critical Weakness source separation
# ---------------------------------------------------------------------------


def test_critical_weakness_source_separation_closes_all_leaks(gd, monkeypatch):
    ice_shot = gd.find_gem("Ice Shot")
    maul = gd.find_gem("Maul")
    arc = gd.find_gem("Arc")

    # (a) Assassin Coin "- Bullseye" (markStacks=3, NOT ascendancy notable) -> 0 Official stacks!
    st_coin = _stats(
        can_apply_critical_weakness=True,
        critical_weakness_sources={"onHit": False, "markStacks": 3, "presenceStacks": 0, "spellCritStacks": 0},
    )
    cfg_coin, _ = verifier.witness_earned_config({}, ice_shot, [], [], st_coin, group_witnesses=[], game_data=gd)
    assert not cfg_coin.get("conditionEnemyCriticalWeakness")

    # (b) Presence / Malice CW -> 0 on ranged Ice Shot, capped at presenceStacks (NOT 10!) on melee Maul!
    st_pres1 = _stats(
        speed=5.0, can_apply_critical_weakness=True,
        critical_weakness_sources={"onHit": False, "markStacks": 0, "presenceStacks": 1, "spellCritStacks": 0},
    )
    assert not verifier.witness_earned_config({}, ice_shot, [], [], st_pres1, group_witnesses=[], game_data=gd)[0].get("conditionEnemyCriticalWeakness")
    cfg_maul_p1, _ = verifier.witness_earned_config({}, maul, [], [], st_pres1, group_witnesses=[], game_data=gd)
    assert cfg_maul_p1.get("enemyCriticalWeaknessStacks") == 1

    # (c) Effigy of Cruelty (spellCritStacks=3) -> 0 on Attack Ice Shot, scaled by crit_chance on Spell Arc!
    st_effigy_atk = _stats(
        speed=2.0, crit_chance=50.0, skill_flags={"attack": True, "spell": False},
        can_apply_critical_weakness=True,
        critical_weakness_sources={"onHit": False, "markStacks": 0, "presenceStacks": 0, "spellCritStacks": 3},
    )
    assert not verifier.witness_earned_config({}, ice_shot, [], [], st_effigy_atk, group_witnesses=[], game_data=gd)[0].get("conditionEnemyCriticalWeakness")
    st_effigy_low_crit = replace(st_effigy_atk, crit_chance=5.0, skill_flags={"spell": True})
    cfg_arc_low, _ = verifier.witness_earned_config({}, arc, [], [], st_effigy_low_crit, group_witnesses=[], game_data=gd)
    # 2.0 * 0.05 * 8.0 * 3 = 2.4 -> 2 stacks (NOT 10!)
    assert cfg_arc_low.get("enemyCriticalWeaknessStacks") == 2

    # (d) Experimental Bullseye requires a real legal consumable Mark (0 stacks when markless; 10 stacks with Mark!)
    st_bull = _stats(
        allocated_asc_notables=["Bullseye"], can_apply_critical_weakness=True,
        critical_weakness_sources={"onHit": False, "markStacks": 10, "presenceStacks": 0, "spellCritStacks": 0},
    )
    real_allowed = boss_states.allowed
    monkeypatch.setattr(
        boss_states, "allowed",
        lambda r, *a, **k: r == "critical_weakness_from_mark" or real_allowed(r, *a, **k),
    )
    # Markless -> 0 stacks even in Experimental!
    assert not verifier.witness_earned_config({}, ice_shot, [], [], st_bull, group_witnesses=[], game_data=gd)[0].get("conditionEnemyCriticalWeakness")
    # With active Sniper's Mark -> 10 stacks!
    mark_w = GroupWitness(2, "Mark", "Sniper's Mark", gems=["Sniper's Mark"], is_mark=True)
    cfg_marked, _ = verifier.witness_earned_config({}, ice_shot, [], [], st_bull, group_witnesses=[mark_w], game_data=gd)
    assert cfg_marked.get("enemyCriticalWeaknessStacks") == 10
    monkeypatch.setattr(boss_states, "allowed", real_allowed)

    # (e) Live PoBWorker bridge source separation for Assassin Coin, Effigy of Cruelty, and 1s Presence mod!
    with closing(PoBWorker()) as w:
        ev_ac = w.evaluate_spec(dict(
            classId=2, ascendancyId=0, level=90, nodes=[],
            items=[{"slot": "Amulet", "raw": "Rarity: RARE\nCoin Test\nGold Amulet\nImplicits: 0\nApply 3 Critical Weakness to Enemies when Consuming a Mark on them\n"}],
            skills=[{"gems": [{"name": "Ice Shot", "level": 20}], "includeInFullDPS": True}],
            config={}, mainSocketGroup=1, activeWeaponSet=1,
        ))
        assert ev_ac.ok
        assert ev_ac.stats.critical_weakness_sources == {
            "onHit": False, "markStacks": 3, "presenceStacks": 0, "spellCritStacks": 0,
        }
        ev_ef = w.evaluate_spec(dict(
            classId=6, ascendancyId=0, level=90, nodes=[],
            items=[{"slot": "Amulet", "raw": "Rarity: RARE\nEffigy Test\nGold Amulet\nImplicits: 0\nCritical Hits with Spells apply 3 Stacks of Critical Weakness\n"}],
            skills=[{"gems": [{"name": "Arc", "level": 20}], "includeInFullDPS": True}],
            config={}, mainSocketGroup=1, activeWeaponSet=1,
        ))
        assert ev_ef.ok
        assert ev_ef.stats.critical_weakness_sources["spellCritStacks"] == 3
        assert ev_ef.stats.critical_weakness_sources["onHit"] is False


# ---------------------------------------------------------------------------
# 18. Ghost Dance official compliance & Python/C bit-exact parity
# ---------------------------------------------------------------------------


def test_ghost_dance_bridge_gating_interval_cap_pause_and_parity(gd, monkeypatch):
    # (a) Live PoBWorker: gem-level interval (L4=11.7s, L20=10.1s), CDR scaling, and activeBuffs Spirit/disable gating!
    with closing(PoBWorker()) as w:
        ev_l4 = w.evaluate_spec(dict(
            classId=2, ascendancyId=0, level=90, nodes=[], items=[],
            skills=[
                {"gems": [{"name": "Ice Shot", "level": 20}], "includeInFullDPS": True},
                {"gems": [{"name": "Ghost Dance", "level": 4}], "enabled": True},
            ],
            config={"customMods": "+200 to Spirit\n+200 to Dexterity\n+200 to Intelligence"},
            mainSocketGroup=1, activeWeaponSet=1,
        ))
        ev_l20_cdr = w.evaluate_spec(dict(
            classId=2, ascendancyId=0, level=90, nodes=[], items=[],
            skills=[
                {"gems": [{"name": "Ice Shot", "level": 20}], "includeInFullDPS": True},
                {"gems": [{"name": "Ghost Dance", "level": 20}], "enabled": True},
            ],
            config={"customMods": "+200 to Spirit\n+200 to Dexterity\n+200 to Intelligence\n25% increased Cooldown Recovery Rate"},
            mainSocketGroup=1, activeWeaponSet=1,
        ))
        ev_over = w.evaluate_spec(dict(
            classId=2, ascendancyId=0, level=90, nodes=[], items=[],
            skills=[
                {"gems": [{"name": "Ice Shot", "level": 20}], "includeInFullDPS": True},
                {"gems": [{"name": "Ghost Dance", "level": 20}], "enabled": True},
                {"gems": [{"name": "Archmage", "level": 20}], "enabled": True},
                {"gems": [{"name": "Blink", "level": 20}], "enabled": True},
            ],
            config={"customMods": "+200 to Dexterity\n+200 to Intelligence"},  # 0 extra Spirit -> SpiritUnreserved < 0!
            mainSocketGroup=1, activeWeaponSet=1,
        ))
        assert ev_l4.ok and ev_l20_cdr.ok and ev_over.ok
        assert "Ghost Dance" in ev_l4.stats.active_buffs
        assert ev_l4.stats.ghost_shroud_interval == pytest.approx(11.7, abs=0.05)
        assert ev_l4.stats.ghost_shroud_cap == 3
        assert ev_l20_cdr.stats.ghost_shroud_interval == pytest.approx(10.1 / 1.25, abs=0.05)
        assert ev_over.stats.spirit_unreserved < 0.0
        assert "Ghost Dance" not in ev_over.stats.active_buffs
        assert ev_over.stats.ghost_shroud_interval == 0.0

    # (b) Python vs C bit-exact parity for Ghost Dance (cap-timer pause, custom interval, Map Less-CDR, portal reset!)
    ice_shot = gd.find_gem("Ice Shot")
    st_gd = _stats(
        life=2500.0, life_unreserved=2500.0, energy_shield=2000.0,
        evasion=15_000.0, evade_chance=55.0,
        phys_max_hit=4200.0, min_ele_max_hit=6000.0, chaos_max_hit=4000.0,
        active_buffs=["Ghost Dance"], ghost_shroud_interval=11.7, ghost_shroud_cap=3,
    )
    # Boss encounter parity (including portal retries & cooldown_mult=0.70 from Waystone Less-CDR!)
    monkeypatch.setenv("POE2_DISABLE_NATIVE_SIM", "1")
    py_boss = sim.simulate_boss_encounter(
        st_gd, "pinnacle_boss", runs=20, seed=77, main_gem=ice_shot,
        playstyle="softcore", cooldown_mult=0.70,
        initial_state={"ghost_shrouds": 3.0, "ghost_shroud_timer": 9.5},
    )
    py_map = sim.simulate_map_run(st_gd, main_gem=ice_shot, profile="waystone_t15_juiced", runs=15, seed=77)
    monkeypatch.delenv("POE2_DISABLE_NATIVE_SIM", raising=False)
    c_boss = sim.simulate_boss_encounter(
        st_gd, "pinnacle_boss", runs=20, seed=77, main_gem=ice_shot,
        playstyle="softcore", cooldown_mult=0.70,
        initial_state={"ghost_shrouds": 3.0, "ghost_shroud_timer": 9.5},
    )
    c_map = sim.simulate_map_run(st_gd, main_gem=ice_shot, profile="waystone_t15_juiced", runs=15, seed=77)
    assert py_boss.kill_rate == c_boss.kill_rate
    assert py_boss.deathless_rate == c_boss.deathless_rate
    assert py_boss.realized_dps == c_boss.realized_dps
    assert py_boss.one_shot_deaths == c_boss.one_shot_deaths
    assert py_boss.attrition_deaths == c_boss.attrition_deaths
    assert py_map.survival_rate == c_map.survival_rate
    assert py_map.completion_rate == c_map.completion_rate
    assert py_map.avg_clear_seconds == c_map.avg_clear_seconds


# ---------------------------------------------------------------------------
# 19. Armour Between Consumptions main-skill & synergy guards
# ---------------------------------------------------------------------------


def test_armour_between_consumptions_blocks_leap_slam_armour_implosion_and_synergy(gd):
    leap_slam = gd.find_gem("Leap Slam")
    sunder = gd.find_gem("Sunder")
    eq = gd.find_gem("Earthquake")
    armour_implosion = gd.find_gem("Armour Implosion")

    breaker_w = GroupWitness(
        2, "Utility", "Armour Breaker", gems=["Armour Breaker"],
        speed=2.0, hit_chance=100.0, armour_break_per_hit=9000.0,
        armour_break_duration=15.0, enemy_base_armour=8063.0,
    )
    leap_w = GroupWitness(
        1, "Main", "Leap Slam", gems=["Leap Slam"],
        speed=2.0, hit_chance=100.0, consumes_armour_break=True,
    )
    implosion_w = GroupWitness(
        1, "Main", "Earthquake", gems=["Earthquake", "Armour Implosion"],
        speed=2.0, hit_chance=100.0, consumes_armour_break=True,
    )
    plain_w = GroupWitness(1, "Main", "Earthquake", gems=["Earthquake"], speed=2.0, hit_chance=100.0)

    # (a) armour_stays_broken checks w.index == 1 too!
    assert boss_states.armour_stays_broken([plain_w, breaker_w]) is True
    assert boss_states.armour_stays_broken([leap_w, breaker_w]) is False
    assert boss_states.armour_stays_broken([implosion_w, breaker_w]) is False

    # (b) verifier & optimizer block conditionEnemyArmourBroken on Leap Slam and Armour Implosion!
    st_ab = _stats(can_armour_break=True)
    assert not verifier.witness_earned_config(
        {}, leap_slam, [], [], st_ab, group_witnesses=[leap_w, breaker_w], game_data=gd
    )[0].get("conditionEnemyArmourBroken")
    assert not verifier.witness_earned_config(
        {}, eq, [armour_implosion] if armour_implosion else [], [], st_ab,
        group_witnesses=[implosion_w, breaker_w], game_data=gd,
    )[0].get("conditionEnemyArmourBroken")
    assert not optimizer.infer_earned_config(
        {}, leap_slam, [], [], st_ab, group_witnesses=[leap_w, breaker_w]
    ).get("conditionEnemyArmourBroken")
    assert not optimizer.infer_earned_config(
        {}, eq, [armour_implosion] if armour_implosion else [], [], st_ab,
        group_witnesses=[implosion_w, breaker_w],
    ).get("conditionEnemyArmourBroken")

    # Positive control: non-consuming Earthquake + Armour Breaker STILL earns conditionEnemyArmourBroken!
    assert verifier.witness_earned_config(
        {}, eq, [], [], st_ab, group_witnesses=[plain_w, breaker_w], game_data=gd
    )[0].get("conditionEnemyArmourBroken") is True

    # (c) synergy.py routes armour_break through armour_stays_broken -> Leap Slam does NOT earn Broken Armour!
    sg = ProducerConsumerGraph(gd)
    cp_leap = sg.resolve_combo_partner(leap_slam)
    if cp_leap is not None and cp_leap.mechanic == "armour_break":
        assert not cp_leap.earned_config.get("conditionEnemyArmourBroken")
    assert sunder is not None


# ---------------------------------------------------------------------------
# 20. Sniper's Mark: hosted containers, Rage builds, Eternal Mark gate, conditionCastMarkRecently
# ---------------------------------------------------------------------------


def test_snipers_mark_hosted_rage_eternal_and_recent_cast_guards(gd, monkeypatch):
    from poe2_engine import mark_search, pob_optimizer

    arc = gd.find_gem("Arc")
    # (a) suspend_mark_buffs suppresses Sniper's Mark inside Called Shots & Hand of Chayula and
    #     restore_earned_mark_buffs NEVER restores Sniper's Mark unconditionally.
    hosted_skills = [
        {"gems": [{"name": "Ice Shot", "level": 20}]},
        {"gems": [{"name": "Called Shots", "level": 20}, {"name": "Sniper's Mark", "level": 20, "enableGlobal1": True}]},
        {"gems": [{"name": "Hand of Chayula", "level": 20}, {"name": "Sniper's Mark", "level": 20, "enableGlobal1": True}]},
    ]
    sup = verifier.suspend_mark_buffs(hosted_skills)
    assert len(sup) == 2 and all(not g["enableGlobal1"] for g in sup)
    ev_n = EvaluationResult(True, 90, "", "", "Ice Shot", 0, 0, _stats(), group_witnesses=[
        GroupWitness(2, "", "Called Shots", is_meta=True, gems=["Called Shots", "Sniper's Mark"]),
    ])
    verifier.restore_earned_mark_buffs(sup, verifier.FreezeDutyCycle(), ev_n, False)
    assert all(not g["enableGlobal1"] for g in sup)

    # (b) mark_search.measure_socket_setup locates hosted Called Shots (Sniper's Mark) AND gates Eternal Mark 2x!
    def _run_hosted_sniper(eternal_open: bool) -> float:
        spec = dict(
            skills=[
                {"gems": [{"name": "Ice Shot", "level": 20}]},
                {"gems": [{"name": "Called Shots", "level": 20}, {"name": "Sniper's Mark", "level": 20}, {"name": "Eternal Mark", "level": 1}]},
            ],
            config={"enemyIsBoss": "Pinnacle"},
        )
        def probe(skills, *, config, include_group_witness):
            sm = skills[1]["gems"][1]
            marked = sm.get("enableGlobal1", True)
            return EvaluationResult(
                True, 90, "", "", "Ice Shot", 0, 0,
                _stats(speed=1.0, hit_chance=100.0, crit_chance=100.0, average_damage=100.0,
                       effective_dps=200.0 if marked else 100.0, skill_flags={"attack": True}),
                group_witnesses=[
                    GroupWitness(1, "", "Ice Shot", speed=1.0, hit_chance=100.0, average_damage=100.0),
                    GroupWitness(2, "", "Called Shots", is_meta=True, gems=["Called Shots", "Sniper's Mark", "Eternal Mark"]),
                ],
            )
        real_allowed = official_credit.allowed
        monkeypatch.setattr(
            official_credit, "allowed",
            lambda r, p="", *a, **k: (r == "snipers_mark_activation_reward" and p == "preserved_activation" and eternal_open) or real_allowed(r, p, *a, **k),
        )
        monkeypatch.setattr(
            mark_search, "evaluate_paid_boss_cycle",
            lambda gem, sups, st, *a, **k: rotation_optimizer.PaidBossRotationMetrics(realized_paid_dps=st.effective_dps),
        )
        res = mark_search.measure_socket_setup(
            SimpleNamespace(evaluate_skills_fast=probe), gd, spec, gd.find_gem("Ice Shot"), [], False, "Ice Shot", mark_search.SNIPER,
        )
        monkeypatch.setattr(official_credit, "allowed", real_allowed)
        assert res is not None
        return res[1]

    dps_off = _run_hosted_sniper(False)
    dps_exp = _run_hosted_sniper(True)
    # 1 of 6 hits marked officially (100 + 100/6 = 116.67) vs 2 of 6 hits when Eternal Mark allowed (133.33)!
    assert dps_off == pytest.approx(100.0 + 100.0 / 6.0, rel=1e-2)
    assert dps_exp == pytest.approx(100.0 + 200.0 / 6.0, rel=1e-2)
    assert dps_exp > dps_off + 10.0

    # (c) pob_optimizer._with_sniper_states MUST NOT skip Rage-priced or hosted Called Shots Sniper's Mark builds!
    called = []
    monkeypatch.setattr(pob_optimizer, "_ImportedLoadout", lambda w, gd_, g, x: SimpleNamespace(spec={"skills": []}))
    monkeypatch.setattr(pob_optimizer, "measure_socket_setup", lambda *a, **k: (
        called.append(True) or (EvaluationResult(True, 90, "", "", "Arc", 0, 0, _stats(effective_dps=200.0)), 116.67, None, None)
    ))
    ev_cs = EvaluationResult(
        True, 90, "", "", "Arc", 0, 0, _stats(effective_dps=200.0),
        group_witnesses=[GroupWitness(2, "", "Called Shots", is_meta=True, gems=["Called Shots", "Sniper's Mark"])],
    )
    _, _, w_dps, w_duty, w_rage = pob_optimizer._with_sniper_states(
        SimpleNamespace(evaluate_xml=lambda *a: None), gd, arc, [], ("<xml/>", ev_cs, 200.0, 1.0, {"payment": "rage", "dps": 200.0}),
    )
    assert called and w_dps == pytest.approx(116.67, rel=1e-3) and w_rage["dps"] == pytest.approx(116.67, rel=1e-3)

    # (d) conditionCastMarkRecently denied on Called Shots, Sniper's Mark (6s CD), and one_button; earned on manual Freezing Mark!
    assert not verifier.has_manual_recent_mark([{"gems": [{"name": "Called Shots"}, {"name": "Sniper's Mark"}]}], game_data=gd)
    assert not verifier.has_manual_recent_mark([{"gems": [{"name": "Sniper's Mark"}]}], game_data=gd)
    assert not verifier.has_manual_recent_mark([{"gems": [{"name": "Freezing Mark"}]}], one_button=True, game_data=gd)
    assert verifier.has_manual_recent_mark([{"gems": [{"name": "Freezing Mark"}]}], one_button=False, game_data=gd)


# ---------------------------------------------------------------------------
# 21. Clip Support firing share: cold start, ChanceToNotConsumeAmmo, >12 reloads, 4s window & parity
# ---------------------------------------------------------------------------


def test_clip_support_cold_start_no_consume_window_pruning_and_parity(gd, monkeypatch):
    from poe2_engine import audit, sim_native

    # (a) audit.py carries multiplierBoltsReloadedPer4Seconds (Rapid Clip), NOT dead Per6Seconds!
    assert "multiplierBoltsReloadedPer4Seconds" in audit.EARNED_CAPABILITY_CONFIG_VARS
    assert "multiplierBoltsReloadedPer6Seconds" not in audit.EARNED_CAPABILITY_CONFIG_VARS

    # (b) Official _ClipClock starts cold (reloads == []), whereas opening_reload allowed seeds [(-1.0, size)].
    st_rapid = _stats(
        bolt_count=100.0, effective_bolt_count=200.0, chance_to_not_consume_ammo=50.0,
        firing_rate=10.0, reload_time=1.0, effective_reload_time=1.0,
        clip_bonus=0.80, clip_parts=[[4.0, 2.0]],
    )
    c_off = sim._ClipClock(st_rapid)
    assert c_off.reloads == [] and not c_off.head_start
    assert c_off.consume_factor == pytest.approx(0.5)
    # Firing 1s drains only 5 ammo (50% not consumed), never inflating more / steady > 1.0!
    c_off.advance(1.0, 1.0)
    assert c_off.ammo == pytest.approx(95.0, abs=0.1)
    c_exp = sim._ClipClock(st_rapid, head_start=True)
    assert len(c_exp.reloads) == 1 and c_exp.reloads[0] == (-1.0, 100.0)

    # (c) Fast 1-bolt crossbow (>12 reloads inside Fresh Clip's 8.0s window) does NOT truncate to 12!
    st_fast = _stats(
        bolt_count=1.0, firing_rate=10.0, reload_time=0.20, effective_reload_time=0.20,
        clip_bonus=0.25, clip_parts=[[8.0, 1.0]],
    )
    c_fast = sim._ClipClock(st_fast)
    for _ in range(32):  # 8.0s -> ~26 reloads
        c_fast.advance(0.25, 1.0)
    assert len(c_fast.reloads) > 12

    # (d) _cold_clip respects Rapid Clip 4.0s expiry: gap >= 4.0s on 100-bolt Rapid Shot yields 0% bonus (returns full)!
    assert sim._cold_clip(0.5, 4.5, 2.0, window=4.0, clip_cycle_s=10.0) == pytest.approx(1.5)
    # With 8s Fresh Clip, gap = 4.5s still carries partial history (< 1.5s), and _cold_clip is continuous & monotonic across gap = window!
    assert sim._cold_clip(0.5, 4.5, 2.0, window=8.0, clip_cycle_s=10.0) < 1.5
    assert sim._cold_clip(2.0, 7.99, 1.5, window=8.0) <= sim._cold_clip(2.0, 8.01, 1.5, window=8.0) <= 5.0
    assert sim._cold_clip(2.0, 3.0, 1.5, window=4.0, clip_cycle_s=5.0) > sim._cold_clip(2.0, 3.0, 1.5, window=8.0, clip_cycle_s=5.0)

    # (e) Bit-exact Python vs C parity for _ClipClock (ChanceToNotConsumeAmmo + cold start) and map _cold_clip!
    st_par = replace(
        st_rapid,
        effective_dps=320_000.0, total_dps=320_000.0, life=4_000.0, armour=10_000.0,
        phys_max_hit=8_000.0, min_ele_max_hit=20_000.0, fire_max_hit=20_000.0,
        cold_max_hit=20_000.0, lightning_max_hit=20_000.0, chaos_max_hit=8_000.0,
    )
    xbow_gem = gd.find_gem("Rapid Shot")
    orig_avail = sim_native.is_available
    monkeypatch.setattr(sim_native, "is_available", lambda: False)
    py_boss = sim.simulate_boss_encounter(st_par, "map_boss_t15", runs=15, seed=901, main_gem=xbow_gem)
    py_map = sim.simulate_map_run(st_par, main_gem=xbow_gem, profile="waystone_t15", runs=8, seed=902)
    monkeypatch.setattr(sim_native, "is_available", orig_avail)
    assert sim_native.is_available()
    c_boss = sim.simulate_boss_encounter(st_par, "map_boss_t15", runs=15, seed=901, main_gem=xbow_gem)
    c_map = sim.simulate_map_run(st_par, main_gem=xbow_gem, profile="waystone_t15", runs=8, seed=902)
    assert py_boss == c_boss
    assert py_map == c_map


# ---------------------------------------------------------------------------
# 22. Incinerate: cold opening fuel, spender affordability filter, unrelated upkeep, one_button guard
# ---------------------------------------------------------------------------


def test_incinerate_cold_opening_fuel_spender_filter_upkeep_and_one_button(gd):
    incin = gd.find_gem("Incinerate")
    main = GroupWitness(index=1, label="Main", gem_name="Incinerate", mana_fuel=2.0, ignite_duration=5.0, flammability=12.0)
    too_costly = GroupWitness(index=2, label="Combo (Expensive)", gem_name="Comet", mana_cost=2000.0, speed=2.0)
    affordable = GroupWitness(index=3, label="Combo (Spender)", gem_name="Flame Wall", mana_cost=300.0, speed=2.0)
    curse = GroupWitness(index=4, label="Curse (Elemental Weakness)", gem_name="Elemental Weakness", is_curse=True, mana_cost=120.0, speed=1.4, duration=9.0)
    st = _stats(mana=1000.0, mana_regen=120.0, ignite_dps=1_000_000.0, effective_dps=1_000_000.0, total_dot_dps=1_000_000.0, upkeep_mana=20.0)

    # (a) Official BurnFight starts empty (0 free pre-fight fuel!), NOT full 5.0s tank!
    burn = combat_mechanics.compounding_burn(st, [main, too_costly, affordable, curse], 60.0, 0.18)
    assert burn is not None, "too_costly (2000 > 1000 mana) must NOT mask affordable 300-mana spender!"
    assert burn.spender_index == 3 and burn.cost == 300.0
    bf_off = burn.fight()
    assert bf_off.fuel == 0.0 and not bf_off.channelling
    assert burn.average(60.0) < burn.average(60.0, start_full=True)

    # (b) Unrelated Curse overhead is NOT zeroed when a different skill refuels Incinerate!
    paid = rotation_optimizer.evaluate_paid_boss_cycle(incin, [], st, [main, affordable, curse], game_data=gd, one_button=False)
    assert paid.utility_overhead_frac >= 0.06

    # (c) _with_burn enforces one_button=True guard (0.0 compounding share in 1-button mode)!
    ev_inc = EvaluationResult(True, 90, "", "", "Incinerate", 0, 0, st, group_witnesses=[main, affordable])
    _, share_1b = sim._with_burn(ev_inc, incin, 1.0, one_button=True)
    _, share_2b = sim._with_burn(ev_inc, incin, 1.0, one_button=False)
    assert share_1b == 0.0 and share_2b > 0.0


# ---------------------------------------------------------------------------
# 23. Trap limit: room < 0 caps primary throws proportionally
# ---------------------------------------------------------------------------


def test_trap_limit_caps_primary_throws_when_room_negative(gd, monkeypatch):
    from poe2_engine import hazard_rotation

    monkeypatch.setattr(official_credit, "allowed", lambda r, *a, **k: r == hazard_rotation.IN_TURN)
    monkeypatch.setattr(official_credit, "cautious_rate", lambda r: 0.5 if r == hazard_rotation.IN_TURN else 1.0)
    # trap_limit = 5, main batch = 4 at 2.0/s (8 traps/s > 5!) + partner -> total_lying > trap_limit (room < 0)!
    main = GroupWitness(
        1, "Main", "Freezing Trap", speed=2.0, action_rate=3.0, cooldown=0.5, stored_uses=3,
        average_damage=1000.0, own_dps=2000.0, mana_cost=10.0, weapon_set=1, hit_chance=100.0,
        trap_limit=5, trap_batch=4, included_in_full_dps=True,
    )
    fire = GroupWitness(
        2, "", "Fire Trap", speed=0.5, action_rate=2.0, cooldown=2.0, stored_uses=2,
        average_damage=2000.0, mana_cost=10.0, weapon_set=1, hit_chance=100.0, trap_batch=4,
    )
    ev = SimpleNamespace(
        ok=True, active_weapon_set=1, group_witnesses=[main, fire],
        stats=_stats(speed=2.0, effective_dps=2000.0, total_dps=2000.0, mana_cost=10.0, mana_unreserved=600.0, mana_regen=100.0, equipped_weapon1_type="Trap"),
    )
    st_capped, _, events = hazard_rotation.traps_in_turn(gd, main, ev, False)
    # Primary hits MUST be scaled down by primary_kept = 5 / (1.0 * 8) = 0.625 (<= 5/8 of uncapped 1.0/s)!
    assert events[0][1] <= 0.5 * 2.0 * (5.0 / 8.0) + 1e-6
    assert st_capped.effective_dps < 0.5 * 2000.0


# ---------------------------------------------------------------------------
# 24. Wind Dancer: zero official Spirit waste + audit.py padding hygiene
# ---------------------------------------------------------------------------


def test_wind_dancer_zero_official_spirit_waste_and_audit_padding(gd):
    from poe2_engine import audit, site_exporter

    assert "windDancerStacks" not in audit.EARNED_CAPABILITY_CONFIG_VARS
    ice_shot = gd.find_gem("Ice Shot")
    assert optimizer._spirit_gem_zero_official_credit("Wind Dancer", ice_shot, experimental_search=False) is True
    assert optimizer._spirit_gem_zero_official_credit("Wind Dancer", ice_shot, experimental_search=True) is False
    chosen = optimizer._pick_spirit_gems(gd, ice_shot, max_spirit=60, defense_profile="life_evasion")
    assert all(g.name != "Wind Dancer" for g in chosen)
    # Leveling Spirit picker must also skip Wind Dancer officially!
    lvl_pick = site_exporter._resolve_early_stage_spirit_fallback(gd, ice_shot, "Bow", 30, 30, "physical")
    assert lvl_pick is None or lvl_pick.name != "Wind Dancer"


# ---------------------------------------------------------------------------
# 25. Manual Curse pack delivery: all 4 white-pack leaks closed
# ---------------------------------------------------------------------------


def test_manual_curse_pack_delivery_closes_all_four_white_pack_leaks(gd):
    from poe2_engine import trainer

    # (a) _hand_curse_on_packs returns 0.90 (NOT 1.0!) when curse_by_hand=True, and 0.82 when False!
    assert sim._hand_curse_on_packs(_stats(curse_by_hand=True)) == 0.90
    assert sim._hand_curse_on_packs(_stats(curse_by_hand=False)) == 0.82

    # (b) Mixed Blasphemy (Enfeeble) + manual Despair STILL discounts manual Despair!
    st_mixed = _stats(active_buffs=["Blasphemy", "Enfeeble", "Despair"], blasphemy_curses=["Enfeeble"], curse_by_hand=True)
    assert sim._pack_curse_factor(st_mixed, {"blasphemy", "enfeeble", "despair"}) == 0.90
    st_aura = _stats(active_buffs=["Blasphemy", "Despair"], blasphemy_curses=["Despair"])
    assert sim._pack_curse_factor(st_aura, {"blasphemy", "despair"}) == 1.0

    # (c) _manual_curse_pack_spec strips Despair, Vulnerability, 3+ link Ele Weakness, and dual curses!
    def _grp(*names, **kw):
        return {"gems": [{"name": n, "level": 20} for n in names], **kw}

    for extra_groups in (
        [_grp("Despair", "Prolonged Duration II", label="Curse (Despair)")],
        [_grp("Vulnerability", "Magnified Area II", label="Curse (Vulnerability)")],
        [_grp("Elemental Weakness", "Heightened Curse", "Prolonged Duration II", "Inspiration", label="Curse (Elemental Weakness)")],
        [_grp("Elemental Weakness", label="Curse (Elemental Weakness)"), _grp("Enfeeble", label="Curse (Enfeeble)")],
    ):
        sp = {"mainSocketGroup": 1, "skills": [_grp("Comet"), *extra_groups], "config": {"enemyIsBoss": "Pinnacle", "conditionEnemyCursed": True}}
        trial = trainer._manual_curse_pack_spec(sp)
        assert trial is not None
        assert all(not g["enabled"] for g in trial["skills"][1:])
        assert "conditionEnemyCursed" not in trial["config"]

    # (d) _solo_pack_config strips conditionEnemyCursed / Recently unless has_blasphemy=True!
    solo_no = rotation_optimizer._solo_pack_config({"conditionEnemyCursed": True, "conditionCursedEnemyRecently": True}, 82, "Arc")
    assert "conditionEnemyCursed" not in solo_no and "conditionCursedEnemyRecently" not in solo_no
    solo_bl = rotation_optimizer._solo_pack_config({"conditionEnemyCursed": True}, 82, "Arc", has_blasphemy=True)
    assert solo_bl.get("conditionEnemyCursed") is True

    # (e) Live PoBWorker: _army_against_packs strips standalone manual Despair on white packs!
    sniper_gem = gd.find_gem("Skeletal Sniper")
    base_spec = dict(
        classId=1, ascendancyId=0, level=90, nodes=[], items=[], mainSocketGroup=1,
        config={"enemyIsBoss": "Pinnacle", "enemyLevel": 82, "conditionEnemyCursed": True},
        skills=[
            {"gems": [{"name": "Skeletal Sniper", "level": 20, "count": 4}], "includeInFullDPS": True},
            {"label": "Curse (Despair)", "gems": [{"name": "Despair", "level": 20}]},
        ],
    )
    plain_spec = {**base_spec, "skills": [base_spec["skills"][0]], "config": {"enemyIsBoss": "None", "enemyLevel": 82}}
    with closing(PoBWorker()) as w:
        boss_ev = w.evaluate_spec(base_spec)
        plain_pack = w.evaluate_spec(plain_spec)
        army_pack = trainer._army_against_packs(w, sniper_gem, base_spec, boss_ev, boss_ev)
        assert army_pack is not None
        assert army_pack.stats.effective_dps == pytest.approx(plain_pack.stats.effective_dps, rel=0.02)


# ---------------------------------------------------------------------------
# 26. Pain Offering: cast-time overhead, 1-button exclusion, pool check, Unwilling Offering
# ---------------------------------------------------------------------------


def test_pain_offering_bills_cast_time_enforces_one_button_pool_and_unwilling_offering(gd):
    from poe2_engine import offering

    sniper = gd.find_gem("Skeletal Sniper")
    army = GroupWitness(1, "Main", "Skeletal Sniper", is_minion=True, skeletons=6, revival_time=6.0, speed=1.5)
    po_gw = GroupWitness(2, "Pain Offering", "Pain Offering", is_minion=True, skewered=1, duration=6.0, speed=1.0 / 0.6, mana_cost=110.0)
    st = _stats(effective_dps=100_000.0, total_dps=100_000.0, speed=1.5, mana=300.0, mana_unreserved=300.0, mana_regen=50.0)

    paid = rotation_optimizer.evaluate_paid_boss_cycle(sniper, [], st, [army, po_gw], game_data=gd, one_button=False)
    assert paid.utility_overhead_frac == pytest.approx(0.10, abs=0.01)

    # 1-button mode MUST exclude Pain Offering even though is_minion=True, while keeping passive Skeletons!
    w_1b = verifier.boss_witnesses([army, po_gw], one_button=True)
    assert [w.gem_name for w in w_1b] == ["Skeletal Sniper"]

    # Lich Unwilling Offering (node 36863) bypasses Skeleton requirement; without it, 0 Skeletons fails!
    skills = [{"gems": [{"name": "Arc"}]}, {"gems": [{"name": "Pain Offering"}]}]
    assert offering.missing_offering_targets(gd, skills) == {1: (0, 2)}
    assert offering.missing_offering_targets(gd, skills, nodes={offering.UNWILLING_OFFERING_NODE}) == {}


# ---------------------------------------------------------------------------
# 27. Trap weapon eligibility: Null Trap + Dagger FullDPS blocked & all 11 Trap skills guarded
# ---------------------------------------------------------------------------


def test_trap_weapon_eligibility_blocks_null_trap_dagger_fulldps_and_all_11_skills(gd, monkeypatch):
    from poe2_engine import hazard_rotation

    # (a) All 11 WeaponRequirements=61 skills require a Trap weapon; granted/triggered trap skills do NOT.
    for nm in ("Weaver's Trap", "Contingency Plan", "Detonate", "Null Trap", "Freezing Trap"):
        g = gd.find_gem(nm)
        if g is not None:
            assert verifier.skill_requires_trap_weapon(g) is True, nm
    for nm in ("Dart Traps", "Izaro's Prototype"):
        g = gd.find_gem(nm)
        if g is not None:
            assert verifier.skill_requires_trap_weapon(g) is False, nm

    # (b) hazard_rotation.traps_in_turn rejects Weaver's Trap on Dagger builds!
    monkeypatch.setattr(official_credit, "allowed", lambda r, *a, **k: r == hazard_rotation.IN_TURN)
    weaver_w = GroupWitness(1, "Main", "Weaver's Trap", speed=1.0, action_rate=1.0, cooldown=2.0, average_damage=500.0, weapon_set=1)
    fire_w = GroupWitness(2, "", "Fire Trap", speed=0.5, action_rate=1.0, cooldown=2.0, average_damage=500.0, weapon_set=1)
    ev_dag = SimpleNamespace(ok=True, active_weapon_set=1, group_witnesses=[weaver_w, fire_w], stats=_stats(equipped_weapon1_type="Dagger"))
    assert hazard_rotation.traps_in_turn(gd, weaver_w, ev_dag, False) is None

    # (c) Live PoBWorker: Null Trap + Dagger + secondary FullDPS Arc MUST yield effective_dps == 0 (no FullDPS leak!),
    #     and verify_build_spec rejects unarmed / Dagger trap builds including secondary Contingency Plan!
    dagger = {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Dagger\nGlass Shank\nAdds 20 to 40 Physical Damage\n"}
    with closing(PoBWorker()) as w:
        ev_nt = w.evaluate_spec(dict(
            classId=4, ascendancyId=0, level=90, nodes=[], items=[dagger],
            skills=[
                {"gems": [{"name": "Null Trap", "level": 20}], "includeInFullDPS": True},
                {"gems": [{"name": "Arc", "level": 20}], "includeInFullDPS": True},
            ],
            config={"customMods": "+200 to Intelligence\n+200 to Dexterity"}, mainSocketGroup=1, activeWeaponSet=1,
        ))
        assert ev_nt.ok and ev_nt.stats.effective_dps == 0.0

        # Secondary Contingency Plan on an unarmed build MUST trigger incompatible_trap_weapon!
        rep = verifier.verify_build_spec(
            w, gd,
            dict(
                classId=4, ascendancyId=0, level=90, nodes=[], items=[],
                skills=[
                    {"gems": [{"name": "Arc", "level": 20}], "includeInFullDPS": True},
                    {"gems": [{"name": "Contingency Plan", "level": 20}]},
                ],
                config={"customMods": "+200 to Intelligence\n+200 to Dexterity"}, mainSocketGroup=1, activeWeaponSet=1,
            ),
            gd.find_gem("Arc"), run_partner_ablation=False, inspect_roundtrip_xml=False,
        )
        assert any("incompatible_trap_weapon:Contingency Plan" in v for v in rep.hard_violations)


# ---------------------------------------------------------------------------
# 28. Map monster contact: waystone_t1 4.3s & Irradiated Lv80 +2.96% damage + accuracy parity
# ---------------------------------------------------------------------------


def test_map_monster_contact_t1_boss_interval_and_irradiated_lv80_scaling(gd, monkeypatch):
    from poe2_engine import map_device, sim_native

    assert sim.MAP_PROFILES["waystone_t1"].boss_profile.hit_interval == pytest.approx(4.3)
    base_plan = map_device.generate_map(preset="juiced", seed=1)
    plan_irr = {**base_plan, "irradiated": True}
    plan_std = {**base_plan, "irradiated": False}
    sc = sim.T15_MAP_SCENARIOS[0]
    mp_irr, _ = sim._device_profile(plan_irr, sc)
    mp_std, _ = sim._device_profile(plan_std, sc)

    assert mp_irr.pack_hit == pytest.approx(mp_std.pack_hit * sim.IRRADIATED_DAMAGE, rel=1e-6)
    assert mp_irr.rare_burst_hit == pytest.approx(mp_std.rare_burst_hit * sim.IRRADIATED_DAMAGE, rel=1e-6)
    assert mp_irr.boss_profile.base_phys_hit == pytest.approx(mp_std.boss_profile.base_phys_hit * sim.IRRADIATED_DAMAGE, rel=1e-6)
    assert mp_irr.boss_profile.enemy_level == mp_std.boss_profile.enemy_level + 1 == 80
    assert mp_irr.boss_profile.enemy_accuracy > mp_std.boss_profile.enemy_accuracy

    # Bit-exact Python vs C parity on T15 Waystone suite (which mixes Irradiated & Non-Irradiated maps)!
    st = _stats(
        effective_dps=420_000.0, total_dps=420_000.0, life=4_000.0, evasion=12_000.0, armour=8_000.0,
        phys_max_hit=8_000.0, min_ele_max_hit=22_000.0, fire_max_hit=22_000.0, cold_max_hit=22_000.0,
        lightning_max_hit=22_000.0, chaos_max_hit=8_000.0,
    )
    arc = gd.find_gem("Arc")
    orig_avail = sim_native.is_available
    monkeypatch.setattr(sim_native, "is_available", lambda: False)
    py_s = sim.simulate_map_suite(st, main_gem=arc, profile="waystone_t15_juiced", runs=14, seed=4242)
    monkeypatch.setattr(sim_native, "is_available", orig_avail)
    c_s = sim.simulate_map_suite(st, main_gem=arc, profile="waystone_t15_juiced", runs=14, seed=4242)
    assert py_s == c_s


# ---------------------------------------------------------------------------
# 29. Elemental Conflux 0-Spirit Weapon-Set-2 swap leak closed & Bind Spectre Spirit gate
# ---------------------------------------------------------------------------


def test_elemental_conflux_zero_spirit_swap_blocked_and_spectre_spirit_gated(gd, monkeypatch):
    # (a) optimizer drops zero-EV Prolonged Duration II on Elemental Conflux!
    assert optimizer.SPIRIT_SUPPORT_MAP["elemental conflux"] == []

    # (b) Live PoBWorker: Elemental Conflux on set1=False, set2=True MUST give 0 Spirit reserved AND 0% MORE damage on Set 1!
    with closing(PoBWorker()) as w:
        base_kw = dict(
            classId=1, ascendancyId=0, level=90, nodes=[], items=[],
            config={"customMods": "+200 to Intelligence\n+100 to Spirit"}, mainSocketGroup=1, activeWeaponSet=1,
        )
        ev_none = w.evaluate_spec({**base_kw, "skills": [
            {"gems": [{"name": "Arc", "level": 20}], "includeInFullDPS": True},
        ]})
        ev_off_set = w.evaluate_spec({**base_kw, "skills": [
            {"gems": [{"name": "Arc", "level": 20}], "includeInFullDPS": True},
            {"gems": [{"name": "Elemental Conflux", "level": 20}], "set1": False, "set2": True},
        ]})
        ev_active = w.evaluate_spec({**base_kw, "skills": [
            {"gems": [{"name": "Arc", "level": 20}], "includeInFullDPS": True},
            {"gems": [{"name": "Elemental Conflux", "level": 20}], "set1": True, "set2": True},
        ]})
        assert ev_none.ok and ev_off_set.ok and ev_active.ok
        assert ev_off_set.stats.spirit_unreserved == pytest.approx(ev_none.stats.spirit_unreserved)
        assert ev_off_set.stats.effective_dps == pytest.approx(ev_none.stats.effective_dps, rel=1e-4)
        assert ev_active.stats.spirit_unreserved == pytest.approx(ev_none.stats.spirit_unreserved - 60.0)
        assert ev_active.stats.effective_dps > ev_none.stats.effective_dps * 1.15

        # (c) Bind Spectre Spirit discount is gated behind captured_monster_values/spirit!
        drone = next(s.id for s in gd.spectres if s.id.endswith("/BloodDrone"))
        def _drone_cost():
            res = [w.evaluate_spec(dict(
                classId=1, ascendancyId=0, level=90, nodes=[], items=[], config={}, mainSocketGroup=1,
                skills=[{"enabled": True, "includeInFullDPS": True, "gems": [
                    {"name": "Summon Spectre", "level": 20, "quality": 0, "count": n, "skillMinion": drone},
                ]}],
            )) for n in (1, 2)]
            assert all(r.ok for r in res)
            return res[0].stats.spirit_unreserved - res[1].stats.spirit_unreserved

        assert _drone_cost() == pytest.approx(29.0, abs=0.5)
        real_allowed = official_credit.allowed
        monkeypatch.setattr(
            official_credit, "allowed",
            lambda r, p="", *a, **k: (r == "captured_monster_values" and p == "spirit") or real_allowed(r, p, *a, **k),
        )
        assert _drone_cost() == pytest.approx(19.0, abs=0.5)
        monkeypatch.setattr(official_credit, "allowed", real_allowed)
        assert _drone_cost() == pytest.approx(29.0, abs=0.5)


# ---------------------------------------------------------------------------
# 30. Burst around player contact: 8 new player-centered skills, Bone Cage gate, SLAM_CONTACT_M next-pack
# ---------------------------------------------------------------------------


def test_burst_around_player_eight_new_skills_bone_cage_gate_and_slam_next_pack(monkeypatch):
    from poe2_engine import skill_geometry as sg

    expected_new = (
        "BladeConduitPlayer",
        "EnervatingNovaPlayer",
        "FrostflameNovaPlayer",
        "MomentOfVulnerabilityPlayer",
        "ElementalSunderingPlayer",
        "GrimPillarsPlayer",
        "ResonatingShieldPlayer",
        "RadiancePlayer",
    )
    nova_tpl = sg.resolve_skill_geometry("Ice Nova", aoe_mod=1.0)
    for ge_id in expected_new:
        assert ge_id in sg.AROUND_PLAYER, f"{ge_id} missing from AROUND_PLAYER"
        geo = replace(nova_tpl, granted_effect_id=ge_id, skill_name=ge_id, radius_m=3.0)
        cov = sim._skill_coverage_factor(None, 1.0, None, geo)
        assert cov == pytest.approx(sim._around_reach(3.0)), ge_id
        assert cov < sim._burst_reach(3.0)

    # Bone Cage walk-in expansion is gated officially behind burst_around_player_contact/bone_cage_walk_in.
    bc_geo = sg.resolve_skill_geometry("Bone Cage", aoe_mod=1.0)
    slow_off = sim._skill_coverage_factor(None, 1.0, _stats(speed=1.0), bc_geo)
    fast_off = sim._skill_coverage_factor(None, 1.0, _stats(speed=4.0), bc_geo)
    assert slow_off == pytest.approx(sim._around_reach((bc_geo.radius_m or 0.0) + (bc_geo.secondary_radius_m or 0.0)))
    assert fast_off == pytest.approx(slow_off)

    orig_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda r, c="", *a, **k: (r == "burst_around_player_contact" and c == "bone_cage_walk_in") or orig_allowed(r, c, *a, **k),
    )
    slow_exp = sim._skill_coverage_factor(None, 1.0, _stats(speed=1.0), bc_geo)
    fast_exp = sim._skill_coverage_factor(None, 1.0, _stats(speed=4.0), bc_geo)
    assert slow_exp > fast_exp >= slow_off
    monkeypatch.setattr(official_credit, "allowed", orig_allowed)

    # _next_pack_fraction honors SLAM_CONTACT_M forward offset vs player-centered nova and aimed Comet!
    eq_geo = replace(sg.resolve_skill_geometry("Earthquake", aoe_mod=1.0), radius_m=3.5, range_m=4.5)
    nova_geo = replace(sg.resolve_skill_geometry("Ice Nova", aoe_mod=1.0), radius_m=3.5, range_m=4.5)
    comet_geo = replace(sg.resolve_skill_geometry("Comet", aoe_mod=1.0), radius_m=3.5, range_m=4.5)
    f_nova = sim._next_pack_fraction(nova_geo, gap=3.0, lateral=0.0)
    f_eq = sim._next_pack_fraction(eq_geo, gap=3.0, lateral=0.0)
    f_comet = sim._next_pack_fraction(comet_geo, gap=3.0, lateral=0.0)
    assert f_nova == 0.0 and f_nova < f_eq < f_comet


# ---------------------------------------------------------------------------
# 31. Pack reach per use: Ball Lightning, Minion Chain, 3 gated parts, Primal Strikes
# ---------------------------------------------------------------------------


def test_pack_reach_per_use_ball_lightning_minion_chain_gates_and_primal_strikes(monkeypatch):
    from poe2_engine import skill_geometry as sg

    # (a) Ball Lightning uses base 1.6m arc radius (3.25), NOT unpaid 2.6m Fire-Infused explosion (4.25).
    bl_geo = sg.resolve_skill_geometry("Ball Lightning", aoe_mod=1.0)
    assert sim._skill_coverage_factor(None, 1.0, None, bl_geo) == pytest.approx(3.25, abs=0.01)

    # (b) Minion Chain reach multiplies by minion_chained_damage (parsed from bridge field minionChainedDamage).
    st_full = BuildStats.from_dict({
        "effectiveDPS": 100_000.0, "averageDamage": 0.0,
        "minionHitDPS": 100_000.0, "minionSpeed": 2.0, "minionChains": 2, "minionChainedDamage": 1.0,
    })
    st_half = BuildStats.from_dict({
        "effectiveDPS": 100_000.0, "averageDamage": 0.0,
        "minionHitDPS": 100_000.0, "minionSpeed": 2.0, "minionChains": 2, "minionChainedDamage": 0.5,
    })
    assert st_half.minion_chained_damage == pytest.approx(0.5)
    skel_geo = replace(
        sg.resolve_skill_geometry("Skeletal Sniper", aoe_mod=1.0),
        granted_effect_id="MinionMeleeBowPlayer",
        radius_m=None,
        secondary_radius_m=None,
    )
    cov_full = sim._skill_coverage_factor(None, 1.0, st_full, skel_geo)
    cov_half = sim._skill_coverage_factor(None, 1.0, st_half, skel_geo)
    assert 1.0 < cov_half < cov_full

    # (c) Primal Strikes (r=None, secondary_radius_m=1.8) gets 1.8m burst reach (> 1.0).
    ps_geo = replace(
        sg.resolve_skill_geometry("Ice Nova", aoe_mod=1.0),
        granted_effect_id="PrimalStrikesPlayer",
        skill_name="Primal Strikes",
        archetype="melee_strike",
        radius_m=None,
        secondary_radius_m=1.8,
    )
    assert sim._skill_coverage_factor(None, 1.0, None, ps_geo) > 1.0

    # (d) 3 unresolved parts (charged_lance_explosion, rolling_magma_bounces, oil_barrage_weak_shots) stay gated officially!
    lance_geo = sg.resolve_skill_geometry("Glacial Lance", aoe_mod=1.0)
    rm_geo = sg.resolve_skill_geometry("Rolling Magma", aoe_mod=1.0)
    ob_geo = sg.resolve_skill_geometry("Oil Barrage", aoe_mod=1.0)
    assert sim._skill_coverage_factor(None, 1.0, _stats(use_setup_seconds=0.4, pierce_count=100.0), lance_geo) == sim.PIERCED_IN_A_PACK
    assert sim._skill_coverage_factor(None, 1.0, None, rm_geo) == pytest.approx(sim._burst_reach(rm_geo.radius_m))
    ob_weak_st = _stats(average_damage=2_500.0, effective_dps=5_000.0, speed=2.0)
    ob_off = sim._skill_coverage_factor(None, 1.0, ob_weak_st, ob_geo)
    orig_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda r, c="", *a, **k: r == "pack_reach_per_use" or orig_allowed(r, c, *a, **k),
    )
    assert sim._skill_coverage_factor(None, 1.0, _stats(use_setup_seconds=0.4, pierce_count=100.0), lance_geo) > sim.PIERCED_IN_A_PACK
    assert sim._skill_coverage_factor(None, 1.0, None, rm_geo) > sim._burst_reach(rm_geo.radius_m)
    assert sim._skill_coverage_factor(None, 1.0, ob_weak_st, ob_geo) > ob_off


# ---------------------------------------------------------------------------
# 32. Shield Wall blast shape: Ahn's Citadel/Fortress geometry, wave weights, Kitava hygiene
# ---------------------------------------------------------------------------


def test_shield_wall_blast_shape_geometry_wave_weights_and_kitava_hygiene(gd):
    from poe2_engine import skill_geometry as sg, trainer, tree_optimizer

    base_geo = sg.resolve_skill_geometry("Shield Wall", aoe_mod=1.0)
    pat_base = sg.spatial_pattern(base_geo)
    pat_ahn = sg.spatial_pattern(replace(base_geo, wall_length_m=9.6))
    pat_fort = sg.spatial_pattern(replace(base_geo, wall_length_m=15.0))
    assert pat_base is not None and pat_ahn is not None and pat_fort is not None
    # Ahn's Citadel forms a longitudinal fissure (narrow lateral spread vs base arc); Fortress forms a closed circle.
    max_lat_base = max(abs(y) for _, y, _ in pat_base["segments"])
    max_lat_ahn = max(abs(y) for _, y, _ in pat_ahn["segments"])
    assert max_lat_ahn < 0.1 < max_lat_base
    # Fortress circle spans both +x and -x around the pack centre.
    xs_fort = [x for x, _, _ in pat_fort["segments"]]
    assert max(xs_fort) - min(xs_fort) > 3.5

    # Fallback wall_len must NOT scale linearly by sqrt(aoe_mod) when wall_length_m is omitted:
    # only blast radius scales by sqrt(2) -> 5.21 (< 5.8), NOT wall_len * sqrt(2) * blast * sqrt(2) (~6.36)!
    no_len = replace(base_geo, radius_m=2.0, wall_length_m=None)
    cov_1x = sim._skill_coverage_factor(None, 1.0, None, no_len)
    cov_2x = sim._skill_coverage_factor(None, 2.0, None, no_len)
    assert cov_1x < cov_2x < 5.6

    # _wall_wave_weights generalizes partner_hit_share blending beyond SunderPlayer (e.g. Earthquake)!
    sw_gem = gd.find_gem("Shield Wall")
    w_wall = GroupWitness(1, "Main", "Shield Wall", average_damage=1000.0, speed=1.5)
    w_eq = GroupWitness(2, "Partner", "Earthquake", average_damage=500.0, speed=1.0)
    w_blend = trainer._wall_wave_weights(
        [w_wall, w_eq], "Earthquake", lambda w: sg.resolve_skill_geometry(w.gem_name, aoe_mod=1.0)
    )
    assert w_blend["partner_hit_share"] == pytest.approx(1.0 / 3.0)
    assert w_blend["partner_geometry"].granted_effect_id == "EarthquakePlayer"

    # Kitava Shield Wall tree keywords drop stale AoE/warcry/empowered attacks waste.
    sw_kws = {k for k, _ in tree_optimizer._keywords_for_skill(sw_gem, "One Hand Mace", "life_armour")}
    assert not (sw_kws & {"area of effect", "warcry", "empowered attacks"})

    # Shield Wall is NOT a Slam (must not be seeded with Fist of War II/III!).
    assert "slam" not in {t.lower() for t in sw_gem.tags}

    # conditionShieldWallSlammed requires an active legal slam partner witness (Forge Hammer / disabled slam excluded).
    w_main = GroupWitness(1, "Main", "Shield Wall", speed=1.5, weapon_set=1)
    w_fh = GroupWitness(2, "Partner", "Forge Hammer", speed=1.0, weapon_set=1)
    w_sunder_dis = GroupWitness(2, "Partner", "Sunder", speed=0.0, weapon_set=1)
    w_sunder_ok = GroupWitness(2, "Partner", "Sunder", speed=1.0, weapon_set=1)
    cfg_fh = optimizer.infer_earned_config(
        {}, sw_gem, [], [{"label": "Partner", "enabled": True, "gems": [{"name": "Forge Hammer", "level": 20}]}],
        eval_stats=_stats(), group_witnesses=[w_main, w_fh],
    )
    assert not cfg_fh.get("conditionShieldWallSlammed")
    sun_grps = [{"label": "Partner", "enabled": True, "gems": [{"name": "Sunder", "level": 20}]}]
    cfg_dis = optimizer.infer_earned_config({}, sw_gem, [], sun_grps, eval_stats=_stats(), group_witnesses=[w_main, w_sunder_dis])
    assert not cfg_dis.get("conditionShieldWallSlammed")
    cfg_ok = optimizer.infer_earned_config({}, sw_gem, [], sun_grps, eval_stats=_stats(), group_witnesses=[w_main, w_sunder_ok])
    assert cfg_ok.get("conditionShieldWallSlammed") is True


# ---------------------------------------------------------------------------
# 33. Passive allocation integrity: dropped_nodes & weapon_set_drift_nodes + passiveNodeDigest
# ---------------------------------------------------------------------------


def test_passive_allocation_integrity_detects_dropped_and_weapon_set_drift_nodes(gd):
    from poe2_engine import finalist_qualification

    assert "passiveNodeDigest" in finalist_qualification.STRUCTURE_FIELDS

    # (a) verify_build_spec flags dropped_nodes & weapon_set_drift_nodes even with inspect_roundtrip_xml=False!
    class _FakeWorker:
        def evaluate_spec(self, spec):
            return EvaluationResult(
                ok=True, character_level=90, class_name="Witch", ascendancy_name="",
                main_skill_name="Arc", used_passives=2, used_ascendancy=0,
                stats=_stats(effective_dps=100_000.0, total_dps=100_000.0),
                dropped_nodes=[12345],
                weapon_set_drift_nodes=[67890],
            )

    arc = gd.find_gem("Arc")
    rep = verifier.verify_build_spec(
        _FakeWorker(), gd,
        {"skills": [{"gems": [{"name": "Arc", "level": 20}], "includeInFullDPS": True}], "nodes": [12345, 67890]},
        arc, run_partner_ablation=False, inspect_roundtrip_xml=False,
    )
    assert not rep.valid
    assert any("spec_dropped_nodes" in v for v in rep.hard_violations)
    assert any("spec_weapon_set_drift_nodes" in v for v in rep.hard_violations)

    # (b) Live PoBWorker: evaluate_spec populates dropped_nodes when an unlinked node is requested.
    with closing(PoBWorker()) as w:
        ev = w.evaluate_spec(dict(
            classId=1, ascendancyId=0, level=90, nodes=[10048], items=[],
            skills=[{"gems": [{"name": "Arc", "level": 20}], "includeInFullDPS": True}],
            config={}, mainSocketGroup=1, activeWeaponSet=1,
        ))
        assert ev.ok
        assert 10048 in ev.dropped_nodes


# ---------------------------------------------------------------------------
# 34. Convalescence recharge end: zero official Spirit waste + cooldown pause parity (Py == C)
# ---------------------------------------------------------------------------


def test_convalescence_zero_official_spirit_waste_and_cooldown_pause_parity(gd, monkeypatch):
    from poe2_engine import sim_native, site_exporter

    arc = gd.find_gem("Arc")
    assert optimizer._spirit_gem_zero_official_credit("Convalescence", arc, experimental_search=False) is True
    assert optimizer._spirit_gem_zero_official_credit("Convalescence", arc, experimental_search=True) is False
    chosen = optimizer._pick_spirit_gems(gd, arc, max_spirit=60, defense_profile="ci_es")
    assert all(g.name != "Convalescence" for g in chosen)
    lvl = site_exporter._resolve_early_stage_spirit_fallback(gd, arc, "Wand", 30, 30, "lightning")
    assert lvl is None or lvl.name != "Convalescence"

    # Active ConvalescenceProbe: bit-exact Python == C parity in BOTH official (pause stays full duration)
    # and experimental (early full-ES resumes cooldown) modes across boss & map sims!
    st_conv = _stats(
        effective_dps=320_000.0, total_dps=320_000.0,
        life=1.0, energy_shield=6_500.0, chaos_immune=True,
        es_recharge_rate=2_200.0, es_recharge_delay=2.0,
        phys_max_hit=7_000.0, min_ele_max_hit=22_000.0, fire_max_hit=22_000.0,
        cold_max_hit=22_000.0, lightning_max_hit=22_000.0, chaos_max_hit=1e9,
        active_buffs=["Convalescence"],
    )
    conv = sim.ConvalescenceProbe(
        mana_cost=40.0, cast_rate=2.0, duration=4.0, cooldown=16.0,
        legal_reservation=True, enabled_action=True,
    )
    orig_avail = sim_native.is_available
    orig_allowed = official_credit.allowed

    for exp_early in (False, True):
        monkeypatch.setattr(
            official_credit, "allowed",
            (lambda r, c="", *a, **k: (r == "convalescence_recharge_end" and c == "cooldown_after_early_end") or orig_allowed(r, c, *a, **k))
            if exp_early else orig_allowed,
        )
        monkeypatch.setattr(sim_native, "is_available", lambda: False)
        py_b = sim.simulate_boss_encounter(st_conv, "map_boss_t15", runs=20, seed=7701, main_gem=arc, _convalescence_probe=conv)
        py_m = sim.simulate_map_run(st_conv, main_gem=arc, profile="waystone_t15", runs=10, seed=7702, _convalescence_probe=conv)
        monkeypatch.setattr(sim_native, "is_available", orig_avail)
        assert sim_native.is_available()
        c_b = sim.simulate_boss_encounter(st_conv, "map_boss_t15", runs=20, seed=7701, main_gem=arc, _convalescence_probe=conv)
        c_m = sim.simulate_map_run(st_conv, main_gem=arc, profile="waystone_t15", runs=10, seed=7702, _convalescence_probe=conv)
        assert py_b == c_b
        assert py_m == c_m


# ---------------------------------------------------------------------------
# 35. Eviscerate Frenzy supply: no official Buckler-Parry screening/audit credit + Viridi's Wrath 3-charge floor
# ---------------------------------------------------------------------------


def test_eviscerate_frenzy_supply_no_official_parry_credit_and_viridis_wrath_3_charge_floor(gd, monkeypatch, tmp_path):
    from poe2_engine import audit, charge_cycle

    ev_gem = gd.find_gem("Eviscerate")
    vw_gem = SimpleNamespace(name="Viridi's Wrath", granted_effect_id="ViridisWrathPlayer", description="Requires 3 Frenzy Charges")
    assert charge_cycle.required_frenzy_charges(gd, ev_gem) == 1
    assert charge_cycle.required_frenzy_charges(gd, vw_gem) == 3

    # Viridi's Wrath (3-charge floor): removable_frenzy=2 cannot pay use_cost(min_charges=3), while 3 succeeds!
    src = GroupWitness(2, "Refill", "Engage", speed=2.0, hit_chance=100.0, frenzy_on_parried_consumption=3)
    st_2 = _stats(frenzy_capacity=2, removable_frenzy=2, speed=2.0, mana_cost=20.0)
    st_3 = _stats(frenzy_capacity=3, removable_frenzy=3, speed=2.0, mana_cost=20.0)
    assert charge_cycle.use_cost(st_2, src, 0.0, min_charges=3)[0] == 0
    assert charge_cycle.use_cost(st_3, src, 0.0, min_charges=3)[0] == 1

    # Optimizer must NOT inject useFrenzyCharges=True for Buckler-Parry-only Eviscerate officially!
    cfg = optimizer.infer_earned_config(
        {}, ev_gem, [],
        [{"label": "Combo", "enabled": True, "gems": [{"name": "Engage", "level": 20}]}],
        eval_stats=_stats(can_parry=True, frenzy_capacity=3),
    )
    assert not cfg.get("useFrenzyCharges")

    # Audit flags useFrenzyCharges across all 4 mandatory Frenzy spenders when only Buckler Parry (Engage) is present!
    for skill_name in ("Eviscerate", "Slicing Winds", "Wind Serpent's Fury", "Viridi's Wrath"):
        class _MockW:
            def inspect_xml(self, _xml, _sn=skill_name):
                return {
                    "ok": True, "mainSkillName": _sn, "stats": {"canParry": True},
                    "inspection": {
                        "configInputs": {"useFrenzyCharges": True},
                        "socketGroups": [{"gems": [{"name": _sn}]}, {"gems": [{"name": "Engage"}]}],
                    },
                }

            def close(self):
                pass

        monkeypatch.setattr(audit, "PoBWorker", _MockW)
        res = audit.audit_reference_pob("<PathOfBuilding2></PathOfBuilding2>", cache_dir=tmp_path)
        assert "useFrenzyCharges" in res.potential_padding_flags, skill_name


# ---------------------------------------------------------------------------
# 36. Poison top rolls: fake-hit poison parity covered in Rust poe2_calcs & status kept unverified
# ---------------------------------------------------------------------------


def test_poison_top_rolls_registry_status_and_accel_loaded():
    from poe2_engine import mechanic_primitives, native_accel

    reg = mechanic_primitives.load_verified_interactions()
    assert reg.get("poison_top_rolls").status == "unverified_hypothesis"
    assert native_accel.is_available()


# ---------------------------------------------------------------------------
# 37. Corpse skills need corpses: 6 new skills, Profane Ritual + Sacrifice guard, Decompose, Unearth
# ---------------------------------------------------------------------------


def test_corpse_skills_need_corpses_six_new_skills_sacrifice_guard_and_no_unearth(gd):
    # (a) All 6 missing 1.0.1 corpse skills + zero-charge Raise Zombie return requires_corpse == True!
    for ge_id in (
        "BitterDeadPlayer",
        "CorpsewadeCorpseCloudPlayer",
        "TriggeredXibaquasRendingPlayer",
        "TriggeredFieryDeathPlayer",
        "InfernalCryCorpseExplosionPlayer",
        "TriggeredInfernalEmpowermentExplosionPlayer",
        "RaiseZombiePlayer",
    ):
        fake = SimpleNamespace(name=ge_id, granted_effect_id=ge_id)
        assert rotation_optimizer.requires_corpse(fake) is True, ge_id
    assert rotation_optimizer.requires_corpse(SimpleNamespace(name="Raise Zombie", granted_effect_id="RaiseZombiePlayer"), has_power_charge_supply=True) is False

    # (b) verifier must NOT grant usePowerCharges=True for Profane Ritual + Sacrifice (without minions) or Power Siphon + Sacrifice!
    arc = gd.find_gem("Arc")
    for pair in (["Profane Ritual", "Sacrifice"], ["Power Siphon", "Sacrifice"]):
        util = [{"enabled": True, "gems": [{"name": n, "level": 20} for n in pair]}]
        cfg, _ = verifier.witness_earned_config({}, arc, [], util, _stats(), game_data=gd)
        assert not cfg.get("usePowerCharges"), pair

    # (c) Decompose is NOT a lone-boss Chaos DoT opener for Dark Effigy!
    de_gem = gd.find_gem("Dark Effigy")
    cfg_de, _ = verifier.witness_earned_config(
        {}, de_gem, [],
        [{"enabled": True, "gems": [{"name": "Decompose", "level": 20}]}],
        _stats(poison_chance=100.0, speed=3.0), game_data=gd,
    )
    assert not cfg_de.get("conditionEnemyPoisoned")

    # (d) scoring.py no longer grants stale PoE1 Unearth-for-Detonate-Dead boss credit (returns 0.0).
    dd_gem = gd.find_gem("Detonate Dead")
    assert scoring.realized_cycle_dps_multiplier(dd_gem, 2.0) == 0.0


# ---------------------------------------------------------------------------
# 38. Eldritch Empowerment sacrifice: triggered-spell gate, Event Horizon split, Rare empty-ES Py == C parity
# ---------------------------------------------------------------------------


def test_eldritch_empowerment_triggered_gate_event_horizon_split_and_rare_parity(gd, monkeypatch):
    from poe2_engine import boss_states, sim_native

    # (a) boss_states grants eldritchEmpowermentSacrifice ONLY to self-cast player Spells!
    st_ee = _stats(allocated_asc_notables=["Eldritch Empowerment"], energy_shield=3000.0)
    w_spell = GroupWitness(1, "Main", "Arc", speed=2.0)
    w_meta = GroupWitness(1, "Main", "Cast on Critical", speed=2.0, is_meta=True)
    cfg_spell: dict[str, Any] = {}
    boss_states.boss_states(cfg_spell, gd.find_gem("Arc"), st_ee, [w_spell], 2.0)
    assert cfg_spell.get("eldritchEmpowermentSacrifice") is True

    cfg_atk: dict[str, Any] = {}
    boss_states.boss_states(cfg_atk, gd.find_gem("Ice Shot"), st_ee, [GroupWitness(1, "Main", "Ice Shot", speed=2.0)], 2.0)
    assert not cfg_atk.get("eldritchEmpowermentSacrifice")

    cfg_tot: dict[str, Any] = {}
    boss_states.boss_states(cfg_tot, gd.find_gem("Spell Totem"), st_ee, [GroupWitness(1, "Main", "Spell Totem", speed=2.0)], 2.0)
    assert not cfg_tot.get("eldritchEmpowermentSacrifice")

    cfg_trig: dict[str, Any] = {}
    boss_states.boss_states(cfg_trig, gd.find_gem("Arc"), st_ee, [w_meta], 2.0)
    assert not cfg_trig.get("eldritchEmpowermentSacrifice")

    cfg_trig_flag: dict[str, Any] = {}
    boss_states.boss_states(cfg_trig_flag, gd.find_gem("Arc"), replace(st_ee, skill_flags={"spell": True, "triggered": True}), [w_spell], 2.0)
    assert not cfg_trig_flag.get("eldritchEmpowermentSacrifice")

    # (b) Event Horizon (es_lost_pct_on_use) stays in es_loss_per_sec, NOT es_sacrifice_per_sec!
    st_eh = _stats(energy_shield=2000.0, es_lost_pct_on_use=3.0, es_sacrifice_pct_on_cast=0.0, skill_flags={"spell": True})
    assert st_eh.es_sacrifice_per_sec(2.0) == 0.0
    assert st_eh.es_loss_per_sec(2.0) == pytest.approx(120.0)

    # (c) Map Rare empty-ES discount + Boss es_loss_ps: bit-exact Python == C parity!
    st_lich = _stats(
        effective_dps=380_000.0, total_dps=380_000.0,
        life=3_200.0, energy_shield=2_000.0, es_recharge_rate=500.0, es_recharge_delay=4.0,
        es_sacrifice_pct_on_cast=5.0, es_sacrifice_more=30.0, es_lost_pct_on_use=3.0,
        skill_flags={"spell": True},
        phys_max_hit=7_500.0, min_ele_max_hit=22_000.0, fire_max_hit=22_000.0,
        cold_max_hit=22_000.0, lightning_max_hit=22_000.0, chaos_max_hit=7_500.0,
    )
    arc = gd.find_gem("Arc")
    orig_avail = sim_native.is_available
    monkeypatch.setattr(sim_native, "is_available", lambda: False)
    py_b = sim.simulate_boss_encounter(st_lich, "map_boss_t15", runs=20, seed=8801, main_gem=arc)
    py_m = sim.simulate_map_run(st_lich, main_gem=arc, profile="waystone_t15", runs=10, seed=8802)
    py_s = sim.simulate_map_suite(st_lich, main_gem=arc, profile="waystone_t15_juiced", runs=14, seed=8803)
    monkeypatch.setattr(sim_native, "is_available", orig_avail)
    assert sim_native.is_available()
    assert py_b == sim.simulate_boss_encounter(st_lich, "map_boss_t15", runs=20, seed=8801, main_gem=arc)
    assert py_m == sim.simulate_map_run(st_lich, main_gem=arc, profile="waystone_t15", runs=10, seed=8802)
    assert py_s == sim.simulate_map_suite(st_lich, main_gem=arc, profile="waystone_t15_juiced", runs=14, seed=8803)


# ---------------------------------------------------------------------------
# 39. Recovery flask charge income: Alchemist's Boon zero waste, fractional floor & unscaled instant Py == C
# ---------------------------------------------------------------------------


def test_recovery_flask_charge_income_boon_gate_fractional_floor_and_unscaled_instant_parity(gd, monkeypatch):
    from poe2_engine import sim_native

    arc = gd.find_gem("Arc")
    assert optimizer._spirit_gem_zero_official_credit("Alchemist's Boon", arc, experimental_search=False) is True
    assert optimizer._spirit_gem_zero_official_credit("Alchemist's Boon", arc, experimental_search=True) is False

    # Instant Life Flask recovery is NOT scaled by recovery_mult (0.50), and fractional charges floor officially!
    st_fl = _stats(
        effective_dps=320_000.0, total_dps=320_000.0,
        life=3_000.0, energy_shield=0.0,
        phys_max_hit=5_200.0, min_ele_max_hit=15_000.0, fire_max_hit=15_000.0,
        cold_max_hit=15_000.0, lightning_max_hit=15_000.0, chaos_max_hit=5_200.0,
        recovery_flasks={
            "life": {"capacity": 60.0, "cost": 15.0, "duration": 3.0, "amount": 1600.0, "gain": 0.4, "instant": 0.5, "regen": 0.0, "lasts": False},
            "mana": {"capacity": 60.0, "cost": 15.0, "duration": 3.0, "amount": 600.0, "gain": 0.4, "instant": 0.25, "regen": 0.0, "lasts": False},
        },
    )
    orig_avail = sim_native.is_available
    orig_allowed = official_credit.allowed
    for carry_frac in (False, True):
        monkeypatch.setattr(
            official_credit, "allowed",
            (lambda r, c="", *a, **k: (r == "recovery_flask_charge_income" and c == "fractions_and_reduced_gain") or orig_allowed(r, c, *a, **k))
            if carry_frac else orig_allowed,
        )
        monkeypatch.setattr(sim_native, "is_available", lambda: False)
        py_b = sim.simulate_boss_encounter(st_fl, "map_boss_t15", runs=20, seed=9901, main_gem=arc, recovery_mult=0.50)
        py_m = sim.simulate_map_run(st_fl, main_gem=arc, profile="waystone_t15", runs=10, seed=9902)
        monkeypatch.setattr(sim_native, "is_available", orig_avail)
        assert sim_native.is_available()
        assert py_b == sim.simulate_boss_encounter(st_fl, "map_boss_t15", runs=20, seed=9901, main_gem=arc, recovery_mult=0.50)
        assert py_m == sim.simulate_map_run(st_fl, main_gem=arc, profile="waystone_t15", runs=10, seed=9902)


# ---------------------------------------------------------------------------
# 40. Oil Barrage empowered supply: no multiplierChannelling=3, no Lingering Illusion / Profane Ritual waste
# ---------------------------------------------------------------------------


def test_oil_barrage_no_channelling_mult_no_lingering_illusion_or_profane_ritual_waste(gd):
    ob_gem = gd.find_gem("Oil Barrage")
    assert optimizer._spirit_gem_zero_official_credit("Lingering Illusion", ob_gem, experimental_search=False) is True
    assert optimizer._spirit_gem_zero_official_credit("Lingering Illusion", ob_gem, experimental_search=True) is False
    chosen = optimizer._pick_spirit_gems(gd, ob_gem, max_spirit=60, defense_profile="life_evasion")
    assert all(g.name != "Lingering Illusion" for g in chosen)

    # Screening config must NOT inject multiplierChannelling=3 on base Oil Barrage!
    cfg = optimizer.infer_earned_config({}, ob_gem, [], [], eval_stats=_stats())
    assert "multiplierChannelling" not in cfg

    # Utility group picker must NOT auto-attach Profane Ritual onto Oil Barrage officially!
    utils = optimizer._pick_utility_skill_groups(gd, ob_gem, one_button=False, spirit_gems=[])
    assert all(
        g.get("name", "").lower() != "profane ritual"
        for grp in utils
        for g in grp.get("gems", [])
    )


# ---------------------------------------------------------------------------
# 41. Arbiter repeat contact timing: BEAM.fire de-mitigated (3838 -> 15352)
# ---------------------------------------------------------------------------


def test_arbiter_beam_fire_demitigated_raw_damage():
    from poe2_engine import pinnacle

    assert pinnacle.BEAM.fire == 15352
    prof = pinnacle.arbiter_profile()
    beam_hits = [
        h for a in prof["attacks"] if a.get("opens") for h in a["hits"]
    ]
    assert any(h["fire"] == 15352 for h in beam_hits)


# ===========================================================================
# Commit 5 (Audit Waves J & K — 12+1 Rules) Regression Tests
# ===========================================================================


# ---------------------------------------------------------------------------
# 42. Mana Tempest (`mana_tempest_step_out`): Official 0% credit & real drain/cast overhead when allowed
# ---------------------------------------------------------------------------


def test_v339_c5_mana_tempest_official_zero_credit_and_experimental_drain(gd, pob_worker, monkeypatch):
    from poe2_engine import official_credit
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle, utility_upkeep

    spark = gd.find_gem("Spark")
    # 1. Official mode: never auto-socket Empower (Mana Tempest)
    u_off = optimizer._pick_utility_skill_groups(gd, spark, 20, 20, weapon_type="Wand")
    assert not any("Mana Tempest" in g["label"] for g in u_off)

    # 2. Official mode: PoBWorker grants 0% extra Lightning from Mana Tempest AND Mana Battery
    def _eval_arc(*extra_groups):
        spec = {
            "classId": 1, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "config": {},
            "mainSocketGroup": 1,
            "skills": [
                {"gems": [{"name": "Arc", "level": 20, "quality": 0}], "includeInFullDPS": True},
                *extra_groups,
            ],
        }
        return pob_worker.evaluate_spec(spec)

    base_ev = _eval_arc()
    mt_off = _eval_arc({"gems": [{"name": "Mana Tempest", "level": 20, "quality": 0}]})
    mb_off = _eval_arc({"gems": [{"name": "Mana Battery", "level": 20, "quality": 0}]})
    assert base_ev.ok and mt_off.ok and mb_off.ok
    assert mt_off.stats.average_damage == pytest.approx(base_ev.stats.average_damage, rel=1e-4)
    assert mb_off.stats.average_damage == pytest.approx(base_ev.stats.average_damage, rel=1e-4)

    # 3. Official mode: utility_upkeep bills 0.0 for silenced Mana Tempest
    st = _stats(mana=2000.0, mana_cost=100.0, speed=3.0, mana_regen=500.0, effective_dps=200_000.0)
    gw_main = GroupWitness(index=1, label="Main Skill", gem_name="Spark", mana_cost=100.0, speed=3.0, own_dps=200_000.0)
    gw_mt = GroupWitness(index=2, label="Empower (Mana Tempest)", gem_name="Mana Tempest", speed=1.0 / 0.60, duration=2.0, cooldown=1.0)
    assert utility_upkeep([gw_main, gw_mt], stats=st) == 0.0

    # 4. Experimental (`mana_tempest_step_out` allowed): 75% (div=4/3) applies identically to Mana Tempest & Mana Battery,
    #    real 1%/s + 30% escalating drain is billed, and real 0.60/4.0 = 15% cast overhead is billed (not 4.8%)!
    orig_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda r, p="", *a, **k: True if r == "mana_tempest_step_out" else orig_allowed(r, p, *a, **k),
    )
    u_exp = optimizer._pick_utility_skill_groups(gd, spark, 20, 20, weapon_type="Wand")
    assert any("Mana Tempest" in g["label"] for g in u_exp)

    mt_exp = _eval_arc({"gems": [{"name": "Mana Tempest", "level": 20, "quality": 0}]})
    mb_exp = _eval_arc({"gems": [{"name": "Mana Battery", "level": 20, "quality": 0}]})
    assert mt_exp.stats.average_damage > base_ev.stats.average_damage * 1.45
    assert mb_exp.stats.average_damage == pytest.approx(mt_exp.stats.average_damage, rel=0.02)

    # Drain = (0.01 * 2000 + 0.30 * 300) / 4.0 = (20 + 90) / 4.0 = 27.5 Mana/s!
    upkeep_exp = utility_upkeep([gw_main, gw_mt], stats=st)
    assert upkeep_exp == pytest.approx(27.5, rel=1e-4)
    paid_exp = evaluate_paid_boss_cycle(spark, [], st, [gw_main, gw_mt], game_data=gd)
    assert paid_exp.utility_overhead_frac == pytest.approx(0.15, abs=0.005)


# ---------------------------------------------------------------------------
# 43. Hosted Mark activation buff (`hosted_mark_activation_buff`): gate hosted Freezing/Voltaic, Pounce, release speed
# ---------------------------------------------------------------------------


def test_v339_c5_hosted_mark_official_gate_and_pounce_sniper_states(gd, monkeypatch):
    from poe2_engine import official_credit
    from poe2_engine.mark_search import _find_sniper_mark_gem
    from poe2_engine.site_mechanics import apply_variant_mechanics

    # 1. has_manual_recent_mark rejects Pounce, Hand of Chayula, and Called Shots
    for host in ("Pounce", "Hand of Chayula", "Called Shots"):
        u = [{"enabled": True, "gems": [{"name": host, "enabled": True}, {"name": "Freezing Mark", "enabled": True}]}]
        assert verifier.has_manual_recent_mark(u, game_data=gd) is False

    # 2. _find_sniper_mark_gem finds Sniper's Mark inside Pounce as well as Hand of Chayula & Called Shots
    for host in ("Pounce", "Hand of Chayula", "Called Shots"):
        grp, gm = _find_sniper_mark_gem([
            {"enabled": True, "gems": [{"name": "Ice Strike", "enabled": True}]},
            {"enabled": True, "gems": [{"name": host, "enabled": True}, {"name": "Sniper's Mark", "enabled": True}]},
        ])
        assert grp is not None and gm is not None and gm["name"] == "Sniper's Mark"

    # 3. Official mode: restore_earned_mark_buffs MUST NOT re-enable hosted Freezing/Voltaic Mark inside meta/Pounce hosts,
    #    while manual standalone Freezing Mark with >=70% buildup/10s IS restored!
    fb_dc = verifier.FreezeDutyCycle(can_freeze_pinnacle=True, is_consume_payoff=False, primer_buildup_rate_pct_per_sec=12.0)
    neutral_hosted = EvaluationResult(
        True, 95, "Ranger", "Deadeye", "Ice Shot", 0, 0,
        stats=_stats(speed=3.0, electrocute_buildup_avg=10.0),
        group_witnesses=[
            GroupWitness(index=1, label="Main", gem_name="Ice Shot", speed=3.0, electrocute_buildup_per_use=10.0),
            GroupWitness(index=2, label="Called Shots", gem_name="Called Shots", is_meta=True, gems=["Called Shots", "Freezing Mark"]),
            GroupWitness(index=3, label="Pounce", gem_name="Pounce", is_meta=False, gems=["Pounce", "Voltaic Mark"]),
        ],
    )
    m_fz = {"name": "Freezing Mark", "enableGlobal1": False}
    m_vm = {"name": "Voltaic Mark", "enableGlobal1": False}
    verifier.restore_earned_mark_buffs([m_fz, m_vm], fb_dc, neutral_hosted, one_button=False)
    assert m_fz["enableGlobal1"] is False and m_vm["enableGlobal1"] is False

    # Manual standalone Freezing Mark IS restored when earned
    neutral_manual = EvaluationResult(
        True, 95, "Ranger", "Deadeye", "Ice Shot", 0, 0,
        stats=_stats(speed=3.0),
        group_witnesses=[
            GroupWitness(index=1, label="Main", gem_name="Ice Shot", speed=3.0),
            GroupWitness(index=2, label="Mark", gem_name="Freezing Mark", is_mark=True, gems=["Freezing Mark"]),
        ],
    )
    m_manual = {"name": "Freezing Mark", "enableGlobal1": False}
    verifier.restore_earned_mark_buffs([m_manual], fb_dc, neutral_manual, one_button=False)
    assert m_manual["enableGlobal1"] is True

    # Experimental (`hosted_mark_activation_buff` allowed): hosted Marks DO restore when earned
    orig_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda r, p="", *a, **k: True if r == "hosted_mark_activation_buff" else orig_allowed(r, p, *a, **k),
    )
    verifier.restore_earned_mark_buffs([m_fz, m_vm], fb_dc, neutral_hosted, one_button=False)
    assert m_fz["enableGlobal1"] is True and m_vm["enableGlobal1"] is True

    # 4. _activation_rates uses release_period (NOT 10x raw stage speed) for Flameblast
    fb_gem = gd.find_gem("Flameblast")
    gw_fb = GroupWitness(index=1, label="Main", gem_name="Flameblast", speed=4.0, max_stages=10, electrocute_buildup_per_use=10.0)
    rates = verifier._activation_rates(
        _stats(speed=4.0, electrocute_buildup_avg=10.0), [gw_fb],
        verifier.FreezeDutyCycle(can_freeze_pinnacle=False, is_consume_payoff=False, primer_buildup_rate_pct_per_sec=0.0),
        main_gem=fb_gem,
    )
    # 10 stages / 4.0 + 0.60s release = 3.10s -> 10.0 / 3.10 = 3.226%/s (NOT 40.0%/s!)
    assert rates["voltaic mark"] == pytest.approx(10.0 / 3.10, rel=1e-2)

    # 5. site_mechanics inspects hosted gems (gems[1]), not just gems[0]
    variant = {
        "mechanicEvidence": {"suppressedMarks": ["Freezing Mark"], "freeze": False},
        "skillGroups": [
            {"gems": [{"n": "Ice Shot"}]},
            {"gems": [{"n": "Called Shots"}, {"n": "Freezing Mark"}], "bossSetup": True},
        ],
    }
    apply_variant_mechanics(variant, [], "Ice Shot", "", "freeze")
    assert variant["skillGroups"][1]["bossSetup"] is False


# ---------------------------------------------------------------------------
# 44. Flameblast (`flameblast_release_time`): Ignite pack _use_seconds, no Burgeon screening=3, 0.49s floor
# ---------------------------------------------------------------------------


def test_v339_c5_flameblast_pack_use_seconds_burgeon_and_min_channel_floor(gd):
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.scoring import realized_cycle_dps_multiplier

    fb_gem = gd.find_gem("Flameblast")
    # 1. Ignite Flameblast pack `_use_seconds` must preserve full 0.60s release lock (2.60s, NOT 2.07s!)
    st_ign = _stats(effective_dps=100_000.0, total_dot_dps=85_000.0, ignite_dps=85_000.0, speed=5.0)
    opt = sim.PackClearOption(mode="main", gem=fb_gem, stats=st_ign)
    prepared = sim._prepare_clear_option(opt)
    use_s = prepared[5]
    assert use_s == pytest.approx(2.60, abs=0.02), f"Ignite Flameblast pack use_s must keep 0.60s lock, got {use_s}"

    # 2. scoring.realized_cycle_dps_multiplier clamps chan_s >= 0.49s at extreme cast speed
    #    At spd=40/s: 10/40 = 0.25s, clamped to 0.49s -> rate = 0.49 / (0.49 + 0.60) = 0.4495 (NOT 0.25/0.85 = 0.294!)
    mult_fast = realized_cycle_dps_multiplier(fb_gem, 40.0, 0.0)
    assert mult_fast == pytest.approx(0.49 / 1.09, abs=1e-4)

    # 3. _build_spec_dict must NOT blindly inject multiplierChannelling=3 on Flameblast during support screening
    witch = gd.find_class("Witch")
    lich = gd.find_ascendancy(witch, "Lich")
    gear = synthesize_gear_plan(gd, fb_gem, tier_name="endgame", char_level=95, ascendancy_name="Lich")
    burgeon = gd.gems_by_name.get("Burgeon II") or gd.gems_by_name.get("Burgeon I")
    sups = [burgeon] if burgeon else []
    spec = optimizer._build_spec_dict(witch, lich, 95, fb_gem, sups, [], gear, [], {}, 20, 20, dict(HONEST_BOSS_CONFIG), game_data=gd)
    assert "multiplierChannelling" not in spec["config"]


# ---------------------------------------------------------------------------
# 45. Elemental Storm (`elemental_storm_trigger_budget`): excluded from Official boss_witnesses
# ---------------------------------------------------------------------------


def test_v339_c5_elemental_storm_excluded_from_official_boss_witnesses(gd, monkeypatch):
    from poe2_engine import official_credit
    from poe2_engine.config import HONEST_BOSS_CONFIG

    spark = gd.find_gem("Spark")
    gw_main = GroupWitness(index=1, label="Main", gem_name="Spark", speed=2.0, shock_chance=0.0, chill_chance=0.0)
    gw_storm = GroupWitness(
        index=2, label="Ascendancy (Elemental Storm)", gem_name="Elemental Storm",
        granted_effect_id="ElementalStormPlayer", stat_set=3, speed=4.0,
        shock_chance=100.0, chill_chance=100.0, ignite_chance=100.0, freeze_buildup_per_use=50.0,
    )
    # Official mode: Elemental Storm is stripped from boss_witnesses -> zero unearned Shock/Chill/Ignite/Freeze!
    bw_off = verifier.boss_witnesses([gw_main, gw_storm], one_button=False)
    assert all(w.gem_name != "Elemental Storm" for w in bw_off)
    cfg_off, _ = verifier.witness_earned_config(
        dict(HONEST_BOSS_CONFIG), spark, [], [], _stats(speed=2.0, shock_chance=0.0, ignite_chance=0.0),
        group_witnesses=[gw_main, gw_storm], game_data=gd,
    )
    assert not cfg_off.get("conditionEnemyShocked")
    assert not cfg_off.get("conditionEnemyChilled")
    assert not cfg_off.get("conditionEnemyIgnited")

    # Experimental (`elemental_storm_trigger_budget` allowed): kept in boss_witnesses
    orig_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda r, p="", *a, **k: True if r == "elemental_storm_trigger_budget" else orig_allowed(r, p, *a, **k),
    )
    bw_exp = verifier.boss_witnesses([gw_main, gw_storm], one_button=False)
    assert any(w.gem_name == "Elemental Storm" for w in bw_exp)


# ---------------------------------------------------------------------------
# 46. Item-granted main skill (`item_granted_main_skill`): Official gate, statSet=2 block, & general from_item check
# ---------------------------------------------------------------------------


def test_v339_c5_item_granted_main_skill_official_gate_and_statset2_block(gd, pob_worker):
    import copy as _copy
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.economy import EconomySnapshot
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.research_search import experiment
    from poe2_engine.trainer import _apply_saved_uniques, _resolve_blueprint_uniques

    ttr = gd.find_gem("Tear Through Reality")
    cls = gd.find_class("Monk")
    asc = gd.find_ascendancy(cls, "Acolyte of Chayula")
    econ = EconomySnapshot(league="Test", fetched_at=0.0, unique_prices_divine={"Benevolence": 3.0})
    rare_g = synthesize_gear_plan(gd, ttr, tier_name="endgame", char_level=95, economy=econ,
                                  ascendancy_name="Acolyte of Chayula", weapon_type_override="One Hand Sword")
    uniques, _, _ = _resolve_blueprint_uniques(gd, econ, ["Benevolence"])
    benev_gear = _apply_saved_uniques(gd, rare_g, uniques, main_skill="Tear Through Reality", tier_name="endgame")

    # Build spec with Benevolence equipped
    with experiment({"item_granted_main_skill"}):
        spec = optimizer._build_spec_dict(cls, asc, 95, ttr, [], [], benev_gear, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)

    # 1. Official mode (rule closed): imported Tear Through Reality MUST be hard-rejected!
    rep_off = verifier.verify_build_spec(pob_worker, gd, spec, ttr, tier=BUDGET_TIERS["endgame"])
    assert not rep_off.valid
    assert "unverified_item_granted_main_skill:Tear Through Reality" in rep_off.hard_violations

    # 2. Even with rule open, statSet=2 (Ready Stance Tear 885%) MUST be hard-rejected!
    spec_ss2 = _copy.deepcopy(spec)
    spec_ss2["skills"][0]["gems"][0]["statSet"] = 2
    with experiment({"item_granted_main_skill"}):
        rep_ss2 = verifier.verify_build_spec(pob_worker, gd, spec_ss2, ttr, tier=BUDGET_TIERS["endgame"])
    assert not rep_ss2.valid
    assert "unverified_stat_set:Tear Through Reality:2" in rep_ss2.hard_violations

    # 3. Non-whitelisted `from_item` skill (Siege of Sands) without its granting item is rejected!
    siege = gd.gems_by_name.get("Siege of Sands")
    if siege is not None and siege.from_item:
        spec_siege = optimizer._build_spec_dict(cls, asc, 95, siege, [], [], rare_g, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)
        spec_siege["skills"][0]["enabled"] = True
        rep_siege = verifier.verify_build_spec(pob_worker, gd, spec_siege, siege, tier=BUDGET_TIERS["endgame"])
        assert f"main_skill_without_its_item:{siege.name}" in rep_siege.hard_violations


# ---------------------------------------------------------------------------
# 47. Comet charged payoffs (`comet_charged_payoffs`): takes_found_power, Price of Power, & ungated usePowerCharges
# ---------------------------------------------------------------------------


def test_v339_c5_comet_charged_payoffs_price_of_power_and_power_gate(gd, monkeypatch):
    from poe2_engine import official_credit
    from poe2_engine.charge_cycle import takes_found_power
    from poe2_engine.config import HONEST_BOSS_CONFIG

    comet = gd.find_gem("Comet")
    st_plain = _stats(speed=1.5, skill_flags={"spell": True})
    st_pop = _stats(speed=1.5, skill_flags={"spell": True}, allocated_asc_notables=["Price of Power"])
    st_sk = _stats(speed=1.5, skill_flags={"spell": True}, allocated_asc_notables=["Steward of Kulemak"])

    # 1. takes_found_power detects Price of Power, Steward of Kulemak, Spell Totem, Flame Breath, Charge Regulation, Potential
    assert takes_found_power(gd, comet, [], st_plain, ()) is False
    assert takes_found_power(gd, comet, [], st_pop, ()) is True
    assert takes_found_power(gd, comet, [], st_sk, ()) is True
    assert takes_found_power(gd, comet, [], st_plain, ("charge regulation",)) is True
    assert takes_found_power(gd, comet, ["Potential"], st_plain, ()) is True
    for nm in ("Spell Totem", "Flame Breath", "Pinnacle of Power", "Hollow Form", "Falling Thunder", "Oil Barrage"):
        g = gd.gems_by_name.get(nm)
        if g is not None:
            assert takes_found_power(gd, g, [], _stats(), ()) is True, nm

    # 2. Official mode: verifier & optimizer MUST NOT grant usePowerCharges from Lingering Illusion / Siphoning Strike / Ailith's Chimes
    util_li = [{"label": "Lingering Illusion", "enabled": True, "gems": [{"name": "Lingering Illusion"}]}]
    util_ss = [{"label": "Siphoning", "enabled": True, "gems": [{"name": "Siphoning Strike"}]}]
    cfg_v_li, _ = verifier.witness_earned_config(dict(HONEST_BOSS_CONFIG), comet, [], util_li, st_pop, game_data=gd)
    cfg_o_li = optimizer.infer_earned_config(dict(HONEST_BOSS_CONFIG), comet, [], util_li, eval_stats=st_pop)
    cfg_v_ss, _ = verifier.witness_earned_config(dict(HONEST_BOSS_CONFIG), comet, [], util_ss, _stats(shock_chance=100.0, speed=3.0), game_data=gd)
    assert not cfg_v_li.get("usePowerCharges")
    assert not cfg_o_li.get("usePowerCharges")
    assert not cfg_v_ss.get("usePowerCharges")

    # 3. Even when `comet_charged_payoffs` IS allowed experimentally, Lich `Price of Power` MUST STILL NOT get permanent usePowerCharges!
    orig_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda r, p="", *a, **k: True if r == "comet_charged_payoffs" else orig_allowed(r, p, *a, **k),
    )
    cfg_v_pop_exp, _ = verifier.witness_earned_config(dict(HONEST_BOSS_CONFIG), comet, [], util_li, st_pop, game_data=gd)
    cfg_v_plain_exp, _ = verifier.witness_earned_config(dict(HONEST_BOSS_CONFIG), comet, [], util_li, st_plain, game_data=gd)
    assert not cfg_v_pop_exp.get("usePowerCharges"), "Price of Power consumes a Power Charge on every cast"
    assert cfg_v_plain_exp.get("usePowerCharges") is True, "Positive control: non-consuming build earns Power Charges when allowed"


# ---------------------------------------------------------------------------
# 48. Repeat immobilisation (`comet_repeat_immobilisation`): buildup-only CC, working_share OOM scaling, & HeavyStun export
# ---------------------------------------------------------------------------


def test_v339_c5_comet_repeat_immobilisation_buildup_and_oom_cc_parity(gd, pob_worker, monkeypatch):
    from poe2_engine import sim_native
    from poe2_engine.config import HONEST_BOSS_CONFIG

    comet = gd.find_gem("Comet")
    sunder = gd.find_gem("Sunder")

    # 1. Tag-only Cold (0 freeze buildup), Slam (0 heavy stun buildup), & CannotStun/CannotElectrocute earn ZERO CC!
    st_zero_cold = _stats(cold_dps=100_000.0, effective_dps=100_000.0, freeze_buildup_avg=0.0, freeze_chance=0.0)
    st_zero_slam = _stats(physical_dps=100_000.0, effective_dps=100_000.0, heavy_stun_buildup_avg=0.0)
    st_no_stun = _stats(physical_dps=100_000.0, effective_dps=100_000.0, heavy_stun_buildup_avg=50.0, cannot_stun=True)
    st_no_elec = _stats(lightning_dps=100_000.0, effective_dps=100_000.0, electrocute_buildup_avg=50.0, cannot_electrocute=True)
    st_real_stun = _stats(physical_dps=100_000.0, effective_dps=100_000.0, heavy_stun_buildup_avg=40.0)
    st_real_fz = _stats(cold_dps=100_000.0, effective_dps=100_000.0, freeze_buildup_avg=35.0, freeze_chance=35.0)

    assert sim.frozen_shares(st_zero_cold, {"cold", "spell"}) == (0.0, 0.0)
    assert sim._compute_exposure_profile(st_zero_cold, comet, 4.0)["cc_pack_frac"] == 0.0
    assert sim._compute_exposure_profile(st_zero_slam, sunder, 4.0)["cc_pack_frac"] == 0.0
    assert sim._compute_exposure_profile(st_no_stun, sunder, 4.0)["cc_pack_frac"] == 0.0
    assert sim._compute_exposure_profile(st_no_elec, comet, 4.0)["cc_pack_frac"] == 0.0
    assert sim._compute_exposure_profile(st_real_stun, sunder, 4.0)["cc_pack_frac"] == pytest.approx(0.40)
    assert sim._compute_exposure_profile(st_real_fz, comet, 4.0)["cc_pack_frac"] > 0.50

    def _prep_boss(st_obj, gem_obj):
        return sim._PreparedBossSetup(st_obj, gem_obj, 1.0, "softcore", False, "competent", None, None, None)

    prep_zero_cold = _prep_boss(st_zero_cold, comet)
    prep_zero_slam = _prep_boss(st_zero_slam, sunder)
    prep_no_stun = _prep_boss(st_no_stun, sunder)
    prep_real_stun = _prep_boss(st_real_stun, sunder)
    assert prep_zero_cold.cc_rate_per_s == 0.0
    assert prep_zero_slam.cc_rate_per_s == 0.0
    assert prep_no_stun.cc_rate_per_s == 0.0
    assert prep_real_stun.cc_rate_per_s == pytest.approx(0.060)

    # 2. Bit-exact Python == C parity with working_share-scaled boss CC (including OOM / low-mana throttle!)
    st_oom_fz = _stats(
        life=3500.0, energy_shield=1500.0, mana=200.0, mana_unreserved=200.0, mana_regen=10.0,
        mana_cost=180.0, speed=2.0, effective_dps=300_000.0, cold_dps=300_000.0,
        freeze_buildup_avg=40.0, freeze_chance=40.0,
    )
    orig_avail = sim_native.is_available
    monkeypatch.setattr(sim_native, "is_available", lambda: False)
    py_res = sim.simulate_boss_encounter(st_oom_fz, "map_boss_t15", runs=30, seed=7701, main_gem=comet)
    monkeypatch.setattr(sim_native, "is_available", orig_avail)
    assert sim_native.is_available()
    c_res = sim.simulate_boss_encounter(st_oom_fz, "map_boss_t15", runs=30, seed=7701, main_gem=comet)
    assert py_res == c_res

    # 3. Live PoBWorker exports heavyStunBuildupAvg > 0 on a physical Slam with a 2H Mace
    mace = "Rarity: NORMAL\nTwo Hand Mace\nSmithing Hammer\nQuality: 20\nPhysical Damage: 250-450\n"
    ev_slam = pob_worker.evaluate_spec({
        "classId": 4, "ascendancyId": 0, "level": 90, "nodes": [],
        "items": [{"slot": "Weapon 1", "raw": mace}], "config": dict(HONEST_BOSS_CONFIG),
        "mainSocketGroup": 1, "includeGroupWitness": True,
        "skills": [{"gems": [{"name": "Sunder", "level": 20, "quality": 0}], "includeInFullDPS": True}],
    })
    assert ev_slam.ok and ev_slam.stats.heavy_stun_buildup_avg > 0.0
    assert ev_slam.group_witnesses and ev_slam.group_witnesses[0].heavy_stun_buildup_avg > 0.0


# ---------------------------------------------------------------------------
# 49. Simultaneous buffs & Ice Bite (`comet_simultaneous_buffs` & `ice_bite_linked_freeze_buff`)
# ---------------------------------------------------------------------------


def test_v339_c5_ice_bite_official_zero_credit_and_frozen_recently_decoupled(gd, pob_worker, monkeypatch):
    from poe2_engine import official_credit
    from poe2_engine.config import HONEST_BOSS_CONFIG

    comet = gd.find_gem("Comet")
    bf_sup = gd.find_gem("Biting Frost II")
    # 1. Freeze-consuming payoff (Comet + Biting Frost at 10%/s primer -> ~18% uptime):
    #    conditionEnemyFrozen=True for the payoff, but conditionFrozenEnemyRecently MUST BE FALSE!
    gw_main = GroupWitness(index=1, label="Main", gem_name="Comet", speed=1.0, freeze_buildup_per_use=0.0)
    gw_primer = GroupWitness(index=2, label="Primer", gem_name="Frost Bomb", speed=1.0, freeze_buildup_per_use=10.0)
    st_bf = _stats(speed=1.0, freeze_buildup_avg=0.0, consumes_freeze=True)
    cfg_v, _ = verifier.witness_earned_config(
        dict(HONEST_BOSS_CONFIG), comet, [], [], st_bf, group_witnesses=[gw_main, gw_primer],
        supports=[bf_sup], game_data=gd,
    )
    cfg_o = optimizer.infer_earned_config(
        dict(HONEST_BOSS_CONFIG), comet, [], [], eval_stats=st_bf, group_witnesses=[gw_main, gw_primer],
        supports=[bf_sup],
    )
    assert cfg_v.get("conditionEnemyFrozen") is True
    assert not cfg_v.get("conditionFrozenEnemyRecently")
    assert cfg_o.get("conditionEnemyFrozen") is True
    assert not cfg_o.get("conditionFrozenEnemyRecently")

    # 2. Live PoBWorker: Ice Bite II grants 0% extra Cold in Official mode even if conditionFrozenEnemyRecently=True,
    #    and grants > +15% extra Cold when `ice_bite_linked_freeze_buff` is explicitly allowed!
    def _eval_comet(with_ib: bool):
        skills = [{"gems": [{"name": "Comet", "level": 20, "quality": 0}], "includeInFullDPS": True}]
        if with_ib:
            skills.append({"gems": [{"name": "Frostbolt", "level": 20, "quality": 0}, {"name": "Ice Bite II", "level": 1, "quality": 0}], "includeInFullDPS": False})
        return pob_worker.evaluate_spec({
            "classId": 1, "ascendancyId": 0, "level": 90, "nodes": [], "items": [],
            "config": {"conditionFrozenEnemyRecently": True},
            "mainSocketGroup": 1, "skills": skills,
        })

    base_c = _eval_comet(False)
    ib_off = _eval_comet(True)
    assert base_c.ok and ib_off.ok
    assert ib_off.stats.average_damage == pytest.approx(base_c.stats.average_damage, rel=1e-4)

    orig_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda r, p="", *a, **k: True if r == "ice_bite_linked_freeze_buff" else orig_allowed(r, p, *a, **k),
    )
    ib_exp = _eval_comet(True)
    assert ib_exp.stats.average_damage > base_c.stats.average_damage * 1.15


# ---------------------------------------------------------------------------
# 50. Eye of Winter Exposure (`eye_winter_exposure`): no dead auto-socket, no Frost Bomb Cold Exposure, paid Combo
# ---------------------------------------------------------------------------


def test_v339_c5_eye_winter_exposure_no_dead_auto_socket_and_combo_cost(gd):
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle

    comet = gd.find_gem("Comet")
    # 1. Official mode: _pick_utility_skill_groups MUST NOT auto-socket dead Exposure (Eye of Winter) onto Comet!
    u_comet = optimizer._pick_utility_skill_groups(gd, comet, 20, 20, weapon_type="Wand")
    assert not any("Exposure (Eye of Winter)" in g["label"] for g in u_comet)

    # 2. Frost Bomb must NEVER be linked with Cold Exposure support (it has innate Exposure)
    fm = gd.find_gem("Skeletal Frost Mage")
    u_fm = optimizer._pick_utility_skill_groups(gd, fm, 20, 20, max_spirit=240, weapon_type="Sceptre")
    for grp in u_fm:
        gnames = [g.get("name", "") for g in (grp.get("gems") or ())]
        if gnames and gnames[0] == "Frost Bomb":
            assert "Cold Exposure" not in gnames

    # 3. Combo (Eye of Winter) in evaluate_paid_boss_cycle bills real cast time & 195 Mana/cast (not 0.0!)
    snap = gd.find_gem("Snap")
    st_snap = _stats(speed=2.0, mana=250.0, mana_unreserved=250.0, mana_regen=40.0, mana_cost=40.0, effective_dps=100_000.0)
    gw_snap = GroupWitness(index=1, label="Main", gem_name="Snap", speed=2.0, mana_cost=40.0)
    gw_eow_cheap = GroupWitness(
        index=2, label="Combo (Eye of Winter)", gem_name="Eye of Winter",
        speed=0.5, action_rate=0.5, mana_cost=10.0, freeze_buildup_avg=50.0,
    )
    gw_eow_real = GroupWitness(
        index=2, label="Combo (Eye of Winter)", gem_name="Eye of Winter",
        speed=0.5, action_rate=0.5, mana_cost=195.0, freeze_buildup_avg=50.0,
    )
    p_cheap = evaluate_paid_boss_cycle(snap, [], st_snap, [gw_snap, gw_eow_cheap], game_data=gd)
    p_real = evaluate_paid_boss_cycle(snap, [], st_snap, [gw_snap, gw_eow_real], game_data=gd)
    assert p_real.mana_throttle_mult < p_cheap.mana_throttle_mult, "195-Mana Eye of Winter must bill real partner_mana"
    assert p_real.realized_paid_dps < p_cheap.realized_paid_dps


# ---------------------------------------------------------------------------
# 51. Comet close-cast control (`comet_close_cast_control`): _credited_backflip_m official_credit hook
# ---------------------------------------------------------------------------


def test_v339_c5_comet_close_cast_control_backflip_hook(monkeypatch):
    from types import SimpleNamespace
    from poe2_engine import official_credit

    geo = SimpleNamespace(backflip_trigger_m=3.0, backflip_m=3.0, backflip_displacement_m=2.0)
    assert sim._credited_backflip_m(geo) == 0.0
    orig_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda r, p="", *a, **k: True if r == "comet_close_cast_control" else orig_allowed(r, p, *a, **k),
    )
    assert sim._credited_backflip_m(geo) == pytest.approx(2.0)


# ===========================================================================
# Commit 6 (Audit Waves L & M — 13 Rules) Regression Tests
# ===========================================================================

# ---------------------------------------------------------------------------
# 52. Frozen Locus (`frozen_locus_breaking_hit`): official gate, map-clear guard, live IceCrystalLife
# ---------------------------------------------------------------------------


def test_v339_c6_frozen_locus_official_gate_pack_clear_and_live_crystal_life(gd, pob_worker):
    from poe2_engine.research_search import experiment
    from poe2_engine.rotation_optimizer import (
        crystal_breaker,
        evaluate_paid_boss_cycle,
        score_pack_clear_capability,
    )
    from poe2_engine.sim import PackClearOption

    locus = gd.find_gem("Frozen Locus")
    assert locus is not None

    # 1. Live PoBWorker exports output.IceCrystalLife for Frozen Locus!
    ev_locus = pob_worker.evaluate_spec({
        "classId": 4, "ascendancyId": 0, "level": 90, "nodes": [], "mainSocketGroup": 1,
        "items": [{"slot": "Weapon 1", "raw": "Rarity: NORMAL\nGothic Quarterstaff\nImplicits: 0"}],
        "skills": [{"gems": [{"name": "Frozen Locus", "level": 20, "quality": 0}], "includeInFullDPS": True}],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert ev_locus.ok and ev_locus.stats.ice_crystal_life == pytest.approx(9536.0, rel=0.05)

    # 2. Official mode: zero boss crystal-break credit (even with Hand of Chayula or manual Strike)
    st = _stats(speed=2.0, effective_dps=500_000.0, ice_crystal_life=22_000.0)
    gw_main = GroupWitness(index=1, label="Main", gem_name="Frozen Locus", speed=2.0)
    gw_hand = GroupWitness(index=2, label="Combo (Hand of Chayula)", gem_name="Hand of Chayula", speed=1.4, average_damage=45_000.0, is_meta=True)
    gw_strike = GroupWitness(index=3, label="Combo (Falling Thunder)", gem_name="Falling Thunder", speed=2.0, average_damage=50_000.0)
    assert crystal_breaker(locus, st, [gw_main, gw_hand]) is None
    assert crystal_breaker(locus, st, [gw_main, gw_strike]) is None
    assert evaluate_paid_boss_cycle(locus, [], st, [gw_main, gw_hand], gd).realized_paid_dps == 0.0

    # 3. Map-clear & 1-button leak closed: PackClearOption & score_pack_clear_capability reject solo/zero-breaker Frozen Locus
    assert not PackClearOption(mode="main", gem=locus, stats=st).eligible_for_clear()
    assert not PackClearOption(mode="combo", gem=locus, stats=st, shatter_group_index=0).eligible_for_clear()
    assert PackClearOption(mode="combo", gem=locus, stats=st, shatter_group_index=3).eligible_for_clear()
    ev_pack = EvaluationResult(True, 90, "", "", "Frozen Locus", 0, 0, st)
    assert score_pack_clear_capability(locus, ev_pack, gd) == 0.0

    # 4. Experimental mode: uses live ice_crystal_life (22,000 > 20,500) AND excludes corpse/cooldown/wall/ailment-consume skills
    with experiment({"frozen_locus_breaking_hit"}):
        assert crystal_breaker(locus, st, [gw_main, replace(gw_strike, average_damage=20_500.0)]) is None
        assert crystal_breaker(locus, st, [gw_main, replace(gw_strike, average_damage=23_000.0)]) is not None
        assert crystal_breaker(locus, st, [gw_main, replace(gw_strike, cooldown=4.0)]) is None
        assert crystal_breaker(locus, st, [gw_main, replace(gw_strike, consumes_freeze=True)]) is None
        assert crystal_breaker(locus, st, [gw_main, replace(gw_strike, gem_name="Detonate Dead", granted_effect_id="DetonateDeadPlayer")]) is None
        assert crystal_breaker(locus, st, [gw_main, replace(gw_strike, gem_name="Shield Wall")]) is None
        assert crystal_breaker(locus, st, [gw_main, gw_hand]) is gw_hand


# ---------------------------------------------------------------------------
# 53. Kurgal's Leash (`kurgals_leash_command_uptime`): Official gate, secondary group & 1B bypasses, XML import
# ---------------------------------------------------------------------------


def test_v339_c6_kurgals_leash_official_gate_secondary_group_and_xml(pob_worker):
    from poe2_engine.research_search import experiment

    sceptre = [{"slot": "Weapon 1", "raw": "Rarity: NORMAL\nRattling Sceptre\nImplicits: 0"}]

    def _eval(skills, **extra):
        r = pob_worker.evaluate_spec({
            "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": sceptre,
            "config": {"enemyIsBoss": "Pinnacle"}, "mainSocketGroup": 1, "skills": skills, **extra,
        })
        assert r.ok, r.error
        return r

    # 1. Official mode: zero unverified +30% Extra Chaos on main Brute AND on secondary skills[1] minion beside Arc!
    brute_plain = _eval([{"gems": [{"name": "Skeletal Brute", "level": 20}], "includeInFullDPS": True}])
    brute_kl = _eval([{"gems": [{"name": "Skeletal Brute", "level": 20}, {"name": "Kurgal's Leash", "level": 1}], "includeInFullDPS": True}])
    assert brute_kl.stats.effective_dps == pytest.approx(brute_plain.stats.effective_dps, rel=1e-4)

    arc_plain = _eval([
        {"gems": [{"name": "Arc", "level": 20}], "includeInFullDPS": True},
        {"gems": [{"name": "Skeletal Brute", "level": 20}], "includeInFullDPS": False},
    ])
    arc_sec_kl = _eval([
        {"gems": [{"name": "Arc", "level": 20}], "includeInFullDPS": True},
        {"gems": [{"name": "Skeletal Brute", "level": 20}, {"name": "Kurgal's Leash", "level": 1}], "includeInFullDPS": False},
    ])
    assert arc_sec_kl.stats.effective_dps == pytest.approx(arc_plain.stats.effective_dps, rel=1e-4)

    # 2. Experimental mode: main Brute works; 1B, secondary skills[1], and suicidal/gated Commands remain blocked!
    with experiment({"kurgals_leash_command_uptime"}):
        brute_exp = _eval(
            [{"gems": [{"name": "Skeletal Brute", "level": 20}, {"name": "Kurgal's Leash", "level": 1}], "includeInFullDPS": True}],
            includeExports=True,
        )
        assert brute_exp.stats.effective_dps > brute_plain.stats.effective_dps * 1.15
        # Exported XML with Kurgal's Leash re-evaluated outside experiment (Official mode) MUST drop Unholy Might!
        kl_xml = brute_exp.pob_xml

        # 1-button on ANY group blocks Kurgal's Leash
        brute_1b = _eval([{"gems": [{"name": "Skeletal Brute", "level": 20}, {"name": "Kurgal's Leash", "level": 1}], "includeInFullDPS": True, "oneButton": True}])
        assert brute_1b.stats.effective_dps == pytest.approx(brute_plain.stats.effective_dps, rel=1e-4)
        # Secondary skills[1] minion group MUST NOT grant the player free global +30% Extra Chaos!
        arc_sec_exp = _eval([
            {"gems": [{"name": "Arc", "level": 20}], "includeInFullDPS": True},
            {"gems": [{"name": "Skeletal Brute", "level": 20}, {"name": "Kurgal's Leash", "level": 1}], "includeInFullDPS": False},
        ])
        assert arc_sec_exp.stats.effective_dps == pytest.approx(arc_plain.stats.effective_dps, rel=1e-4)
        # Suicidal/gated Commands (Reaver) blocked too
        reaver_plain = _eval([{"gems": [{"name": "Skeletal Reaver", "level": 20}], "includeInFullDPS": True}])
        reaver_kl = _eval([{"gems": [{"name": "Skeletal Reaver", "level": 20}, {"name": "Kurgal's Leash", "level": 1}], "includeInFullDPS": True}])
        assert reaver_kl.stats.effective_dps == pytest.approx(reaver_plain.stats.effective_dps, rel=1e-4)

    # 3. Imported XML re-evaluated in Official mode MUST disable Kurgal's Leash!
    assert kl_xml
    xml_off = pob_worker.evaluate_xml(kl_xml)
    assert xml_off.ok
    assert xml_off.stats.effective_dps == pytest.approx(brute_plain.stats.effective_dps, rel=1e-3)


# ---------------------------------------------------------------------------
# 54. Ladder Boss Resistances (`ladder_boss_resistances`): Lua vs Rust `poe2_calcs` 24/0/12/0 parity
# ---------------------------------------------------------------------------


def test_v339_c6_ladder_boss_resistances_lua_rust_24_0_12_parity(pob_worker):
    from poe2_engine import patch_data as pdm
    from poe2_engine.config import CACHE_DIR, POB_ROOT

    if not pdm.is_native_available():
        pytest.skip("poe2_accel patchdata unavailable")
    bin_path = CACHE_DIR / "poe2_patch_data.bin"
    if not bin_path.is_file():
        pdm.dump_patch_data(bin_path, pob_root=POB_ROOT)

    with pdm.load_patch_data(bin_path) as pd:
        for gem_name in ("Comet", "Fireball", "Arc"):
            spec = {
                "classId": 1, "ascendancyId": 0, "level": 90, "nodes": [], "items": [],
                "config": {"enemyIsBoss": "Pinnacle", "enemyLevel": 82},
                "mainSocketGroup": 1,
                "skills": [{"gems": [{"name": gem_name, "level": 20, "quality": 0}], "includeInFullDPS": True}],
            }
            lua_ev = pob_worker.evaluate_spec(spec)
            assert lua_ev.ok, lua_ev.error
            rust_calcs, _ = pdm.assemble_and_eval_batch(pd, [spec], n_threads=1)
            rc = rust_calcs[0]
            assert rc.ok
            # Previously Rust used 50/50/50/0 (0.50x Cold / 0.57x Lightning / 0.66x Fire vs Lua!).
            # Both must now match 24/0/12/0 within 2%!
            assert rc.average_hit == pytest.approx(lua_ev.stats.average_damage, rel=0.02), (
                gem_name, rc.average_hit, lua_ev.stats.average_damage
            )


# ---------------------------------------------------------------------------
# 55. Ladder Boss Attack Timing (`ladder_boss_attack_timing`): Mixed Phys+Ele normal hit Python/C parity
# ---------------------------------------------------------------------------


def test_v339_c6_divinity_mixed_normal_hit_split_python_c_parity(gd):
    arc = gd.find_gem("Arc")
    # 75% Lightning Res / 0 Armour build vs 0% Lightning Res / 0 Armour build against Arbiter of Divinity
    # whose primary 0s-CD Spear strike is 50% Phys / 50% Lightning (heavy=False)!
    base_st = _stats(
        life=2500.0, life_unreserved=2500.0, mana=1000.0, mana_unreserved=1000.0, mana_regen=200.0,
        armour=0.0, evasion=0.0, evade_chance=0.0, block_chance=0.0, deflect_chance=0.0,
        fire_res=75.0, cold_res=75.0, lightning_res=75.0, chaos_res=0.0,
        phys_max_hit=2500.0, fire_max_hit=10_000.0, cold_max_hit=10_000.0, lightning_max_hit=10_000.0,
        min_ele_max_hit=10_000.0, chaos_max_hit=2500.0,
        effective_dps=180_000.0, total_dps=180_000.0, speed=2.0, mana_cost=20.0,
        life_regen=120.0, recovery_flasks={},
    )
    low_res_st = replace(
        base_st,
        lightning_res=0.0, fire_res=0.0, cold_res=0.0,
        fire_max_hit=2500.0, cold_max_hit=2500.0, lightning_max_hit=2500.0, min_ele_max_hit=2500.0,
    )

    py_hi = sim.simulate_boss_encounter(base_st, "ladder_divinity", runs=20, seed=42, main_gem=arc, _native_ok=False)
    c_hi = sim.simulate_boss_encounter(base_st, "ladder_divinity", runs=20, seed=42, main_gem=arc, _native_ok=True)
    py_lo = sim.simulate_boss_encounter(low_res_st, "ladder_divinity", runs=20, seed=42, main_gem=arc, _native_ok=False)
    c_lo = sim.simulate_boss_encounter(low_res_st, "ladder_divinity", runs=20, seed=42, main_gem=arc, _native_ok=True)

    # Bit-exact Python == C parity!
    assert py_hi.survival_rate == c_hi.survival_rate
    assert py_hi.avg_ttk_seconds == c_hi.avg_ttk_seconds
    assert py_hi.one_shot_deaths == c_hi.one_shot_deaths
    assert py_hi.attrition_deaths == c_hi.attrition_deaths
    assert py_lo.survival_rate == c_lo.survival_rate
    assert py_lo.attrition_deaths == c_lo.attrition_deaths
    # With mixed split fixed, 75% Ele Res mitigates the 50% Lightning half of Spear strike!
    assert (py_hi.one_shot_deaths + py_hi.attrition_deaths) < (py_lo.one_shot_deaths + py_lo.attrition_deaths) or py_hi.survival_rate > py_lo.survival_rate


# ---------------------------------------------------------------------------
# 56. Infernal Hounds (`infernal_hounds_beside_another_skill`): no stale 0.1 bias, no ungated Ignite
# ---------------------------------------------------------------------------


def test_v339_c6_infernal_hounds_no_stale_redirect_bias_and_no_ungated_ignite(gd):
    from poe2_engine import tree_optimizer

    assert "summon infernal hound" not in optimizer._SECONDARY_IGNITE_ENABLERS
    swarm = gd.find_gem("Ravenous Swarm")
    assert swarm is not None
    # Non-Hound minion build must NOT earn conditionEnemyIgnited from a secondary Summon Infernal Hound!
    util_hound = [{"label": "Ascendancy (Summon Infernal Hound)", "enabled": True, "gems": [{"name": "Summon Infernal Hound", "level": 20}]}]
    cfg = optimizer.infer_earned_config(dict(optimizer.HONEST_BOSS_CONFIG), swarm, [], util_hound, eval_stats=_stats(ignite_chance=0.0))
    assert not cfg.get("conditionEnemyIgnited")

    # Tree optimizer must NOT boost infernal hound / hellhound keywords on non-Hound minion builds!
    kws = {k for k, _ in tree_optimizer._keywords_for_skill(swarm, "Sceptre", "es_hybrid", "minion_spirit")}
    assert "infernal hound" not in kws and "hellhound" not in kws
    hound = gd.find_gem("Summon Infernal Hound")
    if hound is not None:
        kws_h = {k for k, _ in tree_optimizer._keywords_for_skill(hound, "Sceptre", "es_hybrid", "minion_spirit")}
        assert "infernal hound" in kws_h


# ---------------------------------------------------------------------------
# 57. Ice Shot (`ice_shot_spray_at_every_hit`): spray="first" Official vs spray="each" Experimental
# ---------------------------------------------------------------------------


def test_v339_c6_ice_shot_spray_official_first_vs_experimental_each(gd):
    from poe2_engine.research_search import experiment
    from poe2_engine.skill_geometry import resolve_skill_geometry

    ice_shot = gd.find_gem("Ice Shot")
    st_fork = _stats(projectile_count=1.0, fork_count=1.0, chain_count=0.0, pierce_count=0.0)
    geo = resolve_skill_geometry("Ice Shot", eval_stats=st_fork)
    cov_off = sim._skill_coverage_factor(ice_shot, stats=st_fork, geometry=geo)
    with experiment({"ice_shot_spray_at_every_hit"}):
        cov_exp = sim._skill_coverage_factor(ice_shot, stats=st_fork, geometry=geo)
    assert cov_off == pytest.approx(2.67, abs=0.05)
    assert cov_exp > cov_off + 0.8


# ---------------------------------------------------------------------------
# 58. Uruk's Smelting (`uruks_smelting_stacks`): official gate, one_button filter, cooldown, rebuild >= 60s
# ---------------------------------------------------------------------------


def test_v339_c6_uruks_smelting_official_gate_one_button_and_sunder_rebuild(gd, monkeypatch):
    from poe2_engine import audit

    sunder = gd.find_gem("Sunder")
    eq = gd.find_gem("Earthquake")
    breaker = dict(
        index=2, label="Utility", gem_name="Armour Breaker", gems=["Armour Breaker", "Uruk's Smelting"],
        speed=2.0, hit_chance=100.0, armour_break_per_hit=9000.0, armour_break_duration=15.0, enemy_base_armour=8063.0,
    )
    gw_brk = GroupWitness(**breaker)
    gw_main = GroupWitness(index=1, label="Main", gem_name="Earthquake", gems=["Earthquake"], speed=2.0, hit_chance=100.0)

    # 1. Official mode: zero stacks in boss_states AND optimizer.infer_earned_config!
    assert boss_states.smelting_stacks(eq, _stats(), [gw_main, gw_brk]) == 0
    cfg_opt = optimizer.infer_earned_config(dict(optimizer.HONEST_BOSS_CONFIG), eq, [], [], eval_stats=_stats(can_armour_break=True), group_witnesses=[gw_main, gw_brk])
    assert not cfg_opt.get("multiplierUruksSmeltingStacks")

    # 2. Experimental (allowed mocked):
    with monkeypatch.context() as m:
        m.setattr("poe2_engine.boss_states.allowed", lambda *a, **k: True)
        # Fast breaker -> 2 stacks on Earthquake, 1 stack on Sunder
        assert boss_states.smelting_stacks(eq, _stats(), [gw_main, gw_brk]) == 2
        assert boss_states.smelting_stacks(sunder, _stats(), [gw_main, gw_brk]) == 1
        # Sunder with rebuild >= 60s (10 break/hit @ 2/s = 403s!) MUST return 0, NOT 1!
        gw_slow = replace(gw_brk, armour_break_per_hit=10.0)
        assert boss_states.smelting_stacks(sunder, _stats(), [gw_main, gw_slow]) == 0
        # Secondary skill with 25s cooldown gets capped by cooldown (cannot spam at 2/s!)
        gw_cd = replace(gw_brk, cooldown=25.0, armour_break_per_hit=3000.0)
        assert boss_states.smelting_stacks(eq, _stats(), [gw_main, gw_cd]) == 0
        # optimizer.infer_earned_config respects one_button=True (filters secondary witness via boss_witnesses)!
        cfg_1b = optimizer.infer_earned_config(
            dict(optimizer.HONEST_BOSS_CONFIG), eq, [], [], eval_stats=_stats(can_armour_break=True),
            group_witnesses=[gw_main, gw_brk], one_button=True,
        )
        assert not cfg_1b.get("multiplierUruksSmeltingStacks")
        # Clear (...) witness excluded too
        gw_clear = replace(gw_brk, label="Clear (Armour Breaker)")
        assert boss_states.smelting_stacks(eq, _stats(), [gw_main, gw_clear]) == 0
    assert audit is not None


# ---------------------------------------------------------------------------
# 59. Not Hit Recently (`not_hit_recently_share`): Bait and Switch, Vow of Naoma, of Ulaman
# ---------------------------------------------------------------------------


def test_v339_c6_not_hit_recently_bait_and_switch_vow_of_naoma_and_ulaman(gd, pob_worker):
    # 1. Live PoBWorker: Bait and Switch -> deflectChance=100, damageTakenAfterHit ~= 1.6667, deflectAfterHit == 0.0!
    base_spec = {
        "classId": 4, "ascendancyId": 0, "level": 90, "nodes": [], "mainSocketGroup": 1,
        "items": [{"slot": "Weapon 1", "raw": "Rarity: NORMAL\nRusted Sword\nImplicits: 0"}],
        "skills": [{"gems": [{"name": "Basic Attack", "level": 20}], "includeInFullDPS": True}],
        "config": {"enemyIsBoss": "Pinnacle"},
    }
    ev_base = pob_worker.evaluate_spec(base_spec)
    assert ev_base.ok

    ev_bait = pob_worker.evaluate_spec({
        **base_spec,
        "config": {"enemyIsBoss": "Pinnacle", "customMods": "Deflect Hits you take if you haven't Deflected Recently"},
    })
    assert ev_bait.ok
    assert ev_bait.stats.deflect_chance == pytest.approx(100.0, abs=0.1)
    assert ev_bait.stats.damage_taken_after_hit == pytest.approx(1.0 / 0.60, rel=0.01)
    assert ev_bait.stats.deflect_after_hit == pytest.approx(0.0, abs=0.1)

    # 2. Live PoBWorker: Vow of Naoma (-20% Damage taken if not Hit Recently) -> damageTakenAfterHit == 1.25
    ev_vow = pob_worker.evaluate_spec({
        **base_spec,
        "config": {"enemyIsBoss": "Pinnacle", "customMods": "20% less Damage taken if you haven't been Hit Recently"},
    })
    assert ev_vow.ok
    assert ev_vow.stats.damage_taken_after_hit == pytest.approx(1.25, rel=0.01)

    # 3. Live PoBWorker: of Ulaman (+17% Attack Speed if not Hit Recently) -> speedAfterHit == 1 / 1.17
    ev_ulaman = pob_worker.evaluate_spec({
        **base_spec,
        "config": {"enemyIsBoss": "Pinnacle", "customMods": "17% increased Attack Speed if you haven't been Hit Recently"},
    })
    assert ev_ulaman.ok
    assert ev_ulaman.stats.speed_after_hit == pytest.approx(1.0 / 1.17, rel=0.01)

    # 4. scoring.py strips Bait and Switch / Vow of Naoma fake MaxHit AND of Ulaman 1.17x speed in Official mode!
    from poe2_engine.config import BUDGET_TIERS
    tier = BUDGET_TIERS["endgame"]
    arc = gd.find_gem("Arc")
    st_plain = _stats(
        life=3000.0, life_unreserved=3000.0, mana=800.0, mana_unreserved=800.0, mana_regen=150.0,
        phys_max_hit=6000.0, min_ele_max_hit=15_000.0, chaos_max_hit=6000.0, total_ehp=20_000.0,
        fire_res=75.0, cold_res=75.0, lightning_res=75.0, chaos_res=30.0,
        effective_dps=300_000.0, total_dps=300_000.0, speed=2.0, mana_cost=20.0,
    )
    st_vow = replace(
        st_plain,
        phys_max_hit=6000.0 * 1.25, min_ele_max_hit=15_000.0 * 1.25, total_ehp=20_000.0 * 1.25,
        damage_taken_after_hit=1.25,
    )
    sc_plain = scoring.score_evaluation(EvaluationResult(True, 90, "", "", "Arc", 0, 0, st_plain), tier, arc, 10.0, playstyle="hardcore")
    sc_vow = scoring.score_evaluation(EvaluationResult(True, 90, "", "", "Arc", 0, 0, st_vow), tier, arc, 10.0, playstyle="hardcore")
    assert sc_vow.defense_score == pytest.approx(sc_plain.defense_score, abs=0.05)

    st_ul = replace(st_plain, effective_dps=300_000.0 * 1.17, total_dps=300_000.0 * 1.17, speed_after_hit=1.0 / 1.17)
    sc_ul = scoring.score_evaluation(EvaluationResult(True, 90, "", "", "Arc", 0, 0, st_ul), tier, arc, 10.0, playstyle="balanced")
    sc_p_bal = scoring.score_evaluation(EvaluationResult(True, 90, "", "", "Arc", 0, 0, st_plain), tier, arc, 10.0, playstyle="balanced")
    assert sc_ul.dps_score == pytest.approx(sc_p_bal.dps_score, abs=0.05)

    # 5. HC stress test multiplies 2.1s follow-up dmg2 by damage_taken_after_hit!
    st_hc_tight = _stats(
        life=5200.0, life_unreserved=5200.0, mana=800.0, mana_unreserved=800.0, mana_regen=150.0,
        phys_max_hit=8500.0, min_ele_max_hit=20_000.0, chaos_max_hit=10_000.0, total_ehp=25_000.0,
        fire_res=75.0, cold_res=75.0, lightning_res=75.0, chaos_res=40.0,
        life_regen=200.0, effective_dps=300_000.0, speed=2.0, mana_cost=10.0,
    )
    hc_clean = sim.run_deterministic_hc_stress_test(st_hc_tight, main_gem=arc)
    hc_bait = sim.run_deterministic_hc_stress_test(replace(st_hc_tight, damage_taken_after_hit=1.6667), main_gem=arc)
    assert hc_bait.details["heavy_phys_rem_pct"] < hc_clean.details["heavy_phys_rem_pct"]


# ---------------------------------------------------------------------------
# 60. Minion Command Prerequisites (`minion_command_prerequisites`): ENGINE_EVAL_XML & secondary UNSUPPLIED
# ---------------------------------------------------------------------------


def test_v339_c6_minion_command_prerequisites_xml_and_secondary_unsupplied(pob_worker):
    # 1. Export Skeletal Storm Mage XML (Arc = skillMinionSkill="1"), mutate XML to skillMinionSkill="2" (Death Storm),
    #    and verify ENGINE_EVAL_XML enforces UNSUPPLIED and keeps Arc DPS (NOT 2.153x Death Storm!).
    ev_arc = pob_worker.evaluate_spec({
        "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [{"gems": [{"name": "Skeletal Storm Mage", "level": 20, "quality": 0}], "includeInFullDPS": True, "autoBestMinionSkill": True}],
        "config": {"enemyIsBoss": "Pinnacle"},
        "includeExports": True,
    })
    assert ev_arc.ok and ev_arc.pob_xml and 'skillMinionSkill="1"' in ev_arc.pob_xml
    xml_death_storm = ev_arc.pob_xml.replace('skillMinionSkill="1"', 'skillMinionSkill="2"')
    ev_xml = pob_worker.evaluate_xml(xml_death_storm)
    assert ev_xml.ok
    assert ev_xml.stats.effective_dps == pytest.approx(ev_arc.stats.effective_dps, rel=0.01)

    # 2. Secondary FullDPS minion group (without autoBestMinionSkill) MUST also enforce UNSUPPLIED!
    ev_sec = pob_worker.evaluate_spec({
        "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [
            {"gems": [{"name": "Arc", "level": 20, "quality": 0}], "includeInFullDPS": True},
            {"gems": [{"name": "Skeletal Storm Mage", "level": 20, "quality": 0, "skillMinionSkill": 2}], "includeInFullDPS": True},
        ],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    ev_sec_arc = pob_worker.evaluate_spec({
        "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [
            {"gems": [{"name": "Arc", "level": 20, "quality": 0}], "includeInFullDPS": True},
            {"gems": [{"name": "Skeletal Storm Mage", "level": 20, "quality": 0, "skillMinionSkill": 1}], "includeInFullDPS": True},
        ],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert ev_sec.ok and ev_sec_arc.ok
    assert ev_sec.stats.full_dps == pytest.approx(ev_sec_arc.stats.full_dps, rel=0.01)


# ---------------------------------------------------------------------------
# 61. Phased Form (`phased_form_delayed_damage`): Python/C bit-exact map stagger queue parity
# ---------------------------------------------------------------------------


def test_v339_c6_phased_form_map_stagger_queue_python_c_parity(gd):
    arc = gd.find_gem("Arc")
    st_pf = _stats(
        life=2800.0, life_unreserved=2800.0, energy_shield=1200.0, mana=900.0, mana_unreserved=900.0,
        mana_regen=180.0, life_regen=180.0, es_regen=80.0, es_recharge_rate=300.0, es_recharge_delay=4.0,
        armour=2000.0, evasion=2000.0, evade_chance=20.0,
        fire_res=75.0, cold_res=75.0, lightning_res=75.0, chaos_res=30.0,
        phys_max_hit=6500.0, min_ele_max_hit=16_000.0, chaos_max_hit=6500.0, total_ehp=22_000.0,
        effective_dps=180_000.0, total_dps=180_000.0, speed=2.0, mana_cost=25.0,
        stagger_delay_pct=30.0, stagger_delay_seconds=4.0, stagger_is_dot=False,
    )
    py_map = sim.simulate_map_run(st_pf, main_gem=arc, runs=24, seed=77, playstyle="hardcore", _native_ok=False)
    c_map = sim.simulate_map_run(st_pf, main_gem=arc, runs=24, seed=77, playstyle="hardcore", _native_ok=True)
    assert py_map.survival_rate == c_map.survival_rate
    assert py_map.completion_rate == c_map.completion_rate
    assert py_map.avg_clear_seconds == c_map.avg_clear_seconds
    assert py_map.pack_clear_seconds == c_map.pack_clear_seconds


# ---------------------------------------------------------------------------
# 62. Shard Scavenger (`shard_scavenger_reload_lift`): boss-only, 3.0/6.05 Q0 ceiling, Broken Armour consumer
# ---------------------------------------------------------------------------


def test_v339_c6_shard_scavenger_boss_only_q0_ceiling_and_armour_consumer(gd):
    from poe2_engine.research_search import experiment

    hvr = gd.find_gem("High Velocity Rounds")
    frag = gd.find_gem("Fragmentation Rounds")
    assert hvr is not None and frag is not None
    st_xb = _stats(
        active_buffs=["Shard Scavenger"], speed=2.0, firing_rate=4.0, reload_time=0.8,
        effective_dps=200_000.0,
    )
    # 1. Official mode: 1.0x on BOTH boss and pack
    assert scoring.honest_meta_dps_multiplier(frag, st_xb, for_pack=False) == 1.0
    assert scoring.honest_meta_dps_multiplier(frag, st_xb, for_pack=True) == 1.0
    assert scoring.honest_meta_dps_multiplier(hvr, st_xb, for_pack=False) == 1.0

    # 2. Experimental mode: pack STILL 1.0x; boss capped at 1 + (3.0 / 6.05) * 0.65 (NEVER 0.55!), works for HVR too!
    with experiment({"shard_scavenger_reload_lift"}):
        assert scoring.honest_meta_dps_multiplier(frag, st_xb, for_pack=True) == 1.0
        assert scoring.honest_meta_dps_multiplier(hvr, st_xb, for_pack=True) == 1.0
        expected = 1.0 + (3.0 / 6.05) * 0.65
        assert scoring.honest_meta_dps_multiplier(frag, st_xb, for_pack=False) == pytest.approx(expected, rel=1e-6)
        assert scoring.honest_meta_dps_multiplier(hvr, st_xb, for_pack=False) == pytest.approx(expected, rel=1e-6)


# ---------------------------------------------------------------------------
# 63. Rupture Cursed Kill Chain (`rupture_cursed_kill_chain`): zero Official credit + Assassin's Coin rule
# ---------------------------------------------------------------------------


def test_v339_c6_rupture_cursed_kill_chain_zero_official_credit_and_coin_rule(pob_worker):
    # 1. Without Rupture node or Assassin's Coin, ENGINE_EXPLOSION_RULE returns None
    ev_plain = pob_worker.evaluate_spec({
        "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [{"gems": [{"name": "Despair", "level": 20}], "includeInFullDPS": True}],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert ev_plain.ok
    assert pob_worker.explosion_rule(23352) is None

    # 2. Equipping 1.0 Prospero's Coin `AssassinCoinRupturetheSoul1` (12% Chaos cursed-enemy explode):
    #    ENGINE_EXPLOSION_RULE recovers the 12% Chaos rule for Combat Lab, while Official DPS stays unchanged (0 credit)!
    coin_ring = {
        "slot": "Ring 1",
        "raw": (
            "Rarity: RARE\nProspero Test\nAmethyst Ring\n--------\nImplicits: 0\n"
            "Cursed Enemies killed by you, or by Allies in your Presence, have a 12% chance to explode, "
            "dealing a quarter of their maximum Life as Chaos damage"
        ),
    }
    ev_coin = pob_worker.evaluate_spec({
        "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": [coin_ring], "mainSocketGroup": 1,
        "skills": [{"gems": [{"name": "Despair", "level": 20}], "includeInFullDPS": True}],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert ev_coin.ok
    assert ev_coin.stats.effective_dps == pytest.approx(ev_plain.stats.effective_dps, rel=1e-6)
    rule = pob_worker.explosion_rule(23352)
    assert rule is not None and rule["baseType"] == "Chaos" and rule["chance"] == pytest.approx(0.12, abs=0.01)


# ===========================================================================
# Commit 7 (Waves N & O — 12 High-Meta Priority-3 Leak Closures & Parity)
# ===========================================================================

# ---------------------------------------------------------------------------
# 64. `blasphemy_aura_exit`: per-curse Blasphemy attribution + -41% Curse Effect
# ---------------------------------------------------------------------------

def test_v339_c7_blasphemy_per_curse_and_curse_effect_cut(gd):
    from poe2_engine import scoring

    # Whispers of Doom: Blasphemy + Temporal Chains alongside manual Despair & manual Enfeeble
    st_mixed = _stats(
        effective_dps=200_000.0,
        phys_max_hit=10_000.0,
        min_ele_max_hit=10_000.0,
        total_ehp=30_000.0,
        active_buffs=["Blasphemy", "Temporal Chains", "Despair", "Enfeeble"],
        blasphemy_curses=["Temporal Chains"],
        curse_by_hand=True,
    )
    buffs = sim.delivery_buffs(st_mixed)
    # 1. Manual Despair MUST NOT inherit Blasphemy's 1.0 pack factor or 0.32s clear floor!
    assert sim._pack_curse_factor(st_mixed, buffs) < 1.0
    arc = gd.find_gem("Arc")
    assert sim._first_clear_seconds(arc, st_mixed, 4.0, None, 0.0, "main") == pytest.approx(0.35)
    # 2. Manual Enfeeble MUST use hand delivery (0.72 boss / 0.30 map / 0.45 scoring), NOT Blasphemy 1.0!
    enf_boss_manual, via_b_m = sim._curse_effective_uptime(st_mixed, buffs, "enfeeble", aura_up=1.0, hoc_up=0.88, hand_up=0.72)
    assert not via_b_m and enf_boss_manual == pytest.approx(0.72)
    # 3. Blasphemy-delivered Enfeeble MUST apply SupportBlasphemyPlayer's -41% less Curse Effect (0.59x)!
    st_blasp_enf = replace(st_mixed, blasphemy_curses=["Enfeeble"])
    buffs_be = sim.delivery_buffs(st_blasp_enf)
    enf_boss_aura, via_b_a = sim._curse_effective_uptime(st_blasp_enf, buffs_be, "enfeeble", aura_up=1.0, hoc_up=0.88, hand_up=0.72)
    assert via_b_a and enf_boss_aura == pytest.approx(0.59)
    # 4. In scoring.py, Blasphemy Enfeeble gets 0.59x effect (strictly lower defense_score than unpenalized 1.0x)
    #    and manual Enfeeble alongside Blasphemy + Temporal Chains gets 0.45x (NOT 0.59x or 1.0x)!
    ev_manual = EvaluationResult(
        ok=True, stats=st_mixed, character_level=95, class_name="Witch", ascendancy_name="Lich",
        main_skill_name="Arc", used_passives=0, used_ascendancy=0,
    )
    ev_aura = EvaluationResult(
        ok=True, stats=st_blasp_enf, character_level=95, class_name="Witch", ascendancy_name="Lich",
        main_skill_name="Arc", used_passives=0, used_ascendancy=0,
    )
    tier = BUDGET_TIERS["endgame"]
    sc_manual = scoring.score_evaluation(ev_manual, tier, arc, 50.0, playstyle="softcore")
    sc_aura = scoring.score_evaluation(ev_aura, tier, arc, 50.0, playstyle="softcore")
    assert sc_aura.defense_score > sc_manual.defense_score  # 0.59 > 0.45
    # Verify 1-button passive Blasphemy is still collected in witness_earned_config
    blasp_grp = {"enabled": True, "gems": [{"name": "Blasphemy", "enabled": True}, {"name": "Despair", "enabled": True}]}
    cfg_1b, _ = verifier.witness_earned_config(
        {}, arc, [], [blasp_grp], replace(st_mixed, blasphemy_curses=["Despair"]),
        group_witnesses=[GroupWitness(1, "Main", "Arc", speed=2.0)], one_button=True, game_data=gd,
    )
    assert cfg_1b.get("enemyIsBoss") == "Pinnacle"


# ---------------------------------------------------------------------------
# 65. `dark_effigy_debuff_partner`: no self-bootstrap, strip Clear ChaosDebuff,
#     multi-totem placement scaling, and zero Eldritch Empowerment on Dark Effigy
# ---------------------------------------------------------------------------

def test_v339_c7_dark_effigy_no_self_bootstrap_no_clear_mult_and_no_ee_leak(gd, pob_worker):
    from poe2_engine.rotation_optimizer import paid_debuff_cycle

    de_gem = gd.find_gem("Dark Effigy")
    # 1. Dark Effigy gw.index == 1 with 100% Poison chance MUST NOT self-bootstrap conditionEnemyPoisoned!
    gw_self = GroupWitness(index=1, label="Main", gem_name="Dark Effigy", poison_chance=100.0, speed=3.0)
    cfg_solo, _ = verifier.witness_earned_config(
        {}, de_gem, [], [], _stats(poison_chance=100.0, speed=3.0),
        group_witnesses=[gw_self], game_data=gd,
    )
    assert not cfg_solo.get("conditionEnemyPoisoned"), "Dark Effigy must NOT self-bootstrap Poison from gw.index == 1"
    # With an actual non-main Poison opener (gw.index == 2), it IS allowed:
    gw_opener = GroupWitness(index=2, label="Combo (Gas Arrow)", gem_name="Gas Arrow", poison_chance=100.0, speed=2.0)
    cfg_pair, _ = verifier.witness_earned_config(
        {}, de_gem, [], [], _stats(poison_chance=100.0, speed=3.0),
        group_witnesses=[gw_self, gw_opener], game_data=gd,
    )
    assert cfg_pair.get("conditionEnemyPoisoned") is True

    # 2. paid_debuff_cycle divides out totem.debuff_multiplier when Dark Effigy is main AND scales by active_totem_limit!
    tot1 = GroupWitness(1, "Main", "Dark Effigy", speed=3, own_dps=60, mana_cost=5, included_in_full_dps=True,
                        debuff_multiplier=1, totem_duration=8, totem_placement_time=0.5)
    tot3 = replace(tot1, own_dps=180, debuff_multiplier=3)
    fuel = GroupWitness(2, "Co-DPS", "Essence Drain", speed=2, own_dps=80, mana_cost=10, included_in_full_dps=True,
                        debuff_dps=100, debuff_duration=4)
    st_1t = _stats(effective_dps=140, mana_unreserved=5000, mana_regen=100, active_totem_limit=1)
    st_2t = replace(st_1t, active_totem_limit=2)
    p1 = paid_debuff_cycle(st_1t, [tot1, fuel], False, 40)
    p3 = paid_debuff_cycle(st_1t, [tot3, fuel], False, 40)
    assert p1 is not None and p3 is not None
    assert p3.realized_paid_dps == pytest.approx(p1.realized_paid_dps)
    p_2tot = paid_debuff_cycle(st_2t, [tot1, fuel], False, 40)
    assert p_2tot is not None and p_2tot.setup_seconds > p1.setup_seconds * 1.8 and p_2tot.setup_uses == p1.setup_uses * 2

    # 3. Live PoB2: Eldritch Empowerment (+30% MORE Spell) MUST boost hand-cast Essence Drain
    #    and MUST NOT leak +30% MORE onto Spell Totem Dark Effigy (or Spell Totem + Spark)!
    witch = gd.find_class("Witch")
    lich = gd.find_ascendancy(witch, "Lich")
    all_lich_nodes = [nid for nid, nd in gd.nodes.items() if str(nd.get("ascendancyName", "")) == "Lich"]
    wand = {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Wand\nAttuned Wand\n--------\n+200 to Intelligence\n+200 to maximum Energy Shield\n"}
    base_spec = {
        "classId": witch.id, "ascendancyId": lich.id, "level": 90, "nodes": all_lich_nodes, "items": [wand],
        "mainSocketGroup": 1, "includeGroupWitness": True,
        "skills": [
            {"label": "Main", "enabled": True, "includeInFullDPS": True, "gems": [{"name": "Dark Effigy", "level": 20, "quality": 0}]},
            {"label": "Partner", "enabled": True, "includeInFullDPS": True, "gems": [{"name": "Essence Drain", "level": 20, "quality": 0}]},
        ],
        "config": {"enemyIsBoss": "Pinnacle", "conditionEnemyPoisoned": True},
    }
    ev_off = pob_worker.evaluate_spec({**base_spec, "config": {**base_spec["config"], "eldritchEmpowermentSacrifice": False}})
    ev_on = pob_worker.evaluate_spec({**base_spec, "config": {**base_spec["config"], "eldritchEmpowermentSacrifice": True}})
    assert ev_off.ok and ev_on.ok
    w_off = {w.gem_name: w for w in ev_off.group_witnesses}
    w_on = {w.gem_name: w for w in ev_on.group_witnesses}
    de_off = ev_off.stats.full_dps - w_off["Essence Drain"].own_dps
    de_on = ev_on.stats.full_dps - w_on["Essence Drain"].own_dps
    assert de_off > 50.0
    assert de_on == pytest.approx(de_off, rel=1e-4), (
        f"Eldritch Empowerment MUST NOT boost Dark Effigy Spell Totem! off={de_off}, on={de_on}"
    )
    assert w_on["Essence Drain"].own_dps > w_off["Essence Drain"].own_dps * 1.25


# ---------------------------------------------------------------------------
# 66. `burgeon_channel_seconds`: Official gate, sustained-channel pop, & audit padding
# ---------------------------------------------------------------------------

def test_v339_c7_burgeon_official_gate_sustained_pop_and_audit(gd):
    from poe2_engine import audit, optimizer
    from poe2_engine.research_search import experiment

    fb = gd.find_gem("Flameblast")
    inc = gd.find_gem("Incinerate")
    burgeon = gd.find_gem("Burgeon II")
    gw_fb = GroupWitness(1, "Main", "Flameblast", speed=4.44, max_stages=10)
    gw_inc = GroupWitness(1, "Main", "Incinerate", speed=5.0, max_stages=0)

    # 1. Official mode: neither verifier nor infer_earned_config grants multiplierChannelling
    v_off, _ = verifier.witness_earned_config(
        {"multiplierChannelling": 3}, fb, [], [], _stats(speed=4.44),
        group_witnesses=[gw_fb], supports=[burgeon], game_data=gd,
    )
    assert "multiplierChannelling" not in v_off
    inf_off = optimizer.infer_earned_config({}, fb, [], [], eval_stats=_stats(speed=4.44), supports=[burgeon], group_witnesses=[gw_fb])
    assert "multiplierChannelling" not in inf_off

    # 2. Sustained channel (Incinerate) NEVER retains stale multiplierChannelling=3 even in experimental mode!
    with experiment({"burgeon_channel_seconds"}):
        inf_inc = optimizer.infer_earned_config(
            {"multiplierChannelling": 3}, inc, [], [], eval_stats=_stats(speed=5.0), supports=[burgeon], group_witnesses=[gw_inc],
        )
        assert "multiplierChannelling" not in inf_inc
        inf_fb = optimizer.infer_earned_config(
            {}, fb, [], [], eval_stats=_stats(speed=4.44), supports=[burgeon], group_witnesses=[gw_fb],
        )
        assert inf_fb.get("multiplierChannelling") == 2

    # 3. audit.py classifies multiplierChannelling as POTENTIAL_PADDING_KEYS
    assert "multiplierChannelling" in audit.POTENTIAL_PADDING_KEYS


# ---------------------------------------------------------------------------
# 67. `soul_extraction_essence_drain`: no passive-tick uptime inflation, no ED Hit FullDPS,
#     channel ES drain, and Python/C/Rust map Rare zero-ES throttling
# ---------------------------------------------------------------------------

def test_v339_c7_soul_extraction_not_passive_tick_and_map_es_throttle(gd):
    from poe2_engine import scoring, sim_native
    from poe2_engine.synergy import get_synergy_graph

    se = gd.find_gem("Soul Extraction")
    st_se = _stats(
        effective_dps=120_000.0, total_dot_dps=120_000.0, speed=2.0, move_speed_mod=1.0,
        es_per_second_cost=300.0, es_cost=0.0, energy_shield=400.0,
        es_recharge_rate=100.0, es_recharge_delay=4.0, es_regen=0.0, es_leech_rate=0.0,
        skill_flags={"spell": True, "dot": True, "channel": True},
    )
    # 1. Soul Extraction MUST NOT be classified as is_passive_dmg (no base_up=0.94 / 0.45/s cast clamp!)
    prep = sim._PreparedBossSetup(st_se, se, 1.0, "softcore", False, "standard", None, None, None)
    assert not prep.is_passive_dmg
    assert prep.base_uptime_no_mob < 0.90
    # 2. effective_es_drain_per_sec uses es_per_second_cost directly for channelled skills
    assert st_se.effective_es_drain_per_sec(0.5) == pytest.approx(300.0)
    # 3. Synergy pairing Soul Extraction <- Essence Drain must NOT include ED Hit in FullDPS
    pair = get_synergy_graph(gd).resolve_combo_partner(se, one_button=False)
    assert pair is not None and pair.partner_skill == "Essence Drain" and pair.include_partner_in_full_dps is False
    # 4. Map Rare ES exhaustion under Derange throttles clear time bit-identically across Python, C, and Rust!
    st_free = replace(st_se, es_per_second_cost=0.0)
    rep_free = sim.simulate_map_run(st_free, main_gem=se, runs=15, seed=911)
    rep_derange = sim.simulate_map_run(st_se, main_gem=se, runs=15, seed=911)
    assert rep_derange.pack_clear_seconds > rep_free.pack_clear_seconds
    # Check Python vs C/Rust bit-exact parity on the Derange ES-throttled run
    orig_c = sim_native.can_use_native_map
    orig_r = getattr(sim, "can_use_rust_map", None)
    try:
        sim_native.can_use_native_map = lambda *a, **k: False
        if orig_r:
            sim.can_use_rust_map = lambda *a, **k: False
        rep_py = sim.simulate_map_run(st_se, main_gem=se, runs=15, seed=911)
    finally:
        sim_native.can_use_native_map = orig_c
        if orig_r:
            sim.can_use_rust_map = orig_r
    assert rep_py.pack_clear_seconds == pytest.approx(rep_derange.pack_clear_seconds, rel=1e-9)
    assert rep_py.survival_rate == rep_derange.survival_rate


# ---------------------------------------------------------------------------
# 68. `gas_cloud_detonation`: close label-mismatch bypass, official gate, fuse delay,
#     and Skeletal Sniper weapon-set / Spirit-trigger / oneButton guards
# ---------------------------------------------------------------------------

def test_v339_c7_gas_cloud_detonation_label_bypass_fuse_and_sniper_guards(gd, pob_worker):
    from poe2_engine.research_search import experiment
    from poe2_engine.rotation_optimizer import paid_detonation

    # 1. Fuse delay: Gas Grenade (2.0s) & Pestilent Volley (0.6s) slow paid_detonation rate vs 0s fuse
    det_gem = gd.find_gem("Explosive Shot")
    gw_det = GroupWitness(2, "Detonator (Explosive Shot)", "Explosive Shot", speed=4.0, average_damage=5000.0)
    st_gg = _stats(effective_dps=100_000.0, speed=2.0)
    p_nofuse = paid_detonation(st_gg, gw_det, det_gem, duration=6.0, fuse_delay=0.0)
    p_fuse = paid_detonation(st_gg, gw_det, det_gem, duration=6.0, fuse_delay=2.0)
    assert p_nofuse is not None and p_fuse is not None
    assert p_fuse.speed == pytest.approx(1.0 / (0.5 + 2.0), rel=1e-4)
    assert p_fuse.effective_dps < p_nofuse.effective_dps * 0.40

    # 2. Label-mismatch bypass closed: Gas Arrow with statSet=3 (Explosion) and an unlabelled
    #    Detonator group MUST reject in Official mode (zero unpaid 100% Explosion pass-through!).
    ga = gd.find_gem("Gas Arrow")
    bow = {
        "slot": "Weapon 1",
        "raw": "Rarity: RARE\nTest Bow\nWarmonger Bow\n--------\n+200 to Dexterity\n+50 to maximum Mana\n150% increased Attack Speed\n",
    }
    spec_unlabelled = {
        "classId": 4, "ascendancyId": 0, "level": 90, "nodes": [], "items": [bow],
        "mainSocketGroup": 1,
        "skills": [
            {"label": "Main", "enabled": True, "gems": [{"name": "Gas Arrow", "level": 20, "statSet": 3}]},
            {"label": "Secondary", "enabled": True, "gems": [{"name": "Detonating Arrow", "level": 20}]},
        ],
        "config": {"enemyIsBoss": "Pinnacle"},
    }
    # Official mode: resolve_stat_set_conditions_from_groups blocks gas Explosion switch
    conds_off = optimizer.resolve_stat_set_conditions_from_groups(
        {}, spec_unlabelled["skills"][1:], game_data=gd, main_gem=ga,
    )
    assert conds_off["has_detonator"] is False
    # Even if forced to statSet=3, verify_build_spec rejects or switches off Explosion in Official mode (never unpaid Explosion!)
    rep_off = verifier.verify_build_spec(pob_worker, gd, spec_unlabelled, ga, one_button=False)
    assert rep_off.valid  # synced cleanly back to cloud statSet=2 in Official mode
    assert rep_off.detonation_part in (None, 0)
    # Experimental mode: unlabelled "Secondary" Detonating Arrow IS witnessed & throttled via paid_detonation (NOT skipped!)
    with experiment({"gas_cloud_detonation"}):
        rep_exp = verifier.verify_build_spec(pob_worker, gd, spec_unlabelled, ga, one_button=False)
        assert rep_exp.valid and rep_exp.detonation_part == 3
        assert rep_exp.freeze_duty_cycle.duty_cycle_mult < 0.99

    # 3. Skeletal Sniper hasUsableDetonator() blocks Official mode, oneButton, & wrong weapon set!
    sceptre = {"slot": "Weapon 1", "raw": "Rarity: Normal\nRattling Sceptre\n"}
    tali_w2 = {"slot": "Weapon 1 Swap", "raw": "Rarity: Normal\nChangeling Talisman\n"}
    tali_w1 = {"slot": "Weapon 1", "raw": "Rarity: Normal\nChangeling Talisman\n"}
    sniper_wrong_ws = {
        "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": [sceptre, tali_w2],
        "mainSocketGroup": 1, "activeWeaponSet": 1,
        "skills": [
            {"label": "Main", "enabled": True, "autoBestMinionSkill": True, "includeInFullDPS": True,
             "gems": [{"name": "Skeletal Sniper", "level": 20}]},
            {"label": "Detonator", "enabled": True, "set1": False, "set2": True,
             "gems": [{"name": "Rolling Magma", "level": 20}]},
        ],
        "config": {"enemyIsBoss": "Pinnacle"},
    }
    sniper_alone = {**sniper_wrong_ws, "skills": [sniper_wrong_ws["skills"][0]]}
    sniper_valid_2b = {
        **sniper_wrong_ws,
        "items": [tali_w1],
        "skills": [
            {"label": "Main", "enabled": True, "autoBestMinionSkill": True, "includeInFullDPS": True,
             "gems": [{"name": "Skeletal Sniper", "level": 20}]},
            {"label": "Detonator", "enabled": True, "gems": [{"name": "Rolling Magma", "level": 20}]},
        ],
    }
    # Official mode: even valid 2-button same-set detonator earns ZERO unverified detonation credit!
    ev_off_alone = pob_worker.evaluate_spec(sniper_alone)
    ev_off_2b = pob_worker.evaluate_spec(sniper_valid_2b)
    assert ev_off_alone.ok and ev_off_2b.ok
    assert ev_off_2b.stats.effective_dps == pytest.approx(ev_off_alone.stats.effective_dps, rel=1e-4)
    # Experimental mode: wrong weapon set stays blocked, valid same-set 2-button earns detonation!
    with experiment({"gas_cloud_detonation"}):
        ev_exp_alone = pob_worker.evaluate_spec(sniper_alone)
        ev_exp_wrong_ws = pob_worker.evaluate_spec(sniper_wrong_ws)
        ev_exp_valid = pob_worker.evaluate_spec(sniper_valid_2b)
        assert ev_exp_alone.ok and ev_exp_wrong_ws.ok and ev_exp_valid.ok
        assert ev_exp_wrong_ws.stats.effective_dps == pytest.approx(ev_exp_alone.stats.effective_dps, rel=1e-4)
        assert ev_exp_valid.stats.effective_dps > ev_exp_alone.stats.effective_dps * 2.0


# ---------------------------------------------------------------------------
# 69. `minion_deaths_in_boss_fights`: untargetable minions, single totems,
#     lone companions, and official boss kite_avoid_p gate
# ---------------------------------------------------------------------------

def test_v339_c7_minion_boss_kite_avoid_gate_and_untargetable_exclusion(gd, monkeypatch):
    from poe2_engine import official_credit
    from poe2_engine.skill_geometry import resolve_skill_geometry

    st = _stats(move_speed_mod=1.0, active_minion_limit=1, active_totem_limit=1)
    # 1. Official mode: even a multi-body Skeleton army gets standard ranged kiting (0.38), NOT 0.50+!
    skel = gd.find_gem("Skeletal Frost Mage")
    st_army = replace(st, active_minion_limit=6)
    p_off = sim._PreparedBossSetup(st_army, skel, 1.0, "softcore", False, "standard", None, resolve_skill_geometry(skel.name), None)
    assert p_off.kite_avoid_p == pytest.approx(0.38)
    # 2. Even if minion_deaths_in_boss_fights is opened, untargetable Ravenous Swarm, single Dark Effigy,
    #    and lone Tamed Companion (count=1) STILL stay at 0.38 (excluded from meatshield bonus)!
    real_allowed = official_credit.allowed
    monkeypatch.setattr(official_credit, "allowed", lambda r, *a, **k: r == "minion_deaths_in_boss_fights" or real_allowed(r, *a, **k))
    p_army_on = sim._PreparedBossSetup(st_army, skel, 1.0, "softcore", False, "standard", None, resolve_skill_geometry(skel.name), None)
    assert p_army_on.kite_avoid_p == pytest.approx(0.50)
    for bad_name in ("Ravenous Swarm", "Dark Effigy", "Tamed Companion"):
        g = gd.find_gem(bad_name)
        p_bad = sim._PreparedBossSetup(st, g, 1.0, "softcore", False, "standard", None, resolve_skill_geometry(g.name), None)
        assert p_bad.kite_avoid_p == pytest.approx(0.38), f"{bad_name} must not get 0.50 boss meatshield avoidance"


# ---------------------------------------------------------------------------
# 70. `ember_fusillade_launch_at_cap`: Spell Totem / Trigger / Beam quality / geometry parity
# ---------------------------------------------------------------------------

def test_v339_c7_ember_fusillade_totem_beam_and_sibling_geometry(gd, pob_worker):
    from poe2_engine.skill_geometry import resolve_skill_geometry

    # 1. Ember Fusillade socketed in Spell Totem MUST still pay the hover pause (NOT 2.5/s unpaused!)
    spec_self = {
        "classId": 7, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [{"gems": [{"name": "Ember Fusillade", "level": 20, "quality": 0}]}],
        "config": {"enemyIsBoss": "Pinnacle"},
    }
    spec_totem = {
        **spec_self,
        "skills": [{"gems": [{"name": "Ember Fusillade", "level": 20, "quality": 0}, {"name": "Spell Totem", "level": 20}]}],
    }
    ev_self = pob_worker.evaluate_spec(spec_self)
    ev_totem = pob_worker.evaluate_spec(spec_totem)
    assert ev_self.ok and ev_totem.ok
    # Without holdEmbers, Spell Totem Ember Fusillade would cast at ~1.75-2.5/s; with holdEmbers it stays < 1.65/s!
    assert ev_totem.stats.speed < 1.65, f"Spell Totem Ember Fusillade bypassed holdEmbers: speed={ev_totem.stats.speed}"

    # 2. Quality +0.1%/Q MUST NOT boost Ember Fusillade statSet=3 (Beam)!
    spec_beam_q0 = {
        **spec_self,
        "skills": [{"gems": [{"name": "Ember Fusillade", "level": 20, "quality": 0, "statSet": 3}]}],
    }
    spec_beam_q20 = {
        **spec_self,
        "skills": [{"gems": [{"name": "Ember Fusillade", "level": 20, "quality": 20, "statSet": 3}]}],
    }
    ev_b0 = pob_worker.evaluate_spec(spec_beam_q0)
    ev_b20 = pob_worker.evaluate_spec(spec_beam_q20)
    assert ev_b0.ok and ev_b20.ok
    assert ev_b20.stats.average_damage == pytest.approx(ev_b0.stats.average_damage, rel=1e-4)

    # 3. Sibling hover-cap skill geometry uses eff_dur as fuse_s
    g_ef = resolve_skill_geometry("Ember Fusillade", eval_stats=_stats(skill_duration=1.1))
    assert g_ef.fuse_s == pytest.approx(1.1)


# ---------------------------------------------------------------------------
# 71. `unpoisoned_target_bonus`: 4.0s BasePoisonDuration, First Sting bootstrap guard,
#     and Rust patch_data EnemyPoisoned condition parity
# ---------------------------------------------------------------------------

def test_v339_c7_unpoisoned_target_4s_duration_first_sting_and_rust_cond(gd, pob_worker):
    from poe2_engine import patch_data as pdm

    # 1. 4.0s BasePoisonDuration (GC[78]): 20% poison chance @ 2.0/s gives 1 - 0.8^8 = 0.832 >= 0.70
    #    (under stale 2.0s duration it gave 1 - 0.8^4 = 0.590 < 0.70!)
    arc = gd.find_gem("Arc")
    cfg_4s, _ = verifier.witness_earned_config(
        {}, arc, [], [], _stats(poison_chance=20.0, speed=2.0, poison_dps=0.0),
        group_witnesses=[GroupWitness(1, "Main", "Arc", poison_chance=20.0, speed=2.0)], game_data=gd,
    )
    assert cfg_4s.get("conditionEnemyPoisoned") is True

    # 2. First Sting (PS[6300], GraphId 6088, +50% poison chance ONLY vs non-poisoned):
    #    0%-base-poison build MUST NOT bootstrap permanent conditionEnemyPoisoned=True on final pass!
    fs_node = next((nid for nid, nd in gd.nodes.items() if str(nd.get("name", "")).strip() == "First Sting"), None)
    if fs_node is not None:
        la = gd.find_gem("Lightning Arrow")
        bow = {"slot": "Weapon 1", "raw": "Rarity: Normal\nWarmonger Bow\n"}
        spec_fs = {
            "classId": 4, "ascendancyId": 0, "level": 90, "nodes": [fs_node], "items": [bow],
            "mainSocketGroup": 1,
            "skills": [{"label": "Main", "enabled": True, "gems": [{"name": "Lightning Arrow", "level": 20}]}],
            "config": {"enemyIsBoss": "Pinnacle"},
        }
        rep_fs = verifier.verify_build_spec(pob_worker, gd, spec_fs, la, one_button=True)
        assert not rep_fs.witnessed_config.get("conditionEnemyPoisoned"), (
            "0%-base-poison build with First Sting must NOT latch permanent conditionEnemyPoisoned=True"
        )

    # 3. patch_data.compile_build_spec emits BOTH econds["Poisoned"] and conds["EnemyPoisoned"]
    if pdm.is_native_available():
        pd = pdm.load_patch_data()
        try:
            comp = pdm.compile_build_spec(pd, {
                "classId": 4, "level": 90, "main_gem": "Poisonburst Arrow",
                "config": {"conditionEnemyPoisoned": True},
            })
            assert pd.lookup_cond("Poisoned") in comp.enemy_conditions
            ep_id = pd.lookup_cond("EnemyPoisoned")
            if ep_id >= 0:
                assert ep_id in comp.conditions
        finally:
            pd.close()


# ---------------------------------------------------------------------------
# 72. `temporal_chains_slow`: zero Blasphemy QoL score while unverified,
#     and Blasphemy -41% Curse-Effect cut in experimental mode
# ---------------------------------------------------------------------------

def test_v339_c7_temporal_chains_no_blasphemy_qol_and_41pct_cut(gd, monkeypatch):
    from poe2_engine import official_credit, scoring

    arc = gd.find_gem("Arc")
    tier = BUDGET_TIERS["endgame"]
    st_plain = _stats(effective_dps=200_000.0, total_ehp=30_000.0, phys_max_hit=10_000.0, min_ele_max_hit=10_000.0)
    st_blasp_tc = replace(st_plain, active_buffs=["Blasphemy", "Temporal Chains"], blasphemy_curses=["Temporal Chains"])
    # 1. Official mode: Blasphemy + Temporal Chains earns ZERO Blasphemy automation_qol_bonus and auto_qol = 5.0!
    sc_plain = scoring.score_evaluation(
        EvaluationResult(ok=True, stats=st_plain, character_level=95, class_name="Witch", ascendancy_name="Lich", main_skill_name="Arc", used_passives=0, used_ascendancy=0),
        tier, arc, 50.0, playstyle="softcore",
    )
    sc_tc = scoring.score_evaluation(
        EvaluationResult(ok=True, stats=st_blasp_tc, character_level=95, class_name="Witch", ascendancy_name="Lich", main_skill_name="Arc", used_passives=0, used_ascendancy=0),
        tier, arc, 50.0, playstyle="softcore",
    )
    assert sc_tc.qol_score == pytest.approx(sc_plain.qol_score)
    assert not sim._has_credited_blasphemy_qol(st_blasp_tc, sim.delivery_buffs(st_blasp_tc))
    # Blasphemy + Despair STILL gets Blasphemy QoL credit!
    st_blasp_desp = replace(st_plain, active_buffs=["Blasphemy", "Despair"], blasphemy_curses=["Despair"])
    assert sim._has_credited_blasphemy_qol(st_blasp_desp, sim.delivery_buffs(st_blasp_desp))
    sc_desp = scoring.score_evaluation(
        EvaluationResult(ok=True, stats=st_blasp_desp, character_level=95, class_name="Witch", ascendancy_name="Lich", main_skill_name="Arc", used_passives=0, used_ascendancy=0),
        tier, arc, 50.0, playstyle="softcore",
    )
    assert sc_desp.qol_score > sc_plain.qol_score + 4.0

    # 2. Experimental mode: Blasphemy + Temporal Chains requires blasphemy_aura_exit AND applies 0.59x Curse Effect!
    real_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda r, *a, **k: r in ("temporal_chains_slow", "blasphemy_aura_exit") or real_allowed(r, *a, **k),
    )
    prep_blasp = sim._PreparedBossSetup(st_blasp_tc, arc, 1.0, "softcore", False, "standard", None, None, None)
    assert prep_blasp.base_boss_interval_mult == pytest.approx(1.0 + 0.15 * 0.59, rel=1e-6)


# ---------------------------------------------------------------------------
# 73. `weapon_set_and_skill_change_time`: Rust native_funnel Greentusk aux_e == 0.0 parity
# ---------------------------------------------------------------------------

def test_v339_c7_weapon_swap_rust_funnel_greentusk_aux_e_parity(gd):
    from poe2_engine.native_funnel import build_verified_skill_meta
    from poe2_engine.rotation_optimizer import WEAPON_OR_SKILL_SWAP_SECONDS

    gl = gd.find_gem("Glacial Lance")
    spec = {
        "classId": 4, "level": 90, "mainSocketGroup": 1,
        "items": [{"slot": "Weapon 2", "raw": "Rarity: UNIQUE\nGreentusk\nSpiked Buckler\n"}],
        "skills": [{"gems": [{"name": "Glacial Lance", "level": 20}]}],
    }
    meta = build_verified_skill_meta(spec, gd, gl, baseline_stats=_stats(speed=2.0))
    assert meta.aux_e == pytest.approx(float(WEAPON_OR_SKILL_SWAP_SECONDS))
    assert meta.aux_e == 0.0


# ===========================================================================
# Commit 8 (Waves P & Q — 12 Priority-3 Official Leak Closures & Rust Parity)
# ===========================================================================

# ---------------------------------------------------------------------------
# 74. `long_fuse_detonation_only`: solo Planned Fuse blocked + map fuse_s scaled
# ---------------------------------------------------------------------------

def test_v339_c8_planned_fuse_blocks_solo_grenade_and_scales_long_fuse_map_delay(gd, pob_worker):
    from poe2_engine.skill_geometry import resolve_skill_geometry

    xbow = {
        "slot": "Weapon 1",
        "raw": "Rarity: RARE\nTest Crossbow\nTense Crossbow\n--------\nAdds 200 to 400 Physical Damage\n+200 to Strength\n+200 to Dexterity\n",
    }
    merc = gd.find_class("Mercenary")
    eg = gd.find_gem("Explosive Grenade")
    spec_solo_base = {
        "classId": merc.id, "ascendancyId": 0, "level": 90, "nodes": [], "items": [xbow], "mainSocketGroup": 1,
        "skills": [{"label": "Main", "enabled": True, "gems": [{"name": "Explosive Grenade", "level": 20}]}],
        "config": {"enemyIsBoss": "Pinnacle"},
    }
    spec_solo_pf = {
        **spec_solo_base,
        "skills": [{"label": "Main", "enabled": True, "gems": [{"name": "Explosive Grenade", "level": 20}, {"name": "Planned Fuse", "level": 20}]}],
    }
    spec_det_pf = {
        **spec_solo_pf,
        "skills": [
            spec_solo_pf["skills"][0],
            {"label": "Detonator", "enabled": True, "gems": [{"name": "Explosive Shot", "level": 20}]},
        ],
    }
    spec_1b_det_pf = {
        **spec_det_pf,
        "skills": [{**spec_det_pf["skills"][0], "oneButton": True}, spec_det_pf["skills"][1]],
    }
    ev_base = pob_worker.evaluate_spec(spec_solo_base)
    ev_solo_pf = pob_worker.evaluate_spec(spec_solo_pf)
    ev_det_pf = pob_worker.evaluate_spec(spec_det_pf)
    ev_1b_pf = pob_worker.evaluate_spec(spec_1b_det_pf)
    assert ev_base.ok and ev_solo_pf.ok and ev_det_pf.ok and ev_1b_pf.ok
    assert ev_base.stats.average_damage > 0
    # Solo Planned Fuse (no Detonator) AND 1-button Planned Fuse MUST deal 0 explosion damage (cannot explode on timer)!
    assert ev_solo_pf.stats.average_damage == 0.0
    assert ev_1b_pf.stats.average_damage == 0.0
    # With a separate armed active-set Detonator in 2-button mode, Planned Fuse gives >= 1.40x detonation damage
    # (slightly >1.40x on Physical hits because larger hits lose less to boss Armour mitigation):
    assert ev_det_pf.stats.average_damage == pytest.approx(1.40 * ev_base.stats.average_damage, rel=0.05)
    assert ev_det_pf.stats.average_damage >= 1.38 * ev_base.stats.average_damage
    # Verifier rejects solo Planned Fuse cleanly with hard violation!
    rep_solo = verifier.verify_build_spec(pob_worker, gd, spec_solo_pf, eg, one_button=False)
    assert not rep_solo.valid and "planned_fuse_without_detonator" in rep_solo.hard_violations
    rep_det = verifier.verify_build_spec(pob_worker, gd, spec_det_pf, eg, one_button=False)
    assert rep_det.valid

    # Map fuse_s scaling: Long Fuse II (+70% DetonationTime) scales skill_geometry.fuse_s by 1.70x!
    spec_lf2 = {
        **spec_solo_base,
        "skills": [{"label": "Main", "enabled": True, "gems": [{"name": "Explosive Grenade", "level": 20}, {"name": "Long Fuse II", "level": 20}]}],
    }
    ev_lf2 = pob_worker.evaluate_spec(spec_lf2)
    assert ev_lf2.ok and ev_lf2.stats.detonation_time_mult == pytest.approx(1.70, rel=1e-3)
    g_base = resolve_skill_geometry("Explosive Grenade", eval_stats=ev_base.stats)
    g_lf2 = resolve_skill_geometry("Explosive Grenade", eval_stats=ev_lf2.stats)
    assert g_base.fuse_s > 0.0 and g_lf2.fuse_s == pytest.approx(g_base.fuse_s * 1.70, rel=0.01)


# ---------------------------------------------------------------------------
# 75. `herald_ailment_triggers`: Official spread gate, 4.0s poison, Elemental Confluence, unpaid Heralds
# ---------------------------------------------------------------------------

def test_v339_c8_herald_spread_official_gate_4s_poison_confluence_and_spirit(gd):
    from poe2_engine import energy_trigger, optimizer
    from poe2_engine.research_search import experiment

    assert sim.POISON_SECONDS == pytest.approx(4.0)
    assert "elemental confluence" in energy_trigger.NO_AILMENTS
    strike = gd.find_gem("Viper Strike")
    # Multi-stack steady poison_dps=20k (20k*4=80k >= 29k) with weak single poison first_poison_dps=5k (5k*4=20k < 29k)
    st_weak_single = _stats(
        active_buffs=["Herald of Plague"], poison_dps=20_000.0, first_poison_dps=5_000.0,
        first_ailment_dps=5_000.0, ailment_seconds=4.0,
    )
    st_lethal_single = replace(st_weak_single, first_poison_dps=8_000.0, first_ailment_dps=8_000.0)
    # Official mode: zero spread credit for BOTH Herald of Plague and Strike Splash!
    assert sim._spread_reach(strike, st_lethal_single, 1.0) == 0.0
    assert sim._spread_reach(strike, _stats(strikes_deal_splash=True), 1.0) == 0.0
    # Experimental mode: single-poison check blocks weak single poison and credits lethal single poison!
    with experiment({"herald_ailment_triggers"}):
        assert sim._spread_reach(strike, st_weak_single, 1.0) == 0.0
        assert sim._spread_reach(strike, st_lethal_single, 1.0) == pytest.approx(1.25 * 1.8)
    # Official Spirit selection strips unpaid Herald of Ice, Ash, Thunder, Plague (keeps Herald of Blood!)
    for h_name in ("Herald of Ice", "Herald of Ash", "Herald of Thunder", "Herald of Plague"):
        assert optimizer._spirit_gem_zero_official_credit(h_name, strike, eval_stats=st_lethal_single) is True
    assert optimizer._spirit_gem_zero_official_credit("Herald of Blood", strike, eval_stats=st_lethal_single) is False
    # verifier blocks conditionEnemyChilled when Elemental Confluence is linked!
    comet = gd.find_gem("Comet")
    ec_sup = gd.find_gem("Elemental Confluence")
    cfg_ec, _ = verifier.witness_earned_config(
        {}, comet, [], [], _stats(speed=2.0),
        group_witnesses=[GroupWitness(1, "Main", "Comet", chill_chance=100.0, speed=2.0)],
        supports=[ec_sup], game_data=gd,
    )
    assert not cfg_ec.get("conditionEnemyChilled")


# ---------------------------------------------------------------------------
# 76. `corpse_for_clear_skill`: Devour/Beetle Swarm in requires_corpse + direct map first_corpse_seconds
# ---------------------------------------------------------------------------

def test_v339_c8_corpse_clear_devour_beetle_and_direct_map_first_corpse_delay(gd):
    from poe2_engine.rotation_optimizer import requires_corpse

    for ge_id in ("WyvernDevourPlayer", "BeetleSwarmPlayer", "BitterDeadPlayer", "CorpsewadeCorpseCloudPlayer"):
        assert requires_corpse(SimpleNamespace(granted_effect_id=ge_id)) is True
    pr = gd.find_gem("Profane Ritual")
    fb = gd.find_gem("Fireball")
    st = _stats(effective_dps=100_000.0, speed=2.0, move_speed_mod=1.0)
    # Direct simulate_map_run with a corpse clear_gem MUST pay first_corpse_seconds delay!
    rep_corpse = sim.simulate_map_run(st, main_gem=fb, clear_gem=pr, runs=5, seed=77)
    rep_direct = sim.simulate_map_run(st, main_gem=fb, clear_gem=fb, runs=5, seed=77)
    assert rep_corpse.pack_clear_seconds > rep_direct.pack_clear_seconds + 5.0


# ---------------------------------------------------------------------------
# 77. `conditional_triggered_parts`: Shadow Assault Shade Dash & Shred Ice Fragments official gate
# ---------------------------------------------------------------------------

def test_v339_c8_conditional_triggered_parts_shadow_assault_shred_and_conqueror_dagger(gd, pob_worker):
    from poe2_engine.research_search import experiment

    dagger = {
        "slot": "Weapon 1",
        "raw": "Rarity: RARE\nTest Dagger\nGlass Shank\n--------\nAdds 80 to 150 Physical Damage\n+200 to Dexterity\n+200 to Intelligence\n",
    }
    spec_sa = {
        "classId": 1, "ascendancyId": 0, "level": 90, "nodes": [], "items": [dagger],
        "mainSocketGroup": 1, "includeGroupWitness": True,
        "skills": [{"label": "Main", "enabled": True, "includeInFullDPS": True, "gems": [{"name": "Shadow Assault", "level": 20}]}],
        "config": {"enemyIsBoss": "Pinnacle"},
    }
    ev_off = pob_worker.evaluate_spec(spec_sa)
    assert ev_off.ok and ev_off.stats.effective_dps > 0
    with experiment({"conditional_triggered_parts"}):
        ev_exp = pob_worker.evaluate_spec(spec_sa)
        assert ev_exp.ok
        # Official mode strips Shade Dash (~79% of DPS!), so experimental Shadow Assault is > 2x Official!
        assert ev_exp.stats.effective_dps > ev_off.stats.effective_dps * 2.0
    # Restored to Official after context exit:
    ev_off2 = pob_worker.evaluate_spec(spec_sa)
    assert ev_off2.stats.effective_dps == pytest.approx(ev_off.stats.effective_dps, rel=1e-5)


# ---------------------------------------------------------------------------
# 78. `burn_time_on_fresh_packs`: Traps pay whole uses + hybrid Poison subtraction fix
# ---------------------------------------------------------------------------

def test_v339_c8_burn_time_traps_whole_uses_and_hybrid_poison_fresh_burn(gd):
    # 1. Traps, Warcries, and player-cast trigger-tagged Spells MUST NOT be treated as _only_triggered!
    for player_cast_name in ("Shrapnel Trap", "Freezing Trap", "Poison Trap", "Infernal Cry"):
        g = gd.find_gem(player_cast_name)
        assert not sim._only_triggered(g), f"{player_cast_name} must pay whole uses and fresh burn!"
        assert sim._use_seconds(g, _stats(speed=2.0), 1.0) == pytest.approx(0.5)
    # Purely persistent/meta trigger (Cast on Critical) stays _only_triggered:
    coc = gd.find_gem("Cast on Critical")
    assert sim._only_triggered(coc) is True

    # 2. Hybrid Ignite+Poison: steady ignite_dps > single-use first_ailment_dps MUST NOT clamp poison to 0!
    st_hyb = _stats(
        effective_dps=100_000.0, ailment_dps=100_000.0, first_ailment_dps=30_000.0, first_poison_dps=15_000.0,
        ailment_seconds=4.0, ignite_dps=40_000.0, poison_dps=60_000.0,
        poison_stacks_max=4.0, poison_chance=100.0, crit_chance=0.0, crit_multiplier=1.0,
    )
    _, burns = sim._fresh_burn(st_hyb, 1.0)
    # Multi-use Poison MUST stack cleanly above single-use burn!
    assert burns[3] > burns[0] * 1.4
    # Fallback without first_poison_dps ALSO does not clamp to 0 when ignite_dps > first_ailment_dps:
    _, burns_fb = sim._fresh_burn(replace(st_hyb, first_poison_dps=0.0), 1.0)
    assert burns_fb[3] > burns_fb[0] * 1.4


# ---------------------------------------------------------------------------
# 79. `boss_start_damage_reduction`: interleaved waystone route resets boss_hp & b_elapsed on portal retry
# ---------------------------------------------------------------------------

def test_v339_c8_boss_start_dr_interleaved_portal_retry_resets_hp_and_taper(gd):
    arc = gd.find_gem("Arc")
    # Build a tiny single-boss interleaved route where the player dies on portal 1 after dealing damage,
    # then verify a 2-portal retry takes strictly longer than a 1-shot no-death kill (because boss_hp & b_elapsed reset!).
    route = {
        "name": "TestBossRetry",
        "steps": [
            {
                "index": 1, "kind": "boss", "incoming_m": 5.0,
                "enemies": [{"life": 1_200_000.0, "count": 1, "attack_test_min": 5000.0, "attack_test_max": 5000.0}],
                "enemy_level": 79,
            }
        ],
    }
    st_fragile = _stats(
        effective_dps=200_000.0, life=1200.0, energy_shield=0.0, phys_max_hit=1200.0, min_ele_max_hit=1200.0,
        evasion=0.0, evade_chance=0.0, speed=2.0,
    )
    st_tanky = replace(st_fragile, life=50_000.0, phys_max_hit=50_000.0, min_ele_max_hit=50_000.0)
    r_frag = sim._simulate_interleaved_waystone_route(st_fragile, route, main_gem=arc, runs=10, seed=42)
    r_tank = sim._simulate_interleaved_waystone_route(st_tanky, route, main_gem=arc, runs=10, seed=42)
    # Fragile build dies and retries fresh full-HP boss with fresh 0.14->1.0 taper -> strictly longer boss_seconds or lower completion!
    assert r_frag.deathless_rate < 1.0
    assert (r_frag.completion_rate < r_tank.completion_rate) or (r_frag.boss_seconds > r_tank.boss_seconds + 10.0)


# ---------------------------------------------------------------------------
# 80. `elemental_sundering_needs_ailments` & `snap_ailment_supply`:
#     element scaling (14.29/5.72/5.10), real supplier billing, Flame Wall check, solo map block
# ---------------------------------------------------------------------------

def test_v339_c8_snap_and_elemental_sundering_element_scaling_billing_and_solo_map_block(gd):
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle, is_pure_multi_ailment_consumer

    es_gem = gd.find_gem("Elemental Sundering")
    snap_gem = gd.find_gem("Snap")
    assert is_pure_multi_ailment_consumer(es_gem) and is_pure_multi_ailment_consumer(snap_gem)

    st = _stats(effective_dps=1_000_000.0, average_damage=500_000.0, speed=2.0, mana=1000.0, mana_regen=200.0, consumes_freeze=True)
    main_cold = GroupWitness(index=1, label="Main", gem_name="Elemental Sundering", speed=2.0, stat_set=2, weapon_set=1)
    # 1. Wrong-element scaling: Fire supplier (5.10x) vs Cold (14.29x) scales down by ~5.10/14.29!
    spark_sh = GroupWitness(index=2, label="Primer", gem_name="Spark", speed=4.0, shock_chance=100.0, weapon_set=1)
    fire_ig = GroupWitness(index=2, label="Primer", gem_name="Fireball", speed=4.0, ignite_chance=100.0, weapon_set=1)
    paid_sh = evaluate_paid_boss_cycle(es_gem, [], st, [main_cold, spark_sh], game_data=gd)
    paid_ig = evaluate_paid_boss_cycle(es_gem, [], st, [main_cold, fire_ig], game_data=gd)
    assert paid_sh.realized_paid_dps < 0.45 * st.effective_dps  # 5.72/14.29 = 0.40x, NOT 1.0x!
    assert paid_ig.realized_paid_dps < paid_sh.realized_paid_dps  # 5.10 < 5.72
    # 2. Flame Wall with Elemental Focus or 0 ignite_chance earns ZERO hardcoded 0.75/s!
    fw_blocked = GroupWitness(index=2, label="Util", gem_name="Flame Wall", gems=["Flame Wall", "Elemental Focus"], speed=2.0, ignite_chance=100.0, weapon_set=1)
    assert evaluate_paid_boss_cycle(es_gem, [], st, [main_cold, fw_blocked], game_data=gd).realized_paid_dps == 0.0
    fw_zero = GroupWitness(index=2, label="Util", gem_name="Flame Wall", gems=["Flame Wall"], speed=2.0, ignite_chance=0.0, weapon_set=1)
    assert evaluate_paid_boss_cycle(es_gem, [], st, [main_cold, fw_zero], game_data=gd).realized_paid_dps == 0.0
    # 3. Off-weapon-set primer is ignored!
    spark_ws2 = replace(spark_sh, weapon_set=2)
    assert evaluate_paid_boss_cycle(es_gem, [], st, [main_cold, spark_ws2], game_data=gd).realized_paid_dps == 0.0
    # 4. Solo Snap & solo Elemental Sundering with combo_rotation_mult=0.0 are ineligible and get rot=0.0 (NO map pack leak)!
    for g in (snap_gem, es_gem):
        opt = sim.PackClearOption(mode="main", gem=g, stats=st, combo_rotation_mult=0.0)
        assert opt.eligible_for_clear() is False, f"Solo {g.name} must not be eligible for pack clear!"
        prep_opt = sim._prepare_clear_option(opt)
        assert prep_opt[7] == 0.0, f"Solo {g.name} leaked pack clear sk_up*rot={prep_opt[7]}!"
        assert prep_opt[1] == 1.0, f"Solo {g.name} leaked pack clear dps={prep_opt[1]}!"


# ---------------------------------------------------------------------------
# 81. `stacks_of_worn_uniques`: XML dropUnearnedDefaults, SwarmsAdvance, & inDemonForm=False
# ---------------------------------------------------------------------------

def test_v339_c8_stacks_of_worn_uniques_xml_swarms_advance_and_demon_form_guards(gd, pob_worker):
    # 1. Veilpiercer exported to XML (stripped of Placeholder tags) MUST still get 0 Dark Whispers on evaluate_xml & inspect_xml!
    veil = (
        "Rarity: UNIQUE\nVeilpiercer\nAmethyst Ring\n--------\n"
        "You have 10% increased Chaos Damage per Dark Whisper\n"
    )
    spec_veil = {
        "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "config": {}, "mainSocketGroup": 1,
        "includeExports": True,
        "items": [{"slot": "Ring 1", "raw": veil}],
        "skills": [{"gems": [{"name": "Chaos Bolt", "level": 20}]}, {"gems": [{"name": "Despair", "level": 20}]}],
    }
    spec_plain = {**spec_veil, "items": [{"slot": "Ring 1", "raw": "Rarity: NORMAL\nAmethyst Ring\n"}]}
    ev_plain = pob_worker.evaluate_spec(spec_plain)
    ev_veil = pob_worker.evaluate_spec(spec_veil)
    assert ev_plain.ok and ev_veil.ok and ev_veil.pob_xml
    assert ev_veil.stats.effective_dps == pytest.approx(ev_plain.stats.effective_dps, rel=1e-5)
    # Strip any <Placeholder .../> lines from XML to simulate desktop/poe.ninja XML import!
    import re
    raw_xml = re.sub(r"<Placeholder[^>]*/>", "", ev_veil.pob_xml)
    ev_xml = pob_worker.evaluate_xml(raw_xml)
    insp_xml = pob_worker.inspect_xml(raw_xml)
    assert ev_xml.ok and insp_xml.get("ok")
    assert ev_xml.stats.effective_dps == pytest.approx(ev_plain.stats.effective_dps, rel=1e-5)
    assert float(insp_xml["stats"]["effectiveDPS"]) == pytest.approx(ev_plain.stats.effective_dps, rel=1e-5)

    # 2. Demon Form: default inDemonForm MUST be False (zero free +25% Cast Speed at 0 Demonflame stacks!)
    witch = gd.find_class("Witch")
    inf = gd.find_ascendancy(witch, "Infernalist")
    all_inf = [nid for nid, nd in gd.nodes.items() if str(nd.get("ascendancyName", "")) == "Infernalist"]
    spec_df_default = {
        "classId": witch.id, "ascendancyId": inf.id, "level": 90, "nodes": all_inf, "items": [], "mainSocketGroup": 1,
        "skills": [{"gems": [{"name": "Arc", "level": 20}]}, {"gems": [{"name": "Demon Form", "level": 20}]}],
        "config": {"enemyIsBoss": "Pinnacle"},
    }
    spec_df_on = {**spec_df_default, "config": {"enemyIsBoss": "Pinnacle", "inDemonForm": True}}
    ev_df_def = pob_worker.evaluate_spec(spec_df_default)
    ev_df_on = pob_worker.evaluate_spec(spec_df_on)
    assert ev_df_def.ok and ev_df_on.ok
    assert ev_df_on.stats.speed > ev_df_def.stats.speed * 1.15, "inDemonForm=False by default must not grant free Demon Form Cast Speed!"

    # 3. Queen's Procession: default multiplierSwarmsAdvance MUST be 0 (NOT PoB2's placeholder 50 = >= +100% MORE Damage!)
    spec_qp = {
        "classId": witch.id, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [{"gems": [{"name": "Queen's Procession", "level": 20}]}],
        "config": {"enemyIsBoss": "Pinnacle"},
    }
    ev_qp_def = pob_worker.evaluate_spec(spec_qp)
    ev_qp_0 = pob_worker.evaluate_spec({**spec_qp, "config": {"enemyIsBoss": "Pinnacle", "multiplierSwarmsAdvance": 0}})
    ev_qp_50 = pob_worker.evaluate_spec({**spec_qp, "config": {"enemyIsBoss": "Pinnacle", "multiplierSwarmsAdvance": 50}})
    assert ev_qp_def.ok and ev_qp_0.ok and ev_qp_50.ok and ev_qp_def.stats.effective_dps > 0
    assert ev_qp_def.stats.effective_dps == pytest.approx(ev_qp_0.stats.effective_dps, rel=1e-5)
    assert ev_qp_50.stats.effective_dps > 1.90 * ev_qp_def.stats.effective_dps


# ---------------------------------------------------------------------------
# 82. `pin_and_pacify`: zero permanent 100% conditionEnemyPinned on Pinnacle bosses
# ---------------------------------------------------------------------------

def test_v339_c8_pin_and_pacify_blocks_permanent_pinnacle_pinned_config(gd):
    from poe2_engine import audit, combat_mechanics, optimizer
    from poe2_engine.research_search import experiment

    la = gd.find_gem("Lightning Arrow")
    st_pin = _stats(pin_buildup_avg=50.0, speed=3.0)
    gw_pin = GroupWitness(1, "Main", "Lightning Arrow", pin_buildup_avg=50.0, pin_buildup_per_use=50.0, speed=3.0)
    # 1. Official mode: verifier, optimizer, and restrict_unproven_config ALL block conditionEnemyPinned!
    v_off, _ = verifier.witness_earned_config({}, la, [], [], st_pin, group_witnesses=[gw_pin], game_data=gd)
    assert "conditionEnemyPinned" not in v_off and "conditionPinnedEnemyRecently" not in v_off
    inf_off = optimizer.infer_earned_config({}, la, [], [], eval_stats=st_pin, group_witnesses=[gw_pin])
    assert "conditionEnemyPinned" not in inf_off and "conditionPinnedEnemyRecently" not in inf_off
    dirty = {"conditionEnemyPinned": True, "conditionPinnedEnemyRecently": True}
    combat_mechanics.restrict_unproven_config(dirty, la)
    assert "conditionEnemyPinned" not in dirty and "conditionPinnedEnemyRecently" not in dirty
    # 2. Experimental mode: pin_and_pacify opens cleanly!
    with experiment({"pin_and_pacify"}):
        v_exp, _ = verifier.witness_earned_config({}, la, [], [], st_pin, group_witnesses=[gw_pin], game_data=gd)
        assert v_exp.get("conditionEnemyPinned") is True


# ---------------------------------------------------------------------------
# 83. `shattering_palm_explosion_rate`: threshold scaling on low-hit strikes
# ---------------------------------------------------------------------------

def test_v339_c8_shattering_palm_threshold_scaling_and_rust_parity(gd, pob_worker):
    # Low-damage staff (strike hit << 12,788 L20 threshold) MUST get strictly lower explosion/strike ratio
    # than a high-damage staff (strike hit >= 12,788 L20 threshold)!
    low_staff = {"slot": "Weapon 1", "raw": "Rarity: RARE\nLow Staff\nWrapped Quarterstaff\n--------\nAdds 50 to 80 Physical Damage\n"}
    high_staff = {"slot": "Weapon 1", "raw": "Rarity: RARE\nHigh Staff\nWrapped Quarterstaff\n--------\nAdds 18000 to 22000 Physical Damage\n"}
    base = {
        "classId": 1, "ascendancyId": 0, "level": 90, "nodes": [], "mainSocketGroup": 1, "includeGroupWitness": True,
        "skills": [{"enabled": True, "includeInFullDPS": True, "gems": [{"name": "Shattering Palm", "level": 20}]}],
        "config": {"enemyIsBoss": "Pinnacle"},
    }
    ev_lo = pob_worker.evaluate_spec({**base, "items": [low_staff]})
    ev_hi = pob_worker.evaluate_spec({**base, "items": [high_staff]})
    assert ev_lo.ok and ev_hi.ok
    ratio_lo = ev_lo.stats.effective_dps / max(1.0, ev_lo.stats.combined_dps)
    ratio_hi = ev_hi.stats.effective_dps / max(1.0, ev_hi.stats.combined_dps)
    # High hit crosses 12,788 threshold -> full 1-per-2-strikes explosion share; low hit needs many strikes -> tiny explosion share!
    assert ratio_hi > 1.8 and ratio_lo < 1.25


# ---------------------------------------------------------------------------
# 84. `charge_lost_to_a_dodge`: staged divisors, Gathering Storm, & Official 1.0 full charge loss
# ---------------------------------------------------------------------------

def test_v339_c8_charge_lost_staged_divisors_gathering_storm_and_official_full_loss(gd, monkeypatch):
    from poe2_engine import official_credit

    # 1. Gathering Storm is in CHARGED_SKILLS
    assert "Gathering Storm" in sim.CHARGED_SKILLS
    # 2. Staged channel-release skills divide stage-tick speed by max_stages when release_speed==0
    st = _stats(speed=6.0, release_speed=0.0)
    assert sim._uses_per_second(gd.find_gem("Supercharged Slam"), st) == pytest.approx(2.0)
    assert sim._uses_per_second(gd.find_gem("Detonating Arrow"), st) == pytest.approx(1.5)
    assert sim._uses_per_second(gd.find_gem("Worldcutter"), st) == pytest.approx(2.0)
    assert sim._uses_per_second(gd.find_gem("Crushing Earth"), st) == pytest.approx(1.5)
    # 3. Official mode: Flameblast dodge roll loses 100% of unfinished charge (1.0), NOT unverified 0.5!
    fb = gd.find_gem("Flameblast")
    clk_off = sim._UseClock(fb, _stats(speed=10.0), 0.0, True, 0.25)
    assert clk_off.lost == pytest.approx(1.0)
    real_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda r, *a, **k: r == "charge_lost_to_a_dodge" or real_allowed(r, *a, **k),
    )
    clk_exp = sim._UseClock(fb, _stats(speed=10.0), 0.0, True, 0.25)
    assert clk_exp.lost == pytest.approx(0.5)


# ===========================================================================
# Commit 9 (Audit Waves R & S — 13 Priority-3 Rules)
# ===========================================================================


# ---------------------------------------------------------------------------
# 85. `rain_bolt_spread`: Icestorm statSet 2 spread fallback, 1-storm Official
#     vs 3-storm Experimental, storm_keeps_falling gate & p_dt budget check
# ---------------------------------------------------------------------------

def test_v339_c9_rain_bolt_spread_icestorm_statset2_official_1_storm_and_p_dt_budget(gd, pob_worker):
    from poe2_engine import optimizer
    from poe2_engine.research_search import experiment
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle

    ice = gd.find_gem("Icestorm")
    # 1. `_default_stat_set_for_gem` MUST pin Icestorm to statSet=1 even when has_freeze_enabler=True!
    assert optimizer._default_stat_set_for_gem(ice, has_freeze_enabler=True) == 1
    # 2. Direct probe of Icestorm statSet=2 ("Improved Bolt") MUST still apply bolt-spread reduction (NOT 6.67 hits/s spam)!
    base_spec = {
        "classId": 1, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "config": {"enemyIsBoss": "Pinnacle"},
    }
    ev_s1 = pob_worker.evaluate_spec({
        **base_spec, "skills": [{"gems": [{"name": "Icestorm", "level": 20, "statSet": 1}]}],
    })
    ev_s2 = pob_worker.evaluate_spec({
        **base_spec, "skills": [{"gems": [{"name": "Icestorm", "level": 20, "statSet": 2}]}],
    })
    assert ev_s1.ok and ev_s2.ok
    rate_s1 = ev_s1.stats.total_dps / max(1e-9, ev_s1.stats.average_damage)
    rate_s2 = ev_s2.stats.total_dps / max(1e-9, ev_s2.stats.average_damage)
    # Official 1-storm Icestorm statSet 1: (1/0.15) * ((9+5)/26)^2 = 1.933/s (NOT 5.80/s 3-storm!)
    assert rate_s1 == pytest.approx((1.0 / 0.15) * ((14.0 / 26.0) ** 2), rel=0.02)
    # StatSet 2 (radius=18, fallback storm=26, baseDelay=0.15): (1/0.15) * ((18+5)/26)^2 = 5.217/s (< 6.667/s unspread!)
    assert rate_s2 == pytest.approx((1.0 / 0.15) * ((23.0 / 26.0) ** 2), rel=0.02)
    assert rate_s2 < 6.0
    # 3. Experimental 3-storm Icestorm opens cleanly and restores afterward
    with experiment({"rain_bolt_spread"}):
        ev_s1_exp = pob_worker.evaluate_spec({
            **base_spec, "skills": [{"gems": [{"name": "Icestorm", "level": 20, "statSet": 1}]}],
        })
        assert ev_s1_exp.ok
        rate_exp = ev_s1_exp.stats.total_dps / max(1e-9, ev_s1_exp.stats.average_damage)
        assert rate_exp == pytest.approx(3.0 * rate_s1, rel=0.02)
    # 4. `storm_keeps_falling` partner `p_dt` budget check: when raw_util_overhead + partner_frac + 1/(speed*falls) > 1,
    #    `p_dt` MUST NOT be zeroed out even under experimental `rain_bolt_spread`!
    fs = gd.find_gem("Firestorm")
    main_fs = GroupWitness(index=1, label="Main", gem_name="Firestorm", speed=0.22)
    curse = GroupWitness(index=2, label="Curse", gem_name="Flammability", speed=1.0, is_curse=True)
    partner = GroupWitness(index=3, label="Combo (Exposure)", gem_name="Solar Orb", speed=0.5)
    st_fs = _stats(effective_dps=100_000.0, speed=0.22, skill_duration=6.0, storm_seconds=6.0)
    # 1/(0.22*6.0)=0.758, raw_util=0.068 (sum=0.826<=1 -> storm_keeps_falling=True), partner_frac=2/(4+2)=0.333 -> total=1.159 > 1!
    with experiment({"rain_bolt_spread"}):
        paid_over = evaluate_paid_boss_cycle(fs, [], st_fs, [main_fs, curse, partner], gd)
        paid_no_partner = evaluate_paid_boss_cycle(fs, [], st_fs, [main_fs, curse], gd)
        assert paid_over.duty_cycle_mult < paid_no_partner.duty_cycle_mult * 0.90


# ---------------------------------------------------------------------------
# 86. `covenant_zone_and_tribute`: Official suppresses Beidat/Ghorr/K'Tash
#     free 100% GlobalEffect buffs; Beidat Mana & Ghorr Life drain billed when active
# ---------------------------------------------------------------------------

def test_v339_c9_covenant_official_suppression_and_beidat_ghorr_drain(gd, pob_worker):
    from poe2_engine.research_search import experiment

    witch = gd.find_class("Witch")
    inf = gd.find_ascendancy(witch, "Infernalist")
    # 1. Beidat Mana drain (5%/s + 25%/30s) and Ghorr Life drain (5%/s + standing_life_degen) when active
    st_beidat = _stats(mana=2000.0, speed=1.0, mana_cost=10.0, active_buffs=["Covenant of Beidat"])
    assert st_beidat.effective_mana_drain_per_sec(1.0) == pytest.approx(10.0 + 0.05 * 2000.0 + 0.25 * 2000.0 / 30.0, rel=1e-4)
    st_ghorr = _stats(
        life=3000.0, energy_shield=0.0, mana=1000.0, mana_unreserved=1000.0, speed=1.0, life_cost=0.0,
        life_regen=40.0, fire_res=75.0, cold_res=75.0, lightning_res=75.0, chaos_res=75.0,
        phys_max_hit=20000.0, min_ele_max_hit=40000.0, chaos_max_hit=20000.0,
        active_buffs=["Covenant of Ghorr"],
    )
    assert st_ghorr.effective_life_drain_per_sec(1.0) == pytest.approx(0.05 * 3000.0, rel=1e-4)
    hc_ghorr = sim.run_deterministic_hc_stress_test(st_ghorr, tier_name="endgame")
    assert "standing_life_degen" in hc_ghorr.failed_checks

    # 2. Live PoB2: Infernalist allocating Covenant of Beidat MUST earn 0% free MORE Spell DPS in Official mode,
    #    and +15% MORE Spell DPS only under experimental `covenant_zone_and_tribute`!
    all_inf = [nid for nid, nd in gd.nodes.items() if str(nd.get("ascendancyName", "")) == "Infernalist"]
    spec_cov = {
        "classId": witch.id, "ascendancyId": inf.id, "level": 90, "nodes": all_inf, "items": [], "mainSocketGroup": 1,
        "skills": [{"gems": [{"name": "Arc", "level": 20}]}, {"gems": [{"name": "Covenant of Beidat", "level": 20}]}],
        "config": {"enemyIsBoss": "Pinnacle"},
    }
    ev_off = pob_worker.evaluate_spec(spec_cov)
    assert ev_off.ok and "Covenant of Beidat" not in (ev_off.stats.active_buffs or [])
    with experiment({"covenant_zone_and_tribute"}):
        ev_exp = pob_worker.evaluate_spec(spec_cov)
        assert ev_exp.ok
        assert ev_exp.stats.effective_dps == pytest.approx(1.15 * ev_off.stats.effective_dps, rel=0.02)
        assert "Covenant of Beidat" in (ev_exp.stats.active_buffs or [])
    # Cleanly suppressed again after leaving experiment:
    ev_off2 = pob_worker.evaluate_spec(spec_cov)
    assert ev_off2.stats.effective_dps == pytest.approx(ev_off.stats.effective_dps, rel=1e-5)


# ---------------------------------------------------------------------------
# 87. `own_second_part`: Official blocks solo Earthquake Aftershock RageHit,
#     Shield Wall + Earthquake delayed Aftershock, & skill_profiles_v2 statSet 2 trap
# ---------------------------------------------------------------------------

def test_v339_c9_own_second_part_solo_rage_shatter_gate_and_statset_pins(gd):
    from poe2_engine import optimizer, skill_profiles
    from poe2_engine.rage_actions import rage_schedule
    from poe2_engine.research_search import experiment

    # 1. Solo Earthquake MUST NOT attach delayed Aftershock RageHit in Official mode (only under experiment)!
    eq = gd.find_gem("Earthquake")
    st_eq = _stats(speed=1.5, hit_chance=100.0, rage_on_hit=4.0, maximum_rage=30.0, can_gain_rage=True)
    gw_eq = GroupWitness(
        index=1, label="Main", gem_name="Earthquake", speed=1.5, own_dps=50_000.0, hit_chance=100.0,
        rage_on_hit=4.0, detonation_damage=200_000.0, detonation_limit=4, detonation_time=4.0,
    )
    sched_off = rage_schedule(eq, st_eq, [gw_eq], gd)
    assert sched_off is not None and all(h.patch_limit == 0 for a in sched_off.actions for h in a.hits)
    with experiment({"own_second_part"}):
        sched_exp = rage_schedule(eq, st_eq, [gw_eq], gd)
        assert sched_exp is not None and any(h.patch_limit == 4 for a in sched_exp.actions for h in a.hits)

    # 2. `_default_stat_set_for_gem` pins delayed-part skills to statSet 1 (even if skill_profiles_v2 exists!)
    for name in ("Earthquake", "Stormcaller Arrow", "Siege Cascade", "Ice Shards"):
        assert optimizer._default_stat_set_for_gem(gd.find_gem(name)) == 1, name
    # Explosive Spear: statSet 1 without Frenzy, statSet 3 (Frenzy-Charged) with Frenzy, NEVER mislabeled statSet 2!
    es = gd.find_gem("Explosive Spear")
    assert optimizer._default_stat_set_for_gem(es, has_frenzy_charges=False) == 1
    assert optimizer._default_stat_set_for_gem(es, has_frenzy_charges=True) == 3
    assert skill_profiles.classify_part_condition("Explosion", "", es.description or "") != "frenzy_charges"
    assert skill_profiles.classify_part_condition("Frenzy-Charged", "", es.description or "") == "frenzy_charges"


# ---------------------------------------------------------------------------
# 88. `breach_flame_uptime` / `dark_whispers_boss_contact` / `demon_form_weapon_transition`:
#     Direct XML imports neutralize omitted purpleFlameStacks=10 & Unbound/Infusion flags
# ---------------------------------------------------------------------------

def test_v339_c9_direct_xml_neutralizes_omitted_purple_flames_and_unverified_flags(gd, pob_worker):
    import re

    # 1. Acolyte of Chayula XML with <Input name="purpleFlameStacks"/> STRIPPED MUST still get 0 stacks on evaluate_xml & inspect_xml!
    spec_ch = {
        "classId": 10, "ascendancyId": 3, "level": 90, "nodes": [50098], "items": [], "mainSocketGroup": 1,
        "includeExports": True,
        "skills": [{"gems": [{"name": "Comet", "level": 20}]}, {"gems": [{"name": "Into the Breach", "level": 20}]}],
        "config": {"enemyIsBoss": "Pinnacle", "purpleFlameStacks": 0},
    }
    ev_zero = pob_worker.evaluate_spec(spec_ch)
    ev_ten = pob_worker.evaluate_spec({**spec_ch, "config": {"enemyIsBoss": "Pinnacle", "purpleFlameStacks": 10}})
    assert ev_zero.ok and ev_ten.ok and ev_zero.pob_xml and ev_ten.stats.effective_dps > ev_zero.stats.effective_dps * 1.4
    xml_omitted = re.sub(r'<Input[^>]*name="purpleFlameStacks"[^>]*/>', "", ev_zero.pob_xml)
    ev_xml = pob_worker.evaluate_xml(xml_omitted)
    insp_xml = pob_worker.inspect_xml(xml_omitted)
    assert ev_xml.ok and insp_xml.get("ok")
    assert ev_xml.stats.effective_dps == pytest.approx(ev_zero.stats.effective_dps, rel=1e-4)
    assert float(insp_xml["stats"]["effectiveDPS"]) == pytest.approx(ev_zero.stats.effective_dps, rel=1e-4)

    # 2. Invoker XML with <Input name="Unbound" boolean="true"/> MUST be neutralized on evaluate_xml!
    monk = gd.find_class("Monk")
    inv = gd.find_ascendancy(monk, "Invoker")
    spec_inv = {
        "classId": monk.id, "ascendancyId": inv.id, "level": 90, "nodes": [64031], "items": [], "mainSocketGroup": 1,
        "includeExports": True,
        "skills": [{"gems": [{"name": "Eye of Winter", "level": 20}]}, {"gems": [{"name": "Unbound Avatar", "level": 20}]}],
        "config": {"enemyIsBoss": "Pinnacle"},
    }
    ev_inv_off = pob_worker.evaluate_spec(spec_inv)
    ev_inv_on = pob_worker.evaluate_spec({**spec_inv, "config": {"enemyIsBoss": "Pinnacle", "Unbound": True}})
    assert ev_inv_off.ok and ev_inv_on.ok and ev_inv_on.pob_xml
    assert ev_inv_on.stats.effective_dps > ev_inv_off.stats.effective_dps * 1.4
    ev_inv_xml = pob_worker.evaluate_xml(ev_inv_on.pob_xml)
    assert ev_inv_xml.ok and ev_inv_xml.stats.effective_dps == pytest.approx(ev_inv_off.stats.effective_dps, rel=1e-4)


# ---------------------------------------------------------------------------
# 89. `grasp_of_darkness_explosion`: Blade of Night Ambushing cache trap closed
# ---------------------------------------------------------------------------

def test_v339_c9_blade_of_night_ambushing_classified_and_pinned_to_statset_1(gd):
    from poe2_engine import optimizer, skill_profiles

    assert skill_profiles.classify_part_condition("Ambushing", "", "") == "stealth"
    bon = gd.find_gem("Blade of Night")
    assert optimizer._default_stat_set_for_gem(bon) == 1
    # Even if a cached SkillProfile has best=statSet 2 ("Ambushing"), active_record() MUST return base (statSet 1)!
    base_rec = skill_profiles.SubSkillRecord(1, "Blade of Night", 1, "Normal Strikes", 1, "", 3210.0, {"Physical": 1.0}, {})
    amb_rec = skill_profiles.SubSkillRecord(1, "Blade of Night", 2, "Ambushing", 1, "", 4226.0, {"Physical": 1.0}, {})
    prof = skill_profiles.SkillProfile(bon.id, bon.name, best=amb_rec, base=base_rec, payoff_condition="stealth", parts=(base_rec, amb_rec))
    assert prof.active_record().stat_set == 1


# ---------------------------------------------------------------------------
# 90. `living_bomb_fire_pickup`: solo Living Bomb 0 map clear, hit_chance & mana
#     hardening, Incinerate statSet 2 witness, & synergy zero unverified flags
# ---------------------------------------------------------------------------

def test_v339_c9_living_bomb_solo_map_block_cycle_hardening_and_incinerate_set2(gd, pob_worker):
    from poe2_engine import synergy
    from poe2_engine.research_search import experiment
    from poe2_engine.rotation_optimizer import living_bomb_cycle

    lb = gd.find_gem("Living Bomb")
    # 1. Solo Living Bomb MUST get 0 pack uptime and ineligible PackClearOption!
    st_lb = _stats(effective_dps=200_000.0, speed=1.6, mana=500.0)
    assert sim._skill_pack_uptime_factor(lb, st_lb, has_hitting_partner=False) == 0.0
    opt_solo = sim.PackClearOption(mode="main", gem=lb, stats=st_lb, combo_rotation_mult=0.0)
    assert opt_solo.eligible_for_clear() is False
    prep_solo = sim._prepare_clear_option(opt_solo)
    assert prep_solo[7] == 0.0 and prep_solo[1] == 1.0

    # 2. `living_bomb_cycle` accounts for partner hit_chance and single-cast mana affordability (and Official gate!)
    low_acc = GroupWitness(index=2, label="Combo", gem_name="Spark", speed=2.0, average_damage=60_000.0, hit_chance=50.0, mana_cost=50.0)
    full_acc = replace(low_acc, hit_chance=100.0)
    unaffordable = replace(full_acc, mana_cost=900.0)
    assert living_bomb_cycle(st_lb, [full_acc]) is None  # Official mode blocked!
    with experiment({"living_bomb_fire_pickup"}):
        assert living_bomb_cycle(st_lb, [unaffordable]) is None
        _, _, hits_100 = living_bomb_cycle(st_lb, [full_acc])
        _, _, hits_50 = living_bomb_cycle(st_lb, [low_acc])
        assert hits_100 == 3 and hits_50 == 5  # ceil(142606/60000)=3 vs ceil(142606/30000)=5!

    # 3. `synergy.py` fire_infusion emits ZERO unverified conditionInfusionConsumedRecently / conditionEnemyIgnited!
    comet = gd.find_gem("Comet")
    pairs = synergy.get_synergy_graph(gd).candidate_combo_partners(comet)
    for cp in pairs:
        if cp.mechanic == "fire_infusion":
            assert not (cp.earned_config or {}).get("conditionInfusionConsumedRecently")
            assert not (cp.earned_config or {}).get("conditionEnemyIgnited")

    # 4. External XML / witness of Incinerate statSet=2 ("Ignited Ground") detects infusionElement="fire" & base DPS!
    ev_inc2 = pob_worker.evaluate_spec({
        "classId": 1, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "includeGroupWitness": True,
        "skills": [{"gems": [{"name": "Incinerate", "level": 20, "statSet": 2}]}],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert ev_inc2.ok and ev_inc2.group_witnesses
    assert ev_inc2.group_witnesses[0].infusion_element == "fire"
    assert ev_inc2.group_witnesses[0].infusion_base_dps > 0.0


# ---------------------------------------------------------------------------
# 91. `siphon_fire_pickup`: Official Spirit pools exclude Siphon Elements &
#     experimental rotation uses gem-witnessed siphon_fire (7% @ 20q, no 0.15 cap)
# ---------------------------------------------------------------------------

def test_v339_c9_siphon_elements_official_spirit_gate_and_experimental_20q_rate(gd):
    from poe2_engine import optimizer
    from poe2_engine.research_search import experiment
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle

    comet = gd.find_gem("Comet")
    # 1. Official mode excludes 30-Spirit Siphon Elements from Spirit compatibility & flags it zero official credit!
    assert optimizer._spirit_buff_compatible("Siphon Elements", comet) is False
    assert optimizer._spirit_gem_zero_official_credit("Siphon Elements", comet) is True
    with experiment({"siphon_fire_pickup"}):
        assert optimizer._spirit_buff_compatible("Siphon Elements", comet) is True
        assert optimizer._spirit_gem_zero_official_credit("Siphon Elements", comet) is False

    # 2. Experimental `siphon_fire_pickup` reads `gw.siphon_fire` (7% @ 20q > 5% @ 0q, no artificial 0.15 cap!)
    st_c = _stats(effective_dps=100_000.0, speed=5.0, ignite_chance=100.0)
    main_c = GroupWitness(index=1, label="Main", gem_name="Comet", speed=5.0, stat_set=2)
    siph_q0 = GroupWitness(index=2, label="Spirit", gem_name="Siphon Elements", is_reservation=True, siphon_fire=5.0)
    siph_q20 = replace(siph_q0, siphon_fire=7.0)
    # Using Fireball statSet 3 (Firebolts) via fallback path where `selected` is None:
    fb = gd.find_gem("Fireball")
    main_fb = GroupWitness(index=1, label="Main", gem_name="Fireball", speed=5.0, stat_set=3)
    with experiment({"siphon_fire_pickup"}):
        p_q0 = evaluate_paid_boss_cycle(fb, [], st_c, [main_fb, siph_q0], gd)
        p_q20 = evaluate_paid_boss_cycle(fb, [], st_c, [main_fb, siph_q20], gd)
        assert p_q20.duty_cycle_mult >= p_q0.duty_cycle_mult


# ---------------------------------------------------------------------------
# 92. `unbound_cross_ailments`: audit.py flags Unbound even on Invoker officially
# ---------------------------------------------------------------------------

def test_v339_c9_audit_flags_unbound_on_invoker_officially(gd, tmp_path):
    import base64
    import json
    import zlib
    from poe2_engine import audit

    xml = (
        '<PathOfBuilding><Build level="90" className="Monk" ascendClassName="Invoker" mainSocketGroup="1"/>'
        '<Skills><SkillSet><Skill enabled="true"><Gem nameSpec="Eye of Winter" level="20" enabled="true"/></Skill></SkillSet></Skills>'
        '<Tree activeSpec="1"><Spec nodes="64031"/></Tree>'
        '<Items><ItemSet id="1"/></Items>'
        '<Config activeConfigSet="1"><ConfigSet id="1"><Input name="Unbound" boolean="true"/></ConfigSet></Config>'
        '</PathOfBuilding>'
    )
    pob_code = base64.urlsafe_b64encode(zlib.compress(xml.encode("utf-8"))).decode("ascii")
    bdir = tmp_path / "builds"
    bdir.mkdir()
    (bdir / "inv_test.json").write_text(json.dumps({
        "id": "inv_test", "class": "Monk", "ascendancy": "Invoker", "mainSkill": "Eye of Winter",
        "pobCode": pob_code,
    }), encoding="utf-8")
    rep = audit.audit_site_exports(bdir, gd)
    assert any("Unbound on Invoker" in msg for msg in rep.violations.get("unverified_config_flag", []))


# ---------------------------------------------------------------------------
# 93. `visage_overlap`: Oracle tree_optimizer no longer awards +3.0 bias to
#     unverified Converging Paths / Moment of Vulnerability
# ---------------------------------------------------------------------------

def test_v339_c9_oracle_tree_optimizer_removes_unverified_converging_paths_bias():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "src" / "poe2_engine" / "tree_optimizer.py").read_text(encoding="utf-8")
    assert '"converging paths"' not in src.lower()
    assert '"moment of vulnerability"' not in src.lower()


# ===========================================================================
# COMMIT 10 TESTS (Audit Waves T & U — Final 12 `unverified_hypothesis` Rules)
# ===========================================================================


# ---------------------------------------------------------------------------
# 94. `hollow_focus_cull_and_boneshatter_boss_proxy` & `molten_forge_anvil_strike`
#     & `frost_wall_explicit_crystal_destroyer` & `projectile_chain_fork_off_destructible_objects`:
#     skill_profiles classification + `_default_stat_set_for_gem` statSet=1 pins + HeavyStun/Charge filter
# ---------------------------------------------------------------------------

def test_v339_c10_cache_trap_pins_and_heavy_stun_filter(gd):
    from poe2_engine import optimizer
    from poe2_engine.skill_profiles import classify_part_condition
    from poe2_engine.synergy import ComboPair

    # 1. `classify_part_condition` classifies all Wave T & Wave U conditional secondary parts
    assert classify_part_condition("Shockwave", "", "Strikes enemies Primed for Stun to trigger a Shockwave") != ""
    assert classify_part_condition("Shockwave", "", "Striking the Anvil creates a Shockwave") != ""
    assert classify_part_condition("Shockwave", "", "Destroy the bells to emit a Shockwave") != ""
    assert classify_part_condition("Final Burst", "", "Creates cascading ice waves ending in a Final Burst") != ""
    assert classify_part_condition("Wall", "", "Creates Ice Crystals that explode when destroyed") != ""
    assert classify_part_condition("Beam", "", "Fires an arrow that releases lightning beams at nearby enemies") != ""
    assert classify_part_condition("Shards", "", "Fires an icy arrow that sprays shards in a cone behind the target") != ""

    # 2. `_default_stat_set_for_gem` pins ALL 9 Wave T/U cache-trap skills strictly to statSet 1 officially!
    for name in (
        "Boneshatter",
        "Molten Forge",
        "Hollow Focus",
        "Glacial Cascade",
        "Glacial Bolt",
        "Grim Pillars",
        "Lightning Arrow",
        "Ice Shot",
    ):
        g = gd.find_gem(name)
        if g is not None:
            assert optimizer._default_stat_set_for_gem(g) == 1, f"{name} must stay pinned to statSet 1"

    # 3. `infer_earned_config` MUST NOT leak raw `conditionEnemyHeavyStunned` from combo pairs!
    bs = gd.find_gem("Boneshatter")
    rs = gd.find_gem("Rolling Slam")
    fake_cp = ComboPair(
        main_skill="Boneshatter",
        partner_skill="Rolling Slam",
        mechanic="heavy_stun",
        role="setup_debuff",
        include_partner_in_full_dps=False,
        rotation_dps_mult=0.85,
        earned_config={"conditionEnemyHeavyStunned": True},
    )
    cfg = optimizer.infer_earned_config(
        {}, bs, [], [{"label": "Combo (Rolling Slam)", "gems": [{"name": "Rolling Slam", "level": 20}]}],
        combo_pair=fake_cp,
    )
    assert not cfg.get("conditionEnemyHeavyStunned"), "raw combo_pair must not inject conditionEnemyHeavyStunned"


# ---------------------------------------------------------------------------
# 95. `hollow_focus_bell_strike`: Official DealNoDamage on Hollow Focus statSet 2
#     + secondary FullDPS block + Experimental toggle restores Shockwave
# ---------------------------------------------------------------------------

def test_v339_c10_hollow_focus_official_zero_credit_and_experimental_control(gd, pob_worker):
    from poe2_engine.research_search import experiment
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle

    qstaff = {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Staff\nWrapped Quarterstaff\n--------\nImplicits: 0\nAdds 50 to 90 Physical Damage\n"}
    spec_solo = {
        "classId": 6, "ascendancyId": 0, "level": 90, "nodes": [], "items": [qstaff], "mainSocketGroup": 1,
        "skills": [{"gems": [{"name": "Ice Strike", "level": 20, "quality": 0}], "includeInFullDPS": True}],
        "config": {"enemyIsBoss": "Pinnacle"},
    }
    spec_with_hf = {
        **spec_solo,
        "includeGroupWitness": True,
        "skills": [
            {"gems": [{"name": "Ice Strike", "level": 20, "quality": 0}], "includeInFullDPS": True},
            {"gems": [{"name": "Hollow Focus", "level": 20, "quality": 0, "statSet": 2}], "includeInFullDPS": True},
        ],
    }
    ev_solo = pob_worker.evaluate_spec(spec_solo)
    ev_hf_off = pob_worker.evaluate_spec(spec_with_hf)
    assert ev_solo.ok and ev_hf_off.ok and ev_solo.stats.effective_dps > 0.0
    # Official mode: Hollow Focus statSet 2 deals ZERO damage (no +22.2% weapon-speed FullDPS leak!)
    assert ev_hf_off.stats.effective_dps == pytest.approx(ev_solo.stats.effective_dps, rel=0.01)
    assert any(w.gem_name == "Hollow Focus" for w in (ev_hf_off.group_witnesses or ())), "Hollow Focus must be witnessed"

    # Experimental control: opening `hollow_focus_bell_strike` restores Hollow Focus statSet 2 shockwave damage!
    with experiment({"hollow_focus_bell_strike"}):
        ev_hf_exp = pob_worker.evaluate_spec(spec_with_hf)
        assert ev_hf_exp.ok and ev_hf_exp.stats.effective_dps > ev_solo.stats.effective_dps * 1.05

    # Secondary FullDPS guard in Python ALSO strips synthetic Hollow Focus FullDPS officially!
    is_gem = gd.find_gem("Ice Strike")
    st_comb = _stats(effective_dps=122_000.0, full_dps=122_000.0, speed=2.0, mana=1000.0, mana_regen=200.0)
    gws = [
        GroupWitness(index=1, label="Main", gem_name="Ice Strike", own_dps=100_000.0, speed=2.0, included_in_full_dps=True),
        GroupWitness(index=2, label="Bell", gem_name="Hollow Focus", granted_effect_id="HollowFocusPlayer",
                     own_dps=22_000.0, speed=2.0, is_reservation=True, included_in_full_dps=True),
    ]
    paid = evaluate_paid_boss_cycle(is_gem, [], st_comb, gws, game_data=gd)
    assert paid.realized_paid_dps <= 100_000.0 + 1.0


# ---------------------------------------------------------------------------
# 96. `kelari_command_hits`, `kelari_beetle_supply`, `ruzhan_brand_limit`:
#     Command Mana billing, Short Fuse II Official clamp, 1-Button block, map beetle cap
# ---------------------------------------------------------------------------

def test_v339_c10_djinn_command_mana_short_fuse_clamp_and_one_button_block(gd, pob_worker):
    from poe2_engine.research_search import experiment
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
    from poe2_engine.sim import _skill_pack_uptime_factor
    from poe2_engine.synergy import is_one_button_skill

    # 1. Kelari & Ruzhan live PoBWorker probes MUST export real Command Mana > 0 (not 0.0!)
    ev_kel = pob_worker.evaluate_spec({
        "classId": 3, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [{"gems": [{"name": "Kelari, the Tainted Sands", "level": 20, "quality": 0}], "includeInFullDPS": True, "autoBestMinionSkill": True}],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert ev_kel.ok and ev_kel.stats.mana_cost >= 30.0, f"Kelari must bill real Command Mana, got {ev_kel.stats.mana_cost}"

    ev_ruz_plain = pob_worker.evaluate_spec({
        "classId": 3, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [{"gems": [{"name": "Ruzhan, the Blazing Sword", "level": 20, "quality": 0}], "includeInFullDPS": True, "autoBestMinionSkill": True}],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    ev_ruz_sf = pob_worker.evaluate_spec({
        "classId": 3, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [{"gems": [{"name": "Ruzhan, the Blazing Sword", "level": 20, "quality": 0}, {"name": "Short Fuse II", "level": 20, "quality": 0}], "includeInFullDPS": True, "autoBestMinionSkill": True}],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert ev_ruz_plain.ok and ev_ruz_sf.ok
    assert ev_ruz_plain.stats.mana_cost >= 25.0, f"Ruzhan must bill real Command Mana, got {ev_ruz_plain.stats.mana_cost}"
    # Official mode: Short Fuse II CANNOT exploit unverified 3/DetonationTime cap to raise Ruzhan's DPS!
    assert ev_ruz_sf.stats.effective_dps <= ev_ruz_plain.stats.effective_dps * 1.01
    # Experimental control: opening `ruzhan_brand_limit` allows Short Fuse II to raise brand explosion rate!
    with experiment({"ruzhan_brand_limit"}):
        ev_ruz_sf_exp = pob_worker.evaluate_spec({
            "classId": 3, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
            "skills": [{"gems": [{"name": "Ruzhan, the Blazing Sword", "level": 20, "quality": 0}, {"name": "Short Fuse II", "level": 20, "quality": 0}], "includeInFullDPS": True, "autoBestMinionSkill": True}],
            "config": {"enemyIsBoss": "Pinnacle"},
        })
        assert ev_ruz_sf_exp.ok and ev_ruz_sf_exp.stats.effective_dps > ev_ruz_plain.stats.effective_dps * 1.15

    # 2. 1-Button mode blocks Command-only Djinn & Kelari's Malediction!
    for dname in ("Kelari, the Tainted Sands", "Ruzhan, the Blazing Sword", "Kelari's Malediction"):
        dgem = gd.find_gem(dname)
        assert dgem is not None
        ok_1b, _ = is_one_button_skill(dgem, game_data=gd)
        assert not ok_1b, f"{dname} must not pass is_one_button_skill"
    kel_gem = gd.find_gem("Kelari, the Tainted Sands")
    paid_1b = evaluate_paid_boss_cycle(kel_gem, [], _stats(effective_dps=50_000.0, minion_speed=0.2, mana_cost=37.0), [], gd, one_button=True)
    assert paid_1b.duty_cycle_mult == 0.0

    # 3. Kelari's Malediction map-clear rate cap: 2 / 0.9s = 2.222/s vs 12 beetles/s limit (<= 0.20x of uncapped 12/s!)
    mal_gem = gd.find_gem("Kelari's Malediction")
    up_mal = _skill_pack_uptime_factor(mal_gem, _stats(active_minion_limit=12, minion_speed=1.0))
    assert up_mal == pytest.approx((2.0 / 0.9) / 12.0, rel=0.02)


# ---------------------------------------------------------------------------
# 97. Systemic Secondary `includeInFullDPS=True` Bypass Closure (Wave T + U):
#     Kelari's Malediction (22x), Elemental Sundering (7.2x), Living Bomb (4.28x),
#     Frozen Locus (2.69x), Frost Wall (+24.7%) + solo 1-btn Frost Wall (duty=0)
# ---------------------------------------------------------------------------

def test_v339_c10_secondary_full_dps_bypasses_and_solo_frost_wall(gd):
    from poe2_engine.rotation_optimizer import (
        evaluate_paid_boss_cycle,
        is_living_bomb_skill,
        requires_crystal_break,
    )

    # 1. Solo 1-button Frost Wall must return duty=0 (requires explicit crystal break)
    fw = gd.find_gem("Frost Wall")
    assert requires_crystal_break(fw) is True
    paid_fw = evaluate_paid_boss_cycle(
        fw, [], _stats(effective_dps=200_000.0, speed=1.25, mana=1000.0, mana_regen=200.0),
        [GroupWitness(index=1, label="Main", gem_name="Frost Wall", own_dps=200_000.0, speed=1.25)],
        game_data=gd, one_button=True,
    )
    assert paid_fw.duty_cycle_mult == 0.0 and paid_fw.realized_paid_dps == 0.0

    # 2. Untether is recognized alongside Living Bomb
    assert is_living_bomb_skill("Untether") is True
    assert is_living_bomb_skill("Living Bomb") is True
    assert is_living_bomb_skill("Fireball") is False

    # 3. Secondary includeInFullDPS=True unpaid groups MUST be stripped down to main skill DPS!
    arc = gd.find_gem("Arc")
    cases = [
        ("Kelari's Malediction", "CorpseBeetlesPlayer", 1_800_000.0, 1),
        ("Elemental Sundering", "ElementalSunderingPlayer", 600_000.0, 2),
        ("Living Bomb", "LivingBombPlayer", 320_000.0, 1),
        ("Frozen Locus", "FrozenLocusPlayer", 170_000.0, 2),
        ("Frost Wall", "FrostWallPlayer", 50_000.0, 1),
    ]
    for sec_name, sec_ge, sec_dps, sec_ss in cases:
        st_inflated = _stats(
            effective_dps=100_000.0 + sec_dps,
            full_dps=100_000.0 + sec_dps,
            speed=2.0, mana=1000.0, mana_regen=200.0,
        )
        gws = [
            GroupWitness(index=1, label="Main", gem_name="Arc", own_dps=100_000.0, speed=2.0, included_in_full_dps=True),
            GroupWitness(index=2, label="Sneaky", gem_name=sec_name, granted_effect_id=sec_ge,
                         own_dps=sec_dps, speed=1.0, stat_set=sec_ss, included_in_full_dps=True),
        ]
        paid = evaluate_paid_boss_cycle(arc, [], st_inflated, gws, game_data=gd)
        assert paid.realized_paid_dps <= 100_000.0 + 1.0, f"secondary {sec_name} leaked FullDPS: {paid.realized_paid_dps}"


# ---------------------------------------------------------------------------
# 98. `frost_wall_friendly_hit_herald_of_chayula_decay` &
#     `herald_of_chayula_decay_to_soulrend_extraction`:
#     Decay XML paper-padding strips + WS2 / 1-button Essence Drain free Decay guard!
# ---------------------------------------------------------------------------

def test_v339_c10_decay_xml_strips_and_ws2_one_button_essence_drain_guard(gd, pob_worker):
    from poe2_engine import audit

    # 1. audit.POTENTIAL_PADDING_KEYS covers all 4 Decay padding keys
    for key in ("decayConsumed", "conditionEnemyAlwaysDecayed", "decayInflictedPerSecond", "heraldOfChayulaDecay"):
        assert key in audit.POTENTIAL_PADDING_KEYS

    # 2. Live PoBWorker: external XML with conditionEnemyAlwaysDecayed=true / decayInflictedPerSecond=5000 MUST be stripped!
    ev_se_solo = pob_worker.evaluate_spec({
        "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [{"gems": [{"name": "Soul Extraction", "level": 20, "quality": 0}], "includeInFullDPS": True}],
        "config": {"enemyIsBoss": "Pinnacle"},
        "includeExports": True,
    })
    assert ev_se_solo.ok and ev_se_solo.pob_xml and ev_se_solo.stats.effective_dps > 0.0
    xml_padded = ev_se_solo.pob_xml.replace(
        "</ConfigSet>",
        '<Input name="conditionEnemyAlwaysDecayed" boolean="true"/>'
        '<Input name="decayInflictedPerSecond" number="5000"/>'
        "</ConfigSet>",
    )
    ev_se_xml = pob_worker.evaluate_xml(xml_padded)
    assert ev_se_xml.ok
    assert ev_se_xml.stats.effective_dps == pytest.approx(ev_se_solo.stats.effective_dps, rel=0.02)

    # 3. Live PoBWorker: 1-button Soul Extraction + uncast secondary Essence Drain MUST NOT leak +81.5% free Decay!
    ev_se_1b_ed = pob_worker.evaluate_spec({
        "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [
            {"gems": [{"name": "Soul Extraction", "level": 20, "quality": 0}], "includeInFullDPS": True, "oneButton": True},
            {"gems": [{"name": "Essence Drain", "level": 20, "quality": 0}], "includeInFullDPS": False},
        ],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert ev_se_1b_ed.ok
    assert ev_se_1b_ed.stats.effective_dps == pytest.approx(ev_se_solo.stats.effective_dps, rel=0.02)

    # 4. Live PoBWorker: Weapon Set 2 (inactive) Essence Drain MUST NOT leak +81.5% free Decay onto WS1 Soul Extraction!
    ev_se_ws2_ed = pob_worker.evaluate_spec({
        "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "activeWeaponSet": 1,
        "skills": [
            {"gems": [{"name": "Soul Extraction", "level": 20, "quality": 0}], "includeInFullDPS": True, "set1": True, "set2": False},
            {"gems": [{"name": "Essence Drain", "level": 20, "quality": 0}], "includeInFullDPS": False, "set1": False, "set2": True},
        ],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert ev_se_ws2_ed.ok
    assert ev_se_ws2_ed.stats.effective_dps == pytest.approx(ev_se_solo.stats.effective_dps, rel=0.02)

    # Positive control: active WS1 Essence Drain in 2-button mode DOES feed Decay cleanly!
    ev_se_2b_ed = pob_worker.evaluate_spec({
        "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [
            {"gems": [{"name": "Soul Extraction", "level": 20, "quality": 0}], "includeInFullDPS": True},
            {"gems": [{"name": "Essence Drain", "level": 20, "quality": 0}], "includeInFullDPS": False},
        ],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert ev_se_2b_ed.ok and ev_se_2b_ed.stats.effective_dps > ev_se_solo.stats.effective_dps * 1.4


# ---------------------------------------------------------------------------
# 99. `projectile_chain_fork_off_destructible_objects` &
#     `tempest_bell_elemental_sundering_ailment_proxy`:
#     Exsanguinate tendrils geometry (~6.5 coverage vs old 3.25) +
#     Elemental Sundering 1.6 m blast radius & Molten Forge 1.0 s fall delay
# ---------------------------------------------------------------------------

def test_v339_c10_exsanguinate_geometry_and_primitive_radii(gd):
    from poe2_engine.mechanic_primitives import extract_mechanic_primitives
    from poe2_engine.sim import _skill_coverage_factor
    from poe2_engine.skill_geometry import resolve_skill_geometry

    # 1. Exsanguinate must NOT be misclassified as utility_buff (range=0.0, cov=3.25)!
    geo = resolve_skill_geometry("Exsanguinate")
    assert geo is not None
    assert geo.archetype != "utility_buff"
    assert geo.range_m >= 5.5
    assert geo.projectiles >= 3
    assert geo.chain >= 2
    cov = _skill_coverage_factor(gd.find_gem("Exsanguinate"), geometry=geo)
    assert cov >= 5.5, f"Exsanguinate pack coverage regressed: {cov}"

    # 2. Elemental Sundering blast_radius_m == 1.6 m (NOT 5.0 m Pulse) and Molten Forge expand_delay_s == 1.0 s
    cat = extract_mechanic_primitives()
    es_payoffs = [p for p in cat.payoffs if p.source_name == "Elemental Sundering"]
    assert es_payoffs and es_payoffs[0].blast_radius_m == pytest.approx(1.6, abs=0.05)
    mf = cat.destructible_objects.get("Molten Forge")
    assert mf is not None and mf.expand_delay_s == pytest.approx(1.0, abs=0.05)


# ===========================================================================
# Commit 11 — Waves V & W (All 30 `verified` + 2 `disproved` Rules)
# ===========================================================================


# ---------------------------------------------------------------------------
# 100. `tempest_bell_strike_shockwave`: Quarterstaff + Strike + same weapon_set gate
# ---------------------------------------------------------------------------

def test_v339_c11_tempest_bell_quarterstaff_strike_and_weapon_set_gate(gd):
    from poe2_engine.driver_payoff import detect_payoff_context
    from poe2_engine.rotation_optimizer import evaluate_tier1_proxy_rotation

    bell_gw_ws2 = GroupWitness(
        index=2, label="Combo (Tempest Bell)", gem_name="Tempest Bell",
        own_dps=180_000.0, average_damage=90_000.0, speed=2.0, mana_cost=50.0, weapon_set=2,
    )
    bell_gw_ws1 = GroupWitness(
        index=2, label="Combo (Tempest Bell)", gem_name="Tempest Bell",
        own_dps=180_000.0, average_damage=90_000.0, speed=2.0, mana_cost=50.0, weapon_set=1,
    )
    st = _stats(effective_dps=200_000.0, speed=3.0, average_damage=66_667.0, mana_cost=20.0, mana_regen=300.0)

    # Non-strike / non-Quarterstaff skills MUST earn 0 shockwave DPS even on the same weapon set!
    for bad_name in ("Lightning Arrow", "Rapid Shot", "Sunder"):
        bad_gem = gd.find_gem(bad_name)
        assert bad_gem is not None
        gw_bad = GroupWitness(
            index=1, label="Main Skill", gem_name=bad_name,
            own_dps=200_000.0, average_damage=66_667.0, speed=3.0, mana_cost=20.0, weapon_set=1,
        )
        res_ws2 = evaluate_tier1_proxy_rotation(bad_gem, st, [gw_bad, bell_gw_ws2], game_data=gd)
        res_ws1 = evaluate_tier1_proxy_rotation(bad_gem, st, [gw_bad, bell_gw_ws1], game_data=gd)
        assert res_ws2 is None or (not res_ws2.active and res_ws2.bonus_dps == 0.0)
        assert res_ws1 is None or (not res_ws1.active and res_ws1.bonus_dps == 0.0)
        ctx = detect_payoff_context(
            gd, bad_gem,
            [{"gems": [{"name": bad_name}]}, {"gems": [{"name": "Tempest Bell"}]}],
        )
        assert ctx is None or ctx.rule_id != "tempest_bell_strike_shockwave"

    # Cross-weapon-set Ice Strike (WS1) + Tempest Bell (WS2) MUST earn 0!
    ice_strike = gd.find_gem("Ice Strike")
    gw_is = GroupWitness(
        index=1, label="Main Skill", gem_name="Ice Strike",
        own_dps=200_000.0, average_damage=66_667.0, speed=3.0, mana_cost=20.0, weapon_set=1,
    )
    res_cross = evaluate_tier1_proxy_rotation(ice_strike, st, [gw_is, bell_gw_ws2], game_data=gd)
    assert res_cross is None or (not res_cross.active and res_cross.bonus_dps == 0.0)

    # Positive control: same-weapon-set Quarterstaff Strike (Ice Strike WS1 + Tempest Bell WS1) earns Tier 1 credit!
    res_ok = evaluate_tier1_proxy_rotation(ice_strike, st, [gw_is, bell_gw_ws1], game_data=gd)
    assert res_ok is not None and res_ok.active and res_ok.tier == 1
    assert res_ok.rule_id == "tempest_bell_strike_shockwave" and res_ok.bonus_dps > 0.0
    ctx_ok = detect_payoff_context(
        gd, ice_strike,
        [{"gems": [{"name": "Ice Strike"}]}, {"gems": [{"name": "Tempest Bell"}]}],
    )
    assert ctx_ok is not None and ctx_ok.rule_id == "tempest_bell_strike_shockwave"


# ---------------------------------------------------------------------------
# 101. `trinity_affinity_balance`: proxy/fakeHit zero elementRolls + XML/audit clamp
# ---------------------------------------------------------------------------

def test_v339_c11_trinity_proxy_fakehit_zero_rolls_and_xml_clamp(gd, pob_worker):
    from poe2_engine.audit import POTENTIAL_PADDING_KEYS
    from poe2_engine.combat_mechanics import paid_affinity

    assert "configResonanceCount" in POTENTIAL_PADDING_KEYS

    # Live PoBWorker: Shockwave Totem + Trinity -> elementRolls MUST be empty (proxy is NOT "your Hits")!
    ev_totem = pob_worker.evaluate_spec({
        "classId": 3, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [
            {"gems": [{"name": "Shockwave Totem", "level": 20, "quality": 0}], "includeInFullDPS": True},
            {"gems": [{"name": "Trinity", "level": 20, "quality": 0}], "includeInFullDPS": False},
        ],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert ev_totem.ok
    assert ev_totem.stats.element_rolls == {}
    assert paid_affinity(ev_totem.stats) == 0

    # Live PoBWorker: Flame Wall (fakeHit) + Trinity -> elementRolls MUST be empty!
    ev_fw = pob_worker.evaluate_spec({
        "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [
            {"gems": [{"name": "Flame Wall", "level": 20, "quality": 0}], "includeInFullDPS": True},
            {"gems": [{"name": "Trinity", "level": 20, "quality": 0}], "includeInFullDPS": False},
        ],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert ev_fw.ok
    assert ev_fw.stats.element_rolls == {}
    assert paid_affinity(ev_fw.stats) == 0

    # Positive control: player-cast Spark (>1.0 hit/s) returns non-empty Lightning roll & earns 90 Affinity!
    ev_fb = pob_worker.evaluate_spec({
        "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [
            {"gems": [{"name": "Spark", "level": 20, "quality": 0}], "includeInFullDPS": True},
            {"gems": [{"name": "Trinity", "level": 20, "quality": 0}], "includeInFullDPS": False},
        ],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert ev_fb.ok and ev_fb.stats.element_rolls.get("Lightning", (0, 0))[1] > 0.0
    assert paid_affinity(ev_fb.stats) == 90


# ---------------------------------------------------------------------------
# 102. `toxic_growth_outside_poison`: no Detonator statSet=2 flip, unlabelled XML cloud, secondary cap
# ---------------------------------------------------------------------------

def test_v339_c11_toxic_growth_no_detonator_flip_and_secondary_cap(gd):
    from poe2_engine.audit import POTENTIAL_PADDING_KEYS
    from poe2_engine.gas_rotation import pustules_grow, pustules_kept

    assert "pustuleDamageTaken" in POTENTIAL_PADDING_KEYS
    tg = gd.find_gem("Toxic Growth")
    assert tg is not None

    # Detonator alone MUST NOT flip Toxic Growth to statSet 2 (Explosion)!
    assert optimizer._default_stat_set_for_gem(
        tg, offense_profile="elemental_hit", has_detonator=True, has_grown_pustules=False,
    ) == 1
    # Legitimate grown pustules DOES select statSet 2 (Explosion)
    assert optimizer._default_stat_set_for_gem(
        tg, offense_profile="elemental_hit", has_detonator=False, has_grown_pustules=True,
    ) == 2

    # Unlabelled XML Gas Arrow partner on same weapon set IS recognized (not Clear label)
    gw_tg = GroupWitness(index=1, label="", gem_name="Toxic Growth", stat_set=2, speed=4.0, projectile_count=6.0, weapon_set=1)
    gw_ga = GroupWitness(index=2, label="", gem_name="Gas Arrow", speed=2.0, weapon_set=1)
    gw_ga_clr = GroupWitness(index=2, label="Clear (Gas Arrow)", gem_name="Gas Arrow", speed=2.0, weapon_set=1)
    assert pustules_grow(gd, tg, [gw_tg, gw_ga]) is True
    assert pustules_grow(gd, tg, [gw_tg, gw_ga_clr]) is False

    # Secondary `includeInFullDPS=True` Toxic Growth (statSet=2) is also capped by PUSTULES_ALIVE (12)
    gw_main = GroupWitness(index=1, label="Main", gem_name="Gas Arrow", speed=2.0, weapon_set=1)
    gw_tg_sec = GroupWitness(
        index=2, label="Secondary", gem_name="Toxic Growth", stat_set=2,
        speed=5.0, projectile_count=5.0, included_in_full_dps=True, weapon_set=1,
    )
    cap_sec = pustules_kept(gd.find_gem("Gas Arrow"), _stats(speed=2.0), [gw_main, gw_tg_sec])
    assert cap_sec == pytest.approx(12.0 / (5.0 * 5.0 * 1.6), rel=1e-4)


# ---------------------------------------------------------------------------
# 103. `energy_triggered_spell` & `conditional_totem_placement_budget`:
#      block secondary `includeInFullDPS=True` meta triggers & conditional totems in Lua FullDPS
# ---------------------------------------------------------------------------

def test_v339_c11_secondary_meta_trigger_and_conditional_totem_fulldps_blocked(pob_worker):
    # 1. Baseline Spark solo
    base = pob_worker.evaluate_spec({
        "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [
            {"gems": [{"name": "Spark", "level": 20, "quality": 0}], "includeInFullDPS": True},
        ],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert base.ok and base.stats.effective_dps > 0.0

    # 2. Secondary `includeInFullDPS=True` Cast on Elemental Ailment + Comet MUST NOT leak DPS into FullDPS!
    with_coea_full = pob_worker.evaluate_spec({
        "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [
            {"gems": [{"name": "Spark", "level": 20, "quality": 0}], "includeInFullDPS": True},
            {
                "gems": [
                    {"name": "Cast on Elemental Ailment", "level": 20, "quality": 0},
                    {"name": "Comet", "level": 20, "quality": 0},
                ],
                "includeInFullDPS": True,
            },
        ],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert with_coea_full.ok
    assert with_coea_full.stats.full_dps == pytest.approx(base.stats.full_dps, rel=0.02)

    # 3. Secondary `includeInFullDPS=True` Spell Totem MUST NOT leak raw unbudgeted DPS into FullDPS!
    with_st_full = pob_worker.evaluate_spec({
        "classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "items": [], "mainSocketGroup": 1,
        "skills": [
            {"gems": [{"name": "Spark", "level": 20, "quality": 0}], "includeInFullDPS": True},
            {
                "gems": [
                    {"name": "Spell Totem", "level": 20, "quality": 0},
                    {"name": "Fireball", "level": 20, "quality": 0},
                ],
                "includeInFullDPS": True,
            },
        ],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert with_st_full.ok
    assert with_st_full.stats.full_dps == pytest.approx(base.stats.full_dps, rel=0.02)


# ---------------------------------------------------------------------------
# 104. `crossbow_cost_per_bolt`: Hailstorm Rounds fires all bolts for ONE payment (not 50x!)
# ---------------------------------------------------------------------------

def test_v339_c11_hailstorm_rounds_single_volley_mana_cost(pob_worker):
    xbow_raw = "Rarity: RARE\nTest Crossbow\nDyad Crossbow\nPhysical Damage: 80-160\nAttacks per Second: 1.60\n"
    ev_hs = pob_worker.evaluate_spec({
        "classId": 4, "ascendancyId": 0, "level": 90, "nodes": [],
        "items": [{"slot": "Weapon 1", "raw": xbow_raw}],
        "mainSocketGroup": 1,
        "skills": [
            {"gems": [{"name": "Hailstorm Rounds", "level": 20, "quality": 0}], "includeInFullDPS": True},
        ],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert ev_hs.ok
    # Hailstorm Rounds L20 costs 163 Mana once per volley — NEVER 50x (~8,150 Mana)!
    assert ev_hs.stats.mana_per_second_cost < 400.0, (
        f"Hailstorm Rounds was overbilled by ~50x bolts: {ev_hs.stats.mana_per_second_cost}"
    )

    # Positive control: Rapid Shot still pays per bolt!
    ev_rs = pob_worker.evaluate_spec({
        "classId": 4, "ascendancyId": 0, "level": 90, "nodes": [],
        "items": [{"slot": "Weapon 1", "raw": xbow_raw}],
        "mainSocketGroup": 1,
        "skills": [
            {"gems": [{"name": "Rapid Shot", "level": 20, "quality": 0}], "includeInFullDPS": True},
        ],
        "config": {"enemyIsBoss": "Pinnacle"},
    })
    assert ev_rs.ok and ev_rs.stats.mana_cost > 0.0
    assert ev_rs.stats.mana_per_second_cost > ev_rs.stats.mana_cost * 2.0


# ---------------------------------------------------------------------------
# 105. `life_remnants_collection`, `frost_bomb_cold_pickup`, `frost_wall_multi_segment_overlap`,
#      `boss_frozen_uptime`, `overlap_single_ignite`, `orb_of_storms_cast_trigger`
# ---------------------------------------------------------------------------

def test_v339_c11_wave_v_p1_gates(gd, monkeypatch):
    from poe2_engine import boss_states, combat_mechanics, official_credit
    from poe2_engine.rotation_optimizer import (
        evaluate_paid_boss_cycle,
        evaluate_tier1_proxy_rotation,
        frozen_snipe,
        snipe_for_each_freeze,
    )

    # 1. `life_remnants_collection`: fakeHit / zero total_dps / Minion / Totem / Trap earn ZERO boss remnant sustain
    fw = gd.find_gem("Flame Wall")
    swt = gd.find_gem("Shockwave Totem")
    fb = gd.find_gem("Fireball")
    setup_fake = sim._PreparedBossSetup(
        _stats(effective_dps=100_000.0, total_dps=100_000.0, hit_chance=100.0, skill_flags={"fakeHit": True}),
        fw, 1.0, "softcore", True, "standard", None, None, None,
    )
    setup_totem = sim._PreparedBossSetup(
        _stats(effective_dps=100_000.0, total_dps=100_000.0, hit_chance=100.0),
        swt, 1.0, "softcore", True, "standard", None, None, None,
    )
    setup_hit = sim._PreparedBossSetup(
        _stats(effective_dps=100_000.0, total_dps=100_000.0, hit_chance=100.0),
        fb, 1.0, "softcore", True, "standard", None, None, None,
    )
    assert setup_fake.life_remnant_gain == 0.0
    assert setup_totem.life_remnant_gain == 0.0
    assert setup_hit.life_remnant_gain > 0.0

    # 2. `frost_wall_multi_segment_overlap`: infused Frost Wall (statSet=2) earns 0 overlap bonus
    inova = gd.find_gem("Ice Nova")
    gw_inova = GroupWitness(index=1, label="Main", gem_name="Ice Nova", own_dps=100_000.0, average_damage=50_000.0, speed=2.0, mana_cost=20.0)
    gw_fw_ss2 = GroupWitness(index=2, label="Combo", gem_name="Frost Wall", stat_set=2, own_dps=120_000.0, average_damage=120_000.0, speed=1.5, cooldown=3.0, mana_cost=79.0)
    res_fw2 = evaluate_tier1_proxy_rotation(inova, _stats(effective_dps=100_000.0, speed=2.0), [gw_inova, gw_fw_ss2], game_data=gd)
    assert res_fw2 is None or not res_fw2.active

    # 3. `boss_frozen_uptime`: frozen_snipe rejects non-bow melee (`Ice Strike`), accepts Bow (`Ice Shot`),
    #    snipe_for_each_freeze rejects Eternal Life + life_cost > 0, and stays_frozen obeys allowed()
    gw_snipe = GroupWitness(index=2, label="Snipe", gem_name="Snipe", frozen_part_damage=300_000.0, speed=1.2, channel_time=1.0, life_cost=50.0, weapon_set=1)
    gw_is = GroupWitness(index=1, label="Main", gem_name="Ice Strike", speed=3.0, weapon_set=1)
    gw_ishot = GroupWitness(index=1, label="Main", gem_name="Ice Shot", speed=3.0, weapon_set=1)
    assert frozen_snipe(gd.find_gem("Ice Strike"), [gw_is, gw_snipe]) is None
    assert frozen_snipe(gd.find_gem("Ice Shot"), [gw_ishot, gw_snipe]) is gw_snipe
    dps_el, _, _ = snipe_for_each_freeze(
        gw_snipe, gd.find_gem("Snipe"), _stats(speed=3.0, life=2000.0, energy_shield=2000.0, eternal_life=True),
        20.0, 100_000.0, 0.0,
    )
    assert dps_el == 0.0

    # stays_frozen returns False when boss_frozen_uptime/freeze_state is closed
    cyc_ok = verifier.FreezeDutyCycle(can_freeze_pinnacle=True, is_consume_payoff=True, primer_buildup_rate_pct_per_sec=20.0)
    assert combat_mechanics.stays_frozen(_stats(), cyc_ok) is True
    orig_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda r, p="", *a, **k: False if r == "boss_frozen_uptime" else orig_allowed(r, p, *a, **k),
    )
    assert combat_mechanics.stays_frozen(_stats(), cyc_ok) is False
    monkeypatch.setattr(official_credit, "allowed", orig_allowed)

    # 4. `overlap_single_ignite`: incendiaryShotFragmentsHit uses 0.46 cautious rate (6 @ 14 proj) and 1 when closed
    inc = gd.find_gem("Incendiary Shot")
    cfg_open = optimizer.infer_earned_config(
        {}, inc, [], [], eval_stats=_stats(projectile_count=14.0, speed=2.0),
    )
    assert cfg_open["incendiaryShotFragmentsHit"] == 6
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda r, p="", *a, **k: False if r == "overlap_single_ignite" else orig_allowed(r, p, *a, **k),
    )
    cfg_closed = optimizer.infer_earned_config(
        {}, inc, [], [], eval_stats=_stats(projectile_count=14.0, speed=2.0),
    )
    assert cfg_closed["incendiaryShotFragmentsHit"] == 1
    monkeypatch.setattr(official_credit, "allowed", orig_allowed)

    # 5. `orb_of_storms_cast_trigger`: _exposure_hit_rate uses verified 2/12 (0.167/s), NOT 6/12 (0.50/s)
    gw_oos = GroupWitness(index=2, label="Exposure", gem_name="Orb of Storms", speed=2.0, duration=12.0)
    assert boss_states._exposure_hit_rate(gw_oos) == pytest.approx(2.0 / 12.0, rel=1e-4)

    # 6. `frost_bomb_cold_pickup`: weapon-set swap checks `bomb.weapon_set != main_group.weapon_set`
    #    (same WS2 pays 0 swap, cross WS2->WS1 pays 2 * SWAP — old `bomb.weapon_set == 2` got this backwards!)
    from poe2_engine import rotation_optimizer as _ro_fb
    monkeypatch.setattr(_ro_fb, "WEAPON_OR_SKILL_SWAP_SECONDS", 0.36)
    gw_spark_ws2 = GroupWitness(index=1, label="Main", gem_name="Spark", own_dps=100_000.0, infused_dps=160_000.0, speed=3.0, weapon_set=2)
    gw_fb_ws2 = GroupWitness(index=2, label="Combo", gem_name="Frost Bomb", cooldown=6.0, action_rate=2.0, mana_cost=50.0, weapon_set=2)
    gw_fb_ws1 = GroupWitness(index=2, label="Combo", gem_name="Frost Bomb", cooldown=6.0, action_rate=2.0, mana_cost=50.0, weapon_set=1)
    st_fb_ws = _stats(effective_dps=100_000.0, speed=3.0, mana=1000.0, mana_regen=300.0)
    m_same = evaluate_paid_boss_cycle(gd.find_gem("Spark"), [], st_fb_ws, [gw_spark_ws2, gw_fb_ws2], gd)
    m_cross = evaluate_paid_boss_cycle(gd.find_gem("Spark"), [], st_fb_ws, [gw_spark_ws2, gw_fb_ws1], gd)
    assert m_same.priced_infusion is True and m_cross.priced_infusion is True
    assert m_same.realized_paid_dps > m_cross.realized_paid_dps


# ---------------------------------------------------------------------------
# 106. `several_traps_in_turn`, `dart_traps_on_hazards`, `spectral_impale_extraction`, `spark_repeat_hits`
# ---------------------------------------------------------------------------

def test_v339_c11_spearfield_multitrap_spectral_impale_and_spark_own_dps(gd):
    from poe2_engine.granted_synergies import discovery_blueprints
    from poe2_engine.hazard_rotation import spectral_damage
    from poe2_engine.spark_hits import paid_spark_stats

    # 1. `granted_synergies`: NEVER lock 1.0.1 Multitrap (-1 stored use) onto Cluster Trap or Null Trap!
    for one_use_name in ("Cluster Trap", "Null Trap"):
        tgem = gd.find_gem(one_use_name)
        assert tgem is not None
        bps = discovery_blueprints(gd, "Tactician", tgem) + discovery_blueprints(gd, "Assassin", tgem)
        for bp in bps:
            assert "Multitrap" not in (bp.get("locked_supports") or ()), (
                f"Multitrap must not be locked on 1-use trap {one_use_name}: {bp}"
            )

    # 2. `spectral_impale_extraction`: restrict extraction strictly to Dart Traps (never secondary Fire Trap!)
    gw_imp = GroupWitness(
        index=1, label="Main", gem_name="Shrapnel Trap",
        impale_applications_per_hit=1.0, impale_source_weight=1.0, stored_impale_damage=10_000.0,
        impale_chance=100.0, average_damage=20_000.0,
    )
    gw_fire_sec = GroupWitness(
        index=2, label="Trap", gem_name="Fire Trap",
        impale_chance=0.0, spectral_hit_multiplier=0.6, spectral_area_multiplier=0.4,
        impale_extractions_per_hit=1.0, hit_chance=100.0, average_damage=30_000.0,
    )
    gw_dart = GroupWitness(
        index=3, label="Dart Traps", gem_name="Dart Traps",
        impale_chance=0.0, spectral_hit_multiplier=0.6, spectral_area_multiplier=0.4,
        impale_extractions_per_hit=1.0, hit_chance=100.0, average_damage=5_000.0, trigger_rate=0.5,
    )
    # With extractors=[(gw_dart, 0.5)], Fire Trap's 1.0/s MUST NOT add extra extraction demand!
    dmg_dart_only, cnt_dart_only = spectral_damage([(gw_imp, 2.0), (gw_fire_sec, 1.0)], 0.25, extractors=[(gw_dart, 0.5)])
    dmg_without_fire, cnt_without_fire = spectral_damage([(gw_imp, 2.0)], 0.25, extractors=[(gw_dart, 0.5)])
    assert dmg_dart_only == pytest.approx(dmg_without_fire, rel=1e-9)
    assert cnt_dart_only == pytest.approx(cnt_without_fire, rel=1e-9)

    # 3. `spark_repeat_hits`: scales ONLY Spark's own_dps (secondary FullDPS untouched!) & blocks statSet=2 / totem / triggered
    spark = gd.find_gem("Spark")
    st_spk = _stats(effective_dps=170_000.0, ignite_dps=20_000.0, speed=3.0, skill_duration=4.5, projectile_speed_mod=1.8, projectile_count=14.0)
    gw_spk = GroupWitness(index=1, label="Main", gem_name="Spark", own_dps=120_000.0, stat_set=1, weapon_set=1)
    ev_spk = EvaluationResult(True, 95, "Witch", "Stormweaver", "Spark", 0, 0, st_spk, group_witnesses=[gw_spk])
    adj, note = paid_spark_stats(spark, ev_spk, st_spk)
    assert note and adj.effective_dps > 170_000.0
    # 50k secondary DPS must NOT be multiplied (only 100k Spark hit scales!)
    from poe2_engine.spark_hits import boss_hit_multiplier
    m_exp = boss_hit_multiplier(4.5, 1.8, 14.0)
    assert adj.effective_dps == pytest.approx(100_000.0 * m_exp + 20_000.0 + 50_000.0, rel=1e-6)

    # Cold-Infused Spark (statSet=2), Totem Spark, and Triggered Spark MUST earn 1.0x!
    ev_cold = EvaluationResult(
        True, 95, "Witch", "Stormweaver", "Spark", 0, 0, st_spk,
        group_witnesses=[GroupWitness(index=1, label="Main", gem_name="Spark", own_dps=120_000.0, stat_set=2, weapon_set=1)],
    )
    assert paid_spark_stats(spark, ev_cold, st_spk)[0].effective_dps == st_spk.effective_dps
    st_tot = _stats(effective_dps=120_000.0, speed=3.0, skill_duration=4.5, projectile_speed_mod=1.8, projectile_count=14.0, skill_flags={"totem": True})
    assert paid_spark_stats(spark, ev_spk, st_tot)[0].effective_dps == st_tot.effective_dps
    st_trg = _stats(effective_dps=120_000.0, speed=3.0, skill_duration=4.5, projectile_speed_mod=1.8, projectile_count=14.0, skill_trigger_rate=2.0)
    assert paid_spark_stats(spark, ev_spk, st_trg)[0].effective_dps == st_trg.effective_dps


# ---------------------------------------------------------------------------
# 107. `doedre_toads`, `tailwind_between_hits`, `manual_curse_boss_uptime`,
#      `perfect_timing_release`, `greentusk_pair_refill`, `energy_triggered_spell` funnel/bits
# ---------------------------------------------------------------------------

def test_v339_c11_wave_w_toads_tailwind_curse_timed_part_and_funnel(gd, monkeypatch):
    from poe2_engine import boss_states, native_accel as na, native_funnel as nf, official_credit, toads

    # 1. `toads.py` uses PoE2's `hypothermia` (not PoE1 `frostbite`)
    assert "hypothermia" in toads.CURSE_NAMES and "frostbite" not in toads.CURSE_NAMES

    # 2. `boss_states.tailwind_stacks` handles 0 uses/sec cleanly without ZeroDivisionError
    assert boss_states.tailwind_stacks(_stats(evasion=10_000.0), 0.0) == 0

    # 3. `manual_curse_boss_uptime`: manual non-Blasphemy curse does NOT set conditionEnemyCursed when rule is closed
    orig_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda r, p="", *a, **k: False if r == "manual_curse_boss_uptime" else orig_allowed(r, p, *a, **k),
    )
    cfg_c = optimizer.infer_earned_config(
        {}, gd.find_gem("Fireball"), [],
        [{"enabled": True, "gems": [{"name": "Flammability", "enabled": True}]}],
        eval_stats=_stats(speed=2.0),
    )
    assert not cfg_c.get("conditionEnemyCursed")
    monkeypatch.setattr(official_credit, "allowed", orig_allowed)

    # 4. `perfect_timing_release`: top-level `untimedRatio` preserved on witness-less eval, while raw `{"timedPart": True}` stays 0.0
    ev_top = EvaluationResult.from_raw({
        "ok": True, "mainSkillName": "Snipe",
        "stats": {"timedPart": True, "untimedRatio": 0.25, "untimedIgniteRatio": 0.20},
    })
    assert ev_top.stats.untimed_ratio == pytest.approx(0.25)
    assert ev_top.stats.untimed_ignite_ratio == pytest.approx(0.20)
    ev_legacy = EvaluationResult.from_raw({
        "ok": True, "mainSkillName": "Snipe", "stats": {"timedPart": True},
    })
    assert ev_legacy.stats.untimed_ratio == 0.0

    # 5. `native_accel.build_verified_rules_config`: separates RULE_ENERGY_SECOND_DRIVER from RULE_ENERGY_TRIGGERED_SPELL
    cfg_r = na.build_verified_rules_config()
    mask_val = cfg_r["enabled_mask"] if isinstance(cfg_r, dict) else int(cfg_r.enabled_mask)
    assert (mask_val & na.RULE_ENERGY_TRIGGERED_SPELL) != 0
    assert (mask_val & na.RULE_ENERGY_SECOND_DRIVER) != 0

    # 6. `native_funnel.build_verified_skill_meta`:
    #    - Single Greentusk without Engage MUST NOT trigger ARCHETYPE_GREENTUSK_SPENDER!
    #    - Two Greentusks + Engage + Glacial Lance triggers ARCHETYPE_GREENTUSK_SPENDER + PREREQ_GREENTUSK_SINGLE_CHARGE!
    #    - Blasphemy + Despair secondary curse clears PREREQ_NO_OTHER_CURSES on Doedre's Undoing!
    #    - Spark defaults proj_count=9.0 and sets PREREQ_SPARK_INELIGIBLE on statSet=2!
    if na._HAS_CTYPES:
        gt_item = {"slot": "Weapon 1", "raw": "Rarity: UNIQUE\nGreentusk\n"}
        gt_item2 = {"slot": "Weapon 2", "raw": "Rarity: UNIQUE\nGreentusk\n"}
        gl = gd.find_gem("Glacial Lance")
        meta_1gt = nf.build_verified_skill_meta(
            {"items": [gt_item], "skills": [{"gems": [{"name": "Glacial Lance"}]}]}, gd, gl,
        )
        assert meta_1gt.archetype != na.ARCHETYPE_GREENTUSK_SPENDER
        meta_2gt = nf.build_verified_skill_meta(
            {
                "items": [gt_item, gt_item2],
                "skills": [
                    {"gems": [{"name": "Glacial Lance"}]},
                    {"gems": [{"name": "Engage"}]},
                ],
            },
            gd, gl,
        )
        assert meta_2gt.archetype == na.ARCHETYPE_GREENTUSK_SPENDER
        assert (meta_2gt.prereq_flags & na.PREREQ_GREENTUSK_SINGLE_CHARGE) != 0
        assert meta_2gt.aux_b == pytest.approx(3.0)

        ew = gd.find_gem("Elemental Weakness")
        meta_blasp = nf.build_verified_skill_meta(
            {
                "items": [{"slot": "Boots", "raw": "Rarity: UNIQUE\nWindscream\n"}],
                "skills": [
                    {"gems": [{"name": "Elemental Weakness"}, {"name": "Doedre's Undoing"}, {"name": "Imminent Doom"}, {"name": "Spell Cascade"}]},
                    {"gems": [{"name": "Blasphemy"}, {"name": "Despair"}]},
                ],
            },
            gd, ew,
        )
        assert meta_blasp.archetype == na.ARCHETYPE_DOEDRE_TOADS
        assert (meta_blasp.prereq_flags & na.PREREQ_NO_OTHER_CURSES) == 0

        spk = gd.find_gem("Spark")
        meta_spk1 = nf.build_verified_skill_meta({"items": [], "skills": [{"gems": [{"name": "Spark", "statSet": 1}]}]}, gd, spk)
        assert meta_spk1.proj_count == pytest.approx(9.0)
        assert (meta_spk1.prereq_flags & na.PREREQ_SPARK_INELIGIBLE) == 0
        meta_spk2 = nf.build_verified_skill_meta({"items": [], "skills": [{"gems": [{"name": "Spark", "statSet": 2}]}]}, gd, spk)
        assert (meta_spk2.prereq_flags & na.PREREQ_SPARK_INELIGIBLE) != 0


# ---------------------------------------------------------------------------
# 108. Both `disproved` rules remain 100% blocked + schema validation on `shield_wall_multi_segment_shotgun`
# ---------------------------------------------------------------------------

def test_v339_c11_disproved_rules_100pct_blocked_and_schema():
    from poe2_engine.mechanic_primitives import load_verified_interactions
    from poe2_engine.official_credit import allowed
    from poe2_engine.research_search import experiment

    reg = load_verified_interactions()
    for disproved_id in ("frost_wall_overkill_trampletoe_herald_of_ash", "shield_wall_multi_segment_shotgun"):
        rule = reg.get(disproved_id)
        assert rule is not None and rule.status == "disproved" and rule.is_disproved and rule.tier == 3
        assert allowed(disproved_id, "", source="test_v339") is False
        with pytest.raises(ValueError):
            with experiment({disproved_id}):
                pass








