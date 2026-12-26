"""Cross-platform builder for the optional `poe2_accel` Rust native accelerator.

Builds `poe2_accel_ffi` (`cdylib`) from `native/poe2_accel/` WITHOUT
`-C target-cpu=native` so the resulting binary stays portable across machines.
Runtime CPUID dispatch inside the library selects AVX-512F, AVX2+FMA, or scalar
kernels automatically.

Usage:
    python scripts/build_native_accel.py [--debug] [--gpu] [--out-dir DIR]
                                         [--jobs N] [--no-copy]
    python scripts/build_native_accel.py --check-wasm [--jobs N]
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ACCEL_WORKSPACE = ROOT / "native" / "poe2_accel"
GPU_CRATE_DIR = ROOT / "native" / "poe2_gpu"
DEFAULT_OUT_DIR = ROOT / "src" / "poe2_engine"

WASM_CORE_CRATES = (
    "poe2_graph",
    "poe2_sim",
    "poe2_moddb",
    "poe2_calcs",
    "poe2_search",
    "poe2_patchdata",
)


def platform_lib_name(base: str) -> str:
    """Return the Cargo cdylib filename for the current platform."""
    if sys.platform == "win32":
        return f"{base}.dll"
    if sys.platform == "darwin":
        return f"lib{base}.dylib"
    return f"lib{base}.so"


def sha256_file(path: Path) -> str:
    """Compute the lowercase hex SHA-256 checksum of `path`."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _format_size(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes:,} bytes ({num_bytes / (1024 * 1024):.2f} MiB)"
    if num_bytes >= 1024:
        return f"{num_bytes:,} bytes ({num_bytes / 1024:.1f} KiB)"
    return f"{num_bytes:,} bytes"


def _report_artifact(label: str, path: Path) -> str:
    size = path.stat().st_size
    checksum = sha256_file(path)
    print(f"{label}: {path}")
    print(f"  Size:   {_format_size(size)}")
    print(f"  SHA256: {checksum}")
    return checksum


def _require_cargo() -> str:
    cargo = shutil.which("cargo")
    if cargo is None:
        raise RuntimeError(
            "Could not find `cargo` on PATH. Install Rust via https://rustup.rs/ and retry."
        )
    return cargo


def _run_cargo(cmd: list[str], cwd: Path) -> None:
    print(f"+ {' '.join(cmd)}  (cwd={cwd})", flush=True)
    proc = subprocess.run(cmd, cwd=str(cwd), check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed with exit code {proc.returncode}: {' '.join(cmd)}")


def _atomic_copy(src: Path, dst_dir: Path, filename: str) -> Path:
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / filename
    fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=str(dst_dir))
    tmp_path = Path(tmp_name)
    try:
        os.close(fd)
        shutil.copy2(src, tmp_path)
        os.replace(tmp_path, dst)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return dst


def check_wasm(cargo: str, jobs: int) -> None:
    """Verify the `#![no_std]` core crates check cleanly for `wasm32-unknown-unknown`."""
    if not ACCEL_WORKSPACE.is_dir():
        raise FileNotFoundError(f"Missing Rust workspace: {ACCEL_WORKSPACE}")
    cmd = [
        cargo,
        "check",
        "--target",
        "wasm32-unknown-unknown",
        "--no-default-features",
        "-j",
        str(jobs),
    ]
    for crate in WASM_CORE_CRATES:
        cmd.extend(["-p", crate])
    _run_cargo(cmd, ACCEL_WORKSPACE)
    print(
        f"WASM check passed for {len(WASM_CORE_CRATES)} crates: {', '.join(WASM_CORE_CRATES)}"
    )


