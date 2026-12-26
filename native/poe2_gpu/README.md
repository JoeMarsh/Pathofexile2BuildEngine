# `poe2_gpu` — Opt-in RTX / CUDA Pure-PTX Megabatch Backend

Standalone, zero-dependency Rust crate (`rlib` + `cdylib` + `poe2_gpu_bench`) providing opt-in GPU acceleration via hand-written **PTX 8.0** (`.target sm_80`, forward-compatible and JIT-compiled natively to Blackwell `sm_120` SASS at runtime via `nvcuda.dll` / `libcuda.so.1`).

- **Zero external Cargo crates**
- **Zero external CUDA SDK / toolkit / `nvcc` required**
- Graceful `GpuError::Unavailable` (and `poe2_gpu_is_available() == 0`) on hosts without a CUDA driver.

## Opt-in `--backend gpu-megabatch` Contract

1. **Screening only:** `poe2_gpu` executes FP32 straight-line DAG batches (`poe2_dag_megabatch_fp32`) and FP32 + Philox4x32-10 Monte Carlo encounter screening (`poe2_mc_combat_fp32_philox`) strictly to filter very large candidate populations.
2. **Authoritative confirmation required:** GPU FP32 results **must never** directly grant training credit, final ranking, or website export numbers. Every finalist candidate must be re-evaluated and confirmed on **CPU FP64** and **live PoB2 Preview** against the existing `verified_interactions.json` registry policy.
3. **C-ABI exports (`poe2_gpu.dll`):**
   - `poe2_gpu_is_available() -> i32`
   - `poe2_gpu_device_info(ordinal, out_buf, buf_len) -> i32`
   - `poe2_gpu_philox_selftest(ordinal) -> i32`
   - `poe2_gpu_dag_megabatch_fp32(ordinal, snap, in_soa, out_soa, count, out_kernel_ms, out_total_ms) -> i32`
   - `poe2_gpu_mc_combat_megabatch_fp32(ordinal, builds, out, n_builds, n_trials, seed_lo, seed_hi, out_kernel_ms, out_total_ms) -> i32`
   - Reusable session handles (compile PTX once, reuse across calls on the creating thread):
     - `poe2_gpu_session_create() -> *mut GpuSession`
     - `poe2_gpu_session_free(ptr)`
     - `poe2_gpu_session_device_info(ptr, out_buf, buf_len) -> i32`
     - `poe2_gpu_session_dag_megabatch_fp32(ptr, snap, in_soa, out_soa, count, out_kernel_ms, out_total_ms) -> i32`
     - `poe2_gpu_session_mc_combat_megabatch_fp32(ptr, builds, out, n_builds, n_trials, seed_lo, seed_hi, out_kernel_ms, out_total_ms) -> i32`

## Build & Benchmark

```powershell
cargo build --release -j 8
cargo test --release -j 8
.\target\release\poe2_gpu_bench.exe
```
