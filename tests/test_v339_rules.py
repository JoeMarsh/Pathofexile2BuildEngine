"""Regression controls for Rules v3.39 (Option 3 & Audit Wave A official leak closures & pricing fixes).

Covers positive and negative controls for all 11 v3.39 fixes:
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
"""

from __future__ import annotations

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
    )
    for rid in v339_unverified:
        rule = reg.get(rid)
        assert rule is not None and rule.status == "unverified_hypothesis" and rule.tier == 2, rid
    # Verified rules with unresolved parts must keep those parts strictly unresolved & unpaid officially.
    for rid, part in (
        ("conditional_totem_placement_budget", "spell_totem"),
        ("trinity_affinity_balance", "above_one_element"),
        ("perfect_timing_release", "perfect_strike"),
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
