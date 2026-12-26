//! Live RTX 5070 Ti (`sm_120`) benchmark & verification suite for `poe2_gpu`.

use std::time::Instant;

use poe2_gpu::{
    dag_eval_cpu_f64, mc_combat_cpu_f64, philox4x32_10, DagSnapshotParams, GpuCombatBuildParams,
    GpuCombatBuildSummary, GpuSession, PhiloxStream, DAG_OUT_COUNT, DAG_PARAM_COUNT,
    PHILOX_GOLDEN_MAX, PHILOX_GOLDEN_ZERO,
};

fn sample_snapshot() -> DagSnapshotParams {
    DagSnapshotParams::from_raw(
        42.0,
        3.2,
        10.0,
        96.0,
        3800.0,
        1600.0,
        0.0,
        false,
        false,
        9500.0,
        1800.0,
        4.0,
        [75.0, 75.0, 75.0],
        [75.0, 75.0, 75.0],
        7200.0,
        950.0,
        140.0,
    )
}

fn fill_dag_soa(in_soa: &mut [f32], n: usize) {
    let mut rng = PhiloxStream::new(0x1234, 0x5678, 0xCAFE_BABE, 0xDEAD_BEEF);
    let mut u = || rng.next_unit_f64() as f32;
    for i in 0..n {
        in_soa[0 * n + i] = (u() - 0.2) * 1200.0;        // D_LIFE_FLAT
        in_soa[1 * n + i] = (u() - 0.2) * 80.0;          // D_LIFE_INC_PCT
        in_soa[2 * n + i] = (u() - 0.2) * 1500.0;        // D_ES_FLAT
        in_soa[3 * n + i] = (u() - 0.2) * 120.0;         // D_ES_INC_PCT
        in_soa[4 * n + i] = (u() - 0.2) * 8000.0;        // D_ARMOUR_FLAT
        in_soa[5 * n + i] = (u() - 0.2) * 100.0;         // D_ARMOUR_INC_PCT
        in_soa[6 * n + i] = (u() - 0.2) * 8000.0;        // D_EVASION_FLAT
        in_soa[7 * n + i] = (u() - 0.2) * 100.0;         // D_EVASION_INC_PCT
        in_soa[8 * n + i] = (u() - 0.3) * 180.0;         // D_DMG_INC_PCT
        in_soa[9 * n + i] = 0.70 + u() * 1.10;           // D_DMG_MORE_FACTOR
        in_soa[10 * n + i] = (u() - 0.2) * 200.0;        // D_CRIT_INC_PCT
        in_soa[11 * n + i] = (u() - 0.2) * 1.5;          // D_CRIT_MULT_ADD
        in_soa[12 * n + i] = (u() - 0.3) * 80.0;         // D_SPEED_INC_PCT
        in_soa[13 * n + i] = (u() - 0.5) * 40.0;         // D_ALL_RES
        in_soa[14 * n + i] = (u() - 0.2) * 100.0;        // D_SPIRIT_FLAT
        in_soa[15 * n + i] = (u() - 0.2) * 120.0;        // D_MANA_REGEN_INC_PCT
    }
}

