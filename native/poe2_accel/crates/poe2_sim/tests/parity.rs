use std::mem::{align_of, size_of};

use poe2_sim::{
    aggregate_boss_results, aggregate_map_results, batch_mitigation_eval_dispatch,
    batch_mitigation_eval_scalar, batch_philox_f32_dispatch, boss_trial_loop, comb_f64, comb_u64,
    detect_cpu_features, fill_philox_f32, fill_philox_f64, hit_and_burn, map_run_packs_and_rares,
    philox4x32_10, sim_boss_suite_item, sim_map_suite_item, uses_to_kill, whole_uses, BossScriptC,
    BossTrialParams, BossTrialResult, MTState, MapPlanC, MapPlanPackC, MapRunParams, MapRunResult,
    MitigationCurve, Philox4x32State, ScriptActionC, ScriptBarrageC, ScriptMoveC, CPU_AVX2,
    CPU_AVX512BW, CPU_AVX512DQ, CPU_AVX512F, CPU_AVX512VL, CPU_FMA, CPU_SSE41,
};

#[test]
fn struct_sizes_match_sim_native_ctypes() {
    let layout = [
        ("MTState", size_of::<MTState>(), align_of::<MTState>(), 2500, 4),
        (
            "MitigationCurve",
            size_of::<MitigationCurve>(),
            align_of::<MitigationCurve>(),
            64,
            8,
        ),
        ("ScriptMoveC", size_of::<ScriptMoveC>(), align_of::<ScriptMoveC>(), 40, 8),
        (
            "ScriptActionC",
            size_of::<ScriptActionC>(),
            align_of::<ScriptActionC>(),
            424,
            8,
        ),
        (
            "ScriptBarrageC",
            size_of::<ScriptBarrageC>(),
            align_of::<ScriptBarrageC>(),
            56,
            8,
        ),
        (
            "BossScriptC",
            size_of::<BossScriptC>(),
            align_of::<BossScriptC>(),
            13744,
            8,
        ),
        (
            "BossTrialParams",
            size_of::<BossTrialParams>(),
            align_of::<BossTrialParams>(),
            1712,
            8,
        ),
        (
            "BossTrialResult",
            size_of::<BossTrialResult>(),
            align_of::<BossTrialResult>(),
            72,
            8,
        ),
        (
            "MapPlanPackC",
            size_of::<MapPlanPackC>(),
            align_of::<MapPlanPackC>(),
            48,
            8,
        ),
        (
            "MapRunParams",
            size_of::<MapRunParams>(),
            align_of::<MapRunParams>(),
            2712,
            8,
        ),
        (
            "MapRunResult",
            size_of::<MapRunResult>(),
            align_of::<MapRunResult>(),
            136,
            8,
        ),
    ];
    for (name, sz, al, exp_sz, exp_al) in layout {
        println!("{name}: size={sz} align={al} (expected size={exp_sz} align={exp_al})");
        assert_eq!(sz, exp_sz, "{name} size mismatch");
        assert_eq!(al, exp_al, "{name} align mismatch");
    }
}

#[test]
fn mt19937_matches_cpython_312_golden_vectors() {
    struct Golden {
        seed: i64,
        u32s: [u32; 4],
        flt_bits: [u64; 4],
        uni_bits: [u64; 3],
        rbs: [u32; 6],
    }
    let goldens = [
        Golden {
            seed: 0,
            u32s: [0xd82c_07cd, 0x629f_6fbe, 0xc209_4cac, 0xe3e7_0682],
            flt_bits: [
                0x3feb_0580_f98a_7dbe,
                0x3fe8_4129_978f_9c1a,
                0x3fda_eaa5_1052_e978,
                0x3fd0_9217_8fb9_45a6,
            ],
            uni_bits: [
                0x3ff1_a739_bf07_f942,
                0x3ff1_3cf9_7055_8a9d,
                0x3fef_3ccb_f5a6_096b,
            ],
            rbs: [0, 1, 0, 8, 988, 67013],
        },
        Golden {
            seed: 42,
            u32s: [0xa3b1_799d, 0x1c80_317f, 0x0667_1ad1, 0xbdd6_40fb],
            flt_bits: [
                0x3fe4_762f_3072_00c5,
                0x3f99_9c6b_5eeb_2060,
                0x3fd1_9a14_91f5_89dc,
                0x3fcc_922b_623b_8c1c,
            ],
            uni_bits: [
                0x3ff0_ab53_e0dd_e684,
                0x3feb_70aa_9b4a_344d,
                0x3fed_d71c_af7e_6e47,
            ],
            rbs: [0, 0, 5, 8, 250, 29256],
        },
        Golden {
            seed: -12345,
            u32s: [0x6aa7_9987, 0xbb91_433a, 0x029a_7245, 0xd1f6_f86c],
            flt_bits: [
                0x3fda_a9e6_65dc_8a18,
                0x3f84_d392_d1f6_f840,
                0x3fea_6817_7b36_1de3,
                0x3fd3_1cea_56d7_52c4,
            ],
            uni_bits: [
                0x3fef_3315_c27a_ae50,
                0x3feb_4c31_1695_8ec3,
                0x3ff1_8f9d_1f48_1e15,
            ],
            rbs: [0, 2, 0, 9, 875, 48288],
        },
        Golden {
            seed: (1i64 << 40) + 7,
            u32s: [0x9d1b_b0da, 0xbf50_a462, 0xd09e_5ab5, 0xf01c_56bb],
            flt_bits: [
                0x3fe3_a376_1afd_4291,
                0x3fea_13cb_57c0_715a,
                0x3fee_3d88_c68e_df49,
                0x3fe2_40a3_fed2_8776,
            ],
            uni_bits: [
                0x3ff0_8bb8_1da5_fd2f,
                0x3ff1_82f8_19f6_7767,
                0x3ff2_22d4_842f_07e4,
            ],
            rbs: [0, 1, 4, 4, 529, 49187],
        },
    ];
    let bounds = [1u32, 3, 7, 16, 1000, 100_000];
    for g in goldens {
        let mut s = MTState::from_seed_i64(g.seed);
        let u32s = [
            s.genrand_uint32(),
            s.genrand_uint32(),
            s.genrand_uint32(),
            s.genrand_uint32(),
        ];
        assert_eq!(u32s, g.u32s, "u32 mismatch for seed {}", g.seed);

        let mut s2 = MTState::from_seed_i64(g.seed);
        let mut flts = [0.0f64; 4];
        s2.fill_random(&mut flts);
        assert_eq!(
            flts.map(|x| x.to_bits()),
            g.flt_bits,
            "random() mismatch for seed {}",
            g.seed
        );

        let mut s3 = MTState::from_seed_i64(g.seed);
        let mut unis = [0.0f64; 3];
        s3.fill_uniform(0.85, 1.15, &mut unis);
        assert_eq!(
            unis.map(|x| x.to_bits()),
            g.uni_bits,
            "uniform() mismatch for seed {}",
            g.seed
        );

        let mut s4 = MTState::from_seed_i64(g.seed);
        let rbs = bounds.map(|b| s4.randbelow(b));
        assert_eq!(rbs, g.rbs, "randbelow() mismatch for seed {}", g.seed);

        // State export/import roundtrip
        let mut raw = [0u32; 624];
        let mut idx = 0i32;
        s2.export_state(&mut raw, &mut idx);
        let mut restored = MTState::default();
        restored.init_from_state(&raw, idx);
        assert_eq!(restored.random().to_bits(), s2.random().to_bits());
    }
    // Verify i64::MIN does not panic or overflow.
    let mut s_min = MTState::from_seed_i64(i64::MIN);
    let _ = s_min.random();
    // Bulk fill_randbelow check
    let mut s_b = MTState::from_seed_i64(42);
    let mut rb_out = [0u32; 16];
    s_b.fill_randbelow(10, &mut rb_out);
    assert!(rb_out.iter().all(|&v| v < 10));
}

