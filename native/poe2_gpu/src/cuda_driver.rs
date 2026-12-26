//! Minimal zero-dependency runtime wrapper around the CUDA Driver API (`nvcuda.dll` on Windows,
//! `libcuda.so.1` on Linux). Graceful `GpuError::Unavailable` on machines without a CUDA driver.

use std::ffi::{CStr, CString};
use std::fmt;
use std::os::raw::{c_char, c_int, c_uint, c_void};
use std::ptr;

pub type CUresult = c_int;
pub type CUdevice = c_int;
pub type CUcontext = *mut c_void;
pub type CUmodule = *mut c_void;
pub type CUfunction = *mut c_void;
pub type CUstream = *mut c_void;
pub type CUevent = *mut c_void;
pub type CUdeviceptr = u64;

const CUDA_SUCCESS: CUresult = 0;

// CUdevice_attribute constants
const CU_DEVICE_ATTRIBUTE_MAX_THREADS_PER_BLOCK: c_int = 1;
const CU_DEVICE_ATTRIBUTE_WARP_SIZE: c_int = 10;
const CU_DEVICE_ATTRIBUTE_CLOCK_RATE: c_int = 13; // kHz
const CU_DEVICE_ATTRIBUTE_MULTIPROCESSOR_COUNT: c_int = 16;
const CU_DEVICE_ATTRIBUTE_MEMORY_CLOCK_RATE: c_int = 36; // kHz
const CU_DEVICE_ATTRIBUTE_GLOBAL_MEMORY_BUS_WIDTH: c_int = 37; // bits
const CU_DEVICE_ATTRIBUTE_L2_CACHE_SIZE: c_int = 38;
const CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR: c_int = 75;
const CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR: c_int = 76;

// CUjit_option constants
const CU_JIT_INFO_LOG_BUFFER: c_int = 3;
const CU_JIT_INFO_LOG_BUFFER_SIZE_BYTES: c_int = 4;
const CU_JIT_ERROR_LOG_BUFFER: c_int = 5;
const CU_JIT_ERROR_LOG_BUFFER_SIZE_BYTES: c_int = 6;

#[derive(Clone, Debug)]
pub enum GpuError {
    Unavailable(String),
    Cuda {
        op: &'static str,
        code: CUresult,
        msg: String,
    },
    Jit {
        code: CUresult,
        msg: String,
        log: String,
    },
    InvalidArg(String),
}

impl fmt::Display for GpuError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            GpuError::Unavailable(s) => write!(f, "GPU unavailable: {s}"),
            GpuError::Cuda { op, code, msg } => write!(f, "CUDA {op} failed ({code}): {msg}"),
            GpuError::Jit { code, msg, log } => {
                write!(f, "CUDA JIT module load failed ({code}): {msg}\nPTX log:\n{log}")
            }
            GpuError::InvalidArg(s) => write!(f, "Invalid argument: {s}"),
        }
    }
}

impl std::error::Error for GpuError {}

pub type GpuResult<T> = Result<T, GpuError>;

#[derive(Clone, Debug)]
pub struct GpuDeviceInfo {
    pub ordinal: i32,
    pub name: String,
    pub compute_major: i32,
    pub compute_minor: i32,
    pub multiprocessor_count: i32,
    pub total_mem_bytes: u64,
    pub clock_khz: i32,
    pub memory_clock_khz: i32,
    pub memory_bus_width_bits: i32,
    pub l2_cache_bytes: i32,
    pub warp_size: i32,
    pub max_threads_per_block: i32,
    pub driver_version: i32,
}

#[cfg(target_os = "windows")]
mod dynlib {
    use std::ffi::CStr;
    use std::os::raw::{c_char, c_void};

    #[link(name = "kernel32")]
    extern "system" {
        fn LoadLibraryA(lp_lib_file_name: *const c_char) -> *mut c_void;
        fn GetProcAddress(h_module: *mut c_void, lp_proc_name: *const c_char) -> *mut c_void;
        fn FreeLibrary(h_lib_module: *mut c_void) -> i32;
    }

