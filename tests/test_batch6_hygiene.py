"""Focused unit tests for Batch 6 optimizer hygiene & dead-allocation pruning (E25-E29)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import _pick_anoint_notable, prune_dead_gear_slots, reselect_amulet_anoint, synthesize_gear_plan
from poe2_engine.hazard_rotation import _events
from poe2_engine.optimizer import _has_rage_source, can_break_armour
from poe2_engine.tree_optimizer import score_node_relevance


def test_e25_uul_netol_bias_reduced():
    src = (Path(__file__).resolve().parents[1] / "src" / "poe2_engine" / "data_extractor.py").read_text(encoding="utf-8")
    assert 'elif name_low == "uul-netol\'s embrace" and ("physical" in active_tags or is_minion):\n                    score += 0.5' in src


def test_e26_prune_dead_gear_slots_prospero_ci_and_bm():
    items = [
        {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Sword\nFlamberge"},
        {"slot": "Prospero's Coin 1", "raw": "Rarity: MAGIC\nProspero's Coin\nProspero's Coin"},
        {"slot": "Prospero's Coin 2", "raw": "Rarity: MAGIC\nProspero's Coin\nProspero's Coin"},
        {"slot": "Flask 1", "raw": "Rarity: MAGIC\nSaturated Ultimate Life Flask\nUltimate Life Flask"},
        {"slot": "Flask 2", "raw": "Rarity: MAGIC\nSaturated Ultimate Mana Flask\nUltimate Mana Flask"},
    ]
    # Without Prospero's Blade (1053), on CI + Blood Magic: all 4 dead auxiliary slots pruned
    pruned = prune_dead_gear_slots(
        items,
        allocated_node_ids={1, 2, 3},
        blood_magic=True,
        chaos_immune=True,
        defense_profile="ci_es",
    )
    assert [it["slot"] for it in pruned] == ["Weapon 1"]

    # With Prospero's Blade (1053) allocated and non-CI, non-BM: all kept
    kept = prune_dead_gear_slots(
        items,
        allocated_node_ids={1053, 2, 3},
        blood_magic=False,
        chaos_immune=False,
        defense_profile="life_armour",
    )
    assert len(kept) == 5

    # Unique flasks must never be stripped even on CI / Blood Magic
    uniq_items = [
        {"slot": "Flask 1", "raw": "Rarity: UNIQUE\nOlroth's Resolve\nUltimate Life Flask"},
        {"slot": "Flask 2", "raw": "Rarity: UNIQUE\nLavianga's Spirit\nUltimate Mana Flask"},
    ]
    assert len(prune_dead_gear_slots(uniq_items, blood_magic=True, chaos_immune=True)) == 2


def test_e26_ci_synthesize_gear_omits_default_life_flask():
    gd = load_game_data()
    gem = gd.gems_by_name["Essence Drain"]
    gp = synthesize_gear_plan(
        gd, gem, tier_name="endgame", ascendancy_name="Lich",
        defense_profile_override="ci_es", offense_profile_override="chaos_dot",
    )
    slots = {it["slot"] for it in gp.items}
    assert "Flask 1" not in slots
    assert "Flask 2" in slots


def test_e27_can_break_armour_and_rage_source_gates():
    gd = load_game_data()
    evis = gd.gems_by_name["Eviscerate"]
    ab = gd.gems_by_name["Armour Breaker"]
    assert not can_break_armour(evis, offense_profile="hit_crit")
    assert can_break_armour(ab, offense_profile="hit_crit")
    assert can_break_armour(evis, eval_stats=SimpleNamespace(can_armour_break=True))
    assert can_break_armour(evis, utility_groups=[{"enabled": True, "gems": [{"name": "Armour Breaker"}]}])

    no_rage_stats = SimpleNamespace(
        maximum_rage=30.0,
        rage_on_hit=0.0,
        rage_on_ignite=0.0,
        rage_regen=0.0,
        minimum_rage=0.0,
        gain_maximum_rage_on_hit_chance=0.0,
        current_rage=0.0,
    )
    assert not _has_rage_source(evis, no_rage_stats, [])
    assert _has_rage_source(evis, no_rage_stats, [gd.gems_by_name["Eternal Rage"]])
    with_rage_stats = SimpleNamespace(**{**no_rage_stats.__dict__, "rage_on_hit": 2.0})
    assert _has_rage_source(evis, with_rage_stats, [])


def test_e28_no_forces_of_nature_on_phys_or_brutality():
    gd = load_game_data()
    evis = gd.gems_by_name["Eviscerate"]
    anoint_phys = _pick_anoint_notable(
        gd, evis, "One Hand Sword", "life_armour", offense_profile="bleed", tier_name="endgame", has_brutality=True
    )
    assert anoint_phys.lower() != "forces of nature"
    anoint_hit = _pick_anoint_notable(
        gd, evis, "One Hand Sword", "life_armour", offense_profile="hit_crit", tier_name="endgame", has_brutality=True
    )
    assert anoint_hit.lower() != "forces of nature"

    # Re-selecting a stale Forces of Nature anoint replaces it on Brutality builds
    gp = synthesize_gear_plan(
        gd, evis, tier_name="endgame", ascendancy_name="Master at Arms",
        defense_profile_override="life_armour", offense_profile_override="hit_crit",
    )
    gp.anoint_notable = "Forces of Nature"
    fixed = reselect_amulet_anoint(gp, gd, evis, tier_name="endgame", has_brutality=True)
    assert fixed.anoint_notable.lower() != "forces of nature"


def test_e28_score_node_relevance_skips_dead_command_and_ele_pen():
    cmd_node = {"name": "At your Command", "stats": ["Minions deal 10% increased Damage with Command Skills"]}
    pen_node = {"name": "Forces of Nature", "stats": ["Attack Damage Penetrates 15% of Enemy Elemental Resistances"]}
    assert score_node_relevance(cmd_node, [("damage", 5.0), ("attack", 3.0)]) == 0.0
    assert score_node_relevance(cmd_node, [("minion", 8.0), ("damage", 5.0)]) > 0.0
    assert score_node_relevance(pen_node, [("attack", 5.0), ("damage", 5.0)]) == 0.0
    assert score_node_relevance(pen_node, [("elemental", 6.0), ("attack", 5.0)]) > 0.0


def test_e29_hazard_rearm_matches_pob2_formula():
    # CalcOffence.lua:2035-2068: 1 + HazardRearmChance / 100, clamped in 1s pack window by floor(1 / rearm_time)
    w = SimpleNamespace(hazard_rearm_chance=50.0, hazard_rearm_time=0.6)
    assert _events(w, 2.0, pack=False) == 3.0
    assert _events(w, 2.0, pack=True) == 3.0  # floor(1.0/0.6)=1 >= 0.5
    w_slow = SimpleNamespace(hazard_rearm_chance=50.0, hazard_rearm_time=1.5)
    assert _events(w_slow, 2.0, pack=False) == 3.0
    assert _events(w_slow, 2.0, pack=True) == 2.0  # floor(1.0/1.5)=0 -> no pack rearm
