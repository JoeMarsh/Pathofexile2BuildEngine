//! Comprehensive unit tests for every `poe2_calcs` module (`calc_tools`, `calc_active_skill`,
//! `calc_triggers`, `calc_setup`, `calc_perform`, `calc_defence`, `calc_offence`, `calcs`).

use poe2_calcs::{
    apply_conversion_and_gain_matrix, armour_reduction_f, build_conversion_table,
    calc_cooldown_alignment_impact, calc_meta_gem_trigger, calc_socketed_skill_energy,
    calc_trigger_rate, deflect_chance, monster_hit_chance, player_hit_chance, rel_err,
    run_full_calc, run_full_calc_from_snapshot, ActiveSkillConfig, CalcEnv, FullDpsAccumulator,
    MetaTriggerInput, MetaTriggerKind, RawEnvInputs, RawEnvOverrides, TriggerInput,
    SERVER_TICK_RATE, SERVER_TICK_TIME,
};
use poe2_moddb::{
    BaselineOutputs, BuildSnapshot, ConversionMatrix, EvalContext, Mod, ModDB, ModFlag, ModTag,
    ModType, SkillMeta, WellKnownStats,
};

fn make_names() -> Vec<String> {
    [
        "Str",
        "Dex",
        "Int",
        "AllAttributes",
        "Life",
        "ExtraLife",
        "LifeTotal",
        "Mana",
        "ExtraMana",
        "ManaTotal",
        "EnergyShield",
        "EnergyShieldTotal",
        "Ward",
        "WardTotal",
        "Spirit",
        "SpiritTotal",
        "Armour",
        "Evasion",
        "ArmourAndEvasion",
        "Defences",
        "DeflectionRating",
        "EvasionGainAsDeflection",
        "DeflectEffect",
        "BlockChance",
        "BlockChanceMax",
        "BaseBlockChanceMax",
        "SpellBlockChance",
        "SpellBlockChanceMax",
        "FireResist",
        "ColdResist",
        "LightningResist",
        "ChaosResist",
        "ElementalResist",
        "FireResistMax",
        "ColdResistMax",
        "LightningResistMax",
        "ChaosResistMax",
        "ElementalResistMax",
        "Damage",
        "PhysicalDamage",
        "ElementalDamage",
        "LightningDamage",
        "ColdDamage",
        "FireDamage",
        "ChaosDamage",
        "CritChance",
        "CritChanceCap",
        "CritMultiplier",
        "Speed",
        "ActionSpeed",
        "Accuracy",
        "HitChance",
        "ManaRegen",
        "ManaRegenPercent",
        "ManaRecoveryRate",
        "LifeRegen",
        "LifeRegenPercent",
        "EnergyShieldRegen",
        "ManaCost",
        "ChaosInoculation",
        "IronReflexes",
        "ChaosNotDoubleESDamage",
        "DamageTakenFromManaBeforeLife",
        "ZealotsOath",
        "BloodMagic",
        "HalvesLifeFromStrength",
        "CritChanceLucky",
        "PhysicalDamageConvertToLightning",
        "PhysicalDamageConvertToFire",
        "PhysicalDamageGainAsChaos",
        "PhysicalDamageTakenAsFire",
        "CooldownRecovery",
        "IgniteChance",
        "BleedChance",
        "PoisonChance",
        "PoisonCanStack",
        "PoisonStacks",
        "PhysicalMin",
        "PhysicalMax",
        "FireMin",
        "FireMax",
        "SpellBlockChanceIsBlockChance",
        "EvasionConvertToArmour",
    ]
    .iter()
    .map(|s| s.to_string())
    .collect()
}

fn sid(names: &[String], name: &str) -> u16 {
    names.iter().position(|s| s == name).unwrap() as u16
}

