"""Pure-Python `ctypes` CUDA Driver API fallback for `poe2_gpu` PTX kernels.

Zero Rust toolchain, zero CUDA SDK, and zero external dependencies: dynamically loads
`nvcuda.dll` (Windows) or `libcuda.so.1` (Linux) and JIT-compiles the single-source-of-truth
PTX module at `src/poe2_engine/data/poe2_gpu_kernels.ptx` directly via the NVIDIA driver.

Exposes a duck-typed library object matching `_REQUIRED_SYMBOLS` in `gpu_megabatch.py`
bit-for-bit (`DagSnapshotParams` 80B, `GpuCombatBuildParams` 160B, `GpuCombatBuildSummary` 32B).
100% Pyodide / WASM safe: zero top-level ctypes side effects on import.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

try:
    import ctypes
    from ctypes import (
        POINTER,
        byref,
        c_char,
        c_char_p,
        c_double,
        c_float,
        c_int,
        c_size_t,
        c_ubyte,
        c_uint,
        c_uint32,
        c_uint64,
        c_void_p,
        create_string_buffer,
    )

    _HAS_CTYPES = True
except Exception:  # pragma: no cover - Pyodide / Emscripten / restricted runtimes
    ctypes = None  # type: ignore[assignment]
    _HAS_CTYPES = False

CUDA_SUCCESS = 0

CU_DEVICE_ATTRIBUTE_MAX_THREADS_PER_BLOCK = 1
CU_DEVICE_ATTRIBUTE_WARP_SIZE = 10
CU_DEVICE_ATTRIBUTE_CLOCK_RATE = 13
CU_DEVICE_ATTRIBUTE_MULTIPROCESSOR_COUNT = 16
CU_DEVICE_ATTRIBUTE_MEMORY_CLOCK_RATE = 36
CU_DEVICE_ATTRIBUTE_GLOBAL_MEMORY_BUS_WIDTH = 37
CU_DEVICE_ATTRIBUTE_L2_CACHE_SIZE = 38
CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR = 75
CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR = 76

CU_JIT_INFO_LOG_BUFFER = 3
CU_JIT_INFO_LOG_BUFFER_SIZE_BYTES = 4
CU_JIT_ERROR_LOG_BUFFER = 5
CU_JIT_ERROR_LOG_BUFFER_SIZE_BYTES = 6

DAG_PARAM_COUNT = 16
DAG_OUT_COUNT = 6
DAG_SNAPSHOT_SIZE = 80
COMBAT_BUILD_SIZE = 160
COMBAT_SUMMARY_SIZE = 32

PHILOX_GOLDEN_ZERO = (0x6627_E8D5, 0xE169_C58D, 0xBC57_AC4C, 0x9B00_DBD8)
PHILOX_GOLDEN_MAX = (0x408F_276D, 0x41C8_3B0E, 0xA20B_C7C6, 0x6D54_51FD)

_U32_MAX = 0xFFFF_FFFF
_PTX_PATH = Path(__file__).resolve().parent / "data" / "poe2_gpu_kernels.ptx"

_LAST_ERROR: str | None = None
_PTX_CACHE: bytes | None = None
_PTX_LOCK = threading.Lock()


class _CudaError(RuntimeError):
    """Internal CUDA Driver API error."""


class _AbiCallable:
    """Thin callable wrapper that accepts ctypes-style `.argtypes` / `.restype` metadata."""

    __slots__ = ("_fn", "argtypes", "restype")

    def __init__(self, fn: Callable[..., Any]) -> None:
        self._fn = fn
        self.argtypes: Any = None
        self.restype: Any = None

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._fn(*args, **kwargs)


def _as_addr(ptr: Any) -> int:
    if ptr is None:
        return 0
    if isinstance(ptr, int):
        return ptr
    if isinstance(ptr, c_void_p):
        return int(ptr.value or 0)
    try:
        val = ctypes.cast(ptr, c_void_p).value
        return int(val or 0)
    except Exception:
        return int(ctypes.addressof(ptr))


def _load_ptx_bytes() -> bytes:
    global _PTX_CACHE
    if _PTX_CACHE is not None:
        return _PTX_CACHE
    with _PTX_LOCK:
        if _PTX_CACHE is not None:
            return _PTX_CACHE
        raw = _PTX_PATH.read_bytes()
        if b"\x00" in raw:
            raise _CudaError(f"PTX file contains interior NUL byte: {_PTX_PATH}")
        _PTX_CACHE = raw
        return raw


def _format_device_info_json(info: dict[str, Any]) -> str:
    esc_name = str(info["name"]).replace("\\", "\\\\").replace('"', '\\"')
    l2_mib = float(info["l2_cache_bytes"]) / (1024.0 * 1024.0)
    return (
        f'{{"ordinal":{int(info["ordinal"])},'
        f'"name":"{esc_name}",'
        f'"compute_cap":"{int(info["compute_major"])}.{int(info["compute_minor"])}",'
        f'"sms":{int(info["multiprocessor_count"])},'
        f'"vram_mib":{int(info["total_mem_bytes"]) // (1024 * 1024)},'
        f'"clock_mhz":{int(info["clock_khz"]) // 1000},'
        f'"mem_clock_mhz":{int(info["memory_clock_khz"]) // 1000},'
        f'"bus_width_bits":{int(info["memory_bus_width_bits"])},'
        f'"l2_mib":{l2_mib:.2f},'
        f'"driver_version":{int(info["driver_version"])}}}'
    )


def _write_device_info_json(info: dict[str, Any], out_buf: Any, buf_len: int) -> int:
    addr = _as_addr(out_buf)
    blen = int(buf_len)
    if not addr or blen <= 0:
        return -2
    encoded = _format_device_info_json(info).encode("utf-8") + b"\x00"
    if len(encoded) > blen:
        return -2
    ctypes.memmove(addr, encoded, len(encoded))
    return 0


def _write_timings(out_kernel_ms: Any, out_total_ms: Any, kernel_ms: float, total_ms: float) -> None:
    kms_addr = _as_addr(out_kernel_ms)
    if kms_addr:
        c_float.from_address(kms_addr).value = float(kernel_ms)
    tms_addr = _as_addr(out_total_ms)
    if tms_addr:
        c_double.from_address(tms_addr).value = float(total_ms)


class _CudaDriverApi:
    """Minimal runtime wrapper around `nvcuda.dll` (Windows) / `libcuda.so.1` (Linux)."""

    def __init__(self, lib: Any, driver_name: str) -> None:
        self._lib = lib
        self.driver_name = driver_name
        self._bind()
        self.check("cuInit", int(self.cuInit(0)))

    @classmethod
    def load_and_init(cls) -> "_CudaDriverApi":
        if not _HAS_CTYPES:
            raise _CudaError("ctypes unavailable")
        if sys.platform == "win32":
            driver_name = "nvcuda.dll"
            try:
                lib = ctypes.WinDLL(driver_name)
            except OSError as exc:
                raise _CudaError(f"{driver_name} not found: {exc}") from exc
        elif sys.platform.startswith("linux"):
            driver_name = "libcuda.so.1"
            try:
                lib = ctypes.CDLL(driver_name)
            except OSError as exc:
                raise _CudaError(f"{driver_name} not found: {exc}") from exc
        else:
            raise _CudaError(f"CUDA driver unsupported on platform {sys.platform!r}")
        return cls(lib, driver_name)

    def _bind_sym(self, name: str, argtypes: list[Any], restype: Any = c_int) -> Any:
        try:
            fn = getattr(self._lib, name)
        except AttributeError as exc:
            raise _CudaError(f"missing CUDA Driver symbol {name}") from exc
        fn.argtypes = argtypes
        fn.restype = restype
        return fn

    def _bind(self) -> None:
        self.cuInit = self._bind_sym("cuInit", [c_uint])
        self.cuGetErrorString = self._bind_sym("cuGetErrorString", [c_int, POINTER(c_char_p)])
        self.cuDriverGetVersion = self._bind_sym("cuDriverGetVersion", [POINTER(c_int)])
        self.cuDeviceGetCount = self._bind_sym("cuDeviceGetCount", [POINTER(c_int)])
        self.cuDeviceGet = self._bind_sym("cuDeviceGet", [POINTER(c_int), c_int])
        self.cuDeviceGetName = self._bind_sym("cuDeviceGetName", [POINTER(c_char), c_int, c_int])
        self.cuDeviceGetAttribute = self._bind_sym("cuDeviceGetAttribute", [POINTER(c_int), c_int, c_int])
        self.cuDeviceTotalMem_v2 = self._bind_sym("cuDeviceTotalMem_v2", [POINTER(c_size_t), c_int])
        self.cuCtxCreate_v2 = self._bind_sym("cuCtxCreate_v2", [POINTER(c_void_p), c_uint, c_int])
        self.cuCtxDestroy_v2 = self._bind_sym("cuCtxDestroy_v2", [c_void_p])
        self.cuCtxSynchronize = self._bind_sym("cuCtxSynchronize", [])
        self.cuModuleLoadData = self._bind_sym("cuModuleLoadData", [POINTER(c_void_p), c_void_p])
        self.cuModuleLoadDataEx = self._bind_sym(
            "cuModuleLoadDataEx",
            [POINTER(c_void_p), c_void_p, c_uint, POINTER(c_int), POINTER(c_void_p)],
        )
        self.cuModuleUnload = self._bind_sym("cuModuleUnload", [c_void_p])
        self.cuModuleGetFunction = self._bind_sym(
            "cuModuleGetFunction",
            [POINTER(c_void_p), c_void_p, c_char_p],
        )
        self.cuMemAlloc_v2 = self._bind_sym("cuMemAlloc_v2", [POINTER(c_uint64), c_size_t])
        self.cuMemFree_v2 = self._bind_sym("cuMemFree_v2", [c_uint64])
        self.cuMemsetD8_v2 = self._bind_sym("cuMemsetD8_v2", [c_uint64, c_ubyte, c_size_t])
        self.cuMemcpyHtoD_v2 = self._bind_sym("cuMemcpyHtoD_v2", [c_uint64, c_void_p, c_size_t])
        self.cuMemcpyDtoH_v2 = self._bind_sym("cuMemcpyDtoH_v2", [c_void_p, c_uint64, c_size_t])
        self.cuLaunchKernel = self._bind_sym(
            "cuLaunchKernel",
            [
                c_void_p,
                c_uint,
                c_uint,
                c_uint,
                c_uint,
                c_uint,
                c_uint,
                c_uint,
                c_void_p,
                POINTER(c_void_p),
                POINTER(c_void_p),
            ],
        )
        self.cuEventCreate = self._bind_sym("cuEventCreate", [POINTER(c_void_p), c_uint])
        self.cuEventRecord = self._bind_sym("cuEventRecord", [c_void_p, c_void_p])
        self.cuEventSynchronize = self._bind_sym("cuEventSynchronize", [c_void_p])
        self.cuEventElapsedTime = self._bind_sym("cuEventElapsedTime", [POINTER(c_float), c_void_p, c_void_p])
        self.cuEventDestroy_v2 = self._bind_sym("cuEventDestroy_v2", [c_void_p])

    def err_string(self, code: int) -> str:
        msg_ptr = c_char_p()
        rc = int(self.cuGetErrorString(int(code), byref(msg_ptr)))
        if rc == CUDA_SUCCESS and msg_ptr.value:
            return msg_ptr.value.decode("utf-8", errors="replace")
        return f"unknown CUDA error {code}"

    def check(self, op: str, code: int) -> None:
        if code != CUDA_SUCCESS:
            raise _CudaError(f"CUDA {op} failed ({code}): {self.err_string(code)}")

    def device_count(self) -> int:
        count = c_int(0)
        self.check("cuDeviceGetCount", int(self.cuDeviceGetCount(byref(count))))
        return int(count.value)

    def query_device(self, ordinal: int) -> tuple[int, dict[str, Any]]:
        dev = c_int(0)
        self.check("cuDeviceGet", int(self.cuDeviceGet(byref(dev), int(ordinal))))
        name_buf = create_string_buffer(256)
        self.check("cuDeviceGetName", int(self.cuDeviceGetName(name_buf, len(name_buf), dev.value)))
        name = name_buf.value.decode("utf-8", errors="replace")

        def _attr(attr_id: int) -> int:
            v = c_int(0)
            self.check("cuDeviceGetAttribute", int(self.cuDeviceGetAttribute(byref(v), attr_id, dev.value)))
            return int(v.value)

        total_mem = c_size_t(0)
        self.check("cuDeviceTotalMem_v2", int(self.cuDeviceTotalMem_v2(byref(total_mem), dev.value)))
        driver_ver = c_int(0)
        self.check("cuDriverGetVersion", int(self.cuDriverGetVersion(byref(driver_ver))))

        info = {
            "ordinal": int(ordinal),
            "name": name,
            "compute_major": _attr(CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR),
            "compute_minor": _attr(CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR),
            "multiprocessor_count": _attr(CU_DEVICE_ATTRIBUTE_MULTIPROCESSOR_COUNT),
            "total_mem_bytes": int(total_mem.value),
            "clock_khz": _attr(CU_DEVICE_ATTRIBUTE_CLOCK_RATE),
            "memory_clock_khz": _attr(CU_DEVICE_ATTRIBUTE_MEMORY_CLOCK_RATE),
            "memory_bus_width_bits": _attr(CU_DEVICE_ATTRIBUTE_GLOBAL_MEMORY_BUS_WIDTH),
            "l2_cache_bytes": _attr(CU_DEVICE_ATTRIBUTE_L2_CACHE_SIZE),
            "warp_size": _attr(CU_DEVICE_ATTRIBUTE_WARP_SIZE),
            "max_threads_per_block": _attr(CU_DEVICE_ATTRIBUTE_MAX_THREADS_PER_BLOCK),
            "driver_version": int(driver_ver.value),
        }
        return int(dev.value), info


class _CudaSession:
    """Owned CUDA context + JIT-compiled PTX module matching `poe2_gpu::GpuSession`."""

    def __init__(self, api: _CudaDriverApi, ordinal: int, ptx_bytes: bytes) -> None:
        self.api = api
        self._ctx = c_void_p(None)
        self._module = c_void_p(None)
        self._closed = False

        count = api.device_count()
        if count <= 0:
            raise _CudaError("zero CUDA devices reported")
        if ordinal < 0 or ordinal >= count:
            raise _CudaError(f"device ordinal {ordinal} out of range (0..{count})")

        dev, info = api.query_device(ordinal)
        self.info = info

        ctx = c_void_p(None)
        api.check("cuCtxCreate_v2", int(api.cuCtxCreate_v2(byref(ctx), 0, dev)))
        self._ctx = ctx

        try:
            self._module = self._load_ptx_module(ptx_bytes)
            self._fn_philox = self._get_function(b"poe2_philox_selftest")
            self._fn_dag = self._get_function(b"poe2_dag_megabatch_fp32")
            self._fn_mc = self._get_function(b"poe2_mc_combat_fp32_philox")
        except Exception:
            self.close()
            raise

    def _load_ptx_module(self, ptx_bytes: bytes) -> c_void_p:
        ptx_buf = create_string_buffer(ptx_bytes)
        info_log = create_string_buffer(8192)
        err_log = create_string_buffer(16384)
        options = (c_int * 4)(
            CU_JIT_INFO_LOG_BUFFER,
            CU_JIT_INFO_LOG_BUFFER_SIZE_BYTES,
            CU_JIT_ERROR_LOG_BUFFER,
            CU_JIT_ERROR_LOG_BUFFER_SIZE_BYTES,
        )
        opt_vals = (c_void_p * 4)(
            ctypes.addressof(info_log),
            len(info_log),
            ctypes.addressof(err_log),
            len(err_log),
        )
        module = c_void_p(None)
        rc = int(
            self.api.cuModuleLoadDataEx(
                byref(module),
                ctypes.cast(ptx_buf, c_void_p),
                4,
                options,
                opt_vals,
            )
        )
        if rc != CUDA_SUCCESS:
            log = err_log.value.decode("utf-8", errors="replace")
            raise _CudaError(
                f"CUDA JIT module load failed ({rc}): {self.api.err_string(rc)}\nPTX log:\n{log}"
            )
        return module

    def _get_function(self, name: bytes) -> c_void_p:
        fn = c_void_p(None)
        self.api.check(
            "cuModuleGetFunction",
            int(self.api.cuModuleGetFunction(byref(fn), self._module, name)),
        )
        return fn

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._module.value:
            try:
                self.api.cuModuleUnload(self._module)
            finally:
                self._module = c_void_p(None)
        if self._ctx.value:
            try:
                self.api.cuCtxDestroy_v2(self._ctx)
            finally:
                self._ctx = c_void_p(None)

    def _alloc(self, nbytes: int) -> c_uint64:
        dptr = c_uint64(0)
        if nbytes > 0:
            self.api.check("cuMemAlloc_v2", int(self.api.cuMemAlloc_v2(byref(dptr), nbytes)))
        return dptr

    def _free(self, dptr: c_uint64 | None) -> None:
        if dptr is not None and dptr.value:
            self.api.cuMemFree_v2(dptr)
            dptr.value = 0

    def _create_event(self) -> c_void_p:
        ev = c_void_p(None)
        self.api.check("cuEventCreate", int(self.api.cuEventCreate(byref(ev), 0)))
        return ev

    def _destroy_event(self, ev: c_void_p | None) -> None:
        if ev is not None and ev.value:
            self.api.cuEventDestroy_v2(ev)
            ev.value = None

    def philox_selftest(
        self,
        ctrs: list[tuple[int, int, int, int]],
        keys: list[tuple[int, int]],
    ) -> list[tuple[int, int, int, int]]:
        n = len(ctrs)
        if n != len(keys):
            raise _CudaError("ctrs and keys length mismatch")
        if n == 0:
            return []

        h_ctr = (c_uint32 * (n * 4))(*(v for row in ctrs for v in row))
        h_key = (c_uint32 * (n * 2))(*(v for row in keys for v in row))
        h_out = (c_uint32 * (n * 4))()

        d_ctr: c_uint64 | None = None
        d_key: c_uint64 | None = None
        d_out: c_uint64 | None = None
        try:
            d_ctr = self._alloc(n * 16)
            d_key = self._alloc(n * 8)
            d_out = self._alloc(n * 16)
            self.api.check(
                "cuMemcpyHtoD_v2",
                int(self.api.cuMemcpyHtoD_v2(d_ctr, ctypes.cast(h_ctr, c_void_p), n * 16)),
            )
            self.api.check(
                "cuMemcpyHtoD_v2",
                int(self.api.cuMemcpyHtoD_v2(d_key, ctypes.cast(h_key, c_void_p), n * 8)),
            )

            p_ctr = c_uint64(d_ctr.value)
            p_key = c_uint64(d_key.value)
            p_out = c_uint64(d_out.value)
            p_n = c_uint32(n)
            params = (c_void_p * 4)(
                ctypes.addressof(p_ctr),
                ctypes.addressof(p_key),
                ctypes.addressof(p_out),
                ctypes.addressof(p_n),
            )
            block = 128
            grid = (n + block - 1) // block
            self.api.check(
                "cuLaunchKernel",
                int(self.api.cuLaunchKernel(self._fn_philox, grid, 1, 1, block, 1, 1, 0, None, params, None)),
            )
            self.api.check("cuCtxSynchronize", int(self.api.cuCtxSynchronize()))
            self.api.check(
                "cuMemcpyDtoH_v2",
                int(self.api.cuMemcpyDtoH_v2(ctypes.cast(h_out, c_void_p), d_out, n * 16)),
            )
            return [
                (int(h_out[i * 4]), int(h_out[i * 4 + 1]), int(h_out[i * 4 + 2]), int(h_out[i * 4 + 3]))
                for i in range(n)
            ]
        finally:
            self._free(d_out)
            self._free(d_key)
            self._free(d_ctr)

    def dag_megabatch_fp32(
        self,
        snap_addr: int,
        in_addr: int,
        out_addr: int,
        count: int,
    ) -> tuple[float, float]:
        if count == 0:
            return 0.0, 0.0
        if count < 0 or count > _U32_MAX:
            raise _CudaError("dag count out of u32 range")

        in_bytes = count * DAG_PARAM_COUNT * 4
        out_bytes = count * DAG_OUT_COUNT * 4

        d_snap: c_uint64 | None = None
        d_in: c_uint64 | None = None
        d_out: c_uint64 | None = None
        ev_start: c_void_p | None = None
        ev_stop: c_void_p | None = None
        try:
            d_snap = self._alloc(DAG_SNAPSHOT_SIZE)
            d_in = self._alloc(in_bytes)
            d_out = self._alloc(out_bytes)
            ev_start = self._create_event()
            ev_stop = self._create_event()

            t0 = time.perf_counter()
            self.api.check(
                "cuMemcpyHtoD_v2",
                int(self.api.cuMemcpyHtoD_v2(d_snap, c_void_p(snap_addr), DAG_SNAPSHOT_SIZE)),
            )
            self.api.check(
                "cuMemcpyHtoD_v2",
                int(self.api.cuMemcpyHtoD_v2(d_in, c_void_p(in_addr), in_bytes)),
            )

            p_snap = c_uint64(d_snap.value)
            p_in = c_uint64(d_in.value)
            p_out = c_uint64(d_out.value)
            p_count = c_uint32(count)
            p_stride = c_uint32(count)
            params = (c_void_p * 5)(
                ctypes.addressof(p_snap),
                ctypes.addressof(p_in),
                ctypes.addressof(p_out),
                ctypes.addressof(p_count),
                ctypes.addressof(p_stride),
            )
            block = 256
            grid = (count + block - 1) // block

            self.api.check("cuEventRecord", int(self.api.cuEventRecord(ev_start, None)))
            self.api.check(
                "cuLaunchKernel",
                int(self.api.cuLaunchKernel(self._fn_dag, grid, 1, 1, block, 1, 1, 0, None, params, None)),
            )
            self.api.check("cuEventRecord", int(self.api.cuEventRecord(ev_stop, None)))
            self.api.check("cuEventSynchronize", int(self.api.cuEventSynchronize(ev_stop)))
            kernel_ms = c_float(0.0)
            self.api.check(
                "cuEventElapsedTime",
                int(self.api.cuEventElapsedTime(byref(kernel_ms), ev_start, ev_stop)),
            )

            self.api.check(
                "cuMemcpyDtoH_v2",
                int(self.api.cuMemcpyDtoH_v2(c_void_p(out_addr), d_out, out_bytes)),
            )
            total_ms = (time.perf_counter() - t0) * 1000.0
            return float(kernel_ms.value), total_ms
        finally:
            self._destroy_event(ev_stop)
            self._destroy_event(ev_start)
            self._free(d_out)
            self._free(d_in)
            self._free(d_snap)

    def mc_combat_megabatch_fp32(
        self,
        builds_addr: int,
        out_addr: int,
        n_builds: int,
        n_trials: int,
        seed_lo: int,
        seed_hi: int,
    ) -> tuple[float, float]:
        if n_builds == 0 or n_trials == 0:
            return 0.0, 0.0
        if n_builds < 0 or n_builds > _U32_MAX or n_trials < 0 or n_trials > _U32_MAX:
            raise _CudaError("mc combat dimensions out of u32 range")

        builds_bytes = n_builds * COMBAT_BUILD_SIZE
        out_bytes = n_builds * COMBAT_SUMMARY_SIZE

        d_builds: c_uint64 | None = None
        d_out: c_uint64 | None = None
        ev_start: c_void_p | None = None
        ev_stop: c_void_p | None = None
        try:
            d_builds = self._alloc(builds_bytes)
            d_out = self._alloc(out_bytes)
            ev_start = self._create_event()
            ev_stop = self._create_event()

            t0 = time.perf_counter()
            self.api.check(
                "cuMemcpyHtoD_v2",
                int(self.api.cuMemcpyHtoD_v2(d_builds, c_void_p(builds_addr), builds_bytes)),
            )
            self.api.check("cuMemsetD8_v2", int(self.api.cuMemsetD8_v2(d_out, 0, out_bytes)))

            p_builds = c_uint64(d_builds.value)
            p_out = c_uint64(d_out.value)
            p_nb = c_uint32(n_builds)
            p_nt = c_uint32(n_trials)
            p_sl = c_uint32(int(seed_lo) & _U32_MAX)
            p_sh = c_uint32(int(seed_hi) & _U32_MAX)
            params = (c_void_p * 6)(
                ctypes.addressof(p_builds),
                ctypes.addressof(p_out),
                ctypes.addressof(p_nb),
                ctypes.addressof(p_nt),
                ctypes.addressof(p_sl),
                ctypes.addressof(p_sh),
            )
            block = 256
            grid_x = (n_trials + block - 1) // block
            grid_y = n_builds

            self.api.check("cuEventRecord", int(self.api.cuEventRecord(ev_start, None)))
            self.api.check(
                "cuLaunchKernel",
                int(self.api.cuLaunchKernel(self._fn_mc, grid_x, grid_y, 1, block, 1, 1, 0, None, params, None)),
            )
            self.api.check("cuEventRecord", int(self.api.cuEventRecord(ev_stop, None)))
            self.api.check("cuEventSynchronize", int(self.api.cuEventSynchronize(ev_stop)))
            kernel_ms = c_float(0.0)
            self.api.check(
                "cuEventElapsedTime",
                int(self.api.cuEventElapsedTime(byref(kernel_ms), ev_start, ev_stop)),
            )

            self.api.check(
                "cuMemcpyDtoH_v2",
                int(self.api.cuMemcpyDtoH_v2(c_void_p(out_addr), d_out, out_bytes)),
            )
            total_ms = (time.perf_counter() - t0) * 1000.0
            return float(kernel_ms.value), total_ms
        finally:
            self._destroy_event(ev_stop)
            self._destroy_event(ev_start)
            self._free(d_out)
            self._free(d_builds)


class PythonCudaPtxLib:
    """Duck-typed library matching `poe2_gpu`'s C-ABI symbols over pure-Python ctypes CUDA."""

    def __init__(self, api: _CudaDriverApi, ptx_bytes: bytes) -> None:
        self._api = api
        self._ptx_bytes = ptx_bytes
        self._lock = threading.Lock()
        self._next_handle = 1
        self._sessions: dict[int, _CudaSession] = {}
        self.driver_name = api.driver_name
        self.backend_label = f"python-ptx-fallback ({api.driver_name})"

        self.poe2_gpu_is_available = _AbiCallable(self._is_available)
        self.poe2_gpu_device_info = _AbiCallable(self._device_info)
        self.poe2_gpu_philox_selftest = _AbiCallable(self._philox_selftest)
        self.poe2_gpu_dag_megabatch_fp32 = _AbiCallable(self._dag_megabatch_fp32)
        self.poe2_gpu_mc_combat_megabatch_fp32 = _AbiCallable(self._mc_combat_megabatch_fp32)
        self.poe2_gpu_session_create = _AbiCallable(self._session_create)
        self.poe2_gpu_session_free = _AbiCallable(self._session_free)
        self.poe2_gpu_session_device_info = _AbiCallable(self._session_device_info)
        self.poe2_gpu_session_dag_megabatch_fp32 = _AbiCallable(self._session_dag_megabatch_fp32)
        self.poe2_gpu_session_mc_combat_megabatch_fp32 = _AbiCallable(
            self._session_mc_combat_megabatch_fp32
        )

    def _get_session(self, ptr: Any) -> _CudaSession | None:
        hid = _as_addr(ptr)
        if not hid:
            return None
        with self._lock:
            return self._sessions.get(hid)

    def _is_available(self) -> int:
        try:
            return 1 if self._api.device_count() > 0 else 0
        except Exception:
            return 0

    def _device_info(self, ordinal: int, out_buf: Any, buf_len: int) -> int:
        if not _as_addr(out_buf) or int(buf_len) <= 0:
            return -2
        try:
            _, info = self._api.query_device(int(ordinal))
        except Exception:
            return -1
        return _write_device_info_json(info, out_buf, int(buf_len))

    def _philox_selftest(self, ordinal: int) -> int:
        sess: _CudaSession | None = None
        try:
            sess = _CudaSession(self._api, int(ordinal), self._ptx_bytes)
            ctrs = [(0, 0, 0, 0), (_U32_MAX, _U32_MAX, _U32_MAX, _U32_MAX)]
            keys = [(0, 0), (_U32_MAX, _U32_MAX)]
            out = sess.philox_selftest(ctrs, keys)
            if len(out) == 2 and out[0] == PHILOX_GOLDEN_ZERO and out[1] == PHILOX_GOLDEN_MAX:
                return 0
            return 1
        except Exception:
            return -1
        finally:
            if sess is not None:
                sess.close()

    def _run_dag(
        self,
        sess: _CudaSession,
        snap_ptr: Any,
        in_soa_ptr: Any,
        out_soa_ptr: Any,
        count: int,
        out_kernel_ms: Any,
        out_total_ms: Any,
    ) -> int:
        snap_addr = _as_addr(snap_ptr)
        in_addr = _as_addr(in_soa_ptr)
        out_addr = _as_addr(out_soa_ptr)
        cnt = int(count)
        if not snap_addr or not in_addr or not out_addr or cnt < 0 or cnt > _U32_MAX:
            return -2
        try:
            kms, tms = sess.dag_megabatch_fp32(snap_addr, in_addr, out_addr, cnt)
            _write_timings(out_kernel_ms, out_total_ms, kms, tms)
            return 0
        except Exception:
            return -3

    def _run_mc(
        self,
        sess: _CudaSession,
        builds_ptr: Any,
        out_ptr: Any,
        n_builds: int,
        n_trials: int,
        seed_lo: int,
        seed_hi: int,
        out_kernel_ms: Any,
        out_total_ms: Any,
    ) -> int:
        builds_addr = _as_addr(builds_ptr)
        out_addr = _as_addr(out_ptr)
        nb = int(n_builds)
        nt = int(n_trials)
        if not builds_addr or not out_addr or nb < 0 or nb > _U32_MAX or nt < 0 or nt > _U32_MAX:
            return -2
        try:
            kms, tms = sess.mc_combat_megabatch_fp32(
                builds_addr,
                out_addr,
                nb,
                nt,
                int(seed_lo),
                int(seed_hi),
            )
            _write_timings(out_kernel_ms, out_total_ms, kms, tms)
            return 0
        except Exception:
            return -3

    def _dag_megabatch_fp32(
        self,
        ordinal: int,
        snap_ptr: Any,
        in_soa_ptr: Any,
        out_soa_ptr: Any,
        count: int,
        out_kernel_ms: Any,
        out_total_ms: Any,
    ) -> int:
        if not _as_addr(snap_ptr) or not _as_addr(in_soa_ptr) or not _as_addr(out_soa_ptr):
            return -2
        sess: _CudaSession | None = None
        try:
            sess = _CudaSession(self._api, int(ordinal), self._ptx_bytes)
        except Exception:
            return -1
        try:
            return self._run_dag(sess, snap_ptr, in_soa_ptr, out_soa_ptr, count, out_kernel_ms, out_total_ms)
        finally:
            sess.close()

    def _mc_combat_megabatch_fp32(
        self,
        ordinal: int,
        builds_ptr: Any,
        out_ptr: Any,
        n_builds: int,
        n_trials: int,
        seed_lo: int,
        seed_hi: int,
        out_kernel_ms: Any,
        out_total_ms: Any,
    ) -> int:
        if not _as_addr(builds_ptr) or not _as_addr(out_ptr):
            return -2
        sess: _CudaSession | None = None
        try:
            sess = _CudaSession(self._api, int(ordinal), self._ptx_bytes)
        except Exception:
            return -1
        try:
            return self._run_mc(
                sess,
                builds_ptr,
                out_ptr,
                n_builds,
                n_trials,
                seed_lo,
                seed_hi,
                out_kernel_ms,
                out_total_ms,
            )
        finally:
            sess.close()

    def _session_create(self) -> int:
        try:
            sess = _CudaSession(self._api, 0, self._ptx_bytes)
        except Exception:
            return 0
        with self._lock:
            hid = self._next_handle
            self._next_handle += 1
            self._sessions[hid] = sess
            return hid

    def _session_free(self, ptr: Any) -> None:
        hid = _as_addr(ptr)
        if not hid:
            return
        with self._lock:
            sess = self._sessions.pop(hid, None)
        if sess is not None:
            sess.close()

    def _session_device_info(self, ptr: Any, out_buf: Any, buf_len: int) -> int:
        sess = self._get_session(ptr)
        if sess is None:
            return -2
        return _write_device_info_json(sess.info, out_buf, int(buf_len))

    def _session_dag_megabatch_fp32(
        self,
        ptr: Any,
        snap_ptr: Any,
        in_soa_ptr: Any,
        out_soa_ptr: Any,
        count: int,
        out_kernel_ms: Any,
        out_total_ms: Any,
    ) -> int:
        sess = self._get_session(ptr)
        if sess is None:
            return -2
        return self._run_dag(sess, snap_ptr, in_soa_ptr, out_soa_ptr, count, out_kernel_ms, out_total_ms)

    def _session_mc_combat_megabatch_fp32(
        self,
        ptr: Any,
        builds_ptr: Any,
        out_ptr: Any,
        n_builds: int,
        n_trials: int,
        seed_lo: int,
        seed_hi: int,
        out_kernel_ms: Any,
        out_total_ms: Any,
    ) -> int:
        sess = self._get_session(ptr)
        if sess is None:
            return -2
        return self._run_mc(
            sess,
            builds_ptr,
            out_ptr,
            n_builds,
            n_trials,
            seed_lo,
            seed_hi,
            out_kernel_ms,
            out_total_ms,
        )


def last_error() -> str | None:
    """Return the most recent load failure message from `load_library()`, if any."""
    return _LAST_ERROR


def load_library() -> PythonCudaPtxLib | None:
    """Attempt to initialize the pure-Python ctypes CUDA Driver PTX backend."""
    global _LAST_ERROR
    if not _HAS_CTYPES:
        _LAST_ERROR = "ctypes unavailable"
        return None
    if not _PTX_PATH.is_file():
        _LAST_ERROR = f"PTX kernel file not found: {_PTX_PATH}"
        return None
    try:
        ptx_bytes = _load_ptx_bytes()
        api = _CudaDriverApi.load_and_init()
        _LAST_ERROR = None
        return PythonCudaPtxLib(api, ptx_bytes)
    except Exception as exc:
        _LAST_ERROR = str(exc)
        return None
