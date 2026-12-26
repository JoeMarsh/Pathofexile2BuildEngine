//! Hand-written PTX 8.0 kernels (`.target sm_80`, forward-compatible and JIT-compiled
//! natively to Blackwell `sm_120` SASS by the NVIDIA CUDA Driver — zero CUDA SDK required).
//!
//! Kernels exported:
//! - `poe2_philox_selftest`: verifies Philox4x32-10 golden vectors directly on GPU silicon.
//! - `poe2_dag_megabatch_fp32`: branch-free SoA FP32 PoE2 Build DAG evaluator mirroring
//!   `poe2_moddb::arch6_dag::CompiledBuildDag`.
//! - `poe2_mc_combat_fp32_philox`: counter-based Philox4x32-10 Monte Carlo PoE2 boss combat
//!   simulator with warp-shuffle + shared-memory reduction per build.

use std::fmt::Write;
use std::sync::OnceLock;

use crate::philox::{PHILOX_M0, PHILOX_M1, PHILOX_W0, PHILOX_W1};

#[inline]
fn f32_hex(v: f32) -> String {
    format!("0f{:08X}", v.to_bits())
}

fn emit_philox10_body(out: &mut String, c0: &str, c1: &str, c2: &str, c3: &str, k0: &str, k1: &str) {
    for _round in 0..10 {
        writeln!(out, "    mul.lo.u32 %plx_lo0, {c0}, 0x{PHILOX_M0:08X};").unwrap();
        writeln!(out, "    mul.hi.u32 %plx_hi0, {c0}, 0x{PHILOX_M0:08X};").unwrap();
        writeln!(out, "    mul.lo.u32 %plx_lo1, {c2}, 0x{PHILOX_M1:08X};").unwrap();
        writeln!(out, "    mul.hi.u32 %plx_hi1, {c2}, 0x{PHILOX_M1:08X};").unwrap();
        writeln!(out, "    xor.b32 {c0}, %plx_hi1, {c1};").unwrap();
        writeln!(out, "    xor.b32 {c0}, {c0}, {k0};").unwrap();
        writeln!(out, "    mov.u32 {c1}, %plx_lo1;").unwrap();
        writeln!(out, "    xor.b32 {c2}, %plx_hi0, {c3};").unwrap();
        writeln!(out, "    xor.b32 {c2}, {c2}, {k1};").unwrap();
        writeln!(out, "    mov.u32 {c3}, %plx_lo0;").unwrap();
        writeln!(out, "    add.u32 {k0}, {k0}, 0x{PHILOX_W0:08X};").unwrap();
        writeln!(out, "    add.u32 {k1}, {k1}, 0x{PHILOX_W1:08X};").unwrap();
    }
}

fn emit_rng_unit_f32(out: &mut String, id: u32, dst_f32: &str) {
    // Pull next u32 from register shift-queue (%r0..%r3, %rng_left); refill via philox10 when empty.
    writeln!(out, "    setp.ne.u32 %p_rng, %rng_left, 0;").unwrap();
    writeln!(out, "    @%p_rng bra L_rng_ok_{id};").unwrap();
    writeln!(
        out,
        "    call (%r0, %r1, %r2, %r3), philox10_fn, (%ctr0, %ctr1, %ctr2, %ctr3, %key0, %key1);"
    )
    .unwrap();
    writeln!(out, "    add.u32 %ctr2, %ctr2, 1;").unwrap();
    writeln!(out, "    mov.u32 %rng_left, 4;").unwrap();
    writeln!(out, "L_rng_ok_{id}:").unwrap();
    writeln!(out, "    shr.u32 %rng_u, %r0, 8;").unwrap();
    writeln!(out, "    mov.u32 %r0, %r1;").unwrap();
    writeln!(out, "    mov.u32 %r1, %r2;").unwrap();
    writeln!(out, "    mov.u32 %r2, %r3;").unwrap();
    writeln!(out, "    mov.u32 %r3, 0;").unwrap();
    writeln!(out, "    sub.u32 %rng_left, %rng_left, 1;").unwrap();
    writeln!(out, "    cvt.rn.f32.u32 {dst_f32}, %rng_u;").unwrap();
    writeln!(out, "    mul.f32 {dst_f32}, {dst_f32}, {};", f32_hex(1.0 / 16_777_216.0)).unwrap();
}

fn emit_warp_reduce_u32(out: &mut String, reg: &str) {
    for off in [16u32, 8, 4, 2, 1] {
        writeln!(out, "    shfl.sync.down.b32 %shfl_b, {reg}, {off}, 31, 0xffffffff;").unwrap();
        writeln!(out, "    add.u32 {reg}, {reg}, %shfl_b;").unwrap();
    }
}

fn emit_warp_reduce_f32(out: &mut String, reg: &str) {
    for off in [16u32, 8, 4, 2, 1] {
        writeln!(out, "    mov.b32 %shfl_a, {reg};").unwrap();
        writeln!(out, "    shfl.sync.down.b32 %shfl_b, %shfl_a, {off}, 31, 0xffffffff;").unwrap();
        writeln!(out, "    mov.b32 %shfl_f, %shfl_b;").unwrap();
        writeln!(out, "    add.f32 {reg}, {reg}, %shfl_f;").unwrap();
    }
}