#[test]
fn test_calc_tools_conversion_cap_and_rounding() {
    use poe2_calcs::calc_tools::{get_gem_stat_requirement, round2, validate_convert};
    let (frac, rem) = validate_convert(&[0.0, 60.0, 60.0, 0.0, 0.0], 0);
    assert!((frac[1] - 0.5).abs() < 1e-12);
    assert!((frac[2] - 0.5).abs() < 1e-12);
    assert!((rem - 0.0).abs() < 1e-12);

    let (frac2, rem2) = validate_convert(&[0.0, 25.0, 0.0, 50.0, 0.0], 0);
    assert!((frac2[1] - 0.25).abs() < 1e-12);
    assert!((frac2[3] - 0.50).abs() < 1e-12);
    assert!((rem2 - 0.25).abs() < 1e-12);

    assert_eq!(round2(1.235), 1.24);
    assert!(get_gem_stat_requirement(1.0, 100.0, true) == 0.0);
    assert!(get_gem_stat_requirement(20.0, 100.0, false) > 30.0);
}

#[test]
fn test_poe2_non_inheriting_conversion_and_gain() {
    let names = make_names();
    let stats = WellKnownStats::resolve(&names);
    let p_mods = vec![
        Mod::new(sid(&names, "PhysicalDamageConvertToLightning"), ModType::Base, 50.0, 0, 0, 0),
        Mod::new(sid(&names, "PhysicalDamageConvertToFire"), ModType::Base, 50.0, 0, 0, 0),
        Mod::new(sid(&names, "PhysicalDamageGainAsChaos"), ModType::Base, 20.0, 0, 0, 0),
        // Non-inheriting: Physical INC must NOT scale converted Lightning/Fire/Chaos!
        Mod::new(sid(&names, "PhysicalDamage"), ModType::Inc, 200.0, 0, 0, 0),
        Mod::new(sid(&names, "ElementalDamage"), ModType::Inc, 50.0, 0, 0, 0),
    ];
    let player_db = ModDB::from_mods(names.len(), p_mods, vec![], vec![], vec![]);
    let skill_db = ModDB::default();
    let enemy_db = ModDB::default();
    let ctx = EvalContext {
        player_stats: vec![0.0; names.len()],
        ..EvalContext::default()
    };
    let mut skill = ActiveSkillConfig::default();
    skill.base_min = [100.0, 0.0, 0.0, 0.0, 0.0];
    skill.base_max = [100.0, 0.0, 0.0, 0.0, 0.0];
    skill.base_crit = 0.0;
    skill.base_time = 1.0;

    let mut env = CalcEnv::new(
        &names,
        player_db,
        skill_db,
        enemy_db,
        ctx,
        skill,
        RawEnvInputs::default(),
        vec![],
    );
    let pv = env.skill_view();
    let conv = build_conversion_table(&pv, &stats, None);
    let (smin, smax) = apply_conversion_and_gain_matrix(&[100.0, 0.0, 0.0, 0.0, 0.0], &[100.0, 0.0, 0.0, 0.0, 0.0], &conv);
    assert!((smin[0] - 0.0).abs() < 1e-9);
    assert!((smin[1] - 50.0).abs() < 1e-9);
    assert!((smin[3] - 50.0).abs() < 1e-9);
    // Chaos gained from post-conversion? Wait: remain[0]=0, converted[0]=0!
    // Check direct matrix test:
    let mut m = ConversionMatrix::default();
    m.convert[0][1] = 0.5;
    m.convert[0][3] = 0.5;
    m.remain[0] = 0.0;
    m.gain[1][4] = 0.2;
    let (gm, _) = apply_conversion_and_gain_matrix(&[100.0, 0.0, 0.0, 0.0, 0.0], &[100.0, 0.0, 0.0, 0.0, 0.0], &m);
    assert!((gm[4] - 10.0).abs() < 1e-9);
    assert_eq!(smax[1], 50.0);

    let out = run_full_calc(&mut env);
    // Lightning 50 * 1.5 = 75, Fire 50 * 1.5 = 75, Phys 0 (200% phys inc does NOT inherit!)
    assert!((out.offence.hit_min[1] - 75.0).abs() < 1e-6);
    assert!((out.offence.hit_min[3] - 75.0).abs() < 1e-6);
    assert!((out.offence.hit_min[0] - 0.0).abs() < 1e-6);
    assert!((out.total_dps - 150.0).abs() < 1e-6);
}

