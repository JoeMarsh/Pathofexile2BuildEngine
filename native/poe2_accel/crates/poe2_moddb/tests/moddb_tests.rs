use std::vec;
use std::vec::Vec;

use poe2_moddb::{
    apply_conversion_and_gain, armour_reduction_f, calc_hit_damage_range, deflect_chance,
    detect_simd_tier, eval_delta, eval_deltas_batch, match_keyword_flags, monster_hit_chance,
    player_hit_chance, ActorKind, BaselineOutputs, BuildSnapshot, CandidateDelta,
    CompiledBuildDag, ConversionMatrix, DagParams, DamageType, DeltaEvalResult, DeltaScratch,
    EvalContext, EvalStatus, GuardFlags, KeywordFlag, Mod, ModDB, ModFlag, ModTag, ModType,
    SimdTier, SkillMeta, DAG_OUT_COUNT, DAG_PARAM_COUNT,
};
use poe2_moddb::math_nostd::{f64_ceil, f64_floor, f64_ln, f64_sqrt, f64_trunc, pob_round};

fn make_stat_names() -> Vec<String> {
    vec![
        "Str",
        "Dex",
        "Int",
        "AllAttributes",
        "Life",
        "Mana",
        "EnergyShield",
        "Ward",
        "Spirit",
        "Armour",
        "Evasion",
        "ArmourAndEvasion",
        "Defences",
        "DeflectionRating",
        "BlockChance",
        "BlockChanceMax",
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
        "FireDamage",
        "ColdDamage",
        "LightningDamage",
        "ChaosDamage",
        "CritChance",
        "CritMultiplier",
        "Speed",
        "Accuracy",
        "HitChance",
        "ManaRegen",
        "ManaRecoveryRate",
        "PhysicalMin",
        "PhysicalMax",
        "FireMin",
        "FireMax",
        "PhysicalDamageConvertToLightning",
        "ChaosInoculation",
        "PhysicalDamageReduction",
        "SomeExoticUnmodeledStat",
    ]
    .into_iter()
    .map(String::from)
    .collect()
}

fn sid(names: &[String], target: &str) -> u16 {
    names.iter().position(|s| s == target).unwrap() as u16
}

fn make_test_snapshot() -> BuildSnapshot {
    let names = make_stat_names();
    let s = |k: &str| sid(&names, k);

    let player_mods = vec![
        Mod::new(s("Str"), ModType::Base, 100.0, 0, 0, 1),
        Mod::new(s("Dex"), ModType::Base, 50.0, 0, 0, 1),
        Mod::new(s("Int"), ModType::Base, 50.0, 0, 0, 1),
        Mod::new(s("Life"), ModType::Base, 1000.0, 0, 0, 1),
        Mod::new(s("Life"), ModType::Inc, 50.0, 0, 0, 1),
        Mod::new(s("Mana"), ModType::Base, 400.0, 0, 0, 1),
        Mod::new(s("EnergyShield"), ModType::Base, 200.0, 0, 0, 1),
        Mod::new(s("EnergyShield"), ModType::Inc, 100.0, 0, 0, 1),
        Mod::new(s("Armour"), ModType::Base, 1000.0, 0, 0, 1),
        Mod::new(s("Armour"), ModType::Inc, 100.0, 0, 0, 1),
        Mod::new(s("Evasion"), ModType::Base, 500.0, 0, 0, 1),
        Mod::new(s("FireResist"), ModType::Base, 50.0, 0, 0, 1),
        Mod::new(s("ColdResist"), ModType::Base, 75.0, 0, 0, 1),
        Mod::new(s("LightningResist"), ModType::Base, 60.0, 0, 0, 1),
        Mod::new(s("ChaosResist"), ModType::Base, 20.0, 0, 0, 1),
        Mod::new(s("Damage"), ModType::Inc, 100.0, 0, 0, 1),
        Mod::new(s("PhysicalDamage"), ModType::Inc, 50.0, 0, 0, 1),
        Mod::new(s("FireDamage"), ModType::Inc, 80.0, 0, 0, 1),
        Mod::new(s("CritChance"), ModType::Inc, 100.0, 0, 0, 1),
        Mod::new(s("CritMultiplier"), ModType::Base, 100.0, 0, 0, 1),
        Mod::new(s("Speed"), ModType::Inc, 20.0, 0, 0, 1),
        Mod::new(s("Accuracy"), ModType::Base, 1000.0, 0, 0, 1),
        Mod::new(s("Spirit"), ModType::Base, 100.0, 0, 0, 1),
        Mod::new(s("ManaRegen"), ModType::Inc, 20.0, 0, 0, 1),
    ];
    let player_db = ModDB::from_mods(names.len(), player_mods, vec![], vec![], vec![]);
    let skill_db = ModDB::from_mods(
        names.len(),
        vec![Mod::new(
            s("Damage"),
            ModType::More,
            25.0,
            ModFlag::Attack | ModFlag::Melee,
            KeywordFlag::Attack as u64,
            2,
        )],
        vec![],
        vec![],
        vec![],
    );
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
    skill_meta.base_min = [100.0, 0.0, 0.0, 0.0, 0.0];
    skill_meta.base_max = [200.0, 0.0, 0.0, 0.0, 0.0];
    skill_meta.summed_min = [100.0, 0.0, 0.0, 0.0, 0.0];
    skill_meta.summed_max = [200.0, 0.0, 0.0, 0.0, 0.0];
    skill_meta.hit_avg = [468.75, 0.0, 0.0, 0.0, 0.0]; // 150 * 2.5 * 1.25
    skill_meta.base_crit = 10.0;
    skill_meta.base_time = 1.0;
    skill_meta.enemy_evasion = 200.0;
    skill_meta.enemy_accuracy = 500.0;

    let mut b = BaselineOutputs::default();
    b.str_val = 100.0;
    b.dex_val = 50.0;
    b.int_val = 50.0;
    b.req_str = 80.0;
    b.life = 1500.0;
    b.mana = 400.0;
    b.energy_shield = 400.0;
    b.gear_armour = 1000.0;
    b.armour = 2000.0;
    b.evasion = 500.0;
    b.spirit = 100.0;
    b.spirit_unreserved = 100.0;
    b.resist = [0.0, 60.0, 75.0, 50.0, 20.0];
    b.resist_total = [0.0, 60.0, 75.0, 50.0, 20.0];
    b.resist_max = [0.0, 75.0, 75.0, 75.0, 75.0];
    b.total_hit_pool = [1900.0, 1900.0, 1900.0, 1900.0, 1700.0]; // Chaos 2x ES -> 1500 + 400/2 = 1700
    b.enemy_damage = [500.0, 200.0, 200.0, 200.0, 100.0];
    b.total_enemy_damage_in = 1200.0;
    b.max_hit = [2100.0, 4750.0, 7600.0, 3800.0, 2125.0];
    b.total_ehp = 5000.0;
    b.accuracy = 1000.0;
    b.accuracy_hit_chance = player_hit_chance(200.0, 1000.0);
    b.hit_chance = b.accuracy_hit_chance;
    b.crit_chance = 20.0;
    b.crit_multiplier = 2.0;
    b.speed = 1.2;
    b.average_hit = 468.75 * 1.2;
    b.average_damage = b.average_hit;
    b.total_dps = b.average_damage * b.speed;
    b.combined_dps = b.total_dps;
    b.mana_regen_recovery = 19.2;

    BuildSnapshot::new(
        names,
        player_db,
        skill_db,
        enemy_db,
        ctx,
        skill_meta,
        b,
        vec![],
    )
}

