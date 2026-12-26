"""Radar #4 — Automated Patch-Day `game.sqlite` <-> PoB2 Diff & Mod Gap Scanner.

Strictly read-only offline diagnostic CLI automating the methodology documented in
`build/POB2-MOD-GAPS-1_0_1.md`:
  1. Scans `game.sqlite` gems/supports vs PoB2 `gems.json` (and `Data/Gems.lua`) for
     missing or newly added patch skills/supports and stale/removed PoB2 gems.
  2. Scans PoB2 `Data/ModCache.lua` for `= nil` / 2-line concatenation pollution,
     `Data/Uniques/*.lua` for 2-line split mods, and `Data/Skills/*.lua` vs
     `Data/SkillStatMap.lua` for unmapped mechanical stats (filtering cosmetic stats).
  3. Probes unique item explicit lines and passive/support mod lines against live PoB2
     Preview via `ENGINE_EXPORT_MODDB_SNAPSHOT` (`includeCandidateModLines`) and optional
     `ENGINE_SCORE_MODS` synthetic zero-effect checks.
  4. Scans `game_combo_edges.py` newly extracted edges against `verified_interactions.json`
     to list unregistered skill-granting supports/items/ascendancies, conversion mods, and
     Energy/Charge/Infusion edges.

Usage:
    python scripts/pob_mod_audit.py --db build/game-index/game-27643583.sqlite --quick --json-out audit.json --md-out audit.md
    python scripts/pob_mod_audit.py --db game.sqlite --cache data/cache --pob-root vendor/PathOfBuilding-PoE2 --score-mods
"""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import math
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any, Protocol

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from poe2_engine.config import CACHE_DIR, HONEST_BOSS_CONFIG, POB_ROOT
from poe2_engine.data_extractor import GameData, _UNOBTAINABLE_1_0_SUPPORTS, load_game_data
from poe2_engine.game_combo_edges import (
    default_game_combo_db_path,
    extract_all_mechanic_edges,
)
from poe2_engine.mechanic_primitives import (
    DEFAULT_INTERACTIONS_PATH,
    InteractionRegistry,
    load_verified_interactions,
)
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.uniques import filter_unique_mod_line, resolve_selected_version

_META_TAG_RE = re.compile(r"\{[^}]+\}")
_RANGE_RE = re.compile(r"\(\s*(-?\d+(?:\.\d+)?)\s*-\s*(-?\d+(?:\.\d+)?)\s*\)")
_SKIP_ITEM_PREFIXES = (
    "rarity:",
    "implicits:",
    "variant:",
    "selected variant:",
    "version:",
    "selected version:",
    "requires ",
    "quality:",
    "sockets:",
    "item level:",
    "levelreq:",
    "league:",
    "source:",
    "unique id:",
    "radius:",
    "limited to:",
    "crafted:",
    "armour:",
    "evasion:",
    "energy shield:",
    "ward:",
    "block chance:",
    "physical damage:",
    "elemental damage:",
    "chaos damage:",
    "critical hit chance:",
    "attacks per second:",
    "weapon range:",
    "corrupted",
    "mirrored",
    "unidentified",
    "prefix:",
    "suffix:",
)

_SPLIT_LINE_ENDINGS = (
    "also",
    "other",
    "to",
    "of",
    "with",
    "for",
    "and",
    "or",
    "from",
    "that",
    "which",
    "when",
    "while",
    "your",
    "their",
    "in",
    "on",
    "by",
    "as",
)

# Cosmetic / animation / tooltip-only stats filtered out (mirrors POB2-MOD-GAPS-1_0_1.md Section 4)
_COSMETIC_STAT_TOKENS = (
    "visual_",
    "display_",
    "dummy_stat",
    "art_variation",
    "alternate_audio",
    "animation_",
    "console_",
    "cursor_targeting",
    "aiming_animation",
    "step_distance",
    "turn_duration",
    "queue_time",
    "facing_angle",
    "cancel_skill",
    "hide_minion_frame",
    "slice_delay",
    "will_slice_enemies",
    "show_decay_indicator",
    "quality_display_",
    "is_area_damage",
    "base_is_projectile",
    "contact_point",
    "contact_position",
    "contact_direction",
    "check_for_targets_between",
    "modular_projectiles",
    "attack_is_not_melee_override",
    "triggerable_in_any_set",
    "movement_speed_acceleration",
    "locked_duration",
    "statset_index_for_",
)

_MODCACHE_NIL_RE = re.compile(r'^\s*c\["((?:\\.|[^"\\])*)"\]\s*=\s*\{\s*nil\s*,')
_MODCACHE_ENTRY_RE = re.compile(r'^\s*c\["((?:\\.|[^"\\])*)"\]\s*=')
_SKILLSTATMAP_KEY_RE = re.compile(r'^\s*\["([^"]+)"\]\s*=')
_SKILL_STAT_REF_RE = re.compile(r'"([a-z][a-z0-9_+%-]{4,})"')
_GEMS_LUA_GE_RE = re.compile(r'grantedEffectId\s*=\s*"([^"]+)"')
_GEMS_LUA_NAME_RE = re.compile(r'\bname\s*=\s*"([^"]+)"')


class ModProbeWorker(Protocol):
    """Minimal worker protocol for live PoB2 mod probing (satisfied by `PoBWorker` and test doubles)."""

    def evaluate_spec(self, spec: dict[str, Any], **kwargs: Any) -> Any: ...

    def export_moddb_snapshot(
        self,
        include_nodes: list[int] | str | None = None,
        include_candidate_mod_lines: list[str] | None = None,
        use_calculator_env: bool = False,
    ) -> dict[str, Any]: ...

    def score_candidate_mods(
        self,
        mod_lines: list[str],
        use_full_dps: bool | None = None,
        fast: bool = True,
    ) -> dict[str, Any]: ...


def _is_cosmetic_stat(stat_id: str) -> bool:
    low = stat_id.lower()
    return any(tok in low for tok in _COSMETIC_STAT_TOKENS)