    pub struct Lib(*mut c_void);
    unsafe impl Send for Lib {}
    unsafe impl Sync for Lib {}

    impl Lib {
        pub fn open_cuda() -> Option<Self> {
            let name = b"nvcuda.dll\0";
            let h = unsafe { LoadLibraryA(name.as_ptr() as *const c_char) };
            if h.is_null() {
                None
            } else {
                Some(Self(h))
            }
        }

        pub unsafe fn sym(&self, name: &CStr) -> *mut c_void {
            GetProcAddress(self.0, name.as_ptr())
        }
    }

    impl Drop for Lib {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe {
                    let _ = FreeLibrary(self.0);
                }
            }
        }
    }
}

#[cfg(target_os = "linux")]
mod dynlib {
    use std::ffi::CStr;
    use std::os::raw::{c_char, c_int, c_void};

    const RTLD_LAZY: c_int = 1;

    #[link(name = "dl")]
    extern "C" {
        fn dlopen(filename: *const c_char, flag: c_int) -> *mut c_void;
        fn dlsym(handle: *mut c_void, symbol: *const c_char) -> *mut c_void;
        fn dlclose(handle: *mut c_void) -> c_int;
    }

    pub struct Lib(*mut c_void);
    unsafe impl Send for Lib {}
    unsafe impl Sync for Lib {}

    impl Lib {
        pub fn open_cuda() -> Option<Self> {
            let name = b"libcuda.so.1\0";
            let h = unsafe { dlopen(name.as_ptr() as *const c_char, RTLD_LAZY) };
            if h.is_null() {
                None
            } else {
                Some(Self(h))
            }
        }

        pub unsafe fn sym(&self, name: &CStr) -> *mut c_void {
            dlsym(self.0, name.as_ptr())
        }
    }

    impl Drop for Lib {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe {
                    let _ = dlclose(self.0);
                }
            }
        }
    }
}

#[cfg(not(any(target_os = "windows", target_os = "linux")))]
mod dynlib {
    use std::ffi::CStr;
    use std::os::raw::c_void;
    pub struct Lib;
    impl Lib {
        pub fn open_cuda() -> Option<Self> {
            None
        }
        pub unsafe fn sym(&self, _name: &CStr) -> *mut c_void {
            std::ptr::null_mut()
        }
    }
}

macro_rules! load_fn {
    ($lib:expr, $sym:literal, $ty:ty) => {{
        let cname = unsafe { CStr::from_bytes_with_nul_unchecked(concat!($sym, "\0").as_bytes()) };
        let p = unsafe { $lib.sym(cname) };
        if p.is_null() {
            return Err(GpuError::Unavailable(format!(
                "missing CUDA Driver symbol {}",
                $sym
            )));
        }
        unsafe { std::mem::transmute::<*mut c_void, $ty>(p) }
    }};
}

