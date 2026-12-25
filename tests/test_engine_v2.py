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
    from poe2_engine.rotation_optimizer import mana_sustainability_factor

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
        # Judge the cold payoff against the actual competing links on this
        # weapon. Higher reload throughput can outweigh an elemental multiplier.
        def native_payoff(links):
            trial = _build_spec_dict(
                cls, asc, tier.character_level, fg, links, sp_gems, gear, [cls.start_node_id], {},
                tier.gem_level, tier.gem_quality, cfg, utility_groups=u_groups, game_data=gd,
            )
            ev = w.evaluate_spec(trial)
            assert ev.ok and ev.stats.cold_dps > 0
            # Every bolt costs mana, so a cheaper set of links can beat one with more raw damage.
            return ev.stats.effective_dps * mana_sustainability_factor(ev.stats.mana_cost, ev.stats.speed, ev.stats)[0]

        selected = native_payoff(sups)
        assert len(sup_names) == tier.support_slots
        for challenger in ("Elemental Focus", "Elemental Armament II", "Rakiata's Flow", "Tul's Stillness"):
            if challenger not in sup_names:
                best = max(native_payoff(sups[:i] + [gd.find_gem(challenger)] + sups[i+1:])
                           for i in range(len(sups)))
                # The search adds one link at a time and ignores mana while it does, so it may end just short of the best swap.
                assert selected * 1.01 >= best, challenger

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

        # 4. The partner is there to Freeze. Its search leaves out Cold Exposure while exposure_support_ailment is unproven.
        p_sups, u_groups, ev_p = optimize_partner_supports(
            w, gd, cls, asc, fg, sups, sp_gems, gear, [cls.start_node_id], {}, tier, cpair, cfg, u_groups,
        )
        assert "Freeze" in p_sups and "Cold Exposure" not in p_sups

        # 5. PoE2 1.0 Version: Current formatting on The Pandemonius + live penetration isolation on Leopold's Applause.
        pand = next((u for u in gd.uniques if u.get("name") == "The Pandemonius"), None)
        assert pand is not None
        no_curse_u = [g for g in u_groups if g.get("gems") and g["gems"][0].get("name") == "Permafrost Bolts"]
        no_curse_cfg = infer_earned_config(HONEST_BOSS_CONFIG, fg, sp_gems, no_curse_u, combo_pair=cpair, gear=gear)
        w.evaluate_spec(_build_spec_dict(
            cls, asc, tier.character_level, fg, sups, sp_gems, gear, [cls.start_node_id], {},
            tier.gem_level, tier.gem_quality, no_curse_cfg, utility_groups=no_curse_u, game_data=gd,
        ))
        rare_am_raw = next((str(it["raw"]) for it in gear.items if it.get("slot") == "Amulet"), "")
        pand_raw = format_unique_for_pob(str(pand["raw"]), replaced_rare_raw=rare_am_raw, slot="Amulet")
        if "Version:" in str(pand["raw"]):
            assert "Selected Version:" in pand_raw
        else:
            assert "Selected Variant:" in pand_raw

        leopold = next((u for u in gd.uniques if u.get("name") == "Leopold's Applause"), None)
        assert leopold is not None
        rare_gl_raw = next((str(it["raw"]) for it in gear.items if it.get("slot") == "Gloves"), "")
        raw = format_unique_for_pob(str(leopold["raw"]), replaced_rare_raw=rare_gl_raw, slot="Gloves")
        raw += "\n+60 to all Attributes"
        control = "\n".join(line for line in raw.splitlines() if "Damage Penetrates" not in line)
        assert control != raw
        u_batch = w.score_items([
            {"id": "pen", "slot": "Gloves", "raw": raw},
            {"id": "control", "slot": "Gloves", "raw": control},
        ])
        assert u_batch.get("ok") is True
        assert float(u_batch["scores"]["pen"]["dps"]) > float(u_batch["scores"]["control"]["dps"]) * 1.05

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
        # Stages 3-4 (Lv 45 & Lv 53) must NOT attach Rageforged before Eternal Rage unlocks at Lv 58 (even with "Mirage" substring!)
        assert all("rageforged" not in s.lower() for s in stages[2]["supports"])
        assert all("rageforged" not in s.lower() for s in stages[3]["supports"])
        # Stage 5 (Act 5 Lv 60) unlocks Eternal Rage (Lv 58) and activates Rageforged II
        assert any("rageforged" in s.lower() for s in stages[4]["supports"])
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
    assert int(round(terracotta.spectre_reservation)) == 37  # 53 before the lower Spirit costs of 1.0.0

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
    if not opt_bases:
        import pytest
        pytest.skip("local mechanisms_v2.json cache not present")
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
        and not nd.get("mc")
    ]
    assert not empty_unresolved_notables, f"Unresolved empty-stat notables: {empty_unresolved_notables}"
    # Path Seeker (16433) became isMultipleChoice (`mc=1`) in PoB2 1.0 #2833.
    assert topo["nodes"].get("16433", {}).get("mc") == 1 or topo["nodes"].get("16433", {}).get("vo")
    for variant_nid in ("18158", "36189", "3781", "42151", "42416", "57008", "57141", "60287"):
        vnd = topo["nodes"].get(variant_nid)
        assert vnd is not None and vnd.get("vo"), f"Variant notable {variant_nid} missing vo options"
        assert any(opt.get("s") for opt in vnd["vo"]), f"Variant notable {variant_nid} has no populated option stats"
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
    for late_idx in range(3, len(awt_stages)):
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


def test_qol_curse_automation_muster_zoo_and_anti_synergy_guards() -> None:
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict, _pick_utility_skill_groups
    from poe2_engine.pob_runtime import BuildStats, GroupWitness
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
    from poe2_engine.scoring import score_evaluation
    from poe2_engine.sim import simulate_map_run
    from poe2_engine.tree_optimizer import _eligible_keystones
    from poe2_engine.verifier import witness_earned_config
    from poe2_engine.pob_runtime import EvaluationResult

    gd = load_game_data(CACHE_DIR, auto_extract=False)
    econ = load_economy_snapshot(allow_network=False, cache_dir=CACHE_DIR)
    tier = BUDGET_TIERS["endgame"]

    # 1. Blasphemy + Whispers of Doom dual-curse aura vs self-cast manual curse
    ed_gem = gd.find_gem("Essence Drain")
    u_self = _pick_utility_skill_groups(gd, ed_gem, gem_level=20, offense_profile="chaos_dot")
    assert any(g["label"] == "Curse (Despair)" for g in u_self)
    u_blas_dual = _pick_utility_skill_groups(
        gd,
        ed_gem,
        gem_level=20,
        offense_profile="chaos_dot",
        exact_unreserved_spirit=130,
        allocated_keystones={"Whispers of Doom"},
    )
    blas_grp = next((g for g in u_blas_dual if g["label"].startswith("Passive Aura (Blasphemy")), None)
    assert blas_grp is not None
    blas_gem_names = [g["name"] for g in blas_grp["gems"]]
    assert blas_gem_names == ["Blasphemy", "Despair", "Temporal Chains"]
    assert not any(g["label"].startswith("Curse (") for g in u_blas_dual)

    st_self = BuildStats.from_dict({
        "effectiveDPS": 180_000.0,
        "totalDotDPS": 160_000.0,
        "life": 1.0,
        "energyShield": 7500.0,
        "mana": 1400.0,
        "manaUnreserved": 1400.0,
        "manaRegen": 160.0,
        "esRegen": 350.0,
        "esRechargeRate": 1800.0,
        "physMaxHit": 9500.0,
        "minEleMaxHit": 22_000.0,
        "chaosMaxHit": 99_999.0,
        "totalEHP": 32_000.0,
        "fireRes": 75.0,
        "coldRes": 75.0,
        "lightningRes": 75.0,
        "chaosRes": 100.0,
        "chaosImmune": True,
        "speed": 1.6,
        "moveSpeedMod": 1.25,
        "activeBuffs": ["Essence Drain", "Withering Presence", "Despair"],
    })
    st_blas = BuildStats(
        **{
            **st_self.__dict__,
            "active_buffs": ["Essence Drain", "Withering Presence", "Blasphemy", "Despair", "Temporal Chains"],
            "blasphemy_curses": ["Despair", "Temporal Chains"],
        }
    )
    def _mk_ev(st: BuildStats) -> EvaluationResult:
        return EvaluationResult(
            ok=True,
            character_level=94,
            class_name="Witch",
            ascendancy_name="Lich",
            main_skill_name="Essence Drain",
            used_passives=100,
            used_ascendancy=8,
            stats=st,
        )

    sc_self = score_evaluation(_mk_ev(st_self), tier, ed_gem, estimated_divines=10.0)
    sc_blas = score_evaluation(_mk_ev(st_blas), tier, ed_gem, estimated_divines=10.0)
    assert sc_blas.qol_score > sc_self.qol_score + 6.0
    # The slow of Temporal Chains does not change the size of a hit, so it must not raise the defence score.
    assert sc_blas.defense_score == sc_self.defense_score

    map_self = simulate_map_run(st_self, main_gem=ed_gem, runs=6, seed=77)
    map_blas = simulate_map_run(st_blas, main_gem=ed_gem, runs=6, seed=77)
    assert map_blas.maps_per_hour > map_self.maps_per_hour

    # 2. Hand of Chayula Quarterstaff 1-dash Curse + Mark + Ailith's Chimes -> Charged Staff + Power Charges
    tf_gem = gd.find_gem("Tempest Flurry")
    u_hoc = _pick_utility_skill_groups(
        gd,
        tf_gem,
        gem_level=20,
        weapon_type="Quarterstaff",
        offense_profile="elemental_hit",
        allow_lineage=True,
    )
    hoc_grp = next((g for g in u_hoc if g["label"].startswith("Combo (Hand of Chayula")), None)
    assert hoc_grp is not None
    hoc_names = [g["name"] for g in hoc_grp["gems"]]
    assert "Hand of Chayula" in hoc_names
    assert "Elemental Weakness" in hoc_names
    assert any(n.endswith(" Mark") for n in hoc_names)
    # E36: Hand of Chayula lacks ComboStacking, so Ailith's Chimes is illegal on it in PoE2 1.0.
    assert "Ailith's Chimes" not in hoc_names
    assert not any(g["label"] == "Buff (Charged Staff)" for g in u_hoc)
    assert not any(g["label"].startswith("Curse (") for g in u_hoc)
    assert not any(g["label"].startswith("Mark (") for g in u_hoc)

    w_cfg, _ = witness_earned_config(
        {},
        tf_gem,
        spirit_gems=[],
        utility_groups=u_hoc,
        stats=BuildStats.from_dict({"effectiveDPS": 200_000.0, "speed": 4.2, "skillFlags": {"melee": True}}),
        group_witnesses=[GroupWitness(index=2, label=hoc_grp["label"], gem_name="Hand of Chayula", is_meta=True, gems=hoc_names)],
        game_data=gd,
    )
    assert not w_cfg.get("usePowerCharges")

    paid_manual = evaluate_paid_boss_cycle(
        tf_gem,
        [],
        BuildStats.from_dict({"effectiveDPS": 200_000.0, "speed": 4.0}),
        [
            GroupWitness(index=2, label="Curse", gem_name="Elemental Weakness", is_curse=True),
            GroupWitness(index=3, label="Mark", gem_name="Sniper's Mark", is_mark=True),
        ],
        game_data=gd,
    )
    paid_hoc = evaluate_paid_boss_cycle(
        tf_gem,
        [],
        BuildStats.from_dict({"effectiveDPS": 200_000.0, "speed": 4.0}),
        [GroupWitness(index=2, label="Combo (Hand of Chayula)", gem_name="Hand of Chayula", is_meta=True)],
        game_data=gd,
    )
    assert paid_hoc.utility_overhead_frac < paid_manual.utility_overhead_frac
    assert paid_hoc.realized_paid_dps > paid_manual.realized_paid_dps

    # 3. Universal Muster Undead Minion Zoo on Skeletal Sniper & Skeletal Storm Mage
    for m_skill in ("Skeletal Sniper", "Skeletal Storm Mage"):
        mg = gd.find_gem(m_skill)
        u_zoo = _pick_utility_skill_groups(gd, mg, gem_level=20, max_spirit=220)
        muster_labels = [g["label"] for g in u_zoo if g["label"].startswith("Muster Minion (")]
        assert len(muster_labels) >= 2, f"{m_skill} missing Muster zoo companions: {u_zoo}"
        assert "Muster Minion (Skeletal Cleric)" in muster_labels

    # 4. CI + MoM without EB anti-synergy guard & Mirage Deadeye weapon guard on Talisman
    st_ci_mom = BuildStats(**{**st_self.__dict__, "mind_over_matter_pct": 100.0})
    sc_ci_mom = score_evaluation(_mk_ev(st_ci_mom), tier, ed_gem, estimated_divines=10.0)
    assert not sc_ci_mom.feasible
    assert any("Mind Over Matter" in v for v in sc_ci_mom.violations)
    assert "Mind Over Matter" not in _eligible_keystones(ed_gem, "ci_es", _mk_ev(st_self))

    ob_gem = gd.find_gem("Oil Barrage")
    cls_r = gd.find_class("Ranger")
    asc_de = gd.find_ascendancy(cls_r, "Deadeye")
    tal_gear = synthesize_gear_plan(gd, ob_gem, tier_name="endgame", char_level=94, economy=econ)
    assert tal_gear.weapon_type == "Talisman"
    ob_spec = _build_spec_dict(
        cls_r, asc_de, 94, ob_gem, [], [], tal_gear, [cls_r.start_node_id, 5817], {},
        20, 20, {}, game_data=gd,
    )
    all_ob_gems = [g["name"] for grp in ob_spec["skills"] for g in grp.get("gems", [])]
    assert "Mirage Deadeye" not in all_ob_gems

    # 5. Identical PoB2 mirrored Weapon 1/2 Swap slots are stripped from UI gearSlots; distinct swap weapons keep trade links
    from poe2_engine.site_exporter import _attach_trade_links

    dup_gear_in = [
        {"slot": "Weapon 1", "name": "Engine Weapon", "base": "Anvil Maul", "rarity": "RARE", "mods": ["122% increased Physical Damage"]},
        {"slot": "Weapon 1 Swap", "name": "Engine Weapon", "base": "Anvil Maul", "rarity": "RARE", "mods": ["122% increased Physical Damage"]},
        {"slot": "Weapon 2", "name": "Engine Shield", "base": "Vaal Tower Shield", "rarity": "RARE", "mods": ["+139 to maximum Life"]},
        {"slot": "Weapon 2 Swap", "name": "Engine Shield", "base": "Vaal Tower Shield", "rarity": "RARE", "mods": ["+139 to maximum Life"]},
    ]
    deduped_gear = _attach_trade_links(dup_gear_in, gd=gd, max_level=88, stage_tier="starter", drop_swaps=False)
    assert [it["slot"] for it in deduped_gear] == ["Weapon 1", "Weapon 2"]

    distinct_swap_in = [
        dup_gear_in[0],
        {"slot": "Weapon 1 Swap", "name": "Clear Staff", "base": "Expert Gothic Quarterstaff", "rarity": "RARE", "mods": ["Adds 20 to 40 Cold Damage"]},
    ]
    kept_swap_gear = _attach_trade_links(distinct_swap_in, gd=gd, max_level=88, stage_tier="starter", drop_swaps=False)
    assert [it["slot"] for it in kept_swap_gear] == ["Weapon 1", "Weapon 1 Swap"]
    assert kept_swap_gear[1].get("tradeSlug")

    # 6. Exporter non-negative Spirit enforcement & Headless PoB2 per-node marginal power scoring
    from poe2_engine.pob_runtime import PoBWorker
    from poe2_engine.site_exporter import _enforce_non_negative_spirit

    w_sp = PoBWorker()
    try:
        sp_buffs = [
            gd.gems_by_name[n]
            for n in ("Wind Dancer", "Ghost Dance", "Convalescence", "Time of Need", "Herald of Ice")
            if n in gd.gems_by_name
        ]
        over_spec = _build_spec_dict(
            cls_r, asc_de, 88, gd.find_gem("Lightning Arrow"), [], sp_buffs,
            synthesize_gear_plan(gd, gd.find_gem("Lightning Arrow"), tier_name="starter", char_level=88, economy=econ),
            [cls_r.start_node_id], {}, 19, 0, {}, game_data=gd,
        )
        ev_over = w_sp.evaluate_spec(over_spec)
        assert ev_over.ok and ev_over.stats.spirit_unreserved < 0
        ev_fixed = _enforce_non_negative_spirit(w_sp, over_spec, ev_over, gd)
        assert ev_fixed.ok and ev_fixed.stats.spirit_unreserved >= 0
    finally:
        w_sp.close()