def _clean_mod_line_for_probe(raw_line: str) -> str:
    """Strip PoB metadata tags and resolve `(min-max)` ranges to PoB-compatible midpoint values.

    Integer ranges `(a-b)` resolve to integer midpoints (matching PoB2's `itemLib.applyRange`,
    which rounds integer bounds so `Level (1-20)` -> `Level 11` instead of `Level 10.5`).
    """
    txt = _META_TAG_RE.sub("", raw_line or "").strip()

    def _mid(m: re.Match[str]) -> str:
        s_lo, s_hi = m.group(1), m.group(2)
        lo, hi = float(s_lo), float(s_hi)
        mid = (lo + hi) / 2.0
        if "." not in s_lo and "." not in s_hi:
            return str(int(math.floor(mid + 0.5)))
        if abs(mid - round(mid)) < 1e-6:
            return str(int(round(mid)))
        return f"{mid:.2f}".rstrip("0").rstrip(".")

    txt = _RANGE_RE.sub(_mid, txt)
    return re.sub(r"\s+", " ", txt).strip()


def _is_skippable_item_line(line: str) -> bool:
    s = line.strip()
    if not s or s.startswith("---"):
        return True
    low = s.lower()
    if any(low.startswith(pref) for pref in _SKIP_ITEM_PREFIXES):
        return True
    return False


# ---------------------------------------------------------------------------
# Scanner 1: game.sqlite Gems/Supports <-> PoB2 gems.json (+ Data/Gems.lua)
# ---------------------------------------------------------------------------


def scan_sqlite_vs_pob_gems(
    db_path: Path | None,
    cache_dir: Path,
    pob_root: Path | None = None,
) -> dict[str, Any]:
    """Diff `game.sqlite` gems/supports against PoB2 `gems.json` (and optional `Data/Gems.lua`)."""
    gems_json_path = cache_dir / "gems.json"
    if not gems_json_path.is_file():
        return {"ok": False, "error": f"gems.json not found under {cache_dir}"}

    gems_doc = json.loads(gems_json_path.read_text(encoding="utf-8-sig"))
    pob_all = list(gems_doc.get("active") or ()) + list(gems_doc.get("support") or ())
    pob_names = {str(g.get("name") or "").strip().lower() for g in pob_all if g.get("name")}
    pob_ge_ids = {str(g.get("grantedEffectId") or "").strip() for g in pob_all if g.get("grantedEffectId")}
    pob_game_ids = {str(g.get("gameId") or "").strip() for g in pob_all if g.get("gameId")}

    # Also read PoB2 Data/Gems.lua directly when available to catch cache staleness vs PoB2 source
    gems_lua_ge_ids: set[str] = set()
    gems_lua_names: set[str] = set()
    if pob_root is not None:
        gems_lua = pob_root / "src" / "Data" / "Gems.lua"
        if gems_lua.is_file():
            txt = gems_lua.read_text(encoding="utf-8", errors="replace")
            gems_lua_ge_ids = set(_GEMS_LUA_GE_RE.findall(txt))
            gems_lua_names = {n.strip().lower() for n in _GEMS_LUA_NAME_RE.findall(txt)}

    if db_path is None or not db_path.is_file():
        return {
            "ok": False,
            "error": "game.sqlite not found or not provided",
            "pob_gem_count": len(pob_all),
        }

    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        # Build count of level rows per GrantedEffects rid so placeholder/unimplemented gems are distinguished
        level_counts: dict[int, int] = {}
        try:
            for ge_rid, cnt in conn.execute("SELECT effect, COUNT(*) FROM effect_levels GROUP BY effect"):
                level_counts[int(ge_rid)] = int(cnt)
        except sqlite3.OperationalError:
            pass

        rows = conn.execute(
            """
            SELECT sg.rid,
                   bit.label AS gem_name,
                   json_extract(bit.data, '$.Id') AS game_id,
                   ge.rid AS ge_rid,
                   json_extract(ge.data, '$.Id') AS ge_id,
                   json_extract(ge.data, '$.IsSupport') AS is_sup,
                   json_extract(a.data, '$.DisplayedName') AS active_name
            FROM records sg
            JOIN records bit ON bit.source='BaseItemTypes' AND bit.rid = json_extract(sg.data, '$.BaseItemType')
            LEFT JOIN records gme ON gme.source='GemEffects' AND gme.rid = json_extract(sg.data, '$.GemEffects[0]')
            LEFT JOIN records ge ON ge.source='GrantedEffects' AND ge.rid = json_extract(gme.data, '$.GrantedEffect')
            LEFT JOIN records a ON a.source='ActiveSkills' AND a.rid = json_extract(ge.data, '$.ActiveSkill')
            WHERE sg.source='SkillGems'
            """
        ).fetchall()
    finally:
        conn.close()

    sqlite_names: set[str] = set()
    sqlite_ge_ids: set[str] = set()
    missing_in_pob: list[dict[str, Any]] = []
    reworked_effect_id_diffs: list[dict[str, Any]] = []
    legacy_or_placeholder_missing: list[dict[str, Any]] = []
    seen_missing: set[str] = set()
    seen_reworked: set[tuple[str, str]] = set()
    pob_ge_by_name: dict[str, set[str]] = {}
    for g in pob_all:
        gn = str(g.get("name") or "").strip().lower()
        gge = str(g.get("grantedEffectId") or "").strip()
        if gn and gge:
            pob_ge_by_name.setdefault(gn, set()).add(gge)

    for _sg_rid, gname, game_id, ge_rid, ge_id, is_sup, aname in rows:
        label = str(gname or aname or "").strip()
        ge_str = str(ge_id or "").strip()
        gid_str = str(game_id or "").strip()
        if not label:
            continue
        low = label.lower()
        if (
            label.startswith("[DNT")
            or "[UNUSED" in label.upper()
            or low in ("coming soon", "removed skill")
            or low.startswith("playtest ")
            or ge_str in ("DoLiterallyNothingPlayer", "UnusablePlayer")
        ):
            continue
        sqlite_names.add(low)
        if ge_str:
            sqlite_ge_ids.add(ge_str)

        in_cache = (low in pob_names) or (bool(ge_str) and ge_str in pob_ge_ids) or (bool(gid_str) and gid_str in pob_game_ids)
        if in_cache:
            # Catch patch reworks where display name exists in PoB2 but client GrantedEffectId changed
            if low in pob_names and ge_str and ge_str not in pob_ge_ids and (low, ge_str) not in seen_reworked:
                lvl_cnt = level_counts.get(int(ge_rid), 0) if ge_rid is not None else 0
                if not level_counts or lvl_cnt > 0:
                    seen_reworked.add((low, ge_str))
                    reworked_effect_id_diffs.append(
                        {
                            "name": label,
                            "kind": "support" if is_sup else "active",
                            "sqlite_granted_effect_id": ge_str,
                            "pob_granted_effect_ids": sorted(pob_ge_by_name.get(low, set())),
                            "level_rows": lvl_cnt,
                        }
                    )
            continue
        if low in seen_missing:
            continue
        seen_missing.add(low)

        lvl_cnt = level_counts.get(int(ge_rid), 0) if ge_rid is not None else 0
        in_pob_lua = (low in gems_lua_names) or (bool(ge_str) and ge_str in gems_lua_ge_ids)
        item = {
            "name": label,
            "kind": "support" if is_sup else "active",
            "granted_effect_id": ge_str,
            "game_id": gid_str,
            "level_rows": lvl_cnt,
            "present_in_pob_gems_lua": in_pob_lua,
        }
        if low in _UNOBTAINABLE_1_0_SUPPORTS or (level_counts and lvl_cnt == 0):
            legacy_or_placeholder_missing.append(item)
        else:
            missing_in_pob.append(item)

    missing_in_sqlite: list[dict[str, Any]] = []
    for g in pob_all:
        if g.get("fromItem"):
            continue
        nm = str(g.get("name") or "").strip()
        ge_str = str(g.get("grantedEffectId") or "").strip()
        if not nm:
            continue
        if nm.lower() not in sqlite_names and (not ge_str or ge_str not in sqlite_ge_ids):
            missing_in_sqlite.append(
                {
                    "name": nm,
                    "kind": "support" if g in (gems_doc.get("support") or ()) else "active",
                    "granted_effect_id": ge_str,
                }
            )

    missing_in_pob.sort(key=lambda r: (r["kind"], r["name"]))
    reworked_effect_id_diffs.sort(key=lambda r: (r["kind"], r["name"]))
    legacy_or_placeholder_missing.sort(key=lambda r: (r["kind"], r["name"]))
    missing_in_sqlite.sort(key=lambda r: (r["kind"], r["name"]))

    return {
        "ok": True,
        "sqlite_skill_gems_scanned": len(rows),
        "pob_cache_gems": len(pob_all),
        "missing_in_pob_count": len(missing_in_pob),
        "missing_in_pob": missing_in_pob,
        "reworked_effect_id_diffs_count": len(reworked_effect_id_diffs),
        "reworked_effect_id_diffs": reworked_effect_id_diffs,
        "legacy_or_placeholder_missing_count": len(legacy_or_placeholder_missing),
        "legacy_or_placeholder_missing": legacy_or_placeholder_missing[:50],
        "missing_in_sqlite_count": len(missing_in_sqlite),
        "missing_in_sqlite": missing_in_sqlite[:50],
    }