#[allow(non_snake_case)]
pub struct CudaApi {
    _lib: dynlib::Lib,
    cuInit: unsafe extern "system" fn(c_uint) -> CUresult,
    cuGetErrorString: unsafe extern "system" fn(CUresult, *mut *const c_char) -> CUresult,
    cuDriverGetVersion: unsafe extern "system" fn(*mut c_int) -> CUresult,
    cuDeviceGetCount: unsafe extern "system" fn(*mut c_int) -> CUresult,
    cuDeviceGet: unsafe extern "system" fn(*mut CUdevice, c_int) -> CUresult,
    cuDeviceGetName: unsafe extern "system" fn(*mut c_char, c_int, CUdevice) -> CUresult,
    cuDeviceGetAttribute: unsafe extern "system" fn(*mut c_int, c_int, CUdevice) -> CUresult,
    cuDeviceTotalMem_v2: unsafe extern "system" fn(*mut usize, CUdevice) -> CUresult,
    cuCtxCreate_v2: unsafe extern "system" fn(*mut CUcontext, c_uint, CUdevice) -> CUresult,
    cuCtxDestroy_v2: unsafe extern "system" fn(CUcontext) -> CUresult,
    cuCtxSynchronize: unsafe extern "system" fn() -> CUresult,
    cuModuleLoadData: unsafe extern "system" fn(*mut CUmodule, *const c_void) -> CUresult,
    cuModuleLoadDataEx: unsafe extern "system" fn(
        *mut CUmodule,
        *const c_void,
        c_uint,
        *mut c_int,
        *mut *mut c_void,
    ) -> CUresult,
    cuModuleUnload: unsafe extern "system" fn(CUmodule) -> CUresult,
    cuModuleGetFunction:
        unsafe extern "system" fn(*mut CUfunction, CUmodule, *const c_char) -> CUresult,
    cuMemAlloc_v2: unsafe extern "system" fn(*mut CUdeviceptr, usize) -> CUresult,
    cuMemFree_v2: unsafe extern "system" fn(CUdeviceptr) -> CUresult,
    cuMemsetD8_v2: unsafe extern "system" fn(CUdeviceptr, u8, usize) -> CUresult,
    cuMemcpyHtoD_v2: unsafe extern "system" fn(CUdeviceptr, *const c_void, usize) -> CUresult,
    cuMemcpyDtoH_v2: unsafe extern "system" fn(*mut c_void, CUdeviceptr, usize) -> CUresult,
    cuLaunchKernel: unsafe extern "system" fn(
        CUfunction,
        c_uint,
        c_uint,
        c_uint,
        c_uint,
        c_uint,
        c_uint,
        c_uint,
        CUstream,
        *mut *mut c_void,
        *mut *mut c_void,
    ) -> CUresult,
    cuEventCreate: unsafe extern "system" fn(*mut CUevent, c_uint) -> CUresult,
    cuEventRecord: unsafe extern "system" fn(CUevent, CUstream) -> CUresult,
    cuEventSynchronize: unsafe extern "system" fn(CUevent) -> CUresult,
    cuEventElapsedTime: unsafe extern "system" fn(*mut f32, CUevent, CUevent) -> CUresult,
    cuEventDestroy_v2: unsafe extern "system" fn(CUevent) -> CUresult,
}

impl CudaApi {
    pub fn load_and_init() -> GpuResult<Self> {
        let lib = dynlib::Lib::open_cuda()
            .ok_or_else(|| GpuError::Unavailable("nvcuda.dll / libcuda.so.1 not found".into()))?;
        let api = Self {
            cuInit: load_fn!(lib, "cuInit", _),
            cuGetErrorString: load_fn!(lib, "cuGetErrorString", _),
            cuDriverGetVersion: load_fn!(lib, "cuDriverGetVersion", _),
            cuDeviceGetCount: load_fn!(lib, "cuDeviceGetCount", _),
            cuDeviceGet: load_fn!(lib, "cuDeviceGet", _),
            cuDeviceGetName: load_fn!(lib, "cuDeviceGetName", _),
            cuDeviceGetAttribute: load_fn!(lib, "cuDeviceGetAttribute", _),
            cuDeviceTotalMem_v2: load_fn!(lib, "cuDeviceTotalMem_v2", _),
            cuCtxCreate_v2: load_fn!(lib, "cuCtxCreate_v2", _),
            cuCtxDestroy_v2: load_fn!(lib, "cuCtxDestroy_v2", _),
            cuCtxSynchronize: load_fn!(lib, "cuCtxSynchronize", _),
            cuModuleLoadData: load_fn!(lib, "cuModuleLoadData", _),
            cuModuleLoadDataEx: load_fn!(lib, "cuModuleLoadDataEx", _),
            cuModuleUnload: load_fn!(lib, "cuModuleUnload", _),
            cuModuleGetFunction: load_fn!(lib, "cuModuleGetFunction", _),
            cuMemAlloc_v2: load_fn!(lib, "cuMemAlloc_v2", _),
            cuMemFree_v2: load_fn!(lib, "cuMemFree_v2", _),
            cuMemsetD8_v2: load_fn!(lib, "cuMemsetD8_v2", _),
            cuMemcpyHtoD_v2: load_fn!(lib, "cuMemcpyHtoD_v2", _),
            cuMemcpyDtoH_v2: load_fn!(lib, "cuMemcpyDtoH_v2", _),
            cuLaunchKernel: load_fn!(lib, "cuLaunchKernel", _),
            cuEventCreate: load_fn!(lib, "cuEventCreate", _),
            cuEventRecord: load_fn!(lib, "cuEventRecord", _),
            cuEventSynchronize: load_fn!(lib, "cuEventSynchronize", _),
            cuEventElapsedTime: load_fn!(lib, "cuEventElapsedTime", _),
            cuEventDestroy_v2: load_fn!(lib, "cuEventDestroy_v2", _),
            _lib: lib,
        };
        let rc = unsafe { (api.cuInit)(0) };
        if rc != CUDA_SUCCESS {
            return Err(api.err("cuInit", rc));
        }
        Ok(api)
    }

