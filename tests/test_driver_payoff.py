"""Positive and negative controls for Component 2A (`driver_payoff`, `evaluate_tree_fast`, `tree_optimizer`)."""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace as NS
from typing import Any

import pytest

from poe2_engine import energy_trigger as et
from poe2_engine import spark_hits as sh
from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import load_game_data
from poe2_engine.driver_payoff import (
    JointValue,
    PayoffContext,
    apply_joint_stats_to_eval,
    detect_payoff_context,
    evaluate_joint_value,
)
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness, PoBWorker
from poe2_engine.scoring import score_evaluation
from poe2_engine.tree_optimizer import optimize_ascendancy_nodes_live, optimize_passive_tree


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def _make_eval(
    main: str = "Spark",
    *,
    ok: bool = True,
    dps: float = 1000.0,
    ignite_dps: float = 0.0,
    speed: float = 3.0,
    mana_cost: float = 50.0,
    mana: float = 1500.0,
    mana_unreserved: float = 1500.0,
    mana_regen: float = 120.0,
    life: float = 2000.0,
    life_cost: float = 0.0,
    es: float = 1000.0,
    spirit_unreserved: float = 20.0,
    duration: float = 3.5,
    proj_speed: float = 2.5,
    proj_count: float = 12.0,
    blood_magic: bool = False,
    chaos_immune: bool = False,
    eternal_life: bool = False,
    discharge_hit: float = 0.0,
    skill_flags: dict[str, bool] | None = None,
    witnesses: tuple[GroupWitness, ...] = (),
    include_main_witness: bool = True,
) -> EvaluationResult:
    stats = BuildStats.from_dict({
        "effectiveDPS": dps,
        "totalDPS": dps,
        "combinedDPS": dps,
        "igniteDPS": ignite_dps,
        "speed": speed,
        "manaCost": mana_cost,
        "mana": mana,
        "manaUnreserved": mana_unreserved,
        "manaRegen": mana_regen,
        "life": life,
        "lifeUnreserved": life,
        "lifeCost": life_cost,
        "energyShield": es,
        "spirit": 100.0,
        "spiritUnreserved": spirit_unreserved,
        "skillDuration": duration,
        "projectileSpeedMod": proj_speed,
        "projectileCount": proj_count,
        "bloodMagic": blood_magic,
        "chaosImmune": chaos_immune,
        "eternalLife": eternal_life,
        "dischargeHit": discharge_hit,
        "skillFlags": skill_flags or {},
    })
    gws: list[GroupWitness] = []
    if include_main_witness:
        gws.append(
            GroupWitness(
                1,
                "Main",
                main,
                gems=[main],
                own_dps=dps,
                average_damage=dps / max(0.1, speed),
                speed=speed,
                action_rate=speed,
                mana_cost=mana_cost,
                duration=duration,
                projectile_speed_mod=proj_speed,
                projectile_count=proj_count,
                weapon_set=1,
            )
        )
    gws.extend(witnesses)
    return EvaluationResult(
        ok=ok,
        character_level=90,
        class_name="Sorceress",
        ascendancy_name="Stormweaver",
        main_skill_name=main,
        used_passives=80,
        used_ascendancy=8,
        stats=stats,
        active_weapon_set=1,
        group_witnesses=gws,
    )


def _skill_group(label: str, *names: str, enabled: bool = True) -> dict[str, Any]:
    return {
        "label": label,
        "enabled": enabled,
        "gems": [{"name": n, "level": 20, "enabled": True} for n in names],
    }