def test_phase1_fixes_and_unified_7stage_lifecycle() -> None:
    from poe2_engine.gear import cap_charms_to_belt, resolve_belt_charm_slots
    from poe2_engine.lifecycle_curve import UNIFIED_LIFECYCLE_CHECKPOINTS
    from poe2_engine.pob_runtime import BuildStats, EvaluationResult
    from poe2_engine.sim import TIER_SIM_BENCHMARKS
    from poe2_engine.site_exporter import _parse_item_summary
    from poe2_engine.synergy import is_one_button_skill
    from poe2_engine.verifier import witness_earned_config

    gd = load_game_data(CACHE_DIR, auto_extract=False)
    econ = load_economy_snapshot(allow_network=False, cache_dir=CACHE_DIR)

    # 1. Dark Effigy is mandatory 2-button & cannot self-bootstrap conditionEnemyPoisoned without an active Chaos DoT opener
    de_gem = gd.find_gem("Dark Effigy")
    ok_de, _ = is_one_button_skill(de_gem)
    assert not ok_de
    w_de, _ = witness_earned_config(
        {},
        de_gem,
        spirit_gems=[],
        utility_groups=[],
        stats=BuildStats.from_dict({"effectiveDPS": 50_000.0, "poisonDPS": 1_200.0}),
        one_button=False,
        game_data=gd,
    )
    assert not w_de.get("conditionEnemyPoisoned")

    # 2. Zenith II never discounts channelling/sustained skills (Soul Extraction) to 0.45/s and never grants FullMana on MoM
    se_gem = gd.find_gem("Soul Extraction")
    zen2 = gd.find_gem("Zenith II")
    w_se, _ = witness_earned_config(
        {},
        se_gem,
        spirit_gems=[],
        utility_groups=[],
        stats=BuildStats.from_dict({
            "effectiveDPS": 50_000.0, "totalDotDPS": 40_000.0,
            "mana": 2000.0, "manaUnreserved": 2000.0, "manaRegen": 35.0, "manaCost": 45.0, "speed": 4.0,
        }),
        supports=[zen2],
        game_data=gd,
    )
    assert not w_se.get("conditionFullMana")

    arc_gem = gd.find_gem("Arc")
    w_mom, _ = witness_earned_config(
        {},
        arc_gem,
        spirit_gems=[],
        utility_groups=[],
        stats=BuildStats.from_dict({
            "mana": 3000.0, "manaUnreserved": 3000.0, "manaRegen": 600.0,
            "manaCost": 40.0, "speed": 2.0, "mindOverMatterPct": 100.0,
        }),
        supports=[zen2],
        game_data=gd,
    )
    assert not w_mom.get("conditionFullMana")

    # 3. Chaos Inoculation + Heavy Buffer (ES bypass -> PhysMaxHit < 250) rejected by scorer
    ev_ci_bypass = EvaluationResult(
        ok=True, character_level=94, class_name="Shadow", ascendancy_name="Assassin",
        main_skill_name="Poison Trap", used_passives=100, used_ascendancy=8,
        stats=BuildStats.from_dict({
            "effectiveDPS": 400_000.0, "life": 1.0, "energyShield": 10_000.0,
            "physMaxHit": 20.0, "minEleMaxHit": 20.0, "chaosMaxHit": 1e9, "totalEHP": 54.0,
            "chaosImmune": True, "fireRes": 75.0, "coldRes": 75.0, "lightningRes": 75.0, "chaosRes": 100.0,
        }),
    )
    sc_bypass = score_evaluation(ev_ci_bypass, BUDGET_TIERS["endgame"], gd.find_gem("Poison Trap"), estimated_divines=10.0)
    assert not sc_bypass.feasible
    assert any("es-bypass" in v.lower() or "phys max hit" in v.lower() for v in sc_bypass.violations)

    # 4. Belt Charm Slots cap & Selected Variant filtering (Ingenuity)
    ing_raw = (
        "Rarity: UNIQUE\nIngenuity\nUtility Belt\nSelected Variant: 2\n"
        "Charm Slots: 2\nImplicits: 1\n20% increased Charm Charges gained\n"
        "{variant:1}(40-80)% increased bonuses gained from Equipped Rings\n"
        "{variant:2}(20-30)% increased bonuses gained from Equipped Rings"
    )
    assert resolve_belt_charm_slots(ing_raw) == 2
    parsed_ing = _parse_item_summary(ing_raw, "Belt")
    assert all("40-80" not in m for m in parsed_ing["mods"])
    assert any("20-30" in m for m in parsed_ing["mods"])
    capped = cap_charms_to_belt([
        {"slot": "Belt", "raw": ing_raw},
        {"slot": "Charm 1", "raw": "Charm A"},
        {"slot": "Charm 2", "raw": "Charm B"},
        {"slot": "Charm 3", "raw": "Charm C"},
    ])
    assert [it["slot"] for it in capped] == ["Belt", "Charm 1", "Charm 2", "Charm 3"]
    # Before the Act 2 quest the belt's own slots are all there is.
    assert [it["slot"] for it in cap_charms_to_belt(capped, level=20)] == ["Belt", "Charm 1", "Charm 2"]
    one = [{"slot": "Belt", "raw": ing_raw.replace("Charm Slots: 2", "Charm Slots: 1")}, *capped[1:]]
    assert [it["slot"] for it in cap_charms_to_belt(one)] == ["Belt", "Charm 1", "Charm 2"]

    # 5. Unified 9-stage Act 1-6 + Endgame lifecycle checkpoints, tier-matched sim benchmarks, Set-2 Clear XML parity, & innate wand spell parity
    assert len(UNIFIED_LIFECYCLE_CHECKPOINTS) == 9
    assert TIER_SIM_BENCHMARKS["starter"] == ("map_boss_t10", "waystone_t10")
    # Mid fights the same ladder as endgame, with a lower minimum.
    assert TIER_SIM_BENCHMARKS["mid_game"] == ("pinnacle_boss", "waystone_t15_juiced")
    assert TIER_SIM_BENCHMARKS["endgame"] == ("pinnacle_boss", "waystone_t15_juiced")

    cls_s = gd.find_class("Sorceress")
    asc_c = gd.find_ascendancy(cls_s, "Chronomancer")
    fb_gem = gd.find_gem("Flameblast")
    fb_gear = synthesize_gear_plan(gd, fb_gem, tier_name="endgame", char_level=94, economy=econ)
    spec_fb = _build_spec_dict(
        cls_s, asc_c, 94, fb_gem, [], [], fb_gear, [cls_s.start_node_id], {},
        20, 20, {}, game_data=gd, clear_skill="Fireball", one_button=False,
    )
    skill_leads = [grp["gems"][0]["name"] for grp in spec_fb["skills"] if grp.get("gems")]
    assert "Fireball" in skill_leads
    w1_fb = next((str(it["raw"]).lower() for it in fb_gear.items if it.get("slot") == "Weapon 1"), "")
    if "chiming staff" not in w1_fb:
        assert "Sigil of Power" not in skill_leads

    fb_entry = ArchiveEntry.from_dict({
        "archetype_key": "Chronomancer::Flameblast",
        "behavior_cell": "boss_fast|map_mid|tank_mid",
        "budget_tier": "endgame",
        "class_id": cls_s.id,
        "class_name": cls_s.name,
        "ascendancy_id": asc_c.id,
        "ascendancy_name": asc_c.name,
        "main_skill": "Flameblast",
        "defense_profile": "es_hybrid",
        "offense_profile": "hit_crit",
        "supports": ["Controlled Destruction", "Concentrated Area"],
        "spirit_gems": ["Blasphemy"],
        "main_nodes": [cls_s.start_node_id],
        "ascendancy_nodes": [],
        "attribute_choices": {},
        "character_level": 95,
        "effective_dps": 300_000.0,
        "total_ehp": 35_000.0,
        "pob_score": 78.0,
        "sim_combined": 78.0,
        "sim_bosser": 80.0,
        "sim_mapper": 75.0,
        "sim_tank": 78.0,
        "fitness": 78.0,
        "maps_per_hour": 18.0,
        "map_survival_rate": 1.0,
        "pinnacle_kill_rate": 1.0,
        "pinnacle_ttk": 9.0,
        "mana_uptime": 1.0,
        "estimated_divines": 15.0,
    })
    # Include a late-unlock curse inside Blasphemy to verify Stage 1-2 omit empty Blasphemy
    fb_ui_skills = [
        {"role": "main", "gems": [{"n": "Flameblast", "l": 20, "q": 20}, {"n": "Controlled Destruction", "l": 1, "q": 0}]},
        {"role": "spirit", "gems": [{"n": "Blasphemy", "l": 20, "q": 20}, {"n": "Despair", "l": 20, "q": 20}, {"n": "Focused Curse", "l": 1, "q": 0}]},
    ]
    fb_stages = _build_leveling_roadmap(gd, cls_s, asc_c, fb_gem, fb_entry, "endgame", fb_ui_skills, [], econ=econ)
    assert len(fb_stages) == 9
    for stg in fb_stages[:2]:
        w1_s = next((it for it in stg["gearSlots"] if it["slot"] == "Weapon 1"), {})
        w1_mods_s = " ".join(w1_s.get("mods") or ())
        for grp in stg["skillGroups"]:
            if grp["name"] in ("Firebolt", "Freezing Shards", "Lightning Bolt", "Chaos Bolt") and "Grants Skill:" in w1_mods_s:
                assert grp["name"] in w1_mods_s
            if grp["name"] == "Blasphemy":
                assert any(not gd.gems_by_name[sn].is_support for sn in grp["supports"] if sn in gd.gems_by_name)


def test_multi_count_and_spirit_node_impacts_accuracy() -> None:
    """Regression test for multi-count skills (9x Summon Spectre) + item-granted Spirit in ENGINE_SCORE_NODES."""
    import math
    import networkx as nx

    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict
    from poe2_engine.pob_runtime import PoBWorker

    gd = load_game_data(CACHE_DIR, auto_extract=False)
    econ = load_economy_snapshot(allow_network=False, cache_dir=CACHE_DIR)
    druid = gd.find_class("Druid")
    shaman = gd.find_ascendancy(druid, "Shaman")
    spec_gem = gd.find_gem("Summon Spectre")
    gear = synthesize_gear_plan(
        gd,
        spec_gem,
        tier_name="endgame",
        char_level=95,
        economy=econ,
        ascendancy_name="Shaman",
        defense_profile_override="es_hybrid",
    )

    mom_nid = next(
        int(nid)
        for nid, nd in gd.nodes.items()
        if nd.get("isKeystone") and str(nd.get("name", "")).strip() == "Mind Over Matter"
    )
    shaman_by_name = {
        str(nd.get("name", "")).strip(): int(nid)
        for nid, nd in gd.nodes.items()
        if str(nd.get("ascendancyName", "")) == "Shaman" and nd.get("name")
    }
    asc_start = next(
        int(nid)
        for nid, nd in gd.nodes.items()
        if str(nd.get("ascendancyName", "")) == "Shaman" and nd.get("isAscendancyStart")
    )
    asc_g = gd.ascendancy_graphs["Shaman"]
    alloc_nodes: set[int] = set(nx.shortest_path(gd.main_graph, druid.start_node_id, mom_nid)) - {druid.start_node_id}
    for asc_nm in ("Sacred Flow", "Wisdom of the Maji", "Reactive Growth"):
        if asc_nm in shaman_by_name:
            alloc_nodes |= set(nx.shortest_path(asc_g, asc_start, shaman_by_name[asc_nm])) - {asc_start}

    sups = gd.get_compatible_supports(spec_gem, limit=4)[:4]
    spec = _build_spec_dict(
        druid,
        shaman,
        95,
        spec_gem,
        sups,
        [],
        gear,
        sorted(alloc_nodes),
        {},
        20,
        20,
        dict(HONEST_BOSS_CONFIG),
        game_data=gd,
        main_count=9,
    )

    w = PoBWorker()
    try:
        ev = w.evaluate_spec(spec)
        assert ev.ok
        res = w.score_passive_nodes(
            node_ids=sorted(alloc_nodes),
            include_allocated=True,
            include_keystones=True,
            fast=False,
        )
    finally:
        w.close()

    assert res.get("ok")
    scores = res["scores"]

    def _imp(nid: int) -> tuple[float, float, int]:
        vec = scores[str(nid)]
        dps_p = round((math.exp(float(vec[0] or 0.0)) - 1.0) * 100.0, 1)
        ehp_p = round((math.exp(float(vec[1] or 0.0)) - 1.0) * 100.0, 1)
        sp_d = int(round(float(vec[4] or 0.0)))
        return dps_p, ehp_p, sp_d

    mom_dps, mom_ehp, mom_sp = _imp(mom_nid)
    assert abs(mom_dps) < 1.0, f"Mind Over Matter falsely reported {mom_dps}% DPS (9x Spectre FullDPS mismatch)"
    assert mom_ehp > 5.0
    assert mom_sp == 0, f"Mind Over Matter falsely reported {mom_sp:+d} Spirit (dropped item Spirit)"

    if "Sacred Flow" in shaman_by_name:
        sf_dps, _sf_ehp, sf_sp = _imp(shaman_by_name["Sacred Flow"])
        assert abs(sf_dps) < 1.0, f"Sacred Flow falsely reported {sf_dps}% DPS"
        assert 0 <= sf_sp <= 160 and sf_sp != 295, f"Sacred Flow reported unexpected {sf_sp:+d} Spirit"

    for non_sp_asc in ("Wisdom of the Maji", "Reactive Growth"):
        if non_sp_asc in shaman_by_name:
            a_dps, _a_ehp, a_sp = _imp(shaman_by_name[non_sp_asc])
            assert a_dps < 50.0, f"{non_sp_asc} falsely reported {a_dps}% DPS"
            assert a_sp == 0, f"{non_sp_asc} falsely reported {a_sp:+d} Spirit"


