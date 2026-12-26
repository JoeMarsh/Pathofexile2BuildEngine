"""Auto-generate the `#`-normalized PoE2 item modifier template table & base/rune catalog.

Reads PoB2 Preview's OWN `Data/ModItem.lua`, `Data/ModRunes.lua`, `Data/ModCorrupted.lua`,
`Data/ModVeiled.lua`, `Data/ModItemExclusive.lua`, `Data/ModJewel.lua`, `Data/ModFlask.lua`,
`Data/ModCharm.lua`, `Data/ModBloodmarked.lua`, `Data/ModAssassinCoin.lua`,
`Data/Uniques/*.lua`, `Data/Bases/*.lua`, and `Data/ModCache.lua` directly via PoB2's own
LuaJIT runtime (`HeadlessWrapper.lua` + `modLib.parseMod`) with ZERO manual `ModParser.lua`
hand-porting and ZERO hardcoded mod lists!

For every unique `#`-normalized template (preserving signed `+#` / `-#`, `%`, `# to #` ranges,
and decimals), this script probes PoB2's live `modLib.parseMod` across perturbed numeric values
to determine exact PoB2 `Mod` definitions, linear value scaling (`offset + scale * num[slot]
+ scale2 * num[slot2]`), and dynamic tag scaling (`PerStat.div`, `Multiplier.limit`, etc.),
then round-trip validates every source sample line and writes deterministic:
  - `native/poe2_wasm/data/paste_templates.bin` (compact little-endian `POE2P01\0` binary)
  - `native/poe2_wasm/data/paste_templates.json` (human-readable JSON + coverage report)

Usage:
    python scripts/generate_paste_trie.py [--pob-root PATH] [--out-bin PATH] [--out-json PATH]
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import hashlib
import json
import math
import os
import struct
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_BIN = REPO_ROOT / "native" / "poe2_wasm" / "data" / "paste_templates.bin"
DEFAULT_OUT_JSON = REPO_ROOT / "native" / "poe2_wasm" / "data" / "paste_templates.json"

BIN_MAGIC = b"POE2P01\0"
BIN_LZ4_MAGIC = b"POE2PZ1\0"
BIN_VERSION = 1


def lz4_block_compress(src: bytes) -> bytes:
    """Deterministic zero-dependency standard LZ4 block compressor (hash-chain HC, 64 KiB window)."""
    n = len(src)
    if n == 0:
        return b""
    out = bytearray()
    # Map 4-byte sequence -> list of recent positions (bounded chain for speed + strong ratio)
    chains: dict[bytes, list[int]] = {}
    anchor = 0
    pos = 0
    limit = n - 12  # standard LZ4 safe tail margin

    while pos < limit:
        key = src[pos : pos + 4]
        prev_list = chains.get(key)
        best_len = 0
        best_off = 0
        if prev_list is not None:
            # Search most recent matches first within 65535-byte window
            for cand in reversed(prev_list):
                off = pos - cand
                if off > 65535:
                    break
                if off <= 0:
                    continue
                # Quick skip if byte at best_len doesn't match
                if best_len >= 4 and pos + best_len < n and src[cand + best_len] != src[pos + best_len]:
                    continue
                ml = 4
                max_ml = n - 5 - pos
                while ml < max_ml and src[cand + ml] == src[pos + ml]:
                    ml += 1
                if ml > best_len:
                    best_len = ml
                    best_off = off
                    if ml >= 64:
                        break
            prev_list.append(pos)
            if len(prev_list) > 24:
                del prev_list[:-24]
        else:
            chains[key] = [pos]

        if best_len >= 4:
            lit_len = pos - anchor
            ml_code = best_len - 4
            token = (min(lit_len, 15) << 4) | min(ml_code, 15)
            out.append(token)
            if lit_len >= 15:
                rem = lit_len - 15
                while rem >= 255:
                    out.append(255)
                    rem -= 255
                out.append(rem)
            out.extend(src[anchor:pos])
            out.extend(struct.pack("<H", best_off))
            if ml_code >= 15:
                rem = ml_code - 15
                while rem >= 255:
                    out.append(255)
                    rem -= 255
                out.append(rem)
            # Index skipped positions lightly for stronger compression
            end_pos = pos + best_len
            step = 1 if best_len <= 16 else 2
            for ip in range(pos + 1, min(end_pos, limit), step):
                k2 = src[ip : ip + 4]
                pl2 = chains.get(k2)
                if pl2 is not None:
                    pl2.append(ip)
                    if len(pl2) > 24:
                        del pl2[:-24]
                else:
                    chains[k2] = [ip]
            pos = end_pos
            anchor = pos
        else:
            pos += 1

    # Emit final literals
    lit_len = n - anchor
    out.append(min(lit_len, 15) << 4)
    if lit_len >= 15:
        rem = lit_len - 15
        while rem >= 255:
            out.append(255)
            rem -= 255
        out.append(rem)
    out.extend(src[anchor:n])
    return bytes(out)


def lz4_block_decompress(src: bytes, raw_len: int) -> bytes:
    """Reference standard LZ4 block decompressor (used for self-check & Python fallback)."""
    out = bytearray()
    i = 0
    n = len(src)
    while i < n:
        token = src[i]
        i += 1
        lit_len = token >> 4
        if lit_len == 15:
            while True:
                b = src[i]
                i += 1
                lit_len += b
                if b != 255:
                    break
        out.extend(src[i : i + lit_len])
        i += lit_len
        if i >= n:
            break
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        if offset == 0 or offset > len(out):
            raise ValueError("Invalid LZ4 offset")
        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while True:
                b = src[i]
                i += 1
                match_len += b
                if b != 255:
                    break
        start = len(out) - offset
        for k in range(match_len):
            out.append(out[start + k])
    if len(out) != raw_len:
        raise ValueError(f"LZ4 length mismatch: got {len(out)}, expected {raw_len}")
    return bytes(out)

MOD_TYPE_CODE: dict[str, int] = {
    "BASE": 0,
    "INC": 1,
    "MORE": 2,
    "OVERRIDE": 3,
    "FLAG": 4,
    "MAX": 5,
    "MIN": 6,
    "LIST": 7,
}

ACTOR_CODE: dict[str, int] = {
    "self": 0,
    "player": 1,
    "enemy": 2,
    "parent": 3,
}

TAG_KIND_CODE: dict[str, int] = {
    "Condition": 0,
    "NotCondition": 1,
    "ActorCondition": 2,
    "Multiplier": 3,
    "MultiplierThreshold": 4,
    "PerStat": 5,
    "PercentStat": 6,
    "StatThreshold": 7,
    "SkillFlag": 8,
    "SkillType": 9,
    "ModFlagOr": 10,
    "KeywordFlagAnd": 11,
    "Limit": 12,
}

AUGMENT_KIND_CODE: dict[str, int] = {
    "Rune": 0,
    "SoulCore": 1,
    "Idol": 2,
}


def resolve_pob_root(explicit: str | None = None) -> Path:
    """Locate PoB2 Preview root containing `src/HeadlessWrapper.lua` and `src/Data/ModItem.lua`."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_root = os.environ.get("POE2_POB_ROOT")
    if env_root:
        candidates.append(Path(env_root))
    candidates.extend([
        REPO_ROOT / "vendor" / "PathOfBuilding-PoE2",
        *(p / "build" / "preview101" / "preview" for p in (REPO_ROOT, *REPO_ROOT.parents)),
        *(p / "vendor" / "PathOfBuilding-PoE2" for p in REPO_ROOT.parents),
    ])
    for cand in candidates:
        p = cand.resolve()
        if (p / "src" / "Data" / "ModItem.lua").is_file():
            return p
    raise FileNotFoundError(
        "Could not locate PoB2 Preview root with src/Data/ModItem.lua. Pass --pob-root."
    )


def find_luajit_library(pob_root: Path) -> Path:
    """Locate LuaJIT 2.1 shared library (PoB2's bundled lua51.dll on Windows, system libluajit elsewhere)."""
    override = os.environ.get("POE2_LUAJIT") or ""
    if override:
        p = Path(override).resolve()
        if p.is_file():
            return p
    if sys.platform == "win32":
        p = (pob_root / "runtime" / "lua51.dll").resolve()
        if p.is_file():
            return p
        raise FileNotFoundError(f"Missing PoB2 lua51.dll at {p}")
    found = ctypes.util.find_library("luajit-5.1")
    if found:
        return Path(found)
    for cand in (
        "/usr/lib/libluajit-5.1.so.2",
        "/usr/lib/x86_64-linux-gnu/libluajit-5.1.so.2",
        "/usr/lib/aarch64-linux-gnu/libluajit-5.1.so.2",
        "/usr/local/lib/libluajit-5.1.so.2",
        "/opt/homebrew/lib/libluajit-5.1.dylib",
        "/usr/local/lib/libluajit-5.1.dylib",
    ):
        if Path(cand).is_file():
            return Path(cand)
    raise FileNotFoundError("LuaJIT 2.1 shared library not found.")


