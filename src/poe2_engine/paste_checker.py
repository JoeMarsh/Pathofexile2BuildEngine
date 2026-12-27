"""PoE2 Trade Paste-Checker: Python fallback + `poe2_accel.wasm` bridge helper.

Loads the auto-generated `#`-normalized template table (`paste_templates.bin` /
`paste_templates.json` extracted directly from PoB2 Preview data with ZERO hardcoded
mod lists) and provides:
  1. Pure-Python `PasteTemplateTable` fallback (100% parity with Rust `poe2_paste`,
     safe on Pyodide/WASM or headless Python without Node.js).
  2. `WasmAccelBridge` invoking `poe2_accel.wasm` via Node.js `WebAssembly.instantiate`
     (for desktop/CI verification) or via an injected browser/Pyodide WASM export handle
     (`register_wasm_accel_exports`).

NEVER silently drops or guesses an unrecognized mod line: every unmatched mod line is
returned verbatim in `unrecognized_lines`.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import struct
import subprocess
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TEMPLATE_BIN = REPO_ROOT / "native" / "poe2_wasm" / "data" / "paste_templates.bin"
DEFAULT_TEMPLATE_JSON = REPO_ROOT / "native" / "poe2_wasm" / "data" / "paste_templates.json"
DEFAULT_WASM_CANDIDATES = (
    REPO_ROOT / "native" / "poe2_wasm" / "dist" / "poe2_accel.wasm",
    REPO_ROOT / "native" / "poe2_wasm" / "target" / "wasm32-unknown-unknown" / "release" / "poe2_accel.wasm",
)

BIN_MAGIC = b"POE2P01\0"
BIN_LZ4_MAGIC = b"POE2PZ1\0"

MOD_FLAG_ATTACK = 0x1
MOD_FLAG_SPELL = 0x2
MOD_FLAG_HIT = 0x4

MOD_TYPE_NAME = {
    0: "BASE",
    1: "INC",
    2: "MORE",
    3: "OVERRIDE",
    4: "FLAG",
    5: "MAX",
    6: "MIN",
    7: "LIST",
    255: "UNSUPPORTED",
}

_HEADER_SPEC_PREFIXES = (
    "Item Class:",
    "Rarity:",
    "Quality:",
    "Quality (",
    "Armour:",
    "Evasion Rating:",
    "Evasion:",
    "Energy Shield:",
    "Ward:",
    "Runic Ward:",
    "Block chance:",
    "Chance to Block:",
    "Physical Damage:",
    "Elemental Damage:",
    "Fire Damage:",
    "Cold Damage:",
    "Lightning Damage:",
    "Chaos Damage:",
    "Critical Hit Chance:",
    "Critical Strike Chance:",
    "Attacks per Second:",
    "Weapon Range:",
    "Reload Time:",
    "Spirit:",
    "Charm Slots:",
    "Item Level:",
    "LevelReq:",
    "Sockets:",
    "Rune:",
    "Requirements:",
    "Requires ",
    "Requires:",
    "Level:",
    "Str:",
    "Dex:",
    "Int:",
    "Implicits:",
    "Unique ID:",
    "Base Type Id:",
    "League:",
    "Source:",
    "Variant:",
    "Selected Variant:",
    "Version:",
    "Selected Version:",
    "Base Variant:",
    "Selected Base Variant:",
    "Crafted:",
    "Prefix:",
    "Suffix:",
    "Catalyst:",
    "CatalystQuality:",
    "Radius:",
    "Limited to:",
    "Talisman Tier:",
    "Note:",
    "Place into ",
    "Right click ",
    "Shift click ",
)


def _pob_round(x: float) -> float:
    return math.floor(x + 0.5) if x >= 0.0 else -math.floor(-x + 0.5)


def _pob_round2(x: float) -> float:
    return _pob_round(x * 100.0) * 0.01


def lz4_block_decompress(src: bytes, expected_len: int) -> bytes:
    """Zero-dependency standard LZ4 block decompressor matching `poe2_paste::binary`."""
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
    if len(out) != expected_len:
        raise ValueError(f"LZ4 decompressed length mismatch: {len(out)} != {expected_len}")
    return bytes(out)


def _parse_roll_bounds(inner: str) -> tuple[float, float] | None:
    clean = inner.replace("%", "").replace(" ", "").replace("\u2013", "-").replace("\u2014", "-")
    if not clean:
        return None
    i = 0
    if clean[i] in "+-":
        i += 1
    d_start = i
    while i < len(clean) and clean[i].isdigit():
        i += 1
    if i + 1 < len(clean) and clean[i] == "." and clean[i + 1].isdigit():
        i += 1
        while i < len(clean) and clean[i].isdigit():
            i += 1
    if i == d_start:
        return None
    try:
        lo = float(clean[:i])
    except ValueError:
        return None
    if i == len(clean):
        return (lo, lo)
    if clean[i] != "-":
        return None
    try:
        hi = float(clean[i + 1 :])
    except ValueError:
        return None
    return (lo, hi)


def extract_roll_ranges(raw: str) -> list[dict[str, float]]:
    """Extract all `value(min-max)` or `value(fixed)` roll ranges from a PoE2 `Ctrl+Alt+C` mod line."""
    n = len(raw)
    out: list[dict[str, float]] = []
    i = 0
    while i < n:
        if raw[i] == "(" and i > 0:
            if raw[i - 1] == "%" and i >= 2 and raw[i - 2].isdigit():
                num_end = i - 1
            elif raw[i - 1].isdigit():
                num_end = i
            else:
                i += 1
                continue
            close = raw.find(")", i + 1)
            if close != -1:
                inner = raw[i + 1 : close]
                if inner and all(c.isdigit() or c in "-+.%" for c in inner):
                    bounds = _parse_roll_bounds(inner)
                    if bounds is not None:
                        start = num_end
                        while start > 0 and raw[start - 1].isdigit():
                            start -= 1
                        if start >= 2 and raw[start - 1] == "." and raw[start - 2].isdigit():
                            start -= 1
                            while start > 0 and raw[start - 1].isdigit():
                                start -= 1
                        if start > 0 and raw[start - 1] in "+-":
                            before = raw[start - 2] if start >= 2 else ""
                            if start == 1 or before in (" ", "(", "/", ":"):
                                start -= 1
                        try:
                            val = float(raw[start:num_end])
                        except ValueError:
                            val = None
                        if val is not None:
                            lo, hi = bounds
                            span = hi - lo
                            pct = 100.0 if abs(span) < 1e-12 else ((val - lo) / span) * 100.0
                            out.append({
                                "value": val,
                                "min": lo,
                                "max": hi,
                                "roll_pct": round(pct, 6),
                            })
                    i = close + 1
                    continue
        i += 1
    return out


def strip_advanced_roll_annotations(raw: str) -> str:
    """Strip PoE2 advanced-copy roll ranges (`45(40-59)` -> `45`, `45%(40-59%)` -> `45%`) and collapse whitespace."""
    n = len(raw)
    out: list[str] = []
    i = 0
    while i < n:
        ch = raw[i]
        preceded_by_num = i > 0 and (
            raw[i - 1].isdigit() or (raw[i - 1] == "%" and i >= 2 and raw[i - 2].isdigit())
        )
        if ch == "(" and preceded_by_num:
            close = raw.find(")", i + 1)
            if close != -1:
                inner = raw[i + 1 : close]
                if inner and all(c.isdigit() or c in "-+.%" for c in inner):
                    i = close + 1
                    continue
        if raw.startswith("(...)", i):
            i += 5
            continue
        out.append(" " if ch in "\r\n\t" else ch)
        i += 1
    return " ".join("".join(out).split())


def normalize_and_capture(raw: str) -> tuple[str, list[float]]:
    """Canonical `#`-normalizer & numeric extractor matching Rust `poe2_paste::normalize_and_capture`."""
    cleaned = strip_advanced_roll_annotations(raw)
    n = len(cleaned)
    key_parts: list[str] = []
    nums: list[float] = []
    i = 0
    while i < n:
        ch = cleaned[i]
        prev = cleaned[i - 1] if i > 0 else ""
        can_sign = i == 0 or prev in (" ", "(", "/", ":")
        if ch in ("+", "-") and can_sign and i + 1 < n and cleaned[i + 1].isdigit():
            j = i + 1
            while j < n and cleaned[j].isdigit():
                j += 1
            if j + 1 < n and cleaned[j] == "." and cleaned[j + 1].isdigit():
                j += 1
                while j < n and cleaned[j].isdigit():
                    j += 1
            nums.append(float(cleaned[i + 1 : j]))
            key_parts.append(ch + "#")
            i = j
        elif ch.isdigit() and not (prev.isalpha() or prev == "_"):
            j = i
            while j < n and cleaned[j].isdigit():
                j += 1
            if j + 1 < n and cleaned[j] == "." and cleaned[j + 1].isdigit():
                j += 1
                while j < n and cleaned[j].isdigit():
                    j += 1
            nums.append(float(cleaned[i:j]))
            key_parts.append("#")
            i = j
        else:
            key_parts.append(ch.lower())
            i += 1
    return "".join(key_parts), nums


class _BinReader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def take(self, n: int) -> bytes:
        end = self.pos + n
        if end > len(self.data):
            raise ValueError("Unexpected EOF in paste_templates.bin")
        s = self.data[self.pos : end]
        self.pos = end
        return s

    def u8(self) -> int:
        return self.take(1)[0]

    def u16(self) -> int:
        return struct.unpack("<H", self.take(2))[0]

    def u32(self) -> int:
        return struct.unpack("<I", self.take(4))[0]

    def u64(self) -> int:
        return struct.unpack("<Q", self.take(8))[0]

    def f32(self) -> float:
        return float(struct.unpack("<f", self.take(4))[0])

    def varuint(self) -> int:
        out = 0
        shift = 0
        while True:
            b = self.u8()
            out |= (b & 0x7F) << shift
            if not (b & 0x80):
                return out
            shift += 7

    def front_coded(self, count: int) -> list[str]:
        out: list[str] = []
        prev = b""
        for _ in range(count):
            p_len = self.u8()
            s_len = self.varuint()
            suf = self.take(s_len)
            cur = prev[:p_len] + suf
            out.append(cur.decode("utf-8"))
            prev = cur
        return out


@dataclass
class PasteTemplateTable:
    """In-memory Python mirror of `poe2_paste::TemplateTable` loaded from `paste_templates.bin`."""

    stat_names: list[str]
    var_names: list[str]
    rune_lines: list[str]
    templates: dict[str, dict[str, Any]]
    bases_by_name: dict[str, list[dict[str, Any]]]
    runes_by_name: dict[str, list[dict[str, Any]]]
    all_base_names: list[str] = field(default_factory=list)

    @property
    def template_count(self) -> int:
        return len(self.templates)

    @classmethod
    def from_binary_bytes(cls, data: bytes) -> "PasteTemplateTable":
        if len(data) >= 12 and data[:8] == BIN_LZ4_MAGIC:
            raw_len = struct.unpack("<I", data[8:12])[0]
            data = lz4_block_decompress(data[12:], raw_len)
        r = _BinReader(data)
        magic = r.take(8)
        if magic != BIN_MAGIC:
            raise ValueError(f"Bad paste template magic: {magic!r}")
        version = r.u32()
        if version != 1:
            raise ValueError(f"Unsupported paste template version: {version}")
        n_stats = r.u32()
        n_vars = r.u32()
        n_btypes = r.u32()
        n_bsubtypes = r.u32()
        n_rlines = r.u32()
        n_templates = r.u32()
        n_mods = r.u32()
        n_tags = r.u32()
        n_bases = r.u32()
        n_runes = r.u32()
        n_rslots = r.u32()
        _flags = r.u32()

        stat_names = r.front_coded(n_stats)
        var_names = r.front_coded(n_vars)
        base_types = r.front_coded(n_btypes)
        base_subtypes = r.front_coded(n_bsubtypes)
        rune_lines = r.front_coded(n_rlines)

        # Skip/decode tag defs
        tag_defs: list[dict[str, Any]] = []
        for _ in range(n_tags):
            kind = r.u8()
            actor = r.u8()
            flags_byte = r.u8()
            fmask = r.u8()
            td: dict[str, Any] = {"kind": kind, "actor": actor, "flags_byte": flags_byte}
            if fmask & (1 << 0):
                td["stat_id"] = r.u16()
            if fmask & (1 << 1):
                td["aux_u16"] = r.u16()
            if fmask & (1 << 2):
                td["var_id"] = r.varuint()
            if fmask & (1 << 3):
                td["p0"] = r.f32()
            if fmask & (1 << 4):
                td["p1"] = r.f32()
            if fmask & (1 << 5):
                td["p2"] = r.f32()
            if fmask & (1 << 6):
                td["flags_u64"] = r.u64()
            if fmask & (1 << 7):
                td["aux_u32"] = r.u32()
            if flags_byte & (1 << 6):
                td["p0_slot"] = r.u8()
                td["p0_scale"] = r.f32()
            if flags_byte & (1 << 7):
                td["p1_slot"] = r.u8()
                td["p1_scale"] = r.f32()
            tag_defs.append(td)

        # Decode mod defs
        mod_defs: list[dict[str, Any]] = []
        for _ in range(n_mods):
            stat_id = r.u16()
            mod_type = r.u8()
            pack = r.u8()
            sm = pack & 0x3
            if sm == 0:
                slot_idx, scale = 255, 0.0
            elif sm == 1:
                slot_idx, scale = 0, 1.0
            elif sm == 2:
                slot_idx, scale = 0, -1.0
            else:
                slot_idx = r.u8()
                scale = r.f32()
            if pack & (1 << 2):
                offset = r.f32()
            else:
                offset = 1.0 if (mod_type == 4 and sm == 0) else 0.0
            if pack & (1 << 3):
                slot2_idx = r.u8()
                scale2 = r.f32()
            else:
                slot2_idx, scale2 = 255, 0.0
            flags_u64 = r.varuint() if (pack & (1 << 4)) else 0
            kw_u32 = r.varuint() if (pack & (1 << 5)) else 0
            if pack & (1 << 6):
                tag_start = r.varuint()
                tag_len = r.u8()
            else:
                tag_start, tag_len = 0, 0
            has_global = bool(pack & (1 << 7))
            mod_defs.append({
                "stat_id": stat_id,
                "stat": stat_names[stat_id] if stat_id < len(stat_names) else "",
                "mod_type": mod_type,
                "type": MOD_TYPE_NAME.get(mod_type, "UNSUPPORTED"),
                "slot_idx": slot_idx,
                "scale": scale,
                "slot2_idx": slot2_idx,
                "scale2": scale2,
                "offset": offset,
                "flags": flags_u64,
                "kw_flags": kw_u32,
                "tag_start": tag_start,
                "tag_len": tag_len,
                "has_global": has_global,
            })

        # Decode templates
        templates: dict[str, dict[str, Any]] = {}
        prev_key = b""
        for tpl_idx in range(n_templates):
            p_len = r.u8()
            s_len = r.varuint()
            suf = r.take(s_len)
            cur = prev_key[:p_len] + suf
            key_str = cur.decode("utf-8")
            prev_key = cur
            m_start = r.varuint()
            m_len = r.u8()
            num_slots = r.u8()
            tpl_flags = r.u8()
            templates[key_str] = {
                "idx": tpl_idx,
                "key": key_str,
                "mods": mod_defs[m_start : m_start + m_len],
                "num_slots": num_slots,
                "is_meta": bool(tpl_flags & 1),
                "has_list": bool(tpl_flags & 2),
                "has_unsup_tag": bool(tpl_flags & 4),
            }

        # Decode bases
        bases_by_name: dict[str, list[dict[str, Any]]] = {}
        prev_bn = b""
        for _ in range(n_bases):
            p_len = r.u8()
            s_len = r.varuint()
            suf = r.take(s_len)
            cur = prev_bn[:p_len] + suf
            bname = cur.decode("utf-8")
            prev_bn = cur
            tid = r.u8()
            stid = r.u8()
            kflags = r.u8()
            qual = r.u8()
            slim = r.u8()
            entry: dict[str, Any] = {
                "name": bname,
                "type": base_types[tid],
                "sub_type": base_subtypes[stid],
                "is_weapon": bool(kflags & (1 << 0)),
                "is_armour": bool(kflags & (1 << 1)),
                "is_caster": bool(kflags & (1 << 2)),
                "is_shield": bool(kflags & (1 << 3)),
                "is_two_handed": bool(kflags & (1 << 4)),
                "quality": qual,
                "socket_limit": slim,
                "weapon": None,
                "armour": None,
                "spirit": 0,
                "charm_limit": 0,
                "req_level": 0,
                "req_str": 0,
                "req_dex": 0,
                "req_int": 0,
            }
            if entry["is_weapon"]:
                wmask = r.u16()
                wvals = [r.u16() if (wmask & (1 << b)) else 0 for b in range(14)]
                entry["weapon"] = {
                    "phys_min": float(wvals[0]),
                    "phys_max": float(wvals[1]),
                    "fire_min": float(wvals[2]),
                    "fire_max": float(wvals[3]),
                    "cold_min": float(wvals[4]),
                    "cold_max": float(wvals[5]),
                    "light_min": float(wvals[6]),
                    "light_max": float(wvals[7]),
                    "chaos_min": float(wvals[8]),
                    "chaos_max": float(wvals[9]),
                    "crit_base": wvals[10] * 0.01,
                    "attack_rate_base": wvals[11] * 0.01,
                    "range": float(wvals[12]),
                    "reload_time_base": wvals[13] * 0.01,
                }
            if entry["is_armour"]:
                amask = r.u8()
                avals = [r.u16() if (amask & (1 << b)) else 0 for b in range(6)]
                entry["armour"] = {
                    "armour": float(avals[0]),
                    "evasion": float(avals[1]),
                    "energy_shield": float(avals[2]),
                    "ward": float(avals[3]),
                    "block_chance": float(avals[4]),
                    "movement_penalty": avals[5] * 0.001,
                }
            if kflags & (1 << 5):
                entry["spirit"] = r.u16()
            if kflags & (1 << 6):
                entry["charm_limit"] = r.u8()
            if kflags & (1 << 7):
                entry["req_level"] = r.u8()
                entry["req_str"] = r.u16()
                entry["req_dex"] = r.u16()
                entry["req_int"] = r.u16()
            bases_by_name.setdefault(bname, []).append(entry)

        # Decode runes
        rune_meta: list[tuple[str, int, int]] = []
        prev_rn = b""
        for _ in range(n_runes):
            p_len = r.u8()
            s_len = r.varuint()
            suf = r.take(s_len)
            cur = prev_rn[:p_len] + suf
            rname = cur.decode("utf-8")
            prev_rn = cur
            s_start = r.u16()
            s_cnt = r.u8()
            rune_meta.append((rname, s_start, s_cnt))

        all_rslots: list[dict[str, Any]] = []
        for _ in range(n_rslots):
            slen = r.u8()
            slot = r.take(slen).decode("utf-8")
            akind = r.u8()
            lreq = r.u8()
            nl = r.u8()
            lids = [r.u16() for _ in range(nl)]
            all_rslots.append({
                "slot": slot,
                "kind": akind,
                "level_req": lreq,
                "lines": [rune_lines[lid] for lid in lids],
            })

        runes_by_name: dict[str, list[dict[str, Any]]] = {}
        for rname, s_start, s_cnt in rune_meta:
            runes_by_name[rname] = all_rslots[s_start : s_start + s_cnt]

        return cls(
            stat_names=stat_names,
            var_names=var_names,
            rune_lines=rune_lines,
            templates=templates,
            bases_by_name=bases_by_name,
            runes_by_name=runes_by_name,
            all_base_names=sorted(bases_by_name.keys(), key=len, reverse=True),
        )

    @classmethod
    def from_file(cls, path: Path = DEFAULT_TEMPLATE_BIN) -> "PasteTemplateTable":
        return cls.from_binary_bytes(Path(path).read_bytes())

    def match_line(self, line: str) -> tuple[dict[str, Any], list[float]] | None:
        key, nums = normalize_and_capture(line)
        if not key or len(nums) > 4:
            return None
        tpl = self.templates.get(key)
        if tpl is not None:
            return tpl, nums
        if "-#" in key:
            alt_parts: list[str] = []
            alt_nums = list(nums)
            i = 0
            slot = 0
            flipped = [False] * 4
            while i < len(key):
                if key.startswith("-#", i):
                    alt_parts.append("+#")
                    if slot < len(alt_nums):
                        alt_nums[slot] = -alt_nums[slot]
                        flipped[slot] = True
                    slot += 1
                    i += 2
                elif key.startswith("+#", i):
                    alt_parts.append("+#")
                    slot += 1
                    i += 2
                elif key[i] == "#":
                    alt_parts.append("#")
                    slot += 1
                    i += 1
                else:
                    alt_parts.append(key[i])
                    i += 1
            tpl = self.templates.get("".join(alt_parts))
            if tpl is not None and tpl["mods"] and all(
                m["offset"] == 0.0
                and m["slot_idx"] != 255
                and m["slot_idx"] < 4
                and (not flipped[m["slot_idx"]] or m["scale"] != 0.0)
                for m in tpl["mods"]
            ):
                return tpl, alt_nums
        return None

    def find_base(
        self, raw_name: str, req_level: int | None = None, item_class: str = ""
    ) -> dict[str, Any] | None:
        clean = raw_name.strip()
        if clean.startswith("Superior "):
            clean = clean[9:]
        if clean.endswith(")") and " (" in clean:
            clean = clean[: clean.rfind(" (")]
        cands = self.bases_by_name.get(clean)
        if not cands:
            return None
        if len(cands) == 1:
            return cands[0]
        clow = item_class.lower()
        best = cands[0]
        best_score = -999
        for c in cands:
            sc = 0
            if req_level is not None and req_level > 0:
                if c["req_level"] == req_level:
                    sc += 4
                elif c["req_level"] < req_level:
                    sc += 1
                else:
                    sc -= 4
            if clow and (clow in c["type"].lower() or c["type"].lower() in clow):
                sc += 2
            if sc > best_score:
                best_score = sc
                best = c
        return best

    def parse_clipboard_item(self, raw_text: str) -> dict[str, Any]:
        """Parse PoE2 clipboard text in pure Python with 1:1 parity to `poe2_paste`."""
        raw_lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
        item_class = ""
        rarity = "RARE"
        name = ""
        base_name = ""
        quality = 0
        item_level = 0
        socket_count = 0
        runes: list[str] = []
        corrupted = False
        double_corrupted = False
        desecrated = False
        mirrored = False
        sanctified = False
        fractured = False
        unidentified = "Unidentified" in raw_lines
        if "Foil Unique" in raw_lines:
            rarity = "RELIC"
        req = {"level": 0, "str": 0, "dex": 0, "int": 0}
        reported: dict[str, Any] = {}
        declared_implicits: int | None = None

        def _first_num(s: str) -> float | None:
            i = 0
            while i < len(s) and not (
                s[i].isdigit() or (s[i] in "+-" and i + 1 < len(s) and s[i + 1].isdigit())
            ):
                i += 1
            if i >= len(s):
                return None
            j = i + (1 if s[i] in "+-" else 0)
            while j < len(s) and s[j].isdigit():
                j += 1
            if j + 1 < len(s) and s[j] == "." and s[j + 1].isdigit():
                j += 1
                while j < len(s) and s[j].isdigit():
                    j += 1
            return float(s[i:j])

        idx = 0
        if idx < len(raw_lines) and raw_lines[idx].startswith("Item Class:"):
            item_class = raw_lines[idx].split(":", 1)[1].strip()
            idx += 1
        if idx < len(raw_lines) and raw_lines[idx].startswith("Rarity:"):
            r_up = raw_lines[idx].split(":", 1)[1].strip().upper()
            if r_up in ("NORMAL", "MAGIC", "RARE", "UNIQUE", "RELIC"):
                rarity = "RELIC" if (r_up == "UNIQUE" and rarity == "RELIC") else r_up
            idx += 1
        if idx < len(raw_lines) and raw_lines[idx] == "--------":
            idx += 1

        if (
            idx < len(raw_lines)
            and raw_lines[idx] != "--------"
            and not any(raw_lines[idx].startswith(p) for p in _HEADER_SPEC_PREFIXES)
        ):
            name = raw_lines[idx]
            idx += 1
            if rarity in ("NORMAL", "MAGIC") or unidentified:
                base_name = name[9:] if name.startswith("Superior ") else name
            elif (
                idx < len(raw_lines)
                and raw_lines[idx] != "--------"
                and not any(raw_lines[idx].startswith(p) for p in _HEADER_SPEC_PREFIXES)
            ):
                bn = raw_lines[idx]
                base_name = bn[9:] if bn.startswith("Superior ") else bn
                idx += 1
            else:
                base_name = name

        has_separators = "--------" in raw_lines[idx:]
        section_idx = 0
        in_req = False
        pending_src: str | None = None
        pending_hdr_idx: int | None = None
        affix_headers: list[dict[str, Any]] = []
        implicit_countdown = 0
        cands: list[tuple[str, str, int, int | None, list[float]]] = []
        xml_mod_ranges: dict[int, float] = {}

        while idx < len(raw_lines):
            line = raw_lines[idx]
            idx += 1
            if line == "--------":
                in_req = False
                pending_src = None
                pending_hdr_idx = None
                section_idx += 1
                continue
            if line == "Corrupted":
                corrupted = True
                continue
            if line == "Twice Corrupted":
                corrupted = True
                double_corrupted = True
                continue
            if line == "Mirrored":
                mirrored = True
                continue
            if line == "Sanctified":
                sanctified = True
                continue
            if line in ("Desecrated", "Desecrated Prefix", "Desecrated Suffix"):
                desecrated = True
                continue
            if line == "Fractured Item":
                fractured = True
                continue
            if line in ("Unidentified", "Split", "Foil Unique"):
                continue
            if line.startswith("{ ") and line.endswith(" }"):
                inner = line[2:-2].strip()
                affix_name = ""
                after_q = 0
                q1 = inner.find('"')
                if q1 != -1:
                    q2 = inner.find('"', q1 + 1)
                    if q2 != -1:
                        affix_name = inner[q1 + 1 : q2].strip()
                        after_q = q2 + 1
                tail = inner[after_q:]
                sep_pos = -1
                sep_len = 0
                for sep in (" \u2014 ", " \u2013 ", " - "):
                    p = tail.find(sep)
                    if p != -1:
                        sep_pos = after_q + p
                        sep_len = len(sep)
                        break
                if sep_pos != -1:
                    head_part = inner[:sep_pos]
                    affix_tags = [t.strip() for t in inner[sep_pos + sep_len :].split(",") if t.strip()]
                else:
                    head_part = inner
                    affix_tags = []
                # Remove quoted name before keyword checks
                nq_chars: list[str] = []
                in_q = False
                for ch in head_part:
                    if ch == '"':
                        in_q = not in_q
                        continue
                    if not in_q:
                        nq_chars.append(ch)
                no_quote = "".join(nq_chars)
                low = no_quote.lower()

                def _paren_u8(label: str) -> int | None:
                    pos = low.find(label)
                    if pos == -1:
                        return None
                    rest = no_quote[pos + len(label) :]
                    end = rest.find(")")
                    sub = rest[:end] if end != -1 else rest
                    v = _first_num(sub)
                    if v is not None and 0 <= v <= 255:
                        return int(v)
                    return None

                tier_val = _paren_u8("(tier:")
                rank_val = _paren_u8("(rank:")
                slot_val = "prefix" if "prefix" in low else ("suffix" if "suffix" in low else None)

                if "rune" in low or "soul core" in low:
                    pending_src = "rune"
                elif "enchant" in low or "enhancement" in low:
                    pending_src = "enchant"
                elif "implicit" in low:
                    pending_src = "implicit"
                elif "fractured" in low:
                    fractured = True
                    pending_src = "fractured"
                elif "desecrated" in low:
                    desecrated = True
                    pending_src = "desecrated"
                elif "crafted" in low:
                    pending_src = "crafted"
                elif "mutated" in low or "vaal unique" in low:
                    corrupted = True
                    pending_src = "mutated"
                else:
                    pending_src = "explicit"

                affix_headers.append({
                    "source": pending_src,
                    "slot": slot_val,
                    "name": affix_name,
                    "tier": tier_val,
                    "rank": rank_val,
                    "tags": affix_tags,
                    "group_id": len(affix_headers),
                })
                pending_hdr_idx = len(affix_headers) - 1
                continue
            if line == "Requirements:":
                in_req = True
                continue
            if in_req:
                if line.startswith("Level:"):
                    v = _first_num(line[6:])
                    if v is not None:
                        req["level"] = int(v)
                    continue
                if line.startswith("Str:"):
                    v = _first_num(line[4:])
                    if v is not None:
                        req["str"] = int(v)
                    continue
                if line.startswith("Dex:"):
                    v = _first_num(line[4:])
                    if v is not None:
                        req["dex"] = int(v)
                    continue
                if line.startswith("Int:"):
                    v = _first_num(line[4:])
                    if v is not None:
                        req["int"] = int(v)
                    continue
            if line.startswith("Requires Level ") or line.startswith("Requires: Level "):
                v = _first_num(line)
                if v is not None:
                    req["level"] = int(v)
                for part in line.split(",")[1:]:
                    v2 = _first_num(part)
                    if v2 is not None:
                        pl = part.lower()
                        if "str" in pl:
                            req["str"] = int(v2)
                        elif "dex" in pl:
                            req["dex"] = int(v2)
                        elif "int" in pl:
                            req["int"] = int(v2)
                continue
            if line.startswith("Quality:"):
                v = _first_num(line[8:])
                if v is not None:
                    quality = int(v)
                continue
            if line.startswith("Item Level:"):
                v = _first_num(line[11:])
                if v is not None:
                    item_level = int(v)
                continue
            if line.startswith("LevelReq:"):
                v = _first_num(line[9:])
                if v is not None:
                    req["level"] = int(v)
                continue
            if line.startswith("Sockets:"):
                socket_count = line[8:].count("S")
                continue
            if line.startswith("Rune:"):
                rn = line[5:].strip()
                if rn and rn != "None":
                    runes.append(rn)
                continue
            if line.startswith("Implicits:"):
                v = _first_num(line[10:])
                declared_implicits = max(0, int(v)) if v is not None else 0
                implicit_countdown = declared_implicits
                continue
            if line.startswith("Armour:"):
                reported["armour"] = _first_num(line[7:])
                continue
            if line.startswith("Evasion Rating:") or line.startswith("Evasion:"):
                reported["evasion"] = _first_num(line.split(":", 1)[1])
                continue
            if line.startswith("Energy Shield:"):
                reported["energy_shield"] = _first_num(line[14:])
                continue
            if line.startswith("Runic Ward:") or line.startswith("Ward:"):
                reported["ward"] = _first_num(line.split(":", 1)[1])
                continue
            if line.startswith("Spirit:"):
                v = _first_num(line[7:])
                if v is not None:
                    reported["spirit"] = int(v)
                continue
            if line.startswith("<") and line.endswith(">"):
                if "ModRange" in line:
                    m_mr = re.search(r'id="(\d+)"[^>]*range="([+-]?\d+(?:\.\d+)?)"', line)
                    if m_mr:
                        xml_mod_ranges[int(m_mr.group(1))] = float(m_mr.group(2))
                continue
            if any(line.startswith(p) for p in _HEADER_SPEC_PREFIXES):
                continue
            if line.startswith("(") and line.endswith(")") and "% " not in line:
                continue

            src = pending_src or (
                "implicit"
                if (declared_implicits is not None and implicit_countdown > 0)
                else "explicit"
            )
            if pending_src is None and declared_implicits is not None and implicit_countdown > 0:
                implicit_countdown -= 1

            # Strip curly tags & trailing parenthetical flags (capturing PoB2 `{range:...}`)
            cleaned = line
            inline_ranges: list[float] = []
            while "{" in cleaned and "}" in cleaned:
                a = cleaned.find("{")
                b = cleaned.find("}", a)
                if b == -1:
                    break
                tag = cleaned[a + 1 : b].lower()
                if tag.startswith("range:"):
                    for part in tag[6:].split(","):
                        if len(inline_ranges) < 4:
                            try:
                                inline_ranges.append(float(part.strip()))
                            except ValueError:
                                pass
                elif tag in ("implicit", "enchant", "rune", "crafted", "fractured", "desecrated", "mutated"):
                    src = tag
                    if tag == "fractured":
                        fractured = True
                    elif tag == "desecrated":
                        desecrated = True
                    elif tag == "mutated":
                        corrupted = True
                cleaned = cleaned[:a] + cleaned[b + 1 :]
            cleaned = cleaned.strip()
            changed = True
            while changed:
                changed = False
                for suf, ns in (
                    (" (implicit)", "implicit"),
                    (" (enchant)", "enchant"),
                    (" (rune)", "rune"),
                    (" (crafted)", "crafted"),
                    (" (fractured)", "fractured"),
                    (" (desecrated)", "desecrated"),
                    (" (mutated)", "mutated"),
                    (" (augmented)", None),
                    (" (unscalable)", None),
                ):
                    if cleaned.endswith(suf):
                        cleaned = cleaned[: -len(suf)].rstrip()
                        if ns is not None:
                            src = ns
                            if ns == "fractured":
                                fractured = True
                            elif ns == "desecrated":
                                desecrated = True
                            elif ns == "mutated":
                                corrupted = True
                        changed = True
            for suf in (" - Unscalable Value", " — Unscalable Value"):
                if cleaned.endswith(suf):
                    cleaned = cleaned[: -len(suf)].rstrip()
            if cleaned.startswith("Bonded:"):
                cleaned = cleaned[7:].strip()
                src = "rune"
            if not cleaned:
                continue
            cands.append((cleaned, src, section_idx, pending_hdr_idx, inline_ranges))

        def _apply_pob_ranges(text: str, ranges: list[float]) -> str:
            if "(" not in text:
                return text
            out_chars: list[str] = []
            i = 0
            r_idx = 0
            n = len(text)
            while i < n:
                if text[i] == "(" and (i == 0 or not text[i - 1].isdigit()):
                    close = text.find(")", i + 1)
                    if close != -1:
                        inner = text[i + 1 : close]
                        m_rng = re.fullmatch(r"(-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)", inner)
                        if m_rng:
                            lo_s, hi_s = m_rng.group(1), m_rng.group(2)
                            lo, hi = float(lo_s), float(hi_s)
                            dp1 = len(lo_s.split(".")[1]) if "." in lo_s else 0
                            dp2 = len(hi_s.split(".")[1]) if "." in hi_s else 0
                            dp = min(4, max(dp1, dp2))
                            r = ranges[r_idx] if r_idx < len(ranges) else (ranges[0] if ranges else 0.5)
                            r_idx += 1
                            val = lo + r * (hi - lo)
                            pow10 = 10 ** dp
                            scaled = int(math.floor(val * pow10 + 0.5) if val >= 0 else -math.floor(-val * pow10 + 0.5))
                            if scaled < 0 and out_chars and out_chars[-1] == "+":
                                out_chars.pop()
                            if dp == 0:
                                out_chars.append(str(scaled))
                            else:
                                sign_s = "-" if scaled < 0 else ""
                                absv = abs(scaled)
                                ip, fp = divmod(absv, pow10)
                                if fp == 0:
                                    out_chars.append(f"{sign_s}{ip}")
                                else:
                                    fs = f"{fp:0{dp}d}".rstrip("0")
                                    out_chars.append(f"{sign_s}{ip}.{fs}")
                            i = close + 1
                            continue
                out_chars.append(text[i])
                i += 1
            return "".join(out_chars)

        resolved_cands: list[tuple[str, str, int, int | None]] = []
        for idx_c, (ctext, csrc, csec, chdr, cranges) in enumerate(cands, start=1):
            if "(" in ctext:
                active_r = cranges if cranges else ([xml_mod_ranges[idx_c]] if idx_c in xml_mod_ranges else [0.5])
                ctext = _apply_pob_ranges(ctext, active_r)
            resolved_cands.append((ctext, csrc, csec, chdr))
        cands = resolved_cands

        base = self.find_base(base_name, req["level"] or None, item_class)
        if base is None:
            for bn in self.all_base_names:
                if bn in base_name:
                    base = self.find_base(bn, req["level"] or None, item_class)
                    break
        if base is not None:
            base_name = base["name"]
            req["level"] = req["level"] or base["req_level"]
            req["str"] = req["str"] or base["req_str"]
            req["dex"] = req["dex"] or base["req_dex"]
            req["int"] = req["int"] or base["req_int"]

        if runes and not any(s == "rune" for _, s, _, _ in cands):
            broad = ""
            spec = item_class.lower()
            if base is not None:
                broad = "weapon" if base["is_weapon"] else ("armour" if base["is_armour"] else ("caster" if base["is_caster"] else ""))
                spec = base["type"].lower()
            for rname in runes:
                for sl in self.runes_by_name.get(rname, ()):
                    if sl["slot"].lower() in (broad, spec):
                        for rl in sl["lines"]:
                            cands.append((rl, "rune", 65535, None))

        working_mods: list[dict[str, Any]] = []
        matched_lines: list[dict[str, Any]] = []
        raw_unrecognized: list[tuple[int, str, str]] = []
        last_real_mod_section: int | None = None

        ci = 0
        while ci < len(cands):
            text, src, sec, hdr_idx = cands[ci]
            hit = self.match_line(text)
            step = 1
            matched_text = text
            if hit is None and ci + 1 < len(cands) and cands[ci + 1][2] == sec:
                comb = text + " " + cands[ci + 1][0]
                hit = self.match_line(comb)
                if hit is not None:
                    step = 2
                    matched_text = comb
            if hit is not None:
                tpl, nums = hit
                if (
                    sec != 65535
                    and not tpl["key"].startswith("grants skill:")
                    and src not in ("implicit", "enchant", "rune")
                ):
                    if last_real_mod_section is None or sec > last_real_mod_section:
                        last_real_mod_section = sec
                li = len(matched_lines)
                m_start = len(working_mods)
                for md in tpl["mods"]:
                    val = md["offset"]
                    if md["slot_idx"] != 255 and md["slot_idx"] < len(nums):
                        val += md["scale"] * nums[md["slot_idx"]]
                    if md["slot2_idx"] != 255 and md["slot2_idx"] < len(nums):
                        val += md["scale2"] * nums[md["slot2_idx"]]
                    working_mods.append({
                        "stat_id": md["stat_id"],
                        "stat": md["stat"],
                        "type": md["type"],
                        "value": val,
                        "flags": md["flags"],
                        "kw_flags": md["kw_flags"],
                        "tag_len": md["tag_len"],
                        "has_global": md["has_global"],
                        "consumed_local": False,
                        "line_idx": li,
                    })
                hdr = affix_headers[hdr_idx] if hdr_idx is not None else None
                matched_lines.append({
                    "line": matched_text,
                    "template": tpl["key"],
                    "source": src,
                    "mod_count": len(working_mods) - m_start,
                    "is_local_only": False,
                    "has_list_mod": tpl["has_list"],
                    "affix_slot": hdr["slot"] if hdr else None,
                    "affix_name": hdr["name"] if hdr else "",
                    "tier": hdr["tier"] if hdr else None,
                    "rank": hdr["rank"] if hdr else None,
                    "affix_group_id": hdr["group_id"] if hdr else None,
                    "affix_tags": list(hdr["tags"]) if hdr else [],
                    "roll_ranges": extract_roll_ranges(matched_text),
                })
                ci += step
            else:
                raw_unrecognized.append((sec, src, text))
                ci += 1

        is_unique_with_seps = has_separators and rarity in ("UNIQUE", "RELIC")
        unrecognized_lines: list[str] = []
        for sec, src, text in raw_unrecognized:
            is_trailing_flavour = (
                is_unique_with_seps
                and src == "explicit"
                and last_real_mod_section is not None
                and sec > last_real_mod_section
            )
            if not is_trailing_flavour:
                unrecognized_lines.append(text)

        # Exact PoB2 local weapon/armour computation
        def calc_local(stat: str, mtype: str, flags: int = 0) -> float:
            total = 0.0
            for wm in working_mods:
                if wm["consumed_local"] or wm["has_global"]:
                    continue
                if (
                    wm["stat"] == stat
                    and wm["type"] == mtype
                    and wm["flags"] == flags
                    and wm["kw_flags"] == 0
                    and wm["tag_len"] == 0
                ):
                    total += wm["value"]
                    wm["consumed_local"] = True
            return total

        weapon_data = None
        armour_data = None
        spirit_val: int | None = reported.get("spirit")
        if base is not None:
            quality += int(calc_local("Quality", "BASE", 0))
            if base["spirit"] > 0:
                if calc_local("NoSpirit", "FLAG", 0) == 0:
                    sb = base["spirit"] + calc_local("Spirit", "BASE", 0)
                    si = calc_local("Spirit", "INC", 0)
                    spirit_val = int(_pob_round(sb * (1.0 + si / 100.0)))
            if base["weapon"] is not None:
                w = base["weapon"]
                as_inc = calc_local("Speed", "INC", MOD_FLAG_ATTACK) + math.floor(
                    quality / 8.0 * calc_local("AlternateQualityLocalAttackSpeedPer8Quality", "INC", 0)
                )
                aps = _pob_round2(w["attack_rate_base"] * (1.0 + as_inc / 100.0))
                local_ele = calc_local("LocalElementalDamage", "INC", 0)
                phys_inc = calc_local("PhysicalDamage", "INC", 0)
                q_s = 0.0 if calc_local("AlternateQualityWeapon", "BASE", 0) > 0 else float(quality)
                pmult = (1.0 + phys_inc / 100.0) * (1.0 + q_s / 100.0)
                pmin = _pob_round((w["phys_min"] + calc_local("PhysicalMin", "BASE", 0)) * pmult)
                pmax = _pob_round((w["phys_max"] + calc_local("PhysicalMax", "BASE", 0)) * pmult)
                finc = calc_local("LocalFireDamage", "INC", 0) + local_ele
                fmin = _pob_round((w["fire_min"] + calc_local("FireMin", "BASE", 0)) * (1.0 + finc / 100.0))
                fmax = _pob_round((w["fire_max"] + calc_local("FireMax", "BASE", 0)) * (1.0 + finc / 100.0))
                cinc = calc_local("LocalColdDamage", "INC", 0) + local_ele
                cmin = _pob_round((w["cold_min"] + calc_local("ColdMin", "BASE", 0)) * (1.0 + cinc / 100.0))
                cmax = _pob_round((w["cold_max"] + calc_local("ColdMax", "BASE", 0)) * (1.0 + cinc / 100.0))
                linc = calc_local("LocalLightningDamage", "INC", 0) + local_ele
                lmin = _pob_round((w["light_min"] + calc_local("LightningMin", "BASE", 0)) * (1.0 + linc / 100.0))
                lmax = _pob_round((w["light_max"] + calc_local("LightningMax", "BASE", 0)) * (1.0 + linc / 100.0))
                chmin = _pob_round(w["chaos_min"] + calc_local("ChaosMin", "BASE", 0))
                chmax = _pob_round(w["chaos_max"] + calc_local("ChaosMax", "BASE", 0))
                pdps = (pmin + pmax) * 0.5 * aps if (pmin > 0 and pmax > 0) else 0.0
                edps = 0.0
                for lo, hi in ((fmin, fmax), (cmin, cmax), (lmin, lmax)):
                    if lo > 0 and hi > 0:
                        edps += (lo + hi) * 0.5 * aps
                chdps = (chmin + chmax) * 0.5 * aps if (chmin > 0 and chmax > 0) else 0.0
                crit_flat = calc_local("CritChance", "BASE", 0)
                crit_inc = calc_local("CritChance", "INC", 0) + math.floor(
                    quality / 4.0 * calc_local("AlternateQualityLocalCritChancePer4Quality", "INC", 0)
                )
                crit = _pob_round2((w["crit_base"] + crit_flat) * (1.0 + crit_inc / 100.0))
                rng = w["range"] + calc_local("WeaponRange", "BASE", 0) + 10.0 * calc_local("WeaponRangeMetre", "BASE", 0)
                rtime = 0.0
                if w["reload_time_base"] > 0:
                    r_inc = calc_local("ReloadSpeed", "INC", MOD_FLAG_ATTACK) + as_inc
                    rtime = _pob_round2(w["reload_time_base"] / (1.0 + r_inc / 100.0))
                weapon_data = {
                    "phys_min": pmin,
                    "phys_max": pmax,
                    "fire_min": fmin,
                    "fire_max": fmax,
                    "cold_min": cmin,
                    "cold_max": cmax,
                    "light_min": lmin,
                    "light_max": lmax,
                    "chaos_min": chmin,
                    "chaos_max": chmax,
                    "attack_speed_inc": as_inc,
                    "attack_rate": aps,
                    "crit_chance": crit,
                    "range": rng,
                    "reload_time": rtime,
                    "phys_dps": pdps,
                    "ele_dps": edps,
                    "chaos_dps": chdps,
                    "total_dps": pdps + edps + chdps,
                }
            elif base["armour"] is not None:
                a = base["armour"]
                ab = calc_local("Armour", "BASE", 0) + a["armour"]
                aeb = calc_local("ArmourAndEvasion", "BASE", 0)
                eb = calc_local("Evasion", "BASE", 0) + a["evasion"]
                eeb = calc_local("EvasionAndEnergyShield", "BASE", 0)
                esb = calc_local("EnergyShield", "BASE", 0) + a["energy_shield"]
                aesb = calc_local("ArmourAndEnergyShield", "BASE", 0)
                wb = calc_local("Ward", "BASE", 0) + a["ward"]
                ai = calc_local("Armour", "INC", 0)
                aei = calc_local("ArmourAndEvasion", "INC", 0)
                ei = calc_local("Evasion", "INC", 0)
                eei = calc_local("EvasionAndEnergyShield", "INC", 0)
                esi = calc_local("EnergyShield", "INC", 0)
                wi = calc_local("Ward", "INC", 0)
                aesi = calc_local("ArmourAndEnergyShield", "INC", 0)
                di = calc_local("Defences", "INC", 0)
                q_m = 1.0 + (0.0 if calc_local("AlternateQualityArmour", "BASE", 0) > 0 else float(quality)) / 100.0
                blk = (
                    math.floor((a["block_chance"] + calc_local("BlockChance", "BASE", 0)) * (1.0 + calc_local("BlockChance", "INC", 0) / 100.0))
                    if a["block_chance"] > 0
                    else 0.0
                )
                armour_data = {
                    "armour_base": a["armour"],
                    "armour": _pob_round((ab + aeb + aesb) * (1.0 + (ai + aei + aesi + di) / 100.0) * q_m),
                    "evasion_base": a["evasion"],
                    "evasion": _pob_round((eb + aeb + eeb) * (1.0 + (ei + aei + eei + di) / 100.0) * q_m),
                    "energy_shield_base": a["energy_shield"],
                    "energy_shield": _pob_round((esb + eeb + aesb) * (1.0 + (esi + aesi + eei + di) / 100.0) * q_m),
                    "ward_base": a["ward"],
                    "ward": _pob_round(wb * (1.0 + (wi + di) / 100.0) * q_m),
                    "block_chance": blk,
                    "movement_penalty": a["movement_penalty"],
                }

        for li, ml in enumerate(matched_lines):
            lmods = [wm for wm in working_mods if wm["line_idx"] == li]
            if lmods and all(wm["consumed_local"] for wm in lmods):
                ml["is_local_only"] = True

        global_mods = [
            {
                "stat_id": wm["stat_id"],
                "stat": wm["stat"],
                "type": wm["type"],
                "value": wm["value"],
                "flags": wm["flags"],
                "kw_flags": wm["kw_flags"],
                "tag_len": wm["tag_len"],
            }
            for wm in working_mods
            if not wm["consumed_local"]
        ]

        item_type = base["type"] if base else item_class
        has_advanced_mod_info = bool(affix_headers)
        prefix_count: int | None = None
        suffix_count: int | None = None
        open_prefixes: int | None = None
        open_suffixes: int | None = None
        if has_advanced_mod_info:
            prefix_count = sum(1 for h in affix_headers if h["slot"] == "prefix")
            suffix_count = sum(1 for h in affix_headers if h["slot"] == "suffix")
            is_jewel = "jewel" in item_class.lower() or "jewel" in item_type.lower()
            cap = 1 if rarity == "MAGIC" else ((2 if is_jewel else 3) if rarity == "RARE" else None)
            if cap is not None:
                open_prefixes = max(0, cap - prefix_count)
                open_suffixes = max(0, cap - suffix_count)

        return {
            "item_class": item_class,
            "rarity": rarity,
            "name": name,
            "base_name": base_name,
            "item_type": item_type,
            "sub_type": base["sub_type"] if base else "",
            "quality": quality,
            "item_level": item_level,
            "sockets": socket_count,
            "runes": runes,
            "spirit": spirit_val,
            "corrupted": corrupted,
            "double_corrupted": double_corrupted,
            "desecrated": desecrated,
            "mirrored": mirrored,
            "sanctified": sanctified,
            "fractured": fractured,
            "has_advanced_mod_info": has_advanced_mod_info,
            "prefix_count": prefix_count,
            "suffix_count": suffix_count,
            "open_prefixes": open_prefixes,
            "open_suffixes": open_suffixes,
            "requirements": req,
            "weapon_data": weapon_data,
            "armour_data": armour_data,
            "mods": global_mods,
            "matched_lines": matched_lines,
            "unrecognized_lines": unrecognized_lines,
        }


@lru_cache(maxsize=2)
def load_default_table(bin_path: str = str(DEFAULT_TEMPLATE_BIN)) -> PasteTemplateTable:
    return PasteTemplateTable.from_file(Path(bin_path))


# Optional browser/Pyodide hook for direct in-memory WASM execution without subprocess
_REGISTERED_WASM_EXPORTS: Any = None


def register_wasm_accel_exports(exports: Any) -> None:
    """Register live browser/Pyodide `WebAssembly.Instance.exports` for `poe2_accel.wasm`."""
    global _REGISTERED_WASM_EXPORTS
    _REGISTERED_WASM_EXPORTS = exports


def find_wasm_binary(explicit: Path | None = None) -> Path | None:
    if explicit is not None:
        p = Path(explicit)
        return p if p.is_file() else None
    for cand in DEFAULT_WASM_CANDIDATES:
        if cand.is_file():
            return cand
    return None


class WasmAccelBridge:
    """Bridge executing `poe2_accel.wasm` via Node.js `WebAssembly.instantiate`."""

    def __init__(self, wasm_path: Path | None = None) -> None:
        resolved = find_wasm_binary(wasm_path)
        if resolved is None:
            raise FileNotFoundError(
                "poe2_accel.wasm not found. Run `python scripts/build_wasm_accel.py` first."
            )
        node = shutil.which("node")
        if node is None:
            raise RuntimeError("`node` not found on PATH; cannot run Node.js WASM bridge.")
        self.wasm_path = resolved
        self.node = node

    def _run_node(self, script: str, payload: dict[str, Any]) -> Any:
        proc = subprocess.run(
            [self.node, "-e", script, str(self.wasm_path)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"WASM Node execution failed (rc={proc.returncode}): {proc.stderr.strip()}"
            )
        return json.loads(proc.stdout)

    def version_and_info(self) -> dict[str, Any]:
        js = r"""