#[test]
fn philox4x32_10_matches_random123_kat() {
    assert_eq!(
        philox4x32_10([0, 0, 0, 0], [0, 0]),
        [0x6627_e8d5, 0xe169_c58d, 0xbc57_ac4c, 0x9b00_dbd8]
    );
    assert_eq!(
        philox4x32_10([0xffff_ffff; 4], [0xffff_ffff; 2]),
        [0x408f_276d, 0x41c8_3b0e, 0xa20b_c7c6, 0x6d54_51fd]
    );
    assert_eq!(
        philox4x32_10(
            [0x243f_6a88, 0x85a3_08d3, 0x1319_8a2e, 0x0370_7344],
            [0xa409_3822, 0x299f_31d0]
        ),
        [0xd16c_fe09, 0x94fd_cceb, 0x5001_e420, 0x2412_6ea1]
    );

    let mut st = Philox4x32State::new(0, 0);
    let f4 = st.next_f32x4([0, 0]);
    let mut buf = [0.0f32; 4];
    fill_philox_f32(0, 0, &mut buf);
    assert_eq!(f4.map(f32::to_bits), buf.map(f32::to_bits));

    let mut f64_buf = [0.0f64; 5];
    fill_philox_f64(42, 7, &mut f64_buf);
    for v in f64_buf {
        assert!((0.0..1.0).contains(&v));
    }
}

#[test]
fn kernel_a_matches_c_golden_vectors() {
    assert_eq!(comb_u64(0, 0), Some(1));
    assert_eq!(comb_u64(67, 33), Some(14_226_520_737_620_288_370));
    assert_eq!(comb_u64(68, 1), None);
    assert_eq!(comb_f64(100, 10), 17_310_309_456_440.0);
    assert_eq!(comb_f64(1100, 2), 604_450.0);
    assert!(comb_f64(1024, 512).is_finite());

    let utk_cases = [
        (5.0, 0.35, 1.2, 1, 0x4015_b49b_a07c_e2aa_u64),
        (12.5, 0.4, 2.0, 3, 0x402a_1910_b004_4268_u64),
        (20.0, 0.25, 1.5, 4, 0x4034_7999_9101_66ee_u64),
        (24.9, 0.13, 1.85, 5, 0x4039_65e7_287b_aba5_u64),
        (25.0, 0.07, 3.3, 4, 0x4039_7979_3e2e_44d1_u64),
        (24.0, 0.08, 1.5, 10, 0x4038_86fc_c6c0_e776_u64), // hits > 67!
    ];
    for (life, crit, bonus, rolls, exp_bits) in utk_cases {
        let got = uses_to_kill(life, crit, bonus, rolls);
        assert_eq!(
            got.to_bits(),
            exp_bits,
            "uses_to_kill({life},{crit},{bonus},{rolls}): got={got:.17} ({:#018x}) exp={exp_bits:#018x}",
            got.to_bits()
        );
    }

    assert_eq!(
        whole_uses(0.5, 0.4, 100.0, 15.0, 2.0, false, 0.35, 1.2, 2).to_bits(),
        0x4017_9a29_4487_65b8
    );
    assert_eq!(
        whole_uses(0.5, 0.4, 100.0, 15.0, 2.0, true, 0.35, 1.2, 2).to_bits(),
        0x4017_dddd_dddd_ddde
    );
    assert_eq!(
        whole_uses(0.3, 0.2, 0.0, 10.0, 1.0, false, 0.5, 1.5, 1).to_bits(),
        0x3fd3_3333_3333_3333
    );

    let burns: Vec<f64> = (0..10).map(|i| 10.0 + (i as f64) * 2.5).collect();
    let (best, atk) =
        hit_and_burn(0.25, 0.5, 150.0, 12.0, &burns, 4.0, 1.5, 0.3, 0.35, 1.5, 2).unwrap();
    assert_eq!(best.to_bits(), 0x4016_d1a6_01dd_c7a2);
    assert_eq!(atk.to_bits(), 0x4014_0000_0000_0000);
}