# ---------------------------------------------------------------------------
# Scanner 2: PoB2 Static Files (ModCache.lua, Uniques split-lines, SkillStatMap)
# ---------------------------------------------------------------------------


def scan_pob_static_files(pob_root: Path | None) -> dict[str, Any]:
    """Inspect PoB2 `Data/ModCache.lua`, `Data/Uniques/*.lua`, and `Data/SkillStatMap.lua`."""
    if pob_root is None or not (pob_root / "src" / "Data").is_dir():
        return {"ok": False, "error": "PoB2 src/Data directory not found"}

    data_dir = pob_root / "src" / "Data"
    out: dict[str, Any] = {"ok": True}

    # A) ModCache.lua nil & 2-line concatenation pollution scan
    modcache_path = data_dir / "ModCache.lua"
    if modcache_path.is_file():
        total_entries = 0
        nil_entries: list[str] = []
        concat_pollution: list[str] = []
        for line in modcache_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if _MODCACHE_ENTRY_RE.match(line):
                total_entries += 1
            m_nil = _MODCACHE_NIL_RE.match(line)
            if m_nil:
                key = m_nil.group(1)
                if key:
                    nil_entries.append(key)
                    if len(key) > 110 or key.startswith(" "):
                        concat_pollution.append(key)
        out["mod_cache"] = {
            "total_entries": total_entries,
            "nil_entries_count": len(nil_entries),
            "concat_pollution_count": len(concat_pollution),
            "sample_nil_entries": nil_entries[:30],
            "sample_concat_pollution": concat_pollution[:15],
        }
    else:
        out["mod_cache"] = {"missing": True}

    # B) Data/Uniques/*.lua 2-line split mod detector
    uniques_dir = data_dir / "Uniques"
    split_mods: list[dict[str, Any]] = []
    if uniques_dir.is_dir():
        for lua_file in sorted(uniques_dir.rglob("*.lua")):
            lines = lua_file.read_text(encoding="utf-8", errors="replace").splitlines()
            current_unique = ""
            for idx in range(len(lines) - 1):
                cur = lines[idx].strip()
                nxt = lines[idx + 1].strip()
                if cur.startswith("[["):
                    inline_name = cur[2:].strip()
                    current_unique = inline_name if inline_name else nxt
                    continue
                if cur.endswith("]]") or nxt.startswith("]]") or nxt.startswith("[["):
                    continue
                cur_clean = _META_TAG_RE.sub("", cur).strip()
                nxt_clean = _META_TAG_RE.sub("", nxt).strip()
                if _is_skippable_item_line(cur_clean) or _is_skippable_item_line(nxt_clean):
                    continue
                if not cur_clean or not nxt_clean or cur_clean.startswith("--") or nxt_clean.startswith("--"):
                    continue
                words = cur_clean.split()
                last_word = words[-1].lower().rstrip(",;:") if words else ""
                starts_lower = nxt_clean[0].islower()
                if (last_word in _SPLIT_LINE_ENDINGS and len(words) >= 3) or (
                    starts_lower and len(cur_clean) >= 20 and not cur_clean.endswith(".")
                ):
                    split_mods.append(
                        {
                            "file": lua_file.relative_to(data_dir).as_posix(),
                            "line": idx + 1,
                            "unique": current_unique,
                            "line_1": cur_clean,
                            "line_2": nxt_clean,
                        }
                    )
    out["unique_split_lines"] = {
        "count": len(split_mods),
        "samples": split_mods[:40],
    }

    # C) SkillStatMap.lua vs Data/Skills/*.lua unmapped mechanical stats
    ssm_path = data_dir / "SkillStatMap.lua"
    skills_dir = data_dir / "Skills"
    if ssm_path.is_file() and skills_dir.is_dir():
        mapped_stats: set[str] = set()
        for line in ssm_path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = _SKILLSTATMAP_KEY_RE.match(line)
            if m:
                mapped_stats.add(m.group(1))
        # Also include inline statMap keys defined directly inside Skills/*.lua
        stat_usage: dict[str, set[str]] = {}
        inline_mapped: set[str] = set()
        for sfile in sorted(skills_dir.glob("*.lua")):
            if sfile.name.lower() in ("spectre.lua",):
                continue
            txt = sfile.read_text(encoding="utf-8", errors="replace")
            for m in _SKILLSTATMAP_KEY_RE.finditer(txt):
                inline_mapped.add(m.group(1))
            in_stats_block = False
            for ln in txt.splitlines():
                s = ln.strip()
                if s.startswith("stats = {") or s.startswith("constantStats = {"):
                    in_stats_block = True
                    continue
                if in_stats_block and s.startswith("},"):
                    in_stats_block = False
                    continue
                if in_stats_block:
                    for sm in _SKILL_STAT_REF_RE.finditer(s):
                        sid = sm.group(1)
                        if "_" in sid:
                            stat_usage.setdefault(sid, set()).add(sfile.name)
        all_mapped = mapped_stats | inline_mapped
        unmapped_mech = []
        cosmetic_filtered = 0
        for sid, files in stat_usage.items():
            if sid in all_mapped:
                continue
            if _is_cosmetic_stat(sid):
                cosmetic_filtered += 1
                continue
            unmapped_mech.append({"stat_id": sid, "files": sorted(files), "file_count": len(files)})
        unmapped_mech.sort(key=lambda r: (-r["file_count"], r["stat_id"]))
        out["skill_stat_map"] = {
            "mapped_stat_count": len(all_mapped),
            "unmapped_mechanical_count": len(unmapped_mech),
            "cosmetic_filtered_count": cosmetic_filtered,
            "samples": unmapped_mech[:50],
        }
    else:
        out["skill_stat_map"] = {"missing": True}

    return out