def test_detect_payoff_context_positive_and_negative_cases(gd):
    spark = gd.gems_by_name["Spark"]
    fireball = gd.gems_by_name["Fireball"]
    despair = gd.gems_by_name["Despair"]
    blade_vortex = gd.gems_by_name["Blade Vortex"]
    ek = gd.gems_by_name["Ethereal Knives"]
    shield_wall = gd.gems_by_name["Shield Wall"]
    tempest_bell = gd.gems_by_name["Tempest Bell"]

    # 1. Plain Spark -> spark_repeat with 0 extra Lua witness overhead
    ctx_sp = detect_payoff_context(gd, spark, [_skill_group("Main", "Spark")])
    assert ctx_sp.kind == "spark_repeat"
    assert ctx_sp.rule_id == sh.RULE
    assert ctx_sp.needs_group_witness is False
    kw_names_sp = {k for k, _ in ctx_sp.extra_tree_keywords}
    assert {"skill effect duration", "projectile speed", "additional projectile"} <= kw_names_sp

    # 2. Spark + CoEA + Comet -> energy_meta with group witness AND Spark duration/proj-speed keywords
    ctx_coea = detect_payoff_context(
        gd,
        spark,
        [
            _skill_group("Main", "Spark"),
            _skill_group("Trigger (Comet by Cast on Elemental Ailment)", "Cast on Elemental Ailment", "Comet"),
        ],
    )
    assert ctx_coea.kind == "energy_meta"
    assert ctx_coea.rule_id == et.RULE
    assert ctx_coea.host_gem is not None and ctx_coea.host_gem.name == "Cast on Elemental Ailment"
    assert ctx_coea.payoff_gem is not None and ctx_coea.payoff_gem.name == "Comet"
    assert ctx_coea.needs_group_witness is True
    kw_names_coea = {k for k, _ in ctx_coea.extra_tree_keywords}
    assert "energy" in kw_names_coea
    assert "chance to inflict elemental ailments" in kw_names_coea
    assert "skill effect duration" in kw_names_coea and "projectile speed" in kw_names_coea

    # 3. Blade Vortex + Herald of Chayula -> verified herald_decay
    ctx_bv = detect_payoff_context(
        gd,
        blade_vortex,
        [_skill_group("Main", "Blade Vortex"), _skill_group("Ascendancy", "Herald of Chayula")],
    )
    assert ctx_bv.kind == "herald_decay"
    assert ctx_bv.rule_id == "blade_vortex_herald_of_chayula_decay"
    assert ctx_bv.needs_group_witness is True

    # 3b. Ethereal Knives + Herald of Chayula -> verified herald_decay (scoped to EK at 0.25 share)
    ctx_ek = detect_payoff_context(
        gd,
        ek,
        [_skill_group("Main", "Ethereal Knives"), _skill_group("Ascendancy", "Herald of Chayula")],
    )
    assert ctx_ek.kind == "herald_decay"
    assert ctx_ek.rule_id == "herald_of_chayula_decay_any_attack"
    assert ctx_ek.needs_group_witness is True

    # Negative controls: Whirling Blades and uncounted sustained attacks (Ice Shards) stay "none"
    for blocked_name in ("Whirling Blades", "Ice Shards"):
        ctx_blocked = detect_payoff_context(
            gd,
            gd.gems_by_name[blocked_name],
            [_skill_group("Main", blocked_name), _skill_group("Ascendancy", "Herald of Chayula")],
        )
        assert ctx_blocked.kind == "none", blocked_name

    # Negative control: Elemental Discharge is Tier 2 unverified -> MUST be "none"
    ctx_dis = detect_payoff_context(
        gd,
        fireball,
        [_skill_group("Main", "Fireball", "Elemental Discharge")],
    )
    assert ctx_dis.kind == "none"

    # 4. Curse + Doedre's Undoing -> verified curse_toads with needs_group_witness=False
    ctx_toads = detect_payoff_context(gd, despair, [_skill_group("Main", "Despair", "Doedre's Undoing")])
    assert ctx_toads.kind == "curse_toads"
    assert ctx_toads.needs_group_witness is False

    # 5. Verified producer_consumer: Shield Wall + Sunder & Tempest Bell + Tempest Flurry
    ctx_wall = detect_payoff_context(
        gd,
        shield_wall,
        [_skill_group("Main", "Shield Wall"), _skill_group("Combo", "Sunder")],
    )
    assert ctx_wall.kind == "producer_consumer"
    assert ctx_wall.rule_id == "shield_wall_slam_shatter"
    assert ctx_wall.needs_group_witness is True
    # One-button disables multi-button producer_consumer
    assert detect_payoff_context(
        gd,
        shield_wall,
        [_skill_group("Main", "Shield Wall"), _skill_group("Combo", "Sunder")],
        one_button=True,
    ).kind == "none"

    ctx_bell = detect_payoff_context(
        gd,
        gd.gems_by_name["Tempest Flurry"],
        [_skill_group("Main", "Tempest Flurry"), _skill_group("Combo", tempest_bell.name)],
    )
    assert ctx_bell.kind == "producer_consumer"
    assert ctx_bell.rule_id == "tempest_bell_strike_shockwave"
    assert ctx_bell.needs_group_witness is True

    # 6. Plain Fireball -> zero-overhead "none"
    ctx_none = detect_payoff_context(gd, fireball, [_skill_group("Main", "Fireball")])
    assert ctx_none.kind == "none"
    assert ctx_none.needs_group_witness is False
    assert ctx_none.extra_tree_keywords == ()