#[test]
fn simd_dispatch_matches_scalar_bit_exact() {
    let features = detect_cpu_features();
    println!(
        "CPU features=0x{features:x} (SSE41={} AVX2={} FMA={} AVX512F={} DQ={} BW={} VL={})",
        (features & CPU_SSE41) != 0,
        (features & CPU_AVX2) != 0,
        (features & CPU_FMA) != 0,
        (features & CPU_AVX512F) != 0,
        (features & CPU_AVX512DQ) != 0,
        (features & CPU_AVX512BW) != 0,
        (features & CPU_AVX512VL) != 0,
    );

    let hits: Vec<f64> = (-3..137)
        .map(|i| match i {
            -3 => -50.0,
            -2 => -0.0,
            -1 => 0.0,
            k => (k as f64) * 137.25 + 0.3,
        })
        .collect();
    let curves = [
        MitigationCurve {
            mode: 0,
            pool: 4500.0,
            ..Default::default()
        },
        MitigationCurve {
            mode: 1,
            max_hit: 12000.0,
            pool: 4500.0,
            ..Default::default()
        },
        MitigationCurve {
            mode: 2,
            armour: 18500.0,
            armour_ratio: 10.0,
            max_pdr: 0.90,
            res_mult: 0.25,
            other_mult: 0.88,
            ..Default::default()
        },
    ];

    for curve in &curves {
        let mut scalar = vec![0.0f64; hits.len()];
        batch_mitigation_eval_scalar(&hits, curve, &mut scalar);

        for mask in [0u32, CPU_AVX2, CPU_AVX512F, features] {
            let mut got = vec![0.0f64; hits.len()];
            batch_mitigation_eval_dispatch(&hits, curve, &mut got, mask);
            for (i, (a, b)) in scalar.iter().zip(got.iter()).enumerate() {
                assert_eq!(
                    a.to_bits(),
                    b.to_bits(),
                    "mitigation mismatch mode={} mask=0x{mask:x} idx={i}: scalar={a} got={b}",
                    curve.mode
                );
            }
        }
    }

    let mut philox_scalar = vec![0.0f32; 113];
    fill_philox_f32(0xDEAD_BEEF_CAFE_BABE, 17, &mut philox_scalar);
    for mask in [0u32, CPU_AVX2, CPU_AVX512F, features] {
        let mut got = vec![0.0f32; 113];
        batch_philox_f32_dispatch(0xDEAD_BEEF_CAFE_BABE, 17, &mut got, mask);
        assert_eq!(
            philox_scalar.iter().map(|x| x.to_bits()).collect::<Vec<_>>(),
            got.iter().map(|x| x.to_bits()).collect::<Vec<_>>(),
            "philox f32 mismatch mask=0x{mask:x}"
        );
    }
}

fn sample_boss_params() -> BossTrialParams {
    let mut p = BossTrialParams::default();
    p.runs = 4;
    p.extra_portals = 2;
    p.dt = 0.05;
    p.boss_hp = 500_000.0;
    p.boss_timeout_seconds = 60.0;
    p.damage_required = 500_000.0;
    p.eff_boss_hit_interval = 1.6;
    p.eff_boss_slam_interval = 5.2;
    p.boss_interval_mult = 1.0;
    p.enfeeble_boss_dmg_mult = 0.92;
    p.base_phys_hit = 1800.0;
    p.base_ele_hit = 2400.0;
    p.base_chaos_hit = 900.0;
    p.slam_phys = 4200.0;
    p.slam_ele = 5600.0;
    p.slam_chaos = 2200.0;
    p.arena_dot_eff_ps = 35.0;
    p.arena_tick = 35.0 * p.dt;

    p.max_life = 3200.0;
    p.max_es = 2400.0;
    p.es_cap = 2400.0;
    p.max_mana = 1200.0;
    p.pool = 5600.0;
    p.mom_frac = 0.2;
    p.chaos_es_mult = 2.0;
    p.init_life = 3200.0;
    p.init_es = 2400.0;
    p.init_mana = 1200.0;
    p.init_life_flask_charges = 60.0;
    p.init_mana_flask_charges = 60.0;
    p.init_ghost_shrouds = 3;

    p.phys_taken = MitigationCurve {
        mode: 2,
        armour: 12000.0,
        armour_ratio: 10.0,
        max_pdr: 0.9,
        res_mult: 1.0,
        other_mult: 0.95,
        ..Default::default()
    };
    p.ele_taken = MitigationCurve {
        mode: 2,
        armour: 0.0,
        armour_ratio: 10.0,
        max_pdr: 0.9,
        res_mult: 0.25,
        other_mult: 0.25,
        ..Default::default()
    };
    p.chaos_taken = MitigationCurve {
        mode: 2,
        armour: 0.0,
        armour_ratio: 10.0,
        max_pdr: 0.9,
        res_mult: 0.45,
        other_mult: 0.45,
        ..Default::default()
    };

    p.calm_evade = 0.25;
    p.calm_deflect = 0.15;
    p.calm_taken = 1.0;
    p.hit_evade = 0.20;
    p.hit_deflect = 0.10;
    p.hit_taken = 1.05;
    p.block_p = 0.30;
    p.spell_block_p = 0.25;
    p.dmg_taken_on_block = 0.0;
    p.deflect_mult = 0.65;
    p.kite_avoid_p = 0.15;
    p.slam_dodge_p = 0.55;
    p.dodge_pause_s = 0.4;
    p.blink_cooldown = 3.0;
    p.stats_evasion = 6500.0;

    p.rec_m = 1.0;
    p.es_delay_cfg = 4.0;
    p.es_recharge_ps = 750.0;
    p.mana_gain = 18.0;
    p.upkeep = 120.0;
    p.mana_needed = 24.0;
    p.raw_skill_cost = 40.0;
    p.mana_flask_at = 350.0;
    p.life_flask_at = 1900.0;
    p.life_flask_total = 1600.0;
    p.mana_flask_total = 900.0;
    p.life_flask_rate = 400.0;
    p.mana_flask_rate = 300.0;
    p.lf_capacity = 60.0;
    p.lf_cost = 15.0;
    p.lf_duration = 4.0;
    p.lf_gain = 1.0;
    p.lf_instant = 0.25;
    p.mf_capacity = 60.0;
    p.mf_cost = 15.0;
    p.mf_duration = 3.0;
    p.mf_gain = 1.0;
    p.mf_instant = 0.20;

    p.life_regen_tick = 12.0;
    p.es_regen_tick = 5.0;
    p.es_leech_tick = 8.0;
    p.life_gain_tick = 14.0;
    p.leech_tick = 10.0;
    p.has_conv = 1;
    p.conv_mana_cost = 45.0;
    p.conv_cast_rate = 2.0;
    p.conv_duration = 2.5;
    p.conv_cooldown = 16.0;
    p.has_ghost_dance = 1;
    p.has_time_of_need = 1;
    p.has_alchemist_boon = 1;
    p.has_blink = 1;
    p.can_overleech = 1;
    p.life_leech_overflow = 1;
    p.life_leech_full_factor = 0.5;
    p.stagger_delay_s = 2.0;
    p.stagger_echo_ratio = 0.2;
    p.stagger_is_dot = 1;

    p.base_uptime = 0.88;
    p.damage_tick = 3200.0;
    p.ailment_tick = 600.0;
    p.flows = 0.7;
    p.cc_duration_s = 1.5;
    p.cc_rate_per_s = 0.12;
    p.n_phase_breaks = 1;
    p.phase_breaks[0] = 250_000.0;
    p.scripted_post_phase_attack = 1;

    p.has_uses = 1;
    p.use_ailments = 1;
    p.use_rate = 3.2;
    p.use_crit = 0.35;
    p.use_bonus = 1.6;
    p.use_lost = 0.5;
    p.use_chance = 0.65;
    p.use_ordinary = 0.45;
    p.use_rolls = 0.2;
    p.use_many = 5.0;
    p.use_limit = 8;
    p.use_steps = 80;
    p.use_each = 1;

    p.has_clips = 1;
    p.clip_size = 12.0;
    p.clip_rate = 4.0;
    p.clip_reload = 1.2;
    p.clip_steady = 1.1;
    p.clip_firing_share = 0.8;
    p.clip_n_parts = 1;
    p.clip_part_window[0] = 4.0;
    p.clip_part_percent[0] = 2.5;
    p.es_loss_ps = 35.0;
    p.life_flask_instant_amt = p.lf_instant * p.life_flask_total;
    p.conv_early_end_resumes_cd = 0;
    p
}