# ---------------------------------------------------------------------------
# Scanner 3: Live PoB2 Mod-Line Probing (ENGINE_EXPORT_MODDB_SNAPSHOT / ENGINE_SCORE_MODS)
# ---------------------------------------------------------------------------


def collect_candidate_mod_lines(
    cache_dir: Path,
    *,
    max_probes: int | None = None,
    quick: bool = False,
) -> list[dict[str, str]]:
    """Collect deduplicated unique explicit, keystone/notable, and support mod lines for live probing."""
    entries: list[dict[str, str]] = []
    seen_probe: set[str] = set()

    def _add(source_kind: str, source_name: str, raw_line: str) -> None:
        if _is_skippable_item_line(raw_line):
            return
        cleaned = _clean_mod_line_for_probe(raw_line)
        if not cleaned or len(cleaned) < 4:
            return
        key = cleaned.lower()
        if key in seen_probe:
            return
        seen_probe.add(key)
        entries.append(
            {
                "source_kind": source_kind,
                "source_name": source_name,
                "raw_line": raw_line.strip(),
                "probe_line": cleaned,
            }
        )

    # 1. Unique item explicit lines (preserving original casing while respecting active Version/Variant tags)
    uniques_path = cache_dir / "uniques.json"
    if uniques_path.is_file():
        udoc = json.loads(uniques_path.read_text(encoding="utf-8-sig"))
        ulist = udoc.get("uniques", []) if isinstance(udoc, dict) else udoc
        for u in ulist:
            uname = str(u.get("name") or "").strip()
            base = str(u.get("base") or "").strip()
            raw = str(u.get("raw") or "")
            if not uname or not raw:
                continue
            raw_lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            sel_ver, _ = resolve_selected_version(raw_lines)
            variant_count = 0
            current_var = 0
            has_alt = False
            for ln in raw_lines:
                if ln.startswith("Variant:"):
                    variant_count += 1
                    if "current" in ln.lower():
                        current_var = variant_count
                elif ln.startswith("Has Alt Variant"):
                    has_alt = True
            active_vars: set[str] | None = None
            if not has_alt and variant_count > 0:
                active_vars = {str(current_var if current_var > 0 else variant_count)}
            for idx, ln in enumerate(raw_lines):
                if idx < 2 and ln.lower() in (uname.lower(), base.lower()):
                    continue
                if _is_skippable_item_line(ln) or ln.startswith(("Has Alt", "Base Variant:", "Allow Duplicate")):
                    continue
                kept = filter_unique_mod_line(
                    ln,
                    selected_version=sel_ver,
                    allowed_variants=active_vars,
                    strip_inline_tags=True,
                )
                if kept and kept.lower() not in (uname.lower(), base.lower()):
                    _add("unique", uname, kept)

    # 2. Passive tree keystones & notables (keystones first in quick mode)
    tree_path = cache_dir / "tree.json"
    if tree_path.is_file():
        tdoc = json.loads(tree_path.read_text(encoding="utf-8-sig"))
        nodes = (tdoc.get("nodes") or {}).values() if isinstance(tdoc, dict) else ()
        keystones = [n for n in nodes if isinstance(n, dict) and n.get("isKeystone")]
        notables = [n for n in nodes if isinstance(n, dict) and n.get("isNotable") and not n.get("isKeystone")]
        for nd in keystones:
            nname = str(nd.get("name") or nd.get("id") or "")
            for st in nd.get("stats") or ():
                _add("keystone", nname, str(st))
        if not quick:
            for nd in notables:
                nname = str(nd.get("name") or nd.get("id") or "")
                for st in nd.get("stats") or ():
                    _add("notable", nname, str(st))

    cap = max_probes if max_probes is not None else (120 if quick else None)
    if cap is not None and cap > 0:
        # Interleave unique and keystone entries so quick mode covers both surfaces
        uniques_only = [e for e in entries if e["source_kind"] == "unique"]
        passives_only = [e for e in entries if e["source_kind"] != "unique"]
        u_quota = max(1, int(cap * 0.7))
        p_quota = max(0, cap - min(len(uniques_only), u_quota))
        selected = uniques_only[:u_quota] + passives_only[:p_quota]
        if len(selected) < cap:
            rest = uniques_only[u_quota:] + passives_only[p_quota:]
            selected.extend(rest[: cap - len(selected)])
        return selected
    return entries


