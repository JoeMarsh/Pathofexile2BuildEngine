"""Positive and negative controls for scoring.py `life_unreserved` effective pool & life-cost scaling."""

from __future__ import annotations

import pytest

from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, EvaluationResult
from poe2_engine.scoring import score_evaluation
from poe2_engine.sim import _effective_max_life


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def _mk_eval(
    *,
    life: float = 3000.0,
    life_unreserved: float = 3000.0,
    energy_shield: float = 0.0,
    life_cost: float = 0.0,
    life_regen: float = 120.0,
    speed: float = 2.0,
) -> EvaluationResult:
    st = BuildStats.from_dict({
        "effectiveDPS": 350_000.0,
        "totalDPS": 350_000.0,
        "averageDamage": 175_000.0,
        "speed": speed,
        "critChance": 25.0,
        "critMultiplier": 250.0,
        "hitChance": 100.0,
        "manaCost": 20.0,
        "lifeCost": life_cost,
        "life": life,
        "lifeUnreserved": life_unreserved,
        "energyShield": energy_shield,
        "mana": 1000.0,
        "manaUnreserved": 1000.0,
        "spirit": 180.0,
        "spiritUnreserved": 20.0,
        "totalEHP": 30_000.0,
        "physMaxHit": 12_000.0,
        "fireMaxHit": 30_000.0,
        "coldMaxHit": 30_000.0,
        "lightningMaxHit": 30_000.0,
        "chaosMaxHit": 20_000.0,
        "fireRes": 75.0,
        "coldRes": 75.0,
        "lightningRes": 75.0,
        "chaosRes": 60.0,
        "lifeRegen": life_regen,
        "manaRegen": 150.0,
    })
    return EvaluationResult(
        ok=True,
        character_level=95,
        class_name="Witch",
        ascendancy_name="Infernalist",
        main_skill_name="Spark",
        used_passives=110,
        used_ascendancy=8,
        stats=st,
    )


def test_life_unreserved_reduces_scored_effective_pool_matching_sim(gd):
    """Positive control: reserving half of 3000 Life -> 1500 unreserved triggers Low Effective Pool in SC & HC."""
    spark = gd.find_gem("Spark")
    tier = BUDGET_TIERS["endgame"]

    ev_full = _mk_eval(life=3000.0, life_unreserved=3000.0, energy_shield=0.0)
    ev_reserved = _mk_eval(life=3000.0, life_unreserved=1500.0, energy_shield=0.0)

    assert _effective_max_life(ev_full.stats) == pytest.approx(3000.0)
    assert _effective_max_life(ev_reserved.stats) == pytest.approx(1500.0)

    sc_full = score_evaluation(ev_full, tier, spark, 5.0, playstyle="softcore")
    sc_res = score_evaluation(ev_reserved, tier, spark, 5.0, playstyle="softcore")
    assert not any("Low Effective Pool" in v for v in sc_full.violations)
    assert any("Low Effective Pool (1500 < 1800)" in v for v in sc_res.violations)
    assert sc_res.overall < sc_full.overall

    hc_full = score_evaluation(ev_full, tier, spark, 5.0, playstyle="hardcore")
    hc_res = score_evaluation(ev_reserved, tier, spark, 5.0, playstyle="hardcore")
    assert not any("Low Effective Pool" in v for v in hc_full.violations)
    assert any("Low Effective Pool (1500 < 3000)" in v for v in hc_res.violations)
    assert hc_res.overall < hc_full.overall


def test_life_unreserved_zero_or_over_max_falls_back_to_life(gd):
    """Negative control: unset life_unreserved=0 (or stale > life) falls back to full s.life=3000."""
    spark = gd.find_gem("Spark")
    tier = BUDGET_TIERS["endgame"]

    ev_full = _mk_eval(life=3000.0, life_unreserved=3000.0, energy_shield=0.0)
    ev_unset = _mk_eval(life=3000.0, life_unreserved=0.0, energy_shield=0.0)
    ev_stale = _mk_eval(life=3000.0, life_unreserved=3500.0, energy_shield=0.0)

    assert _effective_max_life(ev_unset.stats) == pytest.approx(3000.0)
    assert _effective_max_life(ev_stale.stats) == pytest.approx(3000.0)

    sc_full = score_evaluation(ev_full, tier, spark, 5.0, playstyle="softcore")
    sc_unset = score_evaluation(ev_unset, tier, spark, 5.0, playstyle="softcore")
    sc_stale = score_evaluation(ev_stale, tier, spark, 5.0, playstyle="softcore")

    assert sc_unset.overall == sc_full.overall
    assert sc_unset.violations == sc_full.violations
    assert sc_stale.overall == sc_full.overall
    assert sc_stale.violations == sc_full.violations


def test_life_unreserved_scales_life_cost_drain_penalties(gd):
    """Reserved Life shrinks the usable Life denominator for life-cost drain scaling (matching pool)."""
    spark = gd.find_gem("Spark")
    tier = BUDGET_TIERS["endgame"]

    # Add 2000 ES so both builds clear min_pool (1800) cleanly, isolating the life-cost drain penalty!
    # life_burn = 400/s (200 * 2.0), life_rec = 220/s (+ life flask rate ~50/s -> net drain > 10% of 1500, < 10% of 3000!)
    ev_full = _mk_eval(life=3000.0, life_unreserved=3000.0, energy_shield=2000.0, life_cost=260.0, life_regen=280.0, speed=2.0)
    ev_res = _mk_eval(life=3000.0, life_unreserved=1500.0, energy_shield=2000.0, life_cost=260.0, life_regen=280.0, speed=2.0)

    sc_full = score_evaluation(ev_full, tier, spark, 5.0, playstyle="softcore")
    sc_res = score_evaluation(ev_res, tier, spark, 5.0, playstyle="softcore")
    assert sc_res.overall < sc_full.overall, (
        f"Expected higher life-cost drain penalty with reserved life ({sc_res.overall} vs {sc_full.overall})"
    )