_LUA_EXTRACTOR_SCRIPT = r"""
do
    local l_loadfile = loadfile
    function loadfile(path, ...)
        if path == nil then return l_loadfile(path, ...) end
        local f = io.open(path, "rb")
        if not f then return l_loadfile(path, ...) end
        local src = f:read("*a")
        f:close()
        if src:sub(1, 1) ~= "#" then return l_loadfile(path, ...) end
        return loadstring((src:gsub("^#[^\n]*", "", 1)), "@" .. path)
    end
    function dofile(path)
        local chunk, err = loadfile(path)
        if not chunk then error(err, 2) end
        return chunk()
    end
end

arg = {}
io.read = function() return "" end

local dkjson = require("dkjson")
dofile("HeadlessWrapper.lua")

local function cleanLine(line)
    if type(line) ~= "string" then return "" end
    line = line:gsub("\r\n", " "):gsub("\r", " "):gsub("\n", " ")
    line = line:gsub("%b{}", "")
    -- Strip trailing PoE2 line flags such as (implicit), (enchant), (rune), (crafted), (fractured), (desecrated), (mutated)
    local changed = true
    while changed do
        local nextLine, cnt = line:gsub(" %((%l+)%)$", "")
        changed = cnt > 0
        line = nextLine
    end
    line = line:gsub(" %- Unscalable Value$", ""):gsub(" — Unscalable Value$", "")
    line = line:gsub("^Bonded:%s+", "")
    line = line:gsub("%s+", " "):gsub("^%s+", ""):gsub("%s+$", "")
    return line
end

local function sampleVariants(rawLine)
    local line = cleanLine(rawLine)
    if line == "" then return {} end
    local hasCrossZero = false
    for lo, hi in line:gmatch("%((%-?%d+%.?%d*)%-(%-?%d+%.?%d*)%)") do
        local a, b = tonumber(lo), tonumber(hi)
        if a and b and ((a < 0 and b > 0) or (b < 0 and a > 0)) then
            hasCrossZero = true
        end
    end
    local function inst(pick)
        local s = line:gsub("([%+%-]?)%((%-?%d+%.?%d*)%-(%-?%d+%.?%d*)%)", function(pre, lo, hi)
            local a, b = tonumber(lo), tonumber(hi)
            local isDec = (lo:find("%.") ~= nil) or (hi:find("%.") ~= nil)
            local v
            if pick == "pos" then
                v = (b > 0 and b) or (a > 0 and a) or math.max(a, b)
                if v == 0 then v = 10 end
            elseif pick == "neg" then
                v = (a < 0 and a) or (b < 0 and b) or math.min(a, b)
                if v == 0 then v = -10 end
            else
                if a == 0 and b ~= 0 then
                    v = b
                elseif b == 0 and a ~= 0 then
                    v = a
                elseif a < 0 and b > 0 then
                    v = b
                else
                    v = a
                end
            end
            local vs
            if isDec or math.abs(v - math.floor(v + 0.5)) > 1e-9 then
                vs = string.format("%.4f", v):gsub("0+$", ""):gsub("%.$", "")
            else
                vs = tostring(math.floor(v + 0.5))
            end
            if pre == "+" then
                if v < 0 then return vs else return "+" .. vs end
            elseif pre == "-" then
                if v < 0 then return vs else return "-" .. vs end
            else
                return vs
            end
        end)
        return s
    end
    if hasCrossZero then
        return { inst("pos"), inst("neg") }
    else
        return { inst("default") }
    end
end

-- Canonical ASCII #-normalizer (must match Rust poe2_paste::normalize_and_capture 1:1!)
local function tokenize(line)
    local parts = {}
    local nums = {}
    local signs = {}
    local isDecs = {}
    local out = {}
    local i = 1
    local n = #line
    local lastPart = ""
    while i <= n do
        local c = line:sub(i, i)
        local prev = i > 1 and line:sub(i - 1, i - 1) or ""
        local canSign = (i == 1 or prev == " " or prev == "(" or prev == "/" or prev == ":")
        if (c == "+" or c == "-") and canSign and i < n and line:sub(i + 1, i + 1):match("%d") then
            local numStr = line:sub(i + 1):match("^(%d+%.?%d*)")
            table.insert(parts, lastPart .. c)
            lastPart = ""
            table.insert(out, c .. "#")
            table.insert(nums, tonumber(numStr))
            table.insert(signs, c)
            table.insert(isDecs, numStr:find("%.") ~= nil)
            i = i + 1 + #numStr
        elseif c:match("%d") and not prev:match("[%a_]") then
            local numStr = line:sub(i):match("^(%d+%.?%d*)")
            table.insert(parts, lastPart)
            lastPart = ""
            table.insert(out, "#")
            table.insert(nums, tonumber(numStr))
            table.insert(signs, "")
            table.insert(isDecs, numStr:find("%.") ~= nil)
            i = i + #numStr
        else
            lastPart = lastPart .. c
            table.insert(out, c:lower())
            i = i + 1
        end
    end
    table.insert(parts, lastPart)
    return table.concat(out), parts, nums, signs, isDecs
end

local function rebuild(parts, vals, isDecs)
    local t = {}
    for k = 1, #vals do
        table.insert(t, parts[k])
        local v = vals[k]
        if isDecs[k] or math.abs(v - math.floor(v + 0.5)) > 1e-9 then
            local fs = string.format("%.4f", v):gsub("0+$", ""):gsub("%.$", "")
            table.insert(t, fs)
        else
            table.insert(t, tostring(math.floor(v + 0.5)))
        end
    end
    table.insert(t, parts[#parts])
    return table.concat(t)
end

local function snapFloat(x)
    if type(x) ~= "number" or x ~= x or x == math.huge or x == -math.huge then return 0 end
    if math.abs(x) < 1e-9 then return 0 end
    local r = math.floor(x * 10000 + (x >= 0 and 0.5 or -0.5)) / 10000
    if math.abs(x - r) < 1e-6 then return r end
    return x
end

local function serializeTag(tag)
    if type(tag) ~= "table" then return nil end
    local tt = tostring(tag.type or "")
    if tt == "Global" then
        return { kind = "Global" }
    elseif tt == "InSlot" then
        return { kind = "InSlot", num = tonumber(tag.num) or 0 }
    elseif tt == "Condition" then
        if tag.varList then
            return { kind = "Unsupported", raw = tt }
        end
        return { kind = "Condition", var = tostring(tag.var or ""), neg = tag.neg and true or false }
    elseif tt == "NotCondition" then
        return { kind = "NotCondition", var = tostring(tag.var or "") }
    elseif tt == "ActorCondition" then
        if tag.varList then
            return { kind = "Unsupported", raw = tt }
        end
        return {
            kind = "ActorCondition",
            actor = tostring(tag.actor or "self"),
            var = tostring(tag.var or ""),
            neg = tag.neg and true or false,
        }
    elseif tt == "Multiplier" then
        return {
            kind = "Multiplier",
            actor = tostring(tag.actor or "self"),
            var = tostring(tag.var or ""),
            div = tonumber(tag.div) or 1,
            limit = tonumber(tag.limit) or 0,
            has_limit = tag.limit ~= nil,
            limit_total = tag.limitTotal and true or false,
            base = tonumber(tag.base) or 0,
            invert = tag.invert and true or false,
        }
    elseif tt == "MultiplierThreshold" then
        return {
            kind = "MultiplierThreshold",
            actor = tostring(tag.actor or "self"),
            var = tostring(tag.var or ""),
            threshold = tonumber(tag.threshold) or 0,
            upper = tag.upper and true or false,
            equals = tag.equals and true or false,
        }
    elseif tt == "PerStat" then
        return {
            kind = "PerStat",
            actor = tostring(tag.actor or "self"),
            stat = tostring(tag.stat or ""),
            div = tonumber(tag.div) or 1,
            limit = tonumber(tag.limit) or 0,
            has_limit = tag.limit ~= nil,
            limit_total = tag.limitTotal and true or false,
            base = tonumber(tag.base) or 0,
        }
    elseif tt == "PercentStat" then
        return {
            kind = "PercentStat",
            actor = tostring(tag.actor or "self"),
            stat = tostring(tag.stat or ""),
            percent = tonumber(tag.percent) or 0,
            floor = tag.floor and true or false,
            limit = tonumber(tag.limit) or 0,
            has_limit = tag.limit ~= nil,
            limit_total = tag.limitTotal and true or false,
            base = tonumber(tag.base) or 0,
        }
    elseif tt == "StatThreshold" then
        return {
            kind = "StatThreshold",
            stat = tostring(tag.stat or ""),
            threshold = tonumber(tag.threshold) or 0,
            threshold_stat = tag.thresholdStat and tostring(tag.thresholdStat) or "",
            threshold_percent = tonumber(tag.thresholdPercent) or 0,
            upper = tag.upper and true or false,
        }
    elseif tt == "SkillFlag" then
        return { kind = "SkillFlag", var = tostring(tag.var or ""), neg = tag.neg and true or false }
    elseif tt == "SkillType" then
        return { kind = "SkillType", skill_type = tonumber(tag.skillType) or 0, neg = tag.neg and true or false }
    elseif tt == "ModFlagOr" then
        return { kind = "ModFlagOr", mod_flags = tonumber(tag.modFlags) or 0 }
    elseif tt == "KeywordFlagAnd" then
        return { kind = "KeywordFlagAnd", kw_flags = tonumber(tag.keywordFlags) or 0 }
    elseif tt == "Limit" then
        return { kind = "Limit", limit = tonumber(tag.limit) or 0, neg = tag.neg and true or false }
    else
        return { kind = "Unsupported", raw = tt }
    end
end

local function modSignatureMatch(mlA, mlB)
    if not mlA or not mlB or #mlA ~= #mlB then return false end
    for i = 1, #mlA do
        local a, b = mlA[i], mlB[i]
        if a.name ~= b.name or tostring(a.type):upper() ~= tostring(b.type):upper() then
            return false
        end
        if (tonumber(a.flags) or 0) ~= (tonumber(b.flags) or 0) then return false end
        if (tonumber(a.keywordFlags) or 0) ~= (tonumber(b.keywordFlags) or 0) then return false end
        if #a ~= #b then return false end
    end
    return true
end

-- Collect candidates + per-source line records for exact coverage validation
local candidates = {}
local sourceLines = {
    ModItem = {},
    ModRunes = {},
    Uniques = {},
    Bases = {},
    Corruption = {},
    Desecrated = {},
    Exclusive = {},
    Jewel = {},
    Flask = {},
    Charm = {},
    Bloodmarked = {},
    ProsperoCoin = {},
    ModCache = {},
}

local function registerSample(sample)
    local key, parts, nums, signs, isDecs = tokenize(sample)
    if key == "" then return nil end
    if not candidates[key] then
        candidates[key] = {
            key = key,
            parts = parts,
            nums = nums,
            signs = signs,
            isDecs = isDecs,
            sample = sample,
        }
    end
    return key
end

local function ingestModLinesList(srcName, lines)
    local i = 1
    while i <= #lines do
        local raw = lines[i]
        local variants = sampleVariants(raw)
        if #variants == 0 then
            i = i + 1
        else
            local primary = variants[1]
            local ml, extra = modLib.parseMod(primary)
            if ml and not extra then
                for _, v in ipairs(variants) do registerSample(v) end
                table.insert(sourceLines[srcName], { sample = primary, parseable = true })
                i = i + 1
            elseif i < #lines then
                local combRaw = raw .. " " .. lines[i + 1]
                local cVariants = sampleVariants(combRaw)
                local cPrimary = cVariants[1]
                local cml, cextra = cPrimary and modLib.parseMod(cPrimary, true)
                if cml and not cextra then
                    for _, v in ipairs(cVariants) do registerSample(v) end
                    table.insert(sourceLines[srcName], { sample = cPrimary, parseable = true })
                    i = i + 2
                else
                    table.insert(sourceLines[srcName], { sample = primary, parseable = false })
                    i = i + 1
                end
            else
                table.insert(sourceLines[srcName], { sample = primary, parseable = false })
                i = i + 1
            end
        end
    end
end

local function ingestModTable(srcName, tbl)
    if type(tbl) ~= "table" then return end
    local keys = {}
    for k in pairs(tbl) do table.insert(keys, k) end
    table.sort(keys)
    for _, k in ipairs(keys) do
        local entry = tbl[k]
        if type(entry) == "table" and #entry > 0 then
            ingestModLinesList(srcName, entry)
        end
    end
end

ingestModTable("ModItem", data.itemMods.Item)
ingestModTable("Corruption", data.itemMods.Corruption)
ingestModTable("Desecrated", data.itemMods.Desecrated)
ingestModTable("Exclusive", data.itemMods.Exclusive)
ingestModTable("Jewel", data.itemMods.Jewel)
ingestModTable("Flask", data.itemMods.Flask)
ingestModTable("Charm", data.itemMods.Charm)
ingestModTable("Bloodmarked", data.itemMods.Bloodmarked)
ingestModTable("ProsperoCoin", data.itemMods["Prospero's Coin"])

-- ModRunes (sorted deterministically)
local runesOut = {}
do
    local rNames = {}
    for rn in pairs(data.itemMods.Runes or {}) do table.insert(rNames, rn) end
    table.sort(rNames)
    for _, rn in ipairs(rNames) do
        local rTbl = data.itemMods.Runes[rn]
        local slotKeys = {}
        for sk in pairs(rTbl) do
            if type(rTbl[sk]) == "table" then table.insert(slotKeys, sk) end
        end
        table.sort(slotKeys)
        local slotsArr = {}
        for _, sk in ipairs(slotKeys) do
            local slot = rTbl[sk]
            local slotLines = {}
            for _, ln in ipairs(slot) do
                table.insert(slotLines, ln)
            end
            ingestModLinesList("ModRunes", slotLines)
            if slot.bonded and #slot.bonded > 0 then
                ingestModLinesList("ModRunes", slot.bonded)
            end
            table.insert(slotsArr, {
                slot = sk,
                kind = tostring(slot.type or "Rune"),
                level_req = tonumber(slot.levelReq) or 0,
                lines = slotLines,
            })
        end
        table.insert(runesOut, { name = rn, slots = slotsArr })
    end
end

-- Uniques (from main.uniqueDB.list, sorted deterministically)
do
    local uNames = {}
    for un in pairs(main.uniqueDB.list or {}) do table.insert(uNames, un) end
    table.sort(uNames)
    for _, un in ipairs(uNames) do
        local item = main.uniqueDB.list[un]
        for _, lst in ipairs({ item.implicitModLines, item.explicitModLines }) do
            for _, ml in ipairs(lst or {}) do
                local variants = sampleVariants(ml.line)
                if #variants > 0 then
                    local primary = variants[1]
                    local parsedMl, extra = modLib.parseMod(primary)
                    local isOk = (parsedMl ~= nil and extra == nil)
                    if isOk then
                        for _, v in ipairs(variants) do registerSample(v) end
                    end
                    table.insert(sourceLines.Uniques, { sample = primary, parseable = isOk })
                end
            end
        end
    end
end

-- Bases (both base metadata + base implicits)
local basesOut = {}
do
    local bIds = {}
    for bid in pairs(data.itemBases or {}) do table.insert(bIds, bid) end
    table.sort(bIds)
    local seenBaseSig = {}
    for _, bid in ipairs(bIds) do
        local b = data.itemBases[bid]
        if type(b) == "table" and b.name and b.type then
            if b.implicit then
                local impLines = {}
                for ln in b.implicit:gmatch("[^\n]+") do
                    table.insert(impLines, ln)
                end
                ingestModLinesList("Bases", impLines)
            end
            local w = b.weapon
            local a = b.armour
            local req = b.req or {}
            local tags = b.tags or {}
            local entry = {
                name = tostring(b.name),
                type = tostring(b.type),
                sub_type = tostring(b.subType or ""),
                quality = tonumber(b.quality) or 0,
                socket_limit = tonumber(b.socketLimit) or 0,
                is_weapon = w ~= nil,
                is_armour = a ~= nil,
                is_caster = (tags.wand or tags.staff or tags.sceptre) and true or false,
                is_shield = (tags.shield or b.type == "Shield") and true or false,
                is_two_handed = (tags.two_hand_weapon or tags.twohand) and true or false,
                spirit = tonumber(b.spirit) or 0,
                charm_limit = tonumber(b.charmLimit) or 0,
                req_level = tonumber(req.level) or 0,
                req_str = tonumber(req.str) or 0,
                req_dex = tonumber(req.dex) or 0,
                req_int = tonumber(req.int) or 0,
            }
            if w then
                entry.weapon = {
                    phys_min = tonumber(w.PhysicalMin) or 0,
                    phys_max = tonumber(w.PhysicalMax) or 0,
                    fire_min = tonumber(w.FireMin) or 0,
                    fire_max = tonumber(w.FireMax) or 0,
                    cold_min = tonumber(w.ColdMin) or 0,
                    cold_max = tonumber(w.ColdMax) or 0,
                    light_min = tonumber(w.LightningMin) or 0,
                    light_max = tonumber(w.LightningMax) or 0,
                    chaos_min = tonumber(w.ChaosMin) or 0,
                    chaos_max = tonumber(w.ChaosMax) or 0,
                    crit_base = tonumber(w.CritChanceBase) or 0,
                    attack_rate_base = tonumber(w.AttackRateBase) or 0,
                    range = tonumber(w.Range) or 0,
                    reload_time_base = tonumber(w.ReloadTimeBase) or 0,
                }
            end
            if a then
                entry.armour = {
                    armour = tonumber(a.Armour) or 0,
                    evasion = tonumber(a.Evasion) or 0,
                    energy_shield = tonumber(a.EnergyShield) or 0,
                    ward = tonumber(a.Ward) or 0,
                    block_chance = tonumber(a.BlockChance) or 0,
                    movement_penalty = tonumber(a.MovementPenalty) or 0,
                }
            end
            local sig = entry.name .. "|" .. entry.type .. "|" .. entry.req_level .. "|" ..
                (w and (entry.weapon.phys_min .. "-" .. entry.weapon.phys_max) or "") .. "|" ..
                (a and (entry.armour.armour .. "/" .. entry.armour.evasion .. "/" .. entry.armour.energy_shield .. "/" .. entry.armour.ward) or "")
            if not seenBaseSig[sig] then
                seenBaseSig[sig] = true
                table.insert(basesOut, entry)
            end
        end
    end
    table.sort(basesOut, function(x, y)
        if x.name ~= y.name then return x.name < y.name end
        if x.req_level ~= y.req_level then return x.req_level < y.req_level end
        return x.type < y.type
    end)
end

-- ModCache.lua (clean cached PoB2 parsed mods)
do
    local mc = dofile("Data/ModCache.lua")
    if type(mc) == "table" then
        local keys = {}
        for k in pairs(mc) do table.insert(keys, k) end
        table.sort(keys)
        for _, k in ipairs(keys) do
            local v = mc[k]
            if type(v) == "table" and v[1] ~= nil and v[2] == nil then
                local variants = sampleVariants(k)
                for _, sv in ipairs(variants) do
                    registerSample(sv)
                end
            end
        end
    end
end

-- Extract exact linear template definitions via live PoB2 modLib.parseMod probing
local sortedKeys = {}
for k in pairs(candidates) do table.insert(sortedKeys, k) end
table.sort(sortedKeys)

local templatesOut = {}
local templateMap = {}
local linearFailures = 0

for _, key in ipairs(sortedKeys) do
    local c = candidates[key]
    local K = #c.nums
    if K <= 4 then
        local ml0, extra0 = modLib.parseMod(c.sample)
        if ml0 and not extra0 then
            -- Probe each numeric slot k = 1..K independently
            local slotResults = {}
            local linearOk = true
            for slot = 1, K do
                local v0 = c.nums[slot]
                local d1, d2 = 7, 19
                local decCopy = { c.isDecs[1], c.isDecs[2], c.isDecs[3], c.isDecs[4] }
                if c.isDecs[slot] then
                    d1, d2 = 0.5, 1.3
                end
                local vals1 = { c.nums[1], c.nums[2], c.nums[3], c.nums[4] }
                vals1[slot] = v0 + d1
                local ml1, ex1 = modLib.parseMod(rebuild(c.parts, vals1, decCopy))
                if (not ml1 or ex1 or not modSignatureMatch(ml0, ml1)) and c.isDecs[slot] then
                    d1, d2 = 7, 19
                    decCopy[slot] = false
                    vals1[slot] = v0 + d1
                    ml1, ex1 = modLib.parseMod(rebuild(c.parts, vals1, decCopy))
                end
                if ml1 and not ex1 and modSignatureMatch(ml0, ml1) then
                    local vals2 = { c.nums[1], c.nums[2], c.nums[3], c.nums[4] }
                    vals2[slot] = v0 + d2
                    local ml2, ex2 = modLib.parseMod(rebuild(c.parts, vals2, decCopy))
                    if ml2 and not ex2 and modSignatureMatch(ml0, ml2) then
                        slotResults[slot] = { d1 = d1, d2 = d2, ml1 = ml1, ml2 = ml2 }
                    end
                end
            end

            local modsOut = {}
            local hasList = false
            local hasUnsupTag = false

            for mi = 1, #ml0 do
                local m0 = ml0[mi]
                local mTypeStr = tostring(m0.type or ""):upper()
                local flagsNum = tonumber(m0.flags) or 0
                local kwNum = tonumber(m0.keywordFlags) or 0
                local hasGlobal = false
                local tagsOut = {}

                for ti = 1, #m0 do
                    local st = serializeTag(m0[ti])
                    if st then
                        if st.kind == "Global" then
                            hasGlobal = true
                        elseif st.kind == "InSlot" then
                            -- Handled locally
                        else
                            if st.kind == "Unsupported" then hasUnsupTag = true end
                            -- Probe dynamic numeric tag parameters (div / limit / threshold / percent)
                            for slot = 1, K do
                                local sr = slotResults[slot]
                                if sr and sr.ml1[mi] and sr.ml1[mi][ti] and sr.ml2[mi] and sr.ml2[mi][ti] then
                                    local t0 = m0[ti]
                                    local t1 = sr.ml1[mi][ti]
                                    local t2 = sr.ml2[mi][ti]
                                    -- Primary tag numeric param p0: div / threshold / percent / limit
                                    local p0Field
                                    if st.kind == "Multiplier" or st.kind == "PerStat" then p0Field = "div"
                                    elseif st.kind == "MultiplierThreshold" or st.kind == "StatThreshold" then p0Field = "threshold"
                                    elseif st.kind == "PercentStat" then p0Field = "percent"
                                    elseif st.kind == "Limit" then p0Field = "limit"
                                    end
                                    if p0Field and type(t0[p0Field]) == "number" and type(t1[p0Field]) == "number" and type(t2[p0Field]) == "number" then
                                        local s1 = (t1[p0Field] - t0[p0Field]) / sr.d1
                                        if math.abs(s1) > 1e-9 then
                                            local pred = t0[p0Field] + s1 * sr.d2
                                            if math.abs(pred - t2[p0Field]) < 1e-4 then
                                                st.p0_slot = slot - 1
                                                st.p0_scale = snapFloat(s1)
                                                st[p0Field] = snapFloat(t0[p0Field] - s1 * c.nums[slot])
                                            end
                                        end
                                    end
                                    -- Secondary tag numeric param p1: limit on Multiplier/PerStat/PercentStat
                                    if (st.kind == "Multiplier" or st.kind == "PerStat" or st.kind == "PercentStat") and st.has_limit then
                                        if type(t0.limit) == "number" and type(t1.limit) == "number" and type(t2.limit) == "number" then
                                            local s1 = (t1.limit - t0.limit) / sr.d1
                                            if math.abs(s1) > 1e-9 then
                                                local pred = t0.limit + s1 * sr.d2
                                                if math.abs(pred - t2.limit) < 1e-4 then
                                                    st.p1_slot = slot - 1
                                                    st.p1_scale = snapFloat(s1)
                                                    st.limit = snapFloat(t0.limit - s1 * c.nums[slot])
                                                end
                                            end
                                        end
                                    end
                                end
                            end
                            table.insert(tagsOut, st)
                        end
                    end
                end

                local modEntry = {
                    stat = tostring(m0.name or ""),
                    type = mTypeStr,
                    flags = flagsNum,
                    kw_flags = kwNum,
                    has_global = hasGlobal,
                    slot_idx = 255,
                    scale = 0,
                    slot2_idx = 255,
                    scale2 = 0,
                    offset = 0,
                    tags = tagsOut,
                }

                if mTypeStr == "LIST" then
                    hasList = true
                    modEntry.offset = 0
                elseif type(m0.value) == "boolean" then
                    modEntry.offset = m0.value and 1 or 0
                elseif type(m0.value) == "number" then
                    local slopes = {}
                    for slot = 1, K do
                        local sr = slotResults[slot]
                        if sr then
                            local a = m0.value
                            local b = sr.ml1[mi].value
                            local d = sr.ml2[mi].value
                            if type(b) == "number" and type(d) == "number" then
                                local s1 = (b - a) / sr.d1
                                if math.abs(s1) > 1e-9 then
                                    local pred = a + s1 * sr.d2
                                    if math.abs(pred - d) > 1e-4 then
                                        linearOk = false
                                    else
                                        table.insert(slopes, { slot = slot - 1, scale = snapFloat(s1) })
                                    end
                                end
                            end
                        end
                    end
                    if #slopes > 2 then
                        linearOk = false
                    else
                        local off = m0.value
                        if #slopes >= 1 then
                            modEntry.slot_idx = slopes[1].slot
                            modEntry.scale = slopes[1].scale
                            off = off - slopes[1].scale * c.nums[slopes[1].slot + 1]
                        end
                        if #slopes == 2 then
                            modEntry.slot2_idx = slopes[2].slot
                            modEntry.scale2 = slopes[2].scale
                            off = off - slopes[2].scale * c.nums[slopes[2].slot + 1]
                        end
                        modEntry.offset = snapFloat(off)
                    end
                else
                    -- String or exotic value -> mark List/Unsupported cleanly
                    if mTypeStr == "FLAG" then
                        modEntry.offset = 1
                    else
                        hasList = true
                        modEntry.type = "LIST"
                    end
                end

                table.insert(modsOut, modEntry)
            end

            if linearOk then
                local tpl = {
                    key = key,
                    num_slots = K,
                    is_meta = (#modsOut == 0),
                    has_list = hasList,
                    has_unsup_tag = hasUnsupTag,
                    mods = modsOut,
                }
                table.insert(templatesOut, tpl)
                templateMap[key] = tpl
            else
                linearFailures = linearFailures + 1
            end
        end
    end
end

-- Round-trip coverage validation across every source line!
local function evalTemplate(tpl, nums)
    local out = {}
    for _, m in ipairs(tpl.mods) do
        local v = m.offset
        if m.slot_idx ~= 255 then
            v = v + m.scale * (nums[m.slot_idx + 1] or 0)
        end
        if m.slot2_idx ~= 255 then
            v = v + m.scale2 * (nums[m.slot2_idx + 1] or 0)
        end
        table.insert(out, { stat = m.stat, type = m.type, value = v })
    end
    return out
end

local coverage = {}
local primarySources = { "ModItem", "ModRunes", "Uniques" }
local combTotal, combParseable, combMatched, combExact = 0, 0, 0, 0

for srcName, rows in pairs(sourceLines) do
    local total, parseable, matched, exact = 0, 0, 0, 0
    for _, row in ipairs(rows) do
        total = total + 1
        if row.parseable then parseable = parseable + 1 end
        local key, _, nums = tokenize(row.sample)
        local tpl = templateMap[key]
        if tpl then
            matched = matched + 1
            if row.parseable then
                local ml, ex = modLib.parseMod(row.sample)
                local pred = evalTemplate(tpl, nums)
                local ok = (ml ~= nil and ex == nil and #ml == #pred)
                if ok then
                    for mi = 1, #ml do
                        if ml[mi].name ~= pred[mi].stat then ok = false; break end
                        if type(ml[mi].value) == "number" then
                            if math.abs(ml[mi].value - pred[mi].value) > 1e-3 then
                                ok = false; break
                            end
                        end
                    end
                end
                if ok then exact = exact + 1 end
            end
        end
    end
    coverage[srcName] = {
        total_lines = total,
        pob_parseable_lines = parseable,
        matched_lines = matched,
        exact_roundtrip_lines = exact,
        pob_parseable_coverage_pct = parseable > 0 and (100.0 * exact / parseable) or 100.0,
        raw_line_coverage_pct = total > 0 and (100.0 * matched / total) or 100.0,
    }
    if srcName == "ModItem" or srcName == "ModRunes" or srcName == "Uniques" then
        combTotal = combTotal + total
        combParseable = combParseable + parseable
        combMatched = combMatched + matched
        combExact = combExact + exact
    end
end

coverage.Combined_ModItem_ModRunes_Uniques = {
    total_lines = combTotal,
    pob_parseable_lines = combParseable,
    matched_lines = combMatched,
    exact_roundtrip_lines = combExact,
    pob_parseable_coverage_pct = combParseable > 0 and (100.0 * combExact / combParseable) or 100.0,
    raw_line_coverage_pct = combTotal > 0 and (100.0 * combMatched / combTotal) or 100.0,
}

local result = {
    pob_tree_version = tostring(latestTreeVersion or "1_0"),
    unique_templates = #templatesOut,
    linear_failures = linearFailures,
    bases_count = #basesOut,
    runes_count = #runesOut,
    coverage = coverage,
    templates = templatesOut,
    bases = basesOut,
    runes = runesOut,
}

local outPath = assert(os.getenv("POE2_PASTE_EXTRACT_OUT"))
local fh = assert(io.open(outPath, "wb"))
fh:write(dkjson.encode(result))
fh:close()
return "OK"
"""