def test_spark_repeat_and_energy_meta_joint_evaluation(gd):
    spark = gd.gems_by_name["Spark"]
    coea = "Cast on Elemental Ailment"

    # Positive control 1: Spark repeat hits lift realized_dps on Duration + Projectile Speed
    ev_low = _make_eval("Spark", duration=2.0, proj_speed=1.0, proj_count=9.0, dps=1000.0, mana_regen=300.0)
    ev_hi = _make_eval("Spark", duration=4.0, proj_speed=2.6, proj_count=12.0, dps=1000.0, mana_regen=300.0)
    ctx_sp = detect_payoff_context(gd, spark, [_skill_group("Main", "Spark")])

    jv_low = evaluate_joint_value(gd, spark, ev_low, ctx_sp)
    jv_hi = evaluate_joint_value(gd, spark, ev_hi, ctx_sp)
    assert jv_low.realized_dps == pytest.approx(1000.0)
    assert jv_hi.realized_dps > jv_low.realized_dps * 1.35
    assert jv_hi.sustained_dps > jv_low.sustained_dps * 1.35
    assert jv_hi.payoff_share > 0.25
    assert "Spark repeat hits" in jv_hi.note

    # Positive control 2: Spark + CoEA + Comet jointly evaluates Spark + Comet + combined Mana
    trig_w = GroupWitness(
        2,
        f"Trigger (Comet by {coea})",
        coea,
        gems=[coea, "Comet", "Cold Mastery"],
        is_meta=True,
        average_damage=6000.0,
        trigger_rate=0.30,
        mana_cost=180.0,
        trigger_source="Spark_NO_SLOT_1_1_WS1",
        weapon_set=1,
    )
    ev_joint = _make_eval(
        "Spark",
        duration=3.5,
        proj_speed=2.5,
        proj_count=12.0,
        dps=1000.0,
        speed=3.0,
        mana_cost=50.0,
        mana_regen=400.0,
        witnesses=(trig_w,),
    )
    ctx_coea = detect_payoff_context(
        gd,
        spark,
        [_skill_group("Main", "Spark"), _skill_group(f"Trigger (Comet by {coea})", coea, "Comet")],
    )
    jv_rich = evaluate_joint_value(gd, spark, ev_joint, ctx_coea)
    mult = sh.boss_hit_multiplier(3.5, 2.5, 12.0)
    expected_rate = 0.30 * mult
    expected_dps = 1000.0 * mult + 6000.0 * expected_rate
    assert jv_rich.realized_dps == pytest.approx(expected_dps)
    assert jv_rich.mana_factor == pytest.approx(1.0)
    assert jv_rich.sustained_dps == pytest.approx(expected_dps)
    assert jv_rich.payoff_share > 0.5
    assert jv_rich.adjusted_stats.mana_cost * jv_rich.adjusted_stats.speed == pytest.approx(
        50.0 * 3.0 + 180.0 * expected_rate
    )

    # Negative control: Mana-starved trigger lowers mana_factor and sustained_dps
    ev_starved = _make_eval(
        "Spark",
        duration=3.5,
        proj_speed=2.5,
        proj_count=12.0,
        dps=1000.0,
        speed=3.0,
        mana_cost=80.0,
        mana=600.0,
        mana_unreserved=600.0,
        mana_regen=40.0,
        witnesses=(replace(trig_w, mana_cost=450.0),),
    )
    jv_starved = evaluate_joint_value(gd, spark, ev_starved, ctx_coea)
    assert jv_starved.realized_dps == pytest.approx(expected_dps)
    assert 0.15 <= jv_starved.mana_factor < 0.40
    assert jv_starved.sustained_dps == pytest.approx(jv_starved.realized_dps * jv_starved.mana_factor)
    assert jv_starved.sustained_dps < jv_rich.sustained_dps * 0.45