fn sample_boss_script() -> BossScriptC {
    let mut sc = BossScriptC::default();
    sc.has_script = 1;
    sc.n_opening = 2;
    sc.n_later = 2;
    sc.beam_index = 0;
    sc.has_corridor = 1;
    sc.has_chain = 1;
    sc.downtime = 2.0;
    sc.corridor_at = 6.0;
    sc.chain_after = 4.0;
    sc.away = 1.5;
    sc.away_within = 3.0;
    sc.corridor = ScriptBarrageC {
        count: 5,
        _pad: 0,
        windup: 1.0,
        spacing: 0.4,
        immune: 1.5,
        chance: 0.75,
        phys: 1500.0,
        ele: 2800.0,
    };
    sc.chain = ScriptBarrageC {
        count: 4,
        _pad: 0,
        windup: 0.8,
        spacing: 0.35,
        immune: 1.0,
        chance: 0.6,
        phys: 900.0,
        ele: 3200.0,
    };
    sc.opening[0].busy = 2.2;
    sc.opening[0].cooldown = 5.0;
    sc.opening[0].group_id = 0;
    sc.opening[0].n_hits = 2;
    sc.opening[0].hits[0] = ScriptMoveC {
        windup: 0.9,
        phys: 1400.0,
        ele: 1100.0,
        blood: 0.15,
        heavy: 0,
        sure: 0,
    };
    sc.opening[0].hits[1] = ScriptMoveC {
        windup: 1.7,
        phys: 2800.0,
        ele: 2200.0,
        blood: 0.25,
        heavy: 1,
        sure: 1,
    };
    sc.opening[1].busy = 1.6;
    sc.opening[1].cooldown = 2.5;
    sc.opening[1].group_id = 1;
    sc.opening[1].n_hits = 1;
    sc.opening[1].hits[0] = ScriptMoveC {
        windup: 0.7,
        phys: 0.0,
        ele: 2100.0,
        blood: 0.1,
        heavy: 0,
        sure: 0,
    };
    sc.later = sc.opening;
    sc
}

