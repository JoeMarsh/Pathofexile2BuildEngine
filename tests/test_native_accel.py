"""Stage 1 Native Accelerator, Registry-Driven VerifiedRulesConfig, and Zero-Lua Funnel Tests."""

from __future__ import annotations

import pytest

from poe2_engine import gpu_megabatch as gm
from poe2_engine import native_accel as na
from poe2_engine import official_credit as oc
from poe2_engine import patch_data as pdm
from poe2_engine import spark_hits
from poe2_engine.config import CACHE_DIR, POB_ROOT

pytestmark = pytest.mark.skipif(
    not na.is_available() or not na.is_funnel_available(),
    reason="poe2_accel native library with Stage-1 funnel exports is unavailable",
)

_DEFAULT_BIN = CACHE_DIR / "poe2_patch_data.bin"


@pytest.fixture(scope="module")
def patch_data() -> pdm.PatchData:
    if not _DEFAULT_BIN.is_file():
        pdm.dump_patch_data(_DEFAULT_BIN, pob_root=POB_ROOT)
    pd = pdm.load_patch_data(_DEFAULT_BIN)
    yield pd
    pd.close()


def _base_eval_stats(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "dps": 150_000.0,
        "ehp": 22_000.0,
        "life": 4_200.0,
        "mana": 1_000.0,
        "es": 2_000.0,
        "armour": 10_000.0,
        "evasion": 3_000.0,
        "phys_max_hit": 14_000.0,
        "ele_max_hit": 28_000.0,
        "chaos_max_hit": 12_000.0,
        "resists": [0.0, 75.0, 75.0, 75.0, 50.0],
        "block_chance": 35.0,
        "deflect_chance": 25.0,
        "evade_chance": 30.0,
        "spirit": 100.0,
        "spirit_unreserved": 10.0,
        "mana_regen": 250.0,
        "mana_cost": 30.0,
        "speed": 2.5,
        "crit_chance": 35.0,
        "crit_mult": 3.0,
        "hit_chance": 100.0,
    }
    base.update(overrides)
    return base


def test_build_verified_rules_config_reads_official_credit_dynamically() -> None:
    """`build_verified_rules_config()` must reflect `official_credit.allowed()` & block disproved rules."""
    cfg = na.build_verified_rules_config()
    mask = int(cfg.enabled_mask)

    assert bool(mask & na.RULE_SPARK_REPEAT_HITS) == oc.allowed("spark_repeat_hits", "boss_repeat_hits")
    assert bool(mask & na.RULE_ENERGY_TRIGGERED_SPELL) == oc.allowed("energy_triggered_spell", "one_hit_per_use")
    assert bool(mask & na.RULE_DOEDRE_TOADS) == oc.allowed("doedre_toads", "bursts_on_a_boss")
    assert bool(mask & na.RULE_GREENTUSK_PAIR_REFILL) == oc.allowed("greentusk_pair_refill", "refill")
    assert bool(mask & na.RULE_HERALD_CHAYULA_DECAY_EK) == oc.allowed("herald_of_chayula_decay_any_attack", "decay")

    # Cautious rates match verified_interactions.json!
    if mask & na.RULE_DOEDRE_TOADS:
        assert cfg.doedre_toads_rate == pytest.approx(oc.cautious_rate("doedre_toads"), rel=1e-9)
    if mask & na.RULE_HERALD_CHAYULA_DECAY_EK:
        assert cfg.ek_decay_volley_share == pytest.approx(0.25, rel=1e-9)

    # Disproved or unknown rules MUST NEVER be enabled even if passed in `experimental_rules`!
    assert not na._rule_allowed_with_optional_experiment(
        "totally_unknown_rule_xyz", "any", frozenset({"totally_unknown_rule_xyz"})
    )


