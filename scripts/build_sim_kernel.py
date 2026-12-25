"""Build the native C simulation kernel (`_sim_kernel.dll` / `.so` / `.dylib`).

Usage:
    python scripts/build_sim_kernel.py [--check]

Compiles `src/poe2_engine/_sim_kernel.c` with strict IEEE-754 rounding
(no FMA contraction) so results match CPython `sim.py` bit-for-bit:
  - Windows: MSVC `cl.exe /O2 /fp:precise /LD /MD` (auto-discovers VS 2022/2019 `vcvars64.bat`)
  - Linux/macOS: `cc` / `gcc` / `clang` with `-O3 -ffp-contract=off -shared -fPIC`
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = ROOT / "src" / "poe2_engine"
SRC_FILE = PKG_DIR / "_sim_kernel.c"


def output_library_path() -> Path:
    if sys.platform == "win32":
        return PKG_DIR / "_sim_kernel.dll"
    if sys.platform == "darwin":
        return PKG_DIR / "_sim_kernel.dylib"
    return PKG_DIR / "_sim_kernel.so"


def _find_vcvars64() -> Path | None:
    env_vc = os.environ.get("VCVARS64_BAT")
    if env_vc and Path(env_vc).is_file():
        return Path(env_vc)

    # Check vswhere first when installed.
    vswhere = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / (
        r"Microsoft Visual Studio\Installer\vswhere.exe"
    )
    if vswhere.is_file():
        try:
            res = subprocess.run(
                [
                    str(vswhere),
                    "-latest",
                    "-products", "*",
                    "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                    "-property", "installationPath",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            install = res.stdout.strip()
            if install:
                cand = Path(install) / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
                if cand.is_file():
                    return cand
        except OSError:
            pass

    for root in (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
    ):
        for year in ("2022", "2019"):
            for edition in ("Community", "Professional", "Enterprise", "BuildTools"):
                cand = root / "Microsoft Visual Studio" / year / edition / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
                if cand.is_file():
                    return cand
    return None


def _build_windows(out_dll: Path) -> None:
    if not SRC_FILE.is_file():
        raise FileNotFoundError(f"Missing C kernel source: {SRC_FILE}")

    with tempfile.TemporaryDirectory(prefix="poe2_sim_kernel_") as tmp:
        tmp_dir = Path(tmp)
        obj_file = tmp_dir / "_sim_kernel.obj"
        tmp_dll = tmp_dir / "_sim_kernel.dll"
        tmp_lib = tmp_dir / "_sim_kernel.lib"

        cl_flags = [
            "cl.exe",
            "/nologo",
            "/O2",
            "/fp:precise",
            "/W3",
            "/LD",
            "/MD",
            f"/Fo{obj_file}",
            f"/Fe{tmp_dll}",
            str(SRC_FILE),
            "/link",
            f"/IMPLIB:{tmp_lib}",
        ]

        if shutil.which("cl.exe") and os.environ.get("INCLUDE") and os.environ.get("LIB"):
            proc = subprocess.run(cl_flags, cwd=str(tmp_dir), capture_output=True, text=True)
        else:
            vcvars = _find_vcvars64()
            if vcvars is None:
                raise RuntimeError(
                    "Could not locate MSVC vcvars64.bat. Install Visual Studio Build Tools "
                    "or set VCVARS64_BAT to its path."
                )
            build_bat = tmp_dir / "_build_kernel.cmd"
            cl_line = " ".join(f'"{a}"' if " " in a else a for a in cl_flags)
            build_bat.write_text(
                f'@echo off\r\ncall "{vcvars}" >nul\r\nif errorlevel 1 exit /b %errorlevel%\r\n{cl_line}\r\n',
                encoding="ascii",
            )
            proc = subprocess.run(
                ["cmd.exe", "/d", "/c", str(build_bat)],
                cwd=str(tmp_dir),
                capture_output=True,
                text=True,
            )

        if proc.stdout.strip():
            print(proc.stdout.strip())
        if proc.stderr.strip():
            print(proc.stderr.strip(), file=sys.stderr)
        if proc.returncode != 0:
            raise RuntimeError(f"MSVC build failed with exit code {proc.returncode}")

        shutil.copy2(tmp_dll, out_dll)


def _build_posix(out_lib: Path) -> None:
    if not SRC_FILE.is_file():
        raise FileNotFoundError(f"Missing C kernel source: {SRC_FILE}")
    cc = os.environ.get("CC") or shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if not cc:
        raise RuntimeError("No C compiler (cc/gcc/clang) found in PATH.")

    cmd = [
        cc,
        "-O3",
        "-ffp-contract=off",
        "-fPIC",
        "-shared",
        "-Wall",
        "-Wextra",
        "-o",
        str(out_lib),
        str(SRC_FILE),
        "-lm",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.stdout.strip():
        print(proc.stdout.strip())
    if proc.stderr.strip():
        print(proc.stderr.strip(), file=sys.stderr)
    if proc.returncode != 0:
        raise RuntimeError(f"C compiler failed with exit code {proc.returncode}")


def build_kernel() -> Path:
    out_lib = output_library_path()
    if sys.platform == "win32":
        _build_windows(out_lib)
    else:
        _build_posix(out_lib)
    print(f"Built native sim kernel: {out_lib} ({out_lib.stat().st_size:,} bytes)")
    return out_lib


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the native C simulation kernel.")
    parser.add_argument("--check", action="store_true", help="Import sim_native and verify ABI after building.")
    args = parser.parse_args(argv)

    build_kernel()
    if args.check:
        src_dir = str(ROOT / "src")
        if src_dir not in sys.path:
            sys.path.insert(0, src_dir)
        from poe2_engine import sim_native

        if not sim_native.is_available():
            raise RuntimeError("sim_native reported unavailable after build")
        print(f"Verified sim_native ABI v{sim_native.abi_version()} at {sim_native.LIB_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