def _minimal_probe_spec(game_data: GameData | None = None) -> dict[str, Any]:
    """Construct a minimal valid PoB2 build spec with an equipped ring so snapshot & `ENGINE_SCORE_MODS` work."""
    skill_name = "Lightning Arrow"
    if game_data is not None and skill_name not in game_data.gems_by_name and game_data.active_gems:
        skill_name = game_data.active_gems[0].name
    return {
        "level": 90,
        "classId": 2,
        "ascendancyId": 1,
        "nodes": [],
        "attributeChoices": {},
        "items": [
            {
                "slot": "Weapon 1",
                "raw": "Rarity: RARE\nAudit Bow\nDualstring Bow\nAdds 20 to 40 Physical Damage\n15% increased Attack Speed\n",
            },
            {
                "slot": "Ring 1",
                "raw": "Rarity: RARE\nAudit Ring\nIron Ring\n+30 to maximum Life\n+20% to Fire Resistance\n",
            },
        ],
        "skills": [
            {
                "label": "Main Skill",
                "enabled": True,
                "includeInFullDPS": True,
                "gems": [{"name": skill_name, "level": 20, "quality": 0, "enabled": True}],
            }
        ],
        "mainSocketGroup": 1,
        "activeWeaponSet": 1,
        "config": dict(HONEST_BOSS_CONFIG),
        "includeGroupWitness": False,
        "includeExports": False,
    }


def probe_live_pob_mods(
    worker: ModProbeWorker,
    mod_entries: list[dict[str, str]],
    *,
    game_data: GameData | None = None,
    run_score_mods: bool = False,
    batch_size: int = 250,
) -> dict[str, Any]:
    """Probe mod lines against live PoB2 Preview via `ENGINE_EXPORT_MODDB_SNAPSHOT` + optional `ENGINE_SCORE_MODS`."""
    if not mod_entries:
        return {
            "ok": True,
            "probed_count": 0,
            "unparsed_nil_count": 0,
            "partial_parse_count": 0,
            "unsupported_tag_count": 0,
            "parsed_ok_count": 0,
            "zero_effect_parsed_count": 0,
            "unparsed_nil": [],
            "partial_parse": [],
            "unsupported_tag": [],
            "zero_effect_parsed": [],
        }

    # Ensure build state is initialized before snapshot / score_candidate_mods
    try:
        worker.evaluate_spec(_minimal_probe_spec(game_data))
    except Exception:
        pass

    by_probe = {e["probe_line"]: e for e in mod_entries}
    probe_lines = [e["probe_line"] for e in mod_entries]

    unparsed_nil: list[dict[str, Any]] = []
    partial_parse: list[dict[str, Any]] = []
    unsupported_tag: list[dict[str, Any]] = []
    parsed_ok_lines: list[str] = []

    for start in range(0, len(probe_lines), max(1, batch_size)):
        batch = probe_lines[start : start + max(1, batch_size)]
        snap = worker.export_moddb_snapshot(include_candidate_mod_lines=batch)
        if not isinstance(snap, dict) or not snap.get("ok"):
            return {
                "ok": False,
                "error": str((snap or {}).get("error") or "export_moddb_snapshot_failed"),
                "probed_count": start,
            }
        for row in snap.get("candidateMods") or ():
            line = str(row.get("line") or "")
            meta = by_probe.get(line, {"source_kind": "unknown", "source_name": "", "raw_line": line, "probe_line": line})
            mods = row.get("mods") or []
            extra = row.get("extra")
            unsup = bool(row.get("unsupported"))
            if not mods:
                unparsed_nil.append({**meta, "extra": extra})
            elif extra:
                partial_parse.append({**meta, "extra": str(extra), "mod_count": len(mods)})
            elif unsup:
                unsupported_tag.append({**meta, "mod_count": len(mods)})
            else:
                parsed_ok_lines.append(line)

    zero_effect_parsed: list[dict[str, Any]] = []
    if run_score_mods and parsed_ok_lines:
        scored = worker.score_candidate_mods(parsed_ok_lines, fast=True)
        if isinstance(scored, dict) and scored.get("ok"):
            scores_map = scored.get("scores") or {}
            for line in parsed_ok_lines:
                vec = scores_map.get(line)
                if isinstance(vec, (list, tuple)) and vec and all(abs(float(x)) < 1e-6 for x in vec):
                    meta = by_probe.get(line, {"source_kind": "unknown", "source_name": "", "probe_line": line})
                    zero_effect_parsed.append({**meta, "score_vector": list(vec)})

    return {
        "ok": True,
        "probed_count": len(probe_lines),
        "unparsed_nil_count": len(unparsed_nil),
        "partial_parse_count": len(partial_parse),
        "unsupported_tag_count": len(unsupported_tag),
        "parsed_ok_count": len(parsed_ok_lines),
        "zero_effect_parsed_count": len(zero_effect_parsed),
        "unparsed_nil": unparsed_nil,
        "partial_parse": partial_parse,
        "unsupported_tag": unsupported_tag,
        "zero_effect_parsed": zero_effect_parsed,
    }


