//! `poe2_gpu`: Strictly opt-in RTX/CUDA pure-PTX GPU megabatch compute backend.
//!
//! Zero external Cargo crates and zero external CUDA SDK dependencies: dynamically loads
//! `nvcuda.dll` (Windows) / `libcuda.so.1` (Linux) at runtime and JIT-compiles hand-written
//! PTX 8.0 kernels (`.target sm_80`, forward-compatible with Blackwell `sm_120`).
//!
//! Screening-only policy (`--backend gpu-megabatch`): finalists MUST always be confirmed
//! on CPU FP64 + live PoB2 Preview before ranking, training credit, or export.

pub mod cuda_driver;
pub mod philox;
pub mod ptx_kernels;

use std::ffi::{c_char, c_void};
use std::ptr;
use std::slice;
use std::time::Instant;

pub use cuda_driver::{CudaContext, CudaModule, GpuDeviceInfo, GpuError, GpuResult};
pub use philox::{
    dag_eval_cpu_f64, mc_combat_cpu_f64, philox4x32_10, DagSnapshotParams, GpuCombatBuildParams,
    GpuCombatBuildSummary, PhiloxStream, DAG_OUT_COUNT, DAG_PARAM_COUNT, PHILOX_GOLDEN_MAX,
    PHILOX_GOLDEN_ZERO,
};

#[derive(Clone, Debug)]
pub struct BatchTiming {
    pub kernel_ms: f32,
    pub total_ms: f64,
}

/// Safe owned GPU session that compiles the PTX module once per `GpuSession::open`.
pub type GpuEngine = GpuSession;

pub struct GpuSession {
    pub ctx: CudaContext,
    module_ptr: *mut c_void,
    fn_philox: cuda_driver::CUfunction,
    fn_dag: cuda_driver::CUfunction,
    fn_mc: cuda_driver::CUfunction,
}

impl GpuSession {
    pub fn open(ordinal: i32) -> GpuResult<Self> {
        let ctx = CudaContext::new(ordinal)?;
        let ptx = ptx_kernels::ptx_module_source();
        let (module_ptr, fn_philox, fn_dag, fn_mc) = {
            let module = ctx.load_ptx_module(ptx)?;
            let fp = module.function("poe2_philox_selftest")?;
            let fd = module.function("poe2_dag_megabatch_fp32")?;
            let fm = module.function("poe2_mc_combat_fp32_philox")?;
            // Forget the borrowed guard so `GpuSession::drop` unloads the module before destroying `ctx`.
            let raw = module_raw_handle(&module);
            std::mem::forget(module);
            (raw, fp, fd, fm)
        };
        Ok(Self {
            ctx,
            module_ptr,
            fn_philox,
            fn_dag,
            fn_mc,
        })
    }

    pub fn device_info(&self) -> &GpuDeviceInfo {
        &self.ctx.info
    }

    /// Run Philox4x32-10 golden vector test directly on the GPU.
    pub fn philox_selftest(&self, ctrs: &[[u32; 4]], keys: &[[u32; 2]]) -> GpuResult<Vec<[u32; 4]>> {
        let n = ctrs.len();
        if n != keys.len() {
            return Err(GpuError::InvalidArg("ctrs and keys length mismatch".into()));
        }
        if n == 0 {
            return Ok(Vec::new());
        }
        let d_ctr = self.ctx.alloc_bytes(n * 16)?;
        let d_key = self.ctx.alloc_bytes(n * 8)?;
        let d_out = self.ctx.alloc_bytes(n * 16)?;
        d_ctr.copy_from_slice(ctrs)?;
        d_key.copy_from_slice(keys)?;

        let mut p_ctr = d_ctr.ptr;
        let mut p_key = d_key.ptr;
        let mut p_out = d_out.ptr;
        let mut p_n = n as u32;
        let mut params: [*mut c_void; 4] = [
            &mut p_ctr as *mut _ as *mut c_void,
            &mut p_key as *mut _ as *mut c_void,
            &mut p_out as *mut _ as *mut c_void,
            &mut p_n as *mut _ as *mut c_void,
        ];
        let block = 128u32;
        let grid = (n as u32).div_ceil(block);
        unsafe {
            self.ctx
                .launch_raw(self.fn_philox, (grid, 1, 1), (block, 1, 1), 0, &mut params)?;
        }
        self.ctx.synchronize()?;

        let mut out = vec![[0u32; 4]; n];
        d_out.copy_to_slice(&mut out)?;
        Ok(out)
    }