#[test]
fn mod_size_is_exact_32_bytes_and_kw_overflow_traps() {
    assert_eq!(core::mem::size_of::<Mod>(), 32);
    assert_eq!(core::mem::align_of::<Mod>(), 8);
    let ok = Mod::new(1, ModType::Inc, 12.0, ModFlag::Weapon2H, KeywordFlag::MatchAll as u64, 9);
    assert_eq!(ok.kind(), ModType::Inc);
    assert_eq!(ok.kw_flags_u64(), KeywordFlag::MatchAll as u64);
    let bad = Mod::new(1, ModType::Inc, 12.0, 0, 1u64 << 33, 9);
    assert_eq!(bad.kind(), ModType::Unsupported);
    assert!(bad.is_unsupported());
}

#[test]
fn nostd_math_matches_std() {
    for &x in &[0.01, 0.25, 0.7071, 1.0, 1.4142, 2.0, 3.14159, 100.0, 1e6, 1e-6] {
        let got_ln = f64_ln(x);
        let want_ln = x.ln();
        assert!((got_ln - want_ln).abs() < 1e-13 * want_ln.abs().max(1.0), "ln({x}): {got_ln} vs {want_ln}");
        let got_sq = f64_sqrt(x);
        let want_sq = x.sqrt();
        assert!((got_sq - want_sq).abs() <= 1e-14 * want_sq.max(1.0), "sqrt({x}): {got_sq} vs {want_sq}");
    }
    assert_eq!(f64_floor(2.9), 2.0);
    assert_eq!(f64_floor(-2.1), -3.0);
    assert_eq!(f64_ceil(2.1), 3.0);
    assert_eq!(f64_ceil(-2.9), -2.0);
    assert_eq!(f64_trunc(-2.9), -2.0);
    assert_eq!(pob_round(2.5), 3.0);
    assert_eq!(pob_round(-2.5), -3.0);
}

#[test]
fn moddb_flags_keywords_and_zero_clone_overlay() {
    assert!(match_keyword_flags(
        KeywordFlag::Attack | KeywordFlag::Fire,
        KeywordFlag::Fire | KeywordFlag::Cold
    ));
    assert!(!match_keyword_flags(
        KeywordFlag::Attack | KeywordFlag::Fire,
        KeywordFlag::MatchAll | KeywordFlag::Fire | KeywordFlag::Cold
    ));
    assert!(match_keyword_flags(
        KeywordFlag::Attack | KeywordFlag::Fire | KeywordFlag::Cold,
        KeywordFlag::MatchAll | KeywordFlag::Fire | KeywordFlag::Cold
    ));

    let mods = vec![
        Mod::new(0, ModType::Inc, 10.0, ModFlag::Attack, 0, 1),
        Mod::new(0, ModType::Inc, 20.0, ModFlag::Spell, 0, 2),
        Mod::new(0, ModType::Inc, 30.0, ModFlag::Attack, KeywordFlag::Fire as u64, 3),
        Mod::new(0, ModType::More, 25.0, 0, 0, 4),
        Mod::new(5, ModType::Base, 42.0, 0, 0, 5),
    ];
    let db = ModDB::from_mods(16, mods, vec![], vec![], vec![]);
    assert_eq!(db.bucket_count(), 2);
    assert!(db.has_bucket(0));
    assert!(!db.has_bucket(1));

    let ctx = EvalContext {
        flags: ModFlag::Attack | ModFlag::Melee,
        kw_flags: KeywordFlag::Attack | KeywordFlag::Fire,
        ..EvalContext::default()
    };
    let base_view = db.query(&ctx);
    assert_eq!(base_view.sum(ModType::Inc, 0), 40.0); // 10 + 30 (excludes Spell)
    assert!((base_view.more(0) - 1.25).abs() < 1e-12);

    // Overlay: add +15% INC and skip source 3 (30% INC) -> 10 + 15 = 25%
    let add = [Mod::new(0, ModType::Inc, 15.0, 0, 0, 99)];
    let ov = base_view.with_overlay(&add, &[], &[], &[], &[], &[3]);
    assert_eq!(ov.sum(ModType::Inc, 0), 25.0);
    // Original base untouched!
    assert_eq!(base_view.sum(ModType::Inc, 0), 40.0);
}

#[test]
fn moddb_tag_evaluation_covers_core_tags() {
    let tags = vec![
        ModTag::Condition { var: 0, neg: false },
        ModTag::Multiplier {
            var: 0,
            actor: ActorKind::Player,
            div: 2.0,
            limit: 3.0,
            has_limit: true,
            limit_total: false,
            base: 0.0,
            invert: false,
        },
        ModTag::PerStat {
            stat_id: 2,
            actor: ActorKind::Player,
            div: 10.0,
            limit: 0.0,
            has_limit: false,
            limit_total: false,
            base: 0.0,
        },
        ModTag::PercentStat {
            stat_id: 2,
            actor: ActorKind::Player,
            percent: 15.0,
            floor: false,
            limit: 0.0,
            has_limit: false,
            limit_total: false,
            base: 0.0,
        },
    ];
    let mods = vec![
        Mod::new(0, ModType::Inc, 10.0, 0, 0, 1).with_tags(0, 1),
        Mod::new(0, ModType::Inc, 5.0, 0, 0, 1).with_tags(1, 1),
        Mod::new(0, ModType::Base, 4.0, 0, 0, 1).with_tags(2, 1),
        Mod::new(1, ModType::Base, 1.0, 0, 0, 1).with_tags(3, 1),
    ];
    let db = ModDB::from_mods(8, mods, tags, vec![], vec![]);
    let ctx = EvalContext {
        player_conditions: vec![true],
        player_multipliers: vec![10.0], // div 2 = 5, capped at 3 -> 5 * 3 = 15
        player_stats: vec![0.0, 0.0, 55.0], // PerStat floor(55/10)=5 -> 4*5=20; PercentStat ceil(1 * 55*0.15)=ceil(8.25)=9
        ..EvalContext::default()
    };
    let v = db.query(&ctx);
    assert_eq!(v.sum(ModType::Inc, 0), 25.0);
    assert_eq!(v.sum(ModType::Base, 0), 20.0);
    assert_eq!(v.sum(ModType::Base, 1), 9.0);
}