# ---------------------------------------------------------------------------
# Scanner 4: game_combo_edges.py Newly Extracted Edges <-> verified_interactions.json
# ---------------------------------------------------------------------------


def _registry_has_token(registry: InteractionRegistry, token: str) -> bool:
    low = (token or "").strip().lower()
    if not low:
        return False
    for r in registry.interactions:
        if any(t.strip().lower() == low for t in r.producer.tokens):
            return True
        if any(t.strip().lower() == low for t in r.consumer.tokens):
            return True
    return False


def scan_unregistered_combo_edges(
    game_data: GameData | None,
    db_path: Path | None,
    registry: InteractionRegistry,
) -> dict[str, Any]:
    """Scan `game_combo_edges.py` edges against `verified_interactions.json` for unregistered gaps."""
    if game_data is None:
        return {"ok": False, "error": "GameData unavailable"}

    edges = extract_all_mechanic_edges(
        game_data,
        db_path=db_path,
        include_experimental=True,
        registry=registry,
    )

    unreg_supports: list[dict[str, Any]] = []
    unreg_items: list[dict[str, Any]] = []
    unreg_ascendancies: list[dict[str, Any]] = []
    unreg_conversions: list[dict[str, Any]] = []
    unreg_energy: list[dict[str, Any]] = []
    tier2_registered: list[dict[str, Any]] = []

    seen_keys: set[tuple[str, str, str, str]] = set()
    for e in edges:
        dedup_k = (e.kind, e.source_name, e.bridge_name, e.target_name)
        if dedup_k in seen_keys:
            continue
        seen_keys.add(dedup_k)

        row = {
            "kind": e.kind,
            "source_kind": e.source_kind,
            "source_name": e.source_name,
            "bridge_name": e.bridge_name,
            "target_kind": e.target_kind,
            "target_name": e.target_name,
            "tier": int(e.tier),
            "rule_ids": list(e.rule_ids),
            "stat_ids": list(e.stat_ids[:8]),
        }

        has_unreg_tag = any(r.startswith("unregistered_") for r in e.rule_ids)
        if e.kind == "skill_granting_support":
            if has_unreg_tag or not e.rule_ids:
                unreg_supports.append(row)
            elif e.tier == 2:
                tier2_registered.append(row)
        elif e.kind == "skill_granting_item":
            only_generic = tuple(e.rule_ids) == ("item_granted_main_skill",)
            dedicated = _registry_has_token(registry, e.source_name) or _registry_has_token(registry, e.bridge_name)
            if has_unreg_tag or (only_generic and not dedicated):
                unreg_items.append(row)
            elif e.tier == 2:
                tier2_registered.append(row)
        elif e.kind == "skill_granting_ascendancy":
            if has_unreg_tag or not e.rule_ids:
                unreg_ascendancies.append(row)
            elif e.tier == 2:
                tier2_registered.append(row)
        elif e.kind == "conversion_to_ailment_consumer":
            if has_unreg_tag or (not e.rule_ids and not _registry_has_token(registry, e.source_name)):
                unreg_conversions.append(row)
            elif e.tier == 2:
                tier2_registered.append(row)
        elif e.kind == "ailment_crit_to_energy_meta":
            if has_unreg_tag or not e.rule_ids:
                unreg_energy.append(row)
            elif e.tier == 2:
                tier2_registered.append(row)

    # Collapse conversion edges by (source_name, bridge_name) so a single unique doesn't flood 100 rows
    conv_grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in unreg_conversions:
        ck = (row["source_name"], row["bridge_name"])
        if ck not in conv_grouped:
            conv_grouped[ck] = {
                "source_kind": row["source_kind"],
                "source_name": row["source_name"],
                "bridge_name": row["bridge_name"],
                "sample_targets": [row["target_name"]],
                "target_count": 1,
            }
        else:
            conv_grouped[ck]["target_count"] += 1
            if len(conv_grouped[ck]["sample_targets"]) < 6 and row["target_name"] not in conv_grouped[ck]["sample_targets"]:
                conv_grouped[ck]["sample_targets"].append(row["target_name"])

    energy_grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in unreg_energy:
        ek = (row["bridge_name"], row["target_name"])
        if ek not in energy_grouped:
            energy_grouped[ek] = {
                "host_name": row["bridge_name"],
                "payload_name": row["target_name"],
                "sample_drivers": [row["source_name"]],
                "driver_count": 1,
                "rule_ids": row["rule_ids"],
            }
        else:
            energy_grouped[ek]["driver_count"] += 1
            if len(energy_grouped[ek]["sample_drivers"]) < 5:
                energy_grouped[ek]["sample_drivers"].append(row["source_name"])

    conv_list = sorted(conv_grouped.values(), key=lambda r: (-r["target_count"], r["source_name"]))
    energy_list = sorted(energy_grouped.values(), key=lambda r: (-r["driver_count"], r["host_name"]))

    return {
        "ok": True,
        "total_edges_extracted": len(edges),
        "unregistered_skill_granting_supports_count": len(unreg_supports),
        "unregistered_skill_granting_supports": unreg_supports,
        "unregistered_skill_granting_items_count": len(unreg_items),
        "unregistered_skill_granting_items": unreg_items,
        "unregistered_skill_granting_ascendancies_count": len(unreg_ascendancies),
        "unregistered_skill_granting_ascendancies": unreg_ascendancies,
        "unregistered_conversion_sources_count": len(conv_list),
        "unregistered_conversion_sources": conv_list[:40],
        "unregistered_energy_meta_count": len(energy_list),
        "unregistered_energy_meta": energy_list[:40],
        "tier2_registered_edges_count": len(tier2_registered),
    }