def test_negative_controls_closed_rules_negative_spirit_and_unpayable_life(gd, monkeypatch):
    spark = gd.gems_by_name["Spark"]
    fireball = gd.gems_by_name["Fireball"]
    coea = "Cast on Elemental Ailment"
    trig_w = GroupWitness(
        2,
        f"Trigger (Comet by {coea})",
        coea,
        gems=[coea, "Comet"],
        is_meta=True,
        average_damage=6000.0,
        trigger_rate=0.40,
        mana_cost=120.0,
        trigger_source="Spark_NO_SLOT_1_1_WS1",
        weapon_set=1,
    )
    ev_ok = _make_eval("Spark", duration=3.5, proj_speed=2.5, proj_count=12.0, dps=1000.0, mana_regen=500.0, witnesses=(trig_w,))
    ctx_coea = PayoffContext(
        kind="energy_meta",
        rule_id=et.RULE,
        rule_part="one_hit_per_use",
        driver_gem=spark,
        payoff_gem=gd.gems_by_name["Comet"],
        host_gem=gd.gems_by_name[coea],
        needs_group_witness=True,
    )

    # 1. Negative unreserved Spirit returns strictly 0 JointValue
    ev_neg_sp = replace(ev_ok, stats=replace(ev_ok.stats, spirit_unreserved=-10.0))
    jv_neg_sp = evaluate_joint_value(gd, spark, ev_neg_sp, ctx_coea)
    assert jv_neg_sp.realized_dps == 0.0
    assert jv_neg_sp.mana_factor == 0.0
    assert jv_neg_sp.sustained_dps == 0.0
    assert jv_neg_sp.payoff_share == 0.0
    # apply_joint_stats_to_eval must NOT add payoff on negative spirit
    assert apply_joint_stats_to_eval(gd, spark, ev_neg_sp, ctx_coea) is ev_neg_sp

    # 2. Failed evaluation returns strictly 0 JointValue and no-op apply
    ev_fail = replace(ev_ok, ok=False)
    jv_fail = evaluate_joint_value(gd, spark, ev_fail, ctx_coea)
    assert jv_fail.realized_dps == 0.0 and jv_fail.sustained_dps == 0.0
    assert apply_joint_stats_to_eval(gd, spark, ev_fail, ctx_coea) is ev_fail

    # 3. CI / Eternal Life with positive Life cost returns 0 sustained value
    ev_ci_life = _make_eval("Spark", dps=1000.0, life=1.0, life_cost=20.0, chaos_immune=True)
    jv_ci = evaluate_joint_value(gd, spark, ev_ci_life, PayoffContext(kind="none"))
    assert jv_ci.sustained_dps == 0.0 and jv_ci.note == "unpayable_life_cost"

    ev_el_life = _make_eval("Spark", dps=1000.0, life=2000.0, es=3000.0, life_cost=20.0, eternal_life=True)
    jv_el = evaluate_joint_value(gd, spark, ev_el_life, PayoffContext(kind="none"))
    assert jv_el.sustained_dps == 0.0 and jv_el.note == "unpayable_life_cost"

    # Blood Magic bypasses Mana factor when Life is payable
    ev_bm = _make_eval("Fireball", dps=1000.0, mana_cost=500.0, mana_regen=1.0, life=3000.0, blood_magic=True)
    jv_bm = evaluate_joint_value(gd, fireball, ev_bm, PayoffContext(kind="none"))
    assert jv_bm.mana_factor == 1.0 and jv_bm.sustained_dps == pytest.approx(1000.0)

    # 4. Unverified / disabled rules grant strictly 0 payoff credit even if PayoffContext is forced
    ev_dis = _make_eval(
        "Fireball",
        dps=1000.0,
        mana_regen=500.0,
        discharge_hit=8000.0,
        witnesses=(
            GroupWitness(2, "Igniter", "Incinerate", speed=2.0, action_rate=2.0, ignite_chance=100.0, mana_cost=20.0),
        ),
    )
    forced_dis = PayoffContext(kind="support_discharge", rule_id="elemental_discharge", rule_part="ignites_on_a_boss")
    jv_dis_off = evaluate_joint_value(gd, fireball, ev_dis, forced_dis)
    assert jv_dis_off.realized_dps == pytest.approx(1000.0)
    assert jv_dis_off.payoff_share == 0.0

    # Closing both spark_repeat_hits and energy_triggered_spell zeroes all payoff credit
    monkeypatch.setattr("poe2_engine.official_credit.allowed", lambda *a, **k: False)
    assert detect_payoff_context(
        gd,
        spark,
        [_skill_group("Main", "Spark"), _skill_group(f"Trigger (Comet by {coea})", coea, "Comet")],
    ).kind == "none"
    jv_disabled = evaluate_joint_value(gd, spark, ev_ok, ctx_coea)
    assert jv_disabled.realized_dps == pytest.approx(1000.0)
    assert jv_disabled.payoff_share == 0.0


