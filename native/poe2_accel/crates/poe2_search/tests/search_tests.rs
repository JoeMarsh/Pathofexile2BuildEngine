use std::time::Instant;
use std::vec;
use std::vec::Vec;

use poe2_graph::{CsrGraph, FLAG_CLASS_START, FLAG_KEYSTONE, FLAG_NOTABLE};
use poe2_moddb::{
    player_hit_chance, BaselineOutputs, BuildSnapshot, CandidateDelta, EvalContext, KeywordFlag,
    Mod, ModDB, ModFlag, ModTag, ModType, SkillMeta,
};
use poe2_search::{
    co_optimize_affixes_with_tree, compute_real_combat_fitness, default_boss_params,
    default_map_params, merge_deltas, run_coupled_beam, run_coupled_beam_with_provider,
    run_real_combat_sim, search_affixes_and_runes, search_support_links, solve_tree_nonlinear,
    sweep_unique_pairs, CandidateEdit, CoupledSearchSpace, EditKind, EvalStats,
    GpuBatchScoreProvider, Playstyle, SearchConfig, SimMetrics,
};

fn make_stat_names() -> Vec<String> {
    vec![
        "Str",
        "Dex",
        "Int",
        "Life",
        "Mana",
        "EnergyShield",
        "Spirit",
        "Armour",
        "Evasion",
        "FireResist",
        "ColdResist",
        "LightningResist",
        "ChaosResist",
        "ElementalResist",
        "Damage",
        "PhysicalDamage",
        "CritChance",
        "CritMultiplier",
        "Speed",
        "Accuracy",
        "ManaRegen",
    ]
    .into_iter()
    .map(String::from)
    .collect()
}

fn sid(names: &[String], target: &str) -> u16 {
    names.iter().position(|s| s == target).unwrap() as u16
}

fn make_snapshot_with_baseline(
    life: f64,
    es: f64,
    armour: f64,
    fire_res: f64,
    cold_res: f64,
    light_res: f64,
    chaos_res: f64,
    dps_base_hit: f64,
    base_crit: f64,
) -> (Vec<String>, BuildSnapshot) {
    let names = make_stat_names();
    let s = |k: &str| sid(&names, k);

    let player_mods = vec![
        Mod::new(s("Str"), ModType::Base, 100.0, 0, 0, 1),
        Mod::new(s("Dex"), ModType::Base, 80.0, 0, 0, 1),
        Mod::new(s("Int"), ModType::Base, 80.0, 0, 0, 1),
        Mod::new(s("Life"), ModType::Base, life, 0, 0, 1),
        Mod::new(s("Mana"), ModType::Base, 600.0, 0, 0, 1),
        Mod::new(s("EnergyShield"), ModType::Base, es, 0, 0, 1),
        Mod::new(s("Spirit"), ModType::Base, 100.0, 0, 0, 1),
        Mod::new(s("Armour"), ModType::Base, armour, 0, 0, 1),
        Mod::new(s("Evasion"), ModType::Base, 500.0, 0, 0, 1),
        Mod::new(s("FireResist"), ModType::Base, fire_res, 0, 0, 1),
        Mod::new(s("ColdResist"), ModType::Base, cold_res, 0, 0, 1),
        Mod::new(s("LightningResist"), ModType::Base, light_res, 0, 0, 1),
        Mod::new(s("ChaosResist"), ModType::Base, chaos_res, 0, 0, 1),
        Mod::new(s("Damage"), ModType::Inc, 100.0, 0, 0, 1),
        Mod::new(s("CritChance"), ModType::Inc, 0.0, 0, 0, 1),
        Mod::new(s("CritMultiplier"), ModType::Base, 100.0, 0, 0, 1),
        Mod::new(s("Speed"), ModType::Inc, 20.0, 0, 0, 1),
        Mod::new(s("Accuracy"), ModType::Base, 2000.0, 0, 0, 1),
        Mod::new(s("ManaRegen"), ModType::Inc, 50.0, 0, 0, 1),
    ];
    let player_db = ModDB::from_mods(names.len(), player_mods, vec![], vec![], vec![]);
    let skill_db = ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]);
    let enemy_db = ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]);

    let ctx = EvalContext {
        flags: ModFlag::Attack | ModFlag::Hit | ModFlag::Melee | ModFlag::Weapon,
        kw_flags: KeywordFlag::Attack | KeywordFlag::Physical | KeywordFlag::Hit,
        ..EvalContext::default()
    };

    let mut skill_meta = SkillMeta::default();
    skill_meta.is_attack = true;
    skill_meta.is_spell = false;
    skill_meta.is_melee = true;
    skill_meta.mod_flags = ctx.flags;
    skill_meta.kw_flags = ctx.kw_flags;
    skill_meta.base_min = [dps_base_hit * 0.8, 0.0, 0.0, 0.0, 0.0];
    skill_meta.base_max = [dps_base_hit * 1.2, 0.0, 0.0, 0.0, 0.0];
    skill_meta.summed_min = skill_meta.base_min;
    skill_meta.summed_max = skill_meta.base_max;
    skill_meta.hit_avg = [dps_base_hit * 2.0, 0.0, 0.0, 0.0, 0.0];
    skill_meta.base_crit = base_crit;
    skill_meta.base_time = 0.5;
    skill_meta.enemy_evasion = 200.0;
    skill_meta.enemy_accuracy = 500.0;

    let pool = life + es;
    let ele_mh = |r: f64| pool / (1.0 - r / 100.0).max(0.10);
    let phys_pdr = armour / (armour + 10.0 * 3000.0);
    let phys_mh = pool / (1.0 - phys_pdr).max(0.10);
    let chaos_pool = life + es * 0.5;
    let chaos_mh = chaos_pool / (1.0 - chaos_res / 100.0).max(0.10);

    let mut b = BaselineOutputs::default();
    b.str_val = 100.0;
    b.dex_val = 80.0;
    b.int_val = 80.0;
    b.life = life;
    b.mana = 600.0;
    b.energy_shield = es;
    b.gear_armour = armour;
    b.armour = armour;
    b.evasion = 500.0;
    b.spirit = 100.0;
    b.spirit_unreserved = 100.0;
    b.resist = [0.0, light_res, cold_res, fire_res, chaos_res];
    b.resist_total = b.resist;
    b.resist_max = [0.0, 75.0, 75.0, 75.0, 75.0];
    b.total_hit_pool = [pool, pool, pool, pool, chaos_pool];
    b.enemy_damage = [500.0, 200.0, 200.0, 200.0, 100.0];
    b.total_enemy_damage_in = 1200.0;
    b.max_hit = [phys_mh, ele_mh(light_res), ele_mh(cold_res), ele_mh(fire_res), chaos_mh];
    b.total_ehp = pool * 2.2;
    b.accuracy = 2000.0;
    b.accuracy_hit_chance = player_hit_chance(200.0, 2000.0);
    b.hit_chance = b.accuracy_hit_chance;
    b.crit_chance = base_crit;
    b.crit_multiplier = 2.0;
    b.speed = 2.4;
    let crit_mult_avg = 1.0 + (base_crit / 100.0) * (b.crit_multiplier - 1.0);
    b.average_hit = dps_base_hit * 2.0 * crit_mult_avg;
    b.average_damage = b.average_hit;
    b.total_dps = b.average_damage * b.speed;
    b.combined_dps = b.total_dps;
    b.mana_regen_recovery = 90.0;
    b.mana_cost = 25.0;

    let snap = BuildSnapshot::new(
        names.clone(),
        player_db,
        skill_db,
        enemy_db,
        ctx,
        skill_meta,
        b,
        vec![],
    );
    (names, snap)
}

fn delta_mods(mods: Vec<Mod>) -> CandidateDelta {
    CandidateDelta {
        add_mods: mods,
        ..CandidateDelta::default()
    }
}

/// Build a small passive tree CSR graph:
/// - Root `1` (Class start)
/// - Initial core: `1 - 2 - 3` (allocated; `3` is removable leaf)
/// - Connected candidates attached to `2`: `10, 11, 12, 13, 14` (notables/keystone)
/// - Connected candidates attached to `1`: `20, 21, 22, 23`
fn make_star_graph() -> (CsrGraph, Vec<u32>, u32) {
    let node_ids = vec![1, 2, 3, 10, 11, 12, 13, 14, 20, 21, 22, 23];
    // Dense indices:
    // 0:1, 1:2, 2:3, 3:10, 4:11, 5:12, 6:13, 7:14, 8:20, 9:21, 10:22, 11:23
    let adj: Vec<Vec<u32>> = vec![
        vec![1, 8, 9, 10, 11], // 1 (root)
        vec![0, 2, 3, 4, 5, 6, 7], // 2 (hub)
        vec![1], // 3 (leaf)
        vec![1], // 10
        vec![1], // 11
        vec![1], // 12
        vec![1], // 13
        vec![1], // 14 (keystone)
        vec![0], // 20
        vec![0], // 21
        vec![0], // 22
        vec![0], // 23
    ];
    let mut offsets = vec![0u32];
    let mut neighbors = Vec::new();
    for list in &adj {
        neighbors.extend_from_slice(list);
        offsets.push(neighbors.len() as u32);
    }
    let flags = vec![
        FLAG_CLASS_START, // 1
        0,                // 2
        0,                // 3 (removable leaf)
        FLAG_NOTABLE,     // 10
        FLAG_NOTABLE,     // 11
        FLAG_NOTABLE,     // 12
        FLAG_NOTABLE,     // 13
        FLAG_KEYSTONE,    // 14
        FLAG_NOTABLE,     // 20
        FLAG_NOTABLE,     // 21
        FLAG_NOTABLE,     // 22
        FLAG_NOTABLE,     // 23
    ];
    let stats_len = vec![1u8; node_ids.len()];
    let unlock_offsets = vec![0u32; node_ids.len() + 1];
    let unlock_deps = Vec::new();

    let g = CsrGraph::from_raw(
        node_ids,
        offsets,
        neighbors,
        flags,
        stats_len,
        unlock_offsets,
        unlock_deps,
    )
    .expect("valid CSR graph");
    (g, vec![1, 2, 3], 1)
}