    /// Run `poe2_dag_megabatch_fp32` on SoA input `[16][count]` -> SoA output `[6][count]`.
    pub fn dag_megabatch_fp32(
        &self,
        snap: &DagSnapshotParams,
        in_soa: &[f32],
        out_soa: &mut [f32],
        count: usize,
    ) -> GpuResult<BatchTiming> {
        if count == 0 {
            return Ok(BatchTiming {
                kernel_ms: 0.0,
                total_ms: 0.0,
            });
        }
        let need_in = count.checked_mul(DAG_PARAM_COUNT).ok_or_else(|| {
            GpuError::InvalidArg("dag input size overflow".into())
        })?;
        let need_out = count.checked_mul(DAG_OUT_COUNT).ok_or_else(|| {
            GpuError::InvalidArg("dag output size overflow".into())
        })?;
        if in_soa.len() < need_in || out_soa.len() < need_out {
            return Err(GpuError::InvalidArg(format!(
                "dag buffer too small: need in={need_in}, out={need_out}; got in={}, out={}",
                in_soa.len(),
                out_soa.len()
            )));
        }

        let d_snap = self.ctx.alloc_bytes(std::mem::size_of::<DagSnapshotParams>())?;
        let d_in = self.ctx.alloc_bytes(need_in * 4)?;
        let d_out = self.ctx.alloc_bytes(need_out * 4)?;
        let ev_start = self.ctx.create_event()?;
        let ev_stop = self.ctx.create_event()?;

        let t0 = Instant::now();
        d_snap.copy_from_slice(std::slice::from_ref(snap))?;
        d_in.copy_from_slice(&in_soa[..need_in])?;

        let mut p_snap = d_snap.ptr;
        let mut p_in = d_in.ptr;
        let mut p_out = d_out.ptr;
        let mut p_count = count as u32;
        let mut p_stride = count as u32;
        let mut params: [*mut c_void; 5] = [
            &mut p_snap as *mut _ as *mut c_void,
            &mut p_in as *mut _ as *mut c_void,
            &mut p_out as *mut _ as *mut c_void,
            &mut p_count as *mut _ as *mut c_void,
            &mut p_stride as *mut _ as *mut c_void,
        ];
        let block = 256u32;
        let grid = (count as u32).div_ceil(block);

        ev_start.record()?;
        unsafe {
            self.ctx
                .launch_raw(self.fn_dag, (grid, 1, 1), (block, 1, 1), 0, &mut params)?;
        }
        ev_stop.record()?;
        ev_stop.synchronize()?;
        let kernel_ms = ev_stop.elapsed_ms_since(&ev_start)?;

        d_out.copy_to_slice(&mut out_soa[..need_out])?;
        let total_ms = t0.elapsed().as_secs_f64() * 1000.0;

        Ok(BatchTiming {
            kernel_ms,
            total_ms,
        })
    }

    /// Run `poe2_mc_combat_fp32_philox` for `builds.len()` × `n_trials` full combat fights.
    pub fn mc_combat_megabatch_fp32(
        &self,
        builds: &[GpuCombatBuildParams],
        out: &mut [GpuCombatBuildSummary],
        n_trials: u32,
        seed_lo: u32,
        seed_hi: u32,
    ) -> GpuResult<BatchTiming> {
        let n_builds = builds.len();
        if n_builds == 0 || n_trials == 0 {
            return Ok(BatchTiming {
                kernel_ms: 0.0,
                total_ms: 0.0,
            });
        }
        if out.len() < n_builds {
            return Err(GpuError::InvalidArg("mc output buffer smaller than builds".into()));
        }

        let d_builds = self
            .ctx
            .alloc_bytes(n_builds * std::mem::size_of::<GpuCombatBuildParams>())?;
        let d_out = self
            .ctx
            .alloc_bytes(n_builds * std::mem::size_of::<GpuCombatBuildSummary>())?;
        let ev_start = self.ctx.create_event()?;
        let ev_stop = self.ctx.create_event()?;

        let t0 = Instant::now();
        d_builds.copy_from_slice(builds)?;
        d_out.zero()?;

        let mut p_builds = d_builds.ptr;
        let mut p_out = d_out.ptr;
        let mut p_nb = n_builds as u32;
        let mut p_nt = n_trials;
        let mut p_sl = seed_lo;
        let mut p_sh = seed_hi;
        let mut params: [*mut c_void; 6] = [
            &mut p_builds as *mut _ as *mut c_void,
            &mut p_out as *mut _ as *mut c_void,
            &mut p_nb as *mut _ as *mut c_void,
            &mut p_nt as *mut _ as *mut c_void,
            &mut p_sl as *mut _ as *mut c_void,
            &mut p_sh as *mut _ as *mut c_void,
        ];
        let block = 256u32;
        let grid_x = n_trials.div_ceil(block);
        let grid_y = n_builds as u32;

        ev_start.record()?;
        unsafe {
            self.ctx
                .launch_raw(self.fn_mc, (grid_x, grid_y, 1), (block, 1, 1), 0, &mut params)?;
        }
        ev_stop.record()?;
        ev_stop.synchronize()?;
        let kernel_ms = ev_stop.elapsed_ms_since(&ev_start)?;

        d_out.copy_to_slice(&mut out[..n_builds])?;
        let total_ms = t0.elapsed().as_secs_f64() * 1000.0;

        Ok(BatchTiming {
            kernel_ms,
            total_ms,
        })
    }
}