fn build_ptx_module() -> String {
    let mut s = String::with_capacity(32 * 1024);

    let c_zero = f32_hex(0.0);
    let c_one = f32_hex(1.0);
    let c_001 = f32_hex(0.01);
    let c_005 = f32_hex(0.05);
    let c_010 = f32_hex(0.10);
    let c_020 = f32_hex(0.20);
    let c_030 = f32_hex(0.30);
    let c_050 = f32_hex(0.50);
    let c_055 = f32_hex(0.55);
    let c_085 = f32_hex(0.85);
    let c_090 = f32_hex(0.90);
    let c_095 = f32_hex(0.95);
    let c_200 = f32_hex(2.0);
    let c_neg200 = f32_hex(-200.0);
    let c_arm_ratio = f32_hex(10.0);
    let c_eps = f32_hex(1e-9);
    let c_ln2 = f32_hex(std::f32::consts::LN_2);

    // Module header (PTX 8.0, sm_80 base — JITs natively to sm_120 Blackwell SASS)
    writeln!(
        s,
        "\
.version 8.0
.target sm_80
.address_size 64
"
    )
    .unwrap();

    // Shared device helper: Philox4x32-10
    writeln!(
        s,
        "\
.func (.reg .u32 %o0, .reg .u32 %o1, .reg .u32 %o2, .reg .u32 %o3) philox10_fn(
    .reg .u32 %i0, .reg .u32 %i1, .reg .u32 %i2, .reg .u32 %i3,
    .reg .u32 %ik0, .reg .u32 %ik1
)
{{
    .reg .u32 %c0, %c1, %c2, %c3, %k0, %k1;
    .reg .u32 %plx_lo0, %plx_hi0, %plx_lo1, %plx_hi1;
    mov.u32 %c0, %i0;
    mov.u32 %c1, %i1;
    mov.u32 %c2, %i2;
    mov.u32 %c3, %i3;
    mov.u32 %k0, %ik0;
    mov.u32 %k1, %ik1;"
    )
    .unwrap();
    emit_philox10_body(&mut s, "%c0", "%c1", "%c2", "%c3", "%k0", "%k1");
    writeln!(
        s,
        "\
    mov.u32 %o0, %c0;
    mov.u32 %o1, %c1;
    mov.u32 %o2, %c2;
    mov.u32 %o3, %c3;
    ret;
}}
"
    )
    .unwrap();

    // Kernel 0: Philox4x32-10 golden-vector self-test
    writeln!(
        s,
        "\
.visible .entry poe2_philox_selftest(
    .param .u64 p_ctr_ptr,
    .param .u64 p_key_ptr,
    .param .u64 p_out_ptr,
    .param .u32 p_count
)
{{
    .reg .pred %p;
    .reg .u32 %t_id, %bid, %bdim, %idx, %n;
    .reg .u32 %c0, %c1, %c2, %c3, %k0, %k1, %o0, %o1, %o2, %o3;
    .reg .u64 %rd_ctr, %rd_key, %rd_out, %off16, %off8;

    mov.u32 %t_id, %tid.x;
    mov.u32 %bid, %ctaid.x;
    mov.u32 %bdim, %ntid.x;
    mad.lo.u32 %idx, %bid, %bdim, %t_id;
    ld.param.u32 %n, [p_count];
    setp.ge.u32 %p, %idx, %n;
    @%p bra L_plx_done;

    ld.param.u64 %rd_ctr, [p_ctr_ptr];
    ld.param.u64 %rd_key, [p_key_ptr];
    ld.param.u64 %rd_out, [p_out_ptr];
    mul.wide.u32 %off16, %idx, 16;
    mul.wide.u32 %off8, %idx, 8;
    add.u64 %rd_ctr, %rd_ctr, %off16;
    add.u64 %rd_key, %rd_key, %off8;
    add.u64 %rd_out, %rd_out, %off16;

    ld.global.u32 %c0, [%rd_ctr+0];
    ld.global.u32 %c1, [%rd_ctr+4];
    ld.global.u32 %c2, [%rd_ctr+8];
    ld.global.u32 %c3, [%rd_ctr+12];
    ld.global.u32 %k0, [%rd_key+0];
    ld.global.u32 %k1, [%rd_key+4];

    call (%o0, %o1, %o2, %o3), philox10_fn, (%c0, %c1, %c2, %c3, %k0, %k1);

    st.global.u32 [%rd_out+0], %o0;
    st.global.u32 [%rd_out+4], %o1;
    st.global.u32 [%rd_out+8], %o2;
    st.global.u32 [%rd_out+12], %o3;
L_plx_done:
    ret;
}}
"
    )
    .unwrap();

    // Kernel 1: Branch-free SoA FP32 DAG megabatch evaluator (mirrors CompiledBuildDag)
    // Params layout: `in_soa` is [16][stride] f32, `out_soa` is [6][stride] f32.
    writeln!(
        s,
        "\
.visible .entry poe2_dag_megabatch_fp32(
    .param .u64 p_snap,
    .param .u64 p_in_soa,
    .param .u64 p_out_soa,
    .param .u32 p_count,
    .param .u32 p_stride
)
{{
    .reg .pred %p_oob, %p_ci, %p_noes;
    .reg .u32 %t_id, %bid, %bdim, %idx, %n, %stride, %flags, %tmp_u;
    .reg .u64 %rd_snap, %rd_in, %rd_out, %stride_b, %elem_b, %base_in, %base_out;
    .reg .f32 %s_bcf, %s_bcme, %s_bce, %s_bcc;
    .reg .f32 %s_bl, %s_bes, %s_ward, %s_bpool;
    .reg .f32 %s_barm, %s_pden, %s_bpk, %s_ber, %s_becap, %s_bek;
    .reg .f32 %s_beva, %s_facc, %s_bhm, %s_bmr;
    .reg .f32 %v0, %v1, %v2, %v3, %v4, %v5, %v6, %v7;
    .reg .f32 %v8, %v9, %v10, %v11, %v12, %v13, %v14, %v15;
    .reg .f32 %t0, %t1, %t2, %t3;
    .reg .f32 %dmg_r, %cc_new, %cm_new, %crit_r, %sp_r, %dps_r;
    .reg .f32 %life_new, %es_new, %pool_r;
    .reg .f32 %arm_new, %phys_keep, %phys_mit;
    .reg .f32 %ele_r, %ele_keep, %ele_mit;
    .reg .f32 %eva_new, %eva_hit, %eva_r;
    .reg .f32 %phys_max, %ele_max, %ehp_r;
    .reg .f32 %out_dps, %out_ehp, %out_phys, %out_ele, %out_mr;

    mov.u32 %t_id, %tid.x;
    mov.u32 %bid, %ctaid.x;
    mov.u32 %bdim, %ntid.x;
    mad.lo.u32 %idx, %bid, %bdim, %t_id;
    ld.param.u32 %n, [p_count];
    setp.ge.u32 %p_oob, %idx, %n;
    @%p_oob bra L_dag_done;

    ld.param.u64 %rd_snap, [p_snap];
    ld.param.u64 %rd_in, [p_in_soa];
    ld.param.u64 %rd_out, [p_out_soa];
    ld.param.u32 %stride, [p_stride];
    mul.wide.u32 %stride_b, %stride, 4;
    mul.wide.u32 %elem_b, %idx, 4;

    // Load baseline snapshot scalars (uniform across entire grid -> broadcast L1 cache hit)
    ld.global.nc.f32 %s_bcf,   [%rd_snap+0];
    ld.global.nc.f32 %s_bcme,  [%rd_snap+4];
    ld.global.nc.f32 %s_bce,   [%rd_snap+8];
    ld.global.nc.f32 %s_bcc,   [%rd_snap+12];
    ld.global.nc.f32 %s_bl,    [%rd_snap+16];
    ld.global.nc.f32 %s_bes,   [%rd_snap+20];
    ld.global.nc.f32 %s_ward,  [%rd_snap+24];
    ld.global.nc.f32 %s_bpool, [%rd_snap+28];
    ld.global.nc.f32 %s_barm,  [%rd_snap+32];
    ld.global.nc.f32 %s_pden,  [%rd_snap+36];
    ld.global.nc.f32 %s_bpk,   [%rd_snap+40];
    ld.global.nc.f32 %s_ber,   [%rd_snap+44];
    ld.global.nc.f32 %s_becap, [%rd_snap+48];
    ld.global.nc.f32 %s_bek,   [%rd_snap+52];
    ld.global.nc.f32 %s_beva,  [%rd_snap+56];
    ld.global.nc.f32 %s_facc,  [%rd_snap+60];
    ld.global.nc.f32 %s_bhm,   [%rd_snap+64];
    ld.global.nc.f32 %s_bmr,   [%rd_snap+68];
    ld.global.nc.u32 %flags,   [%rd_snap+72];

    // Perfectly coalesced SoA parameter loads (16 * 128B per warp)
    add.u64 %base_in, %rd_in, %elem_b;
    ld.global.f32 %v0, [%base_in];
    add.u64 %base_in, %base_in, %stride_b;
    ld.global.f32 %v1, [%base_in];
    add.u64 %base_in, %base_in, %stride_b;
    ld.global.f32 %v2, [%base_in];
    add.u64 %base_in, %base_in, %stride_b;
    ld.global.f32 %v3, [%base_in];
    add.u64 %base_in, %base_in, %stride_b;
    ld.global.f32 %v4, [%base_in];
    add.u64 %base_in, %base_in, %stride_b;
    ld.global.f32 %v5, [%base_in];
    add.u64 %base_in, %base_in, %stride_b;
    ld.global.f32 %v6, [%base_in];
    add.u64 %base_in, %base_in, %stride_b;
    ld.global.f32 %v7, [%base_in];
    add.u64 %base_in, %base_in, %stride_b;
    ld.global.f32 %v8, [%base_in];
    add.u64 %base_in, %base_in, %stride_b;
    ld.global.f32 %v9, [%base_in];
    add.u64 %base_in, %base_in, %stride_b;
    ld.global.f32 %v10, [%base_in];
    add.u64 %base_in, %base_in, %stride_b;
    ld.global.f32 %v11, [%base_in];
    add.u64 %base_in, %base_in, %stride_b;
    ld.global.f32 %v12, [%base_in];
    add.u64 %base_in, %base_in, %stride_b;
    ld.global.f32 %v13, [%base_in];
    add.u64 %base_in, %base_in, %stride_b;
    ld.global.f32 %v14, [%base_in];
    add.u64 %base_in, %base_in, %stride_b;
    ld.global.f32 %v15, [%base_in];

    // Offence: dmg_ratio * crit_ratio * speed_ratio
    fma.rn.f32 %t0, %v8, {c_001}, {c_one};
    max.f32 %t0, %t0, {c_zero};
    mul.f32 %dmg_r, %t0, %v9;

    mul.f32 %t0, %v10, {c_001};
    fma.rn.f32 %t1, %s_bcc, %t0, %s_bcf;
    max.f32 %t1, %t1, {c_zero};
    min.f32 %cc_new, %t1, {c_one};

    add.f32 %t0, %s_bcme, %v11;
    max.f32 %cm_new, %t0, {c_zero};
    fma.rn.f32 %t1, %cc_new, %cm_new, {c_one};
    div.rn.f32 %crit_r, %t1, %s_bce;

    fma.rn.f32 %t0, %v12, {c_001}, {c_one};
    max.f32 %sp_r, %t0, {c_001};

    mul.f32 %t0, %dmg_r, %crit_r;
    mul.f32 %t1, %t0, %sp_r;
    max.f32 %dps_r, %t1, {c_eps};
    lg2.approx.f32 %t0, %dps_r;
    mul.f32 %out_dps, %t0, {c_ln2};

    // Pools: Life + ES + Ward (branch-free predication via selp)
    fma.rn.f32 %t0, %v1, {c_001}, {c_one};
    max.f32 %t0, %t0, {c_001};
    add.f32 %t1, %s_bl, %v0;
    mul.f32 %t2, %t1, %t0;
    max.f32 %t2, %t2, {c_one};
    and.b32 %tmp_u, %flags, 1;
    setp.ne.u32 %p_ci, %tmp_u, 0;
    selp.f32 %life_new, {c_one}, %t2, %p_ci;

    fma.rn.f32 %t0, %v3, {c_001}, {c_one};
    max.f32 %t0, %t0, {c_zero};
    add.f32 %t1, %s_bes, %v2;
    mul.f32 %t2, %t1, %t0;
    max.f32 %t2, %t2, {c_zero};
    and.b32 %tmp_u, %flags, 2;
    setp.ne.u32 %p_noes, %tmp_u, 0;
    selp.f32 %es_new, {c_zero}, %t2, %p_noes;

    add.f32 %t0, %life_new, %es_new;
    add.f32 %t1, %t0, %s_ward;
    div.rn.f32 %pool_r, %t1, %s_bpool;

    // Armour & physical mitigation ratio
    fma.rn.f32 %t0, %v5, {c_001}, {c_one};
    max.f32 %t0, %t0, {c_zero};
    add.f32 %t1, %s_barm, %v4;
    mul.f32 %t2, %t1, %t0;
    max.f32 %arm_new, %t2, {c_zero};
    add.f32 %t0, %arm_new, %s_pden;
    div.rn.f32 %t1, %arm_new, %t0;
    min.f32 %t1, %t1, {c_090};
    sub.f32 %t2, {c_one}, %t1;
    max.f32 %phys_keep, %t2, {c_010};
    div.rn.f32 %phys_mit, %s_bpk, %phys_keep;

    // Elemental resist ratio
    add.f32 %t0, %s_ber, %v13;
    min.f32 %t0, %t0, %s_becap;
    max.f32 %ele_r, %t0, {c_neg200};
    mul.f32 %t0, %ele_r, {c_001};
    sub.f32 %t1, {c_one}, %t0;
    max.f32 %ele_keep, %t1, {c_005};
    div.rn.f32 %ele_mit, %s_bek, %ele_keep;

    // Evasion avoidance ratio
    fma.rn.f32 %t0, %v7, {c_001}, {c_one};
    max.f32 %t0, %t0, {c_zero};
    add.f32 %t1, %s_beva, %v6;
    mul.f32 %t2, %t1, %t0;
    max.f32 %eva_new, %t2, {c_zero};
    add.f32 %t0, %eva_new, %s_facc;
    mul.f32 %t1, %eva_new, {c_095};
    div.rn.f32 %t2, %t1, %t0;
    sub.f32 %t3, {c_one}, %t2;
    max.f32 %eva_hit, %t3, {c_005};
    div.rn.f32 %eva_r, %s_bhm, %eva_hit;

    // Combine EHP / PhysMaxHit / EleMaxHit
    mul.f32 %phys_max, %pool_r, %phys_mit;
    mul.f32 %ele_max, %pool_r, %ele_mit;
    mul.f32 %t0, %phys_mit, %ele_mit;
    sqrt.rn.f32 %t1, %t0;
    mul.f32 %t2, %t1, %eva_r;
    mul.f32 %ehp_r, %pool_r, %t2;

    max.f32 %t0, %ehp_r, {c_eps};
    lg2.approx.f32 %t1, %t0;
    mul.f32 %out_ehp, %t1, {c_ln2};

    max.f32 %t0, %phys_max, {c_eps};
    lg2.approx.f32 %t1, %t0;
    mul.f32 %out_phys, %t1, {c_ln2};

    max.f32 %t0, %ele_max, {c_eps};
    lg2.approx.f32 %t1, %t0;
    mul.f32 %out_ele, %t1, {c_ln2};

    // Mana regen linear delta
    mul.f32 %t0, %v15, {c_001};
    mul.f32 %out_mr, %s_bmr, %t0;

    // Coalesced SoA stores (6 * 128B per warp)
    add.u64 %base_out, %rd_out, %elem_b;
    st.global.f32 [%base_out], %out_dps;
    add.u64 %base_out, %base_out, %stride_b;
    st.global.f32 [%base_out], %out_ehp;
    add.u64 %base_out, %base_out, %stride_b;
    st.global.f32 [%base_out], %out_phys;
    add.u64 %base_out, %base_out, %stride_b;
    st.global.f32 [%base_out], %out_ele;
    add.u64 %base_out, %base_out, %stride_b;
    st.global.f32 [%base_out], %v14;
    add.u64 %base_out, %base_out, %stride_b;
    st.global.f32 [%base_out], %out_mr;

L_dag_done:
    ret;
}}
"
    )
    .unwrap();

    // Kernel 2: Counter-based Philox4x32-10 FP32 PoE2 combat Monte Carlo megabatch
    // Grid: (ceil(n_trials / 256), n_builds, 1), Block: (256, 1, 1)
    // Shared memory: 8 warps * 8 fields * 4 bytes = 256 bytes (static .shared inside kernel)
    writeln!(
        s,
        "\
.visible .entry poe2_mc_combat_fp32_philox(
    .param .u64 p_builds,
    .param .u64 p_out,
    .param .u32 p_n_builds,
    .param .u32 p_n_trials,
    .param .u32 p_seed_lo,
    .param .u32 p_seed_hi
)
{{
    .shared .align 4 .b8 smem[256];

    .reg .pred %p_valid, %p_loop, %p_atk, %p_mana_ok, %p_hit, %p_crit, %p_kill;
    .reg .pred %p_tmp, %p_tmp2, %p_dead, %p_os, %p_nhit, %p_nslam, %p_es_d, %p_rng;
    .reg .u32 %t_id, %bid_x, %bdim_x, %warp_id, %lane_id, %trial_idx, %build_idx, %n_builds, %n_trials;
    .reg .u32 %ctr0, %ctr1, %ctr2, %ctr3, %key0, %key1;
    .reg .u32 %r0, %r1, %r2, %r3, %rng_left, %rng_u, %safety;
    .reg .u32 %acc_k, %acc_d, %acc_os, %acc_to;
    .reg .u32 %shfl_b, %shfl_a, %s_off, %i_loop;
    .reg .u32 %sum_u, %tmp_u;
    .reg .f32 %shfl_f, %sum_f, %tmp_f;
    .reg .u64 %rd_builds, %rd_out, %b_off, %o_off, %smem_addr, %smem_base;

    // Build descriptor fields (uniform per block!)
    .reg .f32 %b_boss_hp, %b_timeout, %b_dt, %b_hit_iv, %b_slam_iv;
    .reg .f32 %b_hphys, %b_hele, %b_hchaos, %b_sphys, %b_sele, %b_schaos;
    .reg .f32 %b_hdmg, %b_crit_c, %b_crit_m, %b_atk_r, %b_hit_c;
    .reg .f32 %b_mlife, %b_mes, %b_mmana, %b_mom;
    .reg .f32 %b_arm, %b_eva_p, %b_blk_p, %b_blk_m, %b_def_p, %b_def_m;
    .reg .f32 %b_ele_m, %b_cha_m, %b_pdr_f;
    .reg .f32 %b_lreg, %b_ereg, %b_erec, %b_edelay, %b_mreg, %b_mcost;
    .reg .f32 %b_lf_heal, %b_lf_cap, %b_lf_cost, %b_lf_reg, %b_sdodge;
    .reg .f32 %full_pool, %lf_thresh;

    // Per-trial combat state
    .reg .f32 %boss_hp, %life, %es, %mana, %es_delay, %lf_chg;
    .reg .f32 %atk_acc, %dmg_dealt, %t, %next_hit, %next_slam;
    .reg .f32 %u, %mult, %spread, %raw_p, %pdr, %m_phys, %m_ele, %m_chaos, %tot;
    .reg .f32 %hit_val, %rem, %want, %loss, %scaled, %denom_t;
    .reg .f32 %acc_ttk, %acc_rdps, %acc_dmg, %acc_time;

    mov.u32 %t_id, %tid.x;
    mov.u32 %bid_x, %ctaid.x;
    mov.u32 %bdim_x, %ntid.x;
    shr.u32 %warp_id, %t_id, 5;
    and.b32 %lane_id, %t_id, 31;
    mad.lo.u32 %trial_idx, %bid_x, %bdim_x, %t_id;
    mov.u32 %build_idx, %ctaid.y;

    ld.param.u32 %n_builds, [p_n_builds];
    ld.param.u32 %n_trials, [p_n_trials];
    ld.param.u64 %rd_builds, [p_builds];
    ld.param.u64 %rd_out, [p_out];

    // Zero thread accumulators (out-of-bounds threads still join warp shuffle & bar.sync!)
    mov.u32 %acc_k, 0;
    mov.u32 %acc_d, 0;
    mov.u32 %acc_os, 0;
    mov.u32 %acc_to, 0;
    mov.f32 %acc_ttk, {c_zero};
    mov.f32 %acc_rdps, {c_zero};
    mov.f32 %acc_dmg, {c_zero};
    mov.f32 %acc_time, {c_zero};

    setp.lt.u32 %p_valid, %trial_idx, %n_trials;
    setp.lt.u32 %p_tmp, %build_idx, %n_builds;
    and.pred %p_valid, %p_valid, %p_tmp;
    @!%p_valid bra L_mc_reduce;

    // Load 160-byte build struct via read-only cache (broadcast across all 256 threads)
    mul.wide.u32 %b_off, %build_idx, 160;
    add.u64 %rd_builds, %rd_builds, %b_off;

    ld.global.nc.f32 %b_boss_hp, [%rd_builds+0];
    ld.global.nc.f32 %b_timeout, [%rd_builds+4];
    ld.global.nc.f32 %b_dt,      [%rd_builds+8];
    ld.global.nc.f32 %b_hit_iv,  [%rd_builds+12];
    ld.global.nc.f32 %b_slam_iv, [%rd_builds+16];
    ld.global.nc.f32 %b_hphys,   [%rd_builds+20];
    ld.global.nc.f32 %b_hele,    [%rd_builds+24];
    ld.global.nc.f32 %b_hchaos,  [%rd_builds+28];
    ld.global.nc.f32 %b_sphys,   [%rd_builds+32];
    ld.global.nc.f32 %b_sele,    [%rd_builds+36];
    ld.global.nc.f32 %b_schaos,  [%rd_builds+40];
    ld.global.nc.f32 %b_hdmg,    [%rd_builds+44];
    ld.global.nc.f32 %b_crit_c,  [%rd_builds+48];
    ld.global.nc.f32 %b_crit_m,  [%rd_builds+52];
    ld.global.nc.f32 %b_atk_r,   [%rd_builds+56];
    ld.global.nc.f32 %b_hit_c,   [%rd_builds+60];
    ld.global.nc.f32 %b_mlife,   [%rd_builds+64];
    ld.global.nc.f32 %b_mes,     [%rd_builds+68];
    ld.global.nc.f32 %b_mmana,   [%rd_builds+72];
    ld.global.nc.f32 %b_mom,     [%rd_builds+76];
    ld.global.nc.f32 %b_arm,     [%rd_builds+80];
    ld.global.nc.f32 %b_eva_p,   [%rd_builds+84];
    ld.global.nc.f32 %b_blk_p,   [%rd_builds+88];
    ld.global.nc.f32 %b_blk_m,   [%rd_builds+92];
    ld.global.nc.f32 %b_def_p,   [%rd_builds+96];
    ld.global.nc.f32 %b_def_m,   [%rd_builds+100];
    ld.global.nc.f32 %b_ele_m,   [%rd_builds+104];
    ld.global.nc.f32 %b_cha_m,   [%rd_builds+108];
    ld.global.nc.f32 %b_pdr_f,   [%rd_builds+112];
    ld.global.nc.f32 %b_lreg,    [%rd_builds+116];
    ld.global.nc.f32 %b_ereg,    [%rd_builds+120];
    ld.global.nc.f32 %b_erec,    [%rd_builds+124];
    ld.global.nc.f32 %b_edelay,  [%rd_builds+128];
    ld.global.nc.f32 %b_mreg,    [%rd_builds+132];
    ld.global.nc.f32 %b_mcost,   [%rd_builds+136];
    ld.global.nc.f32 %b_lf_heal, [%rd_builds+140];
    ld.global.nc.f32 %b_lf_cap,  [%rd_builds+144];
    ld.global.nc.f32 %b_lf_cost, [%rd_builds+148];
    ld.global.nc.f32 %b_lf_reg,  [%rd_builds+152];
    ld.global.nc.f32 %b_sdodge,  [%rd_builds+156];

    add.f32 %full_pool, %b_mlife, %b_mes;
    fma.rn.f32 %full_pool, %b_mmana, %b_mom, %full_pool;
    mul.f32 %lf_thresh, %b_mlife, {c_055};

    // Init Philox4x32-10 stream unique to (seed, build_idx, trial_idx)
    mov.u32 %ctr0, %trial_idx;
    mov.u32 %ctr1, %build_idx;
    mov.u32 %ctr2, 0;
    mov.u32 %ctr3, 0;
    ld.param.u32 %key0, [p_seed_lo];
    ld.param.u32 %key1, [p_seed_hi];
    mov.u32 %r0, 0;
    mov.u32 %r1, 0;
    mov.u32 %r2, 0;
    mov.u32 %r3, 0;
    mov.u32 %rng_left, 0;

    // Init fight state
    mov.f32 %boss_hp, %b_boss_hp;
    mov.f32 %life, %b_mlife;
    mov.f32 %es, %b_mes;
    mov.f32 %mana, %b_mmana;
    mov.f32 %es_delay, {c_zero};
    mov.f32 %lf_chg, %b_lf_cap;
    mov.f32 %atk_acc, {c_zero};
    mov.f32 %dmg_dealt, {c_zero};
    mov.f32 %t, {c_zero};
    mov.pred %p_dead, 0;
    mov.pred %p_os, 0;"
    )
    .unwrap();

    // Initial boss hit & slam timing
    emit_rng_unit_f32(&mut s, 1, "%u");
    writeln!(s, "    fma.rn.f32 %u, %u, {c_030}, {c_085};").unwrap();
    writeln!(s, "    mul.f32 %next_hit, %b_hit_iv, %u;").unwrap();
    emit_rng_unit_f32(&mut s, 2, "%u");
    writeln!(s, "    fma.rn.f32 %u, %u, {c_020}, {c_090};").unwrap();
    writeln!(s, "    mul.f32 %next_slam, %b_slam_iv, %u;").unwrap();

    // Main encounter simulation loop
    writeln!(
        s,
        "\
L_mc_tick:
    setp.lt.f32 %p_loop, %t, %b_timeout;
    setp.gt.f32 %p_tmp, %boss_hp, {c_zero};
    and.pred %p_loop, %p_loop, %p_tmp;
    and.pred %p_loop, %p_loop, !%p_dead;
    @!%p_loop bra L_mc_finish;

    add.f32 %t, %t, %b_dt;

    // Recovery phase
    fma.rn.f32 %life, %b_lreg, %b_dt, %life;
    min.f32 %life, %life, %b_mlife;
    fma.rn.f32 %mana, %b_mreg, %b_dt, %mana;
    min.f32 %mana, %mana, %b_mmana;

    setp.gt.f32 %p_es_d, %es_delay, {c_zero};
    @%p_es_d bra L_es_delayed;
    add.f32 %tmp_f, %b_ereg, %b_erec;
    fma.rn.f32 %es, %tmp_f, %b_dt, %es;
    min.f32 %es, %es, %b_mes;
    bra L_es_done;
L_es_delayed:
    sub.f32 %es_delay, %es_delay, %b_dt;
    max.f32 %es_delay, %es_delay, {c_zero};
    fma.rn.f32 %es, %b_ereg, %b_dt, %es;
    min.f32 %es, %es, %b_mes;
L_es_done:
    setp.gt.f32 %p_tmp, %b_lf_cap, {c_zero};
    @!%p_tmp bra L_lf_chg_done;
    fma.rn.f32 %lf_chg, %b_lf_reg, %b_dt, %lf_chg;
    min.f32 %lf_chg, %lf_chg, %b_lf_cap;
L_lf_chg_done:

    // Player offence phase
    fma.rn.f32 %atk_acc, %b_atk_r, %b_dt, %atk_acc;
    mov.u32 %safety, 0;
L_atk_loop:
    setp.ge.f32 %p_atk, %atk_acc, {c_one};
    setp.lt.u32 %p_tmp, %safety, 16;
    and.pred %p_atk, %p_atk, %p_tmp;
    @!%p_atk bra L_atk_done;
    sub.f32 %atk_acc, %atk_acc, {c_one};
    add.u32 %safety, %safety, 1;

    setp.le.f32 %p_mana_ok, %b_mcost, {c_zero};
    setp.ge.f32 %p_tmp, %mana, %b_mcost;
    or.pred %p_mana_ok, %p_mana_ok, %p_tmp;
    @!%p_mana_ok bra L_atk_loop;
    setp.gt.f32 %p_tmp, %b_mcost, {c_zero};
    @%p_tmp sub.f32 %mana, %mana, %b_mcost;"
    )
    .unwrap();

    emit_rng_unit_f32(&mut s, 3, "%u");
    writeln!(s, "    setp.lt.f32 %p_hit, %u, %b_hit_c;").unwrap();
    writeln!(s, "    @!%p_hit bra L_atk_loop;").unwrap();
    emit_rng_unit_f32(&mut s, 4, "%u");
    writeln!(s, "    setp.lt.f32 %p_crit, %u, %b_crit_c;").unwrap();
    emit_rng_unit_f32(&mut s, 5, "%u");
    writeln!(
        s,
        "\
    fma.rn.f32 %spread, %u, {c_030}, {c_085};
    mul.f32 %hit_val, %b_hdmg, %spread;
    @%p_crit mul.f32 %hit_val, %hit_val, %b_crit_m;
    sub.f32 %boss_hp, %boss_hp, %hit_val;
    add.f32 %dmg_dealt, %dmg_dealt, %hit_val;
    setp.le.f32 %p_kill, %boss_hp, {c_zero};
    @%p_kill bra L_mc_finish;
    bra L_atk_loop;
L_atk_done:

    // Boss normal hit check
    setp.ge.f32 %p_nhit, %t, %next_hit;
    @!%p_nhit bra L_hit_done;"
    )
    .unwrap();

    emit_rng_unit_f32(&mut s, 6, "%u");
    writeln!(s, "    fma.rn.f32 %u, %u, {c_030}, {c_085};").unwrap();
    writeln!(s, "    fma.rn.f32 %next_hit, %b_hit_iv, %u, %next_hit;").unwrap();
    emit_rng_unit_f32(&mut s, 7, "%u");
    writeln!(s, "    setp.lt.f32 %p_tmp, %u, %b_eva_p;").unwrap();
    writeln!(s, "    @%p_tmp bra L_hit_done;").unwrap();
    writeln!(s, "    mov.f32 %mult, {c_one};").unwrap();
    emit_rng_unit_f32(&mut s, 8, "%u");
    writeln!(s, "    setp.lt.f32 %p_tmp, %u, %b_blk_p;").unwrap();
    writeln!(s, "    @%p_tmp mul.f32 %mult, %mult, %b_blk_m;").unwrap();
    emit_rng_unit_f32(&mut s, 9, "%u");
    writeln!(s, "    setp.lt.f32 %p_tmp, %u, %b_def_p;").unwrap();
    writeln!(s, "    @%p_tmp mul.f32 %mult, %mult, %b_def_m;").unwrap();
    writeln!(s, "    setp.le.f32 %p_tmp, %mult, {c_zero};").unwrap();
    writeln!(s, "    @%p_tmp bra L_hit_done;").unwrap();
    emit_rng_unit_f32(&mut s, 10, "%u");
    writeln!(
        s,
        "\
    fma.rn.f32 %spread, %u, {c_030}, {c_085};
    mul.f32 %spread, %spread, %mult;
    mul.f32 %raw_p, %b_hphys, %spread;
    mov.f32 %m_phys, {c_zero};
    setp.gt.f32 %p_tmp, %raw_p, {c_zero};
    @!%p_tmp bra L_hp_done;
    fma.rn.f32 %tmp_f, %raw_p, {c_arm_ratio}, %b_arm;
    div.rn.f32 %pdr, %b_arm, %tmp_f;
    add.f32 %pdr, %pdr, %b_pdr_f;
    min.f32 %pdr, %pdr, {c_090};
    sub.f32 %tmp_f, {c_one}, %pdr;
    mul.f32 %m_phys, %raw_p, %tmp_f;
L_hp_done:
    mul.f32 %m_ele, %b_hele, %spread;
    mul.f32 %m_ele, %m_ele, %b_ele_m;
    mul.f32 %m_chaos, %b_hchaos, %spread;
    mul.f32 %m_chaos, %m_chaos, %b_cha_m;
    add.f32 %tot, %m_phys, %m_ele;
    add.f32 %tot, %tot, %m_chaos;
    setp.le.f32 %p_tmp, %tot, {c_zero};
    @%p_tmp bra L_hit_done;

    mov.f32 %es_delay, %b_edelay;
    // Apply non-chaos (phys+ele) to ES -> MoM mana -> Life
    add.f32 %rem, %m_phys, %m_ele;
    setp.gt.f32 %p_tmp, %rem, {c_zero};
    @!%p_tmp bra L_h_nc_done;
    setp.gt.f32 %p_tmp2, %es, {c_zero};
    @!%p_tmp2 bra L_h_nc_mom;
    min.f32 %loss, %es, %rem;
    sub.f32 %es, %es, %loss;
    sub.f32 %rem, %rem, %loss;
    max.f32 %rem, %rem, {c_zero};
L_h_nc_mom:
    setp.gt.f32 %p_tmp, %rem, {c_zero};
    setp.gt.f32 %p_tmp2, %b_mom, {c_zero};
    and.pred %p_tmp, %p_tmp, %p_tmp2;
    setp.gt.f32 %p_tmp2, %mana, {c_zero};
    and.pred %p_tmp, %p_tmp, %p_tmp2;
    @!%p_tmp bra L_h_nc_life;
    mul.f32 %want, %rem, %b_mom;
    min.f32 %loss, %mana, %want;
    sub.f32 %mana, %mana, %loss;
    sub.f32 %rem, %rem, %loss;
L_h_nc_life:
    sub.f32 %life, %life, %rem;
L_h_nc_done:
    // Apply chaos (2x ES damage in PoE2!) -> MoM mana -> Life
    mov.f32 %rem, %m_chaos;
    setp.gt.f32 %p_tmp, %rem, {c_zero};
    @!%p_tmp bra L_h_ch_done;
    setp.gt.f32 %p_tmp2, %es, {c_zero};
    @!%p_tmp2 bra L_h_ch_mom;
    mul.f32 %scaled, %rem, {c_200};
    min.f32 %loss, %es, %scaled;
    sub.f32 %es, %es, %loss;
    mul.f32 %tmp_f, %loss, {c_050};
    sub.f32 %rem, %m_chaos, %tmp_f;
    max.f32 %rem, %rem, {c_zero};
L_h_ch_mom:
    setp.gt.f32 %p_tmp, %rem, {c_zero};
    setp.gt.f32 %p_tmp2, %b_mom, {c_zero};
    and.pred %p_tmp, %p_tmp, %p_tmp2;
    setp.gt.f32 %p_tmp2, %mana, {c_zero};
    and.pred %p_tmp, %p_tmp, %p_tmp2;
    @!%p_tmp bra L_h_ch_life;
    mul.f32 %want, %rem, %b_mom;
    min.f32 %loss, %mana, %want;
    sub.f32 %mana, %mana, %loss;
    sub.f32 %rem, %rem, %loss;
L_h_ch_life:
    sub.f32 %life, %life, %rem;
L_h_ch_done:
    setp.le.f32 %p_tmp, %life, {c_zero};
    @!%p_tmp bra L_hit_done;
    mov.pred %p_dead, 1;
    setp.ge.f32 %p_os, %tot, %full_pool;
L_hit_done:

    // Boss slam check (bypasses evasion, telegraphed dodge_p)
    setp.ge.f32 %p_nslam, %t, %next_slam;
    and.pred %p_nslam, %p_nslam, !%p_dead;
    @!%p_nslam bra L_slam_done;"
    )
    .unwrap();

    emit_rng_unit_f32(&mut s, 11, "%u");
    writeln!(s, "    fma.rn.f32 %u, %u, {c_020}, {c_090};").unwrap();
    writeln!(s, "    fma.rn.f32 %next_slam, %b_slam_iv, %u, %next_slam;").unwrap();
    emit_rng_unit_f32(&mut s, 12, "%u");
    writeln!(s, "    setp.lt.f32 %p_tmp, %u, %b_sdodge;").unwrap();
    writeln!(s, "    @%p_tmp bra L_slam_done;").unwrap();
    writeln!(s, "    mov.f32 %mult, {c_one};").unwrap();
    emit_rng_unit_f32(&mut s, 13, "%u");
    writeln!(s, "    setp.lt.f32 %p_tmp, %u, %b_blk_p;").unwrap();
    writeln!(s, "    @%p_tmp mul.f32 %mult, %mult, %b_blk_m;").unwrap();
    emit_rng_unit_f32(&mut s, 14, "%u");
    writeln!(s, "    setp.lt.f32 %p_tmp, %u, %b_def_p;").unwrap();
    writeln!(s, "    @%p_tmp mul.f32 %mult, %mult, %b_def_m;").unwrap();
    writeln!(s, "    setp.le.f32 %p_tmp, %mult, {c_zero};").unwrap();
    writeln!(s, "    @%p_tmp bra L_slam_done;").unwrap();
    emit_rng_unit_f32(&mut s, 15, "%u");
    writeln!(
        s,
        "\
    fma.rn.f32 %spread, %u, {c_030}, {c_085};
    mul.f32 %spread, %spread, %mult;
    mul.f32 %raw_p, %b_sphys, %spread;
    mov.f32 %m_phys, {c_zero};
    setp.gt.f32 %p_tmp, %raw_p, {c_zero};
    @!%p_tmp bra L_sp_done;
    fma.rn.f32 %tmp_f, %raw_p, {c_arm_ratio}, %b_arm;
    div.rn.f32 %pdr, %b_arm, %tmp_f;
    add.f32 %pdr, %pdr, %b_pdr_f;
    min.f32 %pdr, %pdr, {c_090};
    sub.f32 %tmp_f, {c_one}, %pdr;
    mul.f32 %m_phys, %raw_p, %tmp_f;
L_sp_done:
    mul.f32 %m_ele, %b_sele, %spread;
    mul.f32 %m_ele, %m_ele, %b_ele_m;
    mul.f32 %m_chaos, %b_schaos, %spread;
    mul.f32 %m_chaos, %m_chaos, %b_cha_m;
    add.f32 %tot, %m_phys, %m_ele;
    add.f32 %tot, %tot, %m_chaos;
    setp.le.f32 %p_tmp, %tot, {c_zero};
    @%p_tmp bra L_slam_done;

    mov.f32 %es_delay, %b_edelay;
    add.f32 %rem, %m_phys, %m_ele;
    setp.gt.f32 %p_tmp, %rem, {c_zero};
    @!%p_tmp bra L_s_nc_done;
    setp.gt.f32 %p_tmp2, %es, {c_zero};
    @!%p_tmp2 bra L_s_nc_mom;
    min.f32 %loss, %es, %rem;
    sub.f32 %es, %es, %loss;
    sub.f32 %rem, %rem, %loss;
    max.f32 %rem, %rem, {c_zero};
L_s_nc_mom:
    setp.gt.f32 %p_tmp, %rem, {c_zero};
    setp.gt.f32 %p_tmp2, %b_mom, {c_zero};
    and.pred %p_tmp, %p_tmp, %p_tmp2;
    setp.gt.f32 %p_tmp2, %mana, {c_zero};
    and.pred %p_tmp, %p_tmp, %p_tmp2;
    @!%p_tmp bra L_s_nc_life;
    mul.f32 %want, %rem, %b_mom;
    min.f32 %loss, %mana, %want;
    sub.f32 %mana, %mana, %loss;
    sub.f32 %rem, %rem, %loss;
L_s_nc_life:
    sub.f32 %life, %life, %rem;
L_s_nc_done:
    mov.f32 %rem, %m_chaos;
    setp.gt.f32 %p_tmp, %rem, {c_zero};
    @!%p_tmp bra L_s_ch_done;
    setp.gt.f32 %p_tmp2, %es, {c_zero};
    @!%p_tmp2 bra L_s_ch_mom;
    mul.f32 %scaled, %rem, {c_200};
    min.f32 %loss, %es, %scaled;
    sub.f32 %es, %es, %loss;
    mul.f32 %tmp_f, %loss, {c_050};
    sub.f32 %rem, %m_chaos, %tmp_f;
    max.f32 %rem, %rem, {c_zero};
L_s_ch_mom:
    setp.gt.f32 %p_tmp, %rem, {c_zero};
    setp.gt.f32 %p_tmp2, %b_mom, {c_zero};
    and.pred %p_tmp, %p_tmp, %p_tmp2;
    setp.gt.f32 %p_tmp2, %mana, {c_zero};
    and.pred %p_tmp, %p_tmp, %p_tmp2;
    @!%p_tmp bra L_s_ch_life;
    mul.f32 %want, %rem, %b_mom;
    min.f32 %loss, %mana, %want;
    sub.f32 %mana, %mana, %loss;
    sub.f32 %rem, %rem, %loss;
L_s_ch_life:
    sub.f32 %life, %life, %rem;
L_s_ch_done:
    setp.le.f32 %p_tmp, %life, {c_zero};
    @!%p_tmp bra L_slam_done;
    mov.pred %p_dead, 1;
    setp.ge.f32 %p_os, %tot, %full_pool;
L_slam_done:

    // Reactive life flask
    setp.lt.f32 %p_tmp, %life, %lf_thresh;
    and.pred %p_tmp, %p_tmp, !%p_dead;
    setp.gt.f32 %p_tmp2, %b_lf_cost, {c_zero};
    and.pred %p_tmp, %p_tmp, %p_tmp2;
    setp.ge.f32 %p_tmp2, %lf_chg, %b_lf_cost;
    and.pred %p_tmp, %p_tmp, %p_tmp2;
    @!%p_tmp bra L_mc_tick;
    sub.f32 %lf_chg, %lf_chg, %b_lf_cost;
    add.f32 %life, %life, %b_lf_heal;
    min.f32 %life, %life, %b_mlife;
    bra L_mc_tick;

L_mc_finish:
    @%p_dead bra L_res_dead;
    setp.le.f32 %p_tmp, %boss_hp, {c_zero};
    @%p_tmp bra L_res_kill;
    mov.u32 %acc_to, 1;
    bra L_res_common;
L_res_dead:
    mov.u32 %acc_d, 1;
    @%p_os mov.u32 %acc_os, 1;
    bra L_res_common;
L_res_kill:
    mov.u32 %acc_k, 1;
    mov.f32 %acc_ttk, %t;
L_res_common:
    max.f32 %denom_t, %t, %b_dt;
    div.rn.f32 %acc_rdps, %dmg_dealt, %denom_t;
    mov.f32 %acc_dmg, %dmg_dealt;
    mov.f32 %acc_time, %t;

L_mc_reduce:"
    )
    .unwrap();

    // Warp-level butterfly/down shuffle reduction for all 8 summary fields
    emit_warp_reduce_u32(&mut s, "%acc_k");
    emit_warp_reduce_u32(&mut s, "%acc_d");
    emit_warp_reduce_u32(&mut s, "%acc_os");
    emit_warp_reduce_u32(&mut s, "%acc_to");
    emit_warp_reduce_f32(&mut s, "%acc_ttk");
    emit_warp_reduce_f32(&mut s, "%acc_rdps");
    emit_warp_reduce_f32(&mut s, "%acc_dmg");
    emit_warp_reduce_f32(&mut s, "%acc_time");

    writeln!(
        s,
        "\
    mov.u64 %smem_base, smem;
    setp.eq.u32 %p_tmp, %lane_id, 0;
    @!%p_tmp bra L_mc_sync;
    mul.lo.u32 %s_off, %warp_id, 32;
    cvt.u64.u32 %smem_addr, %s_off;
    add.u64 %smem_addr, %smem_base, %smem_addr;
    st.shared.u32 [%smem_addr+0],  %acc_k;
    st.shared.u32 [%smem_addr+4],  %acc_d;
    st.shared.u32 [%smem_addr+8],  %acc_os;
    st.shared.u32 [%smem_addr+12], %acc_to;
    st.shared.f32 [%smem_addr+16], %acc_ttk;
    st.shared.f32 [%smem_addr+20], %acc_rdps;
    st.shared.f32 [%smem_addr+24], %acc_dmg;
    st.shared.f32 [%smem_addr+28], %acc_time;
L_mc_sync:
    bar.sync 0;

    setp.eq.u32 %p_tmp, %t_id, 0;
    setp.lt.u32 %p_tmp2, %build_idx, %n_builds;
    and.pred %p_tmp, %p_tmp, %p_tmp2;
    @!%p_tmp bra L_mc_exit;

    mul.wide.u32 %o_off, %build_idx, 32;
    add.u64 %rd_out, %rd_out, %o_off;

    // Thread 0 sums 8 warps and issues 1 global atomic reduction per field
    mov.u32 %acc_k, 0;
    mov.u32 %acc_d, 0;
    mov.u32 %acc_os, 0;
    mov.u32 %acc_to, 0;
    mov.f32 %acc_ttk, {c_zero};
    mov.f32 %acc_rdps, {c_zero};
    mov.f32 %acc_dmg, {c_zero};
    mov.f32 %acc_time, {c_zero};
    mov.u32 %i_loop, 0;
L_blk_sum:
    setp.lt.u32 %p_tmp, %i_loop, 8;
    @!%p_tmp bra L_blk_emit;
    mul.lo.u32 %s_off, %i_loop, 32;
    cvt.u64.u32 %smem_addr, %s_off;
    add.u64 %smem_addr, %smem_base, %smem_addr;
    ld.shared.u32 %sum_u, [%smem_addr+0];  add.u32 %acc_k, %acc_k, %sum_u;
    ld.shared.u32 %sum_u, [%smem_addr+4];  add.u32 %acc_d, %acc_d, %sum_u;
    ld.shared.u32 %sum_u, [%smem_addr+8];  add.u32 %acc_os, %acc_os, %sum_u;
    ld.shared.u32 %sum_u, [%smem_addr+12]; add.u32 %acc_to, %acc_to, %sum_u;
    ld.shared.f32 %sum_f, [%smem_addr+16]; add.f32 %acc_ttk, %acc_ttk, %sum_f;
    ld.shared.f32 %sum_f, [%smem_addr+20]; add.f32 %acc_rdps, %acc_rdps, %sum_f;
    ld.shared.f32 %sum_f, [%smem_addr+24]; add.f32 %acc_dmg, %acc_dmg, %sum_f;
    ld.shared.f32 %sum_f, [%smem_addr+28]; add.f32 %acc_time, %acc_time, %sum_f;
    add.u32 %i_loop, %i_loop, 1;
    bra L_blk_sum;

L_blk_emit:
    red.global.add.u32 [%rd_out+0],  %acc_k;
    red.global.add.u32 [%rd_out+4],  %acc_d;
    red.global.add.u32 [%rd_out+8],  %acc_os;
    red.global.add.u32 [%rd_out+12], %acc_to;
    red.global.add.f32 [%rd_out+16], %acc_ttk;
    red.global.add.f32 [%rd_out+20], %acc_rdps;
    red.global.add.f32 [%rd_out+24], %acc_dmg;
    red.global.add.f32 [%rd_out+28], %acc_time;

L_mc_exit:
    ret;
}}
"
    )
    .unwrap();

    s
}

/// Returns the cached hand-written PTX 8.0 module source containing all `poe2_gpu` kernels.
pub fn ptx_module_source() -> &'static str {
    static PTX: OnceLock<String> = OnceLock::new();
    PTX.get_or_init(build_ptx_module).as_str()
}