#[test]
fn glass_cannon_crushed_by_balanced_survivor_in_all_playstyles() {
    let base_boss = default_boss_params();
    let base_map = default_map_params();

    let glass = EvalStats {
        dps: 3_900_000.0,
        ehp: 1_200.0,
        life: 1_200.0,
        mana: 500.0,
        es: 0.0,
        armour: 0.0,
        evasion: 0.0,
        phys_max_hit: 1_200.0,
        ele_max_hit: 1_000.0,
        chaos_max_hit: 750.0,
        resists: [0.0, -20.0, -20.0, -20.0, -60.0],
        block_chance: 0.0,
        deflect_chance: 0.0,
        evade_chance: 0.0,
        spirit: 100.0,
        spirit_unreserved: 10.0,
        mana_regen: 120.0,
        mana_cost: 30.0,
        speed: 3.0,
        crit_chance: 60.0,
        crit_mult: 4.5,
        hit_chance: 99.0,
        guard_reasons: 0,
        needs_oracle: false,
        ..EvalStats::default()
    };

    let balanced = EvalStats {
        dps: 400_000.0,
        ehp: 18_000.0,
        life: 4_200.0,
        mana: 800.0,
        es: 2_000.0,
        armour: 12_000.0,
        evasion: 2_000.0,
        phys_max_hit: 12_000.0,
        ele_max_hit: 28_000.0,
        chaos_max_hit: 12_000.0,
        resists: [0.0, 75.0, 75.0, 75.0, 50.0],
        block_chance: 45.0,
        deflect_chance: 35.0,
        evade_chance: 30.0,
        spirit: 100.0,
        spirit_unreserved: 10.0,
        mana_regen: 150.0,
        mana_cost: 25.0,
        speed: 2.5,
        crit_chance: 35.0,
        crit_mult: 3.0,
        hit_chance: 98.0,
        guard_reasons: 0,
        needs_oracle: false,
        ..EvalStats::default()
    };

    let glass_sim = run_real_combat_sim(&glass, &base_boss, &base_map, &[], 16, 24, 2026);
    let bal_sim = run_real_combat_sim(&balanced, &base_boss, &base_map, &[], 16, 24, 2026);

    println!(
        "Glass Cannon sim: map_surv={:.2}% clear={:.2}% boss_deathless={:.2}% boss_os={:.2}%",
        glass_sim.map_survival_rate * 100.0,
        glass_sim.map_clear_rate * 100.0,
        glass_sim.boss_deathless_rate * 100.0,
        glass_sim.boss_one_shot_rate * 100.0,
    );
    println!(
        "Balanced     sim: map_surv={:.2}% clear={:.2}% boss_deathless={:.2}% boss_os={:.2}%",
        bal_sim.map_survival_rate * 100.0,
        bal_sim.map_clear_rate * 100.0,
        bal_sim.boss_deathless_rate * 100.0,
        bal_sim.boss_one_shot_rate * 100.0,
    );

    assert!(glass_sim.map_survival_rate <= 0.10, "glass cannon must die in >=90% of maps, got {}", glass_sim.map_survival_rate);
    assert!(bal_sim.map_survival_rate >= 0.95, "balanced build must survive >=95% of maps, got {}", bal_sim.map_survival_rate);
    assert!(bal_sim.boss_deathless_rate >= 0.95, "balanced build must survive boss, got {}", bal_sim.boss_deathless_rate);

    for ps in [Playstyle::Softcore, Playstyle::Balanced, Playstyle::Hardcore] {
        let fg = compute_real_combat_fitness(&glass, &glass_sim, ps);
        let fb = compute_real_combat_fitness(&balanced, &bal_sim, ps);
        println!("Playstyle {ps:?}: glass={fg:.2} vs balanced={fb:.2}");
        assert!(
            fb > fg + 100.0,
            "{ps:?}: balanced ({fb:.2}) must crush glass cannon ({fg:.2})"
        );
    }

    // Explicit exact 3.9M DPS / 0% survival vs 400K DPS / 95% survival cliff check.
    let zero_surv = SimMetrics {
        boss_kill_rate: 1.0,
        boss_deathless_rate: 0.0,
        boss_one_shot_rate: 1.0,
        boss_ttk: 2.0,
        boss_realized_dps: 3_900_000.0,
        map_survival_rate: 0.0,
        map_clear_rate: 0.5,
        map_death_rate: 1.0,
        maps_per_hour: 40.0,
        mana_uptime: 1.0,
        sim_fitness: 0.0,
    };
    let safe_surv = SimMetrics {
        boss_kill_rate: 1.0,
        boss_deathless_rate: 0.95,
        boss_one_shot_rate: 0.0,
        boss_ttk: 20.0,
        boss_realized_dps: 400_000.0,
        map_survival_rate: 0.95,
        map_clear_rate: 1.0,
        map_death_rate: 0.05,
        maps_per_hour: 26.0,
        mana_uptime: 1.0,
        sim_fitness: 0.0,
    };
    for ps in [Playstyle::Softcore, Playstyle::Balanced, Playstyle::Hardcore] {
        let fg = compute_real_combat_fitness(&glass, &zero_surv, ps);
        let fb = compute_real_combat_fitness(&balanced, &safe_surv, ps);
        assert!(
            fb > fg + 120.0,
            "{ps:?} exact cliff: balanced ({fb:.2}) must crush 0%-surv glass ({fg:.2})"
        );
    }
}

#[test]
fn nonlinear_tree_search_finds_crit_synergy_and_keystone() {
    let (names, snap) = make_snapshot_with_baseline(
        4200.0, 1500.0, 8000.0, 75.0, 75.0, 75.0, 45.0, 70_000.0, 12.0,
    );
    let s = |k: &str| sid(&names, k);
    let (graph, initial_nodes, root_id) = make_star_graph();
    let base_boss = default_boss_params();
    let base_map = default_map_params();

    // Node 10: modest standalone +22% Inc Damage (beats either crit node alone!).
    // Node 11: +350% Inc CritChance (modest alone at 2.0x crit mult).
    // Node 12: +250% CritMultiplier (modest alone at 12% crit chance!).
    // Together (11 + 12): massive multiplicative crit surge!
    // Node 14: Reachable modeled Keystone (+150% More? No, +90% Inc Damage +20% CritChance -200 Life).
    // Node 13: Oracle-trapping unmodeled Keystone (must increment oracle_traps cleanly).
    let candidates = vec![
        (10, delta_mods(vec![Mod::new(s("Damage"), ModType::Inc, 22.0, 0, 0, 10)]), false),
        (11, delta_mods(vec![Mod::new(s("CritChance"), ModType::Inc, 350.0, 0, 0, 11)]), false),
        (12, delta_mods(vec![Mod::new(s("CritMultiplier"), ModType::Base, 250.0, 0, 0, 12)]), false),
        (
            13,
            CandidateDelta {
                touches_keystone: true,
                ..delta_mods(vec![Mod::new(s("Damage"), ModType::More, 999.0, 0, 0, 13)])
            },
            true,
        ),
        (
            14,
            delta_mods(vec![
                Mod::new(s("Damage"), ModType::Inc, 18.0, 0, 0, 14),
                Mod::new(s("Life"), ModType::Base, -200.0, 0, 0, 14),
            ]),
            true,
        ),
    ];

    let cfg = SearchConfig {
        playstyle: Playstyle::Balanced,
        tree_budget: 4, // Allows allocating 2 extra nodes (1+2+3=2 pts excl root; 4 pts = +2!).
        tree_steps: 64,
        max_hop: 3,
        boss_trials: 8,
        map_trials: 12,
        seed: 77,
        ..SearchConfig::default()
    };

    let t0 = Instant::now();
    let res = solve_tree_nonlinear(
        &snap,
        &graph,
        &initial_nodes,
        root_id,
        &[1, 2],
        &candidates,
        &base_boss,
        &base_map,
        &[],
        &cfg,
        None,
    );
    let elapsed_ms = t0.elapsed().as_secs_f64() * 1000.0;
    println!(
        "tree_search: {:.2} ms, calcs={}, sim={}, oracle_traps={}, base={:.2}, best={:.2}, best_nodes={:?}",
        elapsed_ms,
        res.evals_calcs,
        res.evals_sim,
        res.oracle_traps,
        res.baseline_fitness,
        res.best_fitness,
        res.candidates[0].allocated_nodes,
    );

    assert!(res.oracle_traps >= 1, "unmodeled keystone must trap cleanly");
    let best = &res.candidates[0];
    assert!(
        best.allocated_nodes.contains(&11) && best.allocated_nodes.contains(&12),
        "non-linear tree search must discover synergistic (11+12) crit pair, got {:?}",
        best.allocated_nodes
    );

    // Confirm (11 + 12) strictly beats single-node linear best (10).
    let best_single = res
        .candidates
        .iter()
        .find(|c| c.added == vec![10])
        .expect("single node 10 evaluated");
    assert!(
        best.fitness > best_single.fitness,
        "synergistic pair ({:.2}) must beat greedy single node 10 ({:.2})",
        best.fitness,
        best_single.fitness
    );
}