def test_v201_runic_ward_fuel_and_statset_witness_gates() -> None:
    """Verify Runic Ward resource gates, Incinerate Fuel 1-button/duty-cycle gates, and Viper's Bite statSet witness gates."""
    from dataclasses import replace

    import pytest

    from poe2_engine.combat_mechanics import BURN_FULL, compounding_burn
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.data_extractor import (
        is_unmodeled_dead_support,
        requires_mana_fuel_spending,
        requires_runic_ward_pool,
    )
    from poe2_engine.optimizer import _default_stat_set_for_gem, is_viable_main_skill
    from poe2_engine.pob_runtime import BuildStats, GroupWitness
    from poe2_engine.rotation_optimizer import (
        SUSTAINED_BOSS_HORIZON_SECONDS, WEAPON_OR_SKILL_SWAP_SECONDS, evaluate_paid_boss_cycle,
    )
    from poe2_engine.synergy import is_one_button_skill

    gd = load_game_data(CACHE_DIR, auto_extract=False)

    # 1. Runic Ward spenders & cost-adding supports are gated on 0-Ward builds; generators & non-Runic Wards are allowed
    for rw_name in ("Scouring Flame", "Runic Infusion", "Olroth's Hubris", "Conductive Runes", "Bitter Dead"):
        if rw_name in gd.gems_by_name:
            g_rw = gd.gems_by_name[rw_name]
            assert requires_runic_ward_pool(g_rw), f"{rw_name} must require Runic Ward pool"
            if not g_rw.is_support:
                is_gr = g_rw.tier == 0
                assert not is_viable_main_skill(g_rw, granted=is_gr, allow_runic_ward=False)
                assert is_viable_main_skill(g_rw, granted=is_gr, allow_runic_ward=True)
    for ok_name in ("Animus Exchange", "Iron Ward", "Sorcery Ward", "Flameblast"):
        if ok_name in gd.gems_by_name:
            assert not requires_runic_ward_pool(gd.gems_by_name[ok_name])

    # 2. Scouring Flame & Burgeon I/II are excluded from 0-Ward get_compatible_supports
    inc_gem = gd.find_gem("Incinerate")
    comp_sups = {s.name for s in gd.get_compatible_supports(inc_gem, allow_runic_ward=False)}
    assert "Scouring Flame" not in comp_sups
    assert "Burgeon I" not in comp_sups and "Burgeon II" not in comp_sups
    if "Burgeon II" in gd.gems_by_name:
        assert is_unmodeled_dead_support(gd.gems_by_name["Burgeon II"])

    # 3. Incinerate requires Mana-to-Fuel spending: excluded from 1-Button mode and discounted by Fuel refill cycle
    assert requires_mana_fuel_spending(inc_gem)
    ok_1b_inc, reason_inc = is_one_button_skill(inc_gem)
    assert not ok_1b_inc and "fuel" in reason_inc.lower()
    assert _default_stat_set_for_gem(inc_gem, "ignite", has_infusion=False) == 1
    assert _default_stat_set_for_gem(inc_gem, "ignite", has_infusion=True) == 1  # no verified Fire Infusion supply

    st_inc = BuildStats.from_dict({"effectiveDPS": 4_000_000.0, "totalDotDPS": 4_000_000.0, "igniteDPS": 4_000_000.0, "speed": 5.0,
                                   "mana": 1000.0, "manaRegen": 90.0})
    gw_inc = [
        GroupWitness(index=1, label="Main Skill", gem_name="Incinerate", gems=["Incinerate"], speed=5.0,
                     mana_fuel=2.0, ignite_duration=3.6, flammability=10.0),
        GroupWitness(index=2, label="Exposure (Flame Wall)", gem_name="Flame Wall", gems=["Flame Wall"], speed=1.4, mana_cost=65.0),
    ]
    paid_inc = evaluate_paid_boss_cycle(inc_gem, [], st_inc, gw_inc, game_data=gd, one_button=False)
    burn = compounding_burn(st_inc, gw_inc, SUSTAINED_BOSS_HORIZON_SECONDS, WEAPON_OR_SKILL_SWAP_SECONDS)
    assert 0 < paid_inc.duty_cycle_mult == pytest.approx(burn.mean / BURN_FULL, abs=1e-3)
    gw_inc[1] = replace(gw_inc[1], mana_cost=300.0)  # a costly spell fills the tank in fewer casts
    costly = evaluate_paid_boss_cycle(inc_gem, [], st_inc, gw_inc, game_data=gd, one_button=False)
    assert 0.20 <= costly.duty_cycle_mult <= 0.70 and costly.duty_cycle_mult > paid_inc.duty_cycle_mult

    # 4. Viper's Bite defaults to statSet=1 (Strike) unless conditionEnemyPoisoned is earned, and applies Serpent duty cycle
    vb_gem = gd.find_gem("Viper's Bite")
    assert _default_stat_set_for_gem(vb_gem, "poison", has_poison_enabler=False) == 1
    assert _default_stat_set_for_gem(vb_gem, "poison", has_poison_enabler=True) == 2
    st_vb = BuildStats.from_dict({"effectiveDPS": 5_000_000.0, "totalDPS": 150_000.0, "poisonDPS": 4_850_000.0, "speed": 2.4})
    paid_vb = evaluate_paid_boss_cycle(vb_gem, [], st_vb, [], game_data=gd, one_button=True)
    assert 0.24 <= paid_vb.duty_cycle_mult <= 0.60


def test_v202_gas_cloud_detonators_and_spectre_act_spawn_gates() -> None:
    """Verify PoE2 1.0 [Detonator] tag integrity (Issue #11) and Spectre/Beast campaign Act spawn gating."""
    from poe2_engine.optimizer import _pick_utility_skill_groups
    from poe2_engine.synergy import get_synergy_graph

    gd = load_game_data(CACHE_DIR, auto_extract=True)

    # 1. Flame Wall lacks [Detonator] in PoE2 1.0; Skeletal Sniper, Gas Arrow, and Gas Grenade must pair with real [Detonator] skills
    fw = gd.find_gem("Flame Wall")
    assert "detonator" not in {t.lower() for t in fw.tags}

    sniper = gd.find_gem("Skeletal Sniper")
    detonators = {weapon: [g["gems"][0]["name"] for g in _pick_utility_skill_groups(
        gd, sniper, gem_level=20, gem_quality=20, ascendancy_name="Lich", weapon_type=weapon,
    ) if str(g.get("label", "")).startswith("Detonator (")] for weapon in ("Sceptre", "Talisman")}
    assert detonators == {"Sceptre": [], "Talisman": ["Rolling Magma"]}, "a Detonator must work with the weapon"

    sg = get_synergy_graph(gd)
    for gas_skill in ("Gas Arrow", "Gas Grenade"):
        cp = sg.resolve_combo_partner(gd.find_gem(gas_skill), one_button=False)
        assert cp is not None
        assert cp.partner_skill != "Flame Wall"
        assert "detonator" in {t.lower() for t in gd.gems_by_name[cp.partner_skill].tags}

    # 2. Zealous Excavator (The Excavation, Act 4 Lv 52) & Nymph Wasp (Arastas, Act 4 Lv 52) must not unlock in Act 2/3
    spec_gem = gd.find_gem("Summon Spectre")
    zealous = gd.resolve_captured_minion(skill_minion_name="Zealous Excavator", kind="spectre")
    assert zealous is not None
    assert zealous.min_spawn_act == 4
    assert zealous.min_spawn_level == 52
    assert "Act 4" in zealous.min_spawn_zone
    assert not gd.is_skill_unlocked(spec_gem, 26, skill_minion_id=zealous.id, skill_minion_name=zealous.name)
    assert not gd.is_skill_unlocked(spec_gem, 41, skill_minion_id=zealous.id, skill_minion_name=zealous.name)
    assert gd.is_skill_unlocked(spec_gem, 52, skill_minion_id=zealous.id, skill_minion_name=zealous.name)

    comp_gem = gd.find_gem("Tamed Companion")
    wasp = gd.resolve_captured_minion(skill_minion_name="Nymph Wasp", kind="beast")
    assert wasp is not None
    assert wasp.min_spawn_act == 4
    assert wasp.min_spawn_level == 52
    assert not gd.is_skill_unlocked(comp_gem, 26, skill_minion_id=wasp.id, skill_minion_name=wasp.name)
    assert gd.is_skill_unlocked(comp_gem, 52, skill_minion_id=wasp.id, skill_minion_name=wasp.name)


def test_v211_weapon_set_trunk_invariance_and_progressive_ramping() -> None:
    """Verify Weapon Set trunk invariance (no defenses/resists/jewels/keystones/minion-life), Set-2 skill bindings, and Act 1-6 stage ramping."""
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict, _pick_utility_skill_groups
    from poe2_engine.pob_runtime import PoBWorker
    from poe2_engine.site_exporter import _slice_stage_weapon_sets
    from poe2_engine.tree_optimizer import (
        is_trunk_protected_node,
        max_weapon_set_points_for_level,
        sanitize_ci_es_bypass_nodes,
    )

    gd = load_game_data(CACHE_DIR, auto_extract=False)

    # 1. Trunk protection classifier: defenses, resists, minion life, jewel sockets, keystones, and WS1 attributes are protected;
    #    penetration, armour break, curse magnitude, and warcry potency are allowed.
    assert is_trunk_protected_node({"name": "Jewel Socket", "isJewelSocket": True, "stats": []})
    assert is_trunk_protected_node({"name": "Outer Cluster", "containJewelSocket": True, "stats": ["12% increased Damage"]})
    assert is_trunk_protected_node({"name": "Spiral into Depression", "isNotable": True, "stats": ["25% increased Armour", "25% increased maximum Energy Shield"]})
    assert is_trunk_protected_node({"name": "Dependable Ward", "isNotable": True, "stats": ["+8% to Chaos Resistance"]})
    assert is_trunk_protected_node({"name": "Minion Life", "stats": ["Minions have 12% increased maximum Life"]})
    assert is_trunk_protected_node({"name": "Attr", "isAttribute": True, "stats": ["+5 to any Attribute"]}, allow_attribute_bridge=False)
    assert not is_trunk_protected_node({"name": "Attr", "isAttribute": True, "stats": ["+5 to any Attribute"]}, allow_attribute_bridge=True)
    assert not is_trunk_protected_node({"name": "Lingering Whispers", "isNotable": True, "stats": ["40% increased Curse Duration", "10% increased Curse Magnitudes"]})
    assert not is_trunk_protected_node({"name": "Electric Amplification", "isNotable": True, "stats": ["Damage Penetrates 18% Lightning Resistance"]})
    assert not is_trunk_protected_node({"name": "Shattering Blow", "isNotable": True, "stats": ["30% increased Armour Break"]})

    # 2. Progressive Book of Specialisation caps + Witchhunter Weapon Master (8272) & Master at Arms Manifold Master (50042)
    assert max_weapon_set_points_for_level(15) == 4
    assert max_weapon_set_points_for_level(31) == 8
    assert max_weapon_set_points_for_level(45) == 12
    assert max_weapon_set_points_for_level(64) == 24
    assert max_weapon_set_points_for_level(95, [8272]) == 124
    assert max_weapon_set_points_for_level(95, [50042]) == 30

    # 3. Cross-set PoB2 binding: _build_spec_dict assigns set1=True/set2=False on Main Skill and set1=False/set2=True on Curse,
    #    and clears WS2 completely on one_button builds!
    import networkx as nx

    witch = gd.find_class("Witch")
    lich = gd.find_ascendancy(witch, "Lich")
    fb = gd.find_gem("Flameblast")
    gear = synthesize_gear_plan(gd, fb, tier_name="endgame", char_level=95, ascendancy_name="Lich")
    sups = gd.get_compatible_supports(fb, limit=5)[:5]
    ut = _pick_utility_skill_groups(gd, fb, 20, 20, ascendancy_name="Lich")
    path_curse = nx.shortest_path(gd.main_graph, witch.start_node_id, 16499)[1:]

    spec_1b = _build_spec_dict(
        witch, lich, 95, fb, sups, [], gear, path_curse, {}, 20, 20, dict(HONEST_BOSS_CONFIG),
        weapon_sets={str(n): 2 for n in path_curse}, active_weapon_set=1, utility_groups=[], game_data=gd, one_button=True,
    )
    assert "weaponSets" not in spec_1b

    spec_2b = _build_spec_dict(
        witch, lich, 95, fb, sups, [], gear, path_curse, {}, 20, 20, dict(HONEST_BOSS_CONFIG),
        weapon_sets={str(n): 2 for n in path_curse}, active_weapon_set=1, utility_groups=ut, game_data=gd, one_button=False,
    )
    assert spec_2b.get("weaponSets")
    assert spec_2b["skills"][0]["set1"] is True and spec_2b["skills"][0]["set2"] is False
    assert any(g.get("set1") is False and g.get("set2") is True for g in spec_2b["skills"][1:])

    w = PoBWorker()
    try:
        ev_bound = w.evaluate_spec(spec_2b)
        # Upstream PoB2 PR #2861 fixed Flameblast 10-stage release hit rate (~41k combined DPS on 0 offense passives)
        assert ev_bound.ok and ev_bound.stats.effective_dps > 25_000
    finally:
        w.close()