def test_apply_joint_stats_to_eval_is_zero_overhead_noop_for_none(gd):
    fireball = gd.gems_by_name["Fireball"]
    ev = _make_eval("Fireball", dps=2500.0)
    ctx_none = PayoffContext(kind="none")
    assert apply_joint_stats_to_eval(gd, fireball, ev, ctx_none) is ev
    assert apply_joint_stats_to_eval(gd, fireball, ev, None) is ev


def test_energy_paid_stats_signature_compatibility(gd, monkeypatch):
    """`evaluate_joint_value` must handle both 4-arg and `one_button=` signatures of `energy_trigger.paid_stats`."""
    spark = gd.gems_by_name["Spark"]
    ev = _make_eval("Spark", duration=2.0, proj_speed=1.0, proj_count=9.0, dps=1000.0, mana_regen=500.0)
    ctx = PayoffContext(kind="energy_meta", rule_id=et.RULE, one_button=True)
    seen: dict[str, Any] = {}

    def legacy_four_arg(game_data, gem, ev_in, st):
        seen["mode"] = "4-arg"
        return replace(st, effective_dps=st.effective_dps + 400.0), "legacy"

    monkeypatch.setattr(et, "paid_stats", legacy_four_arg)
    jv1 = evaluate_joint_value(gd, spark, ev, ctx)
    assert seen["mode"] == "4-arg" and jv1.realized_dps == pytest.approx(1400.0)

    def extended_five_arg(game_data, gem, ev_in, st, *, one_button: bool = False):
        seen["mode"] = f"5-arg:{one_button}"
        return replace(st, effective_dps=st.effective_dps + 700.0), "extended"

    monkeypatch.setattr(et, "paid_stats", extended_five_arg)
    jv2 = evaluate_joint_value(gd, spark, ev, ctx)
    assert seen["mode"] == "5-arg:True" and jv2.realized_dps == pytest.approx(1700.0)


def test_herald_decay_discharge_and_producer_consumer_joint_evaluation(gd, monkeypatch):
    # 1. Verified Blade Vortex + Herald of Chayula (searchedPayoff active in Lua -> no double-counting)
    bv = gd.gems_by_name["Blade Vortex"]
    herald = gd.gems_by_name["Herald of Chayula"]
    ctx_bv = detect_payoff_context(
        gd,
        bv,
        [_skill_group("Main", bv.name), _skill_group("Ascendancy", herald.name)],
    )
    assert ctx_bv.kind == "herald_decay"
    herald_w = GroupWitness(
        2,
        "Ascendancy (Herald of Chayula)",
        herald.name,
        gems=[herald.name],
        own_dps=3000.0,
        average_damage=3000.0,
        speed=1.5,
        included_in_full_dps=True,
        weapon_set=1,
    )
    ev_bv = _make_eval(bv.name, dps=5000.0, mana_regen=300.0, witnesses=(herald_w,))
    jv_bv = evaluate_joint_value(gd, bv, ev_bv, ctx_bv)
    # Must NOT double-count when included_in_full_dps=True
    assert jv_bv.realized_dps == pytest.approx(5000.0)
    assert jv_bv.payoff_share == pytest.approx(0.6)

    # 2. Shield Wall + Sunder verified shatter cycle vs missing shatter partner
    sw = gd.gems_by_name["Shield Wall"]
    sunder = gd.gems_by_name["Sunder"]
    ctx_sw = detect_payoff_context(
        gd,
        sw,
        [_skill_group("Main", sw.name), _skill_group("Combo", sunder.name)],
    )
    assert ctx_sw.kind == "producer_consumer"
    sunder_w = GroupWitness(
        2,
        "Combo (Sunder)",
        sunder.name,
        gems=[sunder.name],
        own_dps=4000.0,
        impact_dps=4000.0,
        average_damage=4000.0,
        speed=1.0,
        action_rate=1.0,
        mana_cost=30.0,
        weapon_set=1,
    )
    ev_sw_pair = _make_eval(sw.name, dps=6000.0, speed=1.5, mana_cost=25.0, mana_regen=300.0, witnesses=(sunder_w,))
    jv_sw_pair = evaluate_joint_value(gd, sw, ev_sw_pair, ctx_sw)
    assert jv_sw_pair.realized_dps > 0.0 and jv_sw_pair.payoff_share == pytest.approx(1.0)

    ev_sw_solo = _make_eval(sw.name, dps=6000.0, speed=1.5, mana_cost=25.0, mana_regen=300.0, witnesses=())
    jv_sw_solo = evaluate_joint_value(gd, sw, ev_sw_solo, ctx_sw)
    assert jv_sw_solo.realized_dps == 0.0 and jv_sw_solo.sustained_dps == 0.0

    # 3. Elemental Discharge positive control when rule is explicitly opened
    fireball = gd.gems_by_name["Fireball"]
    allow_discharge = lambda rule, *a, **k: rule == "elemental_discharge"
    monkeypatch.setattr("poe2_engine.official_credit.allowed", allow_discharge)
    monkeypatch.setattr("poe2_engine.discharge.allowed", allow_discharge)
    ctx_dis = detect_payoff_context(gd, fireball, [_skill_group("Main", "Fireball", "Elemental Discharge")])
    assert ctx_dis.kind == "support_discharge" and ctx_dis.needs_group_witness is True
    igniter_w = GroupWitness(
        2,
        "Combo (Flame Wall)",
        "Incinerate",
        gems=["Incinerate"],
        speed=2.5,
        action_rate=2.5,
        ignite_chance=100.0,
        mana_cost=20.0,
        weapon_set=1,
    )
    ev_dis = _make_eval("Fireball", dps=1000.0, speed=2.0, mana_cost=30.0, mana_regen=400.0, discharge_hit=8000.0, witnesses=(igniter_w,))
    jv_dis = evaluate_joint_value(gd, fireball, ev_dis, ctx_dis)
    assert jv_dis.realized_dps > 1000.0
    assert jv_dis.payoff_share > 0.5
    assert "Elemental Discharge" in jv_dis.note