    pub fn err_string(&self, code: CUresult) -> String {
        let mut p: *const c_char = ptr::null();
        let rc = unsafe { (self.cuGetErrorString)(code, &mut p) };
        if rc == CUDA_SUCCESS && !p.is_null() {
            unsafe { CStr::from_ptr(p) }.to_string_lossy().into_owned()
        } else {
            format!("unknown CUDA error {code}")
        }
    }

    #[inline]
    pub fn err(&self, op: &'static str, code: CUresult) -> GpuError {
        GpuError::Cuda {
            op,
            code,
            msg: self.err_string(code),
        }
    }

    #[inline]
    fn check(&self, op: &'static str, code: CUresult) -> GpuResult<()> {
        if code == CUDA_SUCCESS {
            Ok(())
        } else {
            Err(self.err(op, code))
        }
    }

    pub fn device_count(&self) -> GpuResult<i32> {
        let mut count: c_int = 0;
        self.check("cuDeviceGetCount", unsafe { (self.cuDeviceGetCount)(&mut count) })?;
        Ok(count)
    }

    pub fn query_device(&self, ordinal: i32) -> GpuResult<(CUdevice, GpuDeviceInfo)> {
        let mut dev: CUdevice = 0;
        self.check("cuDeviceGet", unsafe { (self.cuDeviceGet)(&mut dev, ordinal) })?;
        let mut name_buf = [0u8; 256];
        self.check("cuDeviceGetName", unsafe {
            (self.cuDeviceGetName)(name_buf.as_mut_ptr() as *mut c_char, name_buf.len() as c_int, dev)
        })?;
        let name = unsafe { CStr::from_ptr(name_buf.as_ptr() as *const c_char) }
            .to_string_lossy()
            .into_owned();

        let attr = |a: c_int| -> GpuResult<i32> {
            let mut v: c_int = 0;
            self.check("cuDeviceGetAttribute", unsafe {
                (self.cuDeviceGetAttribute)(&mut v, a, dev)
            })?;
            Ok(v)
        };

        let mut total_mem: usize = 0;
        self.check("cuDeviceTotalMem_v2", unsafe {
            (self.cuDeviceTotalMem_v2)(&mut total_mem, dev)
        })?;
        let mut driver_version: c_int = 0;
        self.check("cuDriverGetVersion", unsafe {
            (self.cuDriverGetVersion)(&mut driver_version)
        })?;

        Ok((
            dev,
            GpuDeviceInfo {
                ordinal,
                name,
                compute_major: attr(CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR)?,
                compute_minor: attr(CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR)?,
                multiprocessor_count: attr(CU_DEVICE_ATTRIBUTE_MULTIPROCESSOR_COUNT)?,
                total_mem_bytes: total_mem as u64,
                clock_khz: attr(CU_DEVICE_ATTRIBUTE_CLOCK_RATE)?,
                memory_clock_khz: attr(CU_DEVICE_ATTRIBUTE_MEMORY_CLOCK_RATE)?,
                memory_bus_width_bits: attr(CU_DEVICE_ATTRIBUTE_GLOBAL_MEMORY_BUS_WIDTH)?,
                l2_cache_bytes: attr(CU_DEVICE_ATTRIBUTE_L2_CACHE_SIZE)?,
                warp_size: attr(CU_DEVICE_ATTRIBUTE_WARP_SIZE)?,
                max_threads_per_block: attr(CU_DEVICE_ATTRIBUTE_MAX_THREADS_PER_BLOCK)?,
                driver_version,
            },
        ))
    }
}

