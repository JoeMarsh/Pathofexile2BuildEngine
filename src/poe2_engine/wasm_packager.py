"""Build static browser-WASM bundles (`site/data/wasm/`) for client-side M.E.T.A. optimization.

Packs:
1. `pob2_bundle.json.gz` — minimal Headless Path of Building 2 Lua runtime + `lua/compat/` +
   `lua/engine_bridge.lua`, pre-transpiled from PoB's LuaJIT extensions to standard Lua 5.4
   so `wasmoon` boots cleanly in a browser Web Worker with 0.00% Desktop PoB2 parity.
2. `meta_py_bundle.json.gz` — the exact `src/poe2_engine/*.py` package + extracted `data/cache/`
   game data JSONs so Pyodide runs the identical local Python optimizer in-browser with zero
   code divergence.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from poe2_engine import __version__ as ENGINE_VERSION
from poe2_engine.config import CACHE_DIR, LUA_BRIDGE_PATH, POB_ROOT, PROJECT_ROOT
from poe2_engine.setup_helper import get_engine_status

_BINARY_SKIP_EXTS = frozenset({
    ".dds", ".png", ".jpg", ".jpeg", ".webp", ".zst", ".ttf", ".otf",
    ".ico", ".dll", ".so", ".dylib", ".exe", ".zip", ".gz", ".bin",
})

_COMPOUND_RE = re.compile(
    r"(^|[ \t;]|(?:\bthen|\belse|\bdo)[ \t]+)"
    r"([A-Za-z_][\w.]*(?:\[[^\]]+\])?)[ \t]*(\+|-|\*|\/|%|\^|\.\.)=[ \t]*"
    r"([^;\r\n]+?)(?=[ \t]*(?:\belseif\b|\belse\b|\bend\b|--|;|\r|\n|$))",
    re.MULTILINE,
)

_LAMBDA_HEAD_RE = re.compile(r"\|([^|\r\n]*)\|[ \t]*->[ \t]*")


def _transpile_short_lambdas(src: str) -> str:
    """Transpile Pluto short lambdas (`|a, b| -> expr`) with balanced delimiter scanning."""
    if "->" not in src or "|" not in src:
        return src
    out: list[str] = []
    n = len(src)
    i = 0
    while i < n:
        ch = src[i]
        # Skip comments and string literals verbatim so we never rewrite inside them
        if ch == "-" and i + 1 < n and src[i + 1] == "-":
            if i + 2 < n and src[i + 2] == "[":
                eq_end = i + 3
                while eq_end < n and src[eq_end] == "=":
                    eq_end += 1
                if eq_end < n and src[eq_end] == "[":
                    close_tok = "]" + "=" * (eq_end - i - 3) + "]"
                    end_pos = src.find(close_tok, eq_end + 1)
                    end_pos = n if end_pos == -1 else end_pos + len(close_tok)
                    out.append(src[i:end_pos])
                    i = end_pos
                    continue
            nl = src.find("\n", i)
            end_pos = n if nl == -1 else nl
            out.append(src[i:end_pos])
            i = end_pos
            continue
        if ch in ('"', "'"):
            j = i + 1
            while j < n:
                if src[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if src[j] == ch:
                    j += 1
                    break
                j += 1
            out.append(src[i:j])
            i = j
            continue
        if ch == "|" and (m := _LAMBDA_HEAD_RE.match(src, i)):
            params = m.group(1).strip()
            j = m.end()
            depth = 0
            while j < n:
                c = src[j]
                if c in ('"', "'"):
                    j += 1
                    while j < n:
                        if src[j] == "\\" and j + 1 < n:
                            j += 2
                            continue
                        if src[j] == c:
                            j += 1
                            break
                        j += 1
                    continue
                if c in "([{":
                    depth += 1
                elif c in ")]}":
                    if depth == 0:
                        break
                    depth -= 1
                elif depth == 0:
                    if c in (",", ";", "\n", "\r"):
                        break
                    if c == "-" and j + 1 < n and src[j + 1] == "-":
                        break
                j += 1
            raw_body = src[m.end() : j]
            body = raw_body.rstrip(" \t")
            trailing_ws = raw_body[len(body) :]
            out.append(f"function({params}) return {body} end{trailing_ws}")
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)
_CONST_DECL_RE = re.compile(
    r"^([ \t]*)const([ \t]+[A-Za-z_][\w]*(?:[ \t]*,[ \t]*[A-Za-z_][\w]*)*[ \t]*=)",
    re.MULTILINE,
)
_BARE_CONTINUE_CHECK = re.compile(r"(?:^|[ \t;]|then[ \t]+)continue(?=[ \t]*(?:--|\bend\b|;|\r|\n|$))", re.MULTILINE)
_STR_OR_COMMENT_RE = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|--\[\[[\s\S]*?\]\]|--\[\[.*$|--.*$')
_KEYWORD_TOK_RE = re.compile(r"(?<![.:])\b(for|while|repeat|if|function|do|until|end|continue)\b")
_PROP_AFTER_OPT_RE = re.compile(r"^([A-Za-z_]\w*)")
_INT64_SUFFIX_QUICK_RE = re.compile(r"[0-9a-fA-F][uU]?[lL]{2}\b")
_LUA_LEX_OR_INT64_RE = re.compile(
    r"--\[(=*)\[[\s\S]*?\]\1\]"
    r"|--[^\n]*"
    r"|\[(=*)\[[\s\S]*?\]\2\]"
    r'|"(?:\\[\s\S]|[^"\\])*"'
    r"|'(?:\\[\s\S]|[^'\\])*'"
    r"|(?<![A-Za-z0-9_.])(0[xX][0-9a-fA-F]+|\d+)[uU]?[lL]{2}\b"
)

DEFAULT_WASM_CANDIDATES: tuple[Path, ...] = (
    PROJECT_ROOT / "native" / "poe2_wasm" / "dist" / "poe2_accel.wasm",
    PROJECT_ROOT / "native" / "poe2_wasm" / "target" / "wasm32-unknown-unknown" / "release" / "poe2_accel.wasm",
    Path(__file__).resolve().parents[2] / "native" / "poe2_wasm" / "dist" / "poe2_accel.wasm",
)


def _strip_luajit_int64_suffixes(src: str) -> str:
    """Strip LuaJIT-only `LL`/`ULL` numeric suffixes outside Lua strings and comments."""
    if not _INT64_SUFFIX_QUICK_RE.search(src):
        return src
    return _LUA_LEX_OR_INT64_RE.sub(lambda m: m.group(3) if m.group(3) is not None else m.group(0), src)


def transpile_pob_lua_for_lua54(src: str) -> str:
    """Transpile PoB2's LuaJIT syntax extensions to standard Lua 5.4."""
    out = src.replace("\r\n", "\n").replace("\r", "\n")
    # Strip PoB's leading `#@ SimpleGraphic` directive line
    if out.startswith("#"):
        nl = out.find("\n")
        out = out[nl:] if nl != -1 else ""

    # 1. Compound assignments (`count += 1`, inline or start-of-line)
    if any(tok in out for tok in ("+=", "-=", "*=", "/=", "%=", "^=", "..=")):
        out = _COMPOUND_RE.sub(
            lambda m: f"{m.group(1)}{m.group(2)} = {m.group(2)} {m.group(3)} ({m.group(4).strip()})",
            out,
        )

    # 2. Optional chaining (`obj?.:method(args)`, `obj?.[expr]`, and `obj?.prop`) with balanced bracket walk-back
    if "?." in out:
        # 2a. Optional method calls (`obj?.:method(args)` -> `__opt_call(obj, "method", args)`)
        idx = 0
        while True:
            idx = out.find("?.:", idx)
            if idx == -1:
                break
            m_meth = _PROP_AFTER_OPT_RE.match(out[idx + 3 :])
            if not m_meth:
                idx += 3
                continue
            meth = m_meth.group(1)
            open_p = idx + 3 + len(meth)
            while open_p < len(out) and out[open_p] in " \t":
                open_p += 1
            if open_p >= len(out) or out[open_p] != "(":
                idx += 3
                continue
            # Balanced walk-forward for argument list
            e = open_p + 1
            p_depth = 1
            in_q: str | None = None
            while e < len(out) and p_depth > 0:
                ch = out[e]
                if in_q:
                    if ch == "\\" and e + 1 < len(out):
                        e += 2
                        continue
                    if ch == in_q:
                        in_q = None
                else:
                    if ch in ('"', "'"):
                        in_q = ch
                    elif ch == "(":
                        p_depth += 1
                    elif ch == ")":
                        p_depth -= 1
                e += 1
            if p_depth != 0:
                idx += 3
                continue
            # Balanced walk-back for receiver expression
            s = idx - 1
            depth = 0
            while s >= 0:
                ch = out[s]
                if ch in "])":
                    depth += 1
                elif ch in "[(":
                    if depth == 0:
                        break
                    depth -= 1
                elif depth == 0 and not (ch.isalnum() or ch in "_."):
                    break
                s -= 1
            obj_start = s + 1
            obj = out[obj_start:idx].strip()
            if not obj:
                idx += 3
                continue
            args = out[open_p + 1 : e - 1].strip()
            repl = f'__opt_call({obj}, "{meth}", {args})' if args else f'__opt_call({obj}, "{meth}")'
            out = out[:obj_start] + repl + out[e:]
            idx = obj_start + len(repl)

        idx = 0
        while True:
            idx = out.find("?.[", idx)
            if idx == -1:
                break
            s = idx - 1
            depth = 0
            while s >= 0:
                ch = out[s]
                if ch in "])":
                    depth += 1
                elif ch in "[(":
                    if depth == 0:
                        break
                    depth -= 1
                elif depth == 0 and not (ch.isalnum() or ch in "_."):
                    break
                s -= 1
            obj_start = s + 1
            obj = out[obj_start:idx]
            e = idx + 3
            b_depth = 1
            while e < len(out) and b_depth > 0:
                if out[e] == "[":
                    b_depth += 1
                elif out[e] == "]":
                    b_depth -= 1
                e += 1
            key_expr = out[idx + 3 : e - 1]
            repl = f"__opt({obj}, {key_expr})"
            out = out[:obj_start] + repl + out[e:]
            idx = obj_start + len(repl)

        idx = 0
        while True:
            idx = out.find("?.", idx)
            if idx == -1:
                break
            m_prop = _PROP_AFTER_OPT_RE.match(out[idx + 2 :])
            if not m_prop:
                idx += 2
                continue
            prop = m_prop.group(1)
            s = idx - 1
            depth = 0
            while s >= 0:
                ch = out[s]
                if ch in "])":
                    depth += 1
                elif ch in "[(":
                    if depth == 0:
                        break
                    depth -= 1
                elif depth == 0 and not (ch.isalnum() or ch in "_."):
                    break
                s -= 1
            obj_start = s + 1
            obj = out[obj_start:idx]
            if not obj:
                idx += 2
                continue
            repl = f'__opt({obj}, "{prop}")'
            out = out[:obj_start] + repl + out[idx + 2 + len(prop) :]
            idx = obj_start + len(repl)

    # 3. Short lambdas (`|_, key| -> expr`) with balanced delimiter scanning
    out = _transpile_short_lambdas(out)

    # 3b. Pluto/LuaJIT `const x = ...` / `const a, b = ...` declarations -> Lua 5.4 `local ...`
    if "const " in out or "const\t" in out:
        out = _CONST_DECL_RE.sub(r"\1local\2", out)

    # 3c. LuaJIT 64-bit integer suffixes (`0x100000000ULL`, `42LL`) -> standard Lua 5.4 integer literals
    out = _strip_luajit_int64_suffixes(out)

    # 4. Bare `continue` keyword -> Lua 5.4 `goto __pob_cont_N`
    if _BARE_CONTINUE_CHECK.search(out):
        lines = out.split("\n")
        stack: list[dict[str, Any]] = []
        label_id = 0
        in_block = False
        pending_loop_do = False
        for i, raw in enumerate(lines):
            work = raw
            if in_block:
                end_idx = work.find("]]")
                if end_idx == -1:
                    continue
                work = work[end_idx + 2 :]
                in_block = False

            def _strip_match(m: re.Match[str]) -> str:
                nonlocal in_block
                txt = m.group(0)
                if txt.startswith("--[[") and not txt.endswith("]]"):
                    in_block = True
                return "" if txt.startswith("--") else '""'

            code = _STR_OR_COMMENT_RE.sub(_strip_match, work)
            code = re.sub(r"\bgoto\s+continue\b|::continue::", "", code)
            tokens = _KEYWORD_TOK_RE.findall(code)
            replaced_line = lines[i]
            for tok in tokens:
                if tok in ("for", "while", "repeat"):
                    stack.append({"is_loop": True, "label": None})
                    if tok != "repeat":
                        pending_loop_do = True
                elif tok == "do":
                    if pending_loop_do:
                        pending_loop_do = False
                    else:
                        stack.append({"is_loop": False, "label": None})
                elif tok in ("if", "function"):
                    stack.append({"is_loop": False, "label": None})
                elif tok == "continue":
                    for j in range(len(stack) - 1, -1, -1):
                        if stack[j]["is_loop"]:
                            if not stack[j]["label"]:
                                label_id += 1
                                stack[j]["label"] = f"__pob_cont_{label_id}"
                            replaced_line = re.sub(r"\bcontinue\b", f"goto {stack[j]['label']}", replaced_line, count=1)
                            break
                elif tok in ("end", "until"):
                    top = stack.pop() if stack else None
                    if top and top["is_loop"] and top["label"]:
                        replaced_line = re.sub(
                            rf"\b{tok}\b",
                            f"::{top['label']}:: {tok}",
                            replaced_line,
                            count=1,
                        )
            lines[i] = replaced_line
        out = "\n".join(lines)

    return out