def test_v212_suicide_spectres_and_orphaned_geometry_payloads_rejected() -> None:
    """Reject suicide/self-destruct Spectres (Zealous Excavator), unbindable 0-zone ghosts, and orphaned GS* child payloads."""
    from poe2_engine.data_extractor import is_unviable_sustained_captured_minion, load_game_data
    from poe2_engine.optimizer import candidate_captured_minions
    from poe2_engine.pob_runtime import PoBWorker

    gd = load_game_data(CACHE_DIR, auto_extract=False)
    spec_gem = gd.find_gem("Summon Spectre")
    cands = candidate_captured_minions(gd, spec_gem, ascendancy_name="Lich", max_candidates=0, dedup_by_name=False)
    cand_ids = {c.id for c in cands}
    cand_names = {c.name for c in cands}

    # 1. Self-destruct / volatile / orphaned-banner / 0-spawn traps are strictly excluded
    assert "Zealous Excavator" not in cand_names
    assert "Volatile Boar" not in cand_names
    assert "Crawler Sentinel" not in cand_names
    assert "Vaal Embalmed Bearer" not in cand_names
    assert all(not is_unviable_sustained_captured_minion(c) and c.min_spawn_level > 0 for c in cands)

    # 2. Real bindable sustained Spectres remain available
    for real_name in ("Cultist Witch", "Vaal Guard", "Powered Zealot", "Undertaker", "Frost Wraith"):
        assert real_name in cand_names, f"Expected sustained Spectre {real_name} in candidates!"

    # 3. Lua bridge ENGINE_RANK_CAPTURED_MINIONS & resolveAutoBestMinionSkill reject ExcavatorOrb and orphaned GS* child payloads
    w = PoBWorker()
    try:
        w.evaluate_spec({
            "className": "Witch",
            "ascendancyName": "Lich",
            "characterLevel": 92,
            "nodes": [],
            "mainSocketGroup": 1,
            "skills": [{
                "label": "Spectre",
                "enabled": True,
                "gems": [{"id": spec_gem.id, "name": "Summon Spectre", "level": 20, "quality": 20, "skillMinion": cands[0].id}],
            }],
            "items": [{"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Sceptre\nRattling Sceptre\n60% increased Spirit\n"}],
            "config": {},
        })
        probe_ids = [
            "Metadata/Monsters/TwilightOrder/TwilightOrderExcavators/Orb/ExcavatorOrb",
            "Metadata/Monsters/PlagueNymph/TwilightOrderPlagueNymph",
            "Metadata/Monsters/VaalMonsters/Zealots/VaalZealotSpearLightning",
            "Metadata/Monsters/CrazedCannibalPicts/PictFemaleStaff",
        ]
        res = w.rank_captured_minions(probe_ids, is_beast=False, strip_supports=True)
        ranked_by_id = {r["id"]: r for r in (res.get("ranked") or [])}
        assert "Metadata/Monsters/TwilightOrder/TwilightOrderExcavators/Orb/ExcavatorOrb" not in ranked_by_id
        # Nymph Wasp must not evaluate orphaned cd=nil 'Laser' (GSTwilightOrderPlagueNymphLaser); Powered Zealot must not pick 'Lightning Blast'
        nymph_row = ranked_by_id.get("Metadata/Monsters/PlagueNymph/TwilightOrderPlagueNymph")
        if nymph_row is not None:
            assert nymph_row.get("subSkillName") != "Laser"
        zealot_row = ranked_by_id.get("Metadata/Monsters/VaalMonsters/Zealots/VaalZealotSpearLightning")
        assert zealot_row is not None and zealot_row.get("subSkillName") != "Lightning Blast"
    finally:
        w.close()


def test_v212_hardcore_viability_and_fast_es_map_survival() -> None:
    """Enforce strict zero-death Hardcore floors and prevent +40% Move Speed boots from zeroing ES map survival."""
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.lifecycle_curve import is_hardcore_viable_stats
    from poe2_engine.pob_runtime import BuildStats
    from poe2_engine.sim import simulate_map_run

    # 1. Reject 67%/80% map survival, low Phys/Ele/Chaos Max Hit, or small raw Life+ES pools in Hardcore
    base_hc = {
        "dps": 320_000.0,
        "ehp": 62_000.0,
        "physMaxHit": 14_500.0,
        "eleMaxHit": 42_000.0,
        "chaosMaxHit": 24_000.0,
        "life": 2_400.0,
        "es": 4_800.0,
        "fireRes": 75.0,
        "coldRes": 75.0,
        "lightningRes": 75.0,
        "chaosRes": 75.0,
        "lifeRegen": 120.0,
        "bossKillPct": 100.0,
        "mapSurvivalPct": 100.0,
        "oneShotDeaths": 0,
        "hcStressPassed": True,
        "allHcScenariosPassed": True,
    }
    assert is_hardcore_viable_stats(base_hc, stage="endgame") is True
    # Stress and scenario results are mandatory evidence. Absent is not a pass.
    for required in ("hcStressPassed", "allHcScenariosPassed", "fireRes", "physMaxHit", "eleMaxHit"):
        assert is_hardcore_viable_stats({k: v for k, v in base_hc.items() if k != required}, stage="endgame") is False
    assert is_hardcore_viable_stats({**base_hc, "mapSurvivalPct": 80.0}, stage="endgame") is False
    assert is_hardcore_viable_stats({**base_hc, "oneShotDeaths": 1}, stage="endgame") is False
    assert is_hardcore_viable_stats({**base_hc, "physMaxHit": 5_000.0}, stage="endgame") is False
    assert is_hardcore_viable_stats({**base_hc, "ehp": 29_500.0}, stage="endgame") is False
    assert is_hardcore_viable_stats({**base_hc, "chaosRes": 35.0}, stage="endgame") is False
    assert is_hardcore_viable_stats({**base_hc, "life": 1.0, "es": 8_500.0, "chaosRes": 0.0}, stage="endgame") is True
    assert is_hardcore_viable_stats(
        {"viable": True, "dps": 45_000.0, "ehp": 24_000.0, "physMaxHit": 6_500.0, "eleMaxHit": 20_000.0, "bossKillPct": 100.0, "mapSurvivalPct": 0.0, "oneShotDeaths": 0},
        stage="starter",
    ) is False

    # 2. Fast (+41% Move Speed) high-ES/CI ranged builds must not drop to 0% T15 survival from step_travel < 2.0s
    gd = load_game_data(CACHE_DIR, auto_extract=False)
    bl_gem = gd.find_gem("Ball Lightning")
    es_stats = BuildStats(
        effective_dps=1_350_000.0,
        total_dps=1_350_000.0,
        combined_dps=1_350_000.0,
        full_dps=1_350_000.0,
        total_dot_dps=0.0,
        average_damage=640_000.0,
        speed=2.1,
        crit_chance=20.6,
        crit_multiplier=3.68,
        hit_chance=100.0,
        mana_cost=48.0,
        life=2_332.0,
        energy_shield=11_980.0,
        mana=1_800.0,
        mana_unreserved=1_800.0,
        spirit=220.0,
        spirit_unreserved=9.0,
        total_ehp=30_525.0,
        phys_max_hit=14_312.0,
        fire_max_hit=51_114.0,
        cold_max_hit=51_114.0,
        lightning_max_hit=51_114.0,
        chaos_max_hit=33_288.0,
        min_ele_max_hit=51_114.0,
        fire_res=75.0,
        cold_res=75.0,
        lightning_res=75.0,
        chaos_res=75.0,
        armour=0.0,
        evasion=12_500.0,
        block_chance=0.0,
        life_regen=0.0,
        mana_regen=315.0,
        move_speed_mod=1.41,
        str_val=100.0,
        dex_val=160.0,
        int_val=240.0,
        req_str=50.0,
        req_dex=120.0,
        req_int=205.0,
        es_recharge_rate=3_900.0,
        es_recharge_delay=4.0,
        evade_chance=66.0,
        deflect_chance=70.0,
        deflect_effect=40.0,
        active_buffs=["Convalescence"],
    )
    rep = simulate_map_run(es_stats, main_gem=bl_gem, profile="waystone_t15_juiced", runs=6, playstyle="balanced")
    assert rep.survival_rate == 1.0 and rep.maps_per_hour >= 15.0

    # 3. _ev_with_paid_dps must strip can_shotgun so Ethereal Knives is never double-multiplied in sim/scoring
    from poe2_engine.lifecycle_curve import _ev_with_paid_dps
    from poe2_engine.pob_runtime import EvaluationResult
    from poe2_engine.rotation_optimizer import shotgun_overlap_factor
    from poe2_engine.sim import simulate_boss_encounter

    ek_gem = gd.find_gem("Ethereal Knives")
    ov_ek = shotgun_overlap_factor(16.0, can_shotgun=True, spread_std_dev=0.0, target="pinnacle", main_gem=ek_gem)
    assert 3.0 <= ov_ek <= 4.0  # wide backflip fan (sigma=34), never 8.64x (sigma=11)!

    ek_stats = BuildStats(
        **{
            **es_stats.__dict__,
            "effective_dps": 98_235.0,
            "projectile_count": 16.0,
            "can_shotgun": True,
            "spread_std_dev": 0.0,
            "skill_flags": {"merging": True, "projectile": True, "attack": True},
        }
    )
    ev_paid_ek = _ev_with_paid_dps(
        EvaluationResult(
            ok=True,
            character_level=95,
            class_name="Shadow",
            ascendancy_name="Assassin",
            main_skill_name="Ethereal Knives",
            used_passives=118,
            used_ascendancy=8,
            stats=ek_stats,
        ),
        260_057.0,
    )
    assert ev_paid_ek.stats.can_shotgun is False
    assert ev_paid_ek.stats.skill_flags.get("merging") is False
    boss_rep = simulate_boss_encounter(ev_paid_ek.stats, "pinnacle_boss", runs=4, main_gem=ek_gem, playstyle="balanced")
    assert boss_rep.avg_ttk_seconds >= 18.0  # 5.04M HP / 260k DPS + 2.5s phase ~ 22-24s, never 5.0s!


def test_v212_top10_sanity_loopholes_closed() -> None:
    """Verify all 4 Top-10 mechanical loopholes (Archmage/Pyromantic/Zenith, Spell Totem charges, Infusions/Wildsurge, Snap) are closed."""
    from poe2_engine.data_extractor import CACHE_DIR, load_game_data
    from poe2_engine.optimizer import _pick_spirit_gems, _spirit_buff_compatible
    from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle, mana_sustainability_factor
    from poe2_engine.site_exporter import _validate_combo_mechanic
    from poe2_engine.synergy import get_synergy_graph
    from poe2_engine.trainer import resolve_totem_limit
    from poe2_engine.tree_optimizer import _eligible_keystones

    gd = load_game_data(CACHE_DIR)

    # 1. Archmage blocked on Channelling (Flameblast), Totems (Spell Totem), and Pyromantic Pact; Zenith blocked on Totems
    fb_gem = gd.find_gem("Flameblast")
    st_gem = gd.find_gem("Spell Totem")
    cm_gem = gd.find_gem("Comet")
    fs_gem = gd.find_gem("Firestorm")
    sn_gem = gd.find_gem("Snap")

    assert not _spirit_buff_compatible("Archmage", fb_gem)
    assert not _spirit_buff_compatible("Archmage", st_gem)
    assert _spirit_buff_compatible("Archmage", cm_gem, has_infernal_flame=False)
    assert not _spirit_buff_compatible("Archmage", cm_gem, has_infernal_flame=True)

    pyro_sp = [g.name for g in _pick_spirit_gems(gd, fs_gem, max_spirit=240, defense_profile="es_hybrid", has_infernal_flame=True)]
    assert "Archmage" not in pyro_sp and "Mana Remnants" not in pyro_sp

    tot_sups = {g.name.lower() for g in gd.get_compatible_supports(st_gem, limit=40)}
    assert "zenith i" not in tot_sups and "zenith ii" not in tot_sups

    # 2. Wildsurge Incantation excluded on sustained duration storms (Firestorm)
    dummy_st = BuildStats.from_dict({
        "totalDPS": 100_000.0,
        "effectiveDPS": 100_000.0,
        "averageDamage": 50_000.0,
        "speed": 2.0,
        "critChance": 25.0,
        "critMultiplier": 300.0,
        "hitChance": 100.0,
        "manaCost": 60.0,
        "life": 2200.0,
        "energyShield": 4500.0,
        "mana": 1600.0,
        "manaUnreserved": 1600.0,
        "spirit": 220.0,
        "spiritUnreserved": 25.0,
        "totalEHP": 35_000.0,
        "physMaxHit": 10_000.0,
        "fireMaxHit": 28_000.0,
        "coldMaxHit": 28_000.0,
        "lightningMaxHit": 28_000.0,
        "chaosMaxHit": 20_000.0,
        "fireRes": 75.0,
        "coldRes": 75.0,
        "lightningRes": 75.0,
        "chaosRes": 65.0,
        "lifeRegen": 80.0,
        "manaRegen": 220.0,
        "activeTotemLimit": 4.0,
        "hasInfernalFlame": True,
    })
    dummy_ev = EvaluationResult(
        ok=True,
        character_level=95,
        class_name="Witch",
        ascendancy_name="Infernalist",
        main_skill_name="Firestorm",
        used_passives=118,
        used_ascendancy=8,
        stats=dummy_st,
    )
    allowed_fs = _eligible_keystones(fs_gem, "es_hybrid", dummy_ev, offense_profile="hit_crit")
    assert "Wildsurge Incantation" not in allowed_fs

    # Pyromantic Pact self-burn throttles unsustainable Archmage-scale Flame spend rates
    eta_high, _ = mana_sustainability_factor(320.0, 2.5, dummy_st)
    assert eta_high < 0.70

    # 3. Spell Totem capped to 1 active totem with Lingering Illusion alone; item and gem names alone do not prove charge supply
    li_gem = gd.find_gem("Lingering Illusion")
    assert resolve_totem_limit(gd, st_gem, dummy_st, [], [li_gem], []) == 1
    assert resolve_totem_limit(
        gd, st_gem, dummy_st, [], [li_gem], [], items=[{"slot": "Body Armour", "raw": "Voll's Protector\nIron Cuirass"}]
    ) == 1

    # 4. Per-cast Fire-Infused Comet blends infused + uninfused damage by Living Bomb supply rate
    comet_st = BuildStats(**{**dummy_st.__dict__, "effective_dps": 3_000_000.0, "speed": 0.85, "has_infernal_flame": False})
    lb_gw = GroupWitness(index=2, label="Combo (Living Bomb [fire_infusion])", gem_name="Living Bomb", speed=1.1)
    infused, plain = (evaluate_paid_boss_cycle(
        cm_gem, [], comet_st, [GroupWitness(index=1, label="Main", gem_name="Comet", speed=0.85, stat_set=part), lb_gw],
        game_data=gd, one_button=False).realized_paid_dps for part in (2, 1))
    assert infused < 2_350_000.0
    assert infused < plain < 3_000_000.0, "the uninfused part already has the lower price"

    # 5. Snap consumes Freeze/Shock/Ignite throttled by Ball Lightning's actual 16.5% Shock application rate, labeled [shock]
    sg = get_synergy_graph(gd)
    assert "shock" in sg.mechanics["Ball Lightning"].produces
    assert "ignite" not in sg.mechanics["Ball Lightning"].produces
    assert {"freeze", "shock", "ignite"} <= set(sg.mechanics["Snap"].consumes)
    assert _validate_combo_mechanic(gd, "Snap", "Ball Lightning", "ignite") == "shock"

    snap_st = BuildStats(
        **{
            **dummy_st.__dict__,
            "effective_dps": 2_090_000.0,
            "speed": 2.61,
            "has_infernal_flame": False,
            "consumes_freeze": True,
            "shock_chance": 0.0,
            "ignite_chance": 0.0,
            "freeze_buildup_avg": 0.0,
        }
    )
    bl_gw = GroupWitness(
        index=2, label="Combo (Ball Lightning [shock])", gem_name="Ball Lightning",
        speed=1.1, shock_chance=16.53, ignite_chance=0.0, freeze_buildup_avg=0.01,
    )
    paid_snap = evaluate_paid_boss_cycle(sn_gem, [], snap_st, [bl_gw], game_data=gd, one_button=False)
    assert paid_snap.realized_paid_dps < 450_000.0

    # 6. Multi-dodge AI loop trap Crag Leaper rejected; Summon Spectre resolves flat Spectre Spirit & recommended non-dodge Spectre
    from poe2_engine.data_extractor import is_unviable_sustained_captured_minion
    from poe2_engine.optimizer import default_captured_minion

    crag_sp = gd.resolve_captured_minion(skill_minion_name="Crag Leaper", kind="spectre")
    assert crag_sp is not None and crag_sp.kind == "spectre" and crag_sp.spectre_reservation == 22.0  # 34 before 1.0.0
    assert is_unviable_sustained_captured_minion(crag_sp)
    def_sp = default_captured_minion(gd, gd.find_gem("Summon Spectre"), "Infernalist")
    assert def_sp is not None and def_sp.recommended and def_sp.life >= 1.0 and not is_unviable_sustained_captured_minion(def_sp)