fn make_builds(count: usize) -> Vec<GpuCombatBuildParams> {
    let mut rng = PhiloxStream::new(0x9999, 0x1111, 0xBEEF_0001, 0xCAFE_0002);
    let mut u = || rng.next_unit_f64() as f32;
    (0..count)
        .map(|i| {
            let archetype = i % 4;
            let (max_life, max_es, max_mana, mom_frac, armour, evade_p, block_p, chaos_taken) =
                match archetype {
                    0 => (4200.0, 400.0, 900.0, 0.0, 14000.0, 0.15, 0.45, 0.35), // Armour/Block bruiser
                    1 => (1800.0, 5200.0, 1200.0, 0.0, 1000.0, 0.25, 0.20, 0.50), // ES caster
                    2 => (2400.0, 800.0, 2600.0, 0.40, 2500.0, 0.45, 0.10, 0.40), // MoM evasion
                    _ => (1.0, 6200.0, 1100.0, 0.0, 1800.0, 0.35, 0.25, 0.0),     // CI ES
                };
            GpuCombatBuildParams {
                boss_hp: 900_000.0,
                timeout_s: 35.0,
                dt: 0.05,
                boss_hit_interval: 1.15,
                boss_slam_interval: 4.5,
                hit_phys: 1150.0,
                hit_ele: 950.0,
                hit_chaos: 450.0,
                slam_phys: 3200.0,
                slam_ele: 2800.0,
                slam_chaos: 900.0,
                hit_dmg_base: 14_000.0 + u() * 34_000.0,
                crit_chance: 0.15 + u() * 0.55,
                crit_mult: 2.0 + u() * 2.2,
                attack_rate: 1.4 + u() * 2.8,
                hit_chance: 0.88 + u() * 0.12,
                max_life: max_life * (0.85 + 0.30 * u()),
                max_es: max_es * (0.85 + 0.30 * u()),
                max_mana: max_mana * (0.85 + 0.30 * u()),
                mom_frac,
                armour: armour * (0.7 + 0.6 * u()),
                evade_p: (evade_p + (u() - 0.5) * 0.2).clamp(0.0, 0.80),
                block_p: (block_p + (u() - 0.5) * 0.15).clamp(0.0, 0.70),
                block_taken_mult: 0.0,
                deflect_p: 0.10 + u() * 0.25,
                deflect_mult: 0.60,
                ele_taken_mult: 0.20 + u() * 0.15, // 65..80% res
                chaos_taken_mult: chaos_taken,
                phys_pdr_flat: u() * 0.12,
                life_regen_ps: if max_life > 10.0 { 80.0 + u() * 220.0 } else { 0.0 },
                es_regen_ps: if max_es > 100.0 { 60.0 + u() * 180.0 } else { 0.0 },
                es_recharge_ps: max_es * 0.18,
                es_recharge_delay: 2.0 + u() * 1.5,
                mana_regen_ps: 90.0 + u() * 160.0,
                mana_cost_per_use: 28.0 + u() * 45.0,
                life_flask_heal: if max_life > 10.0 { 1100.0 } else { 0.0 },
                life_flask_charges: 60.0,
                life_flask_cost: 20.0,
                life_flask_regen_ps: 1.0,
                slam_dodge_p: 0.45 + u() * 0.35,
            }
        })
        .collect()
}