#[test]
fn test_calc_triggers_tick_quantization_and_meta_energy() {
    use poe2_calcs::calc_tools::effective_cooldown_math;
    // 0.033s server tick rate
    assert!((SERVER_TICK_TIME - 0.033).abs() < 1e-12);
    assert!((SERVER_TICK_RATE - (1.0 / 0.033)).abs() < 1e-9);

    // 0.5s / 1.0 -> 0.5 / 0.033 = 15.1515 -> ceil = 16 ticks = 0.528s
    let (cd, rounded, unrounded) = effective_cooldown_math(0.5, 0.0, 0.0, None, 1.0, 1, 0.0, SERVER_TICK_RATE);
    assert!(rounded);
    assert!((unrounded - 0.5).abs() < 1e-12);
    assert!((cd - 16.0 * 0.033).abs() < 1e-12);

    // Multi-use skips server-tick rounding
    let (cd2, rounded2, _) = effective_cooldown_math(0.5, 0.0, 0.0, None, 1.0, 2, 0.0, SERVER_TICK_RATE);
    assert!(!rounded2);
    assert!((cd2 - 0.5).abs() < 1e-12);

    // Temporalis 0.1s minimum floor
    let (cd3, _, un3) = effective_cooldown_math(1.0, 0.0, -2.0, None, 1.0, 2, 0.0, SERVER_TICK_RATE);
    assert!((un3 - 0.1).abs() < 1e-12);
    assert!((cd3 - 0.1).abs() < 1e-12);

    // Cooldown alignment
    let aligned = calc_cooldown_alignment_impact(4.0, 0.5, 100.0, 0.0);
    assert!(aligned > 0.0 && aligned <= 2.0);
    let tr = calc_trigger_rate(&TriggerInput {
        source_rate: 4.0,
        trigger_chance_pct: 50.0,
        cooldown: poe2_calcs::CooldownResult {
            cooldown: 0.5,
            unrounded_cooldown: 0.5,
            rounded_to_tick: true,
            rate_cap: 2.0,
            no_consume_chance: 0.0,
        },
        ignores_tick_rate: false,
        rate_mult: 1.0,
    });
    assert!(tr.trigger_rate > 0.0 && tr.trigger_rate < aligned);

    // Socketed skill energy: added cast time counts DOUBLE
    let energy = calc_socketed_skill_energy(1.0, 0.5, 10.0);
    assert!((energy - 200.0).abs() < 1e-9);

    // Meta gem Cast on Crit (discard excess): 100 max, 40/event -> ceil(100/40)=3 events/trigger
    let coc = calc_meta_gem_trigger(&MetaTriggerInput {
        kind: MetaTriggerKind::CastOnCrit,
        max_energy: 100.0,
        invocation_capacity: 0.0,
        invocation_cooldown: 0.0,
        base_energy_per_event: 40.0,
        event_rate: 6.0,
        energy_mult: 1.0,
        source_energy_mult: 1.0,
        keep_excess_energy: false,
        refund_chance_pct: 0.0,
        consume_half_chance_pct: 0.0,
        skill_cooldown: 0.0,
        mana_regen_per_sec: 1000.0,
        skill_mana_cost: 50.0,
    });
    assert!((coc.effective_trigger_rate - 2.0).abs() < 1e-9);
    assert!(!coc.mana_limited);

    // Cast on Elemental Ailment (keep excess): 100/40 = 2.5 events/trigger -> 6 / 2.5 = 2.4/s
    let coea = calc_meta_gem_trigger(&MetaTriggerInput {
        kind: MetaTriggerKind::CastOnElementalAilment,
        max_energy: 100.0,
        invocation_capacity: 0.0,
        invocation_cooldown: 0.0,
        base_energy_per_event: 40.0,
        event_rate: 6.0,
        energy_mult: 1.0,
        source_energy_mult: 1.0,
        keep_excess_energy: true,
        refund_chance_pct: 0.0,
        consume_half_chance_pct: 0.0,
        skill_cooldown: 0.0,
        mana_regen_per_sec: 20.0,
        skill_mana_cost: 20.0, // caps at 1.0/s!
    });
    assert!((coea.raw_trigger_rate - 2.4).abs() < 1e-9);
    assert!(coea.mana_limited);
    assert!((coea.effective_trigger_rate - 1.0).abs() < 1e-9);
}