#[test]
fn affix_plus_tree_co_optimization_beats_affix_only_and_tree_only() {
    // Borderline Chaos Res & Life so a glass DPS tree swap dies without the Chaos Res ring!
    let (names, snap) = make_snapshot_with_baseline(
        3300.0, 400.0, 3500.0, 75.0, 75.0, 75.0, -15.0, 75_000.0, 10.0,
    );
    let s = |k: &str| sid(&names, k);
    let (graph, initial_nodes, root_id) = make_star_graph();
    let base_boss = default_boss_params();
    let base_map = default_map_params();

    // Affix 0: pure +25% Inc Damage (beats Life/Res ring slightly in isolation or close)
    // Affix 1: +60% Chaos Res + 1400 Life (unlocks survival for aggressive DPS node 10!)
    let affixes = vec![
        CandidateEdit {
            id: 100,
            slot_group: 1,
            kind: EditKind::RareAffix,
            cost_divines: 1.0,
            delta: delta_mods(vec![Mod::new(s("Damage"), ModType::Inc, 25.0, 0, 0, 100)]),
        },
        CandidateEdit {
            id: 101,
            slot_group: 1,
            kind: EditKind::RareAffix,
            cost_divines: 2.0,
            delta: delta_mods(vec![
                Mod::new(s("ChaosResist"), ModType::Base, 65.0, 0, 0, 101),
                Mod::new(s("Life"), ModType::Base, 1400.0, 0, 0, 101),
                Mod::new(s("Armour"), ModType::Base, 6000.0, 0, 0, 101),
            ]),
        },
    ];

    // Passive 10: Huge +90% More Damage but -500 Life (lethal without ring 101!).
    // Passive 11: Safe +10% Inc Damage.
    let tree_cands = vec![
        (
            10,
            delta_mods(vec![
                Mod::new(s("Damage"), ModType::More, 90.0, 0, 0, 10),
                Mod::new(s("Life"), ModType::Base, -500.0, 0, 0, 10),
            ]),
            false,
        ),
        (11, delta_mods(vec![Mod::new(s("Damage"), ModType::Inc, 10.0, 0, 0, 11)]), false),
    ];

    let cfg = SearchConfig {
        playstyle: Playstyle::Balanced,
        tree_budget: 3, // Swap 3 -> 10 or 11
        tree_steps: 32,
        max_hop: 3,
        affix_top_k: 1,
        boss_trials: 12,
        map_trials: 16,
        seed: 99,
        ..SearchConfig::default()
    };

    let affix_only = search_affixes_and_runes(&snap, &affixes, None, &base_boss, &base_map, &[], &cfg);
    let tree_only = solve_tree_nonlinear(
        &snap, &graph, &initial_nodes, root_id, &[1, 2], &tree_cands, &base_boss, &base_map, &[], &cfg, None,
    );
    let joint = co_optimize_affixes_with_tree(
        &snap, &graph, &initial_nodes, root_id, &[1, 2], &tree_cands, &affixes, None, &base_boss, &base_map, &[], &cfg,
    );

    let best = &joint.selections[0];
    println!(
        "affix_only={:.2}, tree_only={:.2}, joint={:.2} (affix={:?}, tree_add={:?}, map_surv={:.2}%)",
        affix_only.best_fitness,
        tree_only.best_fitness,
        best.fitness,
        best.selected_ids,
        best.tree_added,
        best.sim.map_survival_rate * 100.0,
    );

    assert_eq!(best.selected_ids, vec![101], "joint search must pick defensive enabling ring 101");
    assert!(best.tree_added.contains(&10), "ring 101 must unlock high-DPS tree node 10");
    assert!(
        best.fitness > affix_only.best_fitness && best.fitness > tree_only.best_fitness,
        "joint co-optimization ({:.2}) must beat affix-only ({:.2}) and tree-only ({:.2})",
        best.fitness,
        affix_only.best_fitness,
        tree_only.best_fitness,
    );
}

#[test]
fn link_beam_width_8_beats_greedy_and_enforces_slot_group() {
    let (names, snap) = make_snapshot_with_baseline(
        5500.0, 2500.0, 15_000.0, 75.0, 75.0, 75.0, 60.0, 60_000.0, 12.0,
    );
    let s = |k: &str| sid(&names, k);
    let base_boss = default_boss_params();
    let base_map = default_map_params();

    // Greedy trap:
    // - Family 1 (id 1): +30% More Damage (highest single!)
    // - Family 1 (id 2): +250% Inc CritChance (smaller alone than id 1!)
    // - Family 2 (id 3): +250% CritMultiplier (synergizes massively with id 2, blocked less with id 1?
    //   Wait: id 1 and id 2 share slot_group=1 so picking id 1 greedily LOCKS OUT id 2 forever!)
    // - Families 3..5: solid fillers (+12% More each)
    let supports = vec![
        CandidateEdit {
            id: 1,
            slot_group: 1,
            kind: EditKind::SupportGem,
            cost_divines: 0.0,
            // Standalone: +40% More -> 1.568 (beats BOTH id 2 = 1.384 and id 3 = 1.480 at depth 1!).
            delta: delta_mods(vec![Mod::new(s("Damage"), ModType::More, 40.0, 0, 0, 1)]),
        },
        CandidateEdit {
            id: 2,
            slot_group: 1,
            kind: EditKind::SupportGem,
            cost_divines: 0.0,
            // Standalone: 12% * 3.2 = 38.4% crit -> +23.6% avg dmg (BELOW id 1's +30% More!).
            delta: delta_mods(vec![Mod::new(s("CritChance"), ModType::Inc, 220.0, 0, 0, 2)]),
        },
        CandidateEdit {
            id: 3,
            slot_group: 2,
            kind: EditKind::SupportGem,
            cost_divines: 0.0,
            // Paired with id 2: 38.4% * 4.0 = +153.6% crit bonus -> crushes id 1 + id 3!
            delta: delta_mods(vec![Mod::new(s("CritMultiplier"), ModType::Base, 300.0, 0, 0, 3)]),
        },
        CandidateEdit {
            id: 4,
            slot_group: 3,
            kind: EditKind::SupportGem,
            cost_divines: 0.0,
            delta: delta_mods(vec![Mod::new(s("Damage"), ModType::More, 12.0, 0, 0, 4)]),
        },
        CandidateEdit {
            id: 5,
            slot_group: 4,
            kind: EditKind::SupportGem,
            cost_divines: 0.0,
            delta: delta_mods(vec![Mod::new(s("Damage"), ModType::More, 12.0, 0, 0, 5)]),
        },
        CandidateEdit {
            id: 6,
            slot_group: 5,
            kind: EditKind::SupportGem,
            cost_divines: 0.0,
            delta: delta_mods(vec![Mod::new(s("Damage"), ModType::More, 12.0, 0, 0, 6)]),
        },
        CandidateEdit {
            id: 7,
            slot_group: 5,
            kind: EditKind::SupportGem,
            cost_divines: 0.0,
            delta: delta_mods(vec![Mod::new(s("Damage"), ModType::More, 10.0, 0, 0, 7)]),
        },
    ];

    let cfg_greedy = SearchConfig {
        beam_width: 1,
        link_slots: 5,
        boss_trials: 8,
        map_trials: 12,
        seed: 42,
        ..SearchConfig::default()
    };
    let cfg_beam8 = SearchConfig {
        beam_width: 8,
        link_slots: 5,
        boss_trials: 8,
        map_trials: 12,
        seed: 42,
        ..SearchConfig::default()
    };

    let greedy = search_support_links(&snap, &supports, None, &base_boss, &base_map, &[], &cfg_greedy);
    let beam8 = search_support_links(&snap, &supports, None, &base_boss, &base_map, &[], &cfg_beam8);

    let best8 = &beam8.selections[0];
    let best1 = &greedy.selections[0];
    println!(
        "link_beam: greedy={:.2} {:?} vs beam8={:.2} {:?}",
        best1.fitness, best1.selected_ids, best8.fitness, best8.selected_ids
    );

    // Check slot_group exclusivity across all selected supports.
    let mut used_groups: Vec<u16> = best8
        .selected_indices
        .iter()
        .map(|&i| supports[i].slot_group)
        .collect();
    let raw_len = used_groups.len();
    used_groups.sort_unstable();
    used_groups.dedup();
    assert_eq!(used_groups.len(), raw_len, "duplicate gemFamily slot_group selected!");

    assert!(
        best8.selected_ids.contains(&2) && best8.selected_ids.contains(&3),
        "beam-width-8 must discover synergistic crit pair (2, 3), got {:?}",
        best8.selected_ids
    );
    assert!(
        best8.fitness > best1.fitness,
        "beam-width-8 ({:.2}) must strictly beat greedy ({:.2})",
        best8.fitness,
        best1.fitness
    );
}

