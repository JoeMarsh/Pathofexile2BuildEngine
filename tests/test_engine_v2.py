"""End-to-end pytest verification suite for Engine v2:
- Layer 1: 5-Pillar PoB2-Native Fast Batch Discovery + Act 1 -> Endgame 3-Link Leveling Fixes
- Layer 2: Composable Mechanism & 'Legal Exploit' Seed Engine (Reality Gate, Constraint Composer, Cross-Ascendancy Seeds)
"""

from __future__ import annotations

from pathlib import Path

from poe2_engine.audit import run_engine_mechanical_audit, scan_config_options_coverage
from poe2_engine.config import BUDGET_TIERS, CACHE_DIR, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.gear import _pick_weapon_base, optimize_weapon_base_pob, synthesize_gear_plan
from poe2_engine.mechanism_engine import (
    MechanismBrick,
    ResourceFootprint,
    are_bricks_composable,
    compose_and_project_seeds,
    get_discovered_optimal_bases,
    load_optimal_bases,
    load_or_discover_mechanism_seeds,
    mine_mechanism_bricks,
    validate_brick_reality,
)
from poe2_engine.optimizer import (
    _build_spec_dict,
    _pick_spirit_gems,
    _pick_utility_skill_groups,
    infer_earned_config,
    optimize_partner_supports,
    optimize_spirit_gems,
    optimize_support_gems,
)
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.scoring import score_evaluation
from poe2_engine.site_exporter import _build_leveling_roadmap
from poe2_engine.skill_profiles import get_skill_profile
from poe2_engine.synergy import get_synergy_graph
from poe2_engine.trainer import ArchiveEntry, train_on_simulator
from poe2_engine.uniques import format_unique_for_pob, optimize_unique_synergies


def test_config_options_capability_gate_and_mechanical_audit() -> None:
    gd = load_game_data(CACHE_DIR, auto_extract=False)
    econ = load_economy_snapshot(allow_network=False, cache_dir=CACHE_DIR)
    cov = scan_config_options_coverage()
    assert cov["total_vars"] >= 500
    assert cov["earned_vars"] >= 65
    rep = run_engine_mechanical_audit(gd, econ)
    failed = [c for c in rep.checks if c.status != "PASS"]
    assert not failed, f"Mechanical audit failures: {[c.__dict__ for c in failed]}"