#[test]
fn conversion_and_gain_as_extra_follow_poe2_rules() {
    let snap = make_test_snapshot();
    let mut conv = ConversionMatrix::default();
    // 50% Phys -> Lightning, 50% Phys -> Fire, plus 20% Phys gained as Fire extra
    conv.convert[DamageType::Physical as usize][DamageType::Lightning as usize] = 0.5;
    conv.convert[DamageType::Physical as usize][DamageType::Fire as usize] = 0.5;
    conv.remain[DamageType::Physical as usize] = 0.0;
    conv.gain[DamageType::Physical as usize][DamageType::Fire as usize] = 0.2;

    let (min_out, max_out) = apply_conversion_and_gain(&[100.0, 0.0, 0.0, 0.0, 0.0], &[200.0, 0.0, 0.0, 0.0, 0.0], &conv);
    // Phys remaining = 0, Light = 50..100, Fire = 50..100 (conv) + 20% of converted? Wait: calcGainedDamage in PoB2 uses base*mult + converted[src]!
    // Since Phys has mult=0 and converted[Phys]=0, gain applies when gain is on Light/Fire or unconverted Phys.
    assert_eq!(min_out[DamageType::Physical as usize], 0.0);
    assert_eq!(min_out[DamageType::Lightning as usize], 50.0);
    assert_eq!(max_out[DamageType::Lightning as usize], 100.0);
    assert_eq!(min_out[DamageType::Fire as usize], 50.0);

    // Gain-as-extra on unconverted Phys (50% remain):
    let mut conv2 = ConversionMatrix::default();
    conv2.convert[0][3] = 0.5;
    conv2.remain[0] = 0.5;
    conv2.gain[0][3] = 0.2; // 20% of remaining 50 = +10 min Fire
    let (m2, _) = apply_conversion_and_gain(&[100.0, 0.0, 0.0, 0.0, 0.0], &[100.0, 0.0, 0.0, 0.0, 0.0], &conv2);
    assert!((m2[0] - 50.0).abs() < 1e-12);
    assert!((m2[3] - 60.0).abs() < 1e-12);

    // PoE2 non-inheriting INC/MORE: Fire gets Damage (100%) + FireDamage (80%) = 2.8x (does NOT inherit PhysicalDamage 50%!).
    let view = snap.player_db.query(&snap.ctx);
    let (fmin, fmax) = calc_hit_damage_range(&view, &snap, DamageType::Fire, 100.0, 100.0);
    assert_eq!((fmin, fmax), (280.0, 280.0));
}

#[test]
fn defence_formulas_match_pob2_preview_exact() {
    // ArmourRatio = 10 -> 1000 armour vs 100 raw = 1000 / 2000 = 50%
    assert!((armour_reduction_f(1000.0, 100.0) - 50.0).abs() < 1e-12);
    assert!((armour_reduction_f(0.0, 100.0) - 0.0).abs() < 1e-12);
    assert!((armour_reduction_f(-1000.0, 100.0) + 50.0).abs() < 1e-12);

    // player_hit_chance: (1000 * 1.25) / (1000 + 200 * 0.3) * 100 = 117.9 -> capped 100
    assert_eq!(player_hit_chance(200.0, 1000.0), 100.0);
    assert_eq!(player_hit_chance(5000.0, 1000.0), 50.0); // 1250 / 2500 = 50%

    // monster_hit_chance: (1 - 0.95 * 4000 / (4000 + 4 * 1000)) * 100 = (1 - 0.475) * 100 = 52.5 -> 53
    assert_eq!(monster_hit_chance(4000.0, 1000.0), 53.0);

    // deflect_chance: 100 - round(1000 / (1000 + 10000 * 0.12) * 150 - 50) = 100 - round(68.18 - 50) = 82
    assert_eq!(deflect_chance(10000.0, 1000.0), 82.0);
    assert_eq!(deflect_chance(0.0, 1000.0), 0.0);
}