def test_tree_optimizer_routes_include_group_witness_by_payoff_ctx(gd):
    """Verify `optimize_passive_tree` passes `include_group_witness=False` for none/spark_repeat and `True` for energy_meta."""
    sorc = next(c for c in gd.classes.values() if c.name == "Sorceress")
    stormweaver = next(a for a in sorc.ascendancies if a.name == "Stormweaver")
    spark = gd.gems_by_name["Spark"]
    tier = BUDGET_TIERS["endgame"]

    calls: list[bool] = []

    class _SpyWorker:
        def evaluate_tree_fast(
            self,
            class_id,
            ascendancy_id,
            nodes,
            attribute_choices=None,
            weapon_sets=None,
            active_weapon_set=None,
            include_exports=False,
            export_name=None,
            include_group_witness=False,
        ):
            calls.append(bool(include_group_witness))
            return _make_eval("Spark", duration=4.0, proj_speed=2.5, proj_count=12.0, dps=10_000.0, mana_regen=400.0)

    spy = _SpyWorker()
    ctx_none = PayoffContext(kind="none")
    ctx_spark = detect_payoff_context(gd, spark, [_skill_group("Main", "Spark")])
    ctx_coea = detect_payoff_context(
        gd,
        spark,
        [
            _skill_group("Main", "Spark"),
            _skill_group("Trigger (Comet by Cast on Elemental Ailment)", "Cast on Elemental Ailment", "Comet"),
        ],
    )

    for ctx, expected_gw in ((None, False), (ctx_none, False), (ctx_spark, False), (ctx_coea, True)):
        calls.clear()
        sol = optimize_passive_tree(
            spy,  # type: ignore[arg-type]
            gd,
            sorc,
            stormweaver,
            spark,
            "Wand",
            "es_hybrid",
            tier,
            5.0,
            max_passives=10,
            ascendancy_points=0,
            iterations=0,
            use_node_power=False,
            payoff_ctx=ctx,
        )
        assert sol.evaluation.ok
        assert calls and all(flag is expected_gw for flag in calls)
        if ctx is ctx_spark:
            assert sol.evaluation.stats.effective_dps > 10_000.0
        elif ctx is None or ctx is ctx_none:
            assert sol.evaluation.stats.effective_dps == pytest.approx(10_000.0)