def test_issue12_leveling_carries_and_streamer_pob_optimizer() -> None:
    import xml.etree.ElementTree as ET
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.leveling import _NON_CARRY_SETUP_SKILLS, _candidate_leveling_skills
    from poe2_engine.lifecycle_curve import UNIFIED_LIFECYCLE_CHECKPOINTS
    from poe2_engine.milp_tree_solver import is_mechanical_qol_notable
    from poe2_engine.optimizer import _build_spec_dict
    from poe2_engine.pob_optimizer import optimize_pob_xml
    from poe2_engine.pob_runtime import PoBWorker

    gd = load_game_data(CACHE_DIR, auto_extract=False)
    econ = load_economy_snapshot(allow_network=False, cache_dir=CACHE_DIR)
    cp1 = UNIFIED_LIFECYCLE_CHECKPOINTS[0]

    # 1. Flameblast Witch/Lich never levels with off-attribute Druid Slam-fissure Volcano; prefers Ember Fusillade / Fireball
    c_fb = [g.name for g in _candidate_leveling_skills(gd, gd.find_class("Witch"), gd.find_gem("Flameblast"), cp1, ascendancy_name="Abyssal Lich")]
    assert "Volcano" not in c_fb
    assert c_fb[0] in ("Ember Fusillade", "Fireball")
    assert all(nm.lower() not in _NON_CARRY_SETUP_SKILLS for nm in c_fb)

    # Comet never levels with cooldown Frost Bomb; Lightning Conduit never levels with Snap; Traps never level with Dagger Viper Strike
    c_cm = [g.name for g in _candidate_leveling_skills(gd, gd.find_class("Sorceress"), gd.find_gem("Comet"), cp1, ascendancy_name="Stormweaver")]
    assert "Frost Bomb" not in c_cm and c_cm[0] in ("Frostbolt", "Ice Nova")
    c_lc = [g.name for g in _candidate_leveling_skills(gd, gd.find_class("Druid"), gd.find_gem("Lightning Conduit"), cp1, ascendancy_name="Shaman")]
    assert "Snap" not in c_lc and c_lc[0] in ("Arc", "Spark")
    c_gs = [g.name for g in _candidate_leveling_skills(gd, gd.find_class("Huntress"), gd.find_gem("Gathering Storm"), cp1, ascendancy_name="Ritualist")]
    assert "Falling Thunder" not in c_gs and "Frozen Locus" not in c_gs and c_gs[0] in ("Tempest Flurry", "Ice Strike")
    c_pt = [g.name for g in _candidate_leveling_skills(gd, gd.find_class("Shadow"), gd.find_gem("Poison Trap"), cp1, ascendancy_name="Saboteur")]
    assert "Viper Strike" not in c_pt and all("Trap" in nm for nm in c_pt)

    # 2. Mechanical/QoL notable recognition
    assert is_mechanical_qol_notable({"isNotable": True, "stats": ["20% increased Cooldown Recovery Rate"]})
    assert is_mechanical_qol_notable({"isNotable": True, "stats": ["12% increased Spirit Reservation Efficiency"]})
    assert not is_mechanical_qol_notable({"isNotable": True, "stats": ["25% increased Spell Damage"]})

    # 3. Streamer PoB2 saved with mainSocketGroup='1' (Conductivity curse -> PoB2 'Punch') auto-switches to 5L Spark in Group 2
    #    and preserves intentional QoL supports (Pierce II, Inspiration) without injecting Concentrated Area or unowned Lineage gems
    cls_s = gd.find_class("Sorceress")
    asc_s = gd.find_ascendancy(cls_s, "Stormweaver")
    spark_g = gd.find_gem("Spark")
    sups_s = [gd.support_gems_by_name[n] for n in ("Pierce II", "Efficiency II", "Controlled Destruction") if n in gd.support_gems_by_name]
    assert len(sups_s) == 3
    gear_s = synthesize_gear_plan(gd, spark_g, tier_name="mid", char_level=85, economy=econ, max_divines=5.0, ascendancy_name=asc_s.name)
    spec_s = _build_spec_dict(
        cls_s, asc_s, 85, spark_g, sups_s, [], gear_s,
        [cls_s.start_node_id], {}, 20, 20, {"enemyLevel": 82, "enemyIsBoss": "Pinnacle"},
        include_exports=True, game_data=gd,
    )
    w = PoBWorker()
    try:
        ev_s = w.evaluate_spec(spec_s)
        assert ev_s.ok and ev_s.pob_xml
        xml_s = ev_s.pob_xml
    finally:
        w.close()

    root_s = ET.fromstring(xml_s)
    skills_el = root_s.find("Skills")
    ss_el = skills_el.find("SkillSet") if skills_el is not None else None
    parent_sk = ss_el if ss_el is not None else skills_el
    cond_g = gd.gems_by_name["Elemental Weakness"]
    curse_grp = ET.Element("Skill", {"enabled": "true", "label": "", "mainActiveSkill": "1"})
    ET.SubElement(curse_grp, "Gem", {"enabled": "true", "level": "20", "quality": "0", "nameSpec": "Elemental Weakness", "gemId": cond_g.id, "skillId": cond_g.granted_effect_id})
    parent_sk.insert(0, curse_grp)
    root_s.find("Build").attrib["mainSocketGroup"] = "1"
    streamer_xml = ET.tostring(root_s, encoding="unicode")

    opt_res = optimize_pob_xml(
        streamer_xml,
        mode="keep_gear",
        optimize_supports=True,
        optimize_tree=False,
        optimize_anoint=False,
        game_data=gd,
        economy=econ,
    )
    assert opt_res["ok"]
    assert opt_res["original"]["main_skill"] == "Spark"
    assert any("Auto-selected primary DPS skill 'Spark'" in n for n in opt_res["notices"])
    final_sups = set(opt_res["optimized"]["supports"])
    assert "Efficiency II" in final_sups and len(final_sups) == 3
    assert not any(s.lower().startswith("concentrated area") for s in final_sups)


def test_channelling_mana_zero_evasion_and_locked_ws2_utility() -> None:
    """Verify channelling ManaPerSecondCost, 0-Evasion Ghost Dance guard, ES trunk protection, and Infernal Cry WS2 classification."""
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.optimizer import SPIRIT_DEFENSIVE_PRIORITIES
    from poe2_engine.pob_runtime import BuildStats, EvaluationResult
    from poe2_engine.scoring import score_evaluation
    from poe2_engine.tree_optimizer import classify_weapon_set2_candidates, is_trunk_protected_node

    gd = load_game_data()

    # 1. Pure-ES defense profiles never recommend Ghost Dance (which recovers 5% of Evasion Rating)
    assert "Ghost Dance" not in SPIRIT_DEFENSIVE_PRIORITIES["es_hybrid"]
    assert "Ghost Dance" not in SPIRIT_DEFENSIVE_PRIORITIES["ci_es"]
    assert "Ghost Dance" in SPIRIT_DEFENSIVE_PRIORITIES["evasion_es"]

    # 2. Channelling skill with ManaCost=0 and ManaPerSecondCost=180 reports real mana drain and triggers deficit violation
    gs_gem = gd.find_gem("Gathering Storm")
    st_chan = BuildStats.from_dict({
        "effectiveDPS": 2_000_000.0,
        "totalDPS": 2_000_000.0,
        "combinedDPS": 2_000_000.0,
        "fullDPS": 2_000_000.0,
        "averageDamage": 1_300_000.0,
        "speed": 1.53,
        "critChance": 50.0,
        "critMultiplier": 4.0,
        "hitChance": 100.0,
        "manaCost": 0.0,
        "manaPerSecondCost": 180.0,
        "life": 2500.0,
        "energyShield": 5000.0,
        "mana": 800.0,
        "manaUnreserved": 800.0,
        "manaRegen": 30.0,
        "spirit": 100.0,
        "spiritUnreserved": 10.0,
        "totalEHP": 25000.0,
        "physMaxHit": 8000.0,
        "fireMaxHit": 25000.0,
        "coldMaxHit": 25000.0,
        "lightningMaxHit": 25000.0,
        "chaosMaxHit": 18000.0,
        "minEleMaxHit": 25000.0,
        "fireRes": 75.0,
        "coldRes": 75.0,
        "lightningRes": 75.0,
        "chaosRes": 75.0,
    })
    assert abs(st_chan.effective_mana_drain_per_sec() - 180.0 * 0.68) < 1e-6
    ev_chan = EvaluationResult(
        ok=True, character_level=95, class_name="Huntress", ascendancy_name="Amazon",
        main_skill_name="Gathering Storm", used_passives=118, used_ascendancy=8, stats=st_chan,
    )
    sc_chan = score_evaluation(ev_chan, BUDGET_TIERS["endgame"], gs_gem, 50.0)
    assert any("Mana Deficit" in v for v in sc_chan.violations)

    # 3. Illuminated Crown ('70% increased Energy Shield from Equipped Helmet') is trunk-protected
    assert is_trunk_protected_node({
        "isNotable": True,
        "name": "Illuminated Crown",
        "stats": ["20% increased Light Radius", "70% increased Energy Shield from Equipped Helmet"],
    })
    # Chaos Inoculation bypass penalty nodes are ALSO trunk-protected ('damage taken'), while enemy ES ignore is NOT
    assert is_trunk_protected_node({
        "isNotable": False,
        "name": "5% bypass",
        "stats": ["5% of Damage taken bypasses Energy Shield"],
    })
    assert not is_trunk_protected_node({
        "isNotable": True,
        "name": "Enemy ES Ignore",
        "stats": ["Hits ignore Enemy Monster Energy Shield"],
    })

    # 4. Infernal Cry (which carries a 'trigger' tag for Combust) and Charged Staff classify as Set-2 utility_snapshot
    skills_mock = [
        {"label": "Main Skill", "enabled": True, "gems": [{"name": "Gathering Storm"}]},
        {"label": "Warcry (Infernal Cry)", "enabled": True, "gems": [{"name": "Infernal Cry"}]},
        {"label": "Buff (Charged Staff)", "enabled": True, "gems": [{"name": "Charged Staff"}]},
    ]
    cand = classify_weapon_set2_candidates(skills_mock, gd, one_button=False)
    assert cand["mode"] == "utility_snapshot"
    assert "Infernal Cry" in cand["skill_names"]
    assert "Charged Staff" in cand["skill_names"]


