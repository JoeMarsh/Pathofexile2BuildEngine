"""Regression tests for `wasm_packager` Lua 5.4 transpilation and `poe2_accel.wasm` manifest wiring."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from poe2_engine import wasm_packager
from poe2_engine.config import LUA_BRIDGE_PATH
from poe2_engine.wasm_packager import build_wasm_bundles, transpile_pob_lua_for_lua54

_STRIP_LUA_COMMENTS_AND_STRINGS_RE = re.compile(
    r"--\[(=*)\[[\s\S]*?\]\1\]"
    r"|--[^\n]*"
    r"|\[(=*)\[[\s\S]*?\]\2\]"
    r'|"(?:\\[\s\S]|[^"\\])*"'
    r"|'(?:\\[\s\S]|[^'\\])*'"
)
_LUAJIT_INT64_LITERAL_RE = re.compile(r"(?<![A-Za-z0-9_.])(?:0[xX][0-9a-fA-F]+|\d+)[uU]?[lL]{2}\b")


def _strip_lua_comments_and_strings(src: str) -> str:
    return _STRIP_LUA_COMMENTS_AND_STRINGS_RE.sub(" ", src)


def test_engine_bridge_lua54_has_zero_luajit_int64_suffixes() -> None:
    raw_src = LUA_BRIDGE_PATH.read_text(encoding="utf-8")
    raw_code = _strip_lua_comments_and_strings(raw_src)
    assert _LUAJIT_INT64_LITERAL_RE.findall(raw_code) == [], (
        "lua/engine_bridge.lua must not contain LuaJIT-only LL/ULL numeric suffixes"
    )

    transpiled = transpile_pob_lua_for_lua54(raw_src)
    transpiled_code = _strip_lua_comments_and_strings(transpiled)
    assert _LUAJIT_INT64_LITERAL_RE.findall(transpiled_code) == [], (
        "transpile_pob_lua_for_lua54(engine_bridge.lua) emitted LuaJIT-only LL/ULL suffixes"
    )
    assert 'ffi.cast("uintptr_t", 4294967296)' in transpiled


def test_transpiler_strips_luajit_ll_ull_only_outside_strings_and_comments() -> None:
    sample = (
        "-- keep 0xA5A5A5A5A5A5A5A5LL in comment\n"
        'local s1 = "0x100000000ULL"\n'
        "local s2 = '42LL'\n"
        "local s3 = [[999ull]]\n"
        "local a = 0x100000000ULL + 42LL + 7ull\n"
    )
    out = transpile_pob_lua_for_lua54(sample)
    assert "-- keep 0xA5A5A5A5A5A5A5A5LL in comment" in out
    assert 'local s1 = "0x100000000ULL"' in out
    assert "local s2 = '42LL'" in out
    assert "local s3 = [[999ull]]" in out
    assert "local a = 0x100000000 + 42 + 7" in out
    assert _LUAJIT_INT64_LITERAL_RE.findall(_strip_lua_comments_and_strings(out)) == []


def test_transpiler_short_lambdas_preserve_table_commas_and_nested_calls() -> None:
    sample = (
        "local graphConfigs = {\n"
        "\tarmour = {\n"
        "\t\tyCapForStat = |gd| -> gd.maxDR / 100,\n"
        '\t\txLabel = |v| -> string.format("Hit: %d", v),\n'
        '\t\tyLabel = |v| -> string.format("DR: %d%%", v * 100), -- trailing comment\n'
        "\t\txMax = |gd| -> gd.maxHit * 4,\n"
        "\t},\n"
        "}\n"
        "local mapped = fn(|a, b| -> a + b, 42)\n"
        "local wrapped = fn(|x| -> x * 2)\n"
        "local inline = { f = |_, k| -> k + 1 }\n"
    )
    out = transpile_pob_lua_for_lua54(sample)
    assert "\t\tyCapForStat = function(gd) return gd.maxDR / 100 end,\n" in out
    assert '\t\txLabel = function(v) return string.format("Hit: %d", v) end,\n' in out
    assert '\t\tyLabel = function(v) return string.format("DR: %d%%", v * 100) end, -- trailing comment\n' in out
    assert "\t\txMax = function(gd) return gd.maxHit * 4 end,\n" in out
    assert "local mapped = fn(function(a, b) return a + b end, 42)\n" in out
    assert "local wrapped = fn(function(x) return x * 2 end)\n" in out
    assert "local inline = { f = function(_, k) return k + 1 end }\n" in out


def test_build_wasm_bundles_optional_accel_bundle_preserves_version(tmp_path: Path, monkeypatch) -> None:
    # Minimal fake PoB root and cache dir for fast deterministic bundle generation
    pob_root = tmp_path / "pob"
    (pob_root / "src").mkdir(parents=True)
    (pob_root / "src" / "HeadlessWrapper.lua").write_text("return true\n", encoding="utf-8")
    (pob_root / "runtime" / "lua").mkdir(parents=True)
    (pob_root / "runtime" / "lua" / "dkjson.lua").write_text("local _ENV = nil\nreturn {}\n", encoding="utf-8")
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()

    monkeypatch.setattr(
        wasm_packager,
        "get_engine_status",
        lambda _cache_dir: {"tree_version": "1_0", "pob_channel": "preview", "pob_branch": "poeengine-1.0"},
    )
    # Pin gzip mtime so consecutive builds compare bit-for-bit deterministically
    real_compress = wasm_packager.gzip.compress
    monkeypatch.setattr(
        wasm_packager.gzip,
        "compress",
        lambda data, compresslevel=9, **kw: real_compress(data, compresslevel=compresslevel, mtime=0),
    )

    # 1. Without poe2_accel.wasm: accelBundle fields are omitted
    monkeypatch.setattr(wasm_packager, "DEFAULT_WASM_CANDIDATES", (tmp_path / "missing.wasm",))
    out_without = tmp_path / "site_without"
    res_without = build_wasm_bundles(out_dir=out_without, cache_dir=cache_dir, pob_root=pob_root)
    assert res_without["ok"] is True
    wasm_dir_without = out_without / "data" / "wasm"
    manifest_without = json.loads((wasm_dir_without / "manifest.json").read_text(encoding="utf-8"))
    assert "accelBundle" not in manifest_without
    assert "accelBytes" not in manifest_without
    assert "accelSha256" not in manifest_without
    assert not (wasm_dir_without / "poe2_accel.wasm").exists()

    pob_gz = (wasm_dir_without / "pob2_bundle.json.gz").read_bytes()
    py_gz = (wasm_dir_without / "meta_py_bundle.json.gz").read_bytes()
    expected_ver = hashlib.sha256(pob_gz + py_gz).hexdigest()[:12]
    assert manifest_without["version"] == expected_ver

    # 2. With invalid non-WASM bytes: accelBundle is skipped cleanly
    bad_wasm = tmp_path / "bad.wasm"
    bad_wasm.write_bytes(b"NOT_WASM_BYTES")
    monkeypatch.setattr(wasm_packager, "DEFAULT_WASM_CANDIDATES", (bad_wasm,))
    out_bad = tmp_path / "site_bad"
    build_wasm_bundles(out_dir=out_bad, cache_dir=cache_dir, pob_root=pob_root)
    manifest_bad = json.loads((out_bad / "data" / "wasm" / "manifest.json").read_text(encoding="utf-8"))
    assert "accelBundle" not in manifest_bad
    assert manifest_bad["version"] == expected_ver

    # 3. With valid poe2_accel.wasm: copied + manifest metadata added + version strictly preserved
    good_blob = b"\x00asm\x01\x00\x00\x00" + b"\x00" * 64
    good_wasm = tmp_path / "poe2_accel.wasm"
    good_wasm.write_bytes(good_blob)
    monkeypatch.setattr(wasm_packager, "DEFAULT_WASM_CANDIDATES", (good_wasm,))
    out_with = tmp_path / "site_with"
    res_with = build_wasm_bundles(out_dir=out_with, cache_dir=cache_dir, pob_root=pob_root)
    wasm_dir_with = out_with / "data" / "wasm"
    manifest_with = json.loads((wasm_dir_with / "manifest.json").read_text(encoding="utf-8"))

    assert (wasm_dir_with / "poe2_accel.wasm").read_bytes() == good_blob
    assert manifest_with["accelBundle"] == "poe2_accel.wasm"
    assert manifest_with["accelBytes"] == len(good_blob)
    assert manifest_with["accelSha256"] == hashlib.sha256(good_blob).hexdigest()
    assert res_with["accelBundle"] == "poe2_accel.wasm"
    assert manifest_with["version"] == expected_ver
    pob_gz_with = (wasm_dir_with / "pob2_bundle.json.gz").read_bytes()
    py_gz_with = (wasm_dir_with / "meta_py_bundle.json.gz").read_bytes()
    assert manifest_with["version"] == hashlib.sha256(pob_gz_with + py_gz_with).hexdigest()[:12]