def test_pob2_native_discovery_fragmentation_rounds_and_leveling_roadmap() -> None:
    gd = load_game_data(CACHE_DIR, auto_extract=False)
    econ = load_economy_snapshot(allow_network=False, cache_dir=CACHE_DIR)
    cls = gd.find_class("Mercenary")
    asc = gd.find_ascendancy(cls, "Tactician")
    fg = gd.find_gem("Fragmentation Rounds")
    tier = BUDGET_TIERS["endgame"]

    # 1. SkillProfile cache detects Vs Frozen statSet=2 & 100% Cold damage share without skill-name hardcoding
    prof = get_skill_profile(gd, fg)
    assert prof.best is not None and prof.best.stat_set == 2
    assert prof.payoff_condition == "freeze"
    assert "cold" in prof.effective_element_tags(fg)

    cpair = get_synergy_graph(gd).resolve_combo_partner(fg, one_button=False)
    assert cpair is not None and cpair.partner_skill == "Permafrost Bolts"

    w = PoBWorker()
    try:
        gear = synthesize_gear_plan(
            gd, fg, tier_name=tier.rare_tier, char_level=tier.character_level,
            economy=econ, max_divines=tier.max_divines, ascendancy_name=asc.name,
        )
        for it in gear.items:
            if it.get("slot") == "Ring 1":
                it["raw"] = str(it["raw"]).rstrip() + "\n+120 to all Attributes"
        sp_gems = _pick_spirit_gems(
            gd, fg, max_spirit=190, defense_profile=gear.defense_profile,
            weapon_type=gear.weapon_type, offense_profile=gear.offense_profile, gear=gear,
        )
        u_groups = _pick_utility_skill_groups(
            gd, fg, gem_level=tier.gem_level, gem_quality=tier.gem_quality,
            combo_pair=cpair, spirit_gems=sp_gems, max_spirit=190,
            weapon_type=gear.weapon_type, offense_profile=gear.offense_profile, ascendancy_name=asc.name,
        )
        cfg = infer_earned_config(HONEST_BOSS_CONFIG, fg, sp_gems, u_groups, combo_pair=cpair, gear=gear)

        # 2. Main support discovery excludes unobtainable/Glory traps (Zerphi's Infamy / Ferocity) & finds real Cold/Ele multipliers
        sups, ev_main = optimize_support_gems(
            w, gd, cls, asc, tier.character_level, fg, sp_gems, gear, [cls.start_node_id], {}, tier,
            max_supports=tier.support_slots, config=cfg, utility_groups=u_groups,
        )
        sup_names = {s.name for s in sups}
        assert "Zerphi's Infamy" not in sup_names
        assert "Ferocity" not in sup_names
        assert bool(sup_names & {"Elemental Focus", "Elemental Armament II", "Rakiata's Flow", "Tul's Stillness"})

        # Non-Lineage League Start tier also discovers Elemental Focus / Elemental Armament II cleanly
        ls_tier = BUDGET_TIERS["league_start"]
        ls_sups, _ = optimize_support_gems(
            w, gd, cls, asc, ls_tier.character_level, fg, sp_gems, gear, [cls.start_node_id], {}, ls_tier,
            max_supports=ls_tier.support_slots, config=cfg, utility_groups=u_groups,
        )
        assert bool({s.name for s in ls_sups} & {"Elemental Focus", "Elemental Armament II", "Double Barrel III", "Concentrated Area"})

        # 3. Weapon base batch PoB2 optimization
        base_spec = _build_spec_dict(
            cls, asc, tier.character_level, fg, sups, sp_gems, gear, [cls.start_node_id], {},
            tier.gem_level, tier.gem_quality, cfg, utility_groups=u_groups, game_data=gd,
        )
        w.evaluate_spec(base_spec)
        gear, _ = optimize_weapon_base_pob(w, gd, gear, tier.character_level)

        # 4. Universal partner support discovery finds Cold Exposure and/or Breachlord's Rift on Permafrost Bolts
        p_sups, u_groups, ev_p = optimize_partner_supports(
            w, gd, cls, asc, fg, sups, sp_gems, gear, [cls.start_node_id], {}, tier, cpair, cfg, u_groups,
        )
        assert ("Cold Exposure" in p_sups) or ("Breachlord's Rift" in p_sups)

        # 5. Batch unique scoring discovers The Pandemonius as a massive Cold Penetration multiplier against 50% Boss Cold Res
        pand = next((u for u in gd.uniques if u.get("name") == "The Pandemonius"), None)
        assert pand is not None
        no_curse_u = [g for g in u_groups if g.get("gems") and g["gems"][0].get("name") == "Permafrost Bolts"]
        no_curse_cfg = infer_earned_config(HONEST_BOSS_CONFIG, fg, sp_gems, no_curse_u, combo_pair=cpair, gear=gear)
        w.evaluate_spec(_build_spec_dict(
            cls, asc, tier.character_level, fg, sups, sp_gems, gear, [cls.start_node_id], {},
            tier.gem_level, tier.gem_quality, no_curse_cfg, utility_groups=no_curse_u, game_data=gd,
        ))
        rare_am_raw = next((str(it["raw"]) for it in gear.items if it.get("slot") == "Amulet"), "")
        u_batch = w.score_items([{
            "id": "pand",
            "slot": "Amulet",
            "raw": format_unique_for_pob(str(pand["raw"]), replaced_rare_raw=rare_am_raw, slot="Amulet") + "\n+60 to all Attributes",
        }])
        assert u_batch.get("ok") is True
        assert float(u_batch["scores"]["pand"]["dps"]) > float(u_batch["baseline"]["dps"]) * 1.20

        # 6. Act 1 (Stage 1 Lv 14) leveling roadmap selects Herald of Ice (3-Link) & Permafrost Bolts (3-Link) & down-tiers II->I
        dummy_entry = ArchiveEntry.from_dict({
            "archetype_key": "Tactician::Fragmentation Rounds",
            "behavior_cell": "boss_fast|map_fast|tank_mid",
            "budget_tier": "endgame",
            "class_id": cls.id,
            "class_name": cls.name,
            "ascendancy_id": 1,
            "ascendancy_name": asc.name,
            "main_skill": fg.name,
            "defense_profile": "life_evasion",
            "offense_profile": gear.offense_profile,
            "supports": ["Elemental Focus", "Rageforged II", "Double Barrel II", "Concentrated Area", "Elemental Armament II"],
            "spirit_gems": ["Eternal Rage", "Shard Scavenger"],
            "partner_supports": p_sups,
            "main_nodes": [cls.start_node_id],
            "ascendancy_nodes": [],
            "attribute_choices": {},
            "character_level": 92,
            "effective_dps": ev_p.stats.effective_dps,
            "total_ehp": ev_p.stats.total_ehp,
            "pob_score": 80.0,
            "sim_combined": 84.0,
            "sim_bosser": 85.0,
            "sim_mapper": 85.0,
            "sim_tank": 80.0,
            "fitness": 84.0,
            "maps_per_hour": 22.0,
            "map_survival_rate": 1.0,
            "pinnacle_kill_rate": 1.0,
            "pinnacle_ttk": 5.0,
            "mana_uptime": 1.0,
            "estimated_divines": 10.0,
        })
        final_skills = [
            {"role": "main", "gems": [{"n": fg.name, "l": 20, "q": 20}, {"n": "Elemental Armament II", "l": 1, "q": 0}, {"n": "Double Barrel II", "l": 1, "q": 0}]},
            {"role": "combo", "gems": [{"n": "Permafrost Bolts", "l": 20, "q": 20}, *[{"n": ps, "l": 1, "q": 0} for ps in p_sups]]},
            {"role": "spirit", "gems": [{"n": "Eternal Rage", "l": 20, "q": 20}]},
            {"role": "utility", "gems": [{"n": "Mirage Deadeye", "l": 20, "q": 20}, {"n": "Shockburst Shards", "l": 20, "q": 20}]},
        ]
        stages = _build_leveling_roadmap(gd, cls, asc, fg, dummy_entry, "endgame", final_skills, [])
        st1_groups = {g["name"]: g["supports"] for g in stages[0]["skillGroups"]}
        assert "Herald of Ice" in st1_groups
        assert len(st1_groups["Herald of Ice"]) == 2
        assert "Permafrost Bolts" in st1_groups
        assert len(st1_groups["Permafrost Bolts"]) == 2
        assert "Elemental Armament I" in st1_groups["Fragmentation Rounds"]
        # Stage 3 (Lv 45) must NOT attach Rageforged before Eternal Rage unlocks at Lv 58 (even with "Mirage" substring!)
        assert all("rageforged" not in s.lower() for s in stages[2]["supports"])
        # Stage 4 (Lv 65) unlocks Eternal Rage (Lv 58) and activates Rageforged II
        assert any("rageforged" in s.lower() for s in stages[3]["supports"])
    finally:
        w.close()