fn sample_map_params() -> (MapRunParams, Vec<MapPlanPackC>) {
    let mut p = MapRunParams::default();
    p.eff_num_packs = 6;
    p.mobs_per_pack = 8;
    p.num_rares = 2;
    p.has_map_plan = 1;
    p.has_device = 1;
    p.init_portals_left = 3;
    p.init_ghost_shrouds = 3;
    p.has_conv = 1;

    p.mob_hp = 12_000.0;
    p.rare_hp = 140_000.0;
    p.pack_hit = 800.0;
    p.rare_burst_hit = 2100.0;
    p.boss_timeout_seconds = 60.0;
    p.eff_pack_dist = 18.0;
    p.move_mps = 6.5;
    p.travel_scale = 10.0;
    p.coverage = 6.0;

    p.sc_mspd = 1.1;
    p.sc_mdmg = 1.15;
    p.sc_rare_hp = 1.2;
    p.sc_rec = 0.9;
    p.sc_shock_p = 0.25;
    p.sc_ambush_p = 0.2;
    p.sc_ground_p = 0.2;

    p.max_life = 3200.0;
    p.max_es = 2400.0;
    p.es_cap = 2400.0;
    p.max_mana = 1200.0;
    p.mom_frac = 0.2;
    p.chaos_es_mult = 2.0;
    p.stats_evasion = 6500.0;
    p.stats_armour = 12000.0;
    p.stats_speed = 3.0;
    p.stats_hits_per_use = 1.5;
    p.stats_mana_cost = 40.0;
    p.stats_clip_bonus = 0.25;
    p.stats_ailment_seconds = 4.0;
    p.stats_life_leech_rate = 180.0;
    p.stats_life_on_hit_rate = 90.0;
    p.stats_mana_leech_rate = 45.0;

    p.phys_damage = MitigationCurve {
        mode: 2,
        armour: 12000.0,
        armour_ratio: 10.0,
        max_pdr: 0.9,
        res_mult: 1.0,
        other_mult: 0.95,
        ..Default::default()
    };
    p.ele_damage = MitigationCurve {
        mode: 2,
        armour: 0.0,
        armour_ratio: 10.0,
        max_pdr: 0.9,
        res_mult: 0.25,
        other_mult: 0.25,
        ..Default::default()
    };
    p.chaos_damage = MitigationCurve {
        mode: 2,
        armour: 0.0,
        armour_ratio: 10.0,
        max_pdr: 0.9,
        res_mult: 0.45,
        other_mult: 0.45,
        ..Default::default()
    };

    p.calm_evade = 0.25;
    p.calm_deflect = 0.15;
    p.calm_taken = 1.0;
    p.hit_evade = 0.20;
    p.hit_deflect = 0.10;
    p.hit_taken = 1.05;
    p.block_p = 0.30;
    p.spell_block_p = 0.25;
    p.dmg_taken_on_block = 0.0;
    p.deflect_mult = 0.65;

    p.pressure_mult = 1.1;
    p.crit_chance = 0.1;
    p.crit_mult = 1.5;
    p.break_armour = 2000.0;
    p.ele_amp = 1.15;
    p.ele_extra = 0.1;
    p.phys_extra = 0.05;
    p.chaos_extra = 0.08;
    p.ele_res_mult = 0.25;
    p.chaos_res_mult = 0.45;

    p.eff_dps = 65_000.0;
    p.pack_curse_factor = 1.0;
    p.pack_base_dps = 18_000.0;
    p.pack_min_clear_s = 0.3;
    p.first_hit_s = 0.25;
    p.neutralize_rate = 0.35;
    p.cc_pack_frac = 0.3;
    p.eff_range_buf = 0.2;
    p.single_mob_raw = 950.0;
    p.use_setup_s = 0.1;
    p.pack_use_s = 0.35;
    p.pack_use_hit = 14_000.0;
    p.pack_crit_rolls = 2;
    p.pack_crit_chance = 0.35;
    p.pack_crit_bonus = 1.4;
    p.has_pack_fresh = 1;
    p.n_pack_fresh_burns = 8;
    p.pack_fresh_hit_share = 0.7;
    p.pack_fresh_hit = 9_500.0;
    for i in 0..8 {
        p.pack_fresh_burns[i] = 1500.0 + (i as f64) * 350.0;
    }
    p.has_pack_burn = 1;
    p.pack_burn_mean = 2.0;
    p.pack_burn_channel = 0.6;

    p.mana_drain_ps_map = 120.0;
    p.pack_upfront = 25.0;
    p.pack_life_drain = 50.0;
    p.pack_es_drain = 30.0;
    p.pack_pays_es = 1;
    p.uses_mana = 1;

    p.mana_regen = 65.0;
    p.mana_kill = 12.0;
    p.pack_mana_income = 80.0;
    p.passive_life_regen = 140.0;
    p.life_kill = 35.0;
    p.es_regen = 70.0;
    p.es_leech = 110.0;
    p.es_kill = 40.0;
    p.es_delay_cfg = 4.0;
    p.es_recharge_map_ps = 750.0;
    p.remnants_ps = 0.4;

    p.pack_leech_runs = 1;
    p.rare_leech_runs = 1;
    p.pack_leech_hit = 8000.0;
    p.pack_leech_rate_life = 120.0;
    p.pack_leech_left_life = 1.5;
    p.pack_leech_rate_es = 90.0;
    p.pack_leech_left_es = 1.2;
    p.pack_leech_rate_mana = 40.0;
    p.pack_leech_left_mana = 1.0;
    p.rare_leech_rate_life = 140.0;
    p.rare_leech_left_life = 1.8;
    p.rare_leech_rate_es = 100.0;
    p.rare_leech_left_es = 1.4;
    p.rare_leech_rate_mana = 50.0;
    p.rare_leech_left_mana = 1.2;

    p.flask_mult = 1.0;
    p.flask_gain_default = 0.5;
    p.lf_capacity = 60.0;
    p.lf_cost = 15.0;
    p.lf_duration = 4.0;
    p.lf_gain = 1.0;
    p.lf_instant = 0.25;
    p.life_flask_total = 1600.0;
    p.mf_capacity = 60.0;
    p.mf_cost = 15.0;
    p.mf_duration = 3.0;
    p.mf_gain = 1.0;
    p.mf_instant = 0.20;
    p.mana_flask_total = 900.0;

    p.rare_dps = 55_000.0;
    p.rare_drain = 110.0;
    p.rare_income = 75.0;
    p.rare_range_buffer = 0.2;
    p.rare_first_hit = 0.3;
    p.cc_rare_frac = 0.2;
    p.rare_dodge = 0.3;
    p.rare_pause = 0.4;
    p.rare_inc_dmg_mult = 1.1;
    p.rare_upfront = 30.0;
    p.rare_life_drain = 45.0;
    p.rare_es_drain = 25.0;
    p.rare_pays_es = 1;
    p.rare_crit_rolls = 2;
    p.rare_clip_bonus = 0.2;
    p.rare_use_s = 0.35;
    p.rare_ailment_seconds = 4.0;
    p.rare_crit_chance = 0.35;
    p.rare_crit_bonus = 1.4;
    p.has_rare_fresh = 1;
    p.n_rare_fresh_burns = 6;
    p.rare_fresh_hit_share = 0.6;
    for i in 0..6 {
        p.rare_fresh_burns[i] = 2000.0 + (i as f64) * 500.0;
    }
    p.has_rare_burn = 1;
    p.rare_burn_mean = 2.0;
    p.rare_burn_channel = 0.6;
    p.rare_life_income = 180.0;
    p.rare_es_leech = 110.0;
    p.rare_mana_regen = 65.0;
    p.rare_life_leech_rate = 140.0;
    p.rare_life_on_kill = 120.0;
    p.rare_es_on_kill = 90.0;
    p.rare_mana_on_kill = 55.0;

    p.pack_ll_overflow = 1;
    p.pack_ll_full_factor = 0.5;
    p.rare_ll_overflow = 1;
    p.rare_ll_full_factor = 0.5;

    p.conv_mana_cost = 45.0;
    p.conv_cast_rate = 2.0;
    p.conv_duration = 2.5;
    p.conv_cooldown = 16.0;
    p.has_stagger = 1;
    p.stagger_is_dot = 1;
    p.prevented_ratio = 0.2;
    p.stagger_seconds = 2.0;
    p.has_ghost_dance = 1;
    p.has_time_of_need = 1;
    p.rare_sacrifice = 120.0;
    p.rare_es_sac_thresh = 120.0;
    p.rare_es_sac_div = 1.30;
    p.conv_early_end_resumes_cd = 0;
    p.flask_carry_fractions = 0;

    let plan: Vec<MapPlanPackC> = (0..6)
        .map(|i| MapPlanPackC {
            count: 7 + (i % 3),
            magic: i % 2,
            gap: 5.0 + (i as f64) * 0.7,
            has_next: if i < 5 { 1 } else { 0 },
            next_magic: (i + 1) % 2,
            next_count: 8,
            _pad: 0,
            next_gap: 4.5,
            next_contact: if i % 2 == 0 { 0.3 } else { 0.0 },
        })
        .collect();
    (p, plan)
}

#[test]
fn suite_helpers_smoke_and_determinism() {
    let mut bp = sample_boss_params();
    bp.has_uses = 0;
    let mut b1 = BossTrialResult::default();
    let mut b2 = BossTrialResult::default();
    assert_eq!(sim_boss_suite_item(&bp, 12345, &mut b1), 0);
    assert_eq!(sim_boss_suite_item(&bp, 12345, &mut b2), 0);
    assert_eq!(b1.kills, b2.kills);
    assert_eq!(b1.total_realized_dps.to_bits(), b2.total_realized_dps.to_bits());
    let bagg = aggregate_boss_results(&[b1, b2]);
    assert_eq!(bagg.completed_runs, b1.completed_runs * 2);

    let (mp, packs) = sample_map_params();
    let plan = MapPlanC::new(&packs);
    let m1 = sim_map_suite_item(&mp, &plan, Some(&bp), 777);
    let m2 = sim_map_suite_item(&mp, &plan, Some(&bp), 777);
    assert_eq!(m1.status, 0);
    assert_eq!(m1.map.travel_t.to_bits(), m2.map.travel_t.to_bits());
    assert_eq!(m1.map.pack_t.to_bits(), m2.map.pack_t.to_bits());
    let magg = aggregate_map_results(&[m1, m2]);
    assert_eq!(magg.completed_maps, 2);
}

#[cfg(windows)]
mod win_dll_parity {
    use super::*;
    use std::ffi::{c_char, c_void, CString};
    use std::path::Path;