#[test]
fn delta_eval_exact_perturbations_and_structural_guards() {
    let snap = make_test_snapshot();
    let s = |k: &str| sid(&snap.stat_names, k);
    let mut scratch = DeltaScratch::default();

    // 1. Empty delta -> exact zero
    let r0 = eval_delta(&snap, &CandidateDelta::default(), &mut scratch);
    assert_eq!(r0.status, EvalStatus::Exact);
    assert_eq!(r0.metrics, [0.0; 6]);

    // 2. +20 Str -> +40 base Life * 1.5 inc = +60 Life -> 1560
    let d_str = CandidateDelta {
        add_mods: vec![Mod::new(s("Str"), ModType::Base, 20.0, 0, 0, 10)],
        ..CandidateDelta::default()
    };
    let r_str = eval_delta(&snap, &d_str, &mut scratch);
    assert_eq!(r_str.status, EvalStatus::Exact);
    assert_eq!(r_str.new_life, 1560.0);
    assert!(r_str.metrics[1] > 0.0); // EHP rose
    assert!(r_str.metrics[2] > 0.0); // PhysMaxHit rose
    assert!(r_str.metrics[3] > 0.0); // EleMaxHit rose

    // 3. +30% Fire resist caps at 75% (50 -> 75, overcap 5%)
    let d_res = CandidateDelta {
        add_mods: vec![Mod::new(s("FireResist"), ModType::Base, 30.0, 0, 0, 11)],
        ..CandidateDelta::default()
    };
    let r_res = eval_delta(&snap, &d_res, &mut scratch);
    assert_eq!(r_res.status, EvalStatus::Exact);
    assert_eq!(r_res.new_resists[DamageType::Fire as usize], 75.0);
    assert!(r_res.new_ele_max_hit > snap.baseline.ele_max_hit());

    // 4. +25% increased Damage -> (1 + 1.5 + 0.25) / (1 + 1.5) = 2.75 / 2.5 = 1.1x DPS
    let d_dmg = CandidateDelta {
        add_mods: vec![Mod::new(s("Damage"), ModType::Inc, 25.0, 0, 0, 12)],
        ..CandidateDelta::default()
    };
    let r_dmg = eval_delta(&snap, &d_dmg, &mut scratch);
    assert_eq!(r_dmg.status, EvalStatus::Exact);
    assert!((r_dmg.metrics[0] - 1.1f64.ln()).abs() < 1e-12);

    // 5. Batch evaluation matches single evaluation
    let batch = [d_str, d_res, d_dmg];
    let mut out = vec![
        DeltaEvalResult::from_baseline(&snap.baseline, false, EvalStatus::Exact, GuardFlags::NONE);
        3
    ];
    eval_deltas_batch(&snap, &batch, &mut out, &mut scratch);
    assert!((out[2].metrics[0] - r_dmg.metrics[0]).abs() < 1e-15);

    // 6. Structural guards trap cleanly!
    let guard_cases: &[(&str, CandidateDelta, u32)] = &[
        (
            "keystone",
            CandidateDelta {
                touches_keystone: true,
                ..CandidateDelta::default()
            },
            GuardFlags::KEYSTONE,
        ),
        (
            "jewel_socket",
            CandidateDelta {
                touches_jewel_socket: true,
                ..CandidateDelta::default()
            },
            GuardFlags::JEWEL_SOCKET,
        ),
        (
            "weapon",
            CandidateDelta {
                touches_weapon: true,
                ..CandidateDelta::default()
            },
            GuardFlags::WEAPON_CHANGE,
        ),
        (
            "skill_grant",
            CandidateDelta {
                touches_skill_grant: true,
                ..CandidateDelta::default()
            },
            GuardFlags::SKILL_GRANT,
        ),
        (
            "unsupported_mod",
            CandidateDelta {
                add_mods: vec![Mod::new(s("Damage"), ModType::Unsupported, 0.0, 0, 0, 1)],
                ..CandidateDelta::default()
            },
            GuardFlags::UNSUPPORTED_MOD,
        ),
        (
            "list_mod",
            CandidateDelta {
                add_mods: vec![Mod::new(s("Damage"), ModType::List, 0.0, 0, 0, 1)],
                ..CandidateDelta::default()
            },
            GuardFlags::LIST_MOD,
        ),
        (
            "unsupported_tag",
            CandidateDelta {
                add_mods: vec![Mod::new(s("Damage"), ModType::Inc, 10.0, 0, 0, 1).with_tags(0, 1)],
                add_tags: vec![ModTag::Unsupported { raw_tag: 7 }],
                ..CandidateDelta::default()
            },
            GuardFlags::UNSUPPORTED_TAG,
        ),
        (
            "conversion",
            CandidateDelta {
                add_mods: vec![Mod::new(s("PhysicalDamageConvertToLightning"), ModType::Base, 50.0, 0, 0, 1)],
                ..CandidateDelta::default()
            },
            GuardFlags::CONVERSION,
        ),
        (
            "exotic_stat",
            CandidateDelta {
                add_mods: vec![Mod::new(s("SomeExoticUnmodeledStat"), ModType::Base, 5.0, 0, 0, 1)],
                ..CandidateDelta::default()
            },
            GuardFlags::EXOTIC_STAT,
        ),
        (
            "override_flag",
            CandidateDelta {
                add_mods: vec![Mod::new(s("ChaosInoculation"), ModType::Flag, 1.0, 0, 0, 1)],
                ..CandidateDelta::default()
            },
            GuardFlags::OVERRIDE_STRUCTURAL,
        ),
        (
            "attribute_shortfall",
            CandidateDelta {
                add_mods: vec![Mod::new(s("Str"), ModType::Base, -30.0, 0, 0, 1)],
                ..CandidateDelta::default()
            },
            GuardFlags::ATTRIBUTE_SHORTFALL,
        ),
    ];
    for (name, delta, expected_flag) in guard_cases {
        let res = eval_delta(&snap, delta, &mut scratch);
        assert_eq!(res.status, EvalStatus::NeedsOracle, "case {name} must trap");
        assert!(res.guard_reasons.contains(*expected_flag), "case {name} missing flag {expected_flag}");
    }
}

#[test]
fn arch6_dag_simd_parity_across_all_supported_tiers() {
    let snap = make_test_snapshot();
    let dag = CompiledBuildDag::specialize(&snap);
    let tier = detect_simd_tier();
    std::println!("Detected SIMD tier: {:?}", tier);

    // 19 items exercises full 8-wide AVX-512, 4-wide AVX2, AND tail handling!
    let mut params = vec![[0.0f64; DAG_PARAM_COUNT]; 19];
    for (i, p) in params.iter_mut().enumerate() {
        p[DagParams::D_DMG_MORE_FACTOR] = 1.0;
        if i > 0 {
            let f = i as f64;
            p[DagParams::D_LIFE_FLAT] = f * 25.0;
            p[DagParams::D_LIFE_INC_PCT] = f * 2.0;
            p[DagParams::D_ES_FLAT] = f * 15.0;
            p[DagParams::D_ARMOUR_FLAT] = f * 120.0;
            p[DagParams::D_EVASION_FLAT] = f * 90.0;
            p[DagParams::D_DMG_INC_PCT] = f * 5.0;
            p[DagParams::D_DMG_MORE_FACTOR] = 1.0 + f * 0.02;
            p[DagParams::D_CRIT_INC_PCT] = f * 8.0;
            p[DagParams::D_CRIT_MULT_ADD] = f * 0.03;
            p[DagParams::D_SPEED_INC_PCT] = f * 1.5;
            p[DagParams::D_ALL_RES] = (f * 2.0).min(30.0);
            p[DagParams::D_SPIRIT_FLAT] = f * 3.0;
            p[DagParams::D_MANA_REGEN_INC_PCT] = f * 4.0;
        }
    }

    let mut out_scalar = vec![[0.0f64; DAG_OUT_COUNT]; params.len()];
    let mut out_dispatch = vec![[0.0f64; DAG_OUT_COUNT]; params.len()];
    dag.eval_batch_scalar(&params, &mut out_scalar);
    dag.eval_batch(&params, &mut out_dispatch);

    // No-op item 0 must be exact zero on every lane
    for k in 0..DAG_OUT_COUNT {
        assert!(out_scalar[0][k].abs() < 1e-12, "noop lane {k}: {}", out_scalar[0][k]);
    }

    // Dispatched tier matches scalar within 1e-12 across every lane & item
    for i in 0..params.len() {
        for k in 0..DAG_OUT_COUNT {
            let diff = (out_scalar[i][k] - out_dispatch[i][k]).abs();
            assert!(diff < 1e-12, "dispatch parity fail [{i}][{k}]: {} vs {}", out_scalar[i][k], out_dispatch[i][k]);
        }
    }

    // Explicitly verify AVX2 & AVX-512F kernels when supported
    #[cfg(target_arch = "x86_64")]
    {
        if matches!(tier, SimdTier::Avx2Fma | SimdTier::Avx512F) {
            let mut out_avx2 = vec![[0.0f64; DAG_OUT_COUNT]; params.len()];
            unsafe {
                dag.eval_batch_avx2(&params, &mut out_avx2);
            }
            for i in 0..params.len() {
                for k in 0..DAG_OUT_COUNT {
                    assert!((out_scalar[i][k] - out_avx2[i][k]).abs() < 1e-12);
                }
            }
        }
        if tier == SimdTier::Avx512F {
            let mut out_avx512 = vec![[0.0f64; DAG_OUT_COUNT]; params.len()];
            unsafe {
                dag.eval_batch_avx512(&params, &mut out_avx512);
            }
            for i in 0..params.len() {
                for k in 0..DAG_OUT_COUNT {
                    assert!((out_scalar[i][k] - out_avx512[i][k]).abs() < 1e-12);
                }
            }
        }
    }
}