def run_audit(
    *,
    db_path: Path | None = None,
    cache_dir: Path = CACHE_DIR,
    pob_root: Path | None = POB_ROOT,
    interactions_path: Path = DEFAULT_INTERACTIONS_PATH,
    quick: bool = False,
    max_mod_probes: int | None = None,
    no_live_pob: bool = False,
    score_mods: bool = False,
    worker: ModProbeWorker | None = None,
    game_data: GameData | None = None,
) -> dict[str, Any]:
    """Run all Radar #4 patch-day diff scanners and return structured report."""
    resolved_db = db_path if db_path is not None else default_game_combo_db_path()
    registry = load_verified_interactions(interactions_path)

    gd = game_data
    if gd is None and (cache_dir / "gems.json").is_file() and (cache_dir / "tree.json").is_file():
        gd = load_game_data(cache_dir, auto_extract=False)

    gem_diff = scan_sqlite_vs_pob_gems(resolved_db, cache_dir, pob_root=pob_root)
    static_scan = scan_pob_static_files(pob_root)
    combo_scan = scan_unregistered_combo_edges(gd, resolved_db, registry)

    if no_live_pob:
        live_probe: dict[str, Any] = {"ok": True, "skipped": True, "probed_count": 0}
    else:
        candidates = collect_candidate_mod_lines(cache_dir, max_probes=max_mod_probes, quick=quick)
        if worker is not None:
            live_probe = probe_live_pob_mods(worker, candidates, game_data=gd, run_score_mods=score_mods)
        else:
            pob_src = (pob_root / "src") if pob_root is not None else None
            pob_rt = (pob_root / "runtime") if pob_root is not None else None
            kwargs: dict[str, Any] = {}
            if pob_src is not None and pob_src.is_dir():
                kwargs["pob_src"] = pob_src
            if pob_rt is not None and pob_rt.is_dir():
                kwargs["pob_runtime"] = pob_rt
            with closing(PoBWorker(**kwargs)) as live_worker:
                live_probe = probe_live_pob_mods(live_worker, candidates, game_data=gd, run_score_mods=score_mods)

    return {
        "tool": "pob_mod_audit",
        "game_patch": registry.game_patch,
        "quick_mode": bool(quick),
        "inputs": {
            "db": str(resolved_db) if resolved_db is not None else None,
            "cache": str(cache_dir),
            "pob_root": str(pob_root) if pob_root is not None else None,
        },
        "gem_diff": gem_diff,
        "static_pob_scan": static_scan,
        "live_mod_probe": live_probe,
        "combo_edges_diff": combo_scan,
    }