impl Drop for GpuSession {
    fn drop(&mut self) {
        if !self.module_ptr.is_null() {
            unsafe {
                let _ = self.ctx.unload_module_raw(self.module_ptr);
            }
            self.module_ptr = ptr::null_mut();
        }
    }
}

// Helper methods stay inside crate using `cuda_driver` raw hooks.
fn module_raw_handle(m: &CudaModule<'_>) -> *mut c_void {
    m.raw_handle()
}

// =========================================================================
// C-ABI exports for opt-in `--backend gpu-megabatch` integration
// =========================================================================

#[no_mangle]
pub extern "C" fn poe2_gpu_is_available() -> i32 {
    match cuda_driver::CudaApi::load_and_init() {
        Ok(api) => match api.device_count() {
            Ok(c) if c > 0 => 1,
            _ => 0,
        },
        Err(_) => 0,
    }
}

/// Write human-readable JSON device info into caller buffer.
/// Returns `0` on success, `-1` if unavailable, `-2` if buffer invalid/too small.
#[no_mangle]
pub extern "C" fn poe2_gpu_device_info(ordinal: i32, out_buf: *mut c_char, buf_len: usize) -> i32 {
    if out_buf.is_null() || buf_len == 0 {
        return -2;
    }
    let api = match cuda_driver::CudaApi::load_and_init() {
        Ok(a) => a,
        Err(_) => return -1,
    };
    let (_, info) = match api.query_device(ordinal) {
        Ok(v) => v,
        Err(_) => return -1,
    };
    let esc_name = info.name.replace('"', "\\\"");
    let json = format!(
        "{{\"ordinal\":{},\"name\":\"{}\",\"compute_cap\":\"{}.{}\",\"sms\":{},\"vram_mib\":{},\"clock_mhz\":{},\"mem_clock_mhz\":{},\"bus_width_bits\":{},\"l2_mib\":{:.2},\"driver_version\":{}}}\0",
        info.ordinal,
        esc_name,
        info.compute_major,
        info.compute_minor,
        info.multiprocessor_count,
        info.total_mem_bytes / (1024 * 1024),
        info.clock_khz / 1000,
        info.memory_clock_khz / 1000,
        info.memory_bus_width_bits,
        info.l2_cache_bytes as f64 / (1024.0 * 1024.0),
        info.driver_version,
    );
    if json.len() > buf_len {
        return -2;
    }
    unsafe {
        ptr::copy_nonoverlapping(json.as_ptr(), out_buf as *mut u8, json.len());
    }
    0
}

/// Verify Philox4x32-10 golden vectors on live GPU hardware.
/// Returns `0` on exact match, `-1` if GPU unavailable/error, `1` on mismatch.
#[no_mangle]
pub extern "C" fn poe2_gpu_philox_selftest(ordinal: i32) -> i32 {
    let sess = match GpuSession::open(ordinal) {
        Ok(s) => s,
        Err(_) => return -1,
    };
    let ctrs = [[0u32; 4], [u32::MAX; 4]];
    let keys = [[0u32; 2], [u32::MAX; 2]];
    let out = match sess.philox_selftest(&ctrs, &keys) {
        Ok(v) => v,
        Err(_) => return -1,
    };
    if out.len() == 2 && out[0] == PHILOX_GOLDEN_ZERO && out[1] == PHILOX_GOLDEN_MAX {
        0
    } else {
        1
    }
}