#[test]
fn test_poisoned_baseline_proves_zero_leakage() {
    let names = make_names();
    let p_mods = vec![
        Mod::new(sid(&names, "Str"), ModType::Base, 100.0, 0, 0, 0),
        Mod::new(sid(&names, "Dex"), ModType::Base, 50.0, 0, 0, 0),
        Mod::new(sid(&names, "Int"), ModType::Base, 60.0, 0, 0, 0),
        Mod::new(sid(&names, "Life"), ModType::Base, 500.0, 0, 0, 0),
        Mod::new(sid(&names, "Mana"), ModType::Base, 200.0, 0, 0, 0),
        Mod::new(sid(&names, "FireResist"), ModType::Base, 80.0, 0, 0, 0),
        Mod::new(sid(&names, "ColdResist"), ModType::Base, 50.0, 0, 0, 0),
        Mod::new(sid(&names, "LightningResist"), ModType::Base, 60.0, 0, 0, 0),
        Mod::new(sid(&names, "ChaosResist"), ModType::Base, -20.0, 0, 0, 0),
        Mod::new(sid(&names, "Armour"), ModType::Inc, 100.0, 0, 0, 0),
        Mod::new(sid(&names, "Evasion"), ModType::Inc, 50.0, 0, 0, 0),
        Mod::new(sid(&names, "ManaRegen"), ModType::Base, 0.04, 0, 0, 0).with_tags(0, 1),
    ];
    let tags = vec![ModTag::PercentStat {
        stat_id: sid(&names, "Mana"),
        actor: poe2_moddb::ActorKind::Player,
        percent: 100.0,
        floor: false,
        limit: 0.0,
        has_limit: false,
        limit_total: false,
        base: 0.0,
    }];
    let player_db = ModDB::from_mods(names.len(), p_mods, tags, vec![], vec![]);
    let mut b = BaselineOutputs {
        str_val: f64::NAN,
        dex_val: f64::NAN,
        int_val: f64::NAN,
        life: -999_999.0,
        mana: -999_999.0,
        energy_shield: -999_999.0,
        ward: -999_999.0,
        spirit: -999_999.0,
        armour: -999_999.0,
        evasion: -999_999.0,
        resist: [f64::NAN; 5],
        max_hit: [f64::NAN; 5],
        total_ehp: f64::NAN,
        speed: f64::NAN,
        crit_chance: f64::NAN,
        crit_multiplier: f64::NAN,
        accuracy: f64::NAN,
        hit_chance: f64::NAN,
        average_hit: f64::NAN,
        average_damage: f64::NAN,
        total_dps: f64::NAN,
        combined_dps: f64::NAN,
        full_dps: f64::NAN,
        mana_regen_recovery: f64::NAN,
        // Keep ONLY raw non-derived inputs valid:
        gear_armour: 1000.0,
        gear_evasion: 800.0,
        gear_es: 0.0,
        gear_ward: 0.0,
        enemy_damage: [1000.0, 0.0, 0.0, 0.0, 0.0],
        enemy_damage_mult: [1.0; 5],
        enemy_pen: [0.0; 5],
        enemy_overwhelm: [0.0; 5],
        after_reduction_taken_multi: [1.0; 5],
        taken_flat: [0.0; 5],
        es_bypass: [0.0; 5],
        phys_damage_reduction_max: 90.0,
        damage_category_average: true,
        ..BaselineOutputs::default()
    };
    b.damage_shift = [[0.0; 5]; 5];
    for i in 0..5 {
        b.damage_shift[i][i] = 100.0;
    }
    let sm = SkillMeta {
        is_attack: true,
        is_spell: false,
        mod_flags: ModFlag::Attack | ModFlag::Hit,
        base_min: [100.0, 0.0, 0.0, 0.0, 0.0],
        base_max: [200.0, 0.0, 0.0, 0.0, 0.0],
        base_crit: 10.0,
        crit_chance_cap: 100.0,
        base_time: 0.5,
        enemy_accuracy: 100.0,
        enemy_evasion: 200.0,
        ..SkillMeta::default()
    };
    let snap = BuildSnapshot::new(
        names,
        player_db,
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        sm,
        b,
        vec![],
    );
    let out = run_full_calc_from_snapshot(&snap, &[], &RawEnvOverrides::default());
    assert_eq!(out.str_val, 100.0);
    assert_eq!(out.dex_val, 50.0);
    assert_eq!(out.int_val, 60.0);
    assert_eq!(out.life, 700.0); // 500 + 100*2
    assert_eq!(out.mana, 320.0); // 200 + 60*2
    assert_eq!(out.armour, 2000.0); // 1000 * 2.0
    assert_eq!(out.evasion, 1200.0); // 800 * 1.5
    assert_eq!(out.fire_resist(), 75.0); // 80 clamped to default max 75
    assert_eq!(out.resist_overcap[3], 5.0);
    assert_eq!(out.chaos_resist(), -20.0);
    assert!(out.phys_max_hit() > 700.0 && out.phys_max_hit().is_finite());
    assert!(out.fire_max_hit() == 2800.0); // 700 / 0.25
    assert!(out.total_ehp > 700.0 && out.total_ehp.is_finite());
    assert_eq!(out.accuracy, 300.0); // 50 * 6
    assert!(out.total_dps > 0.0 && out.total_dps.is_finite());
    assert!(out.mana_regen_recovery > 0.0 && out.mana_regen_recovery.is_finite());
}

