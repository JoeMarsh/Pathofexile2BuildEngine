"""Regression tests for strict PoE2 rare armour prefix budgets & Spear ascendancy affinity."""

from __future__ import annotations

import re

from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.synergy import compute_skill_ascendancy_affinity


_ARMOUR_PREFIX_PATTERNS = (
    re.compile(r"^\+\d+ to maximum Life$"),
    re.compile(r"^\+\d+ to Evasion Rating$"),
    re.compile(r"^\+\d+ to maximum Energy Shield$"),
    re.compile(r"^\+\d+ to Armour$"),
    re.compile(r"^\d+% increased (Evasion and Energy Shield|Evasion Rating|Energy Shield|Armour)$"),
    re.compile(r"^\+\d+ to Spirit$"),
    re.compile(r"^\d+% increased Movement Speed$"),
    re.compile(r"^Adds \d+ to \d+ Physical Damage to Attacks$"),
)


def _count_armour_prefixes(raw_item: str) -> list[str]:
    mods = [
        line.strip()
        for line in raw_item.splitlines()
        if line.strip()
        and not line.startswith(
            ("Rarity:", "Engine ", "Quality:", "Sockets:", "Rune:", "Implicits:", "Catalyst", "Allocates")
        )
    ]
    # Skip base item name (first remaining line)
    return [m for m in mods[1:] if any(p.match(m) for p in _ARMOUR_PREFIX_PATTERNS)]


def test_rare_armour_slots_respect_poe2_three_prefix_cap() -> None:
    gd = load_game_data(CACHE_DIR, auto_extract=True)

    cases = [
        ("Invoker", "Twister", "life_evasion"),
        ("Invoker", "Ice Strike", "es_hybrid"),
        ("Martial Artist", "Whirling Assault", "es_hybrid"),
        ("Deadeye", "Twister", "life_evasion"),
        ("Blood Mage", "Arc", "es_hybrid"),
        ("Titan", "Sunder", "life_armour"),
        ("Infernalist", "Skeletal Arsonist", "es_hybrid"),
    ]

    for asc, skill, def_prof in cases:
        gem = gd.find_gem(skill)
        gp = synthesize_gear_plan(
            gd,
            gem,
            tier_name="endgame",
            char_level=95,
            ascendancy_name=asc,
            defense_profile_override=def_prof,
        )
        by_slot = {it["slot"]: it["raw"] for it in gp.items}
        for slot in ("Body Armour", "Helmet", "Gloves", "Boots"):
            prefixes = _count_armour_prefixes(by_slot[slot])
            assert len(prefixes) <= 3, f"{asc}::{skill} {slot} has {len(prefixes)} prefixes (>3): {prefixes}"

        # Invoker Lead me through Grace & Hollow Palm chests must NOT stack +Life on top of triple EV/ES prefixes
        if asc in ("Invoker", "Martial Artist"):
            body_prefixes = _count_armour_prefixes(by_slot["Body Armour"])
            assert not any("to maximum Life" in p for p in body_prefixes), f"{asc} Body Armour still has illegal +Life: {body_prefixes}"
            assert not any("to Spirit" in p for p in body_prefixes), f"{asc} Body Armour still has illegal +Spirit: {body_prefixes}"


def test_huntress_spear_affinity_ranks_amazon_and_ritualist() -> None:
    gd = load_game_data(CACHE_DIR, auto_extract=True)

    def _top_ascendancies(skill_name: str, k: int) -> list[str]:
        gem = gd.find_gem(skill_name)
        scored = []
        for cls in gd.classes.values():
            for asc in cls.ascendancies:
                scored.append((compute_skill_ascendancy_affinity(gem, asc, cls, gd), asc.name))
        scored.sort(reverse=True)
        return [name for _, name in scored[:k]]

    twister_top5 = _top_ascendancies("Twister", 5)
    assert "Deadeye" in twister_top5[:4]
    assert "Spirit Walker" in twister_top5[:4]
    assert "Amazon" in twister_top5[:4]
    assert "Ritualist" in twister_top5
    assert "Invoker" not in twister_top5

    ls_top4 = _top_ascendancies("Lightning Spear", 4)
    assert set(ls_top4) == {"Spirit Walker", "Amazon", "Deadeye", "Ritualist"}

    sunder_top5 = _top_ascendancies("Sunder", 5)
    assert sunder_top5[0] == "Titan"


