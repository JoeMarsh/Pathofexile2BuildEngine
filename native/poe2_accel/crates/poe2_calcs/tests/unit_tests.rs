//! Comprehensive unit tests for every `poe2_calcs` module (`calc_tools`, `calc_active_skill`,
//! `calc_triggers`, `calc_setup`, `calc_perform`, `calc_defence`, `calc_offence`, `calcs`).

use poe2_calcs::{
    apply_conversion_and_gain_matrix, armour_reduction_f, build_conversion_table,
    calc_cooldown_alignment_impact, calc_meta_gem_trigger, calc_socketed_skill_energy,
    calc_trigger_rate, deflect_chance, monster_hit_chance, player_hit_chance, rel_err,
    run_full_calc, run_full_calc_from_snapshot, ActiveSkillConfig, CalcEnv, FullDpsAccumulator,
    MetaTriggerInput, MetaTriggerKind, RawEnvInputs, RawEnvOverrides, TriggerInput,
    ORACLE_MINION_OFFENCE, ORACLE_MULTI_FULL_DPS, SERVER_TICK_RATE, SERVER_TICK_TIME,
};
use poe2_moddb::{
    BaselineOutputs, BuildSnapshot, ConversionMatrix, EvalContext, KeywordFlag, Mod, ModDB,
    ModFlag, ModTag, ModType, SkillMeta, WellKnownStats,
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
        "AftershockChance",
        "AftershockDamage",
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

    // Cast on Elemental Ailment (default keep_excess_energy=false matches PoB2 Preview CalcTriggers.lua:468!):
    // 100/40 -> ceil(2.5) = 3 events/trigger -> raw_rate = 6 / 3 = 2.0/s (excess discarded!)
    let coea_default = calc_meta_gem_trigger(&MetaTriggerInput {
        kind: MetaTriggerKind::CastOnElementalAilment,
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
        skill_mana_cost: 20.0,
    });
    assert!((coea_default.raw_trigger_rate - 2.0).abs() < 1e-9);
    assert!((coea_default.effective_trigger_rate - 2.0).abs() < 1e-9);

    // Explicit keep_excess_energy=true (e.g. Invocation): 100/40 = 2.5 events/trigger -> 6 / 2.5 = 2.4/s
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

#[test]
fn test_oracle_safety_guards_minion_and_multi_full_dps() {
    let names = make_names();
    let run_with = |mut skill: ActiveSkillConfig| {
        skill.base_min = [100.0, 0.0, 0.0, 0.0, 0.0];
        skill.base_max = [100.0, 0.0, 0.0, 0.0, 0.0];
        let mut env = CalcEnv::new(
            &names,
            ModDB::default(),
            ModDB::default(),
            ModDB::default(),
            EvalContext::default(),
            skill,
            RawEnvInputs::default(),
            vec![],
        );
        run_full_calc(&mut env)
    };

    // 1. Ordinary single-skill player build -> clean (no oracle needed)
    let out_plain = run_with(ActiveSkillConfig::default());
    assert!(!out_plain.needs_oracle);
    assert_eq!(out_plain.oracle_reasons, 0);

    // 2. Single-group FullDPS or multi-group without use_full_dps -> clean
    let mut single_full = ActiveSkillConfig::default();
    single_full.flags.use_full_dps = true;
    single_full.full_dps_groups = 1;
    let out_single_full = run_with(single_full);
    assert!(!out_single_full.needs_oracle);
    assert_eq!(out_single_full.oracle_reasons, 0);

    let mut unused_multi = ActiveSkillConfig::default();
    unused_multi.flags.use_full_dps = false;
    unused_multi.full_dps_groups = 3;
    let out_unused_multi = run_with(unused_multi);
    assert!(!out_unused_multi.needs_oracle);
    assert_eq!(out_unused_multi.oracle_reasons, 0);

    // 3. Pure trigger skill (has_triggers_or_minions = true, NOT minion) -> does not flag MINION
    let mut trigger_only = ActiveSkillConfig::default();
    trigger_only.flags.has_triggers_or_minions = true;
    trigger_only.flags.triggered = true;
    let out_trigger = run_with(trigger_only);
    assert!(!out_trigger.needs_oracle);
    assert_eq!(out_trigger.oracle_reasons, 0);

    // 4. Minion offence via SkillFlags::is_minion
    let mut minion = ActiveSkillConfig::default();
    minion.flags.is_minion = true;
    let out_minion = run_with(minion);
    assert!(out_minion.needs_oracle);
    assert_eq!(out_minion.oracle_reasons, ORACLE_MINION_OFFENCE);

    // 5. Minion offence via KeywordFlag::Minion
    let mut minion_kw = ActiveSkillConfig::default();
    minion_kw.kw_flags |= KeywordFlag::Minion;
    let out_minion_kw = run_with(minion_kw);
    assert!(out_minion_kw.needs_oracle);
    assert_eq!(out_minion_kw.oracle_reasons, ORACLE_MINION_OFFENCE);

    // 6. Multi-skill FullDPS
    let mut multi = ActiveSkillConfig::default();
    multi.flags.use_full_dps = true;
    multi.full_dps_groups = 2;
    let out_multi = run_with(multi);
    assert!(out_multi.needs_oracle);
    assert_eq!(out_multi.oracle_reasons, ORACLE_MULTI_FULL_DPS);

    // 7. Combined minion + multi-skill FullDPS sets both bitflags
    let mut both = ActiveSkillConfig::default();
    both.flags.is_minion = true;
    both.flags.use_full_dps = true;
    both.full_dps_groups = 2;
    let out_both = run_with(both);
    assert!(out_both.needs_oracle);
    assert_eq!(
        out_both.oracle_reasons,
        ORACLE_MINION_OFFENCE | ORACLE_MULTI_FULL_DPS
    );

    // 8. Snapshot path catches baseline.minion_combined_dps > 0.0
    let sm = SkillMeta {
        is_spell: true,
        base_min: [100.0, 0.0, 0.0, 0.0, 0.0],
        base_max: [100.0, 0.0, 0.0, 0.0, 0.0],
        base_time: 1.0,
        ..SkillMeta::default()
    };
    let b = BaselineOutputs {
        minion_combined_dps: 18_942.5,
        ..BaselineOutputs::default()
    };
    let snap = BuildSnapshot::new(
        names,
        ModDB::default(),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        sm,
        b,
        vec![],
    );
    let out_snap = run_full_calc_from_snapshot(&snap, &[], &RawEnvOverrides::default());
    assert!(out_snap.needs_oracle);
    assert_eq!(out_snap.oracle_reasons, ORACLE_MINION_OFFENCE);
}

#[test]
fn test_strongest_ailments_matches_order_statistic() {
    use poe2_calcs::calc_offence::strongest_ailments;
    // Constant damage (no spread, no crit): mean of best 1 of 4 hits is exact hit damage.
    let flat = strongest_ailments(&[0.0], 100.0, 2.0, 0.0, 1.0, 1.0, 4.0, 1);
    assert!((flat - 100.0).abs() < 1e-9);

    // Uniform [100, 200], 100% ignite chance, 0% crit, best 1 of 3 hits: E[max(U1,U2,U3)] = 100 + 100*3/4 = 175.
    let best1_of_3 = strongest_ailments(&[100.0], 100.0, 2.0, 0.0, 1.0, 1.0, 3.0, 1);
    assert!((best1_of_3 - 175.0).abs() < 1e-3, "got {best1_of_3}");

    // With partial crit (25%, 2x mult), exact expectation must stay strictly below the
    // over-optimistic independent heuristic (roll_avg=175 * (1 - 0.75^3)*2 + 0.75^3*1).
    let with_crit = strongest_ailments(&[100.0], 100.0, 2.0, 0.25, 1.0, 1.0, 3.0, 1);
    let indep_heuristic = 175.0 * (1.0 + (1.0 - 0.75_f64.powi(3)));
    assert!(with_crit > 175.0 && with_crit < indep_heuristic);
}

#[test]
fn test_two_stage_skill_then_global_conversion_chaining() {
    let mut names = make_names();
    for extra in [
        "SkillPhysicalDamageConvertToCold",
        "ElementalDamageConvertToLightning",
        "ElementalDamageConvertToCold",
        "ElementalDamageConvertToFire",
    ] {
        names.push(extra.to_string());
    }
    let stats = WellKnownStats::resolve(&names);
    let p_mods = vec![
        Mod::new(sid(&names, "ElementalDamageConvertToLightning"), ModType::Base, 33.0, 0, 0, 0),
        Mod::new(sid(&names, "ElementalDamageConvertToCold"), ModType::Base, 33.0, 0, 0, 0),
        Mod::new(sid(&names, "ElementalDamageConvertToFire"), ModType::Base, 33.0, 0, 0, 0),
    ];
    let s_mods = vec![Mod::new(
        sid(&names, "SkillPhysicalDamageConvertToCold"),
        ModType::Base,
        80.0,
        0,
        0,
        0,
    )];
    let player_db = ModDB::from_mods(names.len(), p_mods, vec![], vec![], vec![]);
    let skill_db = ModDB::from_mods(names.len(), s_mods, vec![], vec![], vec![]);
    let env = CalcEnv::new(
        &names,
        player_db,
        skill_db,
        ModDB::default(),
        EvalContext::default(),
        ActiveSkillConfig::default(),
        RawEnvInputs::default(),
        vec![],
    );
    let conv = build_conversion_table(&env.skill_view(), &stats, None);
    // 80% Phys->Cold * (33/33/33% Elemental->L/C/F) => rounded [0, 26, 27, 26, 0], remain 21%
    assert!((conv.remain[0] - 0.21).abs() < 1e-12);
    assert!((conv.convert[0][1] - 0.26).abs() < 1e-12);
    assert!((conv.convert[0][2] - 0.27).abs() < 1e-12);
    assert!((conv.convert[0][3] - 0.26).abs() < 1e-12);
    assert!((conv.remain[3] - 0.01).abs() < 1e-12);
    assert!((conv.convert[3][3] - 0.33).abs() < 1e-12);
}

#[test]
fn test_resolved_minion_offence_clears_oracle_and_isolates_player_mods() {
    use poe2_calcs::{MinionConfig, SkillFlags};
    let mut names = make_names();
    for extra in [
        "Minion:Damage",
        "Minion:Speed",
        "Minion:CritChance",
        "Minion:CritMultiplier",
        "Minion:Life",
        "MinionDamage",
        "MaxPhysicalDamage",
        "DealNoFire",
        "ActiveMinionLimit",
        "ActiveSkeletonLimit",
    ] {
        names.push(extra.to_string());
    }

    // Player has +500% non-minion Damage (must NOT leak to minions!),
    // +100% Minion:Damage, +20% Minion:Speed (attack+cast), +50% Minion:CritChance,
    // +50% Minion:CritMultiplier, +40% Minion:Life.
    let p_mods = vec![
        Mod::new(sid(&names, "Damage"), ModType::Inc, 500.0, 0, 0, 0),
        Mod::new(sid(&names, "Minion:Damage"), ModType::Inc, 100.0, 0, 0, 0),
        Mod::new(sid(&names, "Minion:Speed"), ModType::Inc, 20.0, 0, 0, 0),
        Mod::new(sid(&names, "Minion:CritChance"), ModType::Inc, 50.0, 0, 0, 0),
        Mod::new(sid(&names, "Minion:CritMultiplier"), ModType::Base, 50.0, 0, 0, 0),
        Mod::new(sid(&names, "Minion:Life"), ModType::Inc, 40.0, 0, 0, 0),
    ];
    // Linked supports: Feeding Frenzy (+30% MORE Minion:Damage), Heft (+30% MORE MaxPhysicalDamage),
    // Brutality (+25% MORE PhysicalDamage + DealNoFire).
    let s_mods = vec![
        Mod::new(sid(&names, "Minion:Damage"), ModType::More, 30.0, 0, 0, 0),
        Mod::new(sid(&names, "PhysicalDamage"), ModType::More, 25.0, 0, 0, 0),
        Mod::new(sid(&names, "MaxPhysicalDamage"), ModType::More, 30.0, 0, 0, 0),
        Mod::new(sid(&names, "DealNoFire"), ModType::Flag, 1.0, 0, 0, 0),
    ];

    let mut mc = MinionConfig::default();
    mc.minion_name = "Skeletal Reaver".to_string();
    mc.resolved = true;
    mc.is_attack = true;
    mc.is_spell = false;
    mc.mod_flags = ModFlag::Attack | ModFlag::Hit | ModFlag::Melee;
    mc.kw_flags = KeywordFlag::Attack | KeywordFlag::Hit | KeywordFlag::Minion;
    mc.base_min = [100.0, 0.0, 0.0, 50.0, 0.0];
    mc.base_max = [100.0, 0.0, 0.0, 50.0, 0.0];
    mc.base_crit = 10.0;
    mc.base_crit_mult_bonus = 50.0; // +50 base + 50 Minion:CritMultiplier = +100% -> 2.0x crit mult
    mc.base_time = 1.0;
    mc.base_life = 2000.0;
    mc.active_count = 6;

    let mut skill = ActiveSkillConfig::default();
    skill.skill_name = "Skeletal Reaver".to_string();
    skill.flags = SkillFlags {
        is_minion: true,
        hit: true,
        ..SkillFlags::default()
    };
    skill.kw_flags = KeywordFlag::Minion;
    skill.minion = Some(mc);

    let mut env = CalcEnv::new(
        &names,
        ModDB::from_mods(names.len(), p_mods, vec![], vec![], vec![]),
        ModDB::from_mods(names.len(), s_mods, vec![], vec![], vec![]),
        ModDB::default(),
        EvalContext::default(),
        skill,
        RawEnvInputs::default(),
        vec![],
    );
    let out = run_full_calc(&mut env);

    // Resolved minion clears ORACLE_MINION_OFFENCE!
    assert!(!out.needs_oracle, "resolved minion should clear oracle");
    assert_eq!(out.oracle_reasons, 0);
    assert_eq!(out.minion_active_count, 6);
    // Minion life = 2000 * 1.40 = 2800
    assert!((out.minion_life - 2800.0).abs() < 1e-6);
    // Fire blocked by DealNoFire -> 0
    assert_eq!(out.offence.hit_min[3], 0.0);
    // Phys damage mult = (1 + 1.00) * 1.30 * 1.25 = 3.25 -> hit_min = 325, hit_max = round(325 * 1.30) = 423
    assert!((out.offence.hit_min[0] - 325.0).abs() < 1e-6);
    assert!((out.offence.hit_max[0] - 423.0).abs() < 1e-6);
    // Crit = 10% * 1.5 = 15%, crit_mult = 2.0, hit = 100% (minions cannot be evaded)
    assert!((out.crit_chance - 15.0).abs() < 1e-6);
    assert!((out.crit_multiplier - 2.0).abs() < 1e-6);
    assert!((out.speed - 1.2).abs() < 1e-6);
    let expected_per = 0.5 * (325.0 + 423.0) * (1.0 + 0.15 * 1.0) * 1.2;
    assert!((out.offence.minion_per_dps - expected_per).abs() < 1e-4);
    assert!((out.total_dps - expected_per * 6.0).abs() < 1e-3);
    assert!((out.effective_dps - out.total_dps).abs() < 1e-3);

    // Exotic unresolved spectre (`resolved == false`) MUST keep ORACLE_MINION_OFFENCE!
    env.skill.minion.as_mut().unwrap().resolved = false;
    let out_exotic = run_full_calc(&mut env);
    assert!(out_exotic.needs_oracle);
    assert_eq!(out_exotic.oracle_reasons, ORACLE_MINION_OFFENCE);
    assert_eq!(out_exotic.total_dps, 0.0);
}

#[test]
fn test_multi_group_full_dps_merges_hits_and_non_overlapping_ailments() {
    use poe2_calcs::{ExtraFullDpsGroup, MinionConfig, SkillFlags};
    let mut names = make_names();
    names.push("Minion:Damage".to_string());

    // Group 1 (main): Gas Arrow (fake_hit=true, gas_cloud_poison=true, 100% poison, Chaos 100 -> 20/s gas cloud poison)
    // Group 2: Toxic Growth (hit=true, Phys 200 @ 2.0/s = 400 hit DPS + 100% poison -> 40/s regular poison + 100% bleed -> 60/s bleed)
    // Group 3: Ravenous Swarm (resolved minion, 100 phys @ 1.0/s * 1 minion = 100 hit DPS + 100% bleed -> 30/s bleed; must take max(60, 30)=60!)
    let p_mods = vec![
        Mod::new(sid(&names, "PoisonChance"), ModType::Base, 100.0, 0, 0, 0),
        Mod::new(sid(&names, "BleedChance"), ModType::Base, 100.0, 0, 0, 0),
    ];

    let mut main_sk = ActiveSkillConfig::default();
    main_sk.skill_name = "Gas Arrow".to_string();
    main_sk.flags = SkillFlags {
        attack: true,
        projectile: true,
        hit: true,
        fake_hit: true,
        gas_cloud_poison: true,
        cannot_be_evaded: true,
        use_full_dps: true,
        self_cast: true,
        ..SkillFlags::default()
    };
    main_sk.base_min = [0.0, 0.0, 0.0, 0.0, 100.0];
    main_sk.base_max = [0.0, 0.0, 0.0, 0.0, 100.0];
    main_sk.base_crit = 0.0;
    main_sk.base_time = 1.0;
    main_sk.full_dps_groups = 3;

    let mut grp2_sk = ActiveSkillConfig::default();
    grp2_sk.skill_name = "Toxic Growth".to_string();
    grp2_sk.flags = SkillFlags {
        attack: true,
        area: true,
        hit: true,
        cannot_be_evaded: true,
        self_cast: true,
        ..SkillFlags::default()
    };
    grp2_sk.base_min = [200.0, 0.0, 0.0, 0.0, 0.0];
    grp2_sk.base_max = [200.0, 0.0, 0.0, 0.0, 0.0];
    grp2_sk.base_crit = 0.0;
    grp2_sk.base_time = 0.5;

    let mut mc = MinionConfig::default();
    mc.minion_name = "Ravenous Swarm".to_string();
    mc.resolved = true;
    mc.base_min = [100.0, 0.0, 0.0, 0.0, 0.0];
    mc.base_max = [100.0, 0.0, 0.0, 0.0, 0.0];
    mc.base_crit = 0.0;
    mc.base_time = 1.0;
    mc.active_count = 1;

    let mut grp3_sk = ActiveSkillConfig::default();
    grp3_sk.skill_name = "Ravenous Swarm".to_string();
    grp3_sk.flags = SkillFlags {
        is_minion: true,
        hit: true,
        ..SkillFlags::default()
    };
    grp3_sk.kw_flags = KeywordFlag::Minion;
    grp3_sk.minion = Some(mc);
    let grp3_s_mods = vec![Mod::new(sid(&names, "BleedChance"), ModType::Base, 100.0, 0, 0, 0)];

    let mut env = CalcEnv::new(
        &names,
        ModDB::from_mods(names.len(), p_mods, vec![], vec![], vec![]),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        main_sk,
        RawEnvInputs::default(),
        vec![],
    );
    env.extra_full_dps_groups = vec![
        ExtraFullDpsGroup {
            skill: grp2_sk,
            skill_db: ModDB::default(),
            minion_db: ModDB::default(),
            active_count: 1,
            skill_types: vec![],
            unsupported_exotic: false,
        },
        ExtraFullDpsGroup {
            skill: grp3_sk,
            skill_db: ModDB::from_mods(names.len(), grp3_s_mods, vec![], vec![], vec![]),
            minion_db: ModDB::default(),
            active_count: 1,
            skill_types: vec![],
            unsupported_exotic: false,
        },
    ];

    let out = run_full_calc(&mut env);
    // All 3 groups supported -> clears ORACLE_MULTI_FULL_DPS and ORACLE_MINION_OFFENCE!
    assert!(!out.needs_oracle);
    assert_eq!(out.oracle_reasons, 0);
    // Hits = 0 (Gas Arrow fake_hit) + 400 (Toxic Growth) + 100 (Swarm) = 500
    // Gas cloud poison = 20, regular poison = 40 -> total poison = 60
    // Bleed = max(60, 30) = 60 (non-overlapping!)
    // Total full_dps = 500 + 20 + 40 + 60 = 620
    assert!((out.bleed_dps - 60.0).abs() < 1e-6, "bleed={}", out.bleed_dps);
    assert!((out.poison_dps - 60.0).abs() < 1e-6, "poison={}", out.poison_dps);
    assert!((out.full_dps - 620.0).abs() < 1e-5, "full_dps={}", out.full_dps);
    assert!((out.effective_dps - 620.0).abs() < 1e-5);

    // If an extra group is flagged unsupported_exotic, ORACLE_MULTI_FULL_DPS MUST remain tripped!
    env.extra_full_dps_groups[0].unsupported_exotic = true;
    let out_exotic = run_full_calc(&mut env);
    assert!(out_exotic.needs_oracle);
    assert_eq!(out_exotic.oracle_reasons, ORACLE_MULTI_FULL_DPS);
}

#[test]
fn test_fake_hit_poison_skills_produce_nonzero_noncrit_poison_dps() {
    let names = make_names();
    let crit_mods = vec![
        Mod::new(sid(&names, "CritChance"), ModType::Inc, 500.0, 0, 0, 0),
        Mod::new(sid(&names, "CritMultiplier"), ModType::Base, 300.0, 0, 0, 0),
    ];

    // 1. Gas-cloud fake_hit (e.g. Gas Arrow / Gas Grenade / Poison Trap)
    let mut gas_sk = ActiveSkillConfig::default();
    gas_sk.base_min[0] = 100.0;
    gas_sk.base_max[0] = 100.0;
    gas_sk.base_time = 1.0;
    gas_sk.base_crit = 10.0;
    gas_sk.flags.attack = true;
    gas_sk.flags.fake_hit = true;
    gas_sk.flags.gas_cloud_poison = true;
    gas_sk.flags.poison = true;

    let mut env_gas = CalcEnv::new(
        &names,
        ModDB::from_mods(names.len(), crit_mods.clone(), vec![], vec![], vec![]),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        gas_sk.clone(),
        RawEnvInputs::default(),
        vec![],
    );
    let out_gas = run_full_calc(&mut env_gas);
    assert!(out_gas.poison_dps > 10.0, "gas cloud fake_hit must have nonzero poison DPS, got {}", out_gas.poison_dps);
    assert_eq!(out_gas.crit_chance, 0.0, "fake_hit skill must never report crit chance");

    // 2. Non-gas fake_hit poison burst (PoisonBurstArrowCloudPlayer: fake_hit=true, poison=true, gas_cloud_poison=false)
    let mut burst_sk = gas_sk;
    burst_sk.flags.gas_cloud_poison = false;
    let mut env_burst_crit = CalcEnv::new(
        &names,
        ModDB::from_mods(names.len(), crit_mods, vec![], vec![], vec![]),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        burst_sk.clone(),
        RawEnvInputs::default(),
        vec![],
    );
    let mut env_burst_nocrit = CalcEnv::new(
        &names,
        ModDB::default(),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        burst_sk,
        RawEnvInputs::default(),
        vec![],
    );
    let out_burst_crit = run_full_calc(&mut env_burst_crit);
    let out_burst_nocrit = run_full_calc(&mut env_burst_nocrit);
    assert!(out_burst_crit.poison_dps > 10.0, "non-gas fake_hit poison must have nonzero poison DPS, got {}", out_burst_crit.poison_dps);
    assert!(
        (out_burst_crit.poison_dps - out_burst_nocrit.poison_dps).abs() < 1e-6,
        "display_skill_poisons_without_hit must earn zero crit inflation: crit={} vs nocrit={}",
        out_burst_crit.poison_dps,
        out_burst_nocrit.poison_dps
    );
}

#[test]
fn test_aftershock_chance_and_fissure_aftershock_damage_more() {
    let names = make_names();
    let mut sk = ActiveSkillConfig::default();
    sk.base_min[0] = 100.0;
    sk.base_max[0] = 100.0;
    sk.base_time = 1.0;
    sk.base_crit = 0.0;
    sk.flags.attack = true;
    sk.flags.melee = true;
    sk.flags.area = true;
    sk.flags.hit = true;
    sk.flags.cannot_be_evaded = true;

    let mut env_base = CalcEnv::new(
        &names,
        ModDB::default(),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        sk.clone(),
        RawEnvInputs::default(),
        vec![],
    );
    let out_base = run_full_calc(&mut env_base);

    // 50% AftershockChance with 100% full Aftershock damage -> 1.50x DPS
    let mut env_full = CalcEnv::new(
        &names,
        ModDB::from_mods(
            names.len(),
            vec![Mod::new(sid(&names, "AftershockChance"), ModType::Base, 50.0, 0, 0, 0)],
            vec![],
            vec![],
            vec![],
        ),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        sk.clone(),
        RawEnvInputs::default(),
        vec![],
    );
    let out_full = run_full_calc(&mut env_full);
    assert!(
        (out_full.total_dps / out_base.total_dps - 1.50).abs() < 1e-6,
        "expected 1.50x full aftershock DPS, got {}",
        out_full.total_dps / out_base.total_dps
    );

    // 50% AftershockChance with Molten Fissure -40% MORE AftershockDamage -> 1 + 0.50 * 0.60 = 1.30x DPS
    let mut env_fissure = CalcEnv::new(
        &names,
        ModDB::from_mods(
            names.len(),
            vec![
                Mod::new(sid(&names, "AftershockChance"), ModType::Base, 50.0, 0, 0, 0),
                Mod::new(sid(&names, "AftershockDamage"), ModType::More, -40.0, 0, 0, 0),
            ],
            vec![],
            vec![],
            vec![],
        ),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        sk,
        RawEnvInputs::default(),
        vec![],
    );
    let out_fissure = run_full_calc(&mut env_fissure);
    assert!(
        (out_fissure.total_dps / out_base.total_dps - 1.30).abs() < 1e-6,
        "expected 1.30x fissure aftershock DPS, got {}",
        out_fissure.total_dps / out_base.total_dps
    );
}

#[test]
fn test_dps_more_shattering_palm_and_deal_no_damage_conditional_parts() {
    let mut names = make_names();
    names.push("DPS".to_string());
    names.push("DealNoDamage".to_string());

    let mut sk = ActiveSkillConfig::default();
    sk.base_min[2] = 100.0; // Cold
    sk.base_max[2] = 100.0;
    sk.base_time = 1.0;
    sk.base_crit = 0.0;
    sk.flags.attack = true;
    sk.flags.melee = true;
    sk.flags.area = true;
    sk.flags.hit = true;
    sk.flags.cannot_be_evaded = true;

    let mut env_base = CalcEnv::new(
        &names,
        ModDB::default(),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        sk.clone(),
        RawEnvInputs::default(),
        vec![],
    );
    let out_base = run_full_calc(&mut env_base);
    assert!(out_base.total_dps > 50.0);

    // Shattering Palm explosion parity: DPS MORE -50 halves total_dps cleanly
    let mut env_half = CalcEnv::new(
        &names,
        ModDB::default(),
        ModDB::from_mods(
            names.len(),
            vec![Mod::new(sid(&names, "DPS"), ModType::More, -50.0, 0, 0, 0)],
            vec![],
            vec![],
            vec![],
        ),
        ModDB::default(),
        EvalContext::default(),
        sk.clone(),
        RawEnvInputs::default(),
        vec![],
    );
    let out_half = run_full_calc(&mut env_half);
    assert!(
        (out_half.total_dps / out_base.total_dps - 0.50).abs() < 1e-6,
        "expected 0.50x DPS MORE -50, got {}",
        out_half.total_dps / out_base.total_dps
    );

    // Conditional triggered parts parity: DealNoDamage FLAG zeroes hit & combined DPS
    let mut env_nodmg = CalcEnv::new(
        &names,
        ModDB::default(),
        ModDB::from_mods(
            names.len(),
            vec![Mod::new(sid(&names, "DealNoDamage"), ModType::Flag, 1.0, 0, 0, 0)],
            vec![],
            vec![],
            vec![],
        ),
        ModDB::default(),
        EvalContext::default(),
        sk,
        RawEnvInputs::default(),
        vec![],
    );
    let out_nodmg = run_full_calc(&mut env_nodmg);
    assert_eq!(out_nodmg.average_damage, 0.0);
    assert_eq!(out_nodmg.total_dps, 0.0);
    assert_eq!(out_nodmg.combined_dps, 0.0);
}

#[test]
fn test_rain_max_hit_rate_clamp_and_unbound_all_damage_ignite() {
    let mut names = make_names();
    names.push("AllDamageContributesToElementalAilments".to_string());
    names.push("CannotIgnite".to_string());

    // 1. Rain of Arrows maxHitRatePerEnemy clamp (0.08 s -> 0.12 s -> 8.33/s max instead of 12.5/s)
    let mut sk_rain = ActiveSkillConfig::default();
    sk_rain.base_min[0] = 100.0;
    sk_rain.base_max[0] = 100.0;
    sk_rain.base_time = 1.0;
    sk_rain.base_crit = 0.0;
    sk_rain.hit_time_override = 0.08;
    sk_rain.max_hit_rate_per_enemy = 0.12;
    sk_rain.flags.attack = true;
    sk_rain.flags.projectile = true;
    sk_rain.flags.area = true;
    sk_rain.flags.hit = true;
    sk_rain.flags.cannot_be_evaded = true;
    let mut env_rain = CalcEnv::new(
        &names,
        ModDB::default(),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        sk_rain,
        RawEnvInputs::default(),
        vec![],
    );
    let out_rain = run_full_calc(&mut env_rain);
    let eff_rate = out_rain.total_dps / out_rain.average_damage.max(1e-9);
    assert!(
        (eff_rate - 1.0 / 0.12).abs() < 1e-4,
        "expected maxHitRatePerEnemy 1/0.12=8.333/s clamp, got {}",
        eff_rate
    );

    // 2. Unbound cross-element Ignite: pure Cold spell cannot ignite normally, CAN ignite under AllDamageContributesToElementalAilments,
    //    and STILL respects CannotIgnite (Elemental Focus).
    let mut sk_cold = ActiveSkillConfig::default();
    sk_cold.base_min[2] = 5000.0; // Cold
    sk_cold.base_max[2] = 5000.0;
    sk_cold.base_time = 1.0;
    sk_cold.base_crit = 0.0;
    sk_cold.flags.spell = true;
    sk_cold.flags.hit = true;
    let mut raw = RawEnvInputs::default();
    raw.enemy_ailment_threshold = 1000.0;

    let mut env_cold_base = CalcEnv::new(
        &names,
        ModDB::default(),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        sk_cold.clone(),
        raw.clone(),
        vec![],
    );
    let out_cold_base = run_full_calc(&mut env_cold_base);
    assert_eq!(out_cold_base.ignite_dps, 0.0);

    let mut env_cold_unbound = CalcEnv::new(
        &names,
        ModDB::from_mods(
            names.len(),
            vec![Mod::new(
                sid(&names, "AllDamageContributesToElementalAilments"),
                ModType::Flag,
                1.0,
                0,
                0,
                0,
            )],
            vec![],
            vec![],
            vec![],
        ),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        sk_cold.clone(),
        raw.clone(),
        vec![],
    );
    let out_cold_unbound = run_full_calc(&mut env_cold_unbound);
    assert!(
        out_cold_unbound.ignite_dps > 500.0,
        "expected cross-element Ignite DPS under AllDamageContributesToElementalAilments, got {}",
        out_cold_unbound.ignite_dps
    );

    let mut env_cold_blocked = CalcEnv::new(
        &names,
        ModDB::from_mods(
            names.len(),
            vec![Mod::new(
                sid(&names, "AllDamageContributesToElementalAilments"),
                ModType::Flag,
                1.0,
                0,
                0,
                0,
            )],
            vec![],
            vec![],
            vec![],
        ),
        ModDB::from_mods(
            names.len(),
            vec![Mod::new(sid(&names, "CannotIgnite"), ModType::Flag, 1.0, 0, 0, 0)],
            vec![],
            vec![],
            vec![],
        ),
        ModDB::default(),
        EvalContext::default(),
        sk_cold,
        raw,
        vec![],
    );
    let out_cold_blocked = run_full_calc(&mut env_cold_blocked);
    assert_eq!(out_cold_blocked.ignite_dps, 0.0);
}

#[test]
fn test_minion_cooldown_and_detonation_limit_parity() {
    let mut names = make_names();
    names.push("Cooldown".to_string());
    names.push("CooldownRecovery".to_string());
    names.push("DetonationTime".to_string());
    names.push("ActiveEarthquakeLimit".to_string());

    // 1. Kelari (SandDjinn): base_time = 0.8s (1.25/s uncapped), cooldown = 5.0s -> 0.20/s (closes 6.25x Rust overpay!).
    let mut mc_kelari = poe2_calcs::MinionConfig::default();
    mc_kelari.resolved = true;
    mc_kelari.is_spell = true;
    mc_kelari.is_attack = false;
    mc_kelari.base_min[0] = 100.0;
    mc_kelari.base_max[0] = 100.0;
    mc_kelari.base_crit = 0.0;
    mc_kelari.base_time = 0.8;
    mc_kelari.cooldown = 5.0;
    mc_kelari.active_count = 1;
    let mut sk_k = ActiveSkillConfig::default();
    sk_k.flags.is_minion = true;
    sk_k.minion = Some(mc_kelari);
    let mut env_k = CalcEnv::new(
        &names,
        ModDB::default(),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        sk_k,
        RawEnvInputs::default(),
        vec![],
    );
    let out_k = run_full_calc(&mut env_k);
    assert!(
        (out_k.speed - 0.20).abs() < 1e-4,
        "expected SandDjinn cooldown cap 0.20/s (not 1.25/s), got {}",
        out_k.speed
    );

    // 2. Ruzhan (FireDjinn): base_time = 0.6s (1.667/s uncapped), 3 brands / 3.0s = 1.0/s,
    //    Long Fuse (+50% DetonationTime -> 4.5s -> 0.667/s), Short Fuse (-40% -> clamped to 3.0s -> 1.0/s officially!).
    let mut mc_ruz = poe2_calcs::MinionConfig::default();
    mc_ruz.resolved = true;
    mc_ruz.is_spell = true;
    mc_ruz.is_attack = false;
    mc_ruz.base_min[3] = 100.0;
    mc_ruz.base_max[3] = 100.0;
    mc_ruz.base_crit = 0.0;
    mc_ruz.base_time = 0.6;
    mc_ruz.detonation_time = 3.0;
    mc_ruz.detonation_limit = 3.0;
    mc_ruz.active_count = 1;
    let mut sk_r = ActiveSkillConfig::default();
    sk_r.flags.is_minion = true;
    sk_r.minion = Some(mc_ruz);

    let mut env_r_plain = CalcEnv::new(
        &names,
        ModDB::default(),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        sk_r.clone(),
        RawEnvInputs::default(),
        vec![],
    );
    let out_r_plain = run_full_calc(&mut env_r_plain);
    assert!(
        (out_r_plain.speed - 1.0).abs() < 1e-4,
        "expected FireDjinn 3/3.0s = 1.0/s cap (not 1.667/s), got {}",
        out_r_plain.speed
    );

    let mut env_r_long = CalcEnv::new(
        &names,
        ModDB::default(),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        sk_r.clone(),
        RawEnvInputs::default(),
        vec![],
    );
    env_r_long.minion_db = ModDB::from_mods(
        names.len(),
        vec![Mod::new(sid(&names, "DetonationTime"), ModType::More, 50.0, 0, 0, 0)],
        vec![],
        vec![],
        vec![],
    );
    let out_r_long = run_full_calc(&mut env_r_long);
    assert!(
        (out_r_long.speed - (3.0 / 4.5)).abs() < 1e-4,
        "expected Long Fuse FireDjinn 3/4.5s = 0.667/s, got {}",
        out_r_long.speed
    );

    let mut env_r_short = CalcEnv::new(
        &names,
        ModDB::default(),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        sk_r,
        RawEnvInputs::default(),
        vec![],
    );
    env_r_short.minion_db = ModDB::from_mods(
        names.len(),
        vec![Mod::new(sid(&names, "DetonationTime"), ModType::More, -40.0, 0, 0, 0)],
        vec![],
        vec![],
        vec![],
    );
    let out_r_short = run_full_calc(&mut env_r_short);
    assert!(
        (out_r_short.speed - 1.0).abs() < 1e-4,
        "expected Short Fuse FireDjinn clamped to 1.0/s officially, got {}",
        out_r_short.speed
    );
}

#[test]
fn test_double_hits_when_dw_deals_both_hands_not_half() {
    let names = make_names();
    let mut sk_alt = ActiveSkillConfig::default();
    sk_alt.flags.attack = true;
    sk_alt.flags.melee = true;
    sk_alt.flags.hit = true;
    sk_alt.flags.dual_wielding = true;
    sk_alt.flags.both_weapon_attack = true;
    sk_alt.flags.weapon1_attack = true;
    sk_alt.flags.weapon2_attack = true;
    sk_alt.has_source_damage = true;
    sk_alt.source_min[0] = 100.0;
    sk_alt.source_max[0] = 100.0;
    sk_alt.has_offhand_base = true;
    sk_alt.offhand_base_min[0] = 100.0;
    sk_alt.offhand_base_max[0] = 100.0;
    sk_alt.base_time = 1.0;
    sk_alt.base_crit = 0.0;
    sk_alt.mod_flags = ModFlag::Attack | ModFlag::Melee | ModFlag::Hit;

    let mut sk_double = sk_alt.clone();
    sk_double.flags.double_hits_when_dw = true;

    let mut env_alt = CalcEnv::new(
        &names,
        ModDB::default(),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        sk_alt,
        RawEnvInputs::default(),
        vec![],
    );
    let mut env_dbl = CalcEnv::new(
        &names,
        ModDB::default(),
        ModDB::default(),
        ModDB::default(),
        EvalContext::default(),
        sk_double,
        RawEnvInputs::default(),
        vec![],
    );
    let out_alt = run_full_calc(&mut env_alt);
    let out_dbl = run_full_calc(&mut env_dbl);
    assert!(out_alt.total_dps > 0.0);
    assert!(
        (out_dbl.total_dps / out_alt.total_dps - 2.0).abs() < 1e-6,
        "double_hits_when_dw must deal 2.0x single-hand average (MH+OH), got ratio {}",
        out_dbl.total_dps / out_alt.total_dps
    );
}