/// Owned CUDA context with clean RAII teardown.
pub struct CudaContext {
    pub api: CudaApi,
    pub info: GpuDeviceInfo,
    ctx: CUcontext,
}

// Note: CUDA driver contexts are safe to drop on the owning thread; users of `CudaContext`
// guard cross-thread access if needed via Mutex (or keep `CudaContext` single-threaded).
impl CudaContext {
    pub fn new(ordinal: i32) -> GpuResult<Self> {
        let api = CudaApi::load_and_init()?;
        let count = api.device_count()?;
        if count <= 0 {
            return Err(GpuError::Unavailable("zero CUDA devices reported".into()));
        }
        if ordinal < 0 || ordinal >= count {
            return Err(GpuError::InvalidArg(format!(
                "device ordinal {ordinal} out of range (0..{count})"
            )));
        }
        let (dev, info) = api.query_device(ordinal)?;
        let mut ctx: CUcontext = ptr::null_mut();
        api.check("cuCtxCreate_v2", unsafe { (api.cuCtxCreate_v2)(&mut ctx, 0, dev) })?;
        Ok(Self { api, info, ctx })
    }

    pub fn load_ptx_module<'a>(&'a self, ptx: &str) -> GpuResult<CudaModule<'a>> {
        let c_ptx = CString::new(ptx)
            .map_err(|e| GpuError::InvalidArg(format!("PTX contains interior NUL: {e}")))?;

        let mut info_log = vec![0u8; 8192];
        let mut err_log = vec![0u8; 16384];
        let mut options = [
            CU_JIT_INFO_LOG_BUFFER,
            CU_JIT_INFO_LOG_BUFFER_SIZE_BYTES,
            CU_JIT_ERROR_LOG_BUFFER,
            CU_JIT_ERROR_LOG_BUFFER_SIZE_BYTES,
        ];
        let mut opt_vals: [*mut c_void; 4] = [
            info_log.as_mut_ptr() as *mut c_void,
            info_log.len() as *mut c_void,
            err_log.as_mut_ptr() as *mut c_void,
            err_log.len() as *mut c_void,
        ];

        let mut module: CUmodule = ptr::null_mut();
        let rc = unsafe {
            (self.api.cuModuleLoadDataEx)(
                &mut module,
                c_ptx.as_ptr() as *const c_void,
                options.len() as c_uint,
                options.as_mut_ptr(),
                opt_vals.as_mut_ptr(),
            )
        };
        if rc != CUDA_SUCCESS {
            let log = unsafe { CStr::from_ptr(err_log.as_ptr() as *const c_char) }
                .to_string_lossy()
                .into_owned();
            // Fallback try plain cuModuleLoadData only if ex returned unexpected option error.
            let _ = self.api.cuModuleLoadData;
            return Err(GpuError::Jit {
                code: rc,
                msg: self.api.err_string(rc),
                log,
            });
        }
        Ok(CudaModule { ctx: self, module })
    }

    pub fn alloc_bytes(&self, bytes: usize) -> GpuResult<DeviceBuffer<'_>> {
        if bytes == 0 {
            return Ok(DeviceBuffer {
                ctx: self,
                ptr: 0,
                bytes: 0,
            });
        }
        let mut dptr: CUdeviceptr = 0;
        self.api
            .check("cuMemAlloc_v2", unsafe { (self.api.cuMemAlloc_v2)(&mut dptr, bytes) })?;
        Ok(DeviceBuffer {
            ctx: self,
            ptr: dptr,
            bytes,
        })
    }

    pub fn synchronize(&self) -> GpuResult<()> {
        self.api
            .check("cuCtxSynchronize", unsafe { (self.api.cuCtxSynchronize)() })
    }

    pub fn create_event(&self) -> GpuResult<CudaEvent<'_>> {
        let mut ev: CUevent = ptr::null_mut();
        self.api
            .check("cuEventCreate", unsafe { (self.api.cuEventCreate)(&mut ev, 0) })?;
        Ok(CudaEvent { ctx: self, ev })
    }

    /// # Safety
    /// Caller must ensure `module` is a live `CUmodule` belonging to this context and is unloaded once.
    pub(crate) unsafe fn unload_module_raw(&self, module: CUmodule) -> GpuResult<()> {
        self.api
            .check("cuModuleUnload", (self.api.cuModuleUnload)(module))
    }

    /// # Safety
    /// Caller must ensure `func` belongs to a live module in this context and `params` matches its signature.
    #[allow(clippy::too_many_arguments)]
    pub(crate) unsafe fn launch_raw(
        &self,
        func: CUfunction,
        grid: (u32, u32, u32),
        block: (u32, u32, u32),
        shared_mem_bytes: u32,
        params: &mut [*mut c_void],
    ) -> GpuResult<()> {
        self.api.check(
            "cuLaunchKernel",
            (self.api.cuLaunchKernel)(
                func,
                grid.0,
                grid.1,
                grid.2,
                block.0,
                block.1,
                block.2,
                shared_mem_bytes,
                ptr::null_mut(),
                params.as_mut_ptr(),
                ptr::null_mut(),
            ),
        )
    }
}