def test_minion_support_legality_act1_openers_and_spectre_metadata() -> None:
    from poe2_engine.trainer import ArchiveEntry

    gd = load_game_data(CACHE_DIR, auto_extract=False)
    mp1 = gd.find_gem("Minion Pact I")
    mp2 = gd.find_gem("Minion Pact II")
    ca = gd.find_gem("Concentrated Area")

    # 1. PoB2 SkillType legality: Minion Pact is strictly forbidden on persistent minions & buffs, allowed on self-cast hits/DoTs
    for minion_name in ("Skeletal Warrior", "Skeletal Sniper", "Summon Spectre", "Pain Offering", "Grim Feast"):
        mg = gd.find_gem(minion_name)
        assert not gd.can_support_gem(mg, mp1), f"Minion Pact I must not support {minion_name}"
        assert not gd.can_support_gem(mg, mp2), f"Minion Pact II must not support {minion_name}"
        compat_names = {s.name for s in gd.get_compatible_supports(mg, max_level=90, limit=50)}
        assert "Minion Pact I" not in compat_names and "Minion Pact II" not in compat_names
        assert "Minion Instability" not in compat_names

    for self_cast in ("Unearth", "Essence Drain"):
        sg = gd.find_gem(self_cast)
        assert gd.can_support_gem(sg, mp1)
    assert not gd.can_support_gem(gd.find_gem("Essence Drain"), ca)

    # 2. Pain Offering & Grim Feast never get Concentrated Area or minion/spell DPS filler supports;
    #    Skeletal Sniper never gets Brutality (which bricks Gas Arrow Fire/Chaos damage)
    po_compat = {s.name for s in gd.get_compatible_supports(gd.find_gem("Pain Offering"), max_level=90, limit=30)}
    assert "Concentrated Area" not in po_compat
    assert {"Magnified Area II", "Prolonged Duration II", "Danse Macabre"} <= po_compat

    sniper_compat_14 = {s.name for s in gd.get_compatible_supports(gd.find_gem("Skeletal Sniper"), max_level=14, limit=20)}
    assert "Brutality I" not in sniper_compat_14

    # 3. Summon Spectre (SpectreOverrides.dat resolves pre-capture 16-Spirit Ambush wrapper -> true 53-Spirit TerracottaGuardianSceptre):
    #    Stage 1 (Lv 14) pivots from Skeletal Sniper WITH Lv-1 Act 1 clear openers (Unearth + Flame Wall),
    #    clean Grim Feast / Pain Offering supports, and pivots to Summon Spectre at Stage 2 (Lv 28).
    cls = gd.find_class("Witch")
    asc = gd.find_ascendancy(cls, "Infernalist")
    spec_gem = gd.find_gem("Summon Spectre")
    assert all("TerracottaGuardianSceptreAmbush" not in s.id for s in gd.spectres)
    assert gd.resolve_captured_minion_id(
        "Metadata/Monsters/TerracottaGuardians/TerracottaGuardianSceptreAmbush__"
    ) == "Metadata/Monsters/TerracottaGuardians/TerracottaGuardianSceptre"
    terracotta = next(s for s in gd.spectres if s.name == "Terracotta Soldier")
    assert terracotta.id == "Metadata/Monsters/TerracottaGuardians/TerracottaGuardianSceptre"
    assert int(round(terracotta.spectre_reservation)) == 53

    spectre_entry = ArchiveEntry.from_dict({
        "archetype_key": "Infernalist__Summon Spectre",
        "behavior_cell": "boss_fast|map_fast|tank_mid",
        "budget_tier": "mid_game",
        "class_id": cls.id,
        "class_name": cls.name,
        "ascendancy_id": asc.id,
        "ascendancy_name": asc.name,
        "main_skill": "Summon Spectre",
        "skill_minion_id": terracotta.id,
        "skill_minion_name": terracotta.name,
        "defense_profile": "es",
        "offense_profile": "minion",
        "supports": ["Feeding Frenzy II", "Pure Brutality", "Controlled Destruction", "Hulking Minions"],
        "spirit_gems": ["Grim Feast"],
        "main_nodes": [cls.start_node_id],
        "ascendancy_nodes": [],
        "attribute_choices": {},
        "character_level": 92,
        "effective_dps": 650_000.0,
        "total_ehp": 45_000.0,
        "pob_score": 80.0,
        "sim_combined": 82.0,
        "sim_bosser": 84.0,
        "sim_mapper": 80.0,
        "sim_tank": 82.0,
        "fitness": 82.0,
        "maps_per_hour": 20.0,
        "map_survival_rate": 1.0,
        "pinnacle_kill_rate": 1.0,
        "pinnacle_ttk": 10.0,
        "mana_uptime": 1.0,
        "estimated_divines": 10.0,
    })
    final_skills = [
        {"role": "main", "gems": [{"n": "Summon Spectre", "l": 20, "q": 20, "c": 16}, {"n": "Feeding Frenzy II", "l": 1, "q": 0}, {"n": "Pure Brutality", "l": 1, "q": 0}]},
        {"role": "spirit", "gems": [{"n": "Grim Feast", "l": 20, "q": 20}]},
        {"role": "curse", "gems": [{"n": "Vulnerability", "l": 20, "q": 20}, {"n": "Heightened Curse", "l": 1, "q": 0}]},
        {"role": "empower", "gems": [{"n": "Pain Offering", "l": 20, "q": 20}, {"n": "Danse Macabre", "l": 1, "q": 0}, {"n": "Prolonged Duration II", "l": 1, "q": 0}, {"n": "Magnified Area II", "l": 1, "q": 0}]},
    ]
    stages = _build_leveling_roadmap(gd, cls, asc, spec_gem, spectre_entry, "mid_game", final_skills, [])
    st1 = stages[0]
    st2 = stages[1]
    assert st1["skill"] != "Summon Spectre"
    assert st2["skill"] == "Summon Spectre"
    st1_map = {g["name"]: g for g in st1["skillGroups"]}
    assert "Unearth" in st1_map, "Stage 1 Minion leveling must include Lv-1 Unearth clear opener"
    assert ("Flame Wall" in st1_map or "Contagion" in st1_map), "Stage 1 Minion leveling must include Flame Wall or Contagion"
    assert "Pain Offering" in st1_map and st1_map["Pain Offering"]["unlockLevel"] == 14
    for stg in stages:
        for grp in stg["skillGroups"]:
            sups_low = {s.lower() for s in grp["supports"]}
            assert "minion pact i" not in sups_low and "minion pact ii" not in sups_low
            assert "minion instability" not in sups_low
            if grp["name"] == "Pain Offering":
                assert "concentrated area" not in sups_low
            if grp["name"] == "Grim Feast":
                assert not (sups_low & {"controlled destruction", "considered casting", "crazed minions", "hulking minions"})
            if grp["name"] == "Skeletal Sniper":
                assert "brutality i" not in sups_low and "brutality ii" not in sups_low