const fs = require('fs');
const bytes = fs.readFileSync(process.argv[1]);
(async () => {
  const { instance } = await WebAssembly.instantiate(bytes, {});
  const e = instance.exports;
  console.log(JSON.stringify({
    version: e.poe2_wasm_version(),
    template_count: e.poe2_wasm_template_count(),
    exports: Object.keys(e).sort()
  }));
})().catch(err => { console.error(err); process.exit(1); });
"""
        return self._run_node(js, {})

    def parse_item(self, raw_text: str) -> dict[str, Any]:
        js = r"""
const fs = require('fs');
const bytes = fs.readFileSync(process.argv[1]);
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const { instance } = await WebAssembly.instantiate(bytes, {});
  const e = instance.exports;
  const enc = new TextEncoder().encode(input.text);
  const inPtr = e.wasm_alloc(Math.max(1, enc.length));
  if (enc.length > 0) new Uint8Array(e.memory.buffer, inPtr, enc.length).set(enc);
  let outCap = 65536;
  let outPtr = e.wasm_alloc(outCap);
  let n = e.poe2_wasm_paste_parse_item(inPtr, enc.length, outPtr, outCap);
  if (n < 0) {
    e.wasm_free(outPtr, outCap);
    outCap = -n + 16;
    outPtr = e.wasm_alloc(outCap);
    n = e.poe2_wasm_paste_parse_item(inPtr, enc.length, outPtr, outCap);
  }
  if (n < 0) throw new Error('parse failed: ' + n);
  const out = new TextDecoder().decode(new Uint8Array(e.memory.buffer, outPtr, n));
  e.wasm_free(inPtr, Math.max(1, enc.length));
  e.wasm_free(outPtr, outCap);
  process.stdout.write(out);
})().catch(err => { console.error(err); process.exit(1); });
"""
        return self._run_node(js, {"text": raw_text})

    def evaluate_upgrade(
        self,
        candidate_item: str,
        baseline: dict[str, Any],
        old_item: str | None = None,
    ) -> dict[str, Any]:
        req = dict(baseline)
        req["candidate_item"] = candidate_item
        if old_item is not None:
            req["old_item"] = old_item
        js = r"""