/// Evaluate `count` DAG variants on GPU (SoA `[16][count]` -> `[6][count]`).
/// Returns `0` on success, negative on error. Optionally writes `kernel_ms` and `total_ms`.
#[no_mangle]
pub extern "C" fn poe2_gpu_dag_megabatch_fp32(
    ordinal: i32,
    snap_ptr: *const DagSnapshotParams,
    in_soa_ptr: *const f32,
    out_soa_ptr: *mut f32,
    count: usize,
    out_kernel_ms: *mut f32,
    out_total_ms: *mut f64,
) -> i32 {
    if snap_ptr.is_null() || in_soa_ptr.is_null() || out_soa_ptr.is_null() {
        return -2;
    }
    let sess = match GpuSession::open(ordinal) {
        Ok(s) => s,
        Err(_) => return -1,
    };
    let snap = unsafe { &*snap_ptr };
    let in_len = match count.checked_mul(DAG_PARAM_COUNT) {
        Some(v) => v,
        None => return -2,
    };
    let out_len = match count.checked_mul(DAG_OUT_COUNT) {
        Some(v) => v,
        None => return -2,
    };
    let in_soa = unsafe { slice::from_raw_parts(in_soa_ptr, in_len) };
    let out_soa = unsafe { slice::from_raw_parts_mut(out_soa_ptr, out_len) };
    match sess.dag_megabatch_fp32(snap, in_soa, out_soa, count) {
        Ok(t) => {
            unsafe {
                if !out_kernel_ms.is_null() {
                    *out_kernel_ms = t.kernel_ms;
                }
                if !out_total_ms.is_null() {
                    *out_total_ms = t.total_ms;
                }
            }
            0
        }
        Err(_) => -3,
    }
}

