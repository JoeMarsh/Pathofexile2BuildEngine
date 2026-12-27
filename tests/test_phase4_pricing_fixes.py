"""Regression tests for scale-invariant native beam gating and Phase 4 experimental pricing fixes.

Covers positive and negative controls for:
1. Scale-invariant `refine_with_native_beam` archive-threshold gate (`tune_search.py`).
2. Fix 1: `Spell Totem` pricing in `totem_placement.py` (placement cast time, count>1 mana scaling, Spirit reservation).
3. Fix 2: `exposure_lasts` fakeHit guard + utility hit-rate caps (`boss_states.py`) + Exposure utility Mana upkeep (`rotation_optimizer.py`).
4. Fix 3: `mirage_deadeye_uptime_credit` empty-group guard & secondary-witness ceiling (`scoring.py`).
5. Fix 4: Removal of disproved Sunder even-spacing override (`research_search.py`).
6. Fix 5: `lightning_rod_chain_burst` chain_count propagation, 100ms burst delay cap, and conservative rod proximity (`proxy_rotation.py`).

Every test verifies that ALL unverified Phase 4 rules remain strictly unpaid in official mode (zero change to official verified scoring).
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from poe2_engine import (
    boss_states,
    native_search,
    official_credit,
    proxy_rotation,
    research_search,
    rotation_optimizer,
    scoring,
    totem_placement,
    tune_search,
)
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.mechanic_primitives import DestructibleObjectSpec, load_verified_interactions
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness
from poe2_engine.proxy_rotation import ProxyActor, compute_spatial_overlap, price_proxy_rotation, proxy_actor_from_witness
from poe2_engine.skill_geometry import resolve_skill_geometry, spatial_pattern
from poe2_engine.trainer import ArchiveEntry


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


# ---------------------------------------------------------------------------
# 0. Scale-invariant `refine_with_native_beam` archive-threshold gate
# ---------------------------------------------------------------------------


def _make_entry(fitness: float = 55.0, playstyle: str = "softcore", hc_passed: bool = True) -> dict:
    return ArchiveEntry(
        archetype_key="Deadeye::Lightning Arrow",
        behavior_cell="boss_fast|map_fast|tank_mid",
        class_id=2,
        class_name="Ranger",
        ascendancy_id=1,
        ascendancy_name="Deadeye",
        main_skill="Lightning Arrow",
        supports=["Elemental Armament II"],
        spirit_gems=["Ghost Dance"],
        main_nodes=[50459, 1001],
        ascendancy_nodes=[3],
        attribute_choices={},
        budget_tier="endgame",
        estimated_divines=25.0,
        pob_score=fitness,
        sim_combined=fitness,
        sim_bosser=fitness,
        sim_mapper=fitness,
        sim_tank=fitness,
        effective_dps=300_000.0,
        total_ehp=35_000.0,
        pinnacle_ttk=18.0,
        pinnacle_kill_rate=1.0,
        maps_per_hour=22.0,
        map_survival_rate=1.0,
        fitness=fitness,
        defense_profile="evasion_es",
        playstyle=playstyle,
        verified=True,
        hc_stress_passed=hc_passed,
    ).to_dict()


def _fake_ns_res(screen_base: float, screen_best: float, *, with_edits: bool = True):
    fin = native_search.NativeSearchFinalist(
        screen_fitness=screen_best,
        screen_dps=420_000.0,
        screen_ehp=42_000.0,
        screen_map_survival=1.0,
        screen_boss_kill_rate=1.0,
        added_nodes=[999] if with_edits else [],
        removed_nodes=[],
        affix_ids=[],
        spec={"nodes": [50459, 1001, 999], "items": [], "skills": []},
    )
    return native_search.NativeSearchResult(
        backend="rust-native",
        snapshot_ms=5.0,
        rust_search_ms=12.0,
        certify_ms=0.0,
        total_ms=17.0,
        evals_calcs=400,
        evals_sim=120,
        oracle_traps=0,
        gpu_calls=0,
        gpu_kernel_ms=0.0,
        screen_baseline_fitness=screen_base,
        screen_best_fitness=screen_best,
        screen_baseline_map_survival=0.95,
        screen_best_map_survival=1.0,
        baseline_cert_fitness=50.0,
        baseline_cert_map_survival=0.95,
        best_cert_fitness=50.0,
        best_cert_map_survival=0.95,
        finalists=[fin],
    )


def test_native_beam_scale_invariant_gate_fires_on_negative_rust_winner_and_skips_no_gain_or_hopeless(gd, monkeypatch):
    monkeypatch.setattr(native_search, "is_available", lambda: True)
    seen_min_screen: list[float | None] = []
    reprice_calls: list[dict] = []
    state = {"base": -151.85, "best": -140.0}

    def fake_ns(worker, game_data, raw_entry, **kw):
        seen_min_screen.append(kw.get("min_screen_fitness"))
        return _fake_ns_res(state["base"], state["best"])

    def fake_restore(*a, **k):
        return NS(
            asc=NS(name="Deadeye"),
            tier=NS(max_divines=150.0, is_ssf=False),
            spec={"nodes": [50459, 1001], "items": [], "skills": []},
            encounter=None,
            sim=NS(to_dict=lambda: {"t15_map": {"maps_per_hour": 24.0}}),
        )

    def fake_reprice(worker, game_data, eco, cand_dict, **k):
        reprice_calls.append(cand_dict)
        return dict(cand_dict, fitness=float(cand_dict["fitness"]) + 3.5, verified=True, hc_stress_passed=True), {}

    monkeypatch.setattr(native_search, "run_native_search_and_certify", fake_ns)
    monkeypatch.setattr(tune_search, "restore_priced_build", fake_restore)
    monkeypatch.setattr(tune_search, "reprice_entry", fake_reprice)
    monkeypatch.setattr(tune_search, "_entry_with", lambda gd_, ent, *a: ent)

    # 1. Negative Rust-scale winner (-151.85 -> -140.0) on a 49.58 build vs archive_best=49.58:
    #    Previously falsely skipped because -140.0 < 43.58; now MUST certify!
    raw_doorstep = _make_entry(fitness=49.58)
    best, info = tune_search.refine_with_native_beam(
        NS(), gd, None, raw_doorstep, backend="rust-native", seed=1, boss_runs=120, map_runs=84,
        archive_best_fitness=49.58, archive_screen_margin=6.0,
    )
    assert seen_min_screen[-1] is None, "must NEVER pass raw official archive threshold as min_screen_fitness"
    assert info["skipped_certification"] is False
    assert info["certified_count"] == 1
    assert info["improved"] is True
    assert len(reprice_calls) == 1
    assert best["fitness"] == pytest.approx(53.08)

    # 2. Zero native screen gain (-151.85 -> -151.85) -> skips live PoB2 certification completely!
    reprice_calls.clear()
    state["base"], state["best"] = -151.85, -151.85
    best_flat, info_flat = tune_search.refine_with_native_beam(
        NS(), gd, None, raw_doorstep, backend="rust-native", seed=1, boss_runs=120, map_runs=84,
        archive_best_fitness=49.58, archive_screen_margin=6.0,
    )
    assert reprice_calls == []
    assert info_flat["skipped_certification"] is True
    assert info_flat["reason"] == "no_screen_gain"
    assert best_flat["fitness"] == pytest.approx(49.58)

    # 3. A-priori hopeless weak build (25.0 + 20.0 = 45.0 < 80.0 - 6.0 = 74.0) -> skips immediately with 0 calls!
    ns_before = len(seen_min_screen)
    raw_hopeless = _make_entry(fitness=25.0)
    state["base"], state["best"] = -150.0, -50.0
    best_h, info_h = tune_search.refine_with_native_beam(
        NS(), gd, None, raw_hopeless, backend="rust-native", seed=1, boss_runs=120, map_runs=84,
        archive_best_fitness=80.0, archive_screen_margin=6.0,
    )
    assert len(seen_min_screen) == ns_before, "hopeless a-priori build should skip before native_search"
    assert reprice_calls == []
    assert info_h["skipped_certification"] is True
    assert info_h["reason"] == "below_archive_threshold"
    assert best_h["fitness"] == pytest.approx(25.0)

    # 4. Borderline weak build (62.0 vs threshold 74.0): small native delta (+4 -> +4.0 cap -> 66 < 74) skips,
    #    large native delta (+28 -> +14.0 cap -> 76 >= 74) fires certification!
    raw_mid = _make_entry(fitness=62.0)
    state["base"], state["best"] = -120.0, -116.0
    _, info_small = tune_search.refine_with_native_beam(
        NS(), gd, None, raw_mid, backend="rust-native", seed=1, boss_runs=120, map_runs=84,
        archive_best_fitness=80.0, archive_screen_margin=6.0,
    )
    assert reprice_calls == []
    assert info_small["skipped_certification"] is True
    assert info_small["reason"] == "below_archive_threshold"

    state["base"], state["best"] = -120.0, -92.0
    best_big, info_big = tune_search.refine_with_native_beam(
        NS(), gd, None, raw_mid, backend="rust-native", seed=1, boss_runs=120, map_runs=84,
        archive_best_fitness=80.0, archive_screen_margin=6.0,
    )
    assert len(reprice_calls) == 1
    assert info_big["skipped_certification"] is False
    assert best_big["fitness"] == pytest.approx(65.5)


# ---------------------------------------------------------------------------
# Fix 1: `totem_placement.py` — Spell Totem pricing (never bypassed; unpaid officially)
# ---------------------------------------------------------------------------


def _totem_stats(name: str, count: int = 4, duration: float = 8.0, placement: float = 0.6,
                 reserved: float | None = None, spirit_unreserved: float = 0.0) -> BuildStats:
    res = (75.0 * count) if reserved is None else reserved
    return BuildStats.from_dict({
        "effectiveDPS": 10_000.0 * count,
        "totalDPS": 10_000.0 * count,
        "speed": 1.0,
        "manaCost": 150.0,
        "manaUnreserved": 2000.0,
        "activeTotemLimit": 6,
        "spiritUnreserved": spirit_unreserved,
        "totemReservation": {
            "name": name,
            "count": count,
            "reserved": res,
            "duration": duration,
            "placement": placement,
        },
    })


def test_fix1_spell_totem_stays_unpaid_officially_and_awt_unchanged(gd):
    st_spell = _totem_stats("Spell Totem", count=4)
    spell_gem = gd.find_gem("Spell Totem")
    assert not totem_placement.paid(spell_gem)
    assert totem_placement.price(st_spell, st_spell.totem_reservation) is st_spell
    assert rotation_optimizer.charge_totem_capacity(spell_gem, st_spell) == 0
    assert rotation_optimizer.evaluate_paid_boss_cycle(spell_gem, [], st_spell, [], gd).realized_paid_dps == 0.0

    # Official Ancestral Warrior Totem behavior is unchanged
    st_awt = _totem_stats("Ancestral Warrior Totem", count=2)
    paid_awt = totem_placement.price(st_awt, st_awt.totem_reservation)
    rate = official_credit.cautious_rate(totem_placement.RULE)
    pace = 1.0 / (1.0 + totem_placement.PAUSE)
    assert paid_awt.effective_dps == pytest.approx(st_awt.effective_dps * rate * pace)
    assert paid_awt.speed == pytest.approx(st_awt.speed * pace)
    assert paid_awt.mana_cost == pytest.approx(st_awt.mana_cost * 2.0)
    assert paid_awt.placement_share == pytest.approx(2 * 0.6 / 8.0)


def test_fix1_spell_totem_experimental_prices_placement_mana_and_spirit(monkeypatch):
    monkeypatch.setattr(totem_placement, "allowed", lambda rule, part, **_: part in ("reserved_spirit", "spell_totem"))
    monkeypatch.setattr(totem_placement, "cautious_rate", lambda _: 1.0)

    # Positive control: count=4 Spell Totem (dur=8, place=0.6) -> active_frac=7.4/8=0.925, busy=0.30,
    # NO AWT PAUSE (speed stays 1.0), mana scales by 4 * 0.925 = 3.7x (not 1x!), placement_share=0.30.
    st4 = _totem_stats("Spell Totem", count=4, duration=8.0, placement=0.6, spirit_unreserved=10.0)
    paid4 = totem_placement.price(st4, st4.totem_reservation)
    assert paid4.speed == pytest.approx(1.0), "Spell Totem has no AWT idle_after_animation pause"
    assert paid4.effective_dps == pytest.approx(st4.effective_dps * (7.4 / 8.0))
    assert paid4.effective_dps < st4.effective_dps, "placement cast time must be deducted"
    assert paid4.mana_cost == pytest.approx(150.0 * 4 * (7.4 / 8.0))
    assert paid4.placement_share == pytest.approx(4 * 0.6 / 8.0)

    # Busy saturation (count=4, place=4.0, dur=8.0 -> busy=2.0 -> standing=0.5)
    st_sat = _totem_stats("Spell Totem", count=4, duration=8.0, placement=4.0, spirit_unreserved=0.0)
    paid_sat = totem_placement.price(st_sat, st_sat.totem_reservation)
    assert paid_sat.effective_dps == pytest.approx(st_sat.effective_dps * 0.5)
    assert paid_sat.mana_cost == pytest.approx(150.0 * 4 * 0.5)
    assert paid_sat.placement_share == pytest.approx(1.0)

    # Spirit reservation enforcement: over-reserved Spirit or zero reservation funds 0 DPS!
    st_short = _totem_stats("Spell Totem", count=4, spirit_unreserved=-1.0)
    paid_short = totem_placement.price(st_short, st_short.totem_reservation)
    assert paid_short.effective_dps == 0.0
    assert paid_short.placement_share == 0.0

    st_unpaid_res = _totem_stats("Spell Totem", count=4, reserved=0.0, spirit_unreserved=200.0)
    paid_unpaid = totem_placement.price(st_unpaid_res, st_unpaid_res.totem_reservation)
    assert paid_unpaid.effective_dps == 0.0


# ---------------------------------------------------------------------------
# Fix 2: `boss_states.py` & `rotation_optimizer.py` — Exposure fakeHit, hit caps, Mana upkeep
# ---------------------------------------------------------------------------


def test_fix2_exposure_stays_unpaid_officially():
    fw = GroupWitness(2, "Exposure (Flame Wall)", "Flame Wall", gems=["Flame Wall", "Fire Exposure"],
                      speed=2.14, average_damage=0.0, ignite_chance=100.0, mana_cost=400.0, duration=6.0)
    oos = GroupWitness(3, "Exposure (Orb of Storms)", "Orb of Storms", gems=["Orb of Storms", "Lightning Exposure"],
                       speed=2.92, average_damage=500.0, shock_chance=60.0, mana_cost=360.0, duration=12.0)
    main_hit = GroupWitness(1, "Main", "Fireball", gems=["Fireball", "Fire Exposure"],
                            speed=2.0, average_damage=5000.0, ignite_chance=90.0)
    assert not boss_states.exposure_lasts([fw])
    assert not boss_states.exposure_lasts([oos])
    assert not boss_states.exposure_lasts([main_hit])
    # Official mode: Exposure utilities incur 0 upkeep Mana so existing verified scores never move
    assert rotation_optimizer.utility_upkeep([fw, oos]) == 0.0


def test_fix2_exposure_experimental_rejects_fakehit_caps_utility_rates_and_charges_mana(monkeypatch):
    monkeypatch.setattr(boss_states, "allowed", lambda *a, **k: True)
    monkeypatch.setattr(official_credit, "allowed", lambda *a, **k: True)

    # 1. Flame Wall fakeHit (average_damage == 0.0) NEVER gets Exposure even at 100% ignite_chance!
    fw = GroupWitness(2, "Exposure (Flame Wall)", "Flame Wall", gems=["Flame Wall", "Fire Exposure"],
                      speed=2.14, average_damage=0.0, ignite_chance=100.0, mana_cost=400.0, duration=6.0)
    assert not boss_states.exposure_lasts([fw]), "fakeHit Flame Wall (avgDmg=0) must not grant Fire Exposure"

    # 2. Orb of Storms capped at verified cautious_rate=2.0 hits/cast over 12s (1.333 hits per 8s window):
    #    23.1% shock gives 1 - 0.769^1.333 = 29.5% (< 70%) -> False (no infinite 2.92/s spam!)
    oos_low = GroupWitness(2, "Exposure (Orb of Storms)", "Orb of Storms", gems=["Orb of Storms", "Lightning Exposure"],
                           speed=2.92, average_damage=500.0, shock_chance=23.1, mana_cost=360.0, duration=12.0)
    assert not boss_states.exposure_lasts([oos_low])
    #    65% shock over 1.333 hits gives 1 - 0.35^1.333 = 75.3% (>= 70%) -> True!
    oos_high = replace(oos_low, shock_chance=65.0)
    assert boss_states.exposure_lasts([oos_high])

    # 3. Combo partner capped at combo refresh rate (1 / max(4, cd) = 0.25/s -> 2 hits per 8s), NOT 20.32/s spam!
    combo_low = GroupWitness(2, "Combo (Rapid Shot [ignite])", "Rapid Shot", gems=["Rapid Shot", "Fire Exposure"],
                             speed=20.32, average_damage=800.0, ignite_chance=15.0)
    assert not boss_states.exposure_lasts([combo_low])
    combo_high = replace(combo_low, ignite_chance=80.0)
    assert boss_states.exposure_lasts([combo_high])

    # 4. Real hitting main skill still earns when exposure_support_ailment is enabled
    main_hit = GroupWitness(1, "Main", "Fireball", gems=["Fireball", "Fire Exposure"],
                            speed=2.0, average_damage=5000.0, ignite_chance=50.0)
    assert boss_states.exposure_lasts([main_hit])

    # 5. utility_upkeep charges actual Mana/s for Exposure (Flame Wall) and Exposure (Orb of Storms)
    assert rotation_optimizer.utility_upkeep([fw]) == pytest.approx(400.0 / 8.0)  # max(8, 6) = 8s
    assert rotation_optimizer.utility_upkeep([oos_low]) == pytest.approx(360.0 / 12.0)  # max(8, 12) = 12s
    assert rotation_optimizer.utility_upkeep([fw, oos_low]) == pytest.approx(50.0 + 30.0)
    assert rotation_optimizer.utility_upkeep([fw, oos_low], one_button=True) == 0.0


# ---------------------------------------------------------------------------
# Fix 3: `scoring.py` — Mirage Deadeye empty-group guard & secondary-witness ceiling
# ---------------------------------------------------------------------------


def test_fix3_mirage_deadeye_unpaid_officially_and_never_pays_empty_or_blind_1_25x(gd):
    base_st = BuildStats.from_dict({
        "effectiveDPS": 100_000.0,
        "totalDPS": 100_000.0,
        "speed": 2.0,
        "life": 3000.0,
        "energyShield": 1000.0,
        "fireRes": 75.0,
        "coldRes": 75.0,
        "lightningRes": 75.0,
        "chaosRes": 75.0,
        "physMaxHit": 12_000.0,
        "minEleMaxHit": 25_000.0,
        "totalEHP": 40_000.0,
        "activeBuffs": ["Mirage Deadeye"],
    })
    sec_w = GroupWitness(
        2, "Mirage Deadeye (Explosive Shot)", "Mirage Deadeye",
        gems=["Mirage Deadeye", "Explosive Shot", "Cooldown Recovery II"],
        own_dps=2_800.0, duration=5.0, cooldown=10.0,
    )
    empty_w = GroupWitness(
        2, "Mirage Deadeye", "Mirage Deadeye",
        gems=["Mirage Deadeye"],
        own_dps=50_000.0, duration=5.0, cooldown=10.0,
    )
    zero_dps_w = replace(sec_w, own_dps=0.0)

    # Official mode: strictly 1.0x even with a real secondary witness!
    assert scoring.honest_meta_dps_multiplier(None, base_st, group_witnesses=[sec_w]) == 1.0
    ev_with = EvaluationResult(
        ok=True, character_level=90, class_name="Ranger", ascendancy_name="Deadeye",
        main_skill_name="Lightning Arrow", used_passives=90, used_ascendancy=8,
        stats=base_st, group_witnesses=[sec_w],
    )
    ev_without = EvaluationResult(
        ok=True, character_level=90, class_name="Ranger", ascendancy_name="Deadeye",
        main_skill_name="Lightning Arrow", used_passives=90, used_ascendancy=8,
        stats=replace(base_st, active_buffs=[]), group_witnesses=[],
    )
    la_gem = gd.find_gem("Lightning Arrow")
    sc_with = scoring.score_evaluation(ev_with, BUDGET_TIERS["endgame"], la_gem, 10.0)
    sc_without = scoring.score_evaluation(ev_without, BUDGET_TIERS["endgame"], la_gem, 10.0)
    assert sc_with.overall == sc_without.overall, "official score must be 100% invariant to Mirage Deadeye"

    # Experimental mode:
    with research_search.experiment({"mirage_deadeye_uptime_credit"}):
        # No witness -> 1.0x (NEVER blind 1.25x!)
        assert scoring.honest_meta_dps_multiplier(None, base_st) == 1.0
        # Empty Mirage Deadeye group -> 1.0x!
        assert scoring.honest_meta_dps_multiplier(None, base_st, group_witnesses=[empty_w]) == 1.0
        # Zero witnessed secondary DPS -> 1.0x!
        assert scoring.honest_meta_dps_multiplier(None, base_st, group_witnesses=[zero_dps_w]) == 1.0
        # Real secondary witness (2,800 DPS * 5/10 = 1,400 DPS on 100,000 main -> 1.014x, NOT 1.25x!)
        assert scoring.honest_meta_dps_multiplier(None, base_st, group_witnesses=[sec_w]) == pytest.approx(1.014)
        # Duration/cooldown clamped at min(1, dur/cd)
        cdr_w = replace(sec_w, own_dps=10_000.0, duration=12.0, cooldown=10.0)
        assert scoring.honest_meta_dps_multiplier(None, base_st, group_witnesses=[cdr_w]) == pytest.approx(1.10)


# ---------------------------------------------------------------------------
# Fix 4: `research_search.py` — disproved Sunder even-spacing override deleted
# ---------------------------------------------------------------------------


def test_fix4_sunder_even_spacing_override_deleted_and_rule_stays_unpaid():
    reg = load_verified_interactions()
    rule = reg.get("sunder_cascade_contact")
    assert rule is not None and rule.tier == 2 and not rule.is_verified
    assert not official_credit.allowed("sunder_cascade_contact", "shockwave_kills")

    wave = resolve_skill_geometry("Sunder")
    assert wave is not None
    measured = spatial_pattern(wave, 1.0)
    assert research_search.pack_pattern(wave, 1.0) == measured
    with research_search.experiment({"sunder_cascade_contact"}) as applied:
        exp_pat = research_search.pack_pattern(wave, 1.0)
    assert exp_pat == measured, "disproved Sunder even-spacing override must not alter measured wave centres"
    assert "sunder_cascade_contact" not in applied


# ---------------------------------------------------------------------------
# Fix 5: `proxy_rotation.py` — Lightning Rod chains, 100ms delay cap, conservative proximity
# ---------------------------------------------------------------------------


def _lightning_rod_obj() -> DestructibleObjectSpec:
    return DestructibleObjectSpec(
        skill_name="Lightning Rod",
        granted_effect_id="LightningRodPlayer",
        object_kind="rod",
        max_active=10,
        per_cast_count=None,
        wall_length_m=None,
        object_hp=None,
        hit_limit=8,
        shockwave_cd_s=0.0,
        ailment_threshold=0.0,
        blast_radius_m=2.0,
        secondary_radius_m=2.0,
        duration_s=20.0,
        cast_time_s=0.6,
        cooldown_s=0.0,
        mana_cost=30.0,
        expand_delay_s=0.0,
        tags=("attack", "bow", "projectile", "lightning", "area"),
        stat_ids=("number_of_lightning_rods_allowed", "lightning_rod_number_of_chains_allowed"),
    )


def test_fix5_lightning_rod_unpaid_officially_and_fixes_chains_delay_and_proximity():
    reg = load_verified_interactions()
    obj = _lightning_rod_obj()
    spawner = ProxyActor(name="Lightning Rod", average_hit=10_000.0, own_dps=16_500.0, speed=1.65, mana_cost=30.0,
                         blast_radius_m=2.0, tags=("attack", "bow", "lightning"))
    la_unknown_chains = ProxyActor(
        name="Lightning Arrow", average_hit=20_000.0, own_dps=40_000.0, speed=2.0, mana_cost=40.0,
        chains=0, tags=("attack", "bow", "projectile", "lightning"),
        stat_ids=("is_source_of_chaining_lightning_damage", "skill_lightning_rod_burst_delay_ms_override_on_damaging_lightning_rod"),
    )

    # 1. Official mode (allow_tier2=False): strictly unpaid (0 bonus DPS)!
    off_res = price_proxy_rotation(obj, spawner, la_unknown_chains, registry=reg, allow_tier2=False)
    assert not off_res.active and off_res.bonus_dps == 0.0 and off_res.blocked_reason == "tier2_unverified_hypothesis"

    # 2. proxy_actor_from_witness extracts chains from witness/geo/explicit arg
    w_ch = NS(gem_name="Lightning Arrow", speed=2.0, own_dps=40_000.0, average_damage=20_000.0, chain_count=3)
    assert proxy_actor_from_witness(w_ch).chains == 3
    w_no = NS(gem_name="Lightning Arrow", speed=2.0, own_dps=40_000.0, average_damage=20_000.0)
    assert proxy_actor_from_witness(w_no, geo=NS(chain=2)).chains == 2
    assert proxy_actor_from_witness(w_no, chains=4).chains == 4

    # 3. Experimental mode (allow_tier2=True):
    #    - Conservative rod proximity: default 2.0m blast radius gives k_overlap == 2 (NOT 10/10!)
    #    - Unknown chains=0 defaults to conservative 1 (strictly lower burst DPS than explicit chains=2)
    exp_unk = price_proxy_rotation(obj, spawner, la_unknown_chains, registry=reg, allow_tier2=True)
    exp_c1 = price_proxy_rotation(obj, spawner, replace(la_unknown_chains, chains=1), registry=reg, allow_tier2=True)
    exp_c2 = price_proxy_rotation(obj, spawner, replace(la_unknown_chains, chains=2), registry=reg, allow_tier2=True)
    assert exp_unk.active and exp_unk.k_overlap == 2 < 10
    assert exp_unk.realized_dps == pytest.approx(exp_c1.realized_dps), "unknown chains must default to 1, not 2"
    assert exp_c2.realized_dps > exp_c1.realized_dps, "actual chain_count=2 should beat chain_count=1"
    assert "chains=1" in exp_unk.note and "chains=2" in exp_c2.note

    # 4. 100ms Lightning Arrow burst delay cap (<= 10 bursts/s per rod):
    #    At speed=30/s on 1 rod (small radius -> k_overlap=1), burst rate is capped at 10 Hz -> 8 hits exhaust in 0.8s!
    spawner_small = replace(spawner, blast_radius_m=1.0)
    la_fast1 = replace(la_unknown_chains, speed=10.0, own_dps=200_000.0, chains=1)
    la_fast3 = replace(la_unknown_chains, speed=30.0, own_dps=600_000.0, chains=1)
    r10 = price_proxy_rotation(obj, spawner_small, la_fast1, registry=reg, allow_tier2=True)
    r30 = price_proxy_rotation(obj, spawner_small, la_fast3, registry=reg, allow_tier2=True)
    assert r10.k_overlap == 1 and r30.k_overlap == 1
    assert r30.cycle_seconds == pytest.approx(r10.cycle_seconds, rel=1e-4), "100ms delay must cap bursts at 10 Hz/rod"
    assert "delay=100ms" in r30.note

    # Non-LA chaining skill (Arc) lacks the 100ms override -> uses conservative 500ms delay cap (2 Hz/rod)
    arc = ProxyActor(
        name="Arc", average_hit=20_000.0, own_dps=200_000.0, speed=10.0, mana_cost=40.0,
        chains=2, tags=("spell", "chaining", "lightning"),
        stat_ids=("is_source_of_chaining_lightning_damage",),
    )
    r_arc = price_proxy_rotation(obj, spawner_small, arc, registry=reg, allow_tier2=True)
    assert r_arc.active and "delay=500ms" in r_arc.note
    assert r_arc.cycle_seconds > r10.cycle_seconds, "non-LA consumer must respect slower default burst delay"

    # 5. compute_spatial_overlap scales cluster_r with sqrt(n_spawned) while preserving small-cluster Bell behavior
    assert compute_spatial_overlap(n_spawned=3, blast_radius_m=2.5, spacing_m=1.0, wall_length_m=None, max_rule_overlap=3) == 3
    assert compute_spatial_overlap(n_spawned=10, blast_radius_m=1.0, spacing_m=0.8, wall_length_m=None, max_rule_overlap=10) < 10