def test_verified_rules_zero_unverified_credit_and_python_parity() -> None:
    """Flag==0 -> 1.0x (zero unverified credit); Flag==1 + prereqs -> matches Python; missing prereqs -> 0 credit."""
    cfg_off = na.CVerifiedRulesConfig(enabled_mask=0)
    cfg_on = na.build_verified_rules_config()

    # 1. Spark repeat hits vs `spark_hits.boss_hit_multiplier`
    spark_st = _base_eval_stats(
        dps=120_000.0,
        speed=3.0,
        verified_meta={
            "archetype": na.ARCHETYPE_SPARK,
            "ignite_dps": 20_000.0,
            "skill_duration_s": 4.5,
            "proj_speed_mod": 1.8,
            "proj_count": 14.0,
        },
    )
    py_mult = spark_hits.boss_hit_multiplier(4.5, 1.8, 14.0)
    res_off = na.eval_tier_b_batch([spark_st], verified_rules=cfg_off, boss_runs=4, map_runs=4)[0]
    res_on = na.eval_tier_b_batch([spark_st], verified_rules=cfg_on, boss_runs=4, map_runs=4)[0]
    assert res_off["effective_dps"] == pytest.approx(120_000.0, rel=1e-9)
    assert res_on["effective_dps"] == pytest.approx(100_000.0 * py_mult + 20_000.0, rel=1e-6)

    # 2. Doedre's Undoing + Imminent Doom + Spell Cascade vs missing Windscream / Spell Cascade
    toads_full = _base_eval_stats(
        dps=400_000.0,
        speed=8.0,
        mana_cost=0.0,
        verified_meta={
            "archetype": na.ARCHETYPE_DOEDRE_TOADS,
            "prereq_flags": (
                na.PREREQ_DOEDRE_UNDOING
                | na.PREREQ_IMMINENT_DOOM
                | na.PREREQ_SPELL_CASCADE
                | na.PREREQ_NO_OTHER_CURSES
            ),
            "aux_a": 2.0,
            "aux_b": 2.5,
            "aux_c": 0.0,  # Windscream (0 delay)
            "aux_d": 100_000.0,  # Doom Blast hit
            "aux_e": 2.0,  # area limit <= 2
            "aux_f": 60.0,  # curse mana cost
        },
    )
    toads_no_cascade = _base_eval_stats(
        dps=400_000.0,
        speed=8.0,
        mana_cost=0.0,
        verified_meta={
            **toads_full["verified_meta"],
            "prereq_flags": na.PREREQ_DOEDRE_UNDOING | na.PREREQ_IMMINENT_DOOM | na.PREREQ_NO_OTHER_CURSES,
        },
    )
    toads_delayed = _base_eval_stats(
        dps=400_000.0,
        speed=8.0,
        mana_cost=0.0,
        verified_meta={**toads_full["verified_meta"], "aux_c": 1.5},
    )
    tb_toads = na.eval_tier_b_batch(
        [toads_full, toads_no_cascade, toads_delayed],
        verified_rules=cfg_on,
        boss_runs=4,
        map_runs=4,
    )
    rate = min(2.0 * cfg_on.doedre_toads_rate, 4.0 * 2.5)
    expected_base = 400_000.0 * (rate / 8.0)
    expected_doom = min(2.5, 2.7) * cfg_on.doom_blast_rate * 100_000.0
    assert tb_toads[0]["effective_dps"] == pytest.approx(expected_base + expected_doom, rel=1e-5)
    assert tb_toads[1]["effective_dps"] == pytest.approx(expected_base, rel=1e-5)
    assert tb_toads[2]["effective_dps"] == pytest.approx(400_000.0, rel=1e-9)

    # 3. Herald of Chayula Decay: Ethereal Knives earns cautious 0.25 share; Whirling Blades earns ZERO!
    ek_st = _base_eval_stats(
        dps=100_000.0,
        speed=2.5,
        hit_chance=100.0,
        verified_meta={
            "archetype": na.ARCHETYPE_ETHEREAL_KNIVES,
            "prereq_flags": na.PREREQ_HERALD_OF_CHAYULA,
            "proj_count": 12.0,
            "aux_b": 500.0,
            "aux_c": 2.0,
            "aux_d": 50.0,
            "aux_e": 6.0,
        },
    )
    whirling_st = _base_eval_stats(
        dps=100_000.0,
        speed=2.5,
        hit_chance=100.0,
        verified_meta={**ek_st["verified_meta"], "archetype": na.ARCHETYPE_OTHER_ATTACK},
    )
    tb_ek_off = na.eval_tier_b_batch([ek_st], verified_rules=cfg_off, boss_runs=4, map_runs=4)[0]
    tb_ek_on, tb_wb_on = na.eval_tier_b_batch(
        [ek_st, whirling_st], verified_rules=cfg_on, boss_runs=4, map_runs=4
    )
    assert tb_ek_off["effective_dps"] == pytest.approx(100_000.0, rel=1e-9)
    assert tb_ek_on["effective_dps"] > 120_000.0
    assert tb_wb_on["effective_dps"] == pytest.approx(100_000.0, rel=1e-9)