def test_composable_mechanism_engine_reality_gate_and_seed_queue(tmp_path: Path) -> None:
    gd = load_game_data(CACHE_DIR, auto_extract=False)
    econ = load_economy_snapshot(allow_network=False, cache_dir=CACHE_DIR)

    # 1. Hard Reality Gate rejects negative-lift Möbius ratio illusions (Rondel trap)
    ok_bad, reason_bad = validate_brick_reality(
        "offense",
        base_dps=100_000.0,
        base_ehp=20_000.0,
        combo_dps=85_500.0,
        combo_ehp=16_340.0,
        subset_dps_values=(65_000.0, 72_500.0),
    )
    assert not ok_bad and reason_bad == "insufficient_net_dps_gain"

    # 2. Resource-Constraint Composer detects slot collisions, Spirit overflow, and CI vs Blood Magic conflict
    b_ci = MechanismBrick(
        id="def_ci",
        name="CI Shell",
        category="defense",
        kind="defense_layer_combo",
        ehp_mult=1.45,
        locked_keystones=["Chaos Inoculation"],
        footprint=ResourceFootprint(spirit_cost=90, required_keystones=("Chaos Inoculation",)),
    )
    b_bm = MechanismBrick(
        id="util_bm",
        name="Blood Magic Loop",
        category="utility",
        kind="keystone_combo",
        dps_mult=1.25,
        locked_keystones=["Blood Magic"],
        footprint=ResourceFootprint(required_keystones=("Blood Magic",)),
    )
    ok_ks, reason_ks = are_bricks_composable([b_ci, b_bm])
    assert not ok_ks and "keystone" in reason_ks

    b_am1 = MechanismBrick(
        id="off_am1",
        name="Pandemonius",
        category="offense",
        kind="standalone_unique",
        dps_mult=1.60,
        locked_uniques=["The Pandemonius"],
        footprint=ResourceFootprint(occupied_slots=("Amulet",)),
    )
    b_am2 = MechanismBrick(
        id="def_am2",
        name="Everlasting Gaze",
        category="defense",
        kind="standalone_unique",
        ehp_mult=1.35,
        locked_uniques=["The Everlasting Gaze"],
        footprint=ResourceFootprint(occupied_slots=("Amulet",)),
    )
    ok_slot, reason_slot = are_bricks_composable([b_am1, b_am2])
    assert not ok_slot and reason_slot == "slot_collision:Amulet"

    # 3. Good Base Finder (`optimal_bases`) & precomputed seed cache (`auto_discover=False`)
    opt_bases = load_optimal_bases(cache_dir=CACHE_DIR)
    assert "weapons" in opt_bases and "offhands" in opt_bases and "armour" in opt_bases
    xbow_grenade_bases = get_discovered_optimal_bases("weapons", "Crossbow", "grenade", cache_dir=CACHE_DIR)
    xbow_bolt_bases = get_discovered_optimal_bases("weapons", "Crossbow", "hit_crit_cold", "hit_crit", cache_dir=CACHE_DIR)
    assert xbow_grenade_bases and xbow_grenade_bases[0] == "Trarthan Cannon"
    assert xbow_bolt_bases and "Trarthan Cannon" not in xbow_bolt_bases
    assert all("runeforged" not in b.lower() for b in (*xbow_grenade_bases, *xbow_bolt_bases))
    picked_bolt_base = _pick_weapon_base(gd, "Crossbow", 65, "hit_crit", gd.find_gem("Fragmentation Rounds"))
    assert picked_bolt_base != "Trarthan Cannon" and "runeforged" not in picked_bolt_base.lower()

    # 4. Precomputed mechanism seeds load cleanly for both Trade and SSF + 2-episode trainer smoke run
    seeds_end = load_or_discover_mechanism_seeds(gd, econ, cache_dir=CACHE_DIR, budget_name="endgame", auto_discover=False)
    seeds_ssf = load_or_discover_mechanism_seeds(gd, econ, cache_dir=CACHE_DIR, budget_name="ssf", auto_discover=False)
    assert len(seeds_end) >= 30
    assert len(seeds_ssf) >= 15
    assert all(s.pob_verified for s in seeds_end)
    assert all(s.ssf_legal and not s.locked_uniques for s in seeds_ssf)

    summary = train_on_simulator(
        game_data=gd,
        economy=econ,
        episodes=2,
        budget_name="endgame",
        top_n=1,
        tree_iterations=6,
        class_filter="Mercenary",
        ascendancy_filter="Tactician",
        skill_filter="Fragmentation Rounds",
        workers=1,
        archive_path=tmp_path / "test_v2_archive.json",
        experience_path=tmp_path / "test_v2_exp.jsonl",
        out_dir=tmp_path / "out",
        use_discovered_combos=True,
        mechanism_seed_ratio=0.75,
        tournament=False,
    )
    assert summary.episodes_run == 2
    assert summary.cells_filled >= 1