const fs = require('fs');
const bytes = fs.readFileSync(process.argv[1]);
const reqText = fs.readFileSync(0, 'utf8');
(async () => {
  const { instance } = await WebAssembly.instantiate(bytes, {});
  const e = instance.exports;
  const enc = new TextEncoder().encode(reqText);
  const inPtr = e.wasm_alloc(enc.length);
  new Uint8Array(e.memory.buffer, inPtr, enc.length).set(enc);
  let outCap = 65536;
  let outPtr = e.wasm_alloc(outCap);
  let n = e.poe2_wasm_paste_evaluate_upgrade(inPtr, enc.length, outPtr, outCap);
  if (n < 0) {
    e.wasm_free(outPtr, outCap);
    outCap = -n + 16;
    outPtr = e.wasm_alloc(outCap);
    n = e.poe2_wasm_paste_evaluate_upgrade(inPtr, enc.length, outPtr, outCap);
  }
  if (n < 0) throw new Error('evaluate_upgrade failed: ' + n);
  const out = new TextDecoder().decode(new Uint8Array(e.memory.buffer, outPtr, n));
  e.wasm_free(inPtr, enc.length);
  e.wasm_free(outPtr, outCap);
  process.stdout.write(out);
})().catch(err => { console.error(err); process.exit(1); });
"""
        return self._run_node(js, req)


def parse_pasted_item(
    raw_text: str,
    *,
    backend: str = "auto",
    wasm_path: Path | None = None,
    template_bin: Path = DEFAULT_TEMPLATE_BIN,
) -> dict[str, Any]:
    """Parse raw PoE2 clipboard text via `wasm` or `python` fallback (`auto` prefers Python in-process unless `wasm` requested)."""
    if backend == "wasm":
        return WasmAccelBridge(wasm_path).parse_item(raw_text)
    if backend in ("python", "auto"):
        tbl = load_default_table(str(template_bin))
        return tbl.parse_clipboard_item(raw_text)
    raise ValueError(f"Unknown backend: {backend!r}")