def test_tree_optimizer_does_not_penalize_poe2_1_0_pyromantic_pact(gd):
    """PoE2 1.0 `Pyromantic Pact` keeps Mana (no Infernal Flame) and must NOT incur the obsolete -22.0 penalty."""
    infernalist = next(a for c in gd.classes.values() for a in c.ascendancies if a.name == "Infernalist")
    pyro_nid = next(
        int(nid)
        for nid, nd in gd.nodes.items()
        if str(nd.get("name", "")).strip().lower() == "pyromantic pact"
        and str(nd.get("ascendancyName", "")).strip().lower() == "infernalist"
    )
    pyro_node = gd.nodes[pyro_nid]
    assert "infernal flame" not in " ".join(pyro_node.get("stats") or ()).lower()

    tier = BUDGET_TIERS["endgame"]
    fireball = gd.gems_by_name["Fireball"]
    g_asc = gd.ascendancy_graphs["Infernalist"]
    root = infernalist.start_node_id

    # Construct a controlled eval_fn where ONLY Pyromantic Pact gives a clear +5.0 score bump over every other node,
    # on a Mind Over Matter + high-Mana Archmage-like shell (which previously triggered -22.0 penalty!).
    def fake_eval_fn(_main_nodes, a_nodes, _choices):
        has_pyro = pyro_nid in a_nodes
        ev = _make_eval(
            "Fireball",
            dps=150_000.0 if has_pyro else 100_000.0,
            mana=3000.0,
            mana_unreserved=3000.0,
            mana_cost=240.0,
            mana_regen=600.0,
            life=2500.0,
            es=2500.0,
        )
        ev = replace(ev, stats=replace(ev.stats, mind_over_matter_pct=100.0))
        sc = score_evaluation(ev, tier, fireball, 5.0)
        obj = 60.0 + (5.0 if has_pyro else 0.0)
        return ev, sc, obj

    chosen_asc, _, _, _ = optimize_ascendancy_nodes_live(
        game_data=gd,
        asc=infernalist,
        max_points=4,
        main_nodes=[],
        attr_choices={},
        init_asc=[root],
        eval_fn=fake_eval_fn,
        main_gem=fireball,
        keywords=[("fire damage", 5.0)],
        offense_profile="elemental_hit",
        defense_profile="es_hybrid",
        weapon_type="Wand",
    )
    assert pyro_nid in chosen_asc, "PoE2 1.0 Pyromantic Pact was wrongly penalized under MoM + Archmage Mana cost!"

    # Negative control: a legacy 0.4/0.5 node whose stat text literally contains "Infernal Flame"
    # MUST still receive the -22.0 penalty under MoM + high Mana cost.
    orig_stats = list(pyro_node.get("stats") or ())
    try:
        pyro_node["stats"] = ["Replaces Maximum Mana with Infernal Flame"]
        chosen_legacy, _, _, _ = optimize_ascendancy_nodes_live(
            game_data=gd,
            asc=infernalist,
            max_points=4,
            main_nodes=[],
            attr_choices={},
            init_asc=[root],
            eval_fn=fake_eval_fn,
            main_gem=fireball,
            keywords=[("fire damage", 5.0)],
            offense_profile="elemental_hit",
            defense_profile="es_hybrid",
            weapon_type="Wand",
        )
        assert pyro_nid not in chosen_legacy
    finally:
        pyro_node["stats"] = orig_stats