def test_github_issues_7_8_9_shockwave_totem_variant_nodes_and_zero_pivot() -> None:
    from poe2_engine.site_exporter import (
        _build_leveling_roadmap,
        _format_skill_groups,
        _reconstruct_spec_and_gear,
        build_tree_topology,
    )

    gd = load_game_data(CACHE_DIR, auto_extract=False)
    econ = load_economy_snapshot(allow_network=False, cache_dir=CACHE_DIR)

    # 1. Issue #8: build_tree_topology exports `vo` on all 9 1.0 isMultipleChoiceVariant notables
    #    and `ao` on +5 to any Attribute passives, leaving ZERO empty-stat notables unresolved.
    topo = build_tree_topology(CACHE_DIR)
    empty_unresolved_notables = [
        (nid_s, nd.get("n"))
        for nid_s, nd in topo["nodes"].items()
        if nd.get("t") in ("n", "k")
        and not nd.get("s")
        and not nd.get("sw")
        and not nd.get("vo")
    ]
    assert not empty_unresolved_notables, f"Unresolved empty-stat notables: {empty_unresolved_notables}"
    for variant_nid in ("16433", "18158", "36189", "3781", "42151", "42416", "57008", "57141", "60287"):
        vnd = topo["nodes"].get(variant_nid)
        assert vnd is not None and vnd.get("vo"), f"Variant notable {variant_nid} missing vo options"
        assert all(opt.get("s") for opt in vnd["vo"]), f"Variant notable {variant_nid} has empty option stats"
    attr_nodes_with_ao = [nd for nd in topo["nodes"].values() if nd.get("ao")]
    assert len(attr_nodes_with_ao) >= 100

    # 2. Issue #9: Ancestral Warrior Totem (Lv 52) levels Stages 1-3 with Shockwave Totem + Earthquake
    #    (for Jagged Ground detonations) + playTip, preserves socketed Sunder inside Ancestral Warrior Totem
    #    across Stages 4-6, attaches Boneshatter (Endurance Charge generator), and excludes Lingering Illusion.
    cls_w = gd.find_class("Warrior")
    asc_w = gd.find_ascendancy(cls_w, "Smith of Kitava")
    awt_gem = gd.find_gem("Ancestral Warrior Totem")
    awt_entry = ArchiveEntry.from_dict({
        "archetype_key": "Smith of Kitava::Ancestral Warrior Totem",
        "behavior_cell": "boss_fast|map_fast|tank_high",
        "budget_tier": "endgame",
        "class_id": cls_w.id,
        "class_name": cls_w.name,
        "ascendancy_id": asc_w.id,
        "ascendancy_name": asc_w.name,
        "main_skill": awt_gem.name,
        "defense_profile": "life_armour",
        "offense_profile": "hit_phys",
        "supports": ["Concentrated Area", "Close Combat II", "Brutality II", "Heavy Swing", "Lifetap"],
        "spirit_gems": ["Magma Barrier", "Time of Need"],
        "main_nodes": [cls_w.start_node_id],
        "ascendancy_nodes": [],
        "attribute_choices": {},
        "character_level": 94,
        "effective_dps": 850_000.0,
        "total_ehp": 65_000.0,
        "pob_score": 82.0,
        "sim_combined": 85.0,
        "sim_bosser": 86.0,
        "sim_mapper": 82.0,
        "sim_tank": 88.0,
        "fitness": 85.0,
        "maps_per_hour": 23.0,
        "map_survival_rate": 1.0,
        "pinnacle_kill_rate": 1.0,
        "pinnacle_ttk": 6.5,
        "mana_uptime": 1.0,
        "estimated_divines": 12.0,
    })
    _spec, gear_w, raw_skills_w, gear_slots_w = _reconstruct_spec_and_gear(gd, econ, awt_entry, "endgame", False)
    sp_picks_w = _pick_spirit_gems(
        gd, awt_gem, max_spirit=190, defense_profile=gear_w.defense_profile,
        weapon_type=gear_w.weapon_type, offense_profile=gear_w.offense_profile, gear=gear_w,
    )
    assert all(g.name != "Lingering Illusion" for g in sp_picks_w)
    fskills_w = _format_skill_groups(gd, raw_skills_w, awt_entry)
    assert any(g["gems"][0]["n"] == "Boneshatter" for g in fskills_w[1:])
    awt_stages = _build_leveling_roadmap(gd, cls_w, asc_w, awt_gem, awt_entry, "endgame", fskills_w, gear_slots_w)
    for early_idx in (0, 1, 2):
        stg_e = awt_stages[early_idx]
        assert stg_e["skill"] == "Shockwave Totem"
        grp_names_e = {g["name"] for g in stg_e["skillGroups"]}
        assert "Earthquake" in grp_names_e, f"Stage {early_idx + 1} missing Earthquake for Jagged Ground"
        assert "jagged ground" in stg_e["playTip"].lower()
    for late_idx in (3, 4, 5):
        stg_l = awt_stages[late_idx]
        assert stg_l["skill"] == "Ancestral Warrior Totem"
        assert "Sunder" in stg_l["supports"] and "Sunder" in stg_l["skillGroups"][0]["supports"]
        assert any(g["name"] == "Boneshatter" for g in stg_l["skillGroups"][1:])
        assert "endurance charge" in stg_l["playTip"].lower() and "sunder" in stg_l["playTip"].lower()

    # 3. Issue #7: Zero-pivot detection (`sameSkillStartToEnd`) distinguishes fresh Lv 1 skills from Lv 52 pivot skills
    awt_pivots = sum(1 for s in awt_stages if s.get("pivotedFrom"))
    assert awt_pivots >= 1 and awt_stages[0]["skill"] != awt_entry.main_skill

    eq_gem = gd.find_gem("Earthquake")
    eq_entry = ArchiveEntry.from_dict({**awt_entry.to_dict(), "archetype_key": "Smith of Kitava::Earthquake", "main_skill": "Earthquake"})
    _, _, raw_eq, slots_eq = _reconstruct_spec_and_gear(gd, econ, eq_entry, "league_start", False)
    eq_stages = _build_leveling_roadmap(gd, cls_w, asc_w, eq_gem, eq_entry, "league_start", _format_skill_groups(gd, raw_eq, eq_entry), slots_eq)
    assert sum(1 for s in eq_stages if s.get("pivotedFrom")) == 0
    assert eq_stages[0]["skill"] == "Earthquake"