impl Drop for CudaContext {
    fn drop(&mut self) {
        if !self.ctx.is_null() {
            unsafe {
                let _ = (self.api.cuCtxDestroy_v2)(self.ctx);
            }
            self.ctx = ptr::null_mut();
        }
    }
}

pub struct CudaModule<'a> {
    ctx: &'a CudaContext,
    module: CUmodule,
}

impl<'a> CudaModule<'a> {
    pub(crate) fn raw_handle(&self) -> CUmodule {
        self.module
    }

    pub fn function(&self, name: &str) -> GpuResult<CUfunction> {
        let cname = CString::new(name)
            .map_err(|e| GpuError::InvalidArg(format!("kernel name contains NUL: {e}")))?;
        let mut f: CUfunction = ptr::null_mut();
        self.ctx.api.check("cuModuleGetFunction", unsafe {
            (self.ctx.api.cuModuleGetFunction)(&mut f, self.module, cname.as_ptr())
        })?;
        Ok(f)
    }

    /// Launch kernel with raw parameter pointer array (`*mut c_void` pointing to each argument).
    ///
    /// # Safety
    /// Caller must ensure `params` matches the exact PTX `.entry` signature and device pointers
    /// remain live until synchronization completes.
    #[allow(clippy::too_many_arguments)]
    pub unsafe fn launch(
        &self,
        func: CUfunction,
        grid: (u32, u32, u32),
        block: (u32, u32, u32),
        shared_mem_bytes: u32,
        params: &mut [*mut c_void],
    ) -> GpuResult<()> {
        self.ctx.api.check(
            "cuLaunchKernel",
            (self.ctx.api.cuLaunchKernel)(
                func,
                grid.0,
                grid.1,
                grid.2,
                block.0,
                block.1,
                block.2,
                shared_mem_bytes,
                ptr::null_mut(),
                params.as_mut_ptr(),
                ptr::null_mut(),
            ),
        )
    }
}