def test_leaderboard_top10_archetype_fixes() -> None:
    """Verify fixes for the 10 PoE2 1.0 Rank-1 Class Leaderboard builds (Mighty Silverfist, Eviscerate, Chayula Flames, Eclipse, Synergy & Uniques)."""
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.data_extractor import is_unviable_sustained_captured_minion, load_game_data
    from poe2_engine.optimizer import candidate_captured_minions, infer_earned_config, is_viable_main_skill
    from poe2_engine.pob_runtime import BuildStats
    from poe2_engine.synergy import get_synergy_graph
    from poe2_engine.uniques import _slot_compatible
    from poe2_engine.verifier import witness_earned_config

    gd = load_game_data()
    sg = get_synergy_graph(gd)

    # 1. Spirit Walker unlocks Unique Boss Beasts (e.g. Mighty Silverfist) while keeping suicide Spectres blocked
    tc_gem = gd.find_gem("Tamed Companion")
    sw_beasts = candidate_captured_minions(gd, tc_gem, "Spirit Walker", max_candidates=12)
    assert any("silverfist" in b.name.lower() for b in sw_beasts), [b.name for b in sw_beasts]
    assert all(not b.is_unique_boss for b in candidate_captured_minions(gd, tc_gem, "Deadeye", max_candidates=12))
    excavator = next((s for s in gd.spectres if "excavatororb" in s.id.lower()), None)
    if excavator is not None:
        assert is_unviable_sustained_captured_minion(excavator)

    # 2. Eviscerate is trainable and all 4 newly-wired mechanical combos resolve cleanly
    evis_gem = gd.find_gem("Eviscerate")
    assert is_viable_main_skill(evis_gem)
    assert sg.resolve_combo_partner(evis_gem, one_button=False).partner_skill == "Engage"
    assert sg.resolve_combo_partner(gd.find_gem("Cross Slash"), one_button=False).partner_skill == "Lunar Assault"
    assert sg.resolve_combo_partner(gd.find_gem("Ice Shot"), one_button=False).partner_skill == "Snipe"
    assert sg.resolve_combo_partner(gd.find_gem("Incendiary Shot"), one_button=False).partner_skill == "Rapid Shot"

    # 3. Earned config parity between optimizer.infer_earned_config and verifier.witness_earned_config
    ice_shot = gd.find_gem("Ice Shot")
    st_chayula = BuildStats.from_dict({"allocatedAscNotables": ["Waking Dream", "Lucid Dreaming"]})
    cfg_ch = infer_earned_config(HONEST_BOSS_CONFIG, ice_shot, [], [], eval_stats=st_chayula)
    wcfg_ch, _ = witness_earned_config(HONEST_BOSS_CONFIG, ice_shot, [], [], st_chayula, game_data=gd)
    assert cfg_ch["purpleFlameStacks"] == 0 and wcfg_ch["purpleFlameStacks"] == 0

    st_no_ch = BuildStats.from_dict({"allocatedAscNotables": ["Gathering Winds"]})
    cfg_no_ch = infer_earned_config(HONEST_BOSS_CONFIG, ice_shot, [], [], eval_stats=st_no_ch)
    # One use a second builds two stacks between two hits of the boss.
    assert cfg_no_ch["purpleFlameStacks"] == 0 and cfg_no_ch["multiplierTailwind"] == 2

    bon_gem = gd.find_gem("Blade of Night")
    eclipse_grps = [{"label": "Buff (Eclipse)", "enabled": True, "gems": [{"name": "Eclipse"}]}]
    st_inf = BuildStats.from_dict({"allocatedAscNotables": ["Target: Maligaro's Workshop"], "canImpale": True})
    # E19: Eclipse alone without an actual stealth source must NOT grant Stealth/Ambushing
    cfg_inf_no_st = infer_earned_config(HONEST_BOSS_CONFIG, bon_gem, [], eclipse_grps, eval_stats=st_inf)
    assert not cfg_inf_no_st.get("conditionInStealth") and not cfg_inf_no_st.get("conditionAmbushing")
    eclipse_stealth_grps = eclipse_grps + [{"label": "Stealth (Smoke Bomb)", "enabled": True, "gems": [{"name": "Smoke Bomb"}]}]
    cfg_inf = infer_earned_config(HONEST_BOSS_CONFIG, bon_gem, [], eclipse_stealth_grps, eval_stats=st_inf)
    wcfg_inf, _ = witness_earned_config(HONEST_BOSS_CONFIG, bon_gem, [], eclipse_stealth_grps, st_inf, game_data=gd)
    # Stealth ends with the first attack, so neither the search nor the final price pays it for a fight (stealth_from_shroud).
    for cfg in (cfg_inf, wcfg_inf):
        assert not cfg.get("conditionInStealth") and not cfg.get("conditionAmbushing")

    engage_grps = [{"label": "Combo (Engage)", "enabled": True, "gems": [{"name": "Engage"}]}]
    st_ev = BuildStats.from_dict({"allocatedAscNotables": ["Weapon Mastery: Ruin"]})
    cfg_ev = infer_earned_config(HONEST_BOSS_CONFIG, evis_gem, [], engage_grps, eval_stats=st_ev)
    wcfg_ev, _ = witness_earned_config(HONEST_BOSS_CONFIG, evis_gem, [], engage_grps, st_ev, game_data=gd)
    for cfg in (cfg_ev, wcfg_ev):
        assert not cfg.get("parryActive") and not cfg.get("useFrenzyCharges")
    st_parry = BuildStats.from_dict({"canParry": True})
    for groups, expected in ((engage_grps, True), ([], False), ([dict(engage_grps[0], enabled=False)], False)):
        for cfg in (
            infer_earned_config(HONEST_BOSS_CONFIG, evis_gem, [], groups, eval_stats=st_parry),
            witness_earned_config(HONEST_BOSS_CONFIG, evis_gem, [], groups, st_parry, game_data=gd)[0],
        ):
            assert bool(cfg.get("useFrenzyCharges")) == expected
            assert not cfg.get("parryActive")  # Engage has consumed the debuff

    # 4. Smith of Kitava preserves Normal Body Armour; Spirit Walker can test 2H Mace (Marohi Erqi) on Sceptre baseline
    assert _slot_compatible("body", "One Hand Mace", ascendancy_name="Smith of Kitava") is None
    assert _slot_compatible("mace", "Sceptre", base="Giant Maul", ascendancy_name="Spirit Walker") == "Weapon 1"

    # 5. Shield Wall shatter config + one hit per enemy per wall + Incendiary Shot fragments + PoB2 2.4x live check
    from poe2_engine.pob_runtime import PoBWorker
    from poe2_engine.rotation_optimizer import barricade_overlap_factor

    sw_gem = gd.find_gem("Shield Wall")
    is_gem = gd.find_gem("Incendiary Shot")
    sw_grps = [{"label": "Combo (Fortifying Cry [warcry_shatter])", "enabled": True, "gems": [{"name": "Fortifying Cry"}]}]
    st_sw = BuildStats.from_dict({"areaOfEffectMod": 1.8})
    cfg_sw = infer_earned_config(HONEST_BOSS_CONFIG, sw_gem, [], sw_grps, eval_stats=st_sw)
    wcfg_sw, _ = witness_earned_config(HONEST_BOSS_CONFIG, sw_gem, [], sw_grps, st_sw, game_data=gd)
    assert cfg_sw.get("conditionShieldWallSlammed") is True
    assert not wcfg_sw.get("conditionShieldWallSlammed")
    assert not infer_earned_config(HONEST_BOSS_CONFIG, sw_gem, [], sw_grps, eval_stats=st_sw, one_button=True).get("conditionShieldWallSlammed")

    ov_conc = barricade_overlap_factor(sw_gem, area_of_effect_mod=0.60, shattered=True)
    ov_base = barricade_overlap_factor(sw_gem, area_of_effect_mod=1.00, shattered=True)
    ov_mag = barricade_overlap_factor(sw_gem, area_of_effect_mod=2.00, shattered=True)
    assert ov_mag == ov_base == ov_conc == 1.0
    assert barricade_overlap_factor(sw_gem, area_of_effect_mod=2.00, shattered=False) == 1.0
    assert barricade_overlap_factor(sw_gem, area_of_effect_mod=2.00, shattered=True, skill_flags={"barricade_overlap_applied": True}) == 1.0

    st_is = BuildStats.from_dict({"projectileCount": 14.0})
    cfg_is = infer_earned_config(HONEST_BOSS_CONFIG, is_gem, [], [], eval_stats=st_is)
    wcfg_is, _ = witness_earned_config(HONEST_BOSS_CONFIG, is_gem, [], [], st_is, game_data=gd)
    assert cfg_is.get("incendiaryShotFragmentsHit", 0) >= 5
    assert wcfg_is.get("incendiaryShotFragmentsHit", 0) >= 5

    # Verify live PoB2 Preview 2.4x Q20 Shield Wall shattered multiplier & 1.0 unique PR #2756 data
    assert any(u.get("name") == "Greentusk" for u in gd.uniques)
    cls_w = next(c for c in gd.classes.values() if c.name == "Warrior")
    w = PoBWorker()
    try:
        base_spec = {
            "classId": cls_w.id,
            "ascendClassId": 0,
            "level": 95,
            "nodes": [cls_w.start_node_id],
            "skills": [{
                "label": "Main",
                "enabled": True,
                "includeInFullDPS": True,
                "mainActiveSkill": 1,
                "gems": [{"id": sw_gem.id, "name": sw_gem.name, "level": 20, "quality": 20}],
            }],
            "items": [
                {"slot": "Weapon 2", "raw": "Rarity: NORMAL\nSplintered Tower Shield\nQuality: 20"},
                {"slot": "Ring 1", "raw": "Rarity: RARE\nStat Ring\nRuby Ring\n+250 to Strength"},
            ],
            "config": {"enemyArmour": 0, "enemyPhysicalReduction": 0, "conditionShieldWallSlammed": False},
        }
        ev_unslammed = w.evaluate_spec(base_spec)
        base_spec["config"]["conditionShieldWallSlammed"] = True
        ev_slammed = w.evaluate_spec(base_spec)
        assert ev_unslammed.ok and ev_slammed.ok
        ratio = ev_slammed.stats.average_damage / max(1e-6, ev_unslammed.stats.average_damage)
        assert abs(ratio - 2.4) < 0.02, f"Expected 2.4x Q20 Shield Wall shatter ratio, got {ratio:.4f}"
    finally:
        w.close()