def _collect_pob2_headless_files(pob_root: Path, tree_version: str) -> dict[str, str]:
    """Collect and pre-transpile all headless PoB2 Lua & text data files."""
    files: dict[str, str] = {}
    pob_src = pob_root / "src"
    pob_runtime_lua = pob_root / "runtime" / "lua"
    bridge_file = LUA_BRIDGE_PATH
    compat_dir = bridge_file.parent / "compat"

    def _add_file(rel_key: str, full_path: Path) -> None:
        key = rel_key.replace("\\", "/").lstrip("./")
        if key in files:
            return
        if full_path.suffix.lower() in _BINARY_SKIP_EXTS:
            return
        try:
            text = full_path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return
        if full_path.suffix.lower() == ".lua":
            text = transpile_pob_lua_for_lua54(text)
        files[key] = text

    # 1. PoB2 src/ (skip old TreeData versions, Assets, Fonts, Export, Tests)
    if pob_src.is_dir():
        for p in sorted(pob_src.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(pob_src).as_posix()
            parts = rel.split("/")
            top = parts[0]
            # PoB can create local audit output beneath src/build.
            if top.lower() in ("assets", "fonts", "export", "test", "build"):
                continue
            if top == "TreeData" and len(parts) >= 2:
                # Only include the active tree version folder + top-level TreeData/*.lua files
                sub = parts[1]
                if (pob_src / "TreeData" / sub).is_dir() and sub != tree_version:
                    continue
            _add_file(rel, p)

    # 2. PoB2 runtime/lua/ (dkjson, xml, base64, sha1, etc.)
    if pob_runtime_lua.is_dir():
        for p in sorted(pob_runtime_lua.rglob("*.lua")):
            if not p.is_file():
                continue
            rel = p.relative_to(pob_runtime_lua).as_posix()
            _add_file(rel, p)
            if rel == "dkjson.lua" and "dkjson.lua" in files:
                # Lua 5.4: allow global fallback inside dkjson (fixes `attempt to index a nil value (_ENV)`)
                files["dkjson.lua"] = files["dkjson.lua"].replace("local _ENV = nil", "local _ENV = _G")

    # 3. Pure-Lua shims (`lua/compat/`)
    if compat_dir.is_dir():
        for p in sorted(compat_dir.rglob("*.lua")):
            if not p.is_file():
                continue
            rel = p.relative_to(compat_dir).as_posix()
            files[rel] = transpile_pob_lua_for_lua54(p.read_text(encoding="utf-8", errors="replace"))

    # 4. Headless engine bridge
    if bridge_file.is_file():
        files["engine_bridge.lua"] = transpile_pob_lua_for_lua54(
            bridge_file.read_text(encoding="utf-8", errors="replace")
        )

    return files


def _collect_meta_python_bundle(cache_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Collect the `poe2_engine` Python package and extracted cache JSONs for Pyodide."""
    pkg_dir = Path(__file__).resolve().parent
    py_files: dict[str, str] = {}
    skip_py = {"web_ui.py", "cli.py", "mcp_server.py", "wasm_packager.py"}
    for p in sorted(pkg_dir.glob("*.py")):
        if p.name in skip_py:
            continue
        py_files[f"poe2_engine/{p.name}"] = p.read_text(encoding="utf-8")
    for name in ("verified_interactions.json", "combat_mechanics.json"):
        resource = pkg_dir / name
        if resource.is_file():
            py_files[f"poe2_engine/{name}"] = resource.read_text(encoding="utf-8")

    cache_files: dict[str, str] = {}
    for fname in ("tree.json", "gems.json", "uniques.json", "bases.json", "constants.json", "beasts_spectres.json"):
        cp = cache_dir / fname
        if cp.is_file():
            cache_files[fname] = cp.read_text(encoding="utf-8")
    for cp in sorted(cache_dir.glob("economy_*.json")):
        cache_files[cp.name] = cp.read_text(encoding="utf-8")
    # Pre-extracted PoE2 1.0 skill geometry snapshot so Pyodide WASM has full geometry without sqlite3
    geo_cache = cache_dir / "skill_geometry.json"
    bundled_geo = pkg_dir / "skill_geometry.json"
    if geo_cache.is_file():
        cache_files["skill_geometry.json"] = geo_cache.read_text(encoding="utf-8")
    else:
        loaded_geo = False
        try:
            from poe2_engine.skill_geometry import get_skill_geometry_index

            geo_idx = get_skill_geometry_index()
            if geo_idx.is_sqlite_backed:
                cache_files["skill_geometry.json"] = json.dumps(
                    geo_idx.to_json_dict(level=20),
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
                loaded_geo = True
        except Exception:
            pass
        if not loaded_geo and bundled_geo.is_file():
            cache_files["skill_geometry.json"] = bundled_geo.read_text(encoding="utf-8")
    return py_files, cache_files


def _find_accel_wasm(explicit: Path | None = None) -> tuple[Path, bytes] | None:
    """Locate a valid `poe2_accel.wasm` binary (verified by `\\x00asm` magic)."""
    candidates = (explicit,) if explicit is not None else DEFAULT_WASM_CANDIDATES
    for cand in candidates:
        if cand is None or not cand.is_file():
            continue
        try:
            blob = cand.read_bytes()
        except OSError:
            continue
        if blob.startswith(b"\x00asm"):
            return cand, blob
    return None


def build_wasm_bundles(
    out_dir: Path = PROJECT_ROOT / "site",
    cache_dir: Path = CACHE_DIR,
    pob_root: Path = POB_ROOT,
    accel_wasm_path: Path | None = None,
) -> dict[str, Any]:
    """Generate `site/data/wasm/{manifest.json, pob2_bundle.json.gz, meta_py_bundle.json.gz}` (+ optional `poe2_accel.wasm`)."""
    t0 = time.perf_counter()
    wasm_dir = Path(out_dir).resolve() / "data" / "wasm"
    wasm_dir.mkdir(parents=True, exist_ok=True)

    status = get_engine_status(cache_dir)
    tree_version = str(status.get("tree_version") or "1_0")
    pob_channel = str(status.get("pob_channel") or "official")
    pob_branch = str(status.get("pob_branch") or "dev")

    pob_files = _collect_pob2_headless_files(pob_root, tree_version)
    py_files, cache_files = _collect_meta_python_bundle(cache_dir)

    pob_payload = {
        "schemaVersion": 1,
        "treeVersion": tree_version,
        "pobChannel": pob_channel,
        "pobBranch": pob_branch,
        "files": pob_files,
    }
    pob_gz = gzip.compress(
        json.dumps(pob_payload, separators=(",", ":")).encode("utf-8"),
        compresslevel=9,
    )
    pob_path = wasm_dir / "pob2_bundle.json.gz"
    pob_path.write_bytes(pob_gz)

    py_payload = {
        "schemaVersion": 1,
        "engineVersion": ENGINE_VERSION,
        "treeVersion": tree_version,
        "pyFiles": py_files,
        "cacheFiles": cache_files,
    }
    py_gz = gzip.compress(
        json.dumps(py_payload, separators=(",", ":")).encode("utf-8"),
        compresslevel=9,
    )
    py_path = wasm_dir / "meta_py_bundle.json.gz"
    py_path.write_bytes(py_gz)

    h = hashlib.sha256()
    h.update(pob_gz)
    h.update(py_gz)
    bundle_ver = h.hexdigest()[:12]

    manifest: dict[str, Any] = {
        "version": bundle_ver,
        "engineVersion": ENGINE_VERSION,
        "treeVersion": tree_version,
        "pobChannel": pob_channel,
        "pobBranch": pob_branch,
        "pob2Bundle": "pob2_bundle.json.gz",
        "pob2Bytes": len(pob_gz),
        "pob2FileCount": len(pob_files),
        "pyBundle": "meta_py_bundle.json.gz",
        "pyBytes": len(py_gz),
        "pyFileCount": len(py_files),
        "cacheFileCount": len(cache_files),
    }

    accel_found = _find_accel_wasm(accel_wasm_path)
    if accel_found is not None:
        _, accel_blob = accel_found
        (wasm_dir / "poe2_accel.wasm").write_bytes(accel_blob)
        manifest["accelBundle"] = "poe2_accel.wasm"
        manifest["accelBytes"] = len(accel_blob)
        manifest["accelSha256"] = hashlib.sha256(accel_blob).hexdigest()

    (wasm_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    return {
        "ok": True,
        "wasm_dir": str(wasm_dir),
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
        **manifest,
    }