/// Evaluate `n_builds` × `n_trials` Monte Carlo combat encounters on GPU.
/// Returns `0` on success, negative on error. Optionally writes `kernel_ms` and `total_ms`.
#[no_mangle]
pub extern "C" fn poe2_gpu_mc_combat_megabatch_fp32(
    ordinal: i32,
    builds_ptr: *const GpuCombatBuildParams,
    out_ptr: *mut GpuCombatBuildSummary,
    n_builds: usize,
    n_trials: u32,
    seed_lo: u32,
    seed_hi: u32,
    out_kernel_ms: *mut f32,
    out_total_ms: *mut f64,
) -> i32 {
    if builds_ptr.is_null() || out_ptr.is_null() {
        return -2;
    }
    let sess = match GpuSession::open(ordinal) {
        Ok(s) => s,
        Err(_) => return -1,
    };
    let builds = unsafe { slice::from_raw_parts(builds_ptr, n_builds) };
    let out = unsafe { slice::from_raw_parts_mut(out_ptr, n_builds) };
    match sess.mc_combat_megabatch_fp32(builds, out, n_trials, seed_lo, seed_hi) {
        Ok(t) => {
            unsafe {
                if !out_kernel_ms.is_null() {
                    *out_kernel_ms = t.kernel_ms;
                }
                if !out_total_ms.is_null() {
                    *out_total_ms = t.total_ms;
                }
            }
            0
        }
        Err(_) => -3,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn c_abi_selftest_and_edge_cases() {
        if poe2_gpu_is_available() == 0 {
            return;
        }
        let mut buf = [0i8; 512];
        assert_eq!(poe2_gpu_device_info(0, buf.as_mut_ptr(), buf.len()), 0);
        let cstr = unsafe { std::ffi::CStr::from_ptr(buf.as_ptr()) };
        let json = cstr.to_str().expect("valid utf8 device json");
        assert!(json.contains("\"compute_cap\":\""));
        assert_eq!(poe2_gpu_philox_selftest(0), 0);

        // Edge-case DAG test: CI + cannot_have_es + extreme params
        for (ci, no_es) in [(false, false), (true, false), (false, true), (true, true)] {
            let snap = DagSnapshotParams::from_raw(
                95.0, 4.0, 12.0, 99.0, 3200.0, 2400.0, 200.0, ci, no_es, 0.0, 2500.0, 0.0,
                [40.0, 75.0, 80.0], [75.0, 80.0, 90.0], 0.0, 1000.0, 180.0,
            );
            let cases: [[f32; DAG_PARAM_COUNT]; 4] = [
                [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                [-5000.0, -200.0, -5000.0, -200.0, 50000.0, 200.0, 50000.0, 200.0, -150.0, 0.01, -900.0, -10.0, -150.0, -300.0, -50.0, -100.0],
                [5000.0, 300.0, 8000.0, 400.0, 100000.0, 500.0, 100000.0, 500.0, 500.0, 5.0, 900.0, 5.0, 300.0, 100.0, 200.0, 300.0],
                [123.0, 17.5, 456.0, 22.0, 789.0, 33.0, 321.0, 44.0, 55.0, 1.25, 66.0, 0.45, 18.0, 12.0, 30.0, 40.0],
            ];
            let n = cases.len();
            let mut in_soa = vec![0.0f32; n * DAG_PARAM_COUNT];
            let mut out_soa = vec![0.0f32; n * DAG_OUT_COUNT];
            for i in 0..n {
                for j in 0..DAG_PARAM_COUNT {
                    in_soa[j * n + i] = cases[i][j];
                }
            }
            let mut kms = 0.0f32;
            let mut tms = 0.0f64;
            let rc = poe2_gpu_dag_megabatch_fp32(
                0,
                &snap,
                in_soa.as_ptr(),
                out_soa.as_mut_ptr(),
                n,
                &mut kms,
                &mut tms,
            );
            assert_eq!(rc, 0);
            for i in 0..n {
                let ref64 = dag_eval_cpu_f64(&snap, cases[i]);
                for o in 0..DAG_OUT_COUNT {
                    let got = out_soa[o * n + i] as f64;
                    let tol = if o == 5 { 1e-3 } else { 1e-4 };
                    assert!(
                        (got - ref64[o]).abs() <= tol,
                        "ci={ci} no_es={no_es} case={i} out={o}: gpu={got} cpu={}",
                        ref64[o]
                    );
                }
            }
        }

        // C-ABI MC conservation test
        let build = GpuCombatBuildParams {
            boss_hp: 250_000.0,
            timeout_s: 20.0,
            dt: 0.05,
            boss_hit_interval: 1.0,
            boss_slam_interval: 4.0,
            hit_phys: 800.0,
            hit_ele: 600.0,
            hit_chaos: 300.0,
            slam_phys: 2000.0,
            slam_ele: 1500.0,
            slam_chaos: 500.0,
            hit_dmg_base: 15_000.0,
            crit_chance: 0.35,
            crit_mult: 2.5,
            attack_rate: 2.0,
            hit_chance: 0.95,
            max_life: 3500.0,
            max_es: 1200.0,
            max_mana: 1000.0,
            mom_frac: 0.3,
            armour: 8000.0,
            evade_p: 0.3,
            block_p: 0.25,
            block_taken_mult: 0.0,
            deflect_p: 0.2,
            deflect_mult: 0.6,
            ele_taken_mult: 0.25,
            chaos_taken_mult: 0.5,
            phys_pdr_flat: 0.05,
            life_regen_ps: 120.0,
            es_regen_ps: 80.0,
            es_recharge_ps: 250.0,
            es_recharge_delay: 2.0,
            mana_regen_ps: 100.0,
            mana_cost_per_use: 30.0,
            life_flask_heal: 900.0,
            life_flask_charges: 60.0,
            life_flask_cost: 20.0,
            life_flask_regen_ps: 1.0,
            slam_dodge_p: 0.6,
        };
        let mut out = [GpuCombatBuildSummary::default(); 1];
        let mut kms = 0.0f32;
        let mut tms = 0.0f64;
        assert_eq!(
            poe2_gpu_mc_combat_megabatch_fp32(
                0,
                &build,
                out.as_mut_ptr(),
                1,
                512,
                123,
                456,
                &mut kms,
                &mut tms
            ),
            0
        );
        assert_eq!(out[0].kills + out[0].deaths + out[0].timeouts, 512);
        let cpu = mc_combat_cpu_f64(&build, 0, 512, 123, 456);
        assert_eq!(out[0].kills, cpu.kills);
        assert_eq!(out[0].deaths, cpu.deaths);
        assert_eq!(out[0].one_shots, cpu.one_shots);
    }
}