    extern "system" {
        fn LoadLibraryA(lp_lib_file_name: *const c_char) -> *mut c_void;
        fn GetProcAddress(h_module: *mut c_void, lp_proc_name: *const c_char) -> *mut c_void;
    }

    type FnAbi = extern "C" fn() -> i32;
    type FnSizes = extern "C" fn(*mut i32);
    type FnUtk = extern "C" fn(f64, f64, f64, i32) -> f64;
    type FnHab = extern "C" fn(
        f64,
        f64,
        f64,
        f64,
        *const f64,
        i32,
        f64,
        f64,
        f64,
        f64,
        f64,
        i32,
        *mut f64,
        *mut f64,
    ) -> i32;
    type FnBoss = extern "C" fn(
        *const BossTrialParams,
        *const BossScriptC,
        *mut MTState,
        *mut MTState,
        *mut BossTrialResult,
    ) -> i32;
    type FnMap = extern "C" fn(
        *const MapRunParams,
        *const MapPlanPackC,
        i32,
        *mut MTState,
        *mut MapRunResult,
    ) -> i32;

    fn load_proc<T>(lib: *mut c_void, name: &str) -> T {
        let cname = CString::new(name).unwrap();
        let ptr = unsafe { GetProcAddress(lib, cname.as_ptr()) };
        assert!(!ptr.is_null(), "missing symbol {name}");
        unsafe { core::mem::transmute_copy(&ptr) }
    }