def test_live_pob_evaluate_tree_fast_group_witness_and_spark_tree_scoring(gd):
    """Live PoB2 Preview test: `evaluate_tree_fast(..., include_group_witness=True)` + Spark `optimize_passive_tree`."""
    sorc = next(c for c in gd.classes.values() if c.name == "Sorceress")
    stormweaver = next(a for a in sorc.ascendancies if a.name == "Stormweaver")
    spark = gd.gems_by_name["Spark"]
    coea = gd.gems_by_name["Cast on Elemental Ailment"]
    comet = gd.gems_by_name["Comet"]
    accel = gd.gems_by_name.get("Projectile Acceleration")
    wand_base = next(b["name"] for b in gd.bases_by_type["Wand"])
    amulet_base = next(b["name"] for b in gd.bases_by_type["Amulet"])

    spark_gems = [{"id": spark.id, "name": spark.name, "level": 20, "quality": 20}]
    if accel is not None:
        spark_gems.append({"id": accel.id, "name": accel.name, "level": 1, "quality": 0})

    spec = {
        "level": 90,
        "classId": sorc.id,
        "ascendancyId": stormweaver.id,
        "nodes": [],
        "config": dict(HONEST_BOSS_CONFIG),
        "items": [
            {
                "slot": "Weapon 1",
                "raw": (
                    f"Rarity: RARE\nSpark Wand\n{wand_base}\nImplicits: 0\n"
                    "+4 to Level of all Lightning Spell Skills\n"
                    "80% increased Spell Damage\n"
                    "25% increased Cast Speed\n"
                    "40% increased Projectile Speed"
                ),
            },
            {
                "slot": "Amulet",
                "raw": (
                    f"Rarity: RARE\nSpirit Amulet\n{amulet_base}\nImplicits: 0\n"
                    "+100 to Spirit\n+60 to Intelligence\n+120 to maximum Mana\n80% increased Mana Regeneration Rate"
                ),
            },
        ],
        "skills": [
            {"label": "Main", "enabled": True, "includeInFullDPS": True, "gems": spark_gems},
            {
                "label": f"Trigger ({comet.name} by {coea.name})",
                "enabled": True,
                "includeInFullDPS": False,
                "mainActiveSkill": 2,
                "pinMainActiveSkill": True,
                "set1": True,
                "set2": True,
                "gems": [
                    {"id": coea.id, "name": coea.name, "level": 20, "quality": 0},
                    {"id": comet.id, "name": comet.name, "level": 20, "quality": 0},
                ],
            },
        ],
        "mainSocketGroup": 1,
        "includeExports": False,
    }

    with closing(PoBWorker()) as worker:
        ev0 = worker.evaluate_spec(spec)
        assert ev0.ok, ev0.error

        # 1. Default evaluate_tree_fast omits groupWitnesses (zero overhead); include_group_witness=True populates them
        ev_no_gw = worker.evaluate_tree_fast(sorc.id, stormweaver.id, [], {})
        assert ev_no_gw.ok and ev_no_gw.group_witnesses == []

        ev_with_gw = worker.evaluate_tree_fast(sorc.id, stormweaver.id, [], {}, include_group_witness=True)
        assert ev_with_gw.ok and len(ev_with_gw.group_witnesses) >= 2
        gw_names = {w.gem_name for w in ev_with_gw.group_witnesses}
        assert "Spark" in gw_names and coea.name in gw_names

        # 2. Verify score_supports returns raw dict untouched
        sup_ids = [g.id for g in gd.support_gems[:10]]
        sup_res = worker.score_supports(sup_ids, socket_group_index=1)
        assert sup_res.get("ok") and isinstance(sup_res.get("scores"), dict)

        # 3. Verify optimize_passive_tree with spark_repeat PayoffContext lifts Spark scored DPS over plain solo eval
        spark_only_spec = dict(spec, skills=[spec["skills"][0]])
        ev_sp0 = worker.evaluate_spec(spark_only_spec)
        assert ev_sp0.ok, ev_sp0.error
        # Add duration via a real Duration node path to confirm spark_repeat lifts eval scoring in tree_optimizer
        ctx_spark = detect_payoff_context(gd, spark, spark_only_spec["skills"])
        assert ctx_spark.kind == "spark_repeat" and ctx_spark.needs_group_witness is False

        tier = BUDGET_TIERS["endgame"]
        sol_plain = optimize_passive_tree(
            worker,
            gd,
            sorc,
            stormweaver,
            spark,
            "Wand",
            "es_hybrid",
            tier,
            5.0,
            max_passives=35,
            ascendancy_points=4,
            iterations=6,
            rng_seed=17,
            use_node_power=False,
            payoff_ctx=None,
        )
        sol_joint = optimize_passive_tree(
            worker,
            gd,
            sorc,
            stormweaver,
            spark,
            "Wand",
            "es_hybrid",
            tier,
            5.0,
            max_passives=35,
            ascendancy_points=4,
            iterations=6,
            rng_seed=17,
            use_node_power=False,
            payoff_ctx=ctx_spark,
        )
        assert sol_plain.evaluation.ok and sol_joint.evaluation.ok
        # On the same tree/seed, spark_repeat lifts effective_dps when Spark has duration + proj speed
        ev_plain_on_joint_tree = worker.evaluate_tree_fast(
            sorc.id,
            stormweaver.id,
            sol_joint.main_nodes + sol_joint.ascendancy_nodes,
            sol_joint.attribute_choices,
        )
        assert ev_plain_on_joint_tree.ok
        assert sol_joint.evaluation.stats.effective_dps >= ev_plain_on_joint_tree.stats.effective_dps
        assert sol_joint.score.overall >= sol_plain.score.overall