def run_pob_extractor(pob_root: Path) -> dict[str, Any]:
    """Run the embedded LuaJIT PoB2 Preview extractor and return the raw parsed payload."""
    pob_src = pob_root / "src"
    pob_rt = pob_root / "runtime"
    dll_path = find_luajit_library(pob_root)

    prev_cwd = os.getcwd()
    prev_lua_path = os.environ.get("LUA_PATH")
    prev_lua_cpath = os.environ.get("LUA_CPATH")
    prev_out_env = os.environ.get("POE2_PASTE_EXTRACT_OUT")

    fd, tmp_out = tempfile.mkstemp(prefix="poe2_paste_extract_", suffix=".json")
    os.close(fd)
    tmp_path = Path(tmp_out)

    try:
        os.chdir(str(pob_src))
        if sys.platform == "win32" and hasattr(os, "add_dll_directory"):
            os.add_dll_directory(str(pob_rt))
            os.environ["LUA_PATH"] = "./?.lua;../runtime/lua/?.lua;../runtime/lua/?/init.lua;;"
            os.environ["LUA_CPATH"] = "../runtime/?.dll;;"
        else:
            compat = (REPO_ROOT / "lua" / "compat").as_posix()
            os.environ["LUA_PATH"] = (
                f"./?.lua;../runtime/lua/?.lua;../runtime/lua/?/init.lua;;{compat}/?.lua"
            )
            os.environ["LUA_CPATH"] = ";;"
        os.environ["POE2_PASTE_EXTRACT_OUT"] = str(tmp_path)

        dll = (
            ctypes.CDLL(str(dll_path))
            if sys.platform == "win32"
            else ctypes.CDLL(str(dll_path), mode=ctypes.RTLD_GLOBAL)
        )
        dll.luaL_newstate.restype = ctypes.c_void_p
        dll.luaL_openlibs.argtypes = [ctypes.c_void_p]
        dll.lua_close.argtypes = [ctypes.c_void_p]
        dll.luaL_loadstring.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        dll.luaL_loadstring.restype = ctypes.c_int
        dll.lua_pcall.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        dll.lua_pcall.restype = ctypes.c_int
        dll.lua_tolstring.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_size_t)]
        dll.lua_tolstring.restype = ctypes.c_void_p
        dll.lua_settop.argtypes = [ctypes.c_void_p, ctypes.c_int]

        L = dll.luaL_newstate()
        if not L:
            raise RuntimeError("luaL_newstate failed")
        try:
            dll.luaL_openlibs(L)
            rc = dll.luaL_loadstring(L, _LUA_EXTRACTOR_SCRIPT.encode("utf-8"))
            if rc != 0:
                ln = ctypes.c_size_t(0)
                ptr = dll.lua_tolstring(L, -1, ctypes.byref(ln))
                err = ctypes.string_at(ptr, ln.value).decode("utf-8", "replace") if ptr else ""
                raise RuntimeError(f"Lua compile error: {err}")
            rc = dll.lua_pcall(L, 0, 1, 0)
            if rc != 0:
                ln = ctypes.c_size_t(0)
                ptr = dll.lua_tolstring(L, -1, ctypes.byref(ln))
                err = ctypes.string_at(ptr, ln.value).decode("utf-8", "replace") if ptr else ""
                raise RuntimeError(f"Lua runtime error: {err}")
        finally:
            dll.lua_close(L)

        return json.loads(tmp_path.read_text(encoding="utf-8"))
    finally:
        os.chdir(prev_cwd)
        if prev_lua_path is None:
            os.environ.pop("LUA_PATH", None)
        else:
            os.environ["LUA_PATH"] = prev_lua_path
        if prev_lua_cpath is None:
            os.environ.pop("LUA_CPATH", None)
        else:
            os.environ["LUA_CPATH"] = prev_lua_cpath
        if prev_out_env is None:
            os.environ.pop("POE2_PASTE_EXTRACT_OUT", None)
        else:
            os.environ["POE2_PASTE_EXTRACT_OUT"] = prev_out_env
        tmp_path.unlink(missing_ok=True)


