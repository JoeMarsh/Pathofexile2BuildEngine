"""Once-per-patch binary dumper CLI for `poe2_patch_data.bin` (`POE2PD01`).

Invokes standalone `lua/dump_patch_data.lua` inside PoB2 Preview's bundled LuaJIT
(zero modifications to `lua/engine_bridge.lua`), dumping all passive nodes, gems
(levels 1–35), uniques, base items, runes/soul cores, and standard rare affixes
using PoB2 Preview's own `ModParser.lua`, `Item.lua`, and `CalcActiveSkill.lua`.

Usage:
    python scripts/dump_patch_data.py [--pob-root DIR] [--out PATH]
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from poe2_engine.config import CACHE_DIR, POB_ROOT  # noqa: E402
from poe2_engine.pob_runtime import LUA_GLOBALSINDEX, PoBRuntimeError, find_luajit_library  # noqa: E402

LUA_DUMPER_PATH = ROOT / "lua" / "dump_patch_data.lua"
DEFAULT_OUT_PATH = CACHE_DIR / "poe2_patch_data.bin"


def _detect_pob_commit(pob_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(pob_root), "rev-parse", "--short=12", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        sha = proc.stdout.strip()
        if proc.returncode == 0 and sha:
            return f"pob2-preview-{sha}"
    except Exception:
        pass
    return "pob2-preview-local"


def dump_patch_data_bin(
    out_path: Path | str = DEFAULT_OUT_PATH,
    *,
    pob_root: Path | str | None = None,
    lua_script: Path | str = LUA_DUMPER_PATH,
) -> dict[str, Any]:
    """Run `lua/dump_patch_data.lua` against PoB2 Preview and emit `poe2_patch_data.bin`."""
    resolved_pob = Path(pob_root).resolve() if pob_root else Path(POB_ROOT).resolve()
    pob_src = resolved_pob / "src"
    pob_runtime = resolved_pob / "runtime"
    script_path = Path(lua_script).resolve()
    dest_path = Path(out_path).resolve()

    if not pob_src.is_dir():
        raise PoBRuntimeError(f"PoB2 Preview src directory not found: {pob_src}")
    if not script_path.is_file():
        raise FileNotFoundError(f"Lua dumper script not found: {script_path}")

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    commit_hint = _detect_pob_commit(resolved_pob)
    dll_path = find_luajit_library(pob_runtime)

    orig_cwd = os.getcwd()
    orig_lua_path = os.environ.get("LUA_PATH")
    orig_lua_cpath = os.environ.get("LUA_CPATH")
    dll_dir_handle = None
    L = None
    dll = None
    t0 = time.perf_counter()
    try:
        os.chdir(str(pob_src))
        if hasattr(os, "add_dll_directory") and sys.platform == "win32":
            dll_dir_handle = os.add_dll_directory(str(pob_runtime))
        if sys.platform == "win32":
            os.environ["LUA_PATH"] = "./?.lua;../runtime/lua/?.lua;../runtime/lua/?/init.lua;;"
            os.environ["LUA_CPATH"] = "../runtime/?.dll;;"
            dll = ctypes.CDLL(str(dll_path))
        else:
            compat = (script_path.parent / "compat").as_posix()
            os.environ["LUA_PATH"] = (
                f"./?.lua;../runtime/lua/?.lua;../runtime/lua/?/init.lua;;{compat}/?.lua"
            )
            os.environ["LUA_CPATH"] = ";;"
            dll = ctypes.CDLL(str(dll_path), mode=ctypes.RTLD_GLOBAL)

        dll.luaL_newstate.restype = ctypes.c_void_p
        dll.luaL_openlibs.argtypes = [ctypes.c_void_p]
        dll.lua_close.argtypes = [ctypes.c_void_p]
        dll.luaL_loadfile.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        dll.luaL_loadfile.restype = ctypes.c_int
        dll.lua_pcall.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        dll.lua_pcall.restype = ctypes.c_int
        dll.lua_getfield.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p]
        dll.lua_pushlstring.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
        dll.lua_tolstring.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_size_t)]
        dll.lua_tolstring.restype = ctypes.c_void_p
        dll.lua_settop.argtypes = [ctypes.c_void_p, ctypes.c_int]

        def _pop_str() -> str:
            ln = ctypes.c_size_t(0)
            ptr = dll.lua_tolstring(L, -1, ctypes.byref(ln))
            text = ctypes.string_at(ptr, ln.value).decode("utf-8", "replace") if ptr else ""
            dll.lua_settop(L, 0)
            return text

        L = dll.luaL_newstate()
        if not L:
            raise PoBRuntimeError("luaL_newstate failed")
        dll.luaL_openlibs(L)

        rc = dll.luaL_loadfile(L, str(script_path).encode("utf-8"))
        if rc != 0:
            raise PoBRuntimeError(f"Failed to load {script_path}: {_pop_str()}")
        rc = dll.lua_pcall(L, 0, 0, 0)
        if rc != 0:
            raise PoBRuntimeError(f"Failed to execute {script_path}: {_pop_str()}")

        dll.lua_settop(L, 0)
        dll.lua_getfield(L, LUA_GLOBALSINDEX, b"DUMP_PATCH_DATA")
        out_arg = str(dest_path).replace("\\", "/").encode("utf-8")
        hint_arg = commit_hint.encode("utf-8")
        dll.lua_pushlstring(L, out_arg, len(out_arg))
        dll.lua_pushlstring(L, hint_arg, len(hint_arg))
        rc = dll.lua_pcall(L, 2, 1, 0)
        raw_res = _pop_str()
        if rc != 0:
            raise PoBRuntimeError(f"DUMP_PATCH_DATA Lua error: {raw_res}")

        res = json.loads(raw_res)
        if not res.get("ok"):
            raise PoBRuntimeError(f"DUMP_PATCH_DATA failed: {res.get('error')}")
        res["wall_s"] = round(time.perf_counter() - t0, 3)
        res["pob_root"] = str(resolved_pob)
        return res
    finally:
        if L and dll is not None:
            try:
                dll.lua_close(L)
            except Exception:
                pass
        if dll_dir_handle is not None:
            try:
                dll_dir_handle.close()
            except Exception:
                pass
        os.chdir(orig_cwd)
        if orig_lua_path is None:
            os.environ.pop("LUA_PATH", None)
        else:
            os.environ["LUA_PATH"] = orig_lua_path
        if orig_lua_cpath is None:
            os.environ.pop("LUA_CPATH", None)
        else:
            os.environ["LUA_CPATH"] = orig_lua_cpath


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Dump PoB2 Preview patch data into compact binary `poe2_patch_data.bin` (`POE2PD01`)."
    )
    parser.add_argument(
        "--pob-root",
        type=Path,
        default=None,
        help="Path to PathOfBuilding-PoE2 checkout (defaults to POE2_POB_ROOT / config.POB_ROOT).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT_PATH,
        help=f"Output binary path (default: {DEFAULT_OUT_PATH}).",
    )
    args = parser.parse_args(argv)
    res = dump_patch_data_bin(args.out, pob_root=args.pob_root)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