#[test]
fn unique_pair_sweep_finds_synergistic_pair_and_respects_slots() {
    let (names, snap) = make_snapshot_with_baseline(
        4400.0, 1800.0, 9000.0, 75.0, 75.0, 75.0, 45.0, 65_000.0, 10.0,
    );
    let s = |k: &str| sid(&names, k);
    let base_boss = default_boss_params();
    let base_map = default_map_params();

    let uniques = vec![
        // Helmet slot 1: strong standalone +28% More Damage
        CandidateEdit {
            id: 201,
            slot_group: 1,
            kind: EditKind::UniqueItem,
            cost_divines: 5.0,
            delta: delta_mods(vec![Mod::new(s("Damage"), ModType::More, 28.0, 0, 0, 201)]),
        },
        // Helmet slot 1: crit helmet (+400% Inc CritChance) — conflicts with 201!
        CandidateEdit {
            id: 202,
            slot_group: 1,
            kind: EditKind::UniqueItem,
            cost_divines: 8.0,
            delta: delta_mods(vec![Mod::new(s("CritChance"), ModType::Inc, 400.0, 0, 0, 202)]),
        },
        // Amulet slot 2: crit amulet (+300% CritMultiplier) — pairs with 202!
        CandidateEdit {
            id: 203,
            slot_group: 2,
            kind: EditKind::UniqueItem,
            cost_divines: 10.0,
            delta: delta_mods(vec![Mod::new(s("CritMultiplier"), ModType::Base, 300.0, 0, 0, 203)]),
        },
    ];

    let cfg = SearchConfig {
        boss_trials: 8,
        map_trials: 12,
        max_unique_pairs: 16,
        seed: 123,
        ..SearchConfig::default()
    };
    let res = sweep_unique_pairs(&snap, &uniques, None, &base_boss, &base_map, &[], &cfg);
    let best = &res.combos[0];
    println!(
        "unique_pairs: best={:.2} ids={:?} cost={} div",
        best.fitness, best.selected_ids, best.cost_divines
    );
    assert_eq!(best.selected_ids, vec![202, 203], "must pick synergistic helmet+amulet pair");
    let best_single = res
        .combos
        .iter()
        .filter(|c| c.selected_ids.len() == 1)
        .map(|c| c.fitness)
        .fold(f64::NEG_INFINITY, f64::max);
    assert!(best.fitness > best_single, "pair must beat every single unique");
}

struct MockMegabatchProvider {
    calls: usize,
    max_batch: usize,
}

impl GpuBatchScoreProvider for MockMegabatchProvider {
    fn score_batch(
        &mut self,
        stats: &[EvalStats],
        playstyle: Playstyle,
        _boss_trials: i32,
        _map_trials: i32,
        _seed: i64,
        out_sim: &mut [SimMetrics],
    ) -> bool {
        self.calls += 1;
        if stats.len() > self.max_batch {
            self.max_batch = stats.len();
        }
        for (i, st) in stats.iter().enumerate() {
            let surv = ((st.ehp - 3000.0) / 14_000.0).clamp(0.0, 1.0);
            let mut m = SimMetrics {
                boss_kill_rate: (st.dps / 300_000.0).clamp(0.0, 1.0),
                boss_deathless_rate: surv,
                boss_one_shot_rate: (1.0 - surv) * 0.5,
                boss_ttk: (8_000_000.0 / st.dps.max(1.0)).min(90.0),
                boss_realized_dps: st.dps * 0.85,
                map_survival_rate: surv,
                map_clear_rate: (0.2 + 0.8 * surv).clamp(0.0, 1.0),
                map_death_rate: 1.0 - surv,
                maps_per_hour: 18.0 + (st.dps / 100_000.0) * 5.0,
                mana_uptime: 0.98,
                sim_fitness: 0.0,
            };
            m.sim_fitness = compute_real_combat_fitness(st, &m, playstyle);
            out_sim[i] = m;
        }
        true
    }
}

#[test]
fn coupled_beam_k8_cpu_and_k64_mock_megabatch_benchmark() {
    let (names, snap) = make_snapshot_with_baseline(
        2600.0, 400.0, 2500.0, 55.0, 55.0, 55.0, -20.0, 60_000.0, 10.0,
    );
    let s = |k: &str| sid(&names, k);
    let (graph, initial_nodes, root_id) = make_star_graph();
    let base_boss = default_boss_params();
    let base_map = default_map_params();

    let tree_cands = vec![
        (10, delta_mods(vec![Mod::new(s("Life"), ModType::Base, 900.0, 0, 0, 10)]), false),
        (11, delta_mods(vec![Mod::new(s("Damage"), ModType::More, 25.0, 0, 0, 11)]), false),
        (12, delta_mods(vec![Mod::new(s("CritChance"), ModType::Inc, 200.0, 0, 0, 12)]), false),
        (13, delta_mods(vec![Mod::new(s("CritMultiplier"), ModType::Base, 180.0, 0, 0, 13)]), false),
        (14, delta_mods(vec![Mod::new(s("Armour"), ModType::Base, 5000.0, 0, 0, 14)]), true),
        (20, delta_mods(vec![Mod::new(s("ElementalResist"), ModType::Base, 20.0, 0, 0, 20)]), false),
    ];

    let supports = vec![
        CandidateEdit {
            id: 1,
            slot_group: 1,
            kind: EditKind::SupportGem,
            cost_divines: 0.0,
            delta: delta_mods(vec![Mod::new(s("Damage"), ModType::More, 35.0, 0, 0, 1)]),
        },
        CandidateEdit {
            id: 2,
            slot_group: 2,
            kind: EditKind::SupportGem,
            cost_divines: 0.0,
            delta: delta_mods(vec![Mod::new(s("Speed"), ModType::Inc, 30.0, 0, 0, 2)]),
        },
        CandidateEdit {
            id: 3,
            slot_group: 3,
            kind: EditKind::SupportGem,
            cost_divines: 0.0,
            delta: delta_mods(vec![Mod::new(s("CritMultiplier"), ModType::Base, 140.0, 0, 0, 3)]),
        },
    ];

    let affixes = vec![
        CandidateEdit {
            id: 101,
            slot_group: 10,
            kind: EditKind::RareAffix,
            cost_divines: 1.0,
            delta: delta_mods(vec![
                Mod::new(s("ChaosResist"), ModType::Base, 65.0, 0, 0, 101),
                Mod::new(s("ElementalResist"), ModType::Base, 25.0, 0, 0, 101),
            ]),
        },
        CandidateEdit {
            id: 102,
            slot_group: 11,
            kind: EditKind::Rune,
            cost_divines: 0.5,
            delta: delta_mods(vec![
                Mod::new(s("Life"), ModType::Base, 1200.0, 0, 0, 102),
                Mod::new(s("Armour"), ModType::Base, 6000.0, 0, 0, 102),
            ]),
        },
        CandidateEdit {
            id: 103,
            slot_group: 10,
            kind: EditKind::RareAffix,
            cost_divines: 1.0,
            delta: delta_mods(vec![Mod::new(s("Damage"), ModType::Inc, 40.0, 0, 0, 103)]),
        },
    ];

    let space = CoupledSearchSpace {
        graph: &graph,
        initial_nodes: &initial_nodes,
        root_id,
        locked_ids: &[1, 2],
        tree_candidates: &tree_cands,
        supports: &supports,
        affixes: &affixes,
        uniques: &[],
    };

    // 1. Real CPU K=8 coupled multi-layer beam benchmark.
    let cfg_cpu = SearchConfig {
        playstyle: Playstyle::Balanced,
        beam_width: 8,
        tree_budget: 5,
        max_hop: 3,
        affix_top_k: 2,
        link_slots: 3,
        boss_trials: 16,
        map_trials: 24,
        rounds: 4,
        seed: 2026,
        ..SearchConfig::default()
    };
    let t0 = Instant::now();
    let cpu_rep = run_coupled_beam(&snap, &space, &base_boss, &base_map, &[], &cfg_cpu);
    let cpu_ms = t0.elapsed().as_secs_f64() * 1000.0;
    let cpu_evals_per_s = (cpu_rep.evals_sim as f64) / (cpu_ms / 1000.0).max(1e-9);
    let top = &cpu_rep.best_states[0];
    println!(
        "coupled_beam CPU K=8: {:.2} ms, calcs={}, sim={} ({:.0} evals/s), base_fit={:.2}->best_fit={:.2}, base_surv={:.1}%->best_surv={:.1}%, nodes={:?}, sup={:?}, aff={:?}",
        cpu_ms,
        cpu_rep.evals_calcs,
        cpu_rep.evals_sim,
        cpu_evals_per_s,
        cpu_rep.baseline_fitness,
        cpu_rep.best_fitness,
        cpu_rep.baseline_map_survival * 100.0,
        cpu_rep.best_map_survival * 100.0,
        top.allocated_nodes,
        top.selected_supports,
        top.selected_affixes,
    );

    assert!(cpu_rep.best_fitness > cpu_rep.baseline_fitness + 20.0);
    assert!(cpu_rep.best_map_survival > cpu_rep.baseline_map_survival);
    assert!(top.allocated_nodes.len() > initial_nodes.len(), "must improve tree layer");
    assert!(!top.selected_supports.is_empty(), "must improve support layer");
    assert!(!top.selected_affixes.is_empty(), "must improve affix layer");

    // 2. Mock GPU megabatch K=64 provider benchmark.
    let cfg_gpu = SearchConfig {
        beam_width: 64,
        rounds: 4,
        tree_budget: 5,
        link_slots: 3,
        affix_top_k: 2,
        ..cfg_cpu
    };
    let mut mock = MockMegabatchProvider {
        calls: 0,
        max_batch: 0,
    };
    let t1 = Instant::now();
    let gpu_rep = run_coupled_beam_with_provider(
        &snap, &space, &base_boss, &base_map, &[], &cfg_gpu, &mut mock,
    );
    let gpu_ms = t1.elapsed().as_secs_f64() * 1000.0;
    let gpu_evals_per_s = (gpu_rep.evals_sim as f64) / (gpu_ms / 1000.0).max(1e-9);
    println!(
        "coupled_beam GPU-mock K=64: {:.2} ms, calls={}, max_batch={}, calcs={}, sim={} ({:.0} evals/s), best_fit={:.2}",
        gpu_ms,
        mock.calls,
        mock.max_batch,
        gpu_rep.evals_calcs,
        gpu_rep.evals_sim,
        gpu_evals_per_s,
        gpu_rep.best_fitness,
    );
    assert!(mock.calls >= 2);
    assert!(mock.max_batch >= 16);
    assert!(gpu_rep.best_fitness > gpu_rep.baseline_fitness);
}