    #[test]
    fn differential_parity_against_live_sim_kernel_dll() {
        let dll_path = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("..")
            .join("..")
            .join("..")
            .join("..")
            .join("src")
            .join("poe2_engine")
            .join("_sim_kernel.dll");
        if !dll_path.is_file() {
            println!("Skipping live DLL parity check: {:?} not found", dll_path);
            return;
        }
        let cpath = CString::new(dll_path.to_str().unwrap()).unwrap();
        let lib = unsafe { LoadLibraryA(cpath.as_ptr()) };
        assert!(!lib.is_null(), "failed to load {:?}", dll_path);

        let abi: FnAbi = load_proc(lib, "sim_kernel_abi_version");
        let abi_ver = abi();
        assert!(
            (1..=6).contains(&abi_ver),
            "unexpected _sim_kernel.dll ABI version: {abi_ver}"
        );
        let sizes_fn: FnSizes = load_proc(lib, "sim_kernel_struct_sizes");
        let map_res_sz: FnAbi = load_proc(lib, "sim_kernel_map_result_size");
        let mut sizes = [0i32; 7];
        sizes_fn(sizes.as_mut_ptr());
        assert_eq!(
            sizes,
            [
                size_of::<MTState>() as i32,
                size_of::<MitigationCurve>() as i32,
                size_of::<BossScriptC>() as i32,
                size_of::<BossTrialParams>() as i32,
                size_of::<BossTrialResult>() as i32,
                size_of::<MapPlanPackC>() as i32,
                size_of::<MapRunParams>() as i32,
            ]
        );
        assert_eq!(map_res_sz(), size_of::<MapRunResult>() as i32);

        // 1. Kernel A differential sweep
        let utk_c: FnUtk = load_proc(lib, "uses_to_kill_c");
        for life in [1.5, 5.0, 12.5, 19.3, 24.9, 25.0] {
            for crit in [0.07, 0.13, 0.25, 0.35, 0.55] {
                for bonus in [0.8, 1.2, 2.0, 3.3] {
                    for rolls in [1, 2, 4, 8] {
                        let c_v = utk_c(life, crit, bonus, rolls);
                        let r_v = uses_to_kill(life, crit, bonus, rolls);
                        assert_eq!(
                            c_v.to_bits(),
                            r_v.to_bits(),
                            "UTK drift ({life},{crit},{bonus},{rolls}): c={c_v:.17} r={r_v:.17}"
                        );
                    }
                }
            }
        }
        let hab_c: FnHab = load_proc(lib, "hit_and_burn_c");
        let burns: Vec<f64> = (0..24).map(|i| 50.0 + (i as f64) * 17.3).collect();
        let mut c_best = 0.0;
        let mut c_atk = 0.0;
        assert_eq!(
            hab_c(
                0.25,
                0.42,
                1450.0,
                95.0,
                burns.as_ptr(),
                burns.len() as i32,
                4.2,
                1.7,
                0.3,
                0.37,
                1.65,
                4,
                &mut c_best,
                &mut c_atk
            ),
            0
        );
        let (r_best, r_atk) =
            hit_and_burn(0.25, 0.42, 1450.0, 95.0, &burns, 4.2, 1.7, 0.3, 0.37, 1.65, 4).unwrap();
        assert_eq!(c_best.to_bits(), r_best.to_bits(), "HAB best drift");
        assert_eq!(c_atk.to_bits(), r_atk.to_bits(), "HAB atk drift");

        // 2. Kernel B differential check (generic + scripted Pinnacle + UseClock + ClipClock)
        let boss_c: FnBoss = load_proc(lib, "boss_trial_loop_c");
        let bp = sample_boss_params();
        let sc = sample_boss_script();
        for (label, sc_ptr, sc_opt) in [
            ("generic", core::ptr::null(), None),
            ("scripted", &sc as *const BossScriptC, Some(&sc)),
        ] {
            let mut rng_c = MTState::from_seed_i64(2026);
            let mut urng_c = MTState::from_seed_i64(9001);
            let mut out_c = BossTrialResult::default();
            assert_eq!(boss_c(&bp, sc_ptr, &mut rng_c, &mut urng_c, &mut out_c), 0);

            let mut rng_r = MTState::from_seed_i64(2026);
            let mut urng_r = MTState::from_seed_i64(9001);
            let mut out_r = BossTrialResult::default();
            assert_eq!(
                boss_trial_loop(&bp, sc_opt, &mut rng_r, Some(&mut urng_r), &mut out_r),
                0
            );

            assert_eq!(out_c.kills, out_r.kills, "{label} kills");
            assert_eq!(out_c.first_attempt_kills, out_r.first_attempt_kills, "{label} first_attempt_kills");
            assert_eq!(out_c.survivals, out_r.survivals, "{label} survivals");
            assert_eq!(out_c.one_shot_deaths, out_r.one_shot_deaths, "{label} one_shot_deaths");
            assert_eq!(out_c.attrition_deaths, out_r.attrition_deaths, "{label} attrition_deaths");
            assert_eq!(out_c.completed_runs, out_r.completed_runs, "{label} completed_runs");
            assert_eq!(out_c.total_kill_ttk.to_bits(), out_r.total_kill_ttk.to_bits(), "{label} total_kill_ttk");
            assert_eq!(out_c.total_elapsed_all.to_bits(), out_r.total_elapsed_all.to_bits(), "{label} total_elapsed_all");
            assert_eq!(out_c.elapsed_combat.to_bits(), out_r.elapsed_combat.to_bits(), "{label} elapsed_combat");
            assert_eq!(out_c.total_realized_dps.to_bits(), out_r.total_realized_dps.to_bits(), "{label} total_realized_dps");
            assert_eq!(out_c.total_mana_uptime.to_bits(), out_r.total_mana_uptime.to_bits(), "{label} total_mana_uptime");
            assert_eq!(out_c.total_dmg_progress.to_bits(), out_r.total_dmg_progress.to_bits(), "{label} total_dmg_progress");
            assert_eq!(rng_c.mt, rng_r.mt, "{label} rng state mt");
            assert_eq!(rng_c.index, rng_r.index, "{label} rng state index");
            assert_eq!(urng_c.mt, urng_r.mt, "{label} use_rng state mt");
            assert_eq!(urng_c.index, urng_r.index, "{label} use_rng state index");
        }

        // 3. Kernel C differential check (packs + rares + map_plan + device + stagger + conv + leech)
        let map_c: FnMap = load_proc(lib, "map_run_packs_and_rares_c");
        let (mp, packs) = sample_map_params();
        let mut rng_c = MTState::from_seed_i64(4242);
        let mut mout_c = MapRunResult::default();
        assert_eq!(
            map_c(&mp, packs.as_ptr(), packs.len() as i32, &mut rng_c, &mut mout_c),
            0
        );
        let mut rng_r = MTState::from_seed_i64(4242);
        let mut mout_r = MapRunResult::default();
        assert_eq!(map_run_packs_and_rares(&mp, &packs, &mut rng_r, &mut mout_r), 0);

        assert_eq!(mout_c.life.to_bits(), mout_r.life.to_bits(), "map life");
        assert_eq!(mout_c.es.to_bits(), mout_r.es.to_bits(), "map es");
        assert_eq!(mout_c.mana.to_bits(), mout_r.mana.to_bits(), "map mana");
        assert_eq!(mout_c.life_flask_charges.to_bits(), mout_r.life_flask_charges.to_bits(), "map lf");
        assert_eq!(mout_c.mana_flask_charges.to_bits(), mout_r.mana_flask_charges.to_bits(), "map mf");
        assert_eq!(mout_c.es_recharge_delay.to_bits(), mout_r.es_recharge_delay.to_bits(), "map es_delay");
        assert_eq!(mout_c.ghost_shrouds, mout_r.ghost_shrouds, "map ghost_shrouds");
        assert_eq!(mout_c.map_portals_left, mout_r.map_portals_left, "map portals");
        assert_eq!(mout_c.ghost_shroud_timer.to_bits(), mout_r.ghost_shroud_timer.to_bits(), "map ghost_shroud_timer");
        assert_eq!(mout_c.ghost_regen_timer.to_bits(), mout_r.ghost_regen_timer.to_bits(), "map ghost_regen_timer");
        assert_eq!(mout_c.conv_cd_map.to_bits(), mout_r.conv_cd_map.to_bits(), "map conv_cd");
        assert_eq!(mout_c.conv_active.to_bits(), mout_r.conv_active.to_bits(), "map conv_active");
        assert_eq!(mout_c.ton_timer_map.to_bits(), mout_r.ton_timer_map.to_bits(), "map ton_timer");
        assert_eq!(mout_c.travel_t.to_bits(), mout_r.travel_t.to_bits(), "map travel_t");
        assert_eq!(mout_c.pack_t.to_bits(), mout_r.pack_t.to_bits(), "map pack_t");
        assert_eq!(mout_c.portal_penalty_t.to_bits(), mout_r.portal_penalty_t.to_bits(), "map portal_penalty_t");
        assert_eq!(mout_c.dead, mout_r.dead, "map dead");
        assert_eq!(mout_c.had_death, mout_r.had_death, "map had_death");
        assert_eq!(mout_c.mana_starved_contacts, mout_r.mana_starved_contacts, "map mana_starved");
        assert_eq!(mout_c.first_failure_code, mout_r.first_failure_code, "map first_failure_code");
        assert_eq!(rng_c.mt, rng_r.mt, "map rng state mt");
        assert_eq!(rng_c.index, rng_r.index, "map rng state index");

        // 4. Multi-variant Kernel B stress sweep covering every branch in boss.rs
        let mut variants: Vec<(&str, BossTrialParams, Option<BossScriptC>)> = Vec::new();
        {
            let mut v = sample_boss_params();
            v.has_infernal_flame = 1;
            v.blood_magic = 0;
            v.max_infernal_flame = 200.0;
            v.infernal_nuke = 850.0;
            v.raw_skill_cost = 65.0;
            v.self_ignite_dps = 40.0;
            v.life_spend_ps = 110.0;
            v.eternal_life = 1;
            v.es_cost_drain_ps = 150.0;
            v.pays_es = 1;
            v.es_pause = 0.6;
            v.es_sacrifice_ps = 100.0;
            v.es_sacrifice_pct_on_cast = 35.0;
            v.es_sacrifice_more = 30.0;
            v.life_remnant_gain = 18.0;
            v.life_recharge_ps = 220.0;
            v.is_passive_dmg = 1;
            v.stagger_is_dot = 0;
            v.has_paid_overflow_fraction = 1;
            v.paid_overflow_fraction = 0.35;
            v.lf_lasts = 1;
            v.mf_lasts = 1;
            v.use_steps = 300; // forces heap buffer > 256
            v.stop_on_death = 1;
            variants.push(("infernal_eternal_pays_es_heap_use", v, None));
        }
        {
            let mut v = sample_boss_params();
            v.blood_magic = 1;
            v.chaos_immune = 1;
            v.normal_chaos_es = 1;
            v.no_life_flask_recovery = 1;
            v.mana_needed = 900.0; // triggers mana starvation throttle
            v.mana_gain = -5.0;
            v.max_life = 1.0;
            v.init_life = 1.0;
            v.extra_portals = 0;
            v.has_uses = 0;
            v.has_clips = 0;
            v.lf_regen = 0.5;
            v.mf_regen = 0.4;
            v.has_alchemist_boon = 0;
            v.base_phys_hit = 9500.0;
            v.slam_ele = 25000.0;
            variants.push(("ci_bm_starved_oneshot", v, None));
        }
        for (label, params, sc_opt) in &variants {
            let sc_ptr = match sc_opt {
                Some(s) => s as *const BossScriptC,
                None => core::ptr::null(),
            };
            let mut rng_c = MTState::from_seed_i64(7777);
            let mut urng_c = MTState::from_seed_i64(31415);
            let mut out_c = BossTrialResult::default();
            assert_eq!(boss_c(params, sc_ptr, &mut rng_c, &mut urng_c, &mut out_c), 0);

            let mut rng_r = MTState::from_seed_i64(7777);
            let mut urng_r = MTState::from_seed_i64(31415);
            let mut out_r = BossTrialResult::default();
            assert_eq!(
                boss_trial_loop(params, sc_opt.as_ref(), &mut rng_r, Some(&mut urng_r), &mut out_r),
                0
            );
            assert_eq!(out_c.kills, out_r.kills, "{label} kills");
            assert_eq!(out_c.one_shot_deaths, out_r.one_shot_deaths, "{label} one_shot_deaths");
            assert_eq!(out_c.attrition_deaths, out_r.attrition_deaths, "{label} attrition_deaths");
            assert_eq!(out_c.completed_runs, out_r.completed_runs, "{label} completed_runs");
            assert_eq!(out_c.total_kill_ttk.to_bits(), out_r.total_kill_ttk.to_bits(), "{label} ttk");
            assert_eq!(out_c.total_elapsed_all.to_bits(), out_r.total_elapsed_all.to_bits(), "{label} elapsed_all");
            assert_eq!(out_c.elapsed_combat.to_bits(), out_r.elapsed_combat.to_bits(), "{label} elapsed_combat");
            assert_eq!(out_c.total_realized_dps.to_bits(), out_r.total_realized_dps.to_bits(), "{label} dps");
            assert_eq!(out_c.total_mana_uptime.to_bits(), out_r.total_mana_uptime.to_bits(), "{label} mana_uptime");
            assert_eq!(out_c.total_dmg_progress.to_bits(), out_r.total_dmg_progress.to_bits(), "{label} prog");
            assert_eq!(rng_c.mt, rng_r.mt, "{label} rng mt");
            assert_eq!(urng_c.mt, urng_r.mt, "{label} urng mt");
        }

        // 5. Multi-variant Kernel C stress sweep (no plan/device, life_only, hit stagger, whole_uses, deaths)
        let map_variants: Vec<(&str, MapRunParams, Vec<MapPlanPackC>)> = vec![
            {
                let (mut v, _) = sample_map_params();
                v.has_map_plan = 0;
                v.has_device = 0;
                v.has_pack_fresh = 0;
                v.has_rare_fresh = 0;
                v.pack_runs = 1;
                v.use_setup_s = 0.0;
                v.life_only = 1;
                v.stagger_is_dot = 0;
                v.mana_charge_loss = 1;
                v.life_charge_loss = 1;
                v.life_recharge_map_ps = 180.0;
                v.pack_sacrifice = 50.0;
                v.stats_es_sacrifice_pct_on_cast = 30.0;
                v.stats_es_sacrifice_more = 25.0;
                v.pack_has_paid_ov = 1;
                v.pack_paid_ov = 0.4;
                v.rare_has_paid_ov = 1;
                v.rare_paid_ov = 0.3;
                v.sc_ground_p = 1.0;
                v.pack_hit = 4200.0;
                v.init_portals_left = 1;
                ("no_plan_device_life_only_ground", v, Vec::new())
            },
            {
                let (mut v, pk) = sample_map_params();
                v.has_pack_fresh = 0;
                v.pack_runs = 0;
                v.mana_drain_ps_map = 900.0;
                v.rare_drain = 900.0;
                v.mf_cost = 999.0; // force mana starvation throttle
                v.chaos_immune = 1;
                v.eternal_life = 1;
                v.no_life_flask_recovery = 1;
                v.normal_chaos_es = 1;
                v.boss_timeout_seconds = 120.0;
                v.single_mob_raw = 3500.0;
                v.rare_burst_hit = 7500.0;
                ("ci_eternal_mana_starved_whole_uses", v, pk)
            },
        ];
        for (label, params, pk) in &map_variants {
            let mut rng_c = MTState::from_seed_i64(5150);
            let mut mc = MapRunResult::default();
            let ptr = if pk.is_empty() {
                core::ptr::null()
            } else {
                pk.as_ptr()
            };
            assert_eq!(map_c(params, ptr, pk.len() as i32, &mut rng_c, &mut mc), 0);

            let mut rng_r = MTState::from_seed_i64(5150);
            let mut mr = MapRunResult::default();
            assert_eq!(map_run_packs_and_rares(params, pk, &mut rng_r, &mut mr), 0);

            assert_eq!(mc.life.to_bits(), mr.life.to_bits(), "{label} life");
            assert_eq!(mc.es.to_bits(), mr.es.to_bits(), "{label} es");
            assert_eq!(mc.mana.to_bits(), mr.mana.to_bits(), "{label} mana");
            assert_eq!(mc.travel_t.to_bits(), mr.travel_t.to_bits(), "{label} travel_t");
            assert_eq!(mc.pack_t.to_bits(), mr.pack_t.to_bits(), "{label} pack_t");
            assert_eq!(mc.portal_penalty_t.to_bits(), mr.portal_penalty_t.to_bits(), "{label} penalty");
            assert_eq!(mc.dead, mr.dead, "{label} dead");
            assert_eq!(mc.had_death, mr.had_death, "{label} had_death");
            assert_eq!(mc.mana_starved_contacts, mr.mana_starved_contacts, "{label} starved");
            assert_eq!(mc.first_failure_code, mr.first_failure_code, "{label} failure_code");
            assert_eq!(rng_c.mt, rng_r.mt, "{label} rng mt");
        }
        // Check large Kernel A hit_and_burn (hits > 67 -> UBig Pascal path!)
        let big_burns: Vec<f64> = (0..18).map(|i| 10.0 + (i as f64) * 4.1).collect();
        let mut cb = 0.0;
        let mut ca = 0.0;
        assert_eq!(
            hab_c(
                0.2,
                0.35,
                2800.0,
                140.0,
                big_burns.as_ptr(),
                big_burns.len() as i32,
                6.0,
                1.0,
                0.2,
                0.21,
                1.75,
                8,
                &mut cb,
                &mut ca
            ),
            0
        );
        let (rb, ra) =
            hit_and_burn(0.2, 0.35, 2800.0, 140.0, &big_burns, 6.0, 1.0, 0.2, 0.21, 1.75, 8)
                .unwrap();
        assert_eq!(cb.to_bits(), rb.to_bits(), "HAB big best drift");
        assert_eq!(ca.to_bits(), ra.to_bits(), "HAB big atk drift");
    }
}
