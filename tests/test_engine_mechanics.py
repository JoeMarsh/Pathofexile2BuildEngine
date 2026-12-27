"""End-to-end verification tests: PoE2 game mechanics, scaling, audits, uniques, minions, and supports."""

from __future__ import annotations

from contextlib import nullcontext
import json
from pathlib import Path

from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import extract_all_data, load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.leveling import solve_leveling_progression
from poe2_engine.optimizer import run_endgame_optimization, save_optimization_outputs
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import decode_pob_code, encode_pob_code


def test_endgame_scaling_curses_crit_runes_jewels_anoint_and_seeds(game_data, economy, pob_worker) -> None:
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import DEFAULT_SKILL_SEEDS, _build_spec_dict, _pick_spirit_gems, _pick_utility_skill_groups

    gd = game_data
    econ = economy

    # Verify 0.5 S-tier skill seeds are present
    assert "Whirling Assault" in DEFAULT_SKILL_SEEDS["Monk"]
    assert "Spark" in DEFAULT_SKILL_SEEDS["Witch"]

    witch = gd.find_class("Witch")
    bm = gd.find_ascendancy(witch, "Blood Mage")
    spark = gd.find_gem("Spark")
    gear = synthesize_gear_plan(gd, spark, tier_name="endgame", char_level=95, economy=econ)
    assert gear.anoint_notable != ""
    assert gear.jewel_raw != ""
    assert any("Rune:" in it["raw"] for it in gear.items)
    assert any("Allocates " in it["raw"] for it in gear.items)

    spirits = _pick_spirit_gems(gd, spark, max_spirit=190, defense_profile=gear.defense_profile)
    utilities = _pick_utility_skill_groups(gd, spark, gem_level=20, gem_quality=20)
    assert any("Elemental Weakness" in g["label"] for g in utilities)

    with nullcontext(pob_worker) as w:
        ev_no_util = w.evaluate_spec(_build_spec_dict(
            witch, bm, 95, spark, [], spirits, gear, [], {}, 20, 20, HONEST_BOSS_CONFIG,
        ))
        ev_with_util = w.evaluate_spec(_build_spec_dict(
            witch, bm, 95, spark, [], spirits, gear, [], {}, 20, 20, HONEST_BOSS_CONFIG,
            utility_groups=utilities,
        ))
        assert ev_no_util.ok and ev_with_util.ok
        # Elemental Weakness curse boosts real PoB2 DPS without unverified Mana Tempest auto-socketing!
        assert ev_with_util.stats.effective_dps > ev_no_util.stats.effective_dps * 1.20
        # Crit gear must elevate crit multiplier well above base 2.0 (bare 0-node Spark gear = 2.62x with the rolls of this budget)
        assert ev_with_util.stats.crit_multiplier > 2.55