#[test]
fn merge_deltas_dedups_skips_and_shifts_tag_offsets() {
    let d1 = CandidateDelta {
        add_mods: vec![Mod::new(1, ModType::Inc, 10.0, 0, 0, 1).with_tags(0, 1)],
        add_tags: vec![ModTag::ConditionAny {
            start: 0,
            len: 1,
            neg: false,
        }],
        add_var_lists: vec![7],
        add_ramps: vec![(0.0, 1.0)],
        skip_base_indices: vec![3, 1, 2],
        skip_source_ids: vec![10, 5],
        ..CandidateDelta::default()
    };
    let d2 = CandidateDelta {
        add_mods: vec![Mod::new(2, ModType::Inc, 20.0, 0, 0, 2).with_tags(0, 2)],
        add_tags: vec![
            ModTag::ConditionAny {
                start: 0,
                len: 1,
                neg: false,
            },
            ModTag::DistanceRamp { start: 0, len: 1 },
        ],
        add_var_lists: vec![9],
        add_ramps: vec![(2.0, 3.0)],
        skip_base_indices: vec![2, 4],
        skip_source_ids: vec![5, 11],
        ..CandidateDelta::default()
    };
    let merged = merge_deltas(&[&d1, &d2]);
    assert_eq!(merged.add_mods.len(), 2);
    assert_eq!(merged.add_mods[0].tag_off, 0);
    assert_eq!(merged.add_mods[1].tag_off, 1);
    assert_eq!(merged.skip_base_indices, vec![1, 2, 3, 4]);
    assert_eq!(merged.skip_source_ids, vec![5, 10, 11]);
    assert_eq!(
        merged.add_tags[1],
        ModTag::ConditionAny {
            start: 1,
            len: 1,
            neg: false
        }
    );
    assert_eq!(
        merged.add_tags[2],
        ModTag::DistanceRamp { start: 1, len: 1 }
    );
}

#[test]
fn eval_stats_from_full_calc_forwards_oracle_guards() {
    use poe2_calcs::{FullCalcOutput, ORACLE_MINION_OFFENCE, ORACLE_MULTI_FULL_DPS};

    let clean = FullCalcOutput {
        effective_dps: 123_456.0,
        total_ehp: 50_000.0,
        needs_oracle: false,
        oracle_reasons: 0,
        ..FullCalcOutput::default()
    };
    let clean_stats = EvalStats::from_full_calc(&clean);
    assert!(!clean_stats.needs_oracle);
    assert_eq!(clean_stats.guard_reasons, 0);

    let minion = FullCalcOutput {
        needs_oracle: true,
        oracle_reasons: ORACLE_MINION_OFFENCE,
        ..FullCalcOutput::default()
    };
    let minion_stats = EvalStats::from_full_calc(&minion);
    assert!(minion_stats.needs_oracle);
    assert_eq!(minion_stats.guard_reasons, ORACLE_MINION_OFFENCE);

    let combined = FullCalcOutput {
        needs_oracle: true,
        oracle_reasons: ORACLE_MINION_OFFENCE | ORACLE_MULTI_FULL_DPS,
        ..FullCalcOutput::default()
    };
    let combined_stats = EvalStats::from_full_calc(&combined);
    assert!(combined_stats.needs_oracle);
    assert_eq!(
        combined_stats.guard_reasons,
        ORACLE_MINION_OFFENCE | ORACLE_MULTI_FULL_DPS
    );
}