#[test]
fn test_defence_formulas_ci_chaos_double_es_and_ailments() {
    assert!((armour_reduction_f(1000.0, 100.0) - 50.0).abs() < 1e-12);
    assert_eq!(player_hit_chance(0.0, 100.0), 100.0);
    assert_eq!(monster_hit_chance(0.0, 100.0), 100.0);
    assert!(deflect_chance(1000.0, 100.0) > 0.0);

    let names = make_names();
    let p_mods = vec![
        Mod::new(sid(&names, "Life"), ModType::Base, 1000.0, 0, 0, 0),
        Mod::new(sid(&names, "EnergyShield"), ModType::Base, 1000.0, 0, 0, 0),
        Mod::new(sid(&names, "ChaosResist"), ModType::Base, 0.0, 0, 0, 0),
        Mod::new(sid(&names, "FireResist"), ModType::Base, 0.0, 0, 0, 0),
        Mod::new(sid(&names, "IgniteChance"), ModType::Base, 100.0, 0, 0, 0),
        Mod::new(sid(&names, "PoisonChance"), ModType::Base, 100.0, 0, 0, 0),
        Mod::new(sid(&names, "PoisonCanStack"), ModType::Flag, 1.0, 0, 0, 0),
        Mod::new(sid(&names, "PoisonStacks"), ModType::Base, 2.0, 0, 0, 0),
    ];
    let player_db = ModDB::from_mods(names.len(), p_mods, vec![], vec![], vec![]);
    let mut skill = ActiveSkillConfig::default();
    skill.base_min = [100.0, 0.0, 0.0, 100.0, 0.0];
    skill.base_max = [100.0, 0.0, 0.0, 100.0, 0.0];
    skill.base_crit = 0.0;
    skill.base_time = 1.0;

    let mut env = CalcEnv::new(
        &names,
        player_db,
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        skill,
        RawEnvInputs::default(),
        vec![],
    );
    let out = run_full_calc(&mut env);
    // Chaos deals 2x damage to ES -> hit pool = 1000 + 1000/2 = 1500
    assert!((out.chaos_max_hit() - 1500.0).abs() < 1.0);
    // Fire hit pool = 1000 + 1000 = 2000
    assert!((out.fire_max_hit() - 2000.0).abs() < 1.0);
    // Ignite DPS = 100 * 0.20 = 20/s
    assert!((out.ignite_dps - 20.0).abs() < 1e-6);
    // Poison stacks up to 3 (1 + 2), 1 hit/s * 4s = 4 -> capped at 3 * 20 = 60/s
    assert!((out.poison_dps - 60.0).abs() < 1e-6);
    assert!((out.combined_dps - (200.0 + 20.0 + 60.0)).abs() < 1e-6);

    // FullDpsAccumulator
    let mut acc = FullDpsAccumulator::default();
    acc.add_group(100.0, 1);
    acc.add_group(50.0, 3);
    assert!((acc.total_dps - 250.0).abs() < 1e-9);
    assert_eq!(acc.group_count, 2);
    assert!(rel_err(101.0, 100.0) < 0.02);
}