def test_mechanical_audit_minion_counts_earned_config_and_pob_diff(game_data, economy, pob_worker) -> None:
    from poe2_engine.audit import audit_reference_pob, run_engine_mechanical_audit

    gd = game_data
    econ = economy

    rep = run_engine_mechanical_audit(gd, econ)
    assert rep.tree_version
    status_by_sub = {c.subsystem: c.status for c in rep.checks}
    # Core new mechanics must all PASS live PoB2 introspection!
    assert any("Ring 3" in k and v == "PASS" for k, v in status_by_sub.items())
    assert any("Catalysts" in k and v == "PASS" for k, v in status_by_sub.items())
    assert any("Spirit Skill Support" in k and v == "PASS" for k, v in status_by_sub.items())
    assert any("Dynamic Minion Counts" in k and v == "PASS" for k, v in status_by_sub.items())
    assert any("Earned Combat Conditions" in k and v == "PASS" for k, v in status_by_sub.items())
    assert any("Hollow Palm" in k and v == "PASS" for k, v in status_by_sub.items())
    assert any("Meta-Trigger Loops" in k and v == "PASS" for k, v in status_by_sub.items())
    assert all(c.status == "PASS" for c in rep.checks)
    assert rep.sample_builds["Infernalist::Skeletal Arsonist"]["count"] >= 6
    assert rep.sample_builds["Infernalist::Skeletal Arsonist"]["dps"] > 15_000
    coc_sample = rep.sample_builds["Stormweaver::Cast on Critical"]
    if coc_sample.get("skill_trigger_rate", 0.0) > 0.0:
        assert coc_sample["dps"] > 2_000
    else:
        assert coc_sample["dps"] > 30_000

    # Verify audit_reference_pob works cleanly on a real exported XML build
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict, _pick_spirit_gems, _pick_utility_skill_groups, infer_earned_config

    ranger = gd.find_class("Ranger")
    de = gd.find_ascendancy(ranger, "Deadeye")
    gem = gd.find_gem("Ice Shot")
    gear = synthesize_gear_plan(gd, gem, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Deadeye")
    sp = _pick_spirit_gems(gd, gem, max_spirit=190, defense_profile=gear.defense_profile)
    ut = _pick_utility_skill_groups(gd, gem, gem_level=20, gem_quality=20)
    cfg = infer_earned_config(HONEST_BOSS_CONFIG, gem, sp, ut)
    with nullcontext(pob_worker) as w:
        ev = w.evaluate_spec(_build_spec_dict(
            ranger, de, 95, gem, gd.get_compatible_supports(gem, limit=5)[:5], sp, gear,
            [], {}, 20, 20, cfg, include_exports=True, utility_groups=ut, game_data=gd,
        ))
        assert ev.ok and ev.pob_xml

    diff = audit_reference_pob(ev.pob_xml, budget_tier="endgame")
    assert diff.reference_ascendancy == "Deadeye"
    assert diff.reference_skill == "Ice Shot"
    assert diff.potential_padding_flags == []


def test_deflection_scoring_patch10_neutrality_defense_override_and_unique_skills(tmp_path: Path, game_data, economy) -> None:
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _compute_main_skill_count
    from poe2_engine.pob_runtime import BuildStats, EvaluationResult
    from poe2_engine.scoring import score_evaluation

    gd = game_data
    econ = economy
    tier = BUDGET_TIERS["endgame"]

    # 1. Deflection-aware Max Hit scoring rewards Evasion+Deflection fairly vs 0% Deflect glass cannon
    twister = gd.find_gem("Twister")
    base_raw = {
        "effectiveDPS": 600_000.0, "combinedDPS": 600_000.0, "totalDPS": 600_000.0, "life": 3400.0, "energyShield": 400.0,
        "totalEHP": 35_000.0, "physMaxHit": 3200.0, "minEleMaxHit": 11_000.0, "fireMaxHit": 11_000.0, "coldMaxHit": 11_000.0,
        "lightningMaxHit": 11_000.0, "chaosMaxHit": 10_000.0,
        "fireRes": 75.0, "coldRes": 75.0, "lightningRes": 75.0, "chaosRes": 75.0,
        "spirit": 200.0, "spiritUnreserved": 20.0, "str": 150.0, "dex": 200.0, "int": 150.0,
        "reqStr": 100.0, "reqDex": 150.0, "reqInt": 100.0, "moveSpeedMod": 1.3, "speed": 3.5,
        "manaRegen": 80.0, "manaCost": 20.0, "lifeRegen": 50.0, "lifeLeechRate": 400.0,
        "deflectEffect": 40.0,
    }
    ev_meta = dict(character_level=95, class_name="Huntress", ascendancy_name="Ritualist", main_skill_name="Twister", used_passives=100, used_ascendancy=8)
    ev_glass = EvaluationResult(ok=True, stats=BuildStats.from_dict({**base_raw, "evadeChance": 0.0, "deflectChance": 0.0}), **ev_meta)
    ev_defl = EvaluationResult(ok=True, stats=BuildStats.from_dict({**base_raw, "evadeChance": 72.0, "deflectChance": 60.0}), **ev_meta)
    sc_glass = score_evaluation(ev_glass, tier, twister, 70.0)
    sc_defl = score_evaluation(ev_defl, tier, twister, 70.0)
    assert sc_defl.overall > sc_glass.overall
    assert sc_defl.defense_score > sc_glass.defense_score

    # 2. Patch 1.0 auto-disables hardcoded 0.5 overlaps while keeping Spirit Minions active
    arsonist = gd.find_gem("Skeletal Arsonist")
    assert _compute_main_skill_count(twister, [], tree_version="0_5", strict_single_hit=False) == 5
    assert _compute_main_skill_count(twister, [], tree_version="1_0", strict_single_hit=False) == 1
    assert _compute_main_skill_count(twister, [], tree_version="0_5", strict_single_hit=True) == 1
    assert _compute_main_skill_count(arsonist, [], estimated_spirit=260, tree_version="1_0", strict_single_hit=True) >= 4

    # 3. Searchable Defense Profile override (CI/ES Deadeye Bow) + Structural Relative Rare Cost
    ice_shot = gd.find_gem("Ice Shot")
    g_es_bow = synthesize_gear_plan(gd, ice_shot, tier_name="endgame", char_level=95, economy=econ, defense_profile_override="es_hybrid")
    assert g_es_bow.defense_profile == "es_hybrid"
    assert any("Energy Shield" in it["raw"] for it in g_es_bow.items if it["slot"] == "Body Armour")

    g_unarmed = synthesize_gear_plan(gd, gd.find_gem("Whirling Assault"), tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Martial Artist")
    g_ritualist = synthesize_gear_plan(gd, twister, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Ritualist")
    g_ssf = synthesize_gear_plan(gd, twister, tier_name="ssf", char_level=92, economy=econ, ascendancy_name="Ritualist")
    assert g_unarmed.estimated_divines < g_ritualist.estimated_divines
    assert g_ssf.estimated_divines == 0.0


def test_mechanical_prerequisites_ranged_supports_and_boss_cadence(game_data, economy, pob_worker) -> None:
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import (
        _pick_utility_skill_groups,
        infer_earned_config,
        is_viable_main_skill,
        optimize_support_gems,
    )
    from poe2_engine.scoring import realized_cycle_dps_multiplier as _skill_boss_uptime_factor

    gd = game_data
    econ = economy

    # 1. Exclude Cull-only / Corpse-only charge generators and Glory/Combo conditional finishers from standalone sweep
    for excluded in ("Profane Ritual", "Cull The Weak", "Killing Palm", "Devour", "Hammer of the Gods", "Tempest Bell"):
        assert is_viable_main_skill(gd.find_gem(excluded)) is False
    for included in ("Spark", "Twister", "Lightning Arrow", "Detonate Dead", "Arc", "Skeletal Arsonist"):
        assert is_viable_main_skill(gd.find_gem(included)) is True

    # 2. Automatic mechanical trigger enablers (Ball Lightning for Lightning Warp, Unearth for Detonate Dead)
    lw_util = _pick_utility_skill_groups(gd, gd.find_gem("Lightning Warp"))
    assert any("Ball Lightning" in g["label"] for g in lw_util)
    dd_util = _pick_utility_skill_groups(gd, gd.find_gem("Detonate Dead"))
    assert any("Unearth" in g["label"] for g in dd_util)

    # 3. Exact PoE2 cycle-time DPS physics distinguishes 1-button vs 2-button / expiry-gated skills
    assert _skill_boss_uptime_factor(gd.find_gem("Spark"), 2.0) == 1.0
    assert _skill_boss_uptime_factor(gd.find_gem("Lightning Arrow"), 2.5) == 1.0
    assert 0.30 <= _skill_boss_uptime_factor(gd.find_gem("Lightning Warp"), 2.0) <= 0.35   # 0.5 / (1.0 + 0.5) = 0.333x
    assert _skill_boss_uptime_factor(gd.find_gem("Hexblast"), 2.0) <= 0.16                 # 50% curse expiry + activation delay
    assert _skill_boss_uptime_factor(gd.find_gem("Detonate Dead"), 2.0) == 0.0             # PoE2 Unearth creates no corpses
    assert _skill_boss_uptime_factor(gd.find_gem("Hammer of the Gods"), 1.0) <= 0.40       # Glory-gated conditional

    # 4. Ranged Bow skill (Rain of Arrows) never equips Close Combat or Spear-only Caltrops, and sets enemyDistance
    roa = gd.find_gem("Rain of Arrows")
    cfg = infer_earned_config(HONEST_BOSS_CONFIG, roa, [], [])
    assert cfg.get("enemyDistance", 0) >= 20
    ranger = gd.find_class("Ranger")
    de = gd.find_ascendancy(ranger, "Deadeye")
    gear = synthesize_gear_plan(gd, roa, tier_name="endgame", char_level=95, economy=econ)
    with nullcontext(pob_worker) as w:
        sups, _ = optimize_support_gems(
            w, gd, ranger, de, 95, roa, [], gear, [], {}, BUDGET_TIERS["endgame"], max_supports=5, config=cfg
        )
    sup_names = {s.name.lower() for s in sups}
    assert not any("close combat" in n for n in sup_names)
    assert not any("caltrops" in n for n in sup_names)


def test_synergy_graph_ascendancy_skills_affinity_and_one_button(tmp_path: Path, game_data, economy) -> None:
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.mcp_server import poe2_best_builds, poe2_list_combos
    from poe2_engine.optimizer import (
        _compute_main_skill_count,
        _pick_utility_skill_groups,
        enumerate_archetypes,
        infer_earned_config,
    )
    from poe2_engine.synergy import (
        compute_skill_ascendancy_affinity,
        extract_ascendancy_granted_skills,
        get_synergy_graph,
        is_one_button_skill,
        required_ascendancy_node_for_skill,
    )
    from poe2_engine.trainer import archive_path_for_budget, train_on_simulator
    from poe2_engine.tree_optimizer import choose_ascendancy_nodes

    gd = game_data
    econ = economy
    sg = get_synergy_graph(gd)

    # 1. Producer -> Consumer graph discovers real PoE2 combos live from gem metadata
    la_pair = sg.resolve_combo_partner(gd.find_gem("Lightning Arrow"))
    assert la_pair is not None and la_pair.partner_skill == "Lightning Rod"
    assert la_pair.include_partner_in_full_dps is False and la_pair.rotation_dps_mult < 0.90, "one bow fires both"

    is_pair = sg.resolve_combo_partner(gd.find_gem("Ice Strike"))
    assert is_pair is not None and is_pair.partner_skill == "Tempest Bell"
    assert is_pair.include_partner_in_full_dps is True

    arc_pair = sg.resolve_combo_partner(gd.find_gem("Arc"))
    assert arc_pair is not None and arc_pair.partner_skill == "Orb of Storms"
    # Unverified infusion config flags (arcLightningInfused / conditionInfusionConsumedRecently) are NOT emitted by synergy.py!
    assert not arc_pair.earned_config.get("arcLightningInfused")
    assert not arc_pair.earned_config.get("conditionInfusionConsumedRecently")
    assert arc_pair.include_partner_in_full_dps is False

    ent_pair = sg.resolve_combo_partner(gd.find_gem("Entangle"))
    assert ent_pair is not None and ent_pair.partner_skill == "Thunderstorm"
    assert ent_pair.mechanic == "drenched_plant"

    # 2. Ascendancy-granted main skills parsed from tree.json & exclusively bound to granting ascendancy
    granted = extract_ascendancy_granted_skills(gd)
    assert ("Disciple of Varashta", "Kelari, the Tainted Sands") in granted
    assert ("Pathfinder", "Explosive Concoction") in granted
    req_nid = required_ascendancy_node_for_skill(gd, "Disciple of Varashta", "Kelari, the Tainted Sands")
    assert req_nid is not None

    sorc = gd.find_class("Sorceress")
    varashta = gd.find_ascendancy(sorc, "Disciple of Varashta")
    asc_nodes = choose_ascendancy_nodes(gd, varashta, max_points=8, keywords=[], required_node_id=req_nid)
    assert req_nid in asc_nodes

    all_pairs = enumerate_archetypes(gd, all_skills=True)
    kelari_ascs = {asc.name for _, asc, gem in all_pairs if gem.name == "Kelari, the Tainted Sands"}
    assert kelari_ascs == {"Disciple of Varashta"}

    # 3. Data-driven affinity scorer ranks natural-home ascendancies at top without hardcoded lists
    ranger = gd.find_class("Ranger")
    deadeye = gd.find_ascendancy(ranger, "Deadeye")
    witch = gd.find_class("Witch")
    infernalist = gd.find_ascendancy(witch, "Infernalist")
    assert compute_skill_ascendancy_affinity(gd.find_gem("Ice Shot"), deadeye, ranger, gd) > compute_skill_ascendancy_affinity(gd.find_gem("Ice Shot"), infernalist, witch, gd)
    assert compute_skill_ascendancy_affinity(gd.find_gem("Skeletal Arsonist"), infernalist, witch, gd) > compute_skill_ascendancy_affinity(gd.find_gem("Skeletal Arsonist"), deadeye, ranger, gd)
    assert compute_skill_ascendancy_affinity(gd.find_gem("Kelari, the Tainted Sands"), varashta, sorc, gd) == 100.0
    assert compute_skill_ascendancy_affinity(gd.find_gem("Kelari, the Tainted Sands"), deadeye, ranger, gd) == -100.0

    # 4. One-Button / Lazy Build mode strips manual active buttons & uses passive Blasphemy aura
    #    (Command-only Djinn like Kelari have 0 idle attack and require manual Command casts — Wave T).
    for bad_1b in ("Hexblast", "Detonate Dead", "Lightning Warp", "Living Bomb", "Tempest Bell", "Kelari, the Tainted Sands"):
        assert is_one_button_skill(gd.find_gem(bad_1b))[0] is False
    for good_1b in ("Ice Shot", "Bone Cage", "Skeletal Arsonist", "Cast on Critical"):
        assert is_one_button_skill(gd.find_gem(good_1b))[0] is True

    twister = gd.find_gem("Twister")
    assert _compute_main_skill_count(twister, [], tree_version="0_5", one_button=True) == 1
    assert sg.resolve_combo_partner(twister, one_button=True) is None
    u_1b = _pick_utility_skill_groups(gd, gd.find_gem("Bone Cage"), one_button=True, spirit_gems=[], max_spirit=190)
    assert len(u_1b) == 1 and "Blasphemy" in u_1b[0]["label"]
    cfg_1b = infer_earned_config(HONEST_BOSS_CONFIG, twister, [], u_1b, one_button=True)
    assert "whirlwindStages" not in cfg_1b

    # 5. End-to-end 1-button training writes separate *_one_button.json archive & MCP tools succeed
    p_1b = archive_path_for_budget("endgame", tmp_path, one_button=True)
    assert p_1b.name == "map_elites_endgame_one_button.json"
    summary = train_on_simulator(
        game_data=gd,
        economy=econ,
        episodes=1,
        budget_name="endgame",
        top_n=1,
        tree_iterations=3,
        class_filter="Ranger",
        ascendancy_filter="Deadeye",
        skill_filter="Ice Shot",
        one_button=True,
        workers=1,
        cache_dir=tmp_path,
        out_dir=tmp_path / "out",
    )
    assert summary.episodes_run == 1 and p_1b.exists()
    ent = summary.top_elites[0][1]
    assert ent.one_button is True and ent.button_count == 1 and ent.effective_dps > 0

    res_combos = poe2_list_combos(skill_filter="Lightning", limit=10)
    assert res_combos["ok"] is True and res_combos["combo_count"] >= 1
    res_1b_best = poe2_best_builds(budgets="endgame", goals="all_rounder", top_n=5, one_button=True)
    assert res_1b_best["ok"] is True


def test_stagger_delayed_damage_and_patch_special_case_scanner(game_data, economy, pob_worker) -> None:
    from poe2_engine.audit import scan_patch_special_cases
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict
    from poe2_engine.pob_runtime import BuildStats
    from poe2_engine.sim import simulate_boss_encounter

    gd = game_data
    econ = economy

    # 1. Patch special-case scanner automatically detects stagger, dodge/flask restrictions, and watchlist
    scan = scan_patch_special_cases(gd)
    assert "Chronomancer: Phased Form" in scan["auto_modeled_stagger"]
    assert "Blood Mage: Grasping Wounds" in scan["auto_modeled_stagger"]
    assert any(
        k in scan["auto_modeled_restrictions"]
        for k in ("Keystone: Bulwark", "Keystone: Unwavering Stance")
    )
    assert "Keystone: Vaal Pact" in scan["auto_modeled_restrictions"]
    assert "Keystone: Eternal Youth" in scan["patch_watchlist"]

    # 2. Live PoB2 bridge parses Phased Form's 30% / 4s delayed hit directly from allocated node text
    from poe2_engine.tree_optimizer import choose_ascendancy_nodes

    sorc = gd.find_class("Sorceress")
    chrono = gd.find_ascendancy(sorc, "Chronomancer")
    phased_nid = next(
        nid for nid, meta in gd.nodes.items()
        if meta.get("ascendancyName") == "Chronomancer" and meta.get("name") == "Phased Form"
    )
    asc_nodes = choose_ascendancy_nodes(gd, chrono, max_points=8, keywords=[], required_node_id=phased_nid)
    gem = gd.find_gem("Bone Cage")
    gear = synthesize_gear_plan(gd, gem, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Chronomancer")
    with nullcontext(pob_worker) as w:
        ev = w.evaluate_spec(_build_spec_dict(
            sorc, chrono, 95, gem, [], [], gear, asc_nodes, {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd
        ))
    assert ev.ok and ev.used_ascendancy >= 2
    assert ev.stats.stagger_delay_pct == 30.0
    assert ev.stats.stagger_delay_seconds == 4.0
    assert ev.stats.stagger_is_dot is False

    # 3. Simulator enforces delayed echo hit (eliminating free permanent 30% DR) and keystone downsides
    base_kwargs = dict(
        effectiveDPS=120_000.0, combinedDPS=120_000.0, totalDPS=120_000.0,
        life=2500.0, energyShield=1500.0, totalEHP=22_000.0,
        physMaxHit=8500.0, minEleMaxHit=24_000.0, chaosMaxHit=12_000.0,
        moveSpeedMod=1.20, speed=2.0, lifeRegen=80.0, esRechargeRate=400.0, esRechargeDelay=3.0,
    )
    st_fake_free_dr = BuildStats.from_dict(base_kwargs)
    st_honest_stagger = BuildStats.from_dict({**base_kwargs, "staggerDelayPct": 30.0, "staggerDelaySeconds": 4.0})
    st_no_dodge = BuildStats.from_dict({**base_kwargs, "cannotDodgeRoll": True, "noLifeFlaskRecovery": True})

    r_free = simulate_boss_encounter(st_fake_free_dr, "pinnacle_boss", runs=20, seed=123, main_gem=gem)
    r_stagger = simulate_boss_encounter(st_honest_stagger, "pinnacle_boss", runs=20, seed=123, main_gem=gem)
    r_nododge = simulate_boss_encounter(st_no_dodge, "pinnacle_boss", runs=20, seed=123, main_gem=gem)
    assert r_stagger.survival_rate <= r_free.survival_rate
    assert r_stagger.boss_score < r_free.boss_score
    assert r_nododge.survival_rate <= r_free.survival_rate


def test_unique_honest_suffix_rebalancing(game_data, economy) -> None:
    from poe2_engine.pob_runtime import BuildStats
    from poe2_engine.uniques import rebalance_rare_suffixes

    econ = economy
    assert econ.price_of_unique("Headhunter") >= 50.0
    assert econ.price_of_unique("Brand New 1.0 Mystery Unique") == 3.0
    assert econ.price_of_unique("Goldrim") <= 0.25

    items = [
        {"slot": "Belt", "raw": "Rarity: UNIQUE\nIngenuity\nUtility Belt\n+20% to Cold Resistance"},
        {"slot": "Ring 1", "raw": "Rarity: RARE\nEngine Ring 1\nSapphire Ring\n+90 to maximum Life\n+42% to Cold Resistance\n+36 to Strength"},
        {"slot": "Ring 2", "raw": "Rarity: RARE\nEngine Ring 2\nTopaz Ring\n+90 to maximum Life\n+42% to Cold Resistance\n+42% to Lightning Resistance"},
        {"slot": "Boots", "raw": "Rarity: RARE\nEngine Boots\nWrapped Sandals\n+42% to Fire Resistance\n+42% to Cold Resistance"},
    ]
    orig_line_counts = [len(it["raw"].splitlines()) for it in items]

    # Fire Res dropped to 42% after equipping Unique Belt, while Cold Res is 75% across 3 rare slots; Int short by 20 while Str has +60 surplus
    st = BuildStats.from_dict({
        "fireRes": 42.0, "coldRes": 75.0, "lightningRes": 75.0,
        "str": 160.0, "dex": 120.0, "int": 100.0,
        "reqStr": 90.0, "reqDex": 100.0, "reqInt": 120.0,
    })

    rebal, changed = rebalance_rare_suffixes(items, {"Belt"}, st, target_ele_res=75.0)
    assert changed is True
    # Strict 1-for-1 invariant: exact same affix line count on every single item, Unique untouched, no duplicate Fire Res on Boots!
    assert [len(it["raw"].splitlines()) for it in rebal] == orig_line_counts
    assert rebal[0]["raw"] == items[0]["raw"]
    assert rebal[3]["raw"].count("Fire Resistance") == 1
    assert any("+42% to Fire Resistance" in it["raw"] for it in rebal[1:3])
    assert "+36 to Intelligence" in rebal[1]["raw"] and "+36 to Strength" not in rebal[1]["raw"]

    # 2. Pre-tree build-defining unique keyword extraction & SSF guard
    import random
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.gear import GearPlan, synthesize_gear_plan
    from poe2_engine.uniques import extract_unique_tree_keywords, pick_pre_tree_unique_seed

    gd = game_data
    la = gd.find_gem("Lightning Arrow")
    fake_howa_gear = GearPlan(
        items=[{"slot": "Gloves", "raw": "Rarity: UNIQUE\nHand of Wisdom and Action\nFurtive Wraps\nAdds 1 to 10 Lightning Damage to Attacks per 10 Intelligence\n3% increased Attack Speed per 25 Dexterity"}],
        estimated_divines=60.0, weapon_type="Bow", defense_profile="life_evasion",
        equipped_uniques=[{"name": "Hand of Wisdom and Action", "slot": "Gloves", "base": "Furtive Wraps", "divines": 12.0}],
    )
    kws = {k for k, _ in extract_unique_tree_keywords(fake_howa_gear)}
    assert "intelligence" in kws and "dexterity" in kws

    base_g = synthesize_gear_plan(gd, la, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Deadeye")
    seeded_ssf = pick_pre_tree_unique_seed(gd, econ, la, base_g, BUDGET_TIERS["ssf"], random.Random(42))
    assert seeded_ssf.equipped_uniques == []
    seeded_eg = pick_pre_tree_unique_seed(gd, econ, la, base_g, BUDGET_TIERS["endgame"], random.Random(42))
    assert len(seeded_eg.equipped_uniques) == 1

    # 3. Character level override allows Lv 95 endgame progression on a 2-Div / SSF gear budget
    from poe2_engine.trainer import _resolve_tier_with_level

    ls95 = _resolve_tier_with_level(BUDGET_TIERS["league_start"], 95)
    assert ls95.character_level == 95 and ls95.ascendancy_points == 8 and ls95.gem_level == 20
    assert ls95.max_divines == 2.0 and ls95.rare_tier == "starter"


def test_v050_live_spirit_meta_containers_empowers_and_partner_supports(tmp_path: Path, game_data, economy) -> None:
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict, _pick_utility_skill_groups, infer_earned_config
    from poe2_engine.trainer import train_on_simulator
    from poe2_engine.tree_optimizer import choose_ascendancy_nodes

    gd = game_data
    econ = economy

    # 1. Class Empower / Repeat / Warcry force-multipliers automatically attach with real supports (and stay off in 1-button!)
    u_bow = _pick_utility_skill_groups(gd, gd.find_gem("Lightning Arrow"), 20, 20, weapon_type="Bow")
    u_bow_labels = " | ".join(g["label"] for g in u_bow)
    assert "Barrage" in u_bow_labels and "Tornado Shot" in u_bow_labels
    u_bow_1b = _pick_utility_skill_groups(gd, gd.find_gem("Lightning Arrow"), 20, 20, one_button=True, weapon_type="Bow")
    assert all("Barrage" not in g["label"] and "Tornado Shot" not in g["label"] for g in u_bow_1b)

    u_xbow = _pick_utility_skill_groups(gd, gd.find_gem("Galvanic Shards"), 20, 20, weapon_type="Crossbow")
    assert any("Emergency Reload" in g["label"] for g in u_xbow)

    u_slam = _pick_utility_skill_groups(gd, gd.find_gem("Sunder"), 20, 20, weapon_type="Two Hand Mace")
    assert any("Cry" in g["label"] for g in u_slam)

    u_qs = _pick_utility_skill_groups(gd, gd.find_gem("Ice Strike"), 20, 20, weapon_type="Quarterstaff")
    assert any("Tempest Bell" in g["label"] or "Charged Staff" in g["label"] for g in u_qs)

    u_spk = _pick_utility_skill_groups(gd, gd.find_gem("Spark"), 20, 20, weapon_type="Wand")
    assert not any("Mana Tempest" in g["label"] for g in u_spk), "Mana Tempest is unverified and must not auto-socket officially"

    # 2. Ascendancy Meta-Container auto-linker sockets Lightning Arrow inside Mirage Deadeye ONLY when node is allocated
    ranger = gd.find_class("Ranger")
    deadeye = gd.find_ascendancy(ranger, "Deadeye")
    la = gd.find_gem("Lightning Arrow")
    mirage_nid = next(nid for nid, m in gd.nodes.items() if m.get("ascendancyName") == "Deadeye" and m.get("name") == "Mirage Deadeye")
    asc_nodes = choose_ascendancy_nodes(gd, deadeye, max_points=8, keywords=[], required_node_id=mirage_nid)
    gear = synthesize_gear_plan(gd, la, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Deadeye")
    sups = [gd.gems_by_name[n] for n in ("Elemental Armament II", "Rapid Attacks II") if n in gd.gems_by_name]
    sp_ma = []
    for n in ("Ghost Dance", "Wind Dancer", "Mirage Archer"):
        try:
            sp_ma.append(gd.find_gem(n))
        except KeyError:
            pass

    spec_with_mir = _build_spec_dict(ranger, deadeye, 95, la, sups, sp_ma, gear, asc_nodes, {}, 20, 20, HONEST_BOSS_CONFIG, utility_groups=u_bow, game_data=gd)
    labels = [g["label"] for g in spec_with_mir["skills"]]
    # PoE2 0.5 active gem uniqueness: Mirage Archer & Mirage Deadeye socket distinct compatible secondary ranged skills (never duplicating Lightning Arrow!)
    ma_labels = [lb for lb in labels if lb.startswith("Mirage Archer (")]
    md_labels = [lb for lb in labels if lb.startswith("Mirage Deadeye (")]
    assert len(ma_labels) == 1 and "Lightning Arrow" not in ma_labels[0]
    assert len(md_labels) == 1 and "Lightning Arrow" not in md_labels[0]
    assert ma_labels[0].split("(", 1)[1] != md_labels[0].split("(", 1)[1]
    # PoE2 9-skill-slot cap enforced on non-ascendancy socketed skills (Mirage Deadeye is ascendancy-granted = free)
    non_asc_skills = [g for g in spec_with_mir["skills"] if not g["label"].startswith(("Mirage Deadeye", "Called Shots", "Ascendancy ("))]
    assert len(non_asc_skills) == 9
    assert not any(lb.startswith("Boss Payoff") for lb in labels)
    # Unset Ring grants +1 skill slot (10 non-ascendancy socketed skills)
    gear.items.append({"slot": "Ring 1", "raw": "Rarity: RARE\nTest Band\nUnset Ring\n"})
    spec_unset = _build_spec_dict(ranger, deadeye, 95, la, sups, sp_ma, gear, asc_nodes, {}, 20, 20, HONEST_BOSS_CONFIG, utility_groups=u_bow, game_data=gd)
    non_asc_unset = [g for g in spec_unset["skills"] if not g["label"].startswith(("Mirage Deadeye", "Called Shots", "Ascendancy ("))]
    assert len(non_asc_unset) == 10
    gear.items.pop()

    spec_no_mir = _build_spec_dict(ranger, deadeye, 95, la, sups, [], gear, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)
    assert all("Mirage Deadeye" not in g["label"] for g in spec_no_mir["skills"])

    # 3. End-to-end training episode optimizes Spirit gems AND Co-DPS Lightning Rod supports (4-5 links)
    summary = train_on_simulator(
        game_data=gd, economy=econ, episodes=1, budget_name="endgame", top_n=1,
        tree_iterations=4, class_filter="Ranger", ascendancy_filter="Deadeye",
        skill_filter="Lightning Arrow", playstyle="softcore", workers=1, rng_seed=1,
        cache_dir=tmp_path, out_dir=tmp_path / "out",
    )
    ent = summary.top_elites[0][1]
    assert ent.combo_partner != "Lightning Rod", "how many rods an arrow sets off is not proven, so they earn nothing"
    assert not ent.combo_partner or len(ent.partner_supports) >= 3
    assert ent.effective_dps > 50_000.0


def test_wave1_integrity_ci_mom_bases_qstaff_supports_meta(game_data, economy, pob_worker) -> None:
    import networkx as nx
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.gear import _pick_best_base, _pick_weapon_base, _weapon_type_for_skill, synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict, _probabilistic_uptime, infer_earned_config, is_viable_main_skill
    from poe2_engine.pob_runtime import BuildStats, EvaluationResult
    from poe2_engine.scoring import honest_meta_dps_multiplier, score_evaluation
    from poe2_engine.sim import BossProfile, simulate_boss_encounter

    gd = game_data
    econ = economy

    # 1. _pick_best_base uses PoE2 0_5 keys (Armour/Evasion/EnergyShield) & avoids Ward-diluted Focuses
    arm_chest = _pick_best_base(gd, "Body Armour", 90, prefer_defense="armour")
    es_focus = _pick_best_base(gd, "Focus", 90, prefer_defense="es")
    assert "runeforged" not in es_focus.lower()
    arm_obj = next(b for b in gd.bases_by_type["Body Armour"] if b["name"] == arm_chest)
    assert int((arm_obj.get("armour") or {}).get("Armour", 0)) > 0

    # 2. Quarterstaff attacks map to Quarterstaff and pick a Warstaff base even at Lv75
    ice_strike = gd.find_gem("Ice Strike")
    assert _weapon_type_for_skill(ice_strike, gd) == "Quarterstaff"
    assert "quarterstaff" in _pick_weapon_base(gd, "Quarterstaff", 75).lower()

    # 3. Support pool excludes grants_active_skill trigger pollution & deduplicates tier families
    eq = gd.find_gem("Earthquake")
    eq_sups = [s.name for s in gd.get_compatible_supports(eq, max_level=90, limit=12)]
    assert "Fist Of Kalguur" not in eq_sups and "Brambleslam" not in eq_sups
    assert any("Heavy Swing" in s or "Aftershock" in s or "Brutality" in s for s in eq_sups)

    # 4. tier==0 Cast on Block excluded; Charge Regulation does NOT grant fake Power Charges; probabilistic uptime works
    if "Cast on Block" in gd.gems_by_name:
        assert not is_viable_main_skill(gd.gems_by_name["Cast on Block"])
    la = gd.find_gem("Lightning Arrow")
    cfg_cr = infer_earned_config(HONEST_BOSS_CONFIG, la, [gd.gems_by_name["Charge Regulation"]])
    assert not cfg_cr.get("usePowerCharges") and cfg_cr.get("enemyDistance") == 35
    assert _probabilistic_uptime(40.0, 3.0, 2.0) > 0.95  # 1 - 0.6^6 = 95.3%
    assert _probabilistic_uptime(15.0, 0.5, 4.0) < 0.35

    # 5. Live PoB2 CI immunity + pure-Chaos survival + CI+EB+MoM effective pool scoring
    sorc = gd.find_class("Sorceress")
    sw = gd.find_ascendancy(sorc, "Stormweaver")
    spark = gd.find_gem("Spark")
    ci_nid = next(nid for nid, m in gd.nodes.items() if m.get("name") == "Chaos Inoculation")
    gear = synthesize_gear_plan(gd, spark, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Stormweaver")
    sups = gd.get_compatible_supports(spark, max_level=95, limit=5)
    path_to_ci = nx.shortest_path(gd.main_graph, sorc.start_node_id, ci_nid)[1:]
    spec_ci = _build_spec_dict(sorc, sw, 95, spark, sups, [], gear, path_to_ci, {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)
    with nullcontext(pob_worker) as w:
        ev_ci = w.evaluate_spec(spec_ci)
    assert ev_ci.ok and ev_ci.stats.chaos_immune and ev_ci.stats.chaos_max_hit >= 1e8
    chaos_only_boss = BossProfile(
        name="Chaos Test", hp=500_000, hit_interval=1.0,
        base_phys_hit=0, base_ele_hit=0, base_chaos_hit=5000,
        slam_interval=3.0, slam_phys=0, slam_ele=0, slam_chaos=15000,
        timeout_seconds=30.0, phases=1,
    )
    csim = simulate_boss_encounter(ev_ci.stats, profile=chaos_only_boss, runs=6, main_gem=spark)
    assert csim.survival_rate == 1.0 and csim.one_shot_deaths == 0

    # CI+EB+MoM with 1 Life, 0 ES, 2600 unreserved Mana passes pool gate
    mom_stats = BuildStats(
        effective_dps=150_000, total_dps=150_000, combined_dps=150_000, full_dps=150_000,
        total_dot_dps=0, average_damage=50_000, speed=3.0, crit_chance=30, crit_multiplier=300,
        hit_chance=100, mana_cost=20, life=1, energy_shield=0, mana=2800, spirit=100,
        spirit_unreserved=40, total_ehp=18000, phys_max_hit=4500, fire_max_hit=8000,
        cold_max_hit=8000, lightning_max_hit=8000, chaos_max_hit=1e9, min_ele_max_hit=8000,
        fire_res=75, cold_res=75, lightning_res=75, chaos_res=100, armour=0, evasion=0,
        block_chance=0, life_regen=0, mana_regen=350, move_speed_mod=1.2,
        str_val=50, dex_val=50, int_val=250, req_str=0, req_dex=0, req_int=150,
        chaos_immune=True, mind_over_matter_pct=100.0, mana_unreserved=2600.0,
    )
    ev_mom = EvaluationResult(True, 95, "Sorceress", "Stormweaver", "Spark", 90, 8, mom_stats)
    sc_mom = score_evaluation(ev_mom, BUDGET_TIERS["endgame"], spark, 10.0)
    assert all("Low Effective Pool" not in v for v in sc_mom.violations)

    # Honest Meta/Mirage throttling
    coc = gd.find_gem("Cast on Critical")
    low_crit = BuildStats(**{**mom_stats.__dict__, "crit_chance": 5.0})
    assert honest_meta_dps_multiplier(coc, low_crit) <= 0.25
    # Mirage Archer uptime is `mirage_archer_uptime_credit`, an unverified hypothesis: 1.0 officially,
    # and requires a non-empty secondary-skill witness in experiment mode (0 on empty group).
    from poe2_engine.pob_runtime import GroupWitness
    mirage = BuildStats(**{**mom_stats.__dict__, "active_buffs": ["Projected Mirage"]})
    mirage_w = [GroupWitness(index=2, label="Projected Mirage", gem_name="Projected Mirage",
                             granted_effect_id="MetaMirageArcherPlayer", gems=["Projected Mirage", "Ice Shot"],
                             own_dps=50_000.0, duration=6.0, cooldown=10.0)]
    assert honest_meta_dps_multiplier(la, mirage, group_witnesses=mirage_w) == 1.0
    from poe2_engine.research_search import experiment as _experiment
    with _experiment({"mirage_archer_uptime_credit"}):
        assert honest_meta_dps_multiplier(la, mirage) == 1.0, "empty mirage group pays nothing"
        assert abs(honest_meta_dps_multiplier(la, mirage, group_witnesses=mirage_w) - (1.0 + 30_000.0 / 150_000.0)) < 1e-6


def test_wave2_ascendancies_weapons_totems_and_dot(game_data, economy, pob_worker) -> None:
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict, is_viable_main_skill
    from poe2_engine.tree_optimizer import choose_ascendancy_nodes

    gd = game_data
    econ = economy

    # 1. Abyssal Lich allocates 8/8 ascendancy points + Essence Drain uses statSet[2] Chaos DoT
    witch = gd.find_class("Witch")
    alich = gd.find_ascendancy(witch, "Abyssal Lich")
    al_nodes = choose_ascendancy_nodes(gd, alich, 8, [("chaos damage", 5.0), ("spell damage", 5.0)])
    ed = gd.find_gem("Essence Drain")
    g_ed = synthesize_gear_plan(gd, ed, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Abyssal Lich")
    assert g_ed.offense_profile == "chaos_dot"
    s_ed = gd.get_compatible_supports(ed, max_level=95, limit=5, offense_profile="chaos_dot")
    spec_ed = _build_spec_dict(witch, alich, 95, ed, s_ed, [], g_ed, al_nodes, {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)

    # 2. Shockwave Totem (2H Mace + mainActiveSkill=2 + statSet=2 + ActiveTotemLimit)
    war = gd.find_class("Warrior")
    titan = gd.find_ascendancy(war, "Titan")
    swt = gd.find_gem("Shockwave Totem")
    g_swt = synthesize_gear_plan(gd, swt, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Titan")
    assert g_swt.weapon_type == "Two Hand Mace"
    s_swt = gd.get_compatible_supports(swt, max_level=95, limit=4)
    spec_swt = _build_spec_dict(war, titan, 95, swt, s_swt, [], g_swt, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd, main_count=2)

    # 3. Ancestral Warrior Totem (viable + auto-sockets Sunder payload!)
    awt = gd.find_gem("Ancestral Warrior Totem")
    assert is_viable_main_skill(awt)
    g_awt = synthesize_gear_plan(gd, awt, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Titan")
    s_awt = gd.get_compatible_supports(gd.find_gem("Sunder"), max_level=95, limit=4)
    spec_awt = _build_spec_dict(war, titan, 95, awt, s_awt, [], g_awt, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd, main_count=2)

    # 4. Shield Charge (1H Mace + high-Armour Tower Shield -> real DPS!)
    sc = gd.find_gem("Shield Charge")
    g_sc = synthesize_gear_plan(gd, sc, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Titan")
    s_sc = gd.get_compatible_supports(sc, max_level=95, limit=4)
    spec_sc = _build_spec_dict(war, titan, 95, sc, s_sc, [], g_sc, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)

    # 5. Smith of Kitava Normal Body Armour (unlocks Smith's Masterwork forged notables)
    g_sk = synthesize_gear_plan(gd, gd.find_gem("Sunder"), tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Smith of Kitava")
    chest_raw = next(it["raw"] for it in g_sk.items if it["slot"] == "Body Armour")
    assert "Rarity: NORMAL" in chest_raw

    with nullcontext(pob_worker) as w:
        ev_ed = w.evaluate_spec(spec_ed)
        ev_swt = w.evaluate_spec(spec_swt)
        ev_awt = w.evaluate_spec(spec_awt)
        ev_sc = w.evaluate_spec(spec_sc)

    assert ev_ed.used_ascendancy == 8 and ev_ed.stats.total_dot_dps > 5000
    # The slam alone. Nobody creates the Jagged Ground here that would erupt under it.
    assert ev_swt.stats.effective_dps > 1400 and ev_swt.stats.active_totem_limit >= 1.0
    assert ev_awt.stats.effective_dps > 10_000
    assert ev_sc.stats.effective_dps > 400


def test_wave3_uniques_jewels_inheritance_and_flasks(game_data, economy, pob_worker) -> None:
    import networkx as nx
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict
    from poe2_engine.uniques import format_unique_for_pob, rank_candidate_uniques

    gd = game_data
    econ = economy

    # 1. Prism of Belief ('generated' Unique Jewel) + Astramentis + Pillar of the Caged God are now reachable!
    la = gd.find_gem("Lightning Arrow")
    cands_la = rank_candidate_uniques(gd, econ, la, "Bow", "life_evasion", BUDGET_TIERS["endgame"], 150.0, limit=40)
    cand_names = {c.name for c in cands_la}
    assert "Prism of Belief" in cand_names
    assert any(c.slot == "Unique Jewel" for c in cands_la)

    # 2. Unique Flask/Charm routing: Mana Flask -> Flask 2, Charm -> Charm 1
    from poe2_engine.uniques import _slot_compatible
    assert _slot_compatible("flask", "Bow", base="Ultimate Mana Flask") == "Flask 2"
    assert _slot_compatible("flask", "Bow", base="Golden Charm") == "Charm 1"
    assert _slot_compatible("generated", "Bow", base="Diamond") == "Unique Jewel"

    # 3. Amulet unique inherits Anoint + Catalyst from replaced crafted rare Amulet
    amu_rare = "Rarity: RARE\nEngine Amulet\nSolar Amulet\nCatalyst: Adaptive\nCatalystQuality: 20\n{enchant}Allocates Overwhelming Strike\n+50 to Life"
    astr_raw = gd.uniques_by_name["Astramentis"]["raw"]
    fmt_astr = format_unique_for_pob(astr_raw, replaced_rare_raw=amu_rare, main_gem_name="Lightning Arrow", slot="Amulet")
    assert "{enchant}Allocates Overwhelming Strike" in fmt_astr and "Catalyst: Adaptive" in fmt_astr

    # 4. Live PoB2 verification: Prism of Belief (+3 Spark) boosts Spark DPS significantly in an allocated jewel socket!
    sorc = gd.find_class("Sorceress")
    sw = gd.find_ascendancy(sorc, "Stormweaver")
    spark = gd.find_gem("Spark")
    gear = synthesize_gear_plan(gd, spark, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Stormweaver")
    sups = gd.get_compatible_supports(spark, max_level=95, limit=5)
    # Find nearest jewel socket to Sorceress start
    sock_nid = min(
        (nid for nid, m in gd.nodes.items() if m.get("isJewelSocket") and not m.get("ascendancyName") and nx.has_path(gd.main_graph, sorc.start_node_id, nid)),
        key=lambda nid: nx.shortest_path_length(gd.main_graph, sorc.start_node_id, nid),
    )
    path_sock = nx.shortest_path(gd.main_graph, sorc.start_node_id, sock_nid)[1:]
    spec_rare_j = _build_spec_dict(sorc, sw, 95, spark, sups, [], gear, path_sock, {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)
    gear.unique_jewel_raw = format_unique_for_pob(gd.uniques_by_name["Prism of Belief"]["raw"],
                                                 main_gem_name="Spark", slot="Unique Jewel", skill_level_roll=3)
    assert "+3 to Level of all Spark Skills" in gear.unique_jewel_raw
    spec_prism = _build_spec_dict(sorc, sw, 95, spark, sups, [], gear, path_sock, {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)
    with nullcontext(pob_worker) as w:
        ev_r = w.evaluate_spec(spec_rare_j)
        ev_p = w.evaluate_spec(spec_prism)
    assert ev_r.ok and ev_p.ok
    assert ev_p.stats.effective_dps > ev_r.stats.effective_dps * 1.15


def test_wave4_synergies_non_linear_armour_and_cc_window(game_data) -> None:
    from poe2_engine.sim import _mitigated_damage
    from poe2_engine.synergy import ProducerConsumerGraph

    gd = game_data
    graph = ProducerConsumerGraph(gd)

    # 1. Fixed synergies: Sunder -> Armour Break; Essence Drain <-> Dark Effigy; Gas Arrow -> Flame Wall; Earthshatter -> Warcry (NOT Frost Bomb!)
    p_sunder = graph.resolve_combo_partner(gd.find_gem("Sunder"), one_button=False)
    assert p_sunder is not None and p_sunder.mechanic == "armour_break"

    p_ed = graph.resolve_combo_partner(gd.find_gem("Essence Drain"), one_button=False)
    assert p_ed is not None and p_ed.partner_skill == "Dark Effigy" and p_ed.include_partner_in_full_dps

    p_de = graph.resolve_combo_partner(gd.find_gem("Dark Effigy"), one_button=False)
    assert p_de is not None and p_de.mechanic == "chaos_dot"

    p_es = graph.resolve_combo_partner(gd.find_gem("Earthshatter"), one_button=False)
    assert p_es is not None and p_es.mechanic == "warcry_shatter" and "Frost Bomb" not in p_es.partner_skill

    p_gas = graph.resolve_combo_partner(gd.find_gem("Gas Arrow"), one_button=False)
    assert p_gas is not None and p_gas.mechanic == "poison_gas"

    p_ft = graph.resolve_combo_partner(gd.find_gem("Falling Thunder"), one_button=False)
    assert p_ft is not None and p_ft.partner_skill == "Lingering Illusion"

    # 2. Non-linear PoE2 Armour reduces sub-lethal 2000 phys hit accurately vs linearized max-hit scaling
    lin = _mitigated_damage(2000.0, max_hit_taken=6000.0, pool=4000.0, armour=0.0, is_phys=True)
    arm = _mitigated_damage(2000.0, max_hit_taken=6000.0, pool=4000.0, armour=30000.0, is_phys=True)
    assert arm < lin * 0.75


def test_mechanical_audit_trigger_weapon_and_brutality_guards(game_data) -> None:
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import (
        HONEST_BOSS_CONFIG,
        _build_spec_dict,
        _pick_utility_skill_groups,
        _spirit_buff_compatible,
        is_viable_main_skill,
    )
    from poe2_engine.synergy import is_one_button_skill

    gd = game_data

    # 1. Trigger-only ascendancy-granted skills must be rejected as standalone main skills
    for blocked in ("Ancestral Spirits", "Elemental Surge", "Vivid Stampede", "Elemental Storm"):
        g = gd.gems_by_name.get(blocked)
        if g is not None:
            assert is_viable_main_skill(g, granted=True) is False, f"{blocked} should not be a standalone main skill"
    for allowed in ("Acidic Concoction", "Summon Infernal Hound", "Manifest Weapon"):
        g = gd.gems_by_name.get(allowed)
        if g is not None:
            assert is_viable_main_skill(g, granted=True) is True, f"{allowed} should remain a viable granted main skill"

    # 2. Fortifying Cry requires a Shield Attack trigger -> never 1-button
    fc = gd.find_gem("Fortifying Cry")
    ok_1b, _ = is_one_button_skill(fc)
    assert ok_1b is False

    # 3. Equipped weapon_type strictly gates weapon-specific utilities (no Crossbow/Quarterstaff skills on a Bow!)
    vs = gd.gems_by_name.get("Vivid Stampede")
    if vs is not None:
        util_bow = _pick_utility_skill_groups(gd, vs, weapon_type="Bow", offense_profile="hit_crit")
        util_names = {g["name"].lower() for grp in util_bow for g in grp.get("gems", [])}
        assert "emergency reload" not in util_names
        assert "charged staff" not in util_names
        assert _spirit_buff_compatible("Shard Scavenger", vs, weapon_type="Bow") is False
        assert _spirit_buff_compatible("Shard Scavenger", vs, weapon_type="Crossbow") is True

    # 4. Brutality III on main skill strips Elemental Weakness & Elemental Heralds cleanly
    war = gd.find_class("Warrior")
    wb = gd.find_ascendancy(war, "Warbringer")
    brut = gd.find_gem("Brutality III")
    assert brut is not None
    gear = synthesize_gear_plan(gd, fc, tier_name="mid_game", char_level=85, ascendancy_name="Warbringer")
    util_ele = _pick_utility_skill_groups(gd, fc, weapon_type="One Hand Mace", offense_profile="elemental_hit")
    sp_ele = [gd.gems_by_name[n] for n in ("Herald of Ice", "Herald of Thunder", "Time of Need") if n in gd.gems_by_name]
    spec = _build_spec_dict(
        war, wb, 85, fc, [brut], sp_ele, gear, [], {}, 20, 20, HONEST_BOSS_CONFIG,
        utility_groups=util_ele, game_data=gd,
    )
    all_spec_gems = {g["name"].lower() for sk in spec["skills"] for g in sk.get("gems", [])}
    assert "elemental weakness" not in all_spec_gems
    assert "herald of ice" not in all_spec_gems
    assert "herald of thunder" not in all_spec_gems
    assert "time of need" in all_spec_gems


def test_snipers_mark_only_for_crit_dex_attacks(game_data) -> None:
    from poe2_engine.optimizer import _pick_mark_name, snipers_mark_procs

    gd = game_data
    rain = gd.gems_by_name["Rain of Arrows"]
    for op in ("", "hit_crit", "elemental_hit"):
        assert _pick_mark_name(rain, op) == "Sniper's Mark"
    assert _pick_mark_name(rain, "ignite") == ""
    assert _pick_mark_name(rain, "bleed") == "Bloodhound's Mark"
    for op in ("", "hit_crit", "elemental_hit"):
        assert _pick_mark_name(gd.gems_by_name["Rampage"], op) == ""
    assert _pick_mark_name(gd.gems_by_name["Lightning Arrow"], "hit_crit") == "Voltaic Mark"

    assert snipers_mark_procs(30.0, 2.0)
    assert not snipers_mark_procs(5.0, 1.3)
    assert not snipers_mark_procs(0.0, 5.0)


def test_tamed_companion_and_summon_spectre_live_pob2_parity(game_data, pob_worker) -> None:
    import networkx as nx

    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import (
        HONEST_BOSS_CONFIG,
        _build_spec_dict,
        _solve_exact_minion_count,
        candidate_captured_minions,
        is_viable_main_skill,
        select_best_captured_minion,
    )

    gd = game_data
    assert len(gd.beasts) >= 20
    assert len(gd.spectres) >= 20

    tc = gd.gems_by_name["Tamed Companion"]
    ss = gd.gems_by_name["Summon Spectre"]
    tb = gd.gems_by_name["Tame Beast"]
    assert is_viable_main_skill(tc) is True
    assert is_viable_main_skill(ss) is True
    assert is_viable_main_skill(tb) is False

    # Unique Boss Beasts (e.g. Zekoa, the Headcrusher) strictly gated to Spirit Walker!
    sw_cands = candidate_captured_minions(gd, tc, ascendancy_name="Spirit Walker", max_candidates=10)
    assert any(b.name == "Zekoa, the Headcrusher" and b.is_unique_boss for b in sw_cands)
    non_sw_cands = candidate_captured_minions(gd, tc, ascendancy_name="Lich", max_candidates=15)
    assert len(non_sw_cands) >= 5
    assert all(not b.is_unique_boss for b in non_sw_cands)

    with nullcontext(pob_worker) as w:
        # 1. Spirit Walker + Tamed Companion (live beast screening + Zekoa 0.00% XML parity)
        huntress = gd.find_class("Huntress")
        sw = gd.find_ascendancy(huntress, "Spirit Walker")
        gear_sw = synthesize_gear_plan(gd, tc, tier_name="endgame", char_level=95, ascendancy_name="Spirit Walker")
        sups_sw = [gd.support_gems_by_name[n] for n in ("Feeding Frenzy II", "Brutality III", "Minion Mastery", "Concentrated Area") if n in gd.support_gems_by_name]
        zekoa_id = "Metadata/Monsters/Quadrilla/QuadrillaBossMinion2"
        gear_sw.skill_minion_id = zekoa_id
        # Spirit Walker alone cannot summon a unique beast. PoB requires the connected notable.
        locked = _build_spec_dict(huntress, sw, 95, tc, sups_sw, [], gear_sw, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)
        blocked = w.evaluate_spec(locked)
        assert blocked.ok and blocked.stats.effective_dps == 0
        graph = gd.ascendancy_graphs[sw.name]
        notable = next(n for n in graph if gd.nodes[n].get("name") == "The Natural Order")
        path = nx.shortest_path(graph, sw.start_node_id, notable)
        spec_sw = _build_spec_dict(huntress, sw, 95, tc, sups_sw, [], gear_sw, path, {}, 20, 20, HONEST_BOSS_CONFIG, include_exports=True, game_data=gd)
        ev_sw = w.evaluate_spec(spec_sw)
        # The client names no animation for Zekoa's Pillar Slam. Its longest action (5.9 s) stands in, and even the
        # shortest (2.3 s) would stay below the 50,000 of the one second that an empty cast time used to leave.
        assert ev_sw.ok and ev_sw.stats.effective_dps > 20_000
        assert ev_sw.stats.spirit_unreserved >= 0
        assert "<BeastCompanion " in ev_sw.pob_xml and zekoa_id in ev_sw.pob_xml
        ev_sw_xml = w.evaluate_xml(ev_sw.pob_xml)
        assert ev_sw_xml.ok
        assert abs(ev_sw_xml.stats.effective_dps - ev_sw.stats.effective_dps) / ev_sw.stats.effective_dps < 0.001

        best_b = select_best_captured_minion(w, spec_sw, gd, tc, ascendancy_name="Spirit Walker", max_candidates=6)
        assert best_b is not None and best_b.is_unique_boss

        # 2. Lich + Summon Spectre (live spectre screening + exact multi-spectre Spirit count + 0.00% XML parity)
        witch = gd.find_class("Witch")
        lich = gd.find_ascendancy(witch, "Lich")
        gear_ss = synthesize_gear_plan(gd, ss, tier_name="endgame", char_level=95, ascendancy_name="Lich")
        sups_ss = [gd.support_gems_by_name[n] for n in ("Feeding Frenzy II", "Minion Mastery", "Concentrated Area") if n in gd.support_gems_by_name]
        spec_ss0 = _build_spec_dict(witch, lich, 95, ss, sups_ss, [], gear_ss, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd, main_count=1)
        ev_ss0 = w.evaluate_spec(spec_ss0)
        assert ev_ss0.ok
        best_s = select_best_captured_minion(w, spec_ss0, gd, ss, ascendancy_name="Lich", max_candidates=6)
        assert best_s is not None
        gear_ss.skill_minion_id = best_s.id
        spec_ss1 = _build_spec_dict(witch, lich, 95, ss, sups_ss, [], gear_ss, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd, main_count=1)
        cnt = _solve_exact_minion_count(w, spec_ss1, max_cap=12)
        assert cnt >= 2
        spec_ss_f = _build_spec_dict(witch, lich, 95, ss, sups_ss, [], gear_ss, [], {}, 20, 20, HONEST_BOSS_CONFIG, include_exports=True, game_data=gd, main_count=cnt)
        ev_ss_f = w.evaluate_spec(spec_ss_f)
        assert ev_ss_f.ok and ev_ss_f.stats.effective_dps > 5_000
        assert ev_ss_f.stats.spirit_unreserved >= 0
        assert "<Spectre " in ev_ss_f.pob_xml and best_s.id in ev_ss_f.pob_xml
        ev_ss_xml = w.evaluate_xml(ev_ss_f.pob_xml)
        assert ev_ss_xml.ok
        assert abs(ev_ss_xml.stats.effective_dps - ev_ss_f.stats.effective_dps) / ev_ss_f.stats.effective_dps < 0.001


def test_secondary_group_support_compatibility_stripped_in_pob2(game_data, pob_worker) -> None:
    import xml.etree.ElementTree as ET
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import (
        HONEST_BOSS_CONFIG,
        SPIRIT_SUPPORT_MAP,
        _build_spec_dict,
        _pick_utility_skill_groups,
    )

    gd = game_data

    # 1. Contagion utility attaches the real Unleash SUPPORT gem (never the active Unleash skill!)
    ed = gd.find_gem("Essence Drain")
    u_ed = _pick_utility_skill_groups(gd, ed)
    ct_grp = next((g for g in u_ed if "contagion" in g.get("label", "").lower()), None)
    assert ct_grp is not None
    unleash_entries = [g for g in ct_grp["gems"] if g["name"] == "Unleash"]
    assert len(unleash_entries) == 1
    assert unleash_entries[0]["id"] == gd.support_gems_by_name["Unleash"].id

    # 2. Dead entries cleaned from SPIRIT_SUPPORT_MAP
    assert all(n != "Innervate" for n, _ in SPIRIT_SUPPORT_MAP["herald of thunder"])
    assert SPIRIT_SUPPORT_MAP["herald of plague"] == []
    assert SPIRIT_SUPPORT_MAP["overwhelming presence"] == []

    # 3. Live PoB2 engine_bridge.lua strips incompatible supports automatically on export!
    ranger = gd.find_class("Ranger")
    de = gd.find_ascendancy(ranger, "Deadeye")
    la = gd.find_gem("Lightning Arrow")
    gear = synthesize_gear_plan(gd, la, tier_name="endgame", char_level=95, ascendancy_name="Deadeye")
    hot = gd.gems_by_name["Herald of Thunder"]
    inn = gd.support_gems_by_name["Innervate"]
    mag = gd.support_gems_by_name["Magnified Area II"]
    unearth = gd.gems_by_name["Unearth"]
    multi = gd.support_gems_by_name["Multishot II"]
    pdur = gd.support_gems_by_name["Prolonged Duration II"]
    fake_utils = [
        {
            "label": "Probe HoT",
            "enabled": True,
            "includeInFullDPS": False,
            "gems": [
                {"id": hot.id, "name": hot.name, "level": 20, "quality": 0},
                {"id": inn.id, "name": inn.name, "level": 1, "quality": 0},   # Incompatible!
                {"id": mag.id, "name": mag.name, "level": 1, "quality": 0},   # Compatible!
            ],
        },
        {
            "label": "Probe Unearth",
            "enabled": True,
            "includeInFullDPS": False,
            "gems": [
                {"id": unearth.id, "name": unearth.name, "level": 20, "quality": 0},
                {"id": multi.id, "name": multi.name, "level": 1, "quality": 0},  # Incompatible!
                {"id": pdur.id, "name": pdur.name, "level": 1, "quality": 0},    # Compatible!
            ],
        },
    ]
    spec = _build_spec_dict(
        ranger, de, 95, la, [], [], gear, [], {}, 20, 20, HONEST_BOSS_CONFIG,
        include_exports=True, utility_groups=fake_utils, game_data=gd,
    )
    with nullcontext(pob_worker) as w:
        ev = w.evaluate_spec(spec)
        assert ev.ok and ev.pob_xml
        root = ET.fromstring(ev.pob_xml)
        by_lbl = {
            sk.attrib.get("label", ""): [g.attrib.get("nameSpec", "") for g in sk.findall("Gem")]
            for sk in root.findall(".//Skills//Skill")
        }
        assert "Innervate" not in by_lbl["Probe HoT"] and "Magnified Area II" in by_lbl["Probe HoT"]
        assert "Multishot II" not in by_lbl["Probe Unearth"] and "Prolonged Duration II" in by_lbl["Probe Unearth"]


def test_duplicate_gem_names_resolve_to_canonical_player_gem(game_data) -> None:
    """Duplicate gem display names (e.g. Spark vs UniqueEarthboundTriggeredSpark) must always resolve to the real player gem."""
    gd = game_data
    for name, expected_id_substr in (
        ("Spark", "SkillGemSpark"),
        ("Ember Fusillade", "SkillGemEmberFusillade"),
        ("Lightning Bolt", "SkillGemLightningBolt"),
    ):
        g = gd.gems_by_name.get(name)
        if g is not None:
            assert g.id.endswith(expected_id_substr), f"{name} resolved to wrong variant: {g.id}"
            assert "trigger" not in {t.lower() for t in g.tags}, f"{name} resolved to triggered variant: {g.id}"


def test_honest_meta_dps_multiplier_skips_double_throttle_when_pob2_computes_trigger_rate(game_data) -> None:
    """PoB2 #2589+ natively computes Meta Energy trigger rates; scoring must not double-throttle when skill_trigger_rate > 0."""
    from poe2_engine.pob_runtime import BuildStats
    from poe2_engine.scoring import honest_meta_dps_multiplier

    gd = game_data
    coc = gd.find_gem("Cast on Critical")
    stats_legacy = BuildStats.from_dict({"critChance": 10.0, "skillTriggerRate": 0.0})
    stats_native = BuildStats.from_dict({"critChance": 10.0, "skillTriggerRate": 0.25})
    assert honest_meta_dps_multiplier(coc, stats_legacy) < 0.35
    assert honest_meta_dps_multiplier(coc, stats_native) == 1.0