#[test]
fn unique_swap_with_skip_source_ids_subtracts_replaced_item_mods_cleanly() {
    use poe2_moddb::DeltaScratch;
    use poe2_search::{eval_stats_from_snapshot, Edit};

    let names = make_stat_names();
    let s = |k: &str| sid(&names, k);

    // Baseline has:
    // - source 1 (character + tree + other gear)
    // - source 42 (equipped rare Body Armour: +1200 Life, +40% FireResist, +40% Inc Damage)
    // - source 43 (equipped rare Helmet: +300 Life, +25% ColdResist)
    let player_mods = vec![
        Mod::new(s("Str"), ModType::Base, 100.0, 0, 0, 1),
        Mod::new(s("Dex"), ModType::Base, 80.0, 0, 0, 1),
        Mod::new(s("Int"), ModType::Base, 80.0, 0, 0, 1),
        Mod::new(s("Life"), ModType::Base, 3000.0, 0, 0, 1),
        Mod::new(s("Life"), ModType::Base, 1200.0, 0, 0, 42),
        Mod::new(s("Life"), ModType::Base, 300.0, 0, 0, 43),
        Mod::new(s("Mana"), ModType::Base, 600.0, 0, 0, 1),
        Mod::new(s("EnergyShield"), ModType::Base, 500.0, 0, 0, 1),
        Mod::new(s("Spirit"), ModType::Base, 100.0, 0, 0, 1),
        Mod::new(s("Armour"), ModType::Base, 6000.0, 0, 0, 1),
        Mod::new(s("Evasion"), ModType::Base, 500.0, 0, 0, 1),
        Mod::new(s("FireResist"), ModType::Base, 35.0, 0, 0, 1),
        Mod::new(s("FireResist"), ModType::Base, 40.0, 0, 0, 42),
        Mod::new(s("ColdResist"), ModType::Base, 50.0, 0, 0, 1),
        Mod::new(s("ColdResist"), ModType::Base, 25.0, 0, 0, 43),
        Mod::new(s("LightningResist"), ModType::Base, 75.0, 0, 0, 1),
        Mod::new(s("ChaosResist"), ModType::Base, 45.0, 0, 0, 1),
        Mod::new(s("Damage"), ModType::Inc, 100.0, 0, 0, 1),
        Mod::new(s("Damage"), ModType::Inc, 40.0, 0, 0, 42),
        Mod::new(s("CritChance"), ModType::Inc, 0.0, 0, 0, 1),
        Mod::new(s("CritMultiplier"), ModType::Base, 100.0, 0, 0, 1),
        Mod::new(s("Speed"), ModType::Inc, 20.0, 0, 0, 1),
        Mod::new(s("Accuracy"), ModType::Base, 2000.0, 0, 0, 1),
        Mod::new(s("ManaRegen"), ModType::Inc, 50.0, 0, 0, 1),
    ];
    let player_db = ModDB::from_mods(names.len(), player_mods, vec![], vec![], vec![]);
    let skill_db = ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]);
    let enemy_db = ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]);

    let ctx = EvalContext {
        flags: ModFlag::Attack | ModFlag::Hit | ModFlag::Melee | ModFlag::Weapon,
        kw_flags: KeywordFlag::Attack | KeywordFlag::Physical | KeywordFlag::Hit,
        ..EvalContext::default()
    };
    let mut skill_meta = SkillMeta::default();
    skill_meta.is_attack = true;
    skill_meta.is_melee = true;
    skill_meta.mod_flags = ctx.flags;
    skill_meta.kw_flags = ctx.kw_flags;
    skill_meta.base_min = [40_000.0, 0.0, 0.0, 0.0, 0.0];
    skill_meta.base_max = [60_000.0, 0.0, 0.0, 0.0, 0.0];
    skill_meta.summed_min = skill_meta.base_min;
    skill_meta.summed_max = skill_meta.base_max;
    skill_meta.hit_avg = [120_000.0, 0.0, 0.0, 0.0, 0.0];
    skill_meta.base_crit = 10.0;
    skill_meta.base_time = 0.5;
    skill_meta.enemy_evasion = 200.0;
    skill_meta.enemy_accuracy = 500.0;

    let life = 4500.0;
    let es = 500.0;
    let pool = life + es;
    let mut b = BaselineOutputs::default();
    b.str_val = 100.0;
    b.dex_val = 80.0;
    b.int_val = 80.0;
    b.life = life;
    b.mana = 600.0;
    b.energy_shield = es;
    b.gear_armour = 6000.0;
    b.armour = 6000.0;
    b.evasion = 500.0;
    b.spirit = 100.0;
    b.spirit_unreserved = 100.0;
    b.resist = [0.0, 75.0, 75.0, 75.0, 45.0];
    b.resist_total = b.resist;
    b.resist_max = [0.0, 75.0, 75.0, 75.0, 75.0];
    b.total_hit_pool = [pool, pool, pool, pool, life + es * 0.5];
    b.enemy_damage = [500.0, 200.0, 200.0, 200.0, 100.0];
    b.total_enemy_damage_in = 1200.0;
    b.max_hit = [6000.0, 20_000.0, 20_000.0, 20_000.0, 8600.0];
    b.total_ehp = pool * 2.2;
    b.accuracy = 2000.0;
    b.accuracy_hit_chance = player_hit_chance(200.0, 2000.0);
    b.hit_chance = b.accuracy_hit_chance;
    b.crit_chance = 10.0;
    b.crit_multiplier = 2.0;
    b.speed = 2.4;
    b.average_hit = 120_000.0 * 1.1;
    b.average_damage = b.average_hit;
    b.total_dps = b.average_damage * b.speed;
    b.combined_dps = b.total_dps;
    b.mana_regen_recovery = 90.0;
    b.mana_cost = 25.0;

    let snap = BuildSnapshot::new(
        names.clone(),
        player_db,
        skill_db,
        enemy_db,
        ctx,
        skill_meta,
        b,
        vec![],
    );

    // 1. Direct verification: replacing source 42 (-1200 Life, -40 FireRes, -40% Inc Damage)
    //    with a weaker unique (+400 Life, +10% Inc Damage).
    let weak_unique_no_skip = delta_mods(vec![
        Mod::new(s("Life"), ModType::Base, 400.0, 0, 0, 999),
        Mod::new(s("Damage"), ModType::Inc, 10.0, 0, 0, 999),
    ]);
    let weak_unique_edit = Edit {
        id: 1,
        slot_group: 1,
        kind: EditKind::UniqueItem,
        cost_divines: 2.0,
        delta: weak_unique_no_skip.clone(),
    }
    .with_skip_source_ids(vec![42]);

    let mut scratch = DeltaScratch::default();
    let st_double = eval_stats_from_snapshot(&snap, &weak_unique_no_skip, &mut scratch);
    let st_clean = eval_stats_from_snapshot(&snap, &weak_unique_edit.delta, &mut scratch);

    // Without skip_source_ids: double-counts (+400 Life on top of 4500 -> 4900, FireRes stays 75).
    assert!(
        (st_double.life - 4900.0).abs() < 1.0,
        "expected double-counted life=4900, got {}",
        st_double.life
    );
    assert!(
        (st_double.resists[3] - 75.0).abs() < 1e-6,
        "expected double-counted fire res=75, got {}",
        st_double.resists[3]
    );
    // With skip_source_ids=[42]: subtracts old Body Armour (-1200 Life, -40 FireRes, -40% Inc Dmg)!
    assert!(
        (st_clean.life - 3700.0).abs() < 1.0,
        "expected clean replaced life=3700 (4500-1200+400), got {}",
        st_clean.life
    );
    assert!(
        (st_clean.resists[3] - 35.0).abs() < 1e-6,
        "expected clean replaced fire res=35 (75-40), got {}",
        st_clean.resists[3]
    );
    assert!(
        st_clean.dps < snap.baseline.combined_dps,
        "replacing +40% Inc Damage chest with +10% Inc Damage must lower DPS ({} vs {})",
        st_clean.dps,
        snap.baseline.combined_dps
    );

    // 2. Coupled beam with `skip_source_ids` + `max_unique_pairs > 0`:
    //    - Unique 1 (slot 1, skips 42): weak chest that loses 800 Life & 40 FireRes -> MUST BE REJECTED!
    //    - Unique 2 (slot 1, skips 42): strong chest (+1300 Life, +40 FireRes, +350% CritChance)
    //    - Unique 3 (slot 2, skips 43): strong helm (+350 Life, +25 ColdRes, +260% CritMult)
    let strong_chest = Edit {
        id: 2,
        slot_group: 1,
        kind: EditKind::UniqueItem,
        cost_divines: 10.0,
        delta: delta_mods(vec![
            Mod::new(s("Life"), ModType::Base, 1300.0, 0, 0, 998),
            Mod::new(s("FireResist"), ModType::Base, 40.0, 0, 0, 998),
            Mod::new(s("Damage"), ModType::Inc, 40.0, 0, 0, 998),
            Mod::new(s("CritChance"), ModType::Inc, 350.0, 0, 0, 998),
        ]),
    }
    .with_skip_source_ids(vec![42]);
    let strong_helm = Edit {
        id: 3,
        slot_group: 2,
        kind: EditKind::UniqueItem,
        cost_divines: 8.0,
        delta: delta_mods(vec![
            Mod::new(s("Life"), ModType::Base, 350.0, 0, 0, 997),
            Mod::new(s("ColdResist"), ModType::Base, 25.0, 0, 0, 997),
            Mod::new(s("CritMultiplier"), ModType::Base, 260.0, 0, 0, 997),
        ]),
    }
    .with_skip_source_ids(vec![43]);

    let (graph, initial_nodes, root_id) = make_star_graph();
    let base_boss = default_boss_params();
    let base_map = default_map_params();
    let uniques = vec![weak_unique_edit, strong_chest, strong_helm];
    let space = CoupledSearchSpace {
        graph: &graph,
        initial_nodes: &initial_nodes,
        root_id,
        locked_ids: &[1, 2],
        tree_candidates: &[],
        supports: &[],
        affixes: &[],
        uniques: &uniques,
    };
    let cfg = SearchConfig {
        playstyle: Playstyle::Balanced,
        beam_width: 8,
        rounds: 1,
        max_unique_pairs: 16,
        boss_trials: 8,
        map_trials: 12,
        seed: 777,
        ..SearchConfig::default()
    };
    let rep = run_coupled_beam(&snap, &space, &base_boss, &base_map, &[], &cfg);
    let top = &rep.best_states[0];
    // Even in round=1, bounded unique-pair sweep discovers (strong_chest=idx 1, strong_helm=idx 2)
    // while subtracting BOTH sources 42 & 43 (net life = 4500 - 1200 - 300 + 1300 + 350 = 4650)!
    assert_eq!(
        top.selected_uniques,
        vec![1, 2],
        "coupled beam must pick synergistic strong pair [1, 2] and reject weak unique 0, got {:?}",
        top.selected_uniques
    );
    assert!(
        (top.stats.life - 4650.0).abs() < 1.0,
        "pair must subtract BOTH replaced slots (4500-1200-300+1300+350=4650), got {}",
        top.stats.life
    );
}