def render_markdown(report: dict[str, Any]) -> str:
    """Render a `POB2-MOD-GAPS`-style patch-day Markdown audit report."""
    gd = report.get("gem_diff") or {}
    st = report.get("static_pob_scan") or {}
    lp = report.get("live_mod_probe") or {}
    ce = report.get("combo_edges_diff") or {}
    mc = st.get("mod_cache") or {}
    sp = st.get("unique_split_lines") or {}
    sm = st.get("skill_stat_map") or {}

    lines = [
        "# Radar #4 — Patch-Day `game.sqlite` <-> PoB2 Mod & Combo Audit",
        "",
        f"- **Game Patch:** `{report.get('game_patch', 'unknown')}` | **Quick Mode:** `{report.get('quick_mode')}`",
        f"- **SQLite Index:** `{report['inputs'].get('db')}`",
        f"- **PoB2 Root:** `{report['inputs'].get('pob_root')}`",
        "",
        "## Executive Scan Headline",
        "",
        "| Surface Scanned | Inspected | Gaps / Unparsed / Unregistered |",
        "|---|---:|---:|",
        f"| **`game.sqlite` vs `gems.json`** | {gd.get('sqlite_skill_gems_scanned', 0)} | **{gd.get('missing_in_pob_count', 0)}** missing + **{gd.get('reworked_effect_id_diffs_count', 0)}** reworked effect IDs ({gd.get('missing_in_sqlite_count', 0)} stale) |",
        f"| **`Data/ModCache.lua`** | {mc.get('total_entries', 0)} | **{mc.get('nil_entries_count', 0)}** `= nil` ({mc.get('concat_pollution_count', 0)} 2-line concat) |",
        f"| **`Data/Uniques/*.lua` split mods** | — | **{sp.get('count', 0)}** 2-line split mod candidates |",
        f"| **`SkillStatMap.lua` vs `Skills/*.lua`** | {sm.get('mapped_stat_count', 0)} mapped | **{sm.get('unmapped_mechanical_count', 0)}** unmapped mechanical ({sm.get('cosmetic_filtered_count', 0)} cosmetic filtered) |",
        f"| **Live PoB2 Mod Probe** | {lp.get('probed_count', 0)} | **{lp.get('unparsed_nil_count', 0)}** nil + **{lp.get('partial_parse_count', 0)}** partial + **{lp.get('zero_effect_parsed_count', 0)}** zero-effect |",
        f"| **`game_combo_edges.py` vs Registry** | {ce.get('total_edges_extracted', 0)} | **{ce.get('unregistered_skill_granting_supports_count', 0)}** sup / **{ce.get('unregistered_skill_granting_items_count', 0)}** item / **{ce.get('unregistered_skill_granting_ascendancies_count', 0)}** asc / **{ce.get('unregistered_conversion_sources_count', 0)}** conv / **{ce.get('unregistered_energy_meta_count', 0)}** energy |",
        "",
        "## 1. Missing `game.sqlite` Skills & Supports in PoB2",
        "",
    ]

    missing_gems = gd.get("missing_in_pob") or []
    if not missing_gems:
        lines.append("_No active patch skills/supports missing from PoB2 `gems.json`._")
    else:
        lines.append("| Kind | Name | GrantedEffectId | Level Rows | In `Gems.lua` |")
        lines.append("|---|---|---|---:|---|")
        for g in missing_gems[:40]:
            lines.append(
                f"| `{g['kind']}` | **{g['name']}** | `{g['granted_effect_id']}` | {g['level_rows']} | `{g['present_in_pob_gems_lua']}` |"
            )

    reworked = gd.get("reworked_effect_id_diffs") or []
    if reworked:
        lines.extend(["", "### Reworked Client `GrantedEffectId` Mismatches", ""])
        lines.append("| Kind | Name | Client `GrantedEffectId` | PoB2 `GrantedEffectId`(s) |")
        lines.append("|---|---|---|---|")
        for r in reworked[:30]:
            pob_ids = ", ".join(r.get("pob_granted_effect_ids") or ()) or "—"
            lines.append(f"| `{r['kind']}` | **{r['name']}** | `{r['sqlite_granted_effect_id']}` | `{pob_ids}` |")

    lines.extend(["", "## 2. Live PoB2 Unparsed (`ModCache == nil`) & Partial Mod Lines", ""])
    if lp.get("skipped"):
        lines.append("_Live PoB2 probing skipped (`--no-live-pob`)._")
    else:
        unparsed = lp.get("unparsed_nil") or []
        if not unparsed:
            lines.append("_0 unparsed nil mod lines in probed sample._")
        else:
            lines.append("| Source Kind | Source | Unparsed Mod Line |")
            lines.append("|---|---|---|")
            for u in unparsed[:40]:
                lines.append(f"| `{u['source_kind']}` | **{u['source_name']}** | `{u['probe_line']}` |")
        zero_eff = lp.get("zero_effect_parsed") or []
        if zero_eff:
            lines.extend(["", "### Parsed Mods With Zero Synthetic Effect (`ENGINE_SCORE_MODS`)", ""])
            lines.append("| Source Kind | Source | Mod Line |")
            lines.append("|---|---|---|")
            for z in zero_eff[:25]:
                lines.append(f"| `{z['source_kind']}` | **{z['source_name']}** | `{z['probe_line']}` |")

    lines.extend(["", "## 3. Unregistered `game_combo_edges.py` Leads", ""])
    for title, key in (
        ("Skill-Granting Supports", "unregistered_skill_granting_supports"),
        ("Skill-Granting Items", "unregistered_skill_granting_items"),
        ("Skill-Granting Ascendancies", "unregistered_skill_granting_ascendancies"),
    ):
        rows = ce.get(key) or []
        lines.append(f"### {title} ({len(rows)})")
        if not rows:
            lines.append("_None._")
        else:
            for r in rows[:25]:
                lines.append(f"- **{r['source_name']}** -> `{r['bridge_name']}` (rules: `{r['rule_ids']}`)")
        lines.append("")

    conv_rows = ce.get("unregistered_conversion_sources") or []
    lines.append(f"### Unregistered Conversion / Cross-Ailment Sources ({len(conv_rows)})")
    if not conv_rows:
        lines.append("_None._")
    else:
        for r in conv_rows[:25]:
            lines.append(
                f"- **{r['source_name']}** (`{r['source_kind']}`, `{r['bridge_name']}`): "
                f"{r['target_count']} consumers (e.g. {', '.join(r['sample_targets'][:4])})"
            )
    lines.append("")
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=None, help="Path to extracted PoE2 game.sqlite.")
    ap.add_argument("--cache", type=Path, default=CACHE_DIR, help="Path to PoB2 cache dir (default: data/cache).")
    ap.add_argument("--pob-root", type=Path, default=POB_ROOT, help="Path to PathOfBuilding-PoE2 root.")
    ap.add_argument("--interactions", type=Path, default=DEFAULT_INTERACTIONS_PATH, help="Path to verified_interactions.json.")
    ap.add_argument("--quick", action="store_true", help="Fast CI/smoke mode (caps live mod probes).")
    ap.add_argument("--max-mod-probes", type=int, default=None, help="Cap number of candidate mod lines probed in live PoB2.")
    ap.add_argument("--no-live-pob", action="store_true", help="Skip live LuaJIT probing (run static SQLite/PoB/combo diffs only).")
    ap.add_argument("--score-mods", action="store_true", help="Also run ENGINE_SCORE_MODS zero-effect checks on parsed mod lines.")
    ap.add_argument("--json-out", type=Path, default=None, help="Write JSON report to this path.")
    ap.add_argument("--md-out", type=Path, default=None, help="Write Markdown report to this path.")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_arg_parser()
    args = ap.parse_args(argv)
    report = run_audit(
        db_path=args.db,
        cache_dir=args.cache,
        pob_root=args.pob_root,
        interactions_path=args.interactions,
        quick=args.quick,
        max_mod_probes=args.max_mod_probes,
        no_live_pob=args.no_live_pob,
        score_mods=args.score_mods,
    )
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    md_text = render_markdown(report)
    if args.md_out is not None:
        args.md_out.parent.mkdir(parents=True, exist_ok=True)
        args.md_out.write_text(md_text, encoding="utf-8")

    gd = report["gem_diff"]
    lp = report["live_mod_probe"]
    ce = report["combo_edges_diff"]
    print(
        f"[pob_mod_audit] missing_gems={gd.get('missing_in_pob_count', 0)} "
        f"probed_mods={lp.get('probed_count', 0)} unparsed_nil={lp.get('unparsed_nil_count', 0)} "
        f"unreg_sup={ce.get('unregistered_skill_granting_supports_count', 0)} "
        f"unreg_item={ce.get('unregistered_skill_granting_items_count', 0)} "
        f"unreg_conv={ce.get('unregistered_conversion_sources_count', 0)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