def test_eviscerate_dual_wield_and_variations() -> None:
    """Verify Warlug / Bleed / Dual-1H / Dual-2H Eviscerate support: PoB2 flicker scaling, averageBurstHits drain, Blood Price 1.0, Greentusk, Uruk's Smelting, and audit parity."""
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.economy import load_economy_snapshot
    from poe2_engine.gear import requires_giants_blood_keystone, synthesize_gear_plan
    from poe2_engine.optimizer import _pick_utility_skill_groups, infer_earned_config
    from poe2_engine.pob_runtime import BuildStats, PoBWorker
    from poe2_engine.synergy import get_synergy_graph
    from poe2_engine.tree_optimizer import _excluded_node_phrases
    from poe2_engine.uniques import _slot_compatible, rank_candidate_uniques
    from poe2_engine.verifier import witness_earned_config

    gd = load_game_data()
    econ = load_economy_snapshot(allow_network=False)
    evis = gd.find_gem("Eviscerate")
    assert evis is not None

    # 1. Dual-wield gear synthesis (Giant's Blood Dual-2H & Dual-1H) + Giant's Blood keystone detection
    tier = BUDGET_TIERS["endgame"]
    gear_dw2h = synthesize_gear_plan(
        gd, evis, tier_name=tier.rare_tier, char_level=tier.character_level,
        economy=econ, max_divines=tier.max_divines, ascendancy_name="Master at Arms",
        defense_profile_override="life_armour", offense_profile_override="hit_crit",
        dual_wield=True, weapon_type_override="Two Hand Sword",
    )
    assert gear_dw2h.dual_wield is True and gear_dw2h.giants_blood_shield is False
    assert requires_giants_blood_keystone(gear_dw2h.weapon_type, gear_dw2h.giants_blood_shield, gear_dw2h.dual_wield)
    w2_dw2h = next((it for it in gear_dw2h.items if it["slot"] == "Weapon 2"), None)
    assert w2_dw2h is not None and "Shield" not in w2_dw2h["raw"]

    gear_dw1h = synthesize_gear_plan(
        gd, evis, tier_name=tier.rare_tier, char_level=tier.character_level,
        economy=econ, max_divines=tier.max_divines, ascendancy_name="Master at Arms",
        defense_profile_override="life_armour", offense_profile_override="hit_crit",
        dual_wield=True, weapon_type_override="One Hand Sword",
    )
    assert gear_dw1h.dual_wield is True
    assert not requires_giants_blood_keystone(gear_dw1h.weapon_type, gear_dw1h.giants_blood_shield, gear_dw1h.dual_wield)

    # Dual-wielding unblocks dual-wielding passives and blocks shields in Weapon 2
    assert "dual wielding" not in _excluded_node_phrases(evis, "Two Hand Sword", dual_wield=True)
    assert "dual wielding" in _excluded_node_phrases(evis, "Two Hand Sword", dual_wield=False)
    assert _slot_compatible("shield", "Two Hand Sword", giants_blood_shield=True, dual_wield=True) is None
    assert _slot_compatible("sword", "One Hand Sword", base="Sanctuary Sword", one_hand_sword_bases={"sanctuary sword"}) == "Weapon 1"
    assert _slot_compatible("sword", "Two Hand Sword", base="Sanctuary Sword", one_hand_sword_bases={"sanctuary sword"}) is None

    # 2. Blood Price 1.0 & Greentusk in cache + Blood Price ranked for Life/Armour physical attack builds
    assert any(u.get("name") == "Blood Price" and "Blood Magic" in str(u.get("raw", "")) for u in gd.uniques)
    assert any(u.get("name") == "Greentusk" and "Engage applies Parried" in str(u.get("raw", "")) for u in gd.uniques)
    cands = rank_candidate_uniques(
        gd, econ, evis, "Two Hand Sword", "life_armour", tier, 100.0,
        limit=30, offense_profile="hit_crit", ascendancy_name="Master at Arms", dual_wield=True,
    )
    assert any(c.name == "Blood Price" for c in cands)
    assert all(c.slot != "Weapon 2" for c in cands)

    # 3. Eviscerate utility toolkit (Engage + Sandblast w/ Eroding Sands + Infernal Cry) & earned config parity
    cp = get_synergy_graph(gd).resolve_combo_partner(evis, one_button=False)
    assert cp is not None and cp.partner_skill == "Engage" and not cp.partner_supports
    util = _pick_utility_skill_groups(gd, evis, gear=gear_dw2h, combo_pair=cp, spirit_gems=[], one_button=False, ascendancy_name="Master at Arms")
    all_util_gems = {g["name"] for grp in util for g in grp.get("gems", [])}
    assert {"Engage", "Sandblast", "Eroding Sands", "Infernal Cry"} <= all_util_gems
    assert "Uruk's Smelting" not in all_util_gems

    st_mock = BuildStats.from_dict({"canArmourBreak": True, "canParry": True, "manaCost": 100.0, "speed": 12.0, "averageBurstHits": 12.0})
    assert abs(st_mock.effective_mana_drain_per_sec() - 100.0) < 1e-6
    cfg_inf = infer_earned_config(HONEST_BOSS_CONFIG, evis, [], util, eval_stats=st_mock, gear=gear_dw2h)
    cfg_wit, _ = witness_earned_config(HONEST_BOSS_CONFIG, evis, [], util, st_mock, game_data=gd)
    assert cfg_inf.get("useFrenzyCharges") is True and cfg_wit.get("useFrenzyCharges") is True
    assert not cfg_inf.get("multiplierUruksSmeltingStacks") and not cfg_wit.get("multiplierUruksSmeltingStacks")

    # 4. Live PoB2 check: Eviscerate scales dramatically with Frenzy Charges & reports averageBurstHits > 1
    cls_d = gd.classes_by_name["Duelist"]
    w = PoBWorker()
    try:
        base_spec = {
            "classId": cls_d.id,
            "ascendClassId": 0,
            "level": 90,
            "nodes": [cls_d.start_node_id],
            "skills": [{
                "label": "Main",
                "enabled": True,
                "includeInFullDPS": True,
                "mainActiveSkill": 1,
                "gems": [{"id": evis.id, "name": evis.name, "level": 20, "quality": 20}],
            }],
            "items": [
                {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Sword\nGreatsword\nQuality: 20\n150% increased Physical Damage\nAdds 30 to 60 Physical Damage\n20% increased Attack Speed"},
            ],
            "config": {"enemyArmour": 0, "enemyPhysicalReduction": 0, "useFrenzyCharges": False},
        }
        ev0 = w.evaluate_spec(base_spec)
        base_spec["config"]["useFrenzyCharges"] = True
        ev3 = w.evaluate_spec(base_spec)
        assert ev0.ok and ev3.ok
        assert ev3.stats.average_burst_hits >= 9.0, f"Expected >=9 Eviscerate strikes at 3 Frenzy Q20, got {ev3.stats.average_burst_hits}"
        assert ev3.stats.combined_dps > ev0.stats.combined_dps * 4.5, (
            f"Expected >4.5x Eviscerate Frenzy DPS scaling, got {ev3.stats.combined_dps:.1f} vs {ev0.stats.combined_dps:.1f}"
        )
    finally:
        w.close()


def test_live_optimizer_target_skill_lock_and_skill_kit() -> None:
    """Verify Target Main Skill lock, opt-in Full Skill Kit rebuilding, and Keystone/Ascendancy unlock on a multi-skill PoB2 build."""
    import xml.etree.ElementTree as ET
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict
    from poe2_engine.pob_optimizer import optimize_pob_xml
    from poe2_engine.pob_runtime import PoBWorker

    gd = load_game_data(CACHE_DIR, auto_extract=False)
    econ = load_economy_snapshot(allow_network=False, cache_dir=CACHE_DIR)

    # Build a realistic Lv 92 Softcore multi-skill Spear PoB2 XML:
    # Group #1 = Explosive Spear (active in PoB), Group #2 = Lightning Spear (under-linked 4L), Group #3 = Storm Lance
    cls_h = gd.find_class("Huntress")
    asc_a = gd.find_ascendancy(cls_h, "Amazon")
    ls_gem = gd.find_gem("Lightning Spear")
    es_gem = gd.find_gem("Explosive Spear")
    sl_gem = gd.find_gem("Storm Lance")
    sup_names = [n for n in ("Primal Armament", "Martial Tempo", "Lightning Infusion", "Elemental Armament II", "Rapid Attacks II", "Volt") if n in gd.support_gems_by_name][:3]
    sups_ls = [gd.support_gems_by_name[n] for n in sup_names]
    gear_h = synthesize_gear_plan(gd, ls_gem, tier_name="mid", char_level=92, economy=econ, max_divines=10.0, ascendancy_name=asc_a.name)
    spec_h = _build_spec_dict(
        cls_h, asc_a, 92, ls_gem, sups_ls, [], gear_h,
        [cls_h.start_node_id], {}, 20, 0, {"enemyLevel": 82, "enemyIsBoss": "Pinnacle"},
        include_exports=True, game_data=gd,
    )
    w = PoBWorker()
    try:
        ev_h = w.evaluate_spec(spec_h)
        assert ev_h.ok and ev_h.pob_xml
        base_xml = ev_h.pob_xml
    finally:
        w.close()

    # Prepend Explosive Spear as Group #1 (and set mainSocketGroup="1"), append Storm Lance as Group #3
    root = ET.fromstring(base_xml)
    skills_el = root.find("Skills")
    ss_el = skills_el.find("SkillSet") if skills_el is not None else None
    parent_sk = ss_el if ss_el is not None else skills_el
    es_grp = ET.Element("Skill", {"enabled": "true", "label": "Explosive Spear", "mainActiveSkill": "1", "includeInFullDPS": "true"})
    ET.SubElement(es_grp, "Gem", {"enabled": "true", "level": "20", "quality": "0", "nameSpec": es_gem.name, "gemId": es_gem.id, "skillId": es_gem.granted_effect_id})
    sl_grp = ET.Element("Skill", {"enabled": "true", "label": "Storm Lance", "mainActiveSkill": "1", "includeInFullDPS": "true"})
    ET.SubElement(sl_grp, "Gem", {"enabled": "true", "level": "20", "quality": "0", "nameSpec": sl_gem.name, "gemId": sl_gem.id, "skillId": sl_gem.granted_effect_id})
    parent_sk.insert(0, es_grp)
    parent_sk.append(sl_grp)
    root.find("Build").attrib["mainSocketGroup"] = "1"
    multi_xml = ET.tostring(root, encoding="unicode")

    # 1. Conservative mode with Target Main Skill locked to Lightning Spear (supports only, kit OFF)
    res_base = optimize_pob_xml(
        multi_xml,
        mode="keep_gear",
        playstyle="softcore",
        budget_name="endgame",
        override_main_skill="Lightning Spear",
        optimize_skill_kit=False,
        optimize_supports=True,
        optimize_tree=False,
        optimize_anoint=False,
        game_data=gd,
        economy=econ,
    )
    assert res_base["ok"], res_base.get("error")
    assert res_base["original"]["main_skill"] == "Lightning Spear"
    assert res_base["optimized"]["main_skill"] == "Lightning Spear"
    assert any("Locked target skill: Lightning Spear" in n for n in res_base["notices"])
    # Conservative mode never strips other active skills
    assert res_base["changes"]["skills_removed"] == []

    # 2. Opt-in Full Skill Kit + Unlock Keystones/Ascendancy + fresh rng_seed
    res_kit = optimize_pob_xml(
        multi_xml,
        mode="keep_gear",
        playstyle="softcore",
        budget_name="endgame",
        override_main_skill="Lightning Spear",
        optimize_skill_kit=True,
        unlock_keystones_ascendancy=True,
        optimize_supports=True,
        optimize_tree=False,
        optimize_anoint=False,
        rng_seed=139,
        game_data=gd,
        economy=econ,
    )
    assert res_kit["ok"], res_kit.get("error")
    assert res_kit["original"]["main_skill"] == "Lightning Spear"
    assert res_kit["optimized"]["main_skill"] == "Lightning Spear"
    assert res_kit["improved"] is True
    # Pruned redundant overlapping spear skill(s) and upgraded supports + Spirit/utility kit
    assert "Explosive Spear" in res_kit["changes"]["skills_removed"]
    assert len(res_kit["optimized"]["supports"]) >= 5
    assert (
        len(res_kit["changes"]["spirit_added"]) > 0
        or len(res_kit["changes"]["skills_added"]) > 0
    )
    assert float(res_kit["optimized"]["stats"]["dps"]) > float(res_base["optimized"]["stats"]["dps"]) * 1.10
    assert not any("spirit overflow" in w.lower() for w in res_kit["optimized"]["warnings"])
    assert res_kit["changes"]["gear_changes"] == []

    # 3. Opt-in slot-by-slot Gear Upgrades (upgrades weak mid-game gear to Endgame tier, keeping stronger pieces)
    res_gear = optimize_pob_xml(
        multi_xml,
        mode="keep_gear",
        playstyle="softcore",
        budget_name="endgame",
        override_main_skill="Lightning Spear",
        optimize_skill_kit=False,
        optimize_gear=True,
        optimize_supports=True,
        optimize_tree=False,
        optimize_anoint=False,
        game_data=gd,
        economy=econ,
    )
    assert res_gear["ok"], res_gear.get("error")
    assert res_gear["improved"] is True
    assert len(res_gear["changes"]["gear_changes"]) >= 1
    assert float(res_gear["optimized"]["stats"]["dps"]) > float(res_base["optimized"]["stats"]["dps"]) * 1.15
    assert not any("spirit overflow" in w.lower() for w in res_gear["optimized"]["warnings"])

    # 4. Gear upgrades under SSF budget strictly respect 0 Uniques
    res_ssf_gear = optimize_pob_xml(
        multi_xml,
        mode="keep_gear",
        playstyle="softcore",
        budget_name="endgame_ssf",
        override_main_skill="Lightning Spear",
        optimize_skill_kit=False,
        optimize_gear=True,
        optimize_supports=False,
        optimize_tree=False,
        optimize_anoint=False,
        game_data=gd,
        economy=econ,
    )
    assert res_ssf_gear["ok"], res_ssf_gear.get("error")
    assert res_ssf_gear["changes"]["uniques_added"] == []


def test_general_post_unique_supports_charge_primer_and_strike_splash() -> None:
    """Verify 3 general M.E.T.A. engine improvements:
    1. Strikes deal Splash Damage (Weapon Mastery: Ruin / Tribal Fury) detected in Lua & credited in sim.py coverage.
    2. Charge-producer partner skills (e.g. Engage) retain Charge Profusion II / utility supports instead of Heavy Swing.
    3. Post-unique support re-check drops obsolete Efficiency II after equipping a Blood Magic unique (Blood Price).
    """
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import (
        _pick_utility_skill_groups,
        infer_earned_config,
        optimize_partner_supports,
        optimize_support_gems,
    )
    from poe2_engine.pob_runtime import PoBWorker
    from poe2_engine.sim import _skill_coverage_factor
    from poe2_engine.synergy import get_synergy_graph

    gd = load_game_data(CACHE_DIR, auto_extract=False)
    econ = load_economy_snapshot(allow_network=False, cache_dir=CACHE_DIR)
    tier = BUDGET_TIERS["endgame"]

    evis = gd.find_gem("Eviscerate")
    sw = gd.find_gem("Shield Wall")
    assert evis is not None and sw is not None
    cls_d = gd.classes_by_name["Duelist"]
    asc_maa = gd.find_ascendancy(cls_d, "Master at Arms")
    cls_w = gd.classes_by_name["Warrior"]
    asc_sok = gd.find_ascendancy(cls_w, "Smith of Kitava")
    ruin_nid = next(nid for nid, nd in gd.nodes.items() if str(nd.get("name", "")).strip() == "Weapon Mastery: Ruin")
    tribal_nid = next(nid for nid, nd in gd.nodes.items() if str(nd.get("name", "")).strip() == "Tribal Fury")
    bp_u = next(u for u in gd.uniques if u.get("name") == "Blood Price" and "Blood Magic" in str(u.get("raw", "")))

    w = PoBWorker()
    try:
        # 1. Strikes deal Splash Damage detection & sim.py coverage credit
        base_spec = {
            "classId": cls_d.id,
            "ascendClassId": asc_maa.id,
            "level": 90,
            "nodes": [cls_d.start_node_id],
            "skills": [{
                "label": "Main",
                "enabled": True,
                "includeInFullDPS": True,
                "mainActiveSkill": 1,
                "gems": [{"id": evis.id, "name": evis.name, "level": 20, "quality": 20}],
            }],
            "items": [
                {"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Sword\nGreatsword\nQuality: 20\n150% increased Physical Damage"},
            ],
            "config": dict(HONEST_BOSS_CONFIG),
        }
        ev_no_splash = w.evaluate_spec(base_spec)
        assert ev_no_splash.ok and not ev_no_splash.stats.strikes_deal_splash

        ruin_spec = dict(base_spec, nodes=[cls_d.start_node_id, ruin_nid])
        ev_ruin = w.evaluate_spec(ruin_spec)
        assert ev_ruin.ok and ev_ruin.stats.strikes_deal_splash

        tribal_anoint_spec = dict(
            base_spec,
            items=list(base_spec["items"]) + [
                {"slot": "Amulet", "raw": "Rarity: RARE\nSplash Amulet\nGold Amulet\nAllocates Tribal Fury"},
            ],
        )
        ev_tribal = w.evaluate_spec(tribal_anoint_spec)
        assert ev_tribal.ok and ev_tribal.stats.strikes_deal_splash

        cov_base = _skill_coverage_factor(evis, 1.0, ev_no_splash.stats)
        cov_ruin = _skill_coverage_factor(evis, 1.0, ev_ruin.stats)
        # Splash of 1.5 m adds 1.9 monsters to a single hit and less to a skill that is wide by itself.
        assert abs(cov_ruin - cov_base - 1.25 * 1.5 * (8 - cov_base) / 7) < 1e-9
        # Non-strike skill does not get strike-only splash credit
        assert _skill_coverage_factor(sw, 1.0, ev_ruin.stats) == _skill_coverage_factor(sw, 1.0, ev_no_splash.stats)

        # 2. Charge-producer partner support preservation (Engage keeps Charge Profusion II, rejects Heavy Swing)
        gear_evis = synthesize_gear_plan(
            gd, evis, tier_name=tier.rare_tier, char_level=tier.character_level,
            economy=econ, max_divines=tier.max_divines, ascendancy_name=asc_maa.name,
            defense_profile_override="life_armour", offense_profile_override="hit_crit",
            dual_wield=True, weapon_type_override="Two Hand Sword",
        )
        cp = get_synergy_graph(gd).resolve_combo_partner(evis, one_button=False)
        assert cp is not None and cp.partner_skill == "Engage"
        util_evis = _pick_utility_skill_groups(
            gd, evis, gear=gear_evis, combo_pair=cp, spirit_gems=[], one_button=False, ascendancy_name=asc_maa.name,
        )
        main_sups_evis = [gd.support_gems_by_name[n] for n in ("Heavy Swing", "Close Combat II", "Rageforged II") if n in gd.support_gems_by_name]
        cfg_evis = infer_earned_config(HONEST_BOSS_CONFIG, evis, [], util_evis, combo_pair=cp, supports=main_sups_evis, gear=gear_evis)
        p_sups, _, ev_p = optimize_partner_supports(
            w, gd, cls_d, asc_maa, evis, main_sups_evis, [], gear_evis,
            [cls_d.start_node_id], {}, tier, cp, cfg_evis, util_evis,
        )
        assert ev_p.ok
        assert "Charge Profusion II" in p_sups, f"Expected Charge Profusion II on Engage, got {p_sups}"
        assert "Heavy Swing" not in p_sups, f"Expected Heavy Swing rejected on Engage primer, got {p_sups}"

        # Non-charge primer (e.g. Shield Wall + Fortifying Cry warcry_shatter) must NOT get charge-gen supports forced on it
        gear_sw = synthesize_gear_plan(
            gd, sw, tier_name=tier.rare_tier, char_level=tier.character_level,
            economy=econ, max_divines=tier.max_divines, ascendancy_name=asc_sok.name,
            defense_profile_override="life_armour", offense_profile_override="hit_noncrit",
        )
        cp_sw = get_synergy_graph(gd).resolve_combo_partner(sw, one_button=False, preferred_partner="Fortifying Cry")
        assert cp_sw is not None and cp_sw.partner_skill == "Fortifying Cry"
        util_sw = _pick_utility_skill_groups(
            gd, sw, gear=gear_sw, combo_pair=cp_sw, spirit_gems=[], one_button=False, ascendancy_name=asc_sok.name,
        )
        main_sups_sw = [gd.support_gems_by_name[n] for n in ("Heavy Swing", "Close Combat II", "Rageforged II") if n in gd.support_gems_by_name]
        cfg_sw = infer_earned_config(HONEST_BOSS_CONFIG, sw, [], util_sw, combo_pair=cp_sw, supports=main_sups_sw, gear=gear_sw)
        p_sups_sw, _, ev_p_sw = optimize_partner_supports(
            w, gd, cls_w, asc_sok, sw, main_sups_sw, [], gear_sw,
            [cls_w.start_node_id], {}, tier, cp_sw, cfg_sw, util_sw,
        )
        assert ev_p_sw.ok
        assert not (set(p_sups_sw) & {"Enduring Impact II", "Frenzied Riposte", "Heightened Charges"}), (
            f"Unexpected charge supports on non-charge warcry_shatter primer: {p_sups_sw}"
        )

        # 3. Post-unique Blood Magic support upgrade (Shield Wall drops Efficiency II once Blood Price is equipped)
        gear_sw.items = [it for it in gear_sw.items if it["slot"] != "Helmet"] + [{"slot": "Helmet", "raw": bp_u["raw"]}]
        gear_sw.equipped_uniques = [bp_u]
        re_sups, ev_sw = optimize_support_gems(
            w, gd, cls_w, asc_sok, tier.character_level, sw, [], gear_sw,
            [cls_w.start_node_id], {}, tier, max_supports=tier.support_slots,
            candidate_limit=32, config=HONEST_BOSS_CONFIG, utility_groups=[], one_button=False,
        )
        assert ev_sw.ok and ev_sw.stats.blood_magic is True
        re_names = [s.name for s in re_sups]
        assert "Efficiency II" not in re_names and "Efficiency I" not in re_names, (
            f"Expected Blood Price Blood Magic build to drop Efficiency, got {re_names}"
        )
    finally:
        w.close()

    # 4. Pure-Life Armour+Block & Raw-Pool Max-Hit HC viability when deterministic HC stress passed
    from poe2_engine.lifecycle_curve import is_hardcore_viable_stats

    sok_hc = {
        "dps": 465_695.0, "ehp": 183_734.0, "physMaxHit": 8_276.0, "eleMaxHit": 19_070.0,
        "chaosMaxHit": 18_456.0, "life": 3_718.0, "es": 0.0, "fireRes": 75.0, "coldRes": 75.0,
        "lightningRes": 75.0, "chaosRes": 75.0, "lifeRegen": 223.0, "bossKillPct": 100.0,
        "mapSurvivalPct": 100.0, "hcStressPassed": True, "allHcScenariosPassed": True, "oneShotDeaths": 0,
    }
    assert is_hardcore_viable_stats(sok_hc, stage="endgame") is True
    assert is_hardcore_viable_stats({**sok_hc, "hcStressPassed": False}, stage="endgame") is False

    evis_hc = {
        "dps": 955_000.0, "ehp": 33_559.0, "physMaxHit": 15_579.0, "eleMaxHit": 55_631.0,
        "chaosMaxHit": 40_547.0, "life": 2_818.0, "es": 6_528.0, "fireRes": 75.0, "coldRes": 75.0,
        "lightningRes": 75.0, "chaosRes": 75.0, "lifeRegen": 150.0, "bossKillPct": 100.0,
        "mapSurvivalPct": 100.0, "hcStressPassed": True, "allHcScenariosPassed": True, "oneShotDeaths": 0,
    }
    assert is_hardcore_viable_stats(evis_hc, stage="endgame") is True
    assert is_hardcore_viable_stats({**evis_hc, "physMaxHit": 8_000.0}, stage="endgame") is False

    # 5. Data-driven Wall-Shatter combo discovery (Slams + Warcries + Shield Charge, zero hardcoding)
    from poe2_engine.pob_runtime import BuildStats, GroupWitness
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
    from poe2_engine.verifier import witness_earned_config

    sg = get_synergy_graph(gd)
    sw_cands = sg.candidate_combo_partners(sw, one_button=False, limit=6, weapon_type="One Hand Mace")
    cand_names = [c.partner_skill for c in sw_cands]
    assert "Sunder" in cand_names, f"Expected Sunder organically discovered for Shield Wall, got {cand_names}"
    sunder_cp = next(c for c in sw_cands if c.partner_skill == "Sunder")
    assert sunder_cp.mechanic == "wall_shatter" and sunder_cp.include_partner_in_full_dps is True
    assert sunder_cp.earned_config.get("conditionShieldWallSlammed") is True

    sunder_grp = [{"label": "Co-DPS (Sunder [wall_shatter])", "enabled": True, "gems": [{"name": "Sunder"}]}]
    st_sw_s = BuildStats.from_dict({"effectiveDPS": 300_000.0, "speed": 1.5, "areaOfEffectMod": 1.6})
    assert infer_earned_config(HONEST_BOSS_CONFIG, sw, [], sunder_grp, eval_stats=st_sw_s, combo_pair=sunder_cp).get("conditionShieldWallSlammed") is True
    assert not witness_earned_config(HONEST_BOSS_CONFIG, sw, [], sunder_grp, st_sw_s, game_data=gd)[0].get("conditionShieldWallSlammed")

    # Cooldown-gated Warcry (0.12/s) vs zero-cooldown Slam (0.75/s) shatter cadence physics
    gw_main = GroupWitness(index=1, label="Main", gem_name="Shield Wall", own_dps=300_000.0, speed=1.5)
    gw_cry_cd = GroupWitness(index=2, label="Combo (Fortifying Cry [warcry_shatter])", gem_name="Fortifying Cry", own_dps=0.0, speed=0.12,
                             cooldown=8, warcry_cast_time=0.6)
    gw_sunder = GroupWitness(index=2, label="Co-DPS (Sunder [wall_shatter])", gem_name="Sunder", own_dps=135_000.0, speed=0.75)
    pm_cry = evaluate_paid_boss_cycle(sw, ["Rageforged II"], st_sw_s, [gw_main, gw_cry_cd], game_data=gd)
    pm_sunder = evaluate_paid_boss_cycle(sw, ["Rageforged II"], st_sw_s, [gw_main, gw_sunder], game_data=gd)
    assert pm_cry.shatter_cycle_seconds == 8 and pm_cry.shatter_group_index == 2
    assert pm_sunder.realized_paid_dps > pm_cry.realized_paid_dps * 1.4, (
        f"Expected zero-cooldown Sunder ({pm_sunder.realized_paid_dps:.0f}) to beat 8s-cooldown Warcry ({pm_cry.realized_paid_dps:.0f})"
    )


def test_live_optimizer_scratch_tree_and_lv55_roadmap_projection() -> None:
    """Verify:
    1. Scratch Lv 95 PoB2 build (only a main skill gem, 0 passives, 0 gear) crafts a full Lv 95 tree + leveling stages.
    2. Leveling character (Lv 55 HC Skeletal Sniper Shaman, ~50 passives) stays legal at Lv 55 while projecting
       post-Lv 55 leveling_stages all the way to Lv 95 Endgame (95+ nodes, 8 asc pts) with zero respec inertia.
    """
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.optimizer import _build_spec_dict
    from poe2_engine.pob_optimizer import optimize_pob_xml
    from poe2_engine.pob_runtime import PoBWorker
    from poe2_engine.tree_optimizer import _keywords_for_skill, build_initial_connected_tree

    gd = load_game_data(CACHE_DIR, auto_extract=False)
    econ = load_economy_snapshot(allow_network=False, cache_dir=CACHE_DIR)

    # 1. Scratch Lv 95 PoB2 build: ONLY Lightning Spear gem, 0 passive points, 0 items, no ascendancy nodes
    cls_h = gd.find_class("Huntress")
    asc_a = gd.find_ascendancy(cls_h, "Amazon")
    ls_gem = gd.find_gem("Lightning Spear")
    w = PoBWorker()
    try:
        ev_scratch = w.evaluate_spec({
            "classId": cls_h.id,
            "ascendClassId": asc_a.id,
            "level": 95,
            "nodes": [cls_h.start_node_id],
            "skills": [{
                "label": "Main",
                "enabled": True,
                "includeInFullDPS": True,
                "mainActiveSkill": 1,
                "gems": [{"id": ls_gem.id, "name": ls_gem.name, "level": 20, "quality": 0}],
            }],
            "items": [],
            "config": {},
            "includeExports": True,
        })
        assert ev_scratch.ok and ev_scratch.pob_xml
        scratch_xml = ev_scratch.pob_xml
    finally:
        w.close()

    res_scratch = optimize_pob_xml(
        scratch_xml,
        mode="keep_gear",
        playstyle="softcore",
        budget_name="endgame",
        optimize_supports=True,
        optimize_skill_kit=True,
        optimize_tree=True,
        unlock_keystones_ascendancy=True,
        optimize_anoint=True,
        optimize_gear=True,
        build_leveling=True,
        respec_penalty=0.0,
        use_node_power=True,
        tree_iterations=14,
        game_data=gd,
        economy=econ,
    )
    assert res_scratch["ok"], res_scratch.get("error")
    assert res_scratch["optimized"]["passives_used"] >= 95, f"Expected >=95 passives built from scratch, got {res_scratch['optimized']['passives_used']}"
    assert res_scratch["optimized"]["asc_nodes_used"] == 8, f"Expected 8 asc pts built from scratch, got {res_scratch['optimized']['asc_nodes_used']}"
    stgs_scratch = res_scratch["optimized"].get("leveling_stages") or []
    assert len(stgs_scratch) >= 4
    assert len(stgs_scratch[-1].get("nodes") or []) >= 95

    # 2. Lv 55 HC Skeletal Sniper Shaman (~50 passive points, 2 asc pts) -> projects roadmap past Lv 55 to Lv 95
    cls_d = gd.find_class("Druid")
    asc_sh = gd.find_ascendancy(cls_d, "Shaman")
    ss_gem = gd.find_gem("Skeletal Sniper")
    kw_ss = _keywords_for_skill(ss_gem, "Sceptre", "es_hybrid")
    g_d = gd.main_graph_for(asc_sh.name)
    lv55_nodes = build_initial_connected_tree(gd, cls_d, 50, kw_ss, graph=g_d)
    gear_lv55 = synthesize_gear_plan(gd, ss_gem, tier_name="starter", char_level=55, economy=econ, max_divines=0.0, ascendancy_name=asc_sh.name)
    spec_lv55 = _build_spec_dict(
        cls_d, asc_sh, 55, ss_gem, gd.get_compatible_supports(ss_gem, max_level=55, limit=6)[:3], [], gear_lv55,
        lv55_nodes, {}, 12, 0, {"enemyLevel": 55},
        include_exports=True, game_data=gd,
    )
    w2 = PoBWorker()
    try:
        ev_55 = w2.evaluate_spec(spec_lv55)
        assert ev_55.ok and ev_55.pob_xml
        lv55_xml = ev_55.pob_xml
    finally:
        w2.close()

    res_55 = optimize_pob_xml(
        lv55_xml,
        mode="keep_gear",
        playstyle="hardcore",
        budget_name="endgame",
        optimize_supports=True,
        optimize_skill_kit=True,
        optimize_tree=True,
        unlock_keystones_ascendancy=True,
        optimize_anoint=True,
        optimize_gear=True,
        build_leveling=True,
        respec_penalty=0.0,
        use_node_power=True,
        tree_iterations=14,
        game_data=gd,
        economy=econ,
    )
    assert res_55["ok"], res_55.get("error")
    # Imported Lv 55 character stays within Lv 55 legal point budget
    assert res_55["optimized"]["passives_used"] <= 78
    # Leveling roadmap projects cleanly past Lv 55 all the way to Lv 95 Endgame
    stgs_55 = res_55["optimized"].get("leveling_stages") or []
    assert len(stgs_55) >= 5
    final_stg_nodes = stgs_55[-1].get("nodes") or []
    assert len(final_stg_nodes) >= 95, f"Expected projected roadmap >=95 nodes past Lv 55, got {len(final_stg_nodes)}"
    assert int(stgs_55[-1].get("ascPoints") or 0) == 8


def test_unique_version_current_resolution_and_tag_filtering():
    """PoE2 1.0 Version:/{version:N} resolution prefers Version: Current and filters legacy mod lines cleanly."""
    from poe2_engine.gear import resolve_belt_charm_slots
    from poe2_engine.site_exporter import _clean_unique_stats, _parse_item_summary
    from poe2_engine.uniques import _active_unique_text, format_unique_for_pob, resolve_selected_version

    # 1. Version: Current at index 3 (The Pandemonius style): drops legacy {version:1} / {version:1,2} lines
    pand_raw = (
        "The Pandemonius\n"
        "Lapis Amulet\n"
        "Version: Pre 0.4.0\n"
        "Version: Pre 1.0.0\n"
        "Version: Current\n"
        "Implicits: 2\n"
        "{version:3}Grants Skill: Level (1-20) Heart of Ice\n"
        "{tags:attribute}+(10-15) to Intelligence\n"
        "{version:1}{tags:cold_resistance}+(20-30)% to Cold Resistance\n"
        "{version:2,3}{tags:cold_resistance}+(50-100)% to Cold Resistance\n"
        "{version:1,2}{tags:elemental_damage}Damage Penetrates 75% Cold Resistance\n"
        "{version:3}Hits treat Frozen Enemy Monster Elemental Resistance values as inverted\n"
        "Blind Chilled enemies on Hit\n"
    )
    formatted = format_unique_for_pob(pand_raw, slot="Amulet")
    assert "Selected Version: 3" in formatted
    # Idempotent on re-format (no duplicate Selected Version headers)
    reformatted = format_unique_for_pob(formatted, slot="Amulet")
    assert reformatted.count("Selected Version:") == 1

    active_txt = _active_unique_text(formatted)
    assert "heart of ice" in active_txt
    assert "+(50-100)% to cold resistance" in active_txt
    assert "treat frozen enemy" in active_txt
    assert "damage penetrates 75%" not in active_txt
    assert "+(20-30)%" not in active_txt
    assert "{tags:" not in active_txt

    base_nm, imps, exps = _clean_unique_stats(formatted)
    assert base_nm == "Lapis Amulet"
    assert any("Heart of Ice" in m for m in imps)
    assert any("+(50-100)% to Cold Resistance" in m for m in exps)
    assert any("Hits treat Frozen Enemy" in m for m in exps)
    assert not any("Damage Penetrates 75%" in m for m in exps)
    assert not any("+(20-30)%" in m for m in exps)

    summary = _parse_item_summary(formatted, "Amulet")
    assert summary["name"] == "The Pandemonius"
    assert any("Hits treat Frozen Enemy" in m for m in summary["mods"])
    assert not any("Damage Penetrates 75%" in m for m in summary["mods"])

    # 2. Version: Current NOT last (Death's Harp style: Current at index 5 of 6)
    non_last_raw = (
        "Death's Harp\n"
        "Dualstring Bow\n"
        "Version: Pre 0.2.0\n"
        "Version: Pre 0.3.0\n"
        "Version: Pre 0.5.0\n"
        "Version: Pre 1.0.0\n"
        "Version: Current\n"
        "Version: Pre 0.4.0\n"
        "Implicits: 0\n"
        "{version:5}Bow Attacks fire 3 additional Arrows\n"
        "{version:6}Bow Attacks fire 1 additional Arrow\n"
    )
    assert resolve_selected_version(non_last_raw.splitlines()) == (5, 6)
    harp_fmt = format_unique_for_pob(non_last_raw, slot="Weapon 1")
    assert "Selected Version: 5" in harp_fmt
    harp_active = _active_unique_text(harp_fmt)
    assert "3 additional arrows" in harp_active
    assert "1 additional arrow" not in harp_active

    # 3. resolve_belt_charm_slots respects {version:N} tags
    belt_raw = (
        "Rarity: UNIQUE\n"
        "Test Versioned Belt\n"
        "Rawhide Belt\n"
        "Version: Pre 1.0.0\n"
        "Version: Current\n"
        "Selected Version: 2\n"
        "Implicits: 0\n"
        "{version:1}Has 1 Charm Slot\n"
        "{version:2}Has 3 Charm Slots\n"
    )
    assert resolve_belt_charm_slots(belt_raw) == 3