def test_spirit_gem_strict_compatibility_and_crossbow_scaling() -> None:
    from poe2_engine.optimizer import _compute_main_skill_count, _default_stat_set_for_gem, _pick_spirit_gems

    gd = load_game_data(CACHE_DIR, auto_extract=True)

    # Spells must NEVER receive Mirage Archer, Attack Heralds, or non-Fire Raging Spirits
    ef_sp = [g.name for g in _pick_spirit_gems(gd, gd.find_gem("Ember Fusillade"), 150, "es_hybrid", "balanced", "Wand")]
    assert "Mirage Archer" not in ef_sp
    assert "Herald of Ash" not in ef_sp
    assert "Raging Spirits" in ef_sp  # Fire spell -> legal!

    bc_sp = [g.name for g in _pick_spirit_gems(gd, gd.find_gem("Bone Cage"), 150, "es_hybrid", "balanced", "Wand")]
    assert "Herald of Blood" not in bc_sp
    assert "Raging Spirits" not in bc_sp
    assert "Mirage Archer" not in bc_sp

    # 2H Crossbow must NEVER receive Magma Barrier (Shield-only!) or empty Mirage Archer
    pb_arm = [g.name for g in _pick_spirit_gems(gd, gd.find_gem("Permafrost Bolts"), 150, "life_armour", "balanced", "Crossbow")]
    assert "Magma Barrier" not in pb_arm
    assert "Mirage Archer" not in pb_arm
    assert "Herald of Ice" in pb_arm

    # Crossbow default defense profile should be life_evasion, and Galvanic Shards / Permafrost Bolts scaled accurately
    gp_pb = synthesize_gear_plan(gd, gd.find_gem("Permafrost Bolts"), "endgame", 95, ascendancy_name="Witchhunter")
    assert gp_pb.defense_profile == "life_evasion"
    assert _default_stat_set_for_gem(gd.find_gem("Galvanic Shards")) == 2
    assert _default_stat_set_for_gem(gd.find_gem("Stormblast Bolts")) == 2
    assert _compute_main_skill_count(gd.find_gem("Permafrost Bolts"), [], tree_version="0_5") == 5
    assert _compute_main_skill_count(gd.find_gem("Galvanic Shards"), [], tree_version="0_5") == 2


def test_hollow_palm_martial_artist_optimizes_full_supports() -> None:
    import networkx as nx
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.optimizer import optimize_support_gems
    from poe2_engine.pob_runtime import PoBWorker

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    cls = gd.find_class("Monk")
    asc = gd.find_ascendancy(cls, "Martial Artist")
    gem = gd.find_gem("Whirling Assault")
    gp = synthesize_gear_plan(gd, gem, "endgame", 95, ascendancy_name="Martial Artist")
    hp_nid = next(int(nid) for nid, nd in gd.nodes.items() if str(nd.get("name", "")).strip().lower() == "hollow palm technique")
    hp_path = [n for n in nx.shortest_path(gd.main_graph, cls.start_node_id, hp_nid) if n != cls.start_node_id]

    w = PoBWorker()
    try:
        sups, ev = optimize_support_gems(
            w, gd, cls, asc, 95, gem, [], gp, hp_path, {}, BUDGET_TIERS["endgame"], 5,
            config=dict(HONEST_BOSS_CONFIG),
        )
        assert len(sups) == 5, f"Expected 5 Hollow Palm supports, got {[s.name for s in sups]}"
        assert ev.ok and ev.stats.effective_dps > 1_500
    finally:
        w.close()