#[test]
fn test_verified_rules_zero_unverified_credit_and_exact_prereqs() {
    use poe2_search::{
        apply_verified_rules, spark_boss_hit_multiplier, VerifiedRulesConfig, VerifiedSkillMeta,
        ARCHETYPE_DOEDRE_TOADS, ARCHETYPE_ETHEREAL_KNIVES, ARCHETYPE_GREENTUSK_SPENDER,
        ARCHETYPE_OTHER_ATTACK, ARCHETYPE_SPARK, PREREQ_DOEDRE_UNDOING,
        PREREQ_ENERGY_SECOND_DRIVER, PREREQ_GREENTUSK_PARRY_SOURCE, PREREQ_GREENTUSK_SINGLE_CHARGE,
        PREREQ_HERALD_OF_CHAYULA, PREREQ_IMMINENT_DOOM, PREREQ_NO_OTHER_CURSES,
        PREREQ_SPARK_INELIGIBLE, PREREQ_SPELL_CASCADE, RULE_DOEDRE_TOADS,
        RULE_ENERGY_SECOND_DRIVER, RULE_ENERGY_TRIGGERED_SPELL, RULE_GREENTUSK_PAIR_REFILL,
        RULE_HERALD_CHAYULA_DECAY_EK, RULE_SPARK_REPEAT_HITS,
    };

    // Default config MUST have enabled_mask == 0 (never hardcoded on!)
    let off = VerifiedRulesConfig::default();
    assert_eq!(off.enabled_mask, 0);

    // 1. Spark repeat hits (R=13m bounded arena)
    let spark_base = EvalStats {
        dps: 120_000.0, // 100k hit + 20k ignite
        speed: 3.0,
        mana: 1000.0,
        mana_regen: 200.0,
        mana_cost: 40.0,
        verified_meta: VerifiedSkillMeta {
            archetype: ARCHETYPE_SPARK,
            ignite_dps: 20_000.0,
            skill_duration_s: 4.5,
            proj_speed_mod: 1.8,
            proj_count: 14.0,
            ..VerifiedSkillMeta::default()
        },
        ..EvalStats::default()
    };
    // Flag bit == 0 -> exact 1.0x (zero unverified credit!)
    assert_eq!(apply_verified_rules(&spark_base, &off).dps, spark_base.dps);
    // Flag bit == 1 -> applies exact spark_boss_hit_multiplier to hit DPS ONLY (Ignite unchanged!)
    let spark_on = VerifiedRulesConfig {
        enabled_mask: RULE_SPARK_REPEAT_HITS,
        ..VerifiedRulesConfig::default()
    };
    let mult = spark_boss_hit_multiplier(4.5, 1.8, 14.0, 13.0);
    assert!(mult > 1.5 && mult <= 5.0, "spark mult={mult}");
    let spark_adj = apply_verified_rules(&spark_base, &spark_on);
    let expected_spark_dps = 100_000.0 * mult + 20_000.0;
    assert!((spark_adj.dps - expected_spark_dps).abs() < 1e-6);
    // Spark repeat scaling must NEVER multiply unrelated secondary FullDPS skills (aux_a = main.own_dps)
    let mut spark_with_sec = spark_base;
    spark_with_sec.dps = 170_000.0; // 120k Spark (100k hit + 20k ignite) + 50k secondary skill
    spark_with_sec.verified_meta.aux_a = 120_000.0;
    let spark_sec_adj = apply_verified_rules(&spark_with_sec, &spark_on);
    assert!((spark_sec_adj.dps - (100_000.0 * mult + 20_000.0 + 50_000.0)).abs() < 1e-6);
    // Cold-Infused / Totem / Triggered Spark (`PREREQ_SPARK_INELIGIBLE`) earns 1.0x!
    let mut spark_inel = spark_base;
    spark_inel.verified_meta.prereq_flags |= PREREQ_SPARK_INELIGIBLE;
    assert_eq!(apply_verified_rules(&spark_inel, &spark_on).dps, spark_inel.dps);

    // 2. Energy triggered spell (main driver + budgeted 2nd driver)
    let coea_base = EvalStats {
        dps: 100_000.0,
        speed: 2.0,
        mana: 1000.0,
        mana_regen: 300.0,
        mana_cost: 30.0,
        verified_meta: VerifiedSkillMeta {
            trigger_rate: 1.5,
            trigger_avg_dmg: 80_000.0,
            trigger_mana_cost: 60.0,
            trigger_cooldown_s: 0.25,
            ..VerifiedSkillMeta::default()
        },
        ..EvalStats::default()
    };
    assert_eq!(apply_verified_rules(&coea_base, &off).dps, 100_000.0);
    let coea_on = VerifiedRulesConfig {
        enabled_mask: RULE_ENERGY_TRIGGERED_SPELL,
        ..VerifiedRulesConfig::default()
    };
    let coea_adj = apply_verified_rules(&coea_base, &coea_on);
    // Adds 1.5 * 80k = 120k DPS and charges 1.5 * 60 / 2.0 = +45 Mana per main use!
    assert!((coea_adj.dps - 220_000.0).abs() < 1e-6);
    assert!((coea_adj.mana_cost - 75.0).abs() < 1e-6);

    // Second-driver budgeted requires separate RULE_ENERGY_SECOND_DRIVER bit!
    let mut rich_2nd = coea_base;
    rich_2nd.verified_meta.prereq_flags = PREREQ_ENERGY_SECOND_DRIVER;
    rich_2nd.verified_meta.driver_action_rate = 3.0;
    rich_2nd.verified_meta.driver_mana_cost = 10.0;
    rich_2nd.verified_meta.trigger_mana_cost = 20.0;
    rich_2nd.verified_meta.trigger_avg_dmg = 250_000.0;
    // Main bit alone (`RULE_ENERGY_TRIGGERED_SPELL`) MUST NOT grant 2nd-driver credit!
    assert_eq!(apply_verified_rules(&rich_2nd, &coea_on).dps, rich_2nd.dps);
    let coea_2nd_on = VerifiedRulesConfig {
        enabled_mask: RULE_ENERGY_TRIGGERED_SPELL | RULE_ENERGY_SECOND_DRIVER,
        ..VerifiedRulesConfig::default()
    };
    assert!(apply_verified_rules(&rich_2nd, &coea_2nd_on).dps > rich_2nd.dps);

    // Second-driver budgeted: mana-starved build gets zero free Energy even with RULE_ENERGY_SECOND_DRIVER!
    let mut starved_2nd = coea_base;
    starved_2nd.mana = 50.0;
    starved_2nd.mana_regen = 5.0;
    starved_2nd.verified_meta.prereq_flags = PREREQ_ENERGY_SECOND_DRIVER;
    starved_2nd.verified_meta.driver_action_rate = 3.0;
    starved_2nd.verified_meta.driver_mana_cost = 100.0;
    starved_2nd.verified_meta.trigger_mana_cost = 200.0;
    starved_2nd.verified_meta.trigger_avg_dmg = 120_000.0;
    let starved_adj = apply_verified_rules(&starved_2nd, &coea_2nd_on);
    assert_eq!(starved_adj.dps, starved_2nd.dps);

    // 3. Doedre's Undoing + Imminent Doom + Spell Cascade
    let toads_base = EvalStats {
        dps: 400_000.0, // PoB listed 4 explosions/s * 2 areas = 8/s @ 50k/burst
        speed: 8.0,
        mana_cost: 0.0,
        verified_meta: VerifiedSkillMeta {
            archetype: ARCHETYPE_DOEDRE_TOADS,
            prereq_flags: PREREQ_DOEDRE_UNDOING
                | PREREQ_IMMINENT_DOOM
                | PREREQ_SPELL_CASCADE
                | PREREQ_NO_OTHER_CURSES,
            aux_a: 2.0,      // areas
            aux_b: 2.5,      // curse cast rate
            aux_c: 0.0,      // activation delay == 0 (Windscream)
            aux_d: 100_000.0,// Doom Blast average hit
            aux_e: 2.0,      // area limit <= 2.0
            aux_f: 60.0,     // curse mana cost per cast
            ..VerifiedSkillMeta::default()
        },
        ..EvalStats::default()
    };
    // Rule closed (`off`) -> MUST zero raw PoB2 8/s toad DPS (matching Python `toads.py::price`)!
    assert_eq!(apply_verified_rules(&toads_base, &off).dps, 0.0);
    let toads_on = VerifiedRulesConfig {
        enabled_mask: RULE_DOEDRE_TOADS,
        ..VerifiedRulesConfig::default()
    };
    let toads_adj = apply_verified_rules(&toads_base, &toads_on);
    // rate = min(2 * 1.35, 4 * 2.5) = 2.70; share = 2.70 / 8.0; doom = min(2.5, 2.7) * 0.70 * 100k = 175k
    let expected_toads = 400_000.0 * (2.70 / 8.0) + 2.5 * 0.70 * 100_000.0;
    assert!((toads_adj.dps - expected_toads).abs() < 1e-4, "got {}", toads_adj.dps);
    assert!((toads_adj.mana_cost - 60.0 * (2.5 / 2.70)).abs() < 1e-4);

    // Missing Windscream (delay > 0) -> MUST zero raw PoB2 toad DPS (matching Python `toads.py::price`)!
    let mut delayed_toads = toads_base;
    delayed_toads.verified_meta.aux_c = 1.5;
    assert_eq!(apply_verified_rules(&delayed_toads, &toads_on).dps, 0.0);

    // Missing Spell Cascade -> Toads still pay bursts, but Doom Blast earns 0!
    let mut no_cascade = toads_base;
    no_cascade.verified_meta.prereq_flags &= !PREREQ_SPELL_CASCADE;
    let no_cascade_adj = apply_verified_rules(&no_cascade, &toads_on);
    assert!((no_cascade_adj.dps - 400_000.0 * (2.70 / 8.0)).abs() < 1e-4);

    // 4. Greentusk Pair Refill (single-charge Glacial Lance)
    let gt_base = EvalStats {
        dps: 100_000.0,
        speed: 2.0,
        mana_cost: 20.0,
        verified_meta: VerifiedSkillMeta {
            archetype: ARCHETYPE_GREENTUSK_SPENDER,
            prereq_flags: PREREQ_GREENTUSK_PARRY_SOURCE | PREREQ_GREENTUSK_SINGLE_CHARGE,
            aux_a: 1.0,  // required charges
            aux_b: 1.0,  // charges per refill
            aux_c: 2.0,  // refill speed (0.5s setup)
            aux_d: 100.0,// 100% hit chance
            aux_e: 0.25, // swap_s (2*0.25 + 0.90 = 1.40s swap+pause)
            aux_f: 15.0, // refill mana
            aux_g: 8.0,  // 8x charged damage gain
            ..VerifiedSkillMeta::default()
        },
        ..EvalStats::default()
    };
    assert_eq!(apply_verified_rules(&gt_base, &off).dps, 100_000.0);
    let gt_on = VerifiedRulesConfig {
        enabled_mask: RULE_GREENTUSK_PAIR_REFILL,
        ..VerifiedRulesConfig::default()
    };
    let gt_adj = apply_verified_rules(&gt_base, &gt_on);
    // attack=0.5s, setup=0.5s, swap=1.4s -> period=2.4s, uptime=0.5/2.4 -> net = 8 * 0.5/2.4 = 1.6667x
    assert!((gt_adj.dps - 100_000.0 * (8.0 * 0.5 / 2.4)).abs() < 1e-3);
    assert!((gt_adj.mana_cost - 35.0).abs() < 1e-6);
    // And with PoE2 0.3.0+ zero weapon-swap latency (aux_e = 0.0, matching Python native_funnel.py):
    // attack=0.5s, setup=0.5s, swap=0.9s -> period=1.9s, net = 8 * 0.5/1.9
    let mut gt_zero_swap = gt_base.clone();
    gt_zero_swap.verified_meta.aux_e = 0.0;
    let gt_zero_adj = apply_verified_rules(&gt_zero_swap, &gt_on);
    assert!((gt_zero_adj.dps - 100_000.0 * (8.0 * 0.5 / 1.9)).abs() < 1e-3);
    // Glacial Lance with L16+ Engage (`per = 3.0`): 1 Engage funds 3 Lances (`attack = 3/2.0 = 1.5s`,
    // `period = 1.5 + 0.5 + 0.9 = 2.9s`, `mana = 20 + 15/3 = 25`, `speed = 3/2.9`)!
    let mut gt_three = gt_zero_swap;
    gt_three.verified_meta.aux_b = 3.0;
    let gt_three_adj = apply_verified_rules(&gt_three, &gt_on);
    assert!((gt_three_adj.dps - 100_000.0 * (8.0 * 1.5 / 2.9)).abs() < 1e-3);
    assert!((gt_three_adj.mana_cost - 25.0).abs() < 1e-6);
    assert!((gt_three_adj.speed - (3.0 / 2.9)).abs() < 1e-6);

    // 5. Herald of Chayula Decay — strictly Ethereal Knives (0.25 volley share), ZERO for Whirling Blades!
    let ek_base = EvalStats {
        dps: 100_000.0,
        speed: 2.5,
        hit_chance: 100.0,
        verified_meta: VerifiedSkillMeta {
            archetype: ARCHETYPE_ETHEREAL_KNIVES,
            prereq_flags: PREREQ_HERALD_OF_CHAYULA,
            proj_count: 12.0, // 0.25 * 12 = 3.0 fed hits/volley
            aux_b: 500.0,     // decay_on_hit
            aux_c: 2.0,       // payoff cast rate (0.5s)
            aux_d: 50.0,      // blast dmg per 1.0 accumulated decay
            aux_e: 6.0,       // volley overlap
            ..VerifiedSkillMeta::default()
        },
        ..EvalStats::default()
    };
    let ek_on = VerifiedRulesConfig {
        enabled_mask: RULE_HERALD_CHAYULA_DECAY_EK,
        ..VerifiedRulesConfig::default()
    };
    // Flag bit == 0 -> 0 credit
    assert_eq!(apply_verified_rules(&ek_base, &off).dps, 100_000.0);
    // Flag bit == 1 + Ethereal Knives + Herald of Chayula -> positive verified credit!
    let ek_adj = apply_verified_rules(&ek_base, &ek_on);
    assert!(ek_adj.dps > ek_base.dps * 1.2, "ek_adj.dps={}", ek_adj.dps);
    // Missing prerequisite: Whirling Blades (`ARCHETYPE_OTHER_ATTACK`) MUST earn 0 credit!
    let mut whirling = ek_base;
    whirling.verified_meta.archetype = ARCHETYPE_OTHER_ATTACK;
    assert_eq!(
        apply_verified_rules(&whirling, &ek_on).dps,
        whirling.dps,
        "Whirling Blades must earn ZERO credit under herald_of_chayula_decay_any_attack!"
    );
    // Missing Herald of Chayula prerequisite -> 0 credit!
    let mut no_herald = ek_base;
    no_herald.verified_meta.prereq_flags = 0;
    assert_eq!(apply_verified_rules(&no_herald, &ek_on).dps, no_herald.dps);
}