def build_native_accel(
    cargo: str,
    *,
    debug: bool,
    jobs: int,
    out_dir: Path,
    no_copy: bool,
) -> Path:
    """Build portable `poe2_accel_ffi` cdylib (no `-C target-cpu=native`)."""
    if not ACCEL_WORKSPACE.is_dir():
        raise FileNotFoundError(f"Missing Rust workspace: {ACCEL_WORKSPACE}")
    cmd = [cargo, "build"]
    if not debug:
        cmd.append("--release")
    cmd.extend(["-j", str(jobs), "-p", "poe2_accel_ffi"])
    _run_cargo(cmd, ACCEL_WORKSPACE)

    profile = "debug" if debug else "release"
    lib_name = platform_lib_name("poe2_accel")
    built_path = ACCEL_WORKSPACE / "target" / profile / lib_name
    if not built_path.is_file():
        raise FileNotFoundError(f"Expected built library not found: {built_path}")

    if no_copy:
        _report_artifact("Built poe2_accel (not copied)", built_path)
        return built_path

    copied_path = _atomic_copy(built_path, out_dir, lib_name)
    _report_artifact("Installed poe2_accel", copied_path)
    return copied_path


def build_gpu_accel(
    cargo: str,
    *,
    debug: bool,
    jobs: int,
    out_dir: Path,
    no_copy: bool,
) -> Path:
    """Build optional `poe2_gpu` CUDA PTX backend and install it into `out_dir`."""
    if not GPU_CRATE_DIR.is_dir():
        raise FileNotFoundError(f"Missing GPU crate directory: {GPU_CRATE_DIR}")
    cmd = [cargo, "build"]
    if not debug:
        cmd.append("--release")
    cmd.extend(["-j", str(jobs)])
    _run_cargo(cmd, GPU_CRATE_DIR)

    profile = "debug" if debug else "release"
    lib_name = platform_lib_name("poe2_gpu")
    built_path = GPU_CRATE_DIR / "target" / profile / lib_name
    if not built_path.is_file():
        raise FileNotFoundError(f"Expected built GPU library not found: {built_path}")

    if no_copy:
        _report_artifact("Built poe2_gpu (not copied)", built_path)
        return built_path

    copied_path = _atomic_copy(built_path, out_dir, lib_name)
    _report_artifact("Installed poe2_gpu", copied_path)
    return copied_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    default_jobs = max(1, min(16, os.cpu_count() or 4))
    parser = argparse.ArgumentParser(
        description=(
            "Build the optional portable poe2_accel Rust native library "
            "(omits -C target-cpu=native for cross-machine compatibility)."
        )
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Build with Cargo debug profile instead of --release.",
    )
    parser.add_argument(
        "--gpu",
        action="store_true",
        help="Also build optional native/poe2_gpu/ and copy it into --out-dir (unless --no-copy).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"Destination directory for the copied poe2_accel library (default: {DEFAULT_OUT_DIR}).",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=default_jobs,
        help=f"Number of parallel Cargo build jobs (default: {default_jobs}).",
    )
    parser.add_argument(
        "--check-wasm",
        action="store_true",
        help=(
            "Run `cargo check --target wasm32-unknown-unknown --no-default-features` "
            "on core crates and exit without building or copying native libraries."
        ),
    )
    parser.add_argument(
        "--no-copy",
        action="store_true",
        help="Build poe2_accel_ffi in place without copying into --out-dir.",
    )
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be >= 1")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        cargo = _require_cargo()
        if args.check_wasm:
            check_wasm(cargo, args.jobs)
            return 0
        if "target-cpu=native" in os.environ.get("RUSTFLAGS", ""):
            print(
                "Warning: RUSTFLAGS contains target-cpu=native; "
                "the output binary may not be portable to older CPUs.",
                file=sys.stderr,
            )
        build_native_accel(
            cargo,
            debug=args.debug,
            jobs=args.jobs,
            out_dir=args.out_dir.resolve(),
            no_copy=args.no_copy,
        )
        if args.gpu:
            build_gpu_accel(
                cargo,
                debug=args.debug,
                jobs=args.jobs,
                out_dir=args.out_dir.resolve(),
                no_copy=args.no_copy,
            )
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