def test_poe2_max_hit_floors_do_not_crush_life_evasion_builds() -> None:
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.pob_runtime import BuildStats, EvaluationResult
    from poe2_engine.scoring import score_evaluation

    assert (BUDGET_TIERS["ssf"].target_min_phys_max_hit, BUDGET_TIERS["ssf"].target_min_ele_max_hit) == (2500.0, 8000.0)
    assert (BUDGET_TIERS["super_budget"].target_min_phys_max_hit, BUDGET_TIERS["super_budget"].target_min_ele_max_hit) == (2500.0, 8000.0)
    assert (BUDGET_TIERS["league_start"].target_min_phys_max_hit, BUDGET_TIERS["league_start"].target_min_ele_max_hit) == (2800.0, 9500.0)
    assert (BUDGET_TIERS["mid_game"].target_min_phys_max_hit, BUDGET_TIERS["mid_game"].target_min_ele_max_hit) == (3500.0, 12000.0)
    assert (BUDGET_TIERS["endgame"].target_min_phys_max_hit, BUDGET_TIERS["endgame"].target_min_ele_max_hit) == (4500.0, 15000.0)

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    tier = BUDGET_TIERS["endgame"]
    twister = gd.find_gem("Twister")
    arsonist = gd.find_gem("Skeletal Arsonist")

    common = {
        "fireRes": 75.0, "coldRes": 75.0, "lightningRes": 75.0, "chaosRes": 65.0,
        "spirit": 200.0, "spiritUnreserved": 20.0,
        "str": 150.0, "dex": 200.0, "int": 150.0,
        "reqStr": 100.0, "reqDex": 150.0, "reqInt": 100.0,
        "manaRegen": 90.0, "manaCost": 20.0,
    }
    # Realistic PoE2 0.5 Life+Evasion endgame Twister (Spirit Walker / Deadeye / Amazon)
    ev_twister = EvaluationResult(
        ok=True,
        character_level=95,
        class_name="Huntress",
        ascendancy_name="Spirit Walker",
        main_skill_name="Twister",
        used_passives=100,
        used_ascendancy=8,
        stats=BuildStats.from_dict({
            **common,
            "effectiveDPS": 650_000.0, "combinedDPS": 650_000.0, "totalDPS": 650_000.0,
            "life": 3100.0, "energyShield": 300.0, "totalEHP": 34_000.0,
            "physMaxHit": 4200.0, "minEleMaxHit": 14_000.0,
            "fireMaxHit": 14_000.0, "coldMaxHit": 14_000.0, "lightningMaxHit": 14_000.0, "chaosMaxHit": 10_000.0,
            "evasion": 18_000.0, "evadeChance": 74.0, "deflectChance": 50.0, "deflectEffect": 40.0,
            "moveSpeedMod": 1.35, "speed": 3.5, "lifeRegen": 60.0, "lifeLeechRate": 450.0,
        }),
    )
    # Realistic ES-stacking Infernalist with lower DPS but huge ES max-hit
    ev_infernalist = EvaluationResult(
        ok=True,
        character_level=95,
        class_name="Witch",
        ascendancy_name="Infernalist",
        main_skill_name="Skeletal Arsonist",
        used_passives=100,
        used_ascendancy=8,
        stats=BuildStats.from_dict({
            **common,
            "effectiveDPS": 320_000.0, "combinedDPS": 320_000.0, "totalDPS": 320_000.0,
            "life": 1800.0, "energyShield": 7200.0, "totalEHP": 58_000.0,
            "physMaxHit": 10_500.0, "minEleMaxHit": 34_000.0,
            "fireMaxHit": 34_000.0, "coldMaxHit": 34_000.0, "lightningMaxHit": 34_000.0, "chaosMaxHit": 20_000.0,
            "moveSpeedMod": 1.15, "speed": 2.0, "esRechargeRate": 2500.0, "esRechargeDelay": 2.2,
        }),
    )

    sc_twister = score_evaluation(ev_twister, tier, twister, 80.0, playstyle="balanced")
    sc_infernalist = score_evaluation(ev_infernalist, tier, arsonist, 80.0, playstyle="balanced")

    assert sc_twister.feasible, f"Realistic Life+Evasion endgame build should pass balanced floors: {sc_twister.violations}"
    assert not any("Max Hit" in v for v in sc_twister.violations), f"Unexpected Max Hit violation: {sc_twister.violations}"
    assert sc_twister.overall > sc_infernalist.overall, (
        f"High-DPS Life+Evasion Twister ({sc_twister.overall:.2f}) should beat lower-DPS Infernalist ES-stacker ({sc_infernalist.overall:.2f})"
    )

    # Hardcore still enforces strict 1.40x un-deflected Max-Hit floors (6300 / 21000)
    hc_twister = score_evaluation(ev_twister, tier, twister, 80.0, playstyle="hardcore")
    hc_infernalist = score_evaluation(ev_infernalist, tier, arsonist, 80.0, playstyle="hardcore")
    assert any("Phys Max Hit" in v for v in hc_twister.violations)
    assert hc_infernalist.overall > hc_twister.overall