fn main() {
    let t_open = Instant::now();
    let sess = match GpuSession::open(0) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("FATAL: failed to initialize GPU backend: {e}");
            std::process::exit(1);
        }
    };
    let jit_ms = t_open.elapsed().as_secs_f64() * 1000.0;
    let info = sess.device_info();
    let bw_gbps = 2.0
        * (info.memory_clock_khz as f64 / 1e6)
        * (info.memory_bus_width_bits as f64 / 8.0);

    println!("=== poe2_gpu live benchmark ===");
    println!("Device      : {} (ordinal {})", info.name, info.ordinal);
    println!(
        "Compute Cap : sm_{}{}  | SMs: {} | Warp: {} | MaxThreads/Block: {}",
        info.compute_major,
        info.compute_minor,
        info.multiprocessor_count,
        info.warp_size,
        info.max_threads_per_block
    );
    println!(
        "Memory      : {} MiB | L2: {:.2} MiB | Bus: {}-bit | MemClock: {} MHz (~{:.0} GB/s peak DDR)",
        info.total_mem_bytes / (1024 * 1024),
        info.l2_cache_bytes as f64 / (1024.0 * 1024.0),
        info.memory_bus_width_bits,
        info.memory_clock_khz / 1000,
        bw_gbps
    );
    println!(
        "Core Clock  : {} MHz | CUDA Driver Ver: {} | PTX JIT init: {:.2} ms",
        info.clock_khz / 1000,
        info.driver_version,
        jit_ms
    );

    // 1. Philox4x32-10 golden vector test (CPU + GPU exact u32 match)
    println!("\n--- [1] Philox4x32-10 Golden Vectors ---");
    let ctrs = [
        [0u32, 0, 0, 0],
        [u32::MAX, u32::MAX, u32::MAX, u32::MAX],
        [42, 7, 13, 99],
        [0x1234_5678, 0x9ABC_DEF0, 0x0FED_CBA9, 0x8765_4321],
    ];
    let keys = [
        [0u32, 0],
        [u32::MAX, u32::MAX],
        [0xCAFE_BABE, 0xDEAD_BEEF],
        [1, 2],
    ];
    let gpu_plx = sess.philox_selftest(&ctrs, &keys).expect("philox selftest");
    assert_eq!(gpu_plx[0], PHILOX_GOLDEN_ZERO, "GPU golden zero vector mismatch!");
    assert_eq!(gpu_plx[1], PHILOX_GOLDEN_MAX, "GPU golden max vector mismatch!");
    for i in 0..ctrs.len() {
        let cpu_plx = philox4x32_10(ctrs[i], keys[i]);
        assert_eq!(gpu_plx[i], cpu_plx, "GPU vs CPU Philox mismatch at idx {i}");
    }
    println!(
        "k=(0,0) c=(0,0,0,0)   -> {:08x} {:08x} {:08x} {:08x}  [EXACT MATCH]",
        gpu_plx[0][0], gpu_plx[0][1], gpu_plx[0][2], gpu_plx[0][3]
    );
    println!(
        "k=(max) c=(max)       -> {:08x} {:08x} {:08x} {:08x}  [EXACT MATCH]",
        gpu_plx[1][0], gpu_plx[1][1], gpu_plx[1][2], gpu_plx[1][3]
    );

    // 2. DAG megabatch FP32 benchmark & FP32-vs-FP64 parity
    println!("\n--- [2] poe2_dag_megabatch_fp32 (SoA 16 -> 6) ---");
    let snap = sample_snapshot();
    // Warmup launch
    {
        let w = 4096usize;
        let mut wi = vec![0.0f32; w * DAG_PARAM_COUNT];
        let mut wo = vec![0.0f32; w * DAG_OUT_COUNT];
        fill_dag_soa(&mut wi, w);
        let _ = sess.dag_megabatch_fp32(&snap, &wi, &mut wo, w).expect("dag warmup");
    }

    for &n in &[65_536usize, 1_000_000usize, 4_194_304usize] {
        let mut in_soa = vec![0.0f32; n * DAG_PARAM_COUNT];
        let mut out_soa = vec![0.0f32; n * DAG_OUT_COUNT];
        fill_dag_soa(&mut in_soa, n);

        // Run best of 3 after warmup
        let mut best_k = f32::INFINITY;
        let mut best_tot = f64::INFINITY;
        for _ in 0..3 {
            let tm = sess
                .dag_megabatch_fp32(&snap, &in_soa, &mut out_soa, n)
                .expect("dag run");
            best_k = best_k.min(tm.kernel_ms);
            best_tot = best_tot.min(tm.total_ms);
        }

        // Check FP32-vs-FP64 error across stride-sampled subset covering full range
        let check_n = n.min(65_536);
        let step = (n / check_n).max(1);
        let mut max_err = 0.0f64;
        let mut worst_out = 0usize;
        for k in 0..check_n {
            let idx = k * step;
            let mut p = [0.0f32; DAG_PARAM_COUNT];
            for j in 0..DAG_PARAM_COUNT {
                p[j] = in_soa[j * n + idx];
            }
            let ref64 = dag_eval_cpu_f64(&snap, p);
            for o in 0..DAG_OUT_COUNT {
                let got = out_soa[o * n + idx] as f64;
                let err = (got - ref64[o]).abs();
                if err > max_err {
                    max_err = err;
                    worst_out = o;
                }
            }
        }
        let g_evals_kern = (n as f64) / (best_k as f64 * 1e6);
        let g_evals_tot = (n as f64) / (best_tot * 1e6);
        let bytes = (n * (DAG_PARAM_COUNT + DAG_OUT_COUNT) * 4) as f64;
        let gbps_kern = bytes / (best_k as f64 * 1e6);
        println!(
            "N={:>9} | kernel={:>7.3} ms ({:>6.2} G eval/s, {:>6.1} GB/s) | total={:>7.3} ms ({:>5.2} G eval/s) | max_err={:.3e} (out[{}])",
            n, best_k, g_evals_kern, gbps_kern, best_tot, g_evals_tot, max_err, worst_out
        );
        assert!(
            max_err <= 1e-4,
            "DAG FP32 vs FP64 error exceeded 1e-4: {max_err}"
        );
    }

    // 3. MC Combat FP32 + Philox4x32-10 benchmark
    println!("\n--- [3] poe2_mc_combat_fp32_philox (N_builds x 2,040 trials) ---");
    let trials = 2_040u32;
    let seed_lo = 0x2026_1226u32;
    let seed_hi = 0x5070_7100u32;
    // Warmup
    {
        let wb = make_builds(64);
        let mut wo = vec![GpuCombatBuildSummary::default(); 64];
        let _ = sess
            .mc_combat_megabatch_fp32(&wb, &mut wo, 256, seed_lo, seed_hi)
            .expect("mc warmup");
    }

    for &n_builds in &[512usize, 2_048usize] {
        let builds = make_builds(n_builds);
        let mut out = vec![GpuCombatBuildSummary::default(); n_builds];
        let tm = sess
            .mc_combat_megabatch_fp32(&builds, &mut out, trials, seed_lo, seed_hi)
            .expect("mc run");
        let fights = (n_builds as u64) * (trials as u64);
        let tot_kills: u64 = out.iter().map(|r| r.kills as u64).sum();
        let tot_deaths: u64 = out.iter().map(|r| r.deaths as u64).sum();
        let tot_oneshots: u64 = out.iter().map(|r| r.one_shots as u64).sum();
        let tot_to: u64 = out.iter().map(|r| r.timeouts as u64).sum();
        assert_eq!(tot_kills + tot_deaths + tot_to, fights, "trial conservation violated!");

        let b_per_s_k = (n_builds as f64) / (tm.kernel_ms as f64 / 1000.0);
        let b_per_s_t = (n_builds as f64) / (tm.total_ms / 1000.0);
        let fights_per_s_k = (fights as f64) / (tm.kernel_ms as f64 / 1000.0);
        let fights_per_s_t = (fights as f64) / (tm.total_ms / 1000.0);
        println!(
            "B={:>4} x {:>4} ({:>9} fights) | kernel={:>7.3} ms ({:>8.1} b/s, {:>10.0} b/hr, {:>6.2}M fights/s) | total={:>7.3} ms ({:>8.1} b/s, {:>6.2}M fights/s)",
            n_builds,
            trials,
            fights,
            tm.kernel_ms,
            b_per_s_k,
            b_per_s_k * 3600.0,
            fights_per_s_k / 1e6,
            tm.total_ms,
            b_per_s_t,
            fights_per_s_t / 1e6,
        );
        println!(
            "   outcomes: kills={} ({:.1}%), deaths={} ({:.1}%, one_shots={}), timeouts={} ({:.1}%)",
            tot_kills,
            100.0 * tot_kills as f64 / fights as f64,
            tot_deaths,
            100.0 * tot_deaths as f64 / fights as f64,
            tot_oneshots,
            tot_to,
            100.0 * tot_to as f64 / fights as f64,
        );
    }

    // 4. Statistical parity: RTX 5070 Ti FP32+Philox vs CPU FP64+Philox across 16 builds
    println!("\n--- [4] GPU FP32+Philox vs CPU FP64+Philox Parity (16 builds x 2,040 trials, same seed) ---");
    let parity_builds = make_builds(16);
    let mut gpu_parity = vec![GpuCombatBuildSummary::default(); 16];
    sess.mc_combat_megabatch_fp32(&parity_builds, &mut gpu_parity, trials, seed_lo, seed_hi)
        .expect("mc parity");
    let mut max_kill_diff = 0.0f64;
    let mut max_death_diff = 0.0f64;
    let mut max_ttk_rel = 0.0f64;
    let mut max_rdps_rel = 0.0f64;
    let mut exact_count_matches = 0usize;
    for (i, b) in parity_builds.iter().enumerate() {
        let cpu = mc_combat_cpu_f64(b, i as u32, trials, seed_lo, seed_hi);
        let gpu = gpu_parity[i];
        let k_diff = (gpu.kills as f64 - cpu.kills as f64).abs() / trials as f64;
        let d_diff = (gpu.deaths as f64 - cpu.deaths as f64).abs() / trials as f64;
        max_kill_diff = max_kill_diff.max(k_diff);
        max_death_diff = max_death_diff.max(d_diff);
        if gpu.kills == cpu.kills && gpu.deaths == cpu.deaths && gpu.one_shots == cpu.one_shots {
            exact_count_matches += 1;
        }
        let ttk_g = if gpu.kills > 0 { gpu.sum_ttk as f64 / gpu.kills as f64 } else { 0.0 };
        let ttk_c = if cpu.kills > 0 { cpu.sum_ttk as f64 / cpu.kills as f64 } else { 0.0 };
        let ttk_rel = if ttk_c > 0.0 { (ttk_g - ttk_c).abs() / ttk_c } else { 0.0 };
        max_ttk_rel = max_ttk_rel.max(ttk_rel);
        let rdps_g = gpu.sum_realized_dps as f64 / trials as f64;
        let rdps_c = cpu.sum_realized_dps as f64 / trials as f64;
        let rdps_rel = if rdps_c > 0.0 { (rdps_g - rdps_c).abs() / rdps_c } else { 0.0 };
        max_rdps_rel = max_rdps_rel.max(rdps_rel);
        println!(
            "  b{:02}: GPU K/D/OS/TO={:>4}/{:>4}/{:>4}/{:>4} ttk={:>5.2}s | CPU K/D/OS/TO={:>4}/{:>4}/{:>4}/{:>4} ttk={:>5.2}s | d_rdps={:.4}%",
            i,
            gpu.kills, gpu.deaths, gpu.one_shots, gpu.timeouts, ttk_g,
            cpu.kills, cpu.deaths, cpu.one_shots, cpu.timeouts, ttk_c,
            rdps_rel * 100.0
        );
    }
    println!(
        "Summary: exact K/D/OS matches = {}/16 | max |d_kill_rate|={:.4}% | max |d_death_rate|={:.4}% | max |d_ttk_rel|={:.4}% | max |d_rdps_rel|={:.4}%",
        exact_count_matches,
        max_kill_diff * 100.0,
        max_death_diff * 100.0,
        max_ttk_rel * 100.0,
        max_rdps_rel * 100.0
    );

    println!("\nALL CHECKS PASSED.");
}