def _u64(val: Any) -> int:
    iv = int(val or 0)
    return iv & 0xFFFFFFFFFFFFFFFF


def _u32(val: Any) -> int:
    iv = int(val or 0)
    return iv & 0xFFFFFFFF


def _put_varuint(buf: bytearray, val: int) -> None:
    """Encode unsigned integer as compact LEB128 varint."""
    v = int(val)
    while v >= 0x80:
        buf.append((v & 0x7F) | 0x80)
        v >>= 7
    buf.append(v & 0x7F)


def _encode_front_coded_strings(names: list[str]) -> bytearray:
    """Front-code a lexicographically sorted list of UTF-8 strings."""
    buf = bytearray()
    prev = b""
    for s in names:
        b = s.encode("utf-8")
        mp = min(255, len(prev), len(b))
        pl = 0
        while pl < mp and prev[pl] == b[pl]:
            pl += 1
        suf = b[pl:]
        buf.append(pl)
        _put_varuint(buf, len(suf))
        buf.extend(suf)
        prev = b
    return buf


def encode_paste_binary(raw: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
    """Compile extracted templates, bases, and runes into deterministic `POE2P01\\0` binary + summary JSON."""
    templates = sorted(raw["templates"], key=lambda t: t["key"])
    bases = raw["bases"]
    runes = raw["runes"]

    # 1. Collect & sort stat names and var names deterministically
    stat_set: set[str] = set()
    var_set: set[str] = set()
    core_local_stats = (
        "Speed", "PhysicalDamage", "LocalElementalDamage", "LocalFireDamage",
        "LocalColdDamage", "LocalLightningDamage", "PhysicalMin", "PhysicalMax",
        "FireMin", "FireMax", "ColdMin", "ColdMax", "LightningMin", "LightningMax",
        "ChaosMin", "ChaosMax", "CritChance", "WeaponRange", "WeaponRangeMetre",
        "ReloadSpeed", "Quality", "AlternateQualityWeapon", "AlternateQualityArmour",
        "AlternateQualityLocalAttackSpeedPer8Quality",
        "AlternateQualityLocalCritChancePer4Quality",
        "AlternateQualityLocalWeaponRangePer10Quality",
        "Armour", "Evasion", "EnergyShield", "Ward", "ArmourAndEvasion",
        "EvasionAndEnergyShield", "ArmourAndEnergyShield", "Defences",
        "BlockChance", "EvasionPerLevel", "EnergyShieldPerLevel", "WardPerLevel",
        "Spirit", "NoSpirit", "CharmLimit",
        "Life", "Mana", "Str", "Dex", "Int", "AllAttributes",
        "FireResist", "ColdResist", "LightningResist", "ChaosResist", "ElementalResist",
        "Damage", "ElementalDamage", "FireDamage", "ColdDamage", "LightningDamage", "ChaosDamage",
        "CritMultiplier", "Accuracy", "ManaRegen", "ManaRegenRecovery", "ManaRecoveryRate",
    )
    stat_set.update(core_local_stats)

    for tpl in templates:
        for m in tpl["mods"]:
            if m["stat"]:
                stat_set.add(m["stat"])
            for t in m.get("tags") or ():
                if t.get("stat"):
                    stat_set.add(t["stat"])
                if t.get("threshold_stat"):
                    stat_set.add(t["threshold_stat"])
                if t.get("var"):
                    var_set.add(t["var"])

    stat_names = sorted(stat_set)
    var_names = sorted(var_set)
    stat_to_id = {name: idx for idx, name in enumerate(stat_names)}
    var_to_id = {name: idx for idx, name in enumerate(var_names)}

    if len(stat_names) >= 65535:
        raise ValueError(f"Stat table overflow: {len(stat_names)} >= 65535")

    # Intern base item types, subtypes, and unique rune lines
    base_types = sorted({b["type"] for b in bases})
    base_sub_types = sorted({b["sub_type"] for b in bases})
    type_to_id = {s: i for i, s in enumerate(base_types)}
    subtype_to_id = {s: i for i, s in enumerate(base_sub_types)}

    rune_line_set: set[str] = set()
    for r in runes:
        for sl in r["slots"]:
            for ln in sl["lines"]:
                rune_line_set.add(ln)
    rune_lines = sorted(rune_line_set)
    rune_line_to_id = {s: i for i, s in enumerate(rune_lines)}

    # 2. Flatten tag defs and mod defs
    tag_bytes = bytearray()
    n_tag_defs = 0
    mod_bytes = bytearray()
    n_mod_defs = 0
    tpl_bytes = bytearray()

    prev_key = b""
    compact_templates_json: list[dict[str, Any]] = []

    for tpl in templates:
        key_bytes = tpl["key"].encode("utf-8")
        max_p = min(255, len(prev_key), len(key_bytes))
        p_len = 0
        while p_len < max_p and prev_key[p_len] == key_bytes[p_len]:
            p_len += 1
        suffix = key_bytes[p_len:]
        prev_key = key_bytes

        mod_start = n_mod_defs
        mods_list = tpl["mods"]
        if len(mods_list) > 255:
            raise ValueError(f"Template has >255 mods: {tpl['key']}")

        for m in mods_list:
            tags = m.get("tags") or []
            tag_start = n_tag_defs
            tag_len = min(255, len(tags))

            for t in tags[:tag_len]:
                kind_str = t.get("kind", "Unsupported")
                kind = TAG_KIND_CODE.get(kind_str, 255)
                actor = ACTOR_CODE.get(str(t.get("actor", "self")).lower(), 255)

                flags_byte = 0
                if t.get("neg"):
                    flags_byte |= 1 << 0
                if t.get("upper") or t.get("floor"):
                    flags_byte |= 1 << 1
                if t.get("has_limit"):
                    flags_byte |= 1 << 2
                if t.get("limit_total"):
                    flags_byte |= 1 << 3
                if t.get("invert"):
                    flags_byte |= 1 << 4
                if t.get("equals"):
                    flags_byte |= 1 << 5
                has_p0_slot = t.get("p0_slot") is not None
                has_p1_slot = t.get("p1_slot") is not None
                if has_p0_slot:
                    flags_byte |= 1 << 6
                if has_p1_slot:
                    flags_byte |= 1 << 7

                t_stat_id = stat_to_id.get(t.get("stat", ""), 0xFFFF)
                t_aux_u16 = 0
                if kind_str == "StatThreshold":
                    t_aux_u16 = stat_to_id.get(t.get("threshold_stat", ""), 0xFFFF)
                elif kind_str == "SkillType":
                    t_aux_u16 = int(t.get("skill_type", 0)) & 0xFFFF
                t_var_id = var_to_id.get(t.get("var", ""), 0xFFFFFFFF)
                t_aux_u32 = _u32(t.get("kw_flags", 0)) if kind_str == "KeywordFlagAnd" else 0
                t_flags_u64 = _u64(t.get("mod_flags", 0)) if kind_str == "ModFlagOr" else 0

                p0 = 0.0
                if kind_str in ("Multiplier", "PerStat"):
                    p0 = float(t.get("div") if t.get("div") is not None else 1.0)
                elif kind_str in ("MultiplierThreshold", "StatThreshold"):
                    p0 = float(t.get("threshold") or 0.0)
                elif kind_str == "PercentStat":
                    p0 = float(t.get("percent") or 0.0)
                elif kind_str == "Limit":
                    p0 = float(t.get("limit") or 0.0)

                p1 = 0.0
                if kind_str in ("Multiplier", "PerStat", "PercentStat"):
                    p1 = float(t.get("limit") or 0.0)
                elif kind_str == "StatThreshold":
                    p1 = float(t.get("threshold_percent") or 0.0)

                p2 = float(t.get("base") or 0.0) if kind_str in ("Multiplier", "PerStat", "PercentStat") else 0.0
                if not math.isfinite(p0):
                    p0 = 0.0
                if not math.isfinite(p1):
                    p1 = 0.0
                if not math.isfinite(p2):
                    p2 = 0.0

                field_mask = 0
                if t_stat_id != 0xFFFF:
                    field_mask |= 1 << 0
                if t_aux_u16 != 0:
                    field_mask |= 1 << 1
                if t_var_id != 0xFFFFFFFF:
                    field_mask |= 1 << 2
                if p0 != 0.0:
                    field_mask |= 1 << 3
                if p1 != 0.0:
                    field_mask |= 1 << 4
                if p2 != 0.0:
                    field_mask |= 1 << 5
                if t_flags_u64 != 0:
                    field_mask |= 1 << 6
                if t_aux_u32 != 0:
                    field_mask |= 1 << 7

                tag_bytes.extend(struct.pack("<BBBB", kind, actor, flags_byte, field_mask))
                if field_mask & (1 << 0):
                    tag_bytes.extend(struct.pack("<H", t_stat_id))
                if field_mask & (1 << 1):
                    tag_bytes.extend(struct.pack("<H", t_aux_u16))
                if field_mask & (1 << 2):
                    _put_varuint(tag_bytes, t_var_id)
                if field_mask & (1 << 3):
                    tag_bytes.extend(struct.pack("<f", p0))
                if field_mask & (1 << 4):
                    tag_bytes.extend(struct.pack("<f", p1))
                if field_mask & (1 << 5):
                    tag_bytes.extend(struct.pack("<f", p2))
                if field_mask & (1 << 6):
                    tag_bytes.extend(struct.pack("<Q", t_flags_u64))
                if field_mask & (1 << 7):
                    tag_bytes.extend(struct.pack("<I", t_aux_u32))
                if has_p0_slot:
                    tag_bytes.extend(struct.pack("<Bf", int(t["p0_slot"]) & 0xFF, float(t["p0_scale"] or 0.0)))
                if has_p1_slot:
                    tag_bytes.extend(struct.pack("<Bf", int(t["p1_slot"]) & 0xFF, float(t["p1_scale"] or 0.0)))
                n_tag_defs += 1

            stat_id = stat_to_id.get(m["stat"], 0xFFFF)
            mod_type = MOD_TYPE_CODE.get(str(m["type"]).upper(), 255)
            slot_idx = int(m.get("slot_idx") if m.get("slot_idx") is not None else 255)
            scale = float(m.get("scale") or 0.0)
            slot2_idx = int(m.get("slot2_idx") if m.get("slot2_idx") is not None else 255)
            scale2 = float(m.get("scale2") or 0.0)
            offset = float(m.get("offset") or 0.0)
            if not math.isfinite(scale):
                scale = 0.0
            if not math.isfinite(scale2):
                scale2 = 0.0
            if not math.isfinite(offset):
                offset = 0.0
            flags_u64 = _u64(m.get("flags", 0))
            kw_u32 = _u32(m.get("kw_flags", 0))
            has_global = bool(m.get("has_global", False))

            if slot_idx == 255 or scale == 0.0:
                scale_mode = 0
            elif slot_idx == 0 and scale == 1.0:
                scale_mode = 1
            elif slot_idx == 0 and scale == -1.0:
                scale_mode = 2
            else:
                scale_mode = 3

            default_off = 1.0 if (mod_type == 4 and scale_mode == 0) else 0.0
            has_offset = abs(offset - default_off) > 1e-12
            has_slot2 = slot2_idx != 255 and scale2 != 0.0
            has_flags = flags_u64 != 0
            has_kw = kw_u32 != 0
            has_tags = tag_len > 0

            pack_byte = scale_mode
            if has_offset:
                pack_byte |= 1 << 2
            if has_slot2:
                pack_byte |= 1 << 3
            if has_flags:
                pack_byte |= 1 << 4
            if has_kw:
                pack_byte |= 1 << 5
            if has_tags:
                pack_byte |= 1 << 6
            if has_global:
                pack_byte |= 1 << 7

            mod_bytes.extend(struct.pack("<HBB", stat_id, mod_type, pack_byte))
            if scale_mode == 3:
                mod_bytes.extend(struct.pack("<Bf", slot_idx, scale))
            if has_offset:
                mod_bytes.extend(struct.pack("<f", offset))
            if has_slot2:
                mod_bytes.extend(struct.pack("<Bf", slot2_idx, scale2))
            if has_flags:
                _put_varuint(mod_bytes, flags_u64)
            if has_kw:
                _put_varuint(mod_bytes, kw_u32)
            if has_tags:
                _put_varuint(mod_bytes, tag_start)
                mod_bytes.append(tag_len)
            n_mod_defs += 1

        tpl_flags = 0
        if tpl.get("is_meta"):
            tpl_flags |= 1 << 0
        if tpl.get("has_list"):
            tpl_flags |= 1 << 1
        if tpl.get("has_unsup_tag"):
            tpl_flags |= 1 << 2

        tpl_bytes.append(p_len)
        _put_varuint(tpl_bytes, len(suffix))
        tpl_bytes.extend(suffix)
        _put_varuint(tpl_bytes, mod_start)
        tpl_bytes.extend(struct.pack("<BBB", len(mods_list), int(tpl["num_slots"]), tpl_flags))

        compact_templates_json.append(tpl)

    # 3. Encode front-coded string tables
    stat_table_bytes = _encode_front_coded_strings(stat_names)
    var_table_bytes = _encode_front_coded_strings(var_names)
    base_type_bytes = _encode_front_coded_strings(base_types)
    base_subtype_bytes = _encode_front_coded_strings(base_sub_types)
    rune_line_table_bytes = _encode_front_coded_strings(rune_lines)

    # 4. Encode Base Items compactly (front-coded names + interned type/subtype + u16 fixed-point stats)
    base_bytes = bytearray()
    prev_bname = b""
    for b in bases:
        nb = b["name"].encode("utf-8")
        mp = min(255, len(prev_bname), len(nb))
        pl = 0
        while pl < mp and prev_bname[pl] == nb[pl]:
            pl += 1
        suf = nb[pl:]
        prev_bname = nb

        kind_flags = 0
        if b["is_weapon"]:
            kind_flags |= 1 << 0
        if b["is_armour"]:
            kind_flags |= 1 << 1
        if b["is_caster"]:
            kind_flags |= 1 << 2
        if b["is_shield"]:
            kind_flags |= 1 << 3
        if b["is_two_handed"]:
            kind_flags |= 1 << 4
        if b["spirit"] > 0:
            kind_flags |= 1 << 5
        if b["charm_limit"] > 0:
            kind_flags |= 1 << 6
        if b["req_level"] or b["req_str"] or b["req_dex"] or b["req_int"]:
            kind_flags |= 1 << 7

        base_bytes.append(pl)
        _put_varuint(base_bytes, len(suf))
        base_bytes.extend(suf)
        base_bytes.extend(struct.pack(
            "<BBBBB",
            type_to_id[b["type"]] & 0xFF,
            subtype_to_id[b["sub_type"]] & 0xFF,
            kind_flags,
            b["quality"] & 0xFF,
            b["socket_limit"] & 0xFF,
        ))

        if b["is_weapon"]:
            w = b["weapon"]
            # First 10 + range are integer damage/range (u16), crit/rate/reload are fixed-point *100 (u16)
            w_vals = (
                int(round(w["phys_min"])), int(round(w["phys_max"])),
                int(round(w["fire_min"])), int(round(w["fire_max"])),
                int(round(w["cold_min"])), int(round(w["cold_max"])),
                int(round(w["light_min"])), int(round(w["light_max"])),
                int(round(w["chaos_min"])), int(round(w["chaos_max"])),
                int(round(w["crit_base"] * 100.0)),
                int(round(w["attack_rate_base"] * 100.0)),
                int(round(w["range"])),
                int(round(w["reload_time_base"] * 100.0)),
            )
            w_mask = 0
            for bit, val in enumerate(w_vals):
                if val != 0:
                    w_mask |= 1 << bit
            base_bytes.extend(struct.pack("<H", w_mask))
            for bit, val in enumerate(w_vals):
                if w_mask & (1 << bit):
                    base_bytes.extend(struct.pack("<H", max(0, min(65535, val))))

        if b["is_armour"]:
            a = b["armour"]
            # armour/evasion/es/ward/block are integer (u16); movement_penalty is *1000 (u16)
            a_vals = (
                int(round(a["armour"])),
                int(round(a["evasion"])),
                int(round(a["energy_shield"])),
                int(round(a["ward"])),
                int(round(a["block_chance"])),
                int(round(a["movement_penalty"] * 1000.0)),
            )
            a_mask = 0
            for bit, val in enumerate(a_vals):
                if val != 0:
                    a_mask |= 1 << bit
            base_bytes.append(a_mask)
            for bit, val in enumerate(a_vals):
                if a_mask & (1 << bit):
                    base_bytes.extend(struct.pack("<H", max(0, min(65535, val))))

        if kind_flags & (1 << 5):
            base_bytes.extend(struct.pack("<H", int(b["spirit"]) & 0xFFFF))
        if kind_flags & (1 << 6):
            base_bytes.append(int(b["charm_limit"]) & 0xFF)
        if kind_flags & (1 << 7):
            base_bytes.extend(struct.pack(
                "<BHHH",
                int(b["req_level"]) & 0xFF,
                int(b["req_str"]) & 0xFFFF,
                int(b["req_dex"]) & 0xFFFF,
                int(b["req_int"]) & 0xFFFF,
            ))

    # 5. Encode Runes (front-coded rune names + u16 indices into deduplicated rune_lines pool)
    rune_bytes = bytearray()
    rune_slot_bytes = bytearray()
    n_rune_slots = 0
    prev_rname = b""
    for r in runes:
        rn = r["name"].encode("utf-8")
        mp = min(255, len(prev_rname), len(rn))
        pl = 0
        while pl < mp and prev_rname[pl] == rn[pl]:
            pl += 1
        suf = rn[pl:]
        prev_rname = rn
        slots = r["slots"]
        rune_bytes.append(pl)
        _put_varuint(rune_bytes, len(suf))
        rune_bytes.extend(suf)
        rune_bytes.extend(struct.pack("<HB", n_rune_slots & 0xFFFF, len(slots) & 0xFF))
        for sl in slots:
            sb = sl["slot"].encode("utf-8")
            kind = AUGMENT_KIND_CODE.get(sl["kind"], 3)
            lines = sl["lines"]
            rune_slot_bytes.append(len(sb))
            rune_slot_bytes.extend(sb)
            rune_slot_bytes.extend(struct.pack("<BBB", kind, int(sl["level_req"]) & 0xFF, len(lines) & 0xFF))
            for ln in lines:
                rune_slot_bytes.extend(struct.pack("<H", rune_line_to_id[ln] & 0xFFFF))
            n_rune_slots += 1

    header = struct.pack(
        "<8sIIIIIIIIIIIII",
        BIN_MAGIC,
        BIN_VERSION,
        len(stat_names),
        len(var_names),
        len(base_types),
        len(base_sub_types),
        len(rune_lines),
        len(templates),
        n_mod_defs,
        n_tag_defs,
        len(bases),
        len(runes),
        n_rune_slots,
        0,
    )

    raw_binary = bytes(
        header
        + stat_table_bytes
        + var_table_bytes
        + base_type_bytes
        + base_subtype_bytes
        + rune_line_table_bytes
        + tag_bytes
        + mod_bytes
        + tpl_bytes
        + base_bytes
        + rune_bytes
        + rune_slot_bytes
    )
    lz4_payload = lz4_block_compress(raw_binary)
    # Self-verify bit-exact LZ4 round-trip before emitting!
    if lz4_block_decompress(lz4_payload, len(raw_binary)) != raw_binary:
        raise RuntimeError("LZ4 round-trip verification failed")
    binary = struct.pack("<8sI", BIN_LZ4_MAGIC, len(raw_binary)) + lz4_payload

    summary = {
        "format": "POE2PZ1",
        "version": BIN_VERSION,
        "pob_tree_version": raw["pob_tree_version"],
        "unique_templates": len(templates),
        "n_stats": len(stat_names),
        "n_vars": len(var_names),
        "n_mod_defs": n_mod_defs,
        "n_tag_defs": n_tag_defs,
        "bases_count": len(bases),
        "runes_count": len(runes),
        "rune_slots_count": n_rune_slots,
        "linear_failures": raw["linear_failures"],
        "raw_binary_bytes": len(raw_binary),
        "binary_bytes": len(binary),
        "binary_sha256": hashlib.sha256(binary).hexdigest(),
        "section_bytes": {
            "header": len(header),
            "stats": len(stat_table_bytes),
            "vars": len(var_table_bytes),
            "base_types": len(base_type_bytes) + len(base_subtype_bytes),
            "rune_lines": len(rune_line_table_bytes),
            "tags": len(tag_bytes),
            "mods": len(mod_bytes),
            "templates": len(tpl_bytes),
            "bases": len(base_bytes),
            "runes": len(rune_bytes) + len(rune_slot_bytes),
        },
        "coverage": raw["coverage"],
        "stat_names": stat_names,
        "var_names": var_names,
        "templates": compact_templates_json,
        "bases": bases,
        "runes": runes,
    }
    return binary, summary


def generate_paste_tables(
    *,
    pob_root: Path | None = None,
    out_bin: Path | None = DEFAULT_OUT_BIN,
    out_json: Path | None = DEFAULT_OUT_JSON,
    write_files: bool = True,
) -> dict[str, Any]:
    """Run extraction, binary compilation, and optional deterministic file output."""
    root = resolve_pob_root(str(pob_root) if pob_root else None)
    raw = run_pob_extractor(root)
    binary, summary = encode_paste_binary(raw)

    if write_files:
        if out_bin is not None:
            out_bin.parent.mkdir(parents=True, exist_ok=True)
            out_bin.write_bytes(binary)
        if out_json is not None:
            out_json.parent.mkdir(parents=True, exist_ok=True)
            out_json.write_text(
                json.dumps(summary, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                encoding="utf-8",
            )
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Auto-generate PoE2 #-normalized paste-checker template trie from PoB2 Preview data."
    )
    parser.add_argument("--pob-root", default=None, help="Path to PoB2 Preview checkout.")
    parser.add_argument("--out-bin", default=str(DEFAULT_OUT_BIN), help="Output binary path (.bin).")
    parser.add_argument("--out-json", default=str(DEFAULT_OUT_JSON), help="Output JSON path (.json).")
    parser.add_argument("--no-write", action="store_true", help="Run extraction & report stats without writing files.")
    parser.add_argument("--quiet", action="store_true", help="Suppress verbose section breakdown.")
    args = parser.parse_args(argv)

    summary = generate_paste_tables(
        pob_root=Path(args.pob_root) if args.pob_root else None,
        out_bin=Path(args.out_bin) if args.out_bin else None,
        out_json=Path(args.out_json) if args.out_json else None,
        write_files=not args.no_write,
    )

    if not args.quiet:
        comb = summary["coverage"]["Combined_ModItem_ModRunes_Uniques"]
        print(
            f"Generated PoE2 paste template table (tree={summary['pob_tree_version']}): "
            f"{summary['unique_templates']:,} unique templates, "
            f"{summary['n_mod_defs']:,} mod defs, {summary['n_tag_defs']:,} tag defs, "
            f"{summary['bases_count']:,} bases, {summary['runes_count']:,} runes"
        )
        print(
            f"Binary size: {summary['binary_bytes']:,} bytes ({summary['binary_bytes']/1024:.1f} KiB) "
            f"SHA256={summary['binary_sha256'][:16]}..."
        )
        print("Section bytes:", summary["section_bytes"])
        print(
            f"Combined ModItem+ModRunes+Uniques coverage: "
            f"{comb['exact_roundtrip_lines']}/{comb['pob_parseable_lines']} "
            f"PoB2-parseable lines ({comb['pob_parseable_coverage_pct']:.2f}%), "
            f"{comb['matched_lines']}/{comb['total_lines']} raw lines ({comb['raw_line_coverage_pct']:.2f}%)"
        )
        for src in ("ModItem", "ModRunes", "Uniques", "Bases", "Corruption", "Desecrated", "Jewel"):
            c = summary["coverage"].get(src)
            if c and c["total_lines"] > 0:
                print(
                    f"  {src:12s}: {c['exact_roundtrip_lines']:4d}/{c['pob_parseable_lines']:4d} "
                    f"PoB2-parseable ({c['pob_parseable_coverage_pct']:6.2f}%) | "
                    f"{c['matched_lines']:4d}/{c['total_lines']:4d} raw ({c['raw_line_coverage_pct']:6.2f}%)"
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