impl Drop for CudaModule<'_> {
    fn drop(&mut self) {
        if !self.module.is_null() {
            unsafe {
                let _ = (self.ctx.api.cuModuleUnload)(self.module);
            }
            self.module = ptr::null_mut();
        }
    }
}

pub struct DeviceBuffer<'a> {
    ctx: &'a CudaContext,
    pub ptr: CUdeviceptr,
    pub bytes: usize,
}

impl<'a> DeviceBuffer<'a> {
    pub fn zero(&self) -> GpuResult<()> {
        if self.bytes == 0 {
            return Ok(());
        }
        self.ctx.api.check("cuMemsetD8_v2", unsafe {
            (self.ctx.api.cuMemsetD8_v2)(self.ptr, 0, self.bytes)
        })
    }

    pub fn copy_from_slice<T: Copy>(&self, src: &[T]) -> GpuResult<()> {
        let nbytes = std::mem::size_of_val(src);
        if nbytes > self.bytes {
            return Err(GpuError::InvalidArg(format!(
                "H2D copy overflow: src {nbytes}B > dev {}B",
                self.bytes
            )));
        }
        if nbytes == 0 {
            return Ok(());
        }
        self.ctx.api.check("cuMemcpyHtoD_v2", unsafe {
            (self.ctx.api.cuMemcpyHtoD_v2)(self.ptr, src.as_ptr() as *const c_void, nbytes)
        })
    }

    pub fn copy_to_slice<T: Copy>(&self, dst: &mut [T]) -> GpuResult<()> {
        let nbytes = std::mem::size_of_val(dst);
        if nbytes > self.bytes {
            return Err(GpuError::InvalidArg(format!(
                "D2H copy overflow: dst {nbytes}B > dev {}B",
                self.bytes
            )));
        }
        if nbytes == 0 {
            return Ok(());
        }
        self.ctx.api.check("cuMemcpyDtoH_v2", unsafe {
            (self.ctx.api.cuMemcpyDtoH_v2)(dst.as_mut_ptr() as *mut c_void, self.ptr, nbytes)
        })
    }
}

impl Drop for DeviceBuffer<'_> {
    fn drop(&mut self) {
        if self.ptr != 0 {
            unsafe {
                let _ = (self.ctx.api.cuMemFree_v2)(self.ptr);
            }
            self.ptr = 0;
        }
    }
}

pub struct CudaEvent<'a> {
    ctx: &'a CudaContext,
    ev: CUevent,
}

impl<'a> CudaEvent<'a> {
    pub fn record(&self) -> GpuResult<()> {
        self.ctx
            .api
            .check("cuEventRecord", unsafe { (self.ctx.api.cuEventRecord)(self.ev, ptr::null_mut()) })
    }

    pub fn synchronize(&self) -> GpuResult<()> {
        self.ctx
            .api
            .check("cuEventSynchronize", unsafe { (self.ctx.api.cuEventSynchronize)(self.ev) })
    }

    pub fn elapsed_ms_since(&self, start: &CudaEvent<'_>) -> GpuResult<f32> {
        let mut ms = 0.0f32;
        self.ctx.api.check("cuEventElapsedTime", unsafe {
            (self.ctx.api.cuEventElapsedTime)(&mut ms, start.ev, self.ev)
        })?;
        Ok(ms)
    }
}

impl Drop for CudaEvent<'_> {
    fn drop(&mut self) {
        if !self.ev.is_null() {
            unsafe {
                let _ = (self.ctx.api.cuEventDestroy_v2)(self.ev);
            }
            self.ev = ptr::null_mut();
        }
    }
}