#[test]
fn phased_form_and_not_hit_recently_update_sim_params_on_mutations() {
    use poe2_search::{
        default_boss_params, default_map_params, eval_stats_to_boss_params,
        eval_stats_to_map_params,
    };

    let base_boss = default_boss_params();
    let base_map = default_map_params();
    assert_eq!(base_boss.stagger_echo_ratio, 0.0);
    assert_eq!(base_map.has_stagger, 0);

    // 1. Mutated tree adding Chronomancer Phased Form (30% Hit stagger over 4 s)
    let phased = EvalStats {
        dps: 200_000.0,
        ehp: 20_000.0,
        life: 3_000.0,
        mana: 800.0,
        es: 1_500.0,
        phys_max_hit: 8_000.0,
        ele_max_hit: 20_000.0,
        chaos_max_hit: 10_000.0,
        resists: [0.0, 75.0, 75.0, 75.0, 50.0],
        stagger_delay_pct: 30.0,
        post_hit_flags: 0, // Hit stagger (not DoT)
        evasion_after_hit: 1.0,
        damage_taken_after_hit: 1.0,
        ..EvalStats::default()
    };
    let bp_phased = eval_stats_to_boss_params(&phased, &base_boss);
    let mp_phased = eval_stats_to_map_params(&phased, &base_map);
    assert!((bp_phased.stagger_echo_ratio - (30.0 / 70.0)).abs() < 1e-9);
    assert_eq!(bp_phased.stagger_delay_s, 4.0);
    assert_eq!(bp_phased.stagger_is_dot, 0);
    assert_eq!(mp_phased.has_stagger, 1);
    assert!((mp_phased.prevented_ratio - (30.0 / 70.0)).abs() < 1e-9);
    assert_eq!(mp_phased.stagger_seconds, 4.0);

    // 2. Mutated gear/tree adding Hyrri's Ire + Vow of Naoma + Bait and Switch
    let cond_build = EvalStats {
        dps: 200_000.0,
        ehp: 40_000.0,
        life: 3_000.0,
        mana: 800.0,
        es: 500.0,
        evasion: 20_000.0,
        evade_chance: 60.0,
        deflect_chance: 100.0,
        phys_max_hit: 12_000.0,
        ele_max_hit: 25_000.0,
        chaos_max_hit: 10_000.0,
        resists: [0.0, 75.0, 75.0, 75.0, 50.0],
        evasion_after_hit: 0.5,
        damage_taken_after_hit: 1.6667,
        post_hit_flags: 2, // deflect_after_hit populated (0.0%)
        deflect_after_hit: 0.0,
        ..EvalStats::default()
    };
    let bp_cond = eval_stats_to_boss_params(&cond_build, &base_boss);
    let mp_cond = eval_stats_to_map_params(&cond_build, &base_map);
    assert!((bp_cond.calm_evade - 0.60).abs() < 1e-6);
    assert!(bp_cond.hit_evade > 0.35 && bp_cond.hit_evade < 0.50);
    assert_eq!(bp_cond.calm_deflect, 0.0, "100% deflect already baked into max_hit");
    assert_eq!(bp_cond.hit_deflect, 0.0, "Bait and Switch drops to 0% after deflected hit");
    assert!((bp_cond.hit_taken - 1.6667).abs() < 1e-6);
    assert!((mp_cond.hit_evade - bp_cond.hit_evade).abs() < 1e-9);
    assert_eq!(mp_cond.calm_deflect, 0.0);
    assert_eq!(mp_cond.hit_deflect, 0.0);
    assert!((mp_cond.hit_taken - 1.6667).abs() < 1e-6);
}