#[test]
fn regression_fixes_round_1_to_4() {
    let mut names = make_stat_names();
    for extra in [
        "StrDex",
        "DeflectEffect",
        "ArmourDefense",
        "ArmourAppliesToFireDamageTaken",
        "ArmourAppliesToColdDamageTaken",
        "ArmourAppliesToLightningDamageTaken",
        "EvasionAppliesToFireDamageTaken",
        "EvasionAppliesToColdDamageTaken",
        "EvasionAppliesToLightningDamageTaken",
        "FireDamageTakenFromManaBeforeLife",
        "AegisValue",
        "EnemyAccuracyDistancePenalty",
        "EnemyHeavyStunBuildup",
        "ManaFlaskChargesGained",
        "ManaRecoup",
        "LowestAttribute",
        "EnergyShieldOnHelmet",
    ] {
        if !names.iter().any(|x| x == extra) {
            names.push(String::from(extra));
        }
    }
    let s = |k: &str| sid(&names, k);

    // 1. StrDex hybrid metadata must NOT double-count Str +10 / Dex +10
    {
        let pmods = vec![
            Mod::new(s("Str"), ModType::Base, 100.0, 0, 0, 1),
            Mod::new(s("Dex"), ModType::Base, 100.0, 0, 0, 1),
            Mod::new(s("Life"), ModType::Base, 1000.0, 0, 0, 1),
        ];
        let mut b = BaselineOutputs::default();
        b.str_val = 100.0;
        b.dex_val = 100.0;
        b.life = 1000.0;
        b.total_hit_pool = [1000.0; 5];
        b.total_ehp = 1000.0;
        b.max_hit = [1000.0; 5];
        let snap = BuildSnapshot::new(
            names.clone(),
            ModDB::from_mods(names.len(), pmods, vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            EvalContext::default(),
            SkillMeta::default(),
            b,
            vec![],
        );
        let d = CandidateDelta {
            add_mods: vec![
                Mod::new(s("Str"), ModType::Base, 10.0, 0, 0, 2),
                Mod::new(s("Dex"), ModType::Base, 10.0, 0, 0, 2),
                Mod::new(s("StrDex"), ModType::Base, 10.0, 0, 0, 2),
            ],
            ..CandidateDelta::default()
        };
        let mut sc = DeltaScratch::default();
        let r = eval_delta(&snap, &d, &mut sc);
        assert_eq!(r.status, EvalStatus::Exact);
        assert_eq!(r.new_life, 1020.0); // +20, NOT +40!
    }

    // 2. output.PhysicalDamageReduction (phys_flat_dr) must NOT double-count armour DR
    {
        let pmods = vec![
            Mod::new(s("Life"), ModType::Base, 2000.0, 0, 0, 1),
            Mod::new(s("Armour"), ModType::Base, 1000.0, 0, 0, 1),
        ];
        let mut b = BaselineOutputs::default();
        b.life = 2000.0;
        b.armour = 1000.0;
        b.phys_flat_dr = 50.0; // PoB2 output.PhysicalDamageReduction already includes armour!
        b.enemy_damage = [100.0, 0.0, 0.0, 0.0, 0.0];
        b.total_hit_pool = [2000.0; 5];
        b.max_hit = [2200.0; 5];
        b.total_ehp = 4000.0;
        let snap = BuildSnapshot::new(
            names.clone(),
            ModDB::from_mods(names.len(), pmods, vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            EvalContext::default(),
            SkillMeta::default(),
            b,
            vec![],
        );
        let d = CandidateDelta {
            add_mods: vec![Mod::new(s("Armour"), ModType::Base, 1000.0, 0, 0, 2)],
            ..CandidateDelta::default()
        };
        let mut sc = DeltaScratch::default();
        let r = eval_delta(&snap, &d, &mut sc);
        assert_eq!(r.status, EvalStatus::Exact);
        // 1000 arm vs 100 raw -> 50% DR (0.50 taken); 2000 arm vs 100 raw -> 67% DR (0.33 taken)
        // Must NOT be clamped at 90% DR cap!
        assert!(r.metrics[1] > 0.30, "expected large EHP jump, got {}", r.metrics[1]);
        assert!(r.metrics[2] > 0.035, "expected PhysMaxHit jump, got {}", r.metrics[2]);
    }

    // 3. DeflectEffect changes must update EHP (Trained Deflection regression)
    {
        let mut b = BaselineOutputs::default();
        b.life = 2000.0;
        b.total_hit_pool = [2000.0; 5];
        b.max_hit = [2000.0; 5];
        b.enemy_damage = [1000.0, 0.0, 0.0, 0.0, 0.0];
        b.deflect_chance = 50.0;
        b.deflect_effect = 40.0;
        b.total_ehp = 2500.0;
        let snap = BuildSnapshot::new(
            names.clone(),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            EvalContext::default(),
            SkillMeta::default(),
            b,
            vec![],
        );
        let d = CandidateDelta {
            add_mods: vec![Mod::new(s("DeflectEffect"), ModType::Base, 10.0, 0, 0, 2)],
            ..CandidateDelta::default()
        };
        let mut sc = DeltaScratch::default();
        let r = eval_delta(&snap, &d, &mut sc);
        assert_eq!(r.status, EvalStatus::Exact);
        // (1 - 0.5*0.4) / (1 - 0.5*0.5) = 0.80 / 0.75
        let want = (0.80f64 / 0.75f64).ln();
        assert!((r.metrics[1] - want).abs() < 1e-10, "got {} vs {}", r.metrics[1], want);
    }

    // 4. Chaos-2x-ES backwards hit-by-hit order + taken_hit anchoring (b[6] Melding + b[26] Sustainable Practices)
    {
        let mut b = BaselineOutputs::default();
        b.life = 2171.0;
        b.energy_shield = 1087.0;
        b.total_hit_pool = [3258.0, 3258.0, 3258.0, 3258.0, 2714.5];
        b.max_hit = [3258.0; 5];
        b.enemy_damage = [977.59325, 977.59325, 977.59325, 977.59325, 391.0373];
        b.resist = [0.0, 75.0, 75.0, 75.0, 57.0];
        b.resist_total = [0.0, 75.0, 75.0, 75.0, 57.0];
        b.enemy_pen = [0.0, 3.0, 3.0, 3.0, 0.0];
        b.taken_hit = [977.59325, 273.72611, 273.72611, 273.72611, 168.146039];
        b.deflect_chance = 4.0;
        b.deflect_effect = 40.0;
        b.evade_chance = 13.0;
        b.total_ehp = 7798.2185;
        let pmods = vec![
            Mod::new(s("EnergyShield"), ModType::Base, 811.0, 0, 0, 1),
            Mod::new(s("EnergyShield"), ModType::Inc, 34.0, 0, 0, 1),
        ];
        let snap = BuildSnapshot::new(
            names.clone(),
            ModDB::from_mods(names.len(), pmods, vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            EvalContext::default(),
            SkillMeta::default(),
            b,
            vec![],
        );
        let d = CandidateDelta {
            add_mods: vec![Mod::new(s("EnergyShield"), ModType::Inc, 40.0, 0, 0, 2)],
            ..CandidateDelta::default()
        };
        let mut sc = DeltaScratch::default();
        let r = eval_delta(&snap, &d, &mut sc);
        assert_eq!(r.status, EvalStatus::Exact);
        assert!((r.metrics[1] - 0.09964).abs() < 0.001, "b[6] Melding EHP got {} (new_es={}, new_life={}, new_ehp={}, new_phys={}, new_ele={}, new_chaos={})", r.metrics[1], r.new_es, r.new_life, r.new_ehp, r.new_phys_max_hit, r.new_ele_max_hit, r.new_chaos_max_hit);
    }

    // 5. Inert stats return exact zero; ManaRecoup MUST trap (LimitEHPSpeedup quirk);
    //    unresolved PerStat on delta (STAT_UNSET) MUST trap; partial MoM & Aegis MUST trap;
    //    ReservationDPS / multi-group FullDPS / fixed attack time MUST trap cleanly.
    {
        let mut b = BaselineOutputs::default();
        b.life = 2000.0;
        b.mana = 500.0;
        b.armour = 1000.0;
        b.total_hit_pool = [2000.0; 5];
        b.max_hit = [2000.0; 5];
        b.total_ehp = 2000.0;
        b.total_dps = 1000.0;
        b.total_dot_dps = 200.0;
        b.combined_dps = 1400.0; // includes ReservationDPS
        b.speed = 1.0;
        let mut sm = SkillMeta::default();
        sm.base_time = 1.0;
        let pmods = vec![
            Mod::new(s("Armour"), ModType::Base, 1000.0, 0, 0, 1),
            Mod::new(s("Speed"), ModType::Inc, 20.0, 0, 0, 1), // mismatch vs b.speed = 1.0
            Mod::new(s("FireDamageTakenFromManaBeforeLife"), ModType::Base, 20.0, 0, 0, 1),
            Mod::new(s("AegisValue"), ModType::Max, 500.0, 0, 0, 1),
            Mod::new(s("EnemyAccuracyDistancePenalty"), ModType::Flag, 1.0, 0, 0, 1),
        ];
        let snap = BuildSnapshot::new(
            names.clone(),
            ModDB::from_mods(names.len(), pmods, vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            EvalContext::default(),
            sm,
            b,
            vec![],
        );
        let mut sc = DeltaScratch::default();

        // Inert stats -> Exact zero
        let d_inert = CandidateDelta {
            add_mods: vec![
                Mod::new(s("EnemyHeavyStunBuildup"), ModType::Inc, 30.0, 0, 0, 2),
                Mod::new(s("ManaFlaskChargesGained"), ModType::Inc, 15.0, 0, 0, 2),
            ],
            ..CandidateDelta::default()
        };
        let r_inert = eval_delta(&snap, &d_inert, &mut sc);
        assert_eq!(r_inert.status, EvalStatus::Exact);
        assert_eq!(r_inert.metrics, [0.0; 6]);

        // ManaRecoup -> NeedsOracle
        let d_recoup = CandidateDelta {
            add_mods: vec![Mod::new(s("ManaRecoup"), ModType::Base, 20.0, 0, 0, 2)],
            ..CandidateDelta::default()
        };
        assert_eq!(eval_delta(&snap, &d_recoup, &mut sc).status, EvalStatus::NeedsOracle);

        // Unresolved PerStat (STAT_UNSET) on delta -> NeedsOracle
        let d_perstat = CandidateDelta {
            add_mods: vec![Mod::new(s("Damage"), ModType::Inc, 2.0, 0, 0, 2).with_tags(0, 1)],
            add_tags: vec![ModTag::PerStat {
                stat_id: poe2_moddb::STAT_UNSET,
                actor: ActorKind::Player,
                div: 5.0,
                limit: 0.0,
                has_limit: false,
                limit_total: false,
                base: 0.0,
            }],
            ..CandidateDelta::default()
        };
        assert_eq!(eval_delta(&snap, &d_perstat, &mut sc).status, EvalStatus::NeedsOracle);

        // Partial MoM on Mana change -> NeedsOracle
        let d_mana = CandidateDelta {
            add_mods: vec![Mod::new(s("Mana"), ModType::Inc, 10.0, 0, 0, 2)],
            ..CandidateDelta::default()
        };
        assert_eq!(eval_delta(&snap, &d_mana, &mut sc).status, EvalStatus::NeedsOracle);

        // Aegis on Armour change -> NeedsOracle
        let d_arm = CandidateDelta {
            add_mods: vec![Mod::new(s("Armour"), ModType::Inc, 20.0, 0, 0, 2)],
            ..CandidateDelta::default()
        };
        assert_eq!(eval_delta(&snap, &d_arm, &mut sc).status, EvalStatus::NeedsOracle);

        // Speed mismatch (fixed attack time / dual wield) -> NeedsOracle
        let d_spd = CandidateDelta {
            add_mods: vec![Mod::new(s("Speed"), ModType::Inc, 8.0, 0, 0, 2)],
            ..CandidateDelta::default()
        };
        assert_eq!(eval_delta(&snap, &d_spd, &mut sc).status, EvalStatus::NeedsOracle);
    }

    // 6. Multi-group FullDPS traps cleanly
    {
        let mut b = BaselineOutputs::default();
        b.total_dps = 30000.0;
        b.combined_dps = 31000.0;
        b.full_dps = 88000.0;
        let mut sm = SkillMeta::default();
        sm.use_full_dps = true;
        sm.full_dps_groups = 2;
        let snap = BuildSnapshot::new(
            names.clone(),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            EvalContext::default(),
            sm,
            b,
            vec![],
        );
        let d = CandidateDelta {
            add_mods: vec![Mod::new(s("Damage"), ModType::Inc, 20.0, 0, 0, 2)],
            ..CandidateDelta::default()
        };
        let mut sc = DeltaScratch::default();
        assert_eq!(eval_delta(&snap, &d, &mut sc).status, EvalStatus::NeedsOracle);
    }
}

#[test]
fn regression_fixes_round_5_fulltree() {
    let mut names = make_stat_names();
    for extra in [
        "GemlingQuality",
        "WarcrySpeed",
        "LifeOnBlock",
        "DealNoLightning",
        "EnergyShieldAppliesToPhysicalDamageTaken",
        "Multiplier:EmpoweringWarcryCount",
        "LightningMin",
        "LightningMax",
    ] {
        if !names.iter().any(|x| x == extra) {
            names.push(String::from(extra));
        }
    }
    let s = |k: &str| sid(&names, k);
    let mut sc = DeltaScratch::default();

    // 1. GemlingQuality & WarcrySpeed must NOT be treated as inert (real DPS deltas on b[15]/b[16])
    {
        let snap = make_test_snapshot_with_names(&names);
        for st in ["GemlingQuality", "WarcrySpeed"] {
            let d = CandidateDelta {
                add_mods: vec![Mod::new(s(st), ModType::Inc, 25.0, 0, 0, 2)],
                ..CandidateDelta::default()
            };
            let r = eval_delta(&snap, &d, &mut sc);
            assert_eq!(r.status, EvalStatus::NeedsOracle, "{st} must trap");
            assert!(r.guard_reasons.contains(GuardFlags::EXOTIC_STAT));
        }
    }

    // 2. Shifted self-share physical damage in armour_reduction_f (b[26] Brush Off & Sacred Rituals)
    {
        let pmods = vec![
            Mod::new(s("Armour"), ModType::Base, 250.0, 0, 0, 1),
            Mod::new(s("Armour"), ModType::Inc, 30.0, 0, 0, 1),
            Mod::new(s("EnergyShield"), ModType::Base, 10575.0, 0, 0, 1),
        ];
        let mut b = BaselineOutputs::default();
        b.life = 1.0;
        b.chaos_inoculation = true;
        b.energy_shield = 10575.0;
        b.armour = 325.0;
        b.total_hit_pool = [10576.0; 5];
        b.max_hit = [13260.0, 37771.0, 37771.0, 37771.0, 0.0];
        b.enemy_damage = [970.35575, 970.35575, 970.35575, 970.35575, 0.0];
        b.taken_hit = [745.233216, 271.69961, 271.69961, 271.69961, 0.0];
        b.damage_shift = [[0.0; 5]; 5];
        for i in 0..5 {
            b.damage_shift[i][i] = 100.0;
        }
        b.damage_shift[0][0] = 80.0;
        b.damage_shift[0][4] = 20.0;
        b.total_ehp = 103987.4867;
        let snap = BuildSnapshot::new(
            names.clone(),
            ModDB::from_mods(names.len(), pmods, vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            EvalContext::default(),
            SkillMeta::default(),
            b,
            vec![],
        );
        // Brush Off (+15% Armour -> 363): vs shifted 776.28 -> 4.02%->4% and 4.47%->4% (0.0 EHP change!)
        let d_brush = CandidateDelta {
            add_mods: vec![Mod::new(s("Armour"), ModType::Inc, 15.0, 0, 0, 2)],
            ..CandidateDelta::default()
        };
        let r_brush = eval_delta(&snap, &d_brush, &mut sc);
        assert_eq!(r_brush.status, EvalStatus::Exact);
        assert_eq!(r_brush.metrics[1], 0.0, "shifted armour DR must stay at 4%, got {}", r_brush.metrics[1]);

        // Sacred Rituals (+60% ES applies to Phys -> eff_arm = 6670 -> 46% DR, NOT 41%!)
        let d_sacred = CandidateDelta {
            add_mods: vec![Mod::new(s("EnergyShieldAppliesToPhysicalDamageTaken"), ModType::Base, 60.0, 0, 0, 3)],
            ..CandidateDelta::default()
        };
        let r_sacred = eval_delta(&snap, &d_sacred, &mut sc);
        assert_eq!(r_sacred.status, EvalStatus::Exact);
        assert!(r_sacred.metrics[1] > 0.22, "Sacred Rituals EHP must reflect shifted DR (~0.234), got {}", r_sacred.metrics[1]);
    }

    // 3. BlockChance integer base recovery (b[3] Oil Barrage: 15 * 1.10 = 16.5 -> 17; +12% -> round(15*1.22)=18)
    //    and LifeOnBlock trap (b[17]/b[23])
    {
        let pmods = vec![
            Mod::new(s("BlockChance"), ModType::Base, 15.0, 0, 0, 1),
            Mod::new(s("BlockChance"), ModType::Inc, 10.0, 0, 0, 1),
        ];
        let mut b = BaselineOutputs::default();
        b.life = 2561.0;
        b.block_chance = 17.0;
        b.spell_block_chance = 17.0;
        b.block_chance_max = 50.0;
        b.spell_block_chance_max = 50.0;
        b.damage_category_average = true;
        b.total_hit_pool = [2561.0; 5];
        b.max_hit = [2561.0; 5];
        b.enemy_damage = [1000.0, 0.0, 0.0, 0.0, 0.0];
        b.total_ehp = 8508.746;
        let snap = BuildSnapshot::new(
            names.clone(),
            ModDB::from_mods(names.len(), pmods.clone(), vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            EvalContext::default(),
            SkillMeta::default(),
            b.clone(),
            vec![],
        );
        let d_blk = CandidateDelta {
            add_mods: vec![Mod::new(s("BlockChance"), ModType::Inc, 12.0, 0, 0, 2)],
            ..CandidateDelta::default()
        };
        let r_blk = eval_delta(&snap, &d_blk, &mut sc);
        assert_eq!(r_blk.status, EvalStatus::Exact);
        let want = (0.83f64 / 0.82f64).ln(); // 17 -> 18 (NOT 19!)
        assert!((r_blk.metrics[1] - want).abs() < 1e-6, "got {} vs {}", r_blk.metrics[1], want);

        // With LifeOnBlock -> NeedsOracle
        let mut pmods_lob = pmods;
        pmods_lob.push(Mod::new(s("LifeOnBlock"), ModType::Base, 10.0, 0, 0, 1));
        let snap_lob = BuildSnapshot::new(
            names.clone(),
            ModDB::from_mods(names.len(), pmods_lob, vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            EvalContext::default(),
            SkillMeta::default(),
            b,
            vec![],
        );
        assert_eq!(eval_delta(&snap_lob, &d_blk, &mut sc).status, EvalStatus::NeedsOracle);
    }

    // 4. b[29] Accuracy == 0 with AccuracyHitChance == 100 MUST trap on Accuracy change
    //    b[0] CritChance mismatch MUST trap on CritChance change
    //    b[28] ExertedAttack warcry count MUST trap on Speed change
    {
        let mut b = BaselineOutputs::default();
        b.total_dps = 100000.0;
        b.combined_dps = 100000.0;
        b.accuracy = 0.0;
        b.accuracy_hit_chance = 100.0;
        b.hit_chance = 100.0;
        b.crit_chance = 16.14;
        b.crit_multiplier = 4.195;
        b.speed = 2.0;
        let mut sm = SkillMeta::default();
        sm.is_attack = true;
        sm.base_crit = 11.68; // 11.68 * 1.64 = 19.16 vs 16.14 mismatch!
        sm.base_time = 0.5;
        let pmods = vec![
            Mod::new(s("CritChance"), ModType::Inc, 64.0, 0, 0, 1),
            Mod::new(s("Multiplier:EmpoweringWarcryCount"), ModType::Base, 1.0, 0, 0, 1),
        ];
        let snap = BuildSnapshot::new(
            names.clone(),
            ModDB::from_mods(names.len(), pmods, vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            EvalContext::default(),
            sm,
            b,
            vec![],
        );
        let d_acc = CandidateDelta {
            add_mods: vec![Mod::new(s("Accuracy"), ModType::Inc, -20.0, 0, 0, 2)],
            ..CandidateDelta::default()
        };
        assert_eq!(eval_delta(&snap, &d_acc, &mut sc).status, EvalStatus::NeedsOracle);
        let d_crit = CandidateDelta {
            add_mods: vec![Mod::new(s("CritChance"), ModType::Inc, -10.0, 0, 0, 2)],
            ..CandidateDelta::default()
        };
        assert_eq!(eval_delta(&snap, &d_crit, &mut sc).status, EvalStatus::NeedsOracle);
        let d_spd = CandidateDelta {
            add_mods: vec![Mod::new(s("Speed"), ModType::Inc, 9.0, 0, 0, 2)],
            ..CandidateDelta::default()
        };
        assert_eq!(eval_delta(&snap, &d_spd, &mut sc).status, EvalStatus::NeedsOracle);
    }

    // 5. b[18] DealNoLightning gives exact 0; b[11] new zero-baseline element traps cleanly
    {
        let mut b = BaselineOutputs::default();
        b.total_dps = 90000.0;
        b.combined_dps = 90000.0;
        b.hit_chance = 100.0;
        b.accuracy_hit_chance = 100.0;
        b.speed = 1.0;
        let mut sm = SkillMeta::default();
        sm.base_multiplier = 5.0;
        sm.hit_avg = [40000.0, 0.0, 0.0, 0.0, 0.0];
        sm.base_min = [1000.0, 0.0, 0.0, 0.0, 0.0];
        sm.base_max = [3000.0, 0.0, 0.0, 0.0, 0.0];
        sm.summed_min = sm.base_min;
        sm.summed_max = sm.base_max;
        let d_light = CandidateDelta {
            add_mods: vec![
                Mod::new(s("LightningMin"), ModType::Base, 1.0, 0, 0, 2),
                Mod::new(s("LightningMax"), ModType::Base, 37.0, 0, 0, 2),
            ],
            ..CandidateDelta::default()
        };
        let snap_no = BuildSnapshot::new(
            names.clone(),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(
                names.len(),
                vec![Mod::new(s("DealNoLightning"), ModType::Flag, 1.0, 0, 0, 1)],
                vec![],
                vec![],
                vec![],
            ),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            EvalContext::default(),
            sm.clone(),
            b.clone(),
            vec![],
        );
        let r_no = eval_delta(&snap_no, &d_light, &mut sc);
        assert_eq!(r_no.status, EvalStatus::Exact);
        assert_eq!(r_no.metrics[0], 0.0);

        let snap_yes = BuildSnapshot::new(
            names.clone(),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            EvalContext::default(),
            sm,
            b,
            vec![],
        );
        assert_eq!(eval_delta(&snap_yes, &d_light, &mut sc).status, EvalStatus::NeedsOracle);
    }

    // 6. b[23] Impair: flag-mismatched offensive mod on multi-group FullDPS MUST trap
    {
        let mut b = BaselineOutputs::default();
        b.total_dps = 86000.0;
        b.combined_dps = 86000.0;
        b.full_dps = 96700.0;
        let mut sm = SkillMeta::default();
        sm.use_full_dps = true;
        sm.full_dps_groups = 2;
        sm.mod_flags = 0x305;
        let snap = BuildSnapshot::new(
            names.clone(),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
            EvalContext::default(),
            sm,
            b,
            vec![],
        );
        let d_impair = CandidateDelta {
            add_mods: vec![Mod::new(s("Damage"), ModType::Inc, 25.0, 0x4_0000_0004, 0, 2)],
            ..CandidateDelta::default()
        };
        assert_eq!(eval_delta(&snap, &d_impair, &mut sc).status, EvalStatus::NeedsOracle);
    }
}

fn make_test_snapshot_with_names(names: &[String]) -> BuildSnapshot {
    let mut b = BaselineOutputs::default();
    b.life = 1000.0;
    b.total_hit_pool = [1000.0; 5];
    b.max_hit = [1000.0; 5];
    b.total_ehp = 1000.0;
    b.total_dps = 1000.0;
    b.combined_dps = 1000.0;
    BuildSnapshot::new(
        names.to_vec(),
        ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
        ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
        ModDB::from_mods(names.len(), vec![], vec![], vec![], vec![]),
        EvalContext::default(),
        SkillMeta::default(),
        b,
        vec![],
    )
}