def test_tier_b_batch_apples_to_apples_scale_and_survival_cliff() -> None:
    """Identical Tier-B scale for incumbent & finalists; glass cannon crushed below balanced survivor."""
    glass = _base_eval_stats(
        dps=3_900_000.0,
        ehp=1_200.0,
        life=1_200.0,
        es=0.0,
        armour=0.0,
        evasion=0.0,
        phys_max_hit=1_200.0,
        ele_max_hit=1_000.0,
        chaos_max_hit=750.0,
        resists=[0.0, -20.0, -20.0, -20.0, -60.0],
        block_chance=0.0,
        deflect_chance=0.0,
        evade_chance=0.0,
    )
    survivor = _base_eval_stats(dps=400_000.0)
    r1 = na.eval_tier_b_batch([glass, survivor], playstyle="balanced", boss_runs=16, map_runs=24, seed=2026)
    r2 = na.eval_tier_b_batch([glass, survivor], playstyle="balanced", boss_runs=16, map_runs=24, seed=2026)
    # Bit-exact determinism across runs
    assert r1 == r2
    assert r1[1]["tier_b_fitness"] > r1[0]["tier_b_fitness"] + 25.0
    assert r1[1]["map_survival_rate"] > r1[0]["map_survival_rate"] + 0.5


def test_funnel_screen_and_rerank_benchmark_and_exotic_freeze(patch_data: pdm.PatchData) -> None:
    """Benchmark 1,000 coupled candidates -> Top-16 Tier-B MT19937 re-rank AND verify exotic-core freeze."""
    arc_idx = patch_data.lookup_gem("Arc")
    conc_idx = patch_data.lookup_gem("Concentrated Area")
    body_idx = patch_data.lookup_base("Abyssal Cuirass")
    life_aff = patch_data.lookup_affix_id("IncreasedLife10")
    fire_res_aff = patch_data.lookup_affix_id("FireResist5")
    cold_res_aff = patch_data.lookup_affix_id("ColdResist5")
    light_res_aff = patch_data.lookup_affix_id("LightningResist5")
    iron_rune = patch_data.lookup_rune("Greater Iron Rune", "armour")
    assert arc_idx >= 0 and body_idx >= 0 and life_aff >= 0

    base_spec = pdm.CompiledBuildSpec(
        class_id=7,
        character_level=95,
        main_gem_idx=arc_idx,
        main_gem_level=20,
        main_gem_quality=20,
        items=[
            pdm.CompiledItem(
                slot=4,
                quality=20,
                base_idx=body_idx,
                affixes=[(life_aff, 1, 80.0, 0.0)],
            )
        ],
    )

    # Build 1,000 coupled (Tree + Supports + Rare Affixes + Runes + Gem Levels) candidates
    aff_pool = [a for a in (fire_res_aff, cold_res_aff, light_res_aff) if a >= 0]
    candidates: list[dict[str, object]] = []
    for i in range(1000):
        life_roll = 80.0 + float((i % 20) * 10.0)
        res_roll = 10.0 + float(((i // 20) % 10) * 4.0)
        affs = [(life_aff, 1, life_roll, 0.0)]
        for a in aff_pool:
            affs.append((a, 1, res_roll, 0.0))
        slvl_delta = 1 + (i % 5) if (i % 7 == 0) else 0
        c: dict[str, object] = {
            "edit_id": 10_000 + i,
            "repl_items": [
                pdm.CompiledItem(
                    slot=4,
                    quality=20,
                    base_idx=body_idx,
                    affixes=affs,
                    runes=[iron_rune] if iron_rune >= 0 and (i % 2 == 0) else [],
                    extra_slvl=[(1, slvl_delta)] if slvl_delta > 0 else [],
                )
            ],
        }
        if conc_idx >= 0 and (i % 3 == 0):
            c["repl_supports"] = [conc_idx]
        candidates.append(c)

    rules = na.build_verified_rules_config()
    # Warmup small call
    _ = na.funnel_screen_and_rerank(
        patch_data, base_spec, candidates[:32], verified_rules=rules, top_k_tier_b=8, tier_b_boss_runs=8, tier_b_map_runs=12
    )
    out = na.funnel_screen_and_rerank(
        patch_data,
        base_spec,
        candidates,
        verified_rules=rules,
        playstyle="balanced",
        top_k_tier_b=16,
        tier_b_boss_runs=16,
        tier_b_map_runs=24,
        seed=2026,
        n_threads=0,
    )
    summ = out["summary"]
    ranked = out["ranked"]
    assert summ["n_candidates"] == 1000
    assert summ["n_tier_a_valid"] == 1000
    assert summ["n_tier_b_reranked"] == 16
    assert len(ranked) == 16
    # Ranked strictly descending by tier_b_fitness
    for j in range(1, len(ranked)):
        assert ranked[j - 1]["tier_b"]["tier_b_fitness"] >= ranked[j]["tier_b"]["tier_b_fitness"] - 1e-9
    # Best finalist strictly beats base incumbent on identical Tier-B scale!
    assert ranked[0]["tier_b"]["tier_b_fitness"] > summ["base_tier_b"]["tier_b_fitness"]
    assert not ranked[0]["tier_b"]["needs_oracle"]
    print(
        f"\n[Funnel 1000->16 Micro-Benchmark] tier_a={summ['tier_a_ms']:.2f}ms "
        f"| tier_b={summ['tier_b_ms']:.2f}ms | total={summ['total_ms']:.2f}ms "
        f"| base_fit={summ['base_tier_b']['tier_b_fitness']:.2f} -> best_fit={ranked[0]['tier_b']['tier_b_fitness']:.2f} "
        f"(win_edit={ranked[0]['edit_id']})"
    )

    # Verify Exotic-Core Freeze: an unmodeled exotic spectre (`needs_oracle == True`) STILL optimizes
    # defenses / affixes / resists / T15 survival around frozen_exotic_dps while reporting needs_oracle=True!
    tc_idx = patch_data.lookup_gem("Tamed Companion")
    exotic_base = pdm.CompiledBuildSpec(
        class_id=2,
        character_level=95,
        main_gem_idx=tc_idx,  # no beast selected -> ORACLE_MINION_OFFENCE!
        items=[
            pdm.CompiledItem(slot=4, quality=20, base_idx=body_idx, affixes=[(life_aff, 1, 40.0, 0.0)])
        ],
    )
    exotic_cands = [
        {
            "edit_id": 1,
            "repl_items": [pdm.CompiledItem(slot=4, quality=20, base_idx=body_idx, affixes=[(life_aff, 1, 20.0, 0.0)])],
        },
        {
            "edit_id": 2,
            "repl_items": [
                pdm.CompiledItem(
                    slot=4,
                    quality=20,
                    base_idx=body_idx,
                    affixes=[(life_aff, 1, 220.0, 0.0), *[(a, 1, 45.0, 0.0) for a in aff_pool]],
                )
            ],
        },
    ]
    ex_out = na.funnel_screen_and_rerank(
        patch_data,
        exotic_base,
        exotic_cands,
        frozen_exotic_dps=350_000.0,
        top_k_tier_b=2,
        tier_b_boss_runs=12,
        tier_b_map_runs=16,
    )
    assert ex_out["summary"]["n_exotic_frozen"] == 2
    assert ex_out["ranked"][0]["edit_id"] == 2
    assert ex_out["ranked"][0]["tier_b"]["needs_oracle"] is True
    assert ex_out["ranked"][0]["tier_b"]["effective_dps"] == pytest.approx(350_000.0, rel=1e-6)
    assert ex_out["ranked"][0]["tier_b"]["life"] > ex_out["ranked"][1]["tier_b"]["life"] + 150.0
    assert ex_out["ranked"][0]["tier_b"]["tier_b_fitness"] > ex_out["summary"]["base_tier_b"]["tier_b_fitness"]

    # Optional RTX 5070 Ti GPU megabatch Tier-A screening integration check
    if gm.is_available():
        gpu_out = na.funnel_screen_and_rerank(
            patch_data,
            base_spec,
            candidates[:128],
            verified_rules=rules,
            top_k_tier_b=16,
            tier_b_boss_runs=8,
            tier_b_map_runs=12,
            use_gpu_tier_a=True,
            gpu_n_trials=512,
        )
        assert gpu_out["summary"]["used_gpu_tier_a"] is True
        assert len(gpu_out["ranked"]) == 16
        print(
            f"[Funnel GPU Tier-A 128->16] tier_a_gpu={gpu_out['summary']['tier_a_ms']:.2f}ms "
            f"| tier_b={gpu_out['summary']['tier_b_ms']:.2f}ms | total={gpu_out['summary']['total_ms']:.2f}ms"
        )
