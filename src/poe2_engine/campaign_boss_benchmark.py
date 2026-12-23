"""Offline Six-Act Campaign Boss Benchmark for PoE2 1.0 (Steam snapshot 27379638).

Evaluates actual leveling builds at each campaign checkpoint (with legally unlocked gear,
gems, supports, passive prefix, Ascendancy points, and prior Act quest rewards) against
all six PoE2 1.0 Act Bosses while keeping `player_level` and enemy `area_level` strictly
independent.

Guardrails (per NEON-HANDOFF.md):
- Works 100% offline from extracted directory or `.zip` bundle.
- Keeps unvalidated benchmark outputs completely separate from `score_evaluation`,
  training fitness, and public website rankings (`benchmark_enabled_in_ranking = False`).
- Preserves missing resistance breakpoints as `"unknown"` with parsed `[low, high]`
  brackets instead of coercing `None -> 0`.
- Preserves unsampled boss forms as `"unknown"` incoming hit damage (never `0`).
- Separates `active`, `limited`, `transition`, `cinematic`, `travel`, `intro`, and `outro`
  clocks, never carries overkill across health pools, and never fabricates survival
  probabilities from sparse single-hit samples.
"""

from __future__ import annotations

import ast
import copy
import csv
import io
import json
import math
import re
import subprocess
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from poe2_engine.config import (
    HONEST_CAMPAIGN_CONFIG,
    POB_SRC,
    PROJECT_ROOT,
)
from poe2_engine.data_extractor import AscendancyInfo, ClassInfo, GameData, GemInfo
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import cap_charms_to_belt, synthesize_gear_plan
from poe2_engine.leveling import _bfs_connected_prefix, _slice_ascendancy_by_points
from poe2_engine.optimizer import (
    _build_spec_dict,
    _solve_exact_minion_count,
    leaves_spirit_to_an_army,
    prune_unwitnessed_utility_groups,
)
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
from poe2_engine.site_exporter import _enforce_non_negative_spirit
from poe2_engine.trainer import (
    _alloc_notable_names,
    fit_off_attribute_gem_levels,
    resolve_totem_limit,
    set_main_skill_count,
    solve_companion_minion_army_count,
    sync_main_skill_stat_set,
)
from poe2_engine.tree_optimizer import repair_attribute_choices
from poe2_engine.uniques import repair_rare_item_attributes
from poe2_engine.verifier import witness_earned_config

CI_NODE_ID = 56349

DEFAULT_PACK_DIR = PROJECT_ROOT / "data" / "benchmarks" / "campaign_bosses_27379638"
FALLBACK_ZIP_PATHS: tuple[Path, ...] = (
    PROJECT_ROOT / "data" / "output" / "Neon-PoE2-Acts-Maps-Xesht82-2026-12-15.zip",
    PROJECT_ROOT.parent.parent / "data" / "output" / "Neon-PoE2-Acts-Maps-Xesht82-2026-12-15.zip",
    PROJECT_ROOT / "data" / "output" / "Neon-PoE2-Acts-and-Xesht82-2026-12-15.zip",
    PROJECT_ROOT.parent.parent / "data" / "output" / "Neon-PoE2-Acts-and-Xesht82-2026-12-15.zip",
    PROJECT_ROOT / "data" / "output" / "Neon-PoE2-campaign-bosses-2026-12-15.zip",
    PROJECT_ROOT.parent.parent / "data" / "output" / "Neon-PoE2-campaign-bosses-2026-12-15.zip",
)

EXPECTED_ACT_AREA_IDS: tuple[str, ...] = ("G1_15", "G2_12", "G3_17", "G4_11_2", "G5_16", "G6_6_2")
EXPECTED_ACT_AREA_LEVELS: tuple[int, ...] = (15, 31, 45, 53, 60, 64)

# PoE2 1.0 Act elemental resistance penalty experienced during each Act Boss encounter
ACT_RESISTANCE_PENALTY: dict[int, int] = {
    1: 0,
    2: -10,
    3: -20,
    4: -30,
    5: -40,
    6: -50,
}

# PoB2 defaultState=true campaign quest rewards gated strictly by campaign Act & AreaLevel
# (never by over-leveled player_level, so an over-leveled Act 1 character never receives Act 2+ rewards).
ACT_QUEST_REWARDS: tuple[tuple[str, int, int], ...] = (
    ("questAct 1ClearfellBeira", 1, 2),                               # +10% Cold Res
    ("questAct 1FreythornKing In The Mists", 1, 11),                  # +30 Spirit
    ("questAct 1Ogham ManorCandlemass", 1, 15),                       # +20 max Life (Ogham Manor Floor 1)
    ("questAct 2Spires of DesharSisters of Garukhan Shrine", 2, 30),  # +10% Lightning Res
    ("questAct 3Azak BogIgnagduk", 3, 36),                            # +30 Spirit
    ("questAct 3Jiquani's MachinariumBlackjaw", 3, 37),               # +10% Fire Res
    ("questAct 4Eye of HinekoraSilent Hall", 4, 51),                  # 5% inc max Mana
    ("questInterlude 2Khari CrossingMolten Shrine", 6, 61),           # 5% inc max Life (post-Act 5)
    ("questInterlude 3Kriar VillageLythara", 6, 61),                  # +40 Spirit (post-Act 5)
)

# Cumulative quest passive skill points earned prior to each Act Boss in PoE2 1.0 (24 total by Act 6)
EARNED_QUEST_PASSIVE_POINTS_BY_ACT: dict[int, int] = {
    1: 4,
    2: 6,
    3: 12,
    4: 16,
    5: 20,
    6: 24,
}

# Maximum Ascendancy points unlocked prior to each Act Boss
MAX_ASCENDANCY_POINTS_BY_ACT: dict[int, int] = {
    1: 0,
    2: 2,
    3: 4,
    4: 4,
    5: 6,
    6: 6,
}

# Nearest existing roadmap stage level in UNIFIED_LIFECYCLE_CHECKPOINTS (14, 28, 45, 65) per Act
ROADMAP_STAGE_INDEX_BY_ACT: dict[int, int] = {
    1: 0,  # Stage 1 (Lv 14) -> Act 1 Geonor (enemy Lv 15)
    2: 1,  # Stage 2 (Lv 28) -> Act 2 Jamanra (enemy Lv 31)
    3: 2,  # Stage 3 (Lv 45) -> Act 3 Doryani (enemy Lv 45)
    4: 2,  # Stage 3 (Lv 45) -> Act 4 Tavakai (enemy Lv 53)
    5: 3,  # Stage 4 (Lv 65) -> Act 5 Lumerius (enemy Lv 60)
    6: 3,  # Stage 4 (Lv 65) -> Act 6 The Beast (enemy Lv 64)
}


@dataclass(frozen=True)
class CampaignBossPack:
    source_path: Path
    source_kind: str  # "directory" | "zip"
    encounters_doc: dict[str, Any]
    segments_rows: list[dict[str, str]]
    events_rows: list[dict[str, str]]
    timeline_rows: list[dict[str, str]]
    hit_tests_rows: list[dict[str, str]]
    act_bosses_rows: list[dict[str, str]]
    act_hits_rows: list[dict[str, str]]
    observations_rows: list[dict[str, str]]
    markdown_files: dict[str, str] = field(default_factory=dict)

    @property
    def encounters(self) -> list[dict[str, Any]]:
        return list(self.encounters_doc.get("encounters") or [])

    def encounter_for_act(self, act: int) -> dict[str, Any]:
        for enc in self.encounters:
            if int(enc["act"]) == int(act):
                return enc
        raise KeyError(f"Act {act} not found in campaign boss pack")


def _git_info(repo_dir: Path) -> tuple[str, str]:
    """Return `(short_sha, branch_or_ref)` for a local git checkout without network calls."""
    sha = "unknown"
    branch = "unknown"
    try:
        sha = subprocess.check_output(
            ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip() or "unknown"
    except Exception:
        pass
    try:
        branch = subprocess.check_output(
            ["git", "-C", str(repo_dir), "rev-parse", "--abbrev-ref", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip() or "unknown"
    except Exception:
        pass
    return sha, branch


def collect_runtime_pin_metadata(pack: CampaignBossPack) -> dict[str, Any]:
    """Return full provenance metadata for every benchmark comparison."""
    engine_sha, engine_branch = _git_info(PROJECT_ROOT)
    pob_repo = POB_SRC.parent
    pob_sha, pob_branch = _git_info(pob_repo)
    pob_channel = "preview" if "poeengine" in pob_branch.lower() else "official"
    rec_build = pack.encounters_doc.get("recording_steam_build")
    return {
        "snapshot_steam_build": str(pack.encounters_doc.get("snapshot_steam_build") or "unknown"),
        "recording_steam_build": str(rec_build) if rec_build is not None else "unknown",
        "pack_version": int(pack.encounters_doc.get("version") or 0),
        "pack_source": str(pack.source_path),
        "pack_source_kind": pack.source_kind,
        "engine_revision": engine_sha,
        "engine_branch": engine_branch,
        "pob_channel": pob_channel,
        "pob_branch": pob_branch,
        "pob_revision": pob_sha,
        "benchmark_enabled_in_ranking": False,
    }


def resolve_default_pack_path(source_path: Path | str | None = None) -> Path:
    if source_path is not None:
        p = Path(source_path)
        if not p.exists():
            raise FileNotFoundError(f"Campaign boss benchmark pack not found: {p}")
        return p
    if (DEFAULT_PACK_DIR / "encounters.json").is_file():
        return DEFAULT_PACK_DIR
    for cand in FALLBACK_ZIP_PATHS:
        if cand.is_file():
            return cand
    raise FileNotFoundError(
        f"Campaign boss benchmark pack not found at {DEFAULT_PACK_DIR} or fallback zip locations."
    )


def load_campaign_boss_pack(source_path: Path | str | None = None) -> CampaignBossPack:
    """Load the offline campaign boss evidence pack from an extracted directory or `.zip`."""
    resolved = resolve_default_pack_path(source_path)
    required_csvs = (
        "segments.csv",
        "events.csv",
        "timeline.csv",
        "hit-tests.csv",
        "act-bosses-27379638.csv",
        "act-hits-27379638.csv",
        "act-fight-observations-2026-12-15.csv",
    )

    if resolved.is_dir():
        def _read_text(rel: str) -> str:
            return (resolved / rel).read_text(encoding="utf-8-sig")

        md_files = {p.name: p.read_text(encoding="utf-8-sig") for p in sorted(resolved.glob("*.md"))}
        source_kind = "directory"
    elif resolved.is_file() and zipfile.is_zipfile(resolved):
        with zipfile.ZipFile(resolved, "r") as zf:
            names = set(zf.namelist())
            prefix = ""
            if "encounters.json" not in names:
                matches = [n for n in names if n.endswith("/encounters.json")]
                if not matches:
                    raise ValueError(f"encounters.json missing from zip archive {resolved}")
                prefix = matches[0][: -len("encounters.json")]
            raw_texts: dict[str, str] = {}
            for fname in ("encounters.json", *required_csvs):
                raw_texts[fname] = zf.read(prefix + fname).decode("utf-8-sig")
            md_files = {
                Path(n).name: zf.read(n).decode("utf-8-sig")
                for n in sorted(names)
                if n.startswith(prefix) and n.endswith(".md")
            }

        def _read_text(rel: str) -> str:
            return raw_texts[rel]

        source_kind = "zip"
    else:
        raise ValueError(f"Unsupported campaign boss pack source: {resolved}")

    def _parse_csv(rel: str) -> list[dict[str, str]]:
        return list(csv.DictReader(io.StringIO(_read_text(rel))))

    doc = json.loads(_read_text("encounters.json"))
    return CampaignBossPack(
        source_path=resolved,
        source_kind=source_kind,
        encounters_doc=doc,
        segments_rows=_parse_csv("segments.csv"),
        events_rows=_parse_csv("events.csv"),
        timeline_rows=_parse_csv("timeline.csv"),
        hit_tests_rows=_parse_csv("hit-tests.csv"),
        act_bosses_rows=_parse_csv("act-bosses-27379638.csv"),
        act_hits_rows=_parse_csv("act-hits-27379638.csv"),
        observations_rows=_parse_csv("act-fight-observations-2026-12-15.csv"),
        markdown_files=md_files,
    )


def generate_ticks(fight: dict[str, Any]) -> list[dict[str, Any]]:
    """Emit every elapsed second of `fight` with bit-for-bit parity to `replay.py:ticks`."""
    out: list[dict[str, Any]] = []
    events = fight.get("events") or []
    vid_start = int(fight["video_start_s"])

    def _ids(items: list[dict[str, Any]]) -> str:
        return "|".join(str(e["id"]) for e in items)

    for seg in fight.get("segments") or []:
        for t in range(int(seg["start_s"]), int(seg["end_s"])):
            visible = [e for e in events if int(e["start_s"]) <= t < int(e["end_s"])]
            pressure = [e for e in visible if e.get("confidence") != "L" and e.get("role") != "context"]
            low = [e for e in visible if e.get("confidence") == "L" and e.get("role") != "context"]
            starts = [e for e in visible if t == int(e["start_s"])]
            markers = [e for e in visible if t == int(e["marker_s"])]
            out.append({
                "act": int(fight["act"]),
                "t_s": t,
                "video_s": t + vid_start,
                "phase": int(seg["phase"]),
                "pool": int(seg["pool"]),
                "mode": str(seg["mode"]),
                "starts": _ids(starts),
                "visible": _ids(visible),
                "markers": _ids(markers),
                "pressure": _ids(pressure),
                "possible_low": _ids(low),
                "gap_candidate": int(seg["mode"] == "active" and not (pressure or low)),
            })
    return out


def analyze_recovery_windows(tick_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize contiguous `gap_candidate == 1` windows without assuming guaranteed safety."""
    windows: list[dict[str, int]] = []
    cur_start: int | None = None
    cur_pool: int | None = None
    prev_t = -2
    for row in tick_rows:
        t = int(row["t_s"])
        pool = int(row["pool"])
        if int(row["gap_candidate"]) == 1:
            if cur_start is not None and t == prev_t + 1 and pool == cur_pool:
                prev_t = t
            else:
                if cur_start is not None and cur_pool is not None:
                    windows.append({"pool": cur_pool, "start_s": cur_start, "end_s": prev_t + 1, "duration_s": prev_t - cur_start + 1})
                cur_start = t
                cur_pool = pool
                prev_t = t
        else:
            if cur_start is not None and cur_pool is not None:
                windows.append({"pool": cur_pool, "start_s": cur_start, "end_s": prev_t + 1, "duration_s": prev_t - cur_start + 1})
                cur_start = None
                cur_pool = None
    if cur_start is not None and cur_pool is not None:
        windows.append({"pool": cur_pool, "start_s": cur_start, "end_s": prev_t + 1, "duration_s": prev_t - cur_start + 1})

    durations = [w["duration_s"] for w in windows]
    return {
        "total_gap_candidate_s": sum(durations),
        "window_count": len(windows),
        "max_window_s": max(durations) if durations else 0,
        "windows_ge_2s": sum(1 for d in durations if d >= 2),
        "windows_ge_4s": sum(1 for d in durations if d >= 4),
        "windows": windows,
    }


def replay_act_encounter(
    fight: dict[str, Any],
    *,
    dps: float | None = None,
    dps_by_form: dict[str, float] | None = None,
    busy_uptime: float = 1.0,
    limited_uptime: float = 0.0,
    include_low: bool = False,
    beast_middle: float = 1.0,
    jamanra_refill_extra_fraction: float = 0.0,
    doryani_shield_extra_fraction: float = 0.0,
) -> dict[str, Any]:
    """Replay an Act Boss encounter schedule per pool without carrying overkill across pools.

    Matches `replay.py:pace` bit-for-bit when uniform `dps` is provided and extra sensitivity
    fractions are `0.0`, while also supporting form-specific PoB2 DPS (`dps_by_form`) and
    explicit Act 2 refill / Act 3 shield / Act 6 middle-pool sensitivity scenarios.
    """
    if not (0.0 <= busy_uptime <= 1.0):
        raise ValueError(f"busy_uptime must be in [0, 1], got {busy_uptime}")
    if not (0.0 <= limited_uptime <= 1.0):
        raise ValueError(f"limited_uptime must be in [0, 1], got {limited_uptime}")
    if dps is not None and (dps < 0.0 or not math.isfinite(dps)):
        raise ValueError(f"dps must be finite and nonnegative, got {dps}")

    act = int(fight["act"])
    rows = generate_ticks(fight)
    pools_out: list[dict[str, Any]] = []
    all_cleared = True

    for p in fight.get("pools") or []:
        pid = int(p["id"])
        form_name = str(p["form"])
        subset = [r for r in rows if int(r["pool"]) == pid]
        base_frac = float(beast_middle) if (act == 6 and pid == 2) else float(p["fraction"])
        extra_frac = 0.0
        if act == 2 and pid == 1:
            extra_frac += max(0.0, float(jamanra_refill_extra_fraction))
        if act == 3 and pid == 1:
            extra_frac += max(0.0, float(doryani_shield_extra_fraction))
        hp = float(p["solo_life_estimate"]) * (base_frac + extra_frac)

        pool_dps: float | None = dps
        if dps_by_form is not None and form_name in dps_by_form:
            pool_dps = float(dps_by_form[form_name])
            if pool_dps < 0.0 or not math.isfinite(pool_dps):
                raise ValueError(f"Invalid form DPS for {form_name}: {pool_dps}")

        effective = 0.0
        reached: int | None = None
        pressure_s = 0
        for r in subset:
            mode = str(r["mode"])
            weight = 1.0 if mode == "active" else (float(limited_uptime) if mode == "limited" else 0.0)
            is_busy = bool(r["pressure"]) or (include_low and bool(r["possible_low"]))
            if is_busy and mode in ("active", "limited"):
                pressure_s += 1
            if is_busy:
                weight *= float(busy_uptime)
            effective += weight
            if reached is None and pool_dps is not None and effective * pool_dps >= hp:
                reached = int(r["t_s"]) + 1

        shortfall = round(max(0.0, hp - effective * pool_dps), 2) if pool_dps is not None else None
        if shortfall is None or shortfall > 0.0:
            all_cleared = False

        pools_out.append({
            "act": act,
            "enemy_level": int(fight["area_level"]),
            "pool": pid,
            "form": form_name,
            "fraction_applied": round(base_frac + extra_frac, 4),
            "target_life": round(hp, 2),
            "active_s": sum(1 for r in subset if r["mode"] == "active"),
            "limited_s": sum(1 for r in subset if r["mode"] == "limited"),
            "transition_s": sum(1 for r in subset if r["mode"] == "transition"),
            "other_noncombat_s": sum(1 for r in subset if r["mode"] not in ("active", "limited", "transition")),
            "pressure_s": pressure_s,
            "effective_s": round(effective, 3),
            "required_dps": round(hp / effective, 2) if effective > 0 else "unreachable",
            "input_dps": round(pool_dps, 2) if pool_dps is not None else None,
            "reached_by_t_s": reached,
            "shortfall": shortfall,
            "pace_met": bool(shortfall == 0.0) if shortfall is not None else None,
        })

    mode_clock = dict(fight.get("mode_seconds") or {})
    combat_clock_s = int(mode_clock.get("active", 0)) + int(mode_clock.get("limited", 0))
    excluded_noncombat_s = sum(
        int(v) for k, v in mode_clock.items() if k not in ("active", "limited")
    )
    total_target_life = round(sum(float(pr["target_life"]) for pr in pools_out), 2)
    total_shortfall = (
        round(sum(float(pr["shortfall"] or 0.0) for pr in pools_out), 2)
        if all(pr["shortfall"] is not None for pr in pools_out)
        else None
    )

    return {
        "act": act,
        "boss": str(fight["boss"]),
        "area_id": str(fight["area_id"]),
        "enemy_level": int(fight["area_level"]),
        "duration_s": int(fight["duration_s"]),
        "mode_seconds": mode_clock,
        "combat_clock_s": combat_clock_s,
        "excluded_noncombat_s": excluded_noncombat_s,
        "total_target_life": total_target_life,
        "total_shortfall": total_shortfall,
        "all_pools_cleared_on_schedule": all_cleared if total_shortfall is not None else None,
        "pools": pools_out,
        "recovery_windows": analyze_recovery_windows(rows),
    }


_PAIR_CLAUSE_RE = re.compile(r"([A-Za-z0-9_]+)\s+(fire|cold|lightning|chaos)\s+(\[\([^\]]*\)\])")


def parse_form_resistance_info(form_stat: dict[str, Any], element: str) -> dict[str, Any]:
    """Extract unique and normal resistance values for `element`, preserving unresolved intervals as `'unknown'`.

    Never coerces `None` / blank CSV cells to `0`. When `unique_{element}_pct_unverified` is
    `None` (e.g. Act 4 `KaruiCaptainBoss` Fire at `area_level = 53` between `(45, 15)` and
    `(64, 20)`), returns `unique_status = 'unknown'` and `unique_bracket = (15, 20)`.
    """
    el = element.strip().lower()
    if el not in ("fire", "cold", "lightning", "chaos"):
        raise ValueError(f"Unsupported resistance element: {element}")

    raw_u = form_stat.get(f"unique_{el}_pct_unverified")
    raw_n = form_stat.get(f"normal_{el}_pct_unverified")
    norm_val: int | None = None if (raw_n is None or str(raw_n).strip() == "") else int(raw_n)

    if raw_u is not None and str(raw_u).strip() != "":
        u_int = int(raw_u)
        return {
            "element": el,
            "unique_status": "verified_table_point",
            "unique_pct": u_int,
            "unique_bracket": (u_int, u_int),
            "normal_pct": norm_val,
        }

    # Unresolved breakpoint interval: parse `unique_level_value_pairs`
    area_lvl = int(form_stat.get("area_level") or 1)
    pairs_text = str(form_stat.get("unique_level_value_pairs") or "")
    bracket: tuple[int, int] | None = None
    for m in _PAIR_CLAUSE_RE.finditer(pairs_text):
        _, clause_el, list_literal = m.groups()
        if clause_el.lower() != el:
            continue
        pts = [(int(lv), int(val)) for lv, val in ast.literal_eval(list_literal)]
        pts.sort(key=lambda kv: kv[0])
        lo_val = pts[0][1]
        hi_val = pts[-1][1]
        for idx in range(len(pts) - 1):
            l0, v0 = pts[idx]
            l1, v1 = pts[idx + 1]
            if l0 <= area_lvl <= l1:
                lo_val = min(v0, v1)
                hi_val = max(v0, v1)
                break
        bracket = (lo_val, hi_val)
        break

    return {
        "element": el,
        "unique_status": "unknown",
        "unique_pct": None,
        "unique_bracket": bracket,
        "normal_pct": norm_val,
    }


def compute_form_armour_evasion(
    form_stat: dict[str, Any],
    armour_model: str = "additive_inc",
) -> tuple[int, int]:
    """Compute `(enemy_armour, enemy_evasion)` from `level_base_*` and `type_*_raw`.

    - `'additive_inc'` (PoB2 `Modules/Data.lua` + `Data/Bosses.lua`):
      `round(level_base * (100 + raw) / 100)` (`raw = 0 -> 1.0x`, `raw = 100 -> 2.0x`).
    - `'proportional_mult'` (`Data/Spectres.lua` raw percentage):
      `round(level_base * raw / 100)` (`raw = 0 -> 0`, `raw = 100 -> 1.0x`).
    """
    base_arm = int(form_stat["level_base_armour"])
    raw_arm = int(form_stat["type_armour_raw"])
    base_ev = int(form_stat["level_base_evasion"])
    raw_ev = int(form_stat["type_evasion_raw"])
    if armour_model == "additive_inc":
        return (
            int(round(base_arm * (100 + raw_arm) / 100.0)),
            int(round(base_ev * (100 + raw_ev) / 100.0)),
        )
    if armour_model == "proportional_mult":
        return (
            int(round(base_arm * raw_arm / 100.0)),
            int(round(base_ev * raw_ev / 100.0)),
        )
    raise ValueError(f"Unsupported armour_model: {armour_model}")


def build_act_encounter_player_config(
    act: int,
    encounter_area_level: int,
    *,
    include_candlemass: bool = True,
) -> dict[str, Any]:
    """Build the player-side PoB2 campaign config for `act`, strictly independent of `player_level`.

    Applies the Act's resistance penalty and enables ONLY campaign quest rewards whose Act
    and AreaLevel occur prior to (or inside, for Ogham Manor Floor 1 Candlemass) the encounter.
    """
    if act not in ACT_RESISTANCE_PENALTY:
        raise ValueError(f"Unsupported Act {act}; expected 1..6")
    cfg: dict[str, Any] = {
        **HONEST_CAMPAIGN_CONFIG,
        "resistancePenalty": ACT_RESISTANCE_PENALTY[act],
        "enemyLevel": int(encounter_area_level),
    }
    for quest_key, q_act, q_area_lvl in ACT_QUEST_REWARDS:
        if quest_key == "questAct 1Ogham ManorCandlemass" and not include_candlemass:
            cfg[quest_key] = False
            continue
        unlocked = (q_act < act) or (q_act == act and q_area_lvl <= encounter_area_level)
        if not unlocked:
            cfg[quest_key] = False
    return cfg


def build_act_boss_form_config(
    base_config: dict[str, Any],
    form_stat: dict[str, Any],
    *,
    resistance_mode: str = "unique_low",
    armour_model: str = "additive_inc",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Overlay exact form-level enemy overrides onto `base_config` for `PoBWorker`.

    `resistance_mode`:
      - `'unique_low'`: unique resistances using lower bound for any `'unknown'` breakpoint
      - `'unique_high'`: unique resistances using upper bound for any `'unknown'` breakpoint
      - `'normal'`: normal area listing resistances (`normal_*_pct_unverified`)
      - `'pob_default_boss'`: control mode omitting explicit resist/armour/evasion overrides
        so PoB2 uses its stock `enemyIsBoss = "Boss"` placeholders (`+30/+30/+30/0`).

    Returns `(pob_config, form_defence_summary)`.
    """
    if resistance_mode not in ("unique_low", "unique_high", "normal", "pob_default_boss"):
        raise ValueError(f"Unsupported resistance_mode: {resistance_mode}")

    enemy_lvl = int(form_stat["area_level"])
    cfg = dict(base_config)
    cfg["enemyIsBoss"] = "Boss"
    cfg["enemyLevel"] = enemy_lvl

    res_details = {el: parse_form_resistance_info(form_stat, el) for el in ("fire", "cold", "lightning", "chaos")}
    unknown_elements = [el for el, info in res_details.items() if info["unique_status"] == "unknown"]

    if resistance_mode == "pob_default_boss":
        for k in (
            "enemyFireResist",
            "enemyColdResist",
            "enemyLightningResist",
            "enemyChaosResist",
            "enemyArmour",
            "enemyEvasion",
        ):
            cfg.pop(k, None)
        summary = {
            "form": str(form_stat["form"]),
            "enemy_level": enemy_lvl,
            "resistance_mode": resistance_mode,
            "armour_model": "pob_default_base",
            "applied_resists": {"fire": 30, "cold": 30, "lightning": 30, "chaos": 0},
            "applied_armour": int(form_stat["level_base_armour"]),
            "applied_evasion": int(form_stat["level_base_evasion"]),
            "applied_accuracy": int(form_stat["level_base_accuracy"]),
            "unknown_unique_elements": unknown_elements,
            "raw_resistance_info": res_details,
        }
        return cfg, summary

    applied_res: dict[str, int] = {}
    for el, info in res_details.items():
        if resistance_mode == "normal":
            if info["normal_pct"] is None:
                raise ValueError(f"Missing normal_{el}_pct_unverified on {form_stat['form']}")
            applied_res[el] = int(info["normal_pct"])
        else:
            if info["unique_pct"] is not None:
                applied_res[el] = int(info["unique_pct"])
            elif info["unique_bracket"] is not None:
                lo_v, hi_v = info["unique_bracket"]
                applied_res[el] = int(lo_v if resistance_mode == "unique_low" else hi_v)
            else:
                raise ValueError(
                    f"Unresolvable unknown unique_{el}_pct_unverified on {form_stat['form']} (refusing to coerce to 0)"
                )

    arm_val, ev_val = compute_form_armour_evasion(form_stat, armour_model=armour_model)
    cfg["enemyFireResist"] = applied_res["fire"]
    cfg["enemyColdResist"] = applied_res["cold"]
    cfg["enemyLightningResist"] = applied_res["lightning"]
    cfg["enemyChaosResist"] = applied_res["chaos"]
    cfg["enemyArmour"] = arm_val
    cfg["enemyEvasion"] = ev_val

    summary = {
        "form": str(form_stat["form"]),
        "enemy_level": enemy_lvl,
        "resistance_mode": resistance_mode,
        "armour_model": armour_model,
        "applied_resists": applied_res,
        "applied_armour": arm_val,
        "applied_evasion": ev_val,
        "applied_accuracy": int(form_stat["level_base_accuracy"]),
        "unknown_unique_elements": unknown_elements,
        "raw_resistance_info": res_details,
    }
    return cfg, summary


def validate_campaign_boss_pack(pack: CampaignBossPack) -> dict[str, Any]:
    """Run full offline structural, join, damage-split, and reference-replay checks on `pack`."""
    doc = pack.encounters_doc
    if int(doc.get("version") or 0) != 2:
        raise AssertionError(f"Expected encounters.json version 2, got {doc.get('version')}")
    if str(doc.get("snapshot_steam_build") or "") != "27379638":
        raise AssertionError(f"Expected snapshot_steam_build 27379638, got {doc.get('snapshot_steam_build')}")

    fights = pack.encounters
    if [int(f["act"]) for f in fights] != [1, 2, 3, 4, 5, 6]:
        raise AssertionError("Encounters are not ordered Acts 1..6")
    if tuple(int(f["area_level"]) for f in fights) != EXPECTED_ACT_AREA_LEVELS:
        raise AssertionError(f"Unexpected encounter area_levels: {[f['area_level'] for f in fights]}")
    if tuple(str(f["area_id"]) for f in fights) != EXPECTED_ACT_AREA_IDS:
        raise AssertionError(f"Unexpected encounter area_ids: {[f['area_id'] for f in fights]}")

    # Pool & encounter mapping checks
    expected_pools: dict[int, list[tuple[str, float]]] = {
        1: [("BaronHumanForm", 0.50), ("BaronCorruptedWolfForm", 1.00)],
        2: [("PerennialKing", 1.00)],
        3: [("DoryaniPast", 0.50), ("DoryaniMech", 1.00)],
        4: [("KaruiCaptainBoss", 0.50), ("KaruiCaptainBoss2", 0.82), ("KaruiCaptainBoss3", 1.00)],
        5: [("LumeriusBoss", 0.80), ("LumeriusBoss", 1.00)],
        6: [("TheBeastPhase1", 1.00), ("TheBeastPhase2", 1.00), ("TheBeastPhase3", 1.00)],
    }
    total_pools = 0
    pool_forms_by_act: dict[int, list[str]] = {}
    for f in fights:
        act = int(f["act"])
        got = [(str(p["form"]), round(float(p["fraction"]), 4)) for p in (f.get("pools") or [])]
        if got != expected_pools[act]:
            raise AssertionError(f"Act {act} pool mapping mismatch: got {got}, expected {expected_pools[act]}")
        if act == 1 and any(p["form"] == "BaronHumanFormWolf" for p in f["pools"]):
            raise AssertionError("Act 1 Geonor must skip an extra life pool for BaronHumanFormWolf")
        total_pools += len(got)
        pool_forms_by_act[act] = [g[0] for g in got]
    if total_pools != 13:
        raise AssertionError(f"Expected 13 pools, got {total_pools}")

    # Boss CSV composite key & source counts
    if len(pack.act_bosses_rows) != 76:
        raise AssertionError(f"Expected 76 rows in act-bosses-27379638.csv, got {len(pack.act_bosses_rows)}")
    boss_keys = {(r["steam_build"], r["area_id"], r["monster_id"]) for r in pack.act_bosses_rows}
    if len(boss_keys) != 76:
        raise AssertionError("Composite key (steam_build, area_id, monster_id) is not unique across 76 boss rows")
    area_list_cnt = sum(1 for r in pack.act_bosses_rows if r["source"] == "area boss list")
    inferred_cnt = sum(1 for r in pack.act_bosses_rows if r["source"] == "inferred related form")
    distinct_areas = len({r["area_id"] for r in pack.act_bosses_rows})
    if (area_list_cnt, inferred_cnt, distinct_areas) != (71, 5, 65):
        raise AssertionError(
            f"Unexpected boss CSV coverage: area_list={area_list_cnt}, inferred={inferred_cnt}, areas={distinct_areas}"
        )

    # Segments, events, timeline & phase ordering checks
    if len(pack.segments_rows) != 46:
        raise AssertionError(f"Expected 46 segments, got {len(pack.segments_rows)}")
    if len(pack.events_rows) != 291 or len({e["id"] for e in pack.events_rows}) != 291:
        raise AssertionError("Expected 291 unique events")
    if len(pack.timeline_rows) != 1081:
        raise AssertionError(f"Expected 1081 timeline rows, got {len(pack.timeline_rows)}")
    if len(pack.observations_rows) != 27:
        raise AssertionError(f"Expected 27 fight observation rows, got {len(pack.observations_rows)}")

    hits = list(doc.get("hit_profiles") or [])
    if len(hits) != 40 or len(pack.act_hits_rows) != 40:
        raise AssertionError("Expected 40 hit profiles")
    skills_by_id = {str(h["skill"]): h for h in hits}
    if len(skills_by_id) != 40:
        raise AssertionError("Hit profile skill IDs are not unique")
    attack_cnt = sum(1 for h in hits if h["kind"] == "attack")
    spell_cnt = sum(1 for h in hits if h["kind"] == "spell")
    if (attack_cnt, spell_cnt) != (38, 2):
        raise AssertionError(f"Expected 38 attacks and 2 spells, got {attack_cnt} and {spell_cnt}")

    # Unique join of all 40 hits to encounter form_stats AND act-bosses CSV on (steam_build, act, area_level, boss, form)
    boss_join_index: dict[tuple[str, int, int, str, str], list[dict[str, str]]] = {}
    for br in pack.act_bosses_rows:
        bkey = (str(br["steam_build"]), int(br["act"]), int(br["area_level"]), str(br["boss"]), str(br["form"]))
        boss_join_index.setdefault(bkey, []).append(br)

    sampled_forms: set[str] = set()
    for h in hits:
        act = int(h["act"])
        form_name = str(h["form"])
        sampled_forms.add(form_name)
        fstat = fights[act - 1]["form_stats"][form_name]
        for fld in ("steam_build", "boss", "act", "form", "area_level"):
            if h[fld] != fstat[fld]:
                raise AssertionError(f"Hit join mismatch on {fld} for {h['skill']}")
        if str(h["skill"]) not in str(fstat["granted_effect_ids"]).split(" | "):
            raise AssertionError(f"Hit skill {h['skill']} missing from {form_name} granted_effect_ids")
        bkey = (str(h["steam_build"]), act, int(h["area_level"]), str(h["boss"]), form_name)
        matches = boss_join_index.get(bkey) or []
        if len(matches) != 1:
            raise AssertionError(f"Hit {h['skill']} did not resolve uniquely in act-bosses CSV: {len(matches)} matches")

    # Reconstruct all 1,081 timeline ticks and check segment contiguity & phase/pool monotonicity
    generated_all_ticks: list[dict[str, str]] = []
    for f in fights:
        act = int(f["act"])
        segs = list(f.get("segments") or [])
        cursor = 0
        prev_phase = 1
        prev_pool = 1
        for seg in segs:
            s0, s1 = int(seg["start_s"]), int(seg["end_s"])
            if s0 != cursor or s1 <= s0:
                raise AssertionError(f"Act {act} non-contiguous segment [{s0}, {s1}) at {cursor}")
            ph, pl = int(seg["phase"]), int(seg["pool"])
            if ph < prev_phase or pl < prev_pool:
                raise AssertionError(f"Act {act} out-of-order phase/pool ({ph}, {pl}) after ({prev_phase}, {prev_pool})")
            prev_phase, prev_pool = ph, pl
            cursor = s1
        if cursor != int(f["duration_s"]):
            raise AssertionError(f"Act {act} segments end at {cursor}, expected duration {f['duration_s']}")
        if sum(int(v) for v in (f.get("mode_seconds") or {}).values()) != int(f["duration_s"]):
            raise AssertionError(f"Act {act} mode_seconds sum mismatch")
        for tk in generate_ticks(f):
            if tk["mode"] == "cinematic" and tk["visible"] != "":
                raise AssertionError(f"Act {act} cinematic tick {tk['t_s']} has visible events")
            generated_all_ticks.append({k: str(v) for k, v in tk.items()})

    if generated_all_ticks != pack.timeline_rows:
        raise AssertionError("Generated 1,081 one-second timeline rows differ from timeline.csv")

    # Hit-tests 100% component split checks across all 94 rows
    if len(pack.hit_tests_rows) != 94:
        raise AssertionError(f"Expected 94 rows in hit-tests.csv, got {len(pack.hit_tests_rows)}")
    for case in pack.hit_tests_rows:
        prof = skills_by_id[case["skill"]]
        raw_tot = float(case["estimated_raw_total"])
        expected_roll = float(prof["estimated_" + case["roll"]])
        if not math.isclose(raw_tot, expected_roll, rel_tol=1e-9, abs_tol=1e-6):
            raise AssertionError(f"Hit test {case['skill']} ({case['roll']}) raw total {raw_tot} != {expected_roll}")
        parts_sum = sum(
            float(case[col])
            for col in ("physical_raw", "fire_raw", "cold_raw", "lightning_raw", "chaos_raw")
        )
        if not math.isclose(parts_sum, raw_tot, rel_tol=1e-9, abs_tol=1e-6):
            raise AssertionError(f"Hit test {case['skill']} ({case['roll']}) damage split {parts_sum} != {raw_tot}")

    # Reference replay parity assertions from check_replay.py
    ref_replays = [replay_act_encounter(f) for f in fights]
    ref_pools = [p for r in ref_replays for p in r["pools"]]
    if len(ref_pools) != 13 or sum(int(p["active_s"]) for p in ref_pools) != 717:
        raise AssertionError("Reference replay active seconds != 717 across 13 pools")
    a5_full = replay_act_encounter(fights[4], dps=20000.0)
    if [p["shortfall"] for p in a5_full["pools"]] != [0.0, 0.0]:
        raise AssertionError(f"Act 5 20k DPS full-uptime parity failed: {a5_full['pools']}")
    a5_busy = replay_act_encounter(fights[4], dps=20000.0, busy_uptime=0.6)
    if [p["shortfall"] for p in a5_busy["pools"]] != [56892.8, 77116.0]:
        raise AssertionError(f"Act 5 20k DPS 0.6 busy_uptime parity failed: {a5_busy['pools']}")
    a6_mid = replay_act_encounter(fights[5], beast_middle=0.75)
    if a6_mid["pools"][1]["target_life"] != 404745.75:
        raise AssertionError(f"Act 6 0.75 middle pool parity failed: {a6_mid['pools'][1]}")
    a1_lim = replay_act_encounter(fights[0], limited_uptime=0.5)
    if a1_lim["pools"][1]["effective_s"] != 130.5:
        raise AssertionError(f"Act 1 0.5 limited_uptime parity failed: {a1_lim['pools'][1]}")

    # Track unknown resistance breakpoints and unsampled encounter pool forms explicitly
    unknown_resist_forms: list[dict[str, Any]] = []
    unsampled_pool_forms: list[dict[str, Any]] = []
    seen_forms: set[tuple[int, str]] = set()
    for f in fights:
        act = int(f["act"])
        for p in f["pools"]:
            fname = str(p["form"])
            if (act, fname) in seen_forms:
                continue
            seen_forms.add((act, fname))
            fstat = f["form_stats"][fname]
            for el in ("fire", "cold", "lightning", "chaos"):
                rinfo = parse_form_resistance_info(fstat, el)
                if rinfo["unique_status"] == "unknown":
                    unknown_resist_forms.append({
                        "act": act,
                        "form": fname,
                        "area_level": int(fstat["area_level"]),
                        "element": el,
                        "unique_bracket": rinfo["unique_bracket"],
                        "normal_pct": rinfo["normal_pct"],
                    })
            if fname not in sampled_forms:
                unsampled_pool_forms.append({
                    "act": act,
                    "boss": str(f["boss"]),
                    "form": fname,
                    "incoming_damage_status": "unknown",
                })

    return {
        "valid": True,
        "encounters": len(fights),
        "pools": total_pools,
        "total_active_s": 717,
        "segments": len(pack.segments_rows),
        "events": len(pack.events_rows),
        "timeline_seconds": len(pack.timeline_rows),
        "boss_records": len(pack.act_bosses_rows),
        "hit_profiles": len(hits),
        "hit_tests": len(pack.hit_tests_rows),
        "observations": len(pack.observations_rows),
        "sampled_forms_count": len(sampled_forms),
        "unknown_resist_breakpoints": unknown_resist_forms,
        "unsampled_pool_forms": unsampled_pool_forms,
    }


def _max_gem_level_for_char_level(gem: GemInfo | None, char_level: int) -> int:
    """Return the highest legal PoE2 gem level `1..20` whose level requirement `<= char_level`."""
    lvl = max(1, int(char_level))
    if gem is not None and getattr(gem, "level_reqs", None):
        best = 1
        for glvl, req in sorted(gem.level_reqs.items()):
            if int(glvl) <= 20 and int(req or 1) <= lvl:
                best = max(best, int(glvl))
        return best
    # Standard PoE2 Uncut Skill Gem progression table fallback
    thresholds = (
        (1, 1), (2, 4), (3, 6), (4, 10), (5, 14),
        (6, 18), (7, 22), (8, 26), (9, 31), (10, 36),
        (11, 41), (12, 46), (13, 52), (14, 58), (15, 64),
        (16, 66), (17, 72), (18, 78), (19, 84), (20, 90),
    )
    best_fb = 1
    for glvl, req in thresholds:
        if req <= lvl:
            best_fb = glvl
    return best_fb


def _support_slots_for_char_level(char_level: int) -> int:
    """Legal PoE2 Jeweller's Orb support socket cap at `char_level` during campaign/early maps."""
    lvl = int(char_level)
    if lvl < 25:
        return 2  # 3-Link (Basic)
    if lvl < 55:
        return 3  # 4-Link (Lesser Jeweller's Orb ~Act 2/3)
    if lvl < 80:
        return 4  # 5-Link (Greater Jeweller's Orb ~Act 5/6)
    return 5


def _gear_tier_for_char_level(char_level: int) -> str:
    lvl = int(char_level)
    if lvl <= 33:
        return "campaign_early"
    if lvl <= 56:
        return "campaign_mid"
    return "starter"


def construct_act_checkpoint_spec(
    worker: PoBWorker,
    gd: GameData,
    econ: EconomySnapshot,
    build_export: dict[str, Any],
    *,
    act: int,
    encounter_area_level: int,
    player_level: int | None = None,
    use_roadmap_checkpoint: bool = False,
    fast_mode: bool = False,
) -> dict[str, Any]:
    """Construct and validate a build's legal PoB2 character spec for `act` at `player_level`.

    Strictly decouples `player_level` from `encounter_area_level`:
    - `player_level` determines character level, passive point budget, equippable rare item bases/affixes,
      gem level requirements, and Jeweller's Orb link slots.
    - `(act, encounter_area_level)` determines the Act resistance penalty, prior Act quest rewards
      (Spirit/Life/Res), Ascendancy trial cap for that Act, and enemy `area_level`.
    """
    cls_name = str(build_export.get("className") or "")
    asc_name = str(build_export.get("ascendancy") or "")
    cls: ClassInfo = next(c for c in gd.classes.values() if c.name.lower() == cls_name.lower())
    asc: AscendancyInfo = next(a for a in cls.ascendancies if a.name.lower() == asc_name.lower())
    s1b = bool(build_export.get("oneButton", False))
    stages = list(build_export.get("levelingStages") or [])
    if not stages:
        raise ValueError(f"Build {build_export.get('id')} has no levelingStages")

    n_camp_stgs = max(4, len(stages) - 3)
    if use_roadmap_checkpoint:
        stg_idx = (act - 1) if len(stages) >= 9 else ROADMAP_STAGE_INDEX_BY_ACT[act]
        template_stage = stages[min(stg_idx, len(stages) - 1)]
        eff_player_level = int(player_level if player_level is not None else template_stage["level"])
    else:
        eff_player_level = int(player_level if player_level is not None else encounter_area_level)
        # Select the highest campaign roadmap stage unlocked by `eff_player_level`
        eligible = [s for s in stages[:n_camp_stgs] if int(s.get("level", 14)) <= eff_player_level]
        template_stage = eligible[-1] if eligible else stages[0]

    eff_player_level = max(1, min(100, eff_player_level))

    # Ascendancy points: gated by BOTH Act trial progression AND player level
    act_asc_cap = MAX_ASCENDANCY_POINTS_BY_ACT[act]
    lvl_asc_cap = 0 if eff_player_level < 22 else (2 if eff_player_level < 38 else (4 if eff_player_level < 58 else 6))
    eff_asc_pts = min(act_asc_cap, lvl_asc_cap)
    full_asc_nodes = [int(n) for n in (build_export.get("ascNodes") or ())]
    alloc_asc = _slice_ascendancy_by_points(gd, full_asc_nodes, eff_asc_pts)

    # Connected passive prefix for `(eff_player_level, act)`
    quest_pts = EARNED_QUEST_PASSIVE_POINTS_BY_ACT[act]
    passive_budget = max(1, (eff_player_level - 1) + quest_pts)
    if use_roadmap_checkpoint and player_level is None:
        raw_stg_nodes = [int(n) for n in (template_stage.get("nodes") or ())]
        main_only = [n for n in raw_stg_nodes if not gd.nodes.get(n, {}).get("ascendancyName")]
    else:
        # Build ordered main-tree progression from stages 1..7 so early pathing order is preserved
        ordered_main: list[int] = []
        seen_m: set[int] = set()
        for s in stages:
            for nid in (s.get("nodes") or ()):
                ni = int(nid)
                if ni not in seen_m and not gd.nodes.get(ni, {}).get("ascendancyName"):
                    ordered_main.append(ni)
                    seen_m.add(ni)
        for nid in (build_export.get("mainNodes") or ()):
            ni = int(nid)
            if ni not in seen_m and not gd.nodes.get(ni, {}).get("ascendancyName"):
                ordered_main.append(ni)
                seen_m.add(ni)
        if len(ordered_main) >= passive_budget:
            prefix_cand = ordered_main[:passive_budget]
            # Guarantee 100% graph connectivity from class start
            connected = _bfs_connected_prefix(gd.main_graph, cls.start_node_id, ordered_main, passive_budget)
            main_only = connected if len(connected) >= len(prefix_cand) else prefix_cand
        else:
            main_only = ordered_main

    # Never allocate 1-Life Chaos Inoculation during campaign Acts 1-6 (player_level <= 68)
    if eff_player_level <= 68 and CI_NODE_ID in main_only:
        main_only = [n for n in main_only if n != CI_NODE_ID]
    combined_nodes = [*main_only, *alloc_asc]

    # Active skill selection: must be legally unlocked at `eff_player_level` & `eff_asc_pts`
    cand_skill_names: list[str] = []
    for cand_n in (
        str(template_stage.get("skill") or ""),
        str(stages[0].get("skill") or ""),
        str(build_export.get("startSkill") or ""),
        str(build_export.get("mainSkill") or ""),
    ):
        if cand_n and cand_n not in cand_skill_names:
            cand_skill_names.append(cand_n)

    active_gem: GemInfo | None = None
    for cname in cand_skill_names:
        g_obj = gd.gems_by_name.get(cname)
        if g_obj is not None and gd.is_skill_unlocked(
            g_obj,
            eff_player_level,
            ascendancy_name=asc_name,
            allocated_asc_nodes=alloc_asc,
            max_asc_points=eff_asc_pts,
        ):
            active_gem = g_obj
            break
    if active_gem is None:
        active_gem = gd.gems_by_name[str(stages[0].get("skill") or build_export["mainSkill"])]

    gem_lvl = (
        int(template_stage["skillGroups"][0].get("level") or _max_gem_level_for_char_level(active_gem, eff_player_level))
        if (use_roadmap_checkpoint and player_level is None and template_stage.get("skillGroups"))
        else _max_gem_level_for_char_level(active_gem, eff_player_level)
    )
    max_sups = (
        len(template_stage.get("supports") or ())
        if (use_roadmap_checkpoint and player_level is None)
        else _support_slots_for_char_level(eff_player_level)
    )

    sup_names_src = list(template_stage.get("supports") or ())
    if active_gem.name != template_stage.get("skill"):
        for s in stages:
            if s.get("skill") == active_gem.name:
                sup_names_src = list(s.get("supports") or ())
                break
    sup_objs: list[GemInfo] = []
    for sn in sup_names_src:
        so = gd.gems_by_name.get(str(sn))
        if so is not None and so.is_support and so.req_level <= eff_player_level:
            sup_objs.append(so)
            if len(sup_objs) >= max_sups:
                break

    sp_objs: list[GemInfo] = []
    for spn in (template_stage.get("spiritGems") or ()):
        spo = gd.gems_by_name.get(str(spn))
        if spo is not None and gd.is_skill_unlocked(
            spo,
            eff_player_level,
            ascendancy_name=asc_name,
            allocated_asc_nodes=alloc_asc,
            max_asc_points=eff_asc_pts,
        ):
            sp_objs.append(spo)

    u_grps: list[dict[str, Any]] = []
    for sgrp in (template_stage.get("skillGroups") or [])[1:]:
        gn = str(sgrp.get("name") or "")
        role = str(sgrp.get("role") or "")
        if not gn or role in ("spirit", "innate"):
            continue
        go = gd.gems_by_name.get(gn)
        if go is None or not gd.is_skill_unlocked(
            go,
            eff_player_level,
            ascendancy_name=asc_name,
            allocated_asc_nodes=alloc_asc,
            max_asc_points=eff_asc_pts,
        ):
            continue
        gl_u = _max_gem_level_for_char_level(go, eff_player_level)
        gms = [{"id": go.id, "name": go.name, "level": gl_u, "quality": 0}]
        for sub_sn in (sgrp.get("supports") or []):
            so = gd.gems_by_name.get(str(sub_sn))
            if so is not None and (not so.is_support or so.req_level <= eff_player_level):
                gms.append({
                    "id": so.id,
                    "name": so.name,
                    "level": 1 if so.is_support else _max_gem_level_for_char_level(so, eff_player_level),
                    "quality": 0,
                })
        # Skip curseless Blasphemy groups when the curse itself is still level-locked
        if go.name.lower() == "blasphemy" and not any(
            not gd.gems_by_name[g["name"]].is_support for g in gms[1:] if g["name"] in gd.gems_by_name
        ):
            continue
        u_grps.append({
            "label": f"{role.title() or 'Utility'} ({go.name})",
            "enabled": True,
            "includeInFullDPS": role == "co_dps",
            "gems": gms,
        })

    # Gear synthesis capped strictly at `char_level = eff_player_level` (0 Uniques during campaign)
    def_prof = str(build_export.get("defenseProfile") or "") or None
    if CI_NODE_ID not in combined_nodes and def_prof in ("ci_es", "ci_evasion_es"):
        def_prof = "es_hybrid"
    target_skill_name = str(build_export.get("mainSkill") or "")
    off_prof = str(build_export.get("offenseProfile") or "") if active_gem.name == target_skill_name else None
    g_tier = str(template_stage.get("gearTier") or _gear_tier_for_char_level(eff_player_level))
    if not (use_roadmap_checkpoint and player_level is None):
        g_tier = _gear_tier_for_char_level(eff_player_level)

    gear_plan = synthesize_gear_plan(
        gd,
        active_gem,
        tier_name=g_tier,
        char_level=eff_player_level,
        economy=econ,
        max_divines=0.0,
        ascendancy_name=asc_name,
        defense_profile_override=def_prof,
        offense_profile_override=off_prof or None,
        excluded_notables=_alloc_notable_names(gd, combined_nodes),
        empty_offhand=False,
        giants_blood_shield=False,
    )
    gear_plan.items = cap_charms_to_belt(gear_plan.items, eff_player_level)

    base_player_cfg = build_act_encounter_player_config(act, encounter_area_level)
    attr_choices = {str(k): int(v) for k, v in (build_export.get("attrChoices") or {}).items()}
    spec = _build_spec_dict(
        cls,
        asc,
        eff_player_level,
        active_gem,
        sup_objs,
        sp_objs,
        gear_plan,
        combined_nodes,
        attr_choices,
        gem_lvl,
        0,
        dict(base_player_cfg),
        include_exports=False,
        export_name=f"{asc_name} {active_gem.name} - Act {act} (Lv {eff_player_level} vs Area Lv {encounter_area_level})",
        utility_groups=u_grps,
        game_data=gd,
        main_count=1,
        one_button=s1b,
    )
    spec["includeGroupWitness"] = True
    ev = worker.evaluate_spec(spec)
    if not ev.ok:
        raise RuntimeError(f"PoB2 failed evaluating {build_export.get('id')} at Act {act}: {ev.error}")

    # Repair attribute requirements & off-attribute gem levels at this exact player_level
    if (
        ev.stats.str_val < ev.stats.req_str
        or ev.stats.dex_val < ev.stats.req_dex
        or ev.stats.int_val < ev.stats.req_int
    ):
        rep_attr, rep_ev = repair_attribute_choices(
            worker, gd, cls, asc, active_gem, main_only, alloc_asc,
            current_choices=spec.get("attributeChoices"), eval_result=ev,
        )
        if rep_ev.ok:
            spec["attributeChoices"] = rep_attr
            ev = worker.evaluate_spec(spec)
        if not fast_mode:
            target_res = 50.0 if act <= 2 else (65.0 if act <= 4 else 75.0)
            spec, ev, _ = repair_rare_item_attributes(
                worker, gd, spec, ev, rare_tier=g_tier, target_ele_res=target_res
            )
        spec, ev, _ = fit_off_attribute_gem_levels(worker, gd, spec, ev)
        spec["includeGroupWitness"] = True
        ev = worker.evaluate_spec(spec)

    # Resolve Totem / Spirit-Minion / Companion counts honestly for this Act's actual Spirit pool
    tags = set(active_gem.tags)
    if "totem" in tags:
        tlim = resolve_totem_limit(gd, active_gem, ev.stats, list(spec.get("nodes") or ()), [], spec.get("skills", [])[1:], items=spec.get("items"))
        set_main_skill_count(spec, tlim, game_data=gd)
        ev = worker.evaluate_spec(spec)
    elif "minion" in tags and active_gem.spirit_cost > 0:
        mc = _solve_exact_minion_count(worker, spec)
        set_main_skill_count(spec, mc, game_data=gd)
        ev = worker.evaluate_spec(spec)
    if "totem" not in tags and leaves_spirit_to_an_army(active_gem):
        _, ev_a = solve_companion_minion_army_count(worker, spec)
        if ev_a and ev_a.ok:
            ev = ev_a

    # Enforce nonnegative Spirit balance for this Act's earned quest Spirit (e.g. 30 in Act 1-2, 60 in Act 3-5, 100 in Act 6)
    if ev.ok and ev.stats.spirit_unreserved < -1e-4:
        ev = _enforce_non_negative_spirit(worker, spec, ev, gd)

    # Witness earned config conditions in Headless PoB2 (no unearned Frozen/Shocked/Infusion assumptions!)
    active_sp_objs = [
        gd.gems_by_name[str(sgrp["gems"][0].get("name", ""))]
        for sgrp in (spec.get("skills") or [])[1:]
        if sgrp.get("gems")
        and str(sgrp["gems"][0].get("name", "")) in gd.gems_by_name
        and gd.gems_by_name[str(sgrp["gems"][0].get("name", ""))].spirit_cost > 0
    ]
    witnessed_cfg, witness_notes = witness_earned_config(
        base_player_cfg,
        active_gem,
        active_sp_objs,
        (spec.get("skills") or [])[1:],
        ev.stats,
        group_witnesses=ev.group_witnesses,
        one_button=s1b,
        supports=sup_objs,
        game_data=gd,
    )
    # Preserve Act-gated resistancePenalty & prior quest reward flags after witness_earned_config
    for k, v in base_player_cfg.items():
        if k == "resistancePenalty" or k.startswith("quest"):
            witnessed_cfg[k] = v
    pruned_rest = prune_unwitnessed_utility_groups(
        (spec.get("skills") or [])[1:],
        witnessed_cfg,
        damage_shares=ev.stats.damage_shares(),
        game_data=gd,
        has_rakiatas_flow=any(s.name.lower() == "rakiata's flow" for s in sup_objs),
    )
    if spec.get("skills"):
        spec["skills"] = [spec["skills"][0], *pruned_rest]
    spec["config"] = witnessed_cfg
    sync_main_skill_stat_set(spec, active_gem, gear_plan.offense_profile, game_data=gd)

    return {
        "spec": spec,
        "active_gem": active_gem,
        "supports": sup_objs,
        "gear_plan": gear_plan,
        "player_level": eff_player_level,
        "enemy_area_level": encounter_area_level,
        "passive_count": len(main_only),
        "asc_points": eff_asc_pts,
        "gem_level": gem_lvl,
        "support_slots": max_sups,
        "witnessed_base_config": witnessed_cfg,
        "witness_notes": witness_notes,
        "one_button": s1b,
    }


def evaluate_form_dps_in_pob(
    worker: PoBWorker,
    gd: GameData,
    checkpoint_ctx: dict[str, Any],
    form_stat: dict[str, Any],
    *,
    resistance_mode: str = "unique_low",
    armour_model: str = "additive_inc",
) -> dict[str, Any]:
    """Evaluate a checkpoint spec against one specific boss form in Headless PoB2."""
    spec = copy.deepcopy(checkpoint_ctx["spec"])
    base_cfg = dict(checkpoint_ctx["witnessed_base_config"])
    form_cfg, defence_summary = build_act_boss_form_config(
        base_cfg,
        form_stat,
        resistance_mode=resistance_mode,
        armour_model=armour_model,
    )
    spec["config"] = form_cfg
    spec["includeGroupWitness"] = True
    spec["includeExports"] = False
    ev: EvaluationResult = worker.evaluate_spec(spec)
    if not ev.ok:
        raise RuntimeError(f"PoB2 form evaluation failed on {form_stat['form']}: {ev.error}")

    active_gem: GemInfo = checkpoint_ctx["active_gem"]
    sup_objs: list[GemInfo] = checkpoint_ctx["supports"]
    s1b: bool = checkpoint_ctx["one_button"]

    # Compute unfrozen fallback if Frozen was witnessed, so paid rotation cycle is exact at this enemy level
    unfrozen_fb: float | None = None
    if form_cfg.get("conditionEnemyFrozen"):
        unfrozen_spec = copy.deepcopy(spec)
        unfrozen_cfg = dict(form_cfg)
        unfrozen_cfg["conditionEnemyFrozen"] = False
        unfrozen_spec["config"] = unfrozen_cfg
        sync_main_skill_stat_set(unfrozen_spec, active_gem, checkpoint_ctx["gear_plan"].offense_profile, game_data=gd)
        ev_uf = worker.evaluate_spec(unfrozen_spec)
        if ev_uf.ok:
            unfrozen_fb = float(ev_uf.stats.effective_dps)

    paid = evaluate_paid_boss_cycle(
        active_gem,
        sup_objs,
        ev.stats,
        ev.group_witnesses,
        game_data=gd,
        one_button=s1b,
        unfrozen_fallback_dps=unfrozen_fb,
    )
    return {
        "form": str(form_stat["form"]),
        "enemy_level": int(form_stat["area_level"]),
        "resistance_mode": resistance_mode,
        "armour_model": armour_model,
        "enemy_defences": defence_summary,
        "pob_contact_dps": round(float(ev.stats.effective_dps), 2),
        "delivered_contact_dps": round(float(paid.realized_paid_dps), 2),
        "paid_cycle": {
            "is_consume_payoff": bool(paid.is_consume_payoff),
            "can_freeze_target": bool(paid.can_freeze_pinnacle),
            "duty_cycle_mult": round(float(paid.duty_cycle_mult), 4),
            "mana_throttle_mult": round(float(paid.mana_throttle_mult), 4),
            "utility_overhead_frac": round(float(paid.utility_overhead_frac), 4),
            "shotgun_overlap": round(float(paid.shotgun_overlap), 3),
            "includes_movement_penalty": False,
        },
        "player_stats": {
            "life": round(float(ev.stats.life), 1),
            "es": round(float(ev.stats.energy_shield), 1),
            "mana": round(float(ev.stats.mana), 1),
            "spirit": round(float(ev.stats.spirit), 1),
            "spirit_unreserved": round(float(ev.stats.spirit_unreserved), 1),
            "armour": round(float(ev.stats.armour), 1),
            "evasion": round(float(ev.stats.evasion), 1),
            "evade_pct": round(float(ev.stats.evade_chance), 1),
            "block_pct": round(float(ev.stats.block_chance), 1),
            "fire_res": round(float(ev.stats.fire_res), 1),
            "cold_res": round(float(ev.stats.cold_res), 1),
            "lightning_res": round(float(ev.stats.lightning_res), 1),
            "chaos_res": round(float(ev.stats.chaos_res), 1),
            "ehp": round(float(ev.stats.total_ehp), 1),
            "phys_max_hit": round(float(ev.stats.phys_max_hit), 1),
            "ele_max_hit": round(float(ev.stats.min_ele_max_hit), 1),
            "chaos_max_hit": round(float(ev.stats.chaos_max_hit), 1),
            "hit_chance": round(float(ev.stats.hit_chance), 1),
        },
        "_last_spec": spec,
    }


def evaluate_encounter_hit_tolerance(
    worker: PoBWorker,
    pack: CampaignBossPack,
    fight: dict[str, Any],
    evaluated_spec: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate single-hit tolerance across all sampled `hit-tests.csv` rows for `fight`.

    Separates `min`, `max`, and `centre_max` rolls; preserves unsampled encounter forms
    explicitly with `incoming_damage_status = 'unknown'`; and never fabricates a synthetic
    survival probability.
    """
    act = int(fight["act"])
    # Ensure worker state matches `evaluated_spec` before read-only hit testing
    ev = worker.evaluate_spec(evaluated_spec)
    if not ev.ok:
        raise RuntimeError(f"PoB2 spec evaluation failed before hit tolerance check: {ev.error}")

    act_trials = [r for r in pack.hit_tests_rows if int(r["act"]) == act]
    payload: list[dict[str, Any]] = []
    for idx, row in enumerate(act_trials):
        payload.append({
            "id": f"A{act}_{idx}_{row['skill']}_{row['roll']}",
            "physical_raw": float(row["physical_raw"]),
            "fire_raw": float(row["fire_raw"]),
            "cold_raw": float(row["cold_raw"]),
            "lightning_raw": float(row["lightning_raw"]),
            "chaos_raw": float(row["chaos_raw"]),
            "cannot_block_flag": int(row["cannot_block_flag"]),
            "cannot_parry_flag": int(row["cannot_parry_flag"]),
            "kind": str(row["kind"]),
        })

    hit_res = worker.evaluate_hit_tests(payload)
    if not hit_res.get("ok"):
        raise RuntimeError(f"ENGINE_EVAL_HIT_TESTS failed on Act {act}: {hit_res.get('error')}")

    initial_pools = hit_res.get("initial") or {}
    results_list = hit_res.get("results") or []

    pool_forms: list[str] = []
    for p in fight.get("pools") or []:
        fn = str(p["form"])
        if fn not in pool_forms:
            pool_forms.append(fn)

    by_form: dict[str, list[dict[str, Any]]] = {fn: [] for fn in pool_forms}
    detailed_rows: list[dict[str, Any]] = []
    for src_row, out_row in zip(act_trials, results_list):
        fn = str(src_row["form"])
        merged = {
            "form": fn,
            "skill": str(src_row["skill"]),
            "kind": str(src_row["kind"]),
            "roll": str(src_row["roll"]),
            "tentative_event_ids": [x for x in str(src_row["tentative_event_ids"]).split("|") if x],
            **out_row,
        }
        detailed_rows.append(merged)
        by_form.setdefault(fn, []).append(merged)

    form_summaries: list[dict[str, Any]] = []
    for fn in pool_forms:
        f_rows = by_form.get(fn) or []
        if not f_rows:
            form_summaries.append({
                "form": fn,
                "incoming_damage_status": "unknown",
                "sampled_trials": 0,
                "max_rolls_survived": None,
                "max_rolls_total": 0,
                "centre_max_rolls_survived": None,
                "centre_max_rolls_total": 0,
                "worst_max_hit": None,
                "worst_centre_max_hit": None,
            })
            continue
        max_rows = [r for r in f_rows if r["roll"] == "max"]
        cmax_rows = [r for r in f_rows if r["roll"] == "centre_max"]
        worst_max = max(max_rows, key=lambda r: (float(r["overkillDamage"]), float(r["poolFractionLost"]), float(r["mitigatedTotal"]))) if max_rows else None
        worst_cmax = max(cmax_rows, key=lambda r: (float(r["overkillDamage"]), float(r["poolFractionLost"]), float(r["mitigatedTotal"]))) if cmax_rows else None
        form_summaries.append({
            "form": fn,
            "incoming_damage_status": "sampled_provisional",
            "sampled_trials": len(f_rows),
            "max_rolls_survived": sum(1 for r in max_rows if r["survivesUnavoided"]),
            "max_rolls_total": len(max_rows),
            "centre_max_rolls_survived": sum(1 for r in cmax_rows if r["survivesUnavoided"]),
            "centre_max_rolls_total": len(cmax_rows),
            "worst_max_hit": (
                {
                    "skill": worst_max["skill"],
                    "raw_total": worst_max["rawTotal"],
                    "mitigated_total": worst_max["mitigatedTotal"],
                    "life_after": worst_max["lifeAfter"],
                    "es_after": worst_max["esAfter"],
                    "overkill": worst_max["overkillDamage"],
                    "pool_fraction_lost": worst_max["poolFractionLost"],
                    "survives_unavoided": worst_max["survivesUnavoided"],
                    "cannot_block": worst_max["cannotBlock"],
                }
                if worst_max is not None
                else None
            ),
            "worst_centre_max_hit": (
                {
                    "skill": worst_cmax["skill"],
                    "raw_total": worst_cmax["rawTotal"],
                    "mitigated_total": worst_cmax["mitigatedTotal"],
                    "life_after": worst_cmax["lifeAfter"],
                    "es_after": worst_cmax["esAfter"],
                    "overkill": worst_cmax["overkillDamage"],
                    "pool_fraction_lost": worst_cmax["poolFractionLost"],
                    "survives_unavoided": worst_cmax["survivesUnavoided"],
                    "cannot_block": worst_cmax["cannotBlock"],
                }
                if worst_cmax is not None
                else None
            ),
        })

    all_max = [r for r in detailed_rows if r["roll"] == "max"]
    all_cmax = [r for r in detailed_rows if r["roll"] == "centre_max"]
    unsampled_forms = [fs["form"] for fs in form_summaries if fs["incoming_damage_status"] == "unknown"]

    return {
        "act": act,
        "initial_pools": initial_pools,
        "sampled_trials_count": len(detailed_rows),
        "unsampled_forms": unsampled_forms,
        "has_unknown_form_attacks": len(unsampled_forms) > 0,
        "max_rolls_survived": sum(1 for r in all_max if r["survivesUnavoided"]),
        "max_rolls_total": len(all_max),
        "centre_max_rolls_survived": sum(1 for r in all_cmax if r["survivesUnavoided"]),
        "centre_max_rolls_total": len(all_cmax),
        "forms": form_summaries,
        "trials": detailed_rows,
    }


def benchmark_build_against_campaign_bosses(
    worker: PoBWorker,
    gd: GameData,
    econ: EconomySnapshot,
    pack: CampaignBossPack,
    build_export: dict[str, Any],
    *,
    player_levels_by_act: dict[int, int] | None = None,
    use_roadmap_checkpoints: bool = False,
    acts: tuple[int, ...] = (1, 2, 3, 4, 5, 6),
) -> dict[str, Any]:
    """Evaluate one unified build across Acts 1..6 including resistance, armour, uptime & phase sensitivities."""
    act_results: list[dict[str, Any]] = []

    for act in acts:
        fight = pack.encounter_for_act(act)
        enemy_lvl = int(fight["area_level"])
        req_player_lvl = (player_levels_by_act or {}).get(act)

        ckpt = construct_act_checkpoint_spec(
            worker,
            gd,
            econ,
            build_export,
            act=act,
            encounter_area_level=enemy_lvl,
            player_level=req_player_lvl,
            use_roadmap_checkpoint=use_roadmap_checkpoints,
        )

        # Distinct pool forms in encounter order
        ordered_forms: list[str] = []
        for p in fight.get("pools") or []:
            fn = str(p["form"])
            if fn not in ordered_forms:
                ordered_forms.append(fn)

        # Evaluate each form across resistance & armour sensitivity models
        scenarios: dict[str, dict[str, dict[str, Any]]] = {
            "unique_low": {},
            "unique_high": {},
            "normal": {},
            "pob_default_boss": {},
            "unique_low_prop_armour": {},
        }
        primary_spec_for_hits: dict[str, Any] | None = None

        for fn in ordered_forms:
            fstat = fight["form_stats"][fn]
            ev_ul = evaluate_form_dps_in_pob(
                worker, gd, ckpt, fstat, resistance_mode="unique_low", armour_model="additive_inc"
            )
            scenarios["unique_low"][fn] = ev_ul
            if primary_spec_for_hits is None:
                primary_spec_for_hits = ev_ul["_last_spec"]

            # Optimize redundant PoB calls when unique_high == unique_low or raw armour == 0
            has_unknown_res = bool(ev_ul["enemy_defences"]["unknown_unique_elements"])
            scenarios["unique_high"][fn] = (
                evaluate_form_dps_in_pob(
                    worker, gd, ckpt, fstat, resistance_mode="unique_high", armour_model="additive_inc"
                )
                if has_unknown_res
                else ev_ul
            )
            scenarios["normal"][fn] = evaluate_form_dps_in_pob(
                worker, gd, ckpt, fstat, resistance_mode="normal", armour_model="additive_inc"
            )
            scenarios["pob_default_boss"][fn] = evaluate_form_dps_in_pob(
                worker, gd, ckpt, fstat, resistance_mode="pob_default_boss", armour_model="additive_inc"
            )
            scenarios["unique_low_prop_armour"][fn] = (
                evaluate_form_dps_in_pob(
                    worker, gd, ckpt, fstat, resistance_mode="unique_low", armour_model="proportional_mult"
                )
                if int(fstat["type_armour_raw"]) != 100 or int(fstat["type_evasion_raw"]) != 100
                else ev_ul
            )

        def _dps_map(scen_key: str) -> dict[str, float]:
            return {fn: float(scenarios[scen_key][fn]["delivered_contact_dps"]) for fn in ordered_forms}

        # Replay schedules across standard & encounter-specific sensitivity settings
        pace_baseline = replay_act_encounter(fight, dps_by_form=_dps_map("unique_low"), busy_uptime=1.0, limited_uptime=0.0)
        pace_busy_60 = replay_act_encounter(fight, dps_by_form=_dps_map("unique_low"), busy_uptime=0.6, limited_uptime=0.0)
        pace_busy_60_low = replay_act_encounter(
            fight, dps_by_form=_dps_map("unique_low"), busy_uptime=0.6, limited_uptime=0.0, include_low=True
        )
        pace_limited_25 = replay_act_encounter(
            fight, dps_by_form=_dps_map("unique_low"), busy_uptime=0.75, limited_uptime=0.25
        )
        pace_normal_res = replay_act_encounter(fight, dps_by_form=_dps_map("normal"), busy_uptime=1.0, limited_uptime=0.0)
        pace_pob_default = replay_act_encounter(
            fight, dps_by_form=_dps_map("pob_default_boss"), busy_uptime=1.0, limited_uptime=0.0
        )

        encounter_variants: dict[str, Any] = {}
        if act == 2:
            encounter_variants["jamanra_plus_10pct_refill"] = replay_act_encounter(
                fight, dps_by_form=_dps_map("unique_low"), busy_uptime=0.75, jamanra_refill_extra_fraction=0.10
            )
        elif act == 3:
            encounter_variants["doryani_plus_20pct_pool1_shield"] = replay_act_encounter(
                fight, dps_by_form=_dps_map("unique_low"), busy_uptime=0.75, doryani_shield_extra_fraction=0.20
            )
        elif act == 4:
            encounter_variants["tavakai_unique_high_fire20"] = replay_act_encounter(
                fight, dps_by_form=_dps_map("unique_high"), busy_uptime=1.0, limited_uptime=0.0
            )
        elif act == 6:
            encounter_variants["beast_middle_075"] = replay_act_encounter(
                fight, dps_by_form=_dps_map("unique_low"), busy_uptime=1.0, beast_middle=0.75
            )
            encounter_variants["beast_middle_075_busy60"] = replay_act_encounter(
                fight, dps_by_form=_dps_map("unique_low"), busy_uptime=0.6, beast_middle=0.75
            )

        assert primary_spec_for_hits is not None
        hit_tolerance = evaluate_encounter_hit_tolerance(worker, pack, fight, primary_spec_for_hits)

        # Strip internal `_last_spec` before serializing
        clean_forms: dict[str, Any] = {}
        for fn in ordered_forms:
            ul = {k: v for k, v in scenarios["unique_low"][fn].items() if k != "_last_spec"}
            clean_forms[fn] = {
                "unique_low": ul,
                "delivered_dps_by_scenario": {
                    "unique_low": scenarios["unique_low"][fn]["delivered_contact_dps"],
                    "unique_high": scenarios["unique_high"][fn]["delivered_contact_dps"],
                    "normal_resists": scenarios["normal"][fn]["delivered_contact_dps"],
                    "pob_default_boss": scenarios["pob_default_boss"][fn]["delivered_contact_dps"],
                    "proportional_armour": scenarios["unique_low_prop_armour"][fn]["delivered_contact_dps"],
                },
            }

        first_form_stats = scenarios["unique_low"][ordered_forms[0]]["player_stats"]
        act_results.append({
            "act": act,
            "boss": str(fight["boss"]),
            "area_id": str(fight["area_id"]),
            "enemy_area_level": enemy_lvl,
            "player_level": ckpt["player_level"],
            "active_skill": ckpt["active_gem"].name,
            "supports": [s.name for s in ckpt["supports"]],
            "gem_level": ckpt["gem_level"],
            "passive_count": ckpt["passive_count"],
            "asc_points": ckpt["asc_points"],
            "player_stats": first_form_stats,
            "forms": clean_forms,
            "pace": {
                "active_100": pace_baseline,
                "busy_60": pace_busy_60,
                "busy_60_include_low": pace_busy_60_low,
                "busy_75_limited_25": pace_limited_25,
                "normal_resists_active_100": pace_normal_res,
                "pob_default_boss_active_100": pace_pob_default,
                "encounter_specific": encounter_variants,
            },
            "hit_tolerance": hit_tolerance,
        })

    return {
        "metadata": collect_runtime_pin_metadata(pack),
        "build_id": str(build_export.get("id") or ""),
        "class_name": str(build_export.get("className") or ""),
        "ascendancy": str(build_export.get("ascendancy") or ""),
        "endgame_main_skill": str(build_export.get("mainSkill") or ""),
        "starter_viable_flag": bool(build_export.get("starterViable", False)),
        "hc_viable_flag": bool(build_export.get("hcViable", False)),
        "progression_mode": "roadmap_checkpoints" if use_roadmap_checkpoints else "act_player_levels",
        "acts": act_results,
    }


def load_exported_build_json(build_id: str, site_dir: Path | None = None) -> dict[str, Any]:
    """Load an exported unified build JSON from `site/data/exports/<build_id>.json`."""
    base_site = site_dir if site_dir is not None else (PROJECT_ROOT / "site")
    cand = base_site / "data" / "exports" / f"{build_id}.json"
    if not cand.is_file():
        raise FileNotFoundError(f"Exported build JSON not found: {cand}")
    data = json.loads(cand.read_text(encoding="utf-8"))
    # Merge summary fields from builds_index.json if present
    idx_path = base_site / "data" / "builds_index.json"
    if idx_path.is_file():
        idx_doc = json.loads(idx_path.read_text(encoding="utf-8"))
        meta = (idx_doc.get("builds") or {}).get(build_id)
        if isinstance(meta, dict):
            merged = dict(meta)
            merged.update(data)
            return merged
    return data


def format_campaign_boss_report_md(
    validation: dict[str, Any],
    build_reports: list[dict[str, Any]],
) -> str:
    """Render a concise, audit-ready Markdown summary of Act 1-6 campaign boss benchmark results."""
    meta = build_reports[0]["metadata"] if build_reports else {}
    lines: list[str] = [
        "# PoE2 1.0 Six-Act Campaign Boss Benchmark Report",
        "",
        f"- **Steam Snapshot**: `{meta.get('snapshot_steam_build', '27379638')}` "
        f"(Recording Steam build: `{meta.get('recording_steam_build', 'unknown')}`)",
        f"- **Engine Revision**: `{meta.get('engine_revision', 'unknown')}` (`{meta.get('engine_branch', 'unknown')}`)",
        f"- **PoB2 Runtime**: `{meta.get('pob_channel', 'unknown')}` @ `{meta.get('pob_revision', 'unknown')}`",
        f"- **Ranking Separation**: `benchmark_enabled_in_ranking = {meta.get('benchmark_enabled_in_ranking', False)}`",
        f"- **Offline Pack Validation**: `{validation['encounters']}` fights · `{validation['pools']}` pools · "
        f"`{validation['total_active_s']}s` active · `{validation['segments']}` segments · "
        f"`{validation['events']}` events · `{validation['hit_profiles']}` hit profiles · `{validation['hit_tests']}` hit tests",
        "",
    ]

    for rep in build_reports:
        lines.append(
            f"## `{rep['build_id']}` ({rep['ascendancy']} · {rep['endgame_main_skill']} · mode=`{rep['progression_mode']}`)"
        )
        lines.append("")
        lines.append(
            "| Act & Boss | Player Lv vs Area Lv | Active Skill (Gem Lv) | Delivered DPS (Unique / Normal / Stock PoB) | "
            "Req DPS (`100%` / `60%` busy) | Schedule (`100%` / `60%`) | Max Rolls Survived | Centre-Max Survived | Unknown Form Hits |"
        )
        lines.append("| --- | --- | --- | ---: | ---: | :---: | :---: | :---: | --- |")
        for ar in rep["acts"]:
            forms = list(ar["forms"].values())
            u_dps = "/".join(f"{f['delivered_dps_by_scenario']['unique_low']:.0f}" for f in forms)
            n_dps = "/".join(f"{f['delivered_dps_by_scenario']['normal_resists']:.0f}" for f in forms)
            p_dps = "/".join(f"{f['delivered_dps_by_scenario']['pob_default_boss']:.0f}" for f in forms)
            req_100 = "/".join(str(p["required_dps"]) for p in ar["pace"]["active_100"]["pools"])
            req_60 = "/".join(str(p["required_dps"]) for p in ar["pace"]["busy_60"]["pools"])
            ok_100 = "PASS" if ar["pace"]["active_100"]["all_pools_cleared_on_schedule"] else "SHORT"
            ok_60 = "PASS" if ar["pace"]["busy_60"]["all_pools_cleared_on_schedule"] else "SHORT"
            ht = ar["hit_tolerance"]
            max_str = f"{ht['max_rolls_survived']}/{ht['max_rolls_total']}" if ht["max_rolls_total"] else "unknown"
            cmax_str = (
                f"{ht['centre_max_rolls_survived']}/{ht['centre_max_rolls_total']}"
                if ht["centre_max_rolls_total"]
                else "n/a"
            )
            unk_str = ", ".join(ht["unsampled_forms"]) if ht["unsampled_forms"] else "none"
            lines.append(
                f"| A{ar['act']} {ar['boss']} | Lv {ar['player_level']} vs Lv {ar['enemy_area_level']} | "
                f"{ar['active_skill']} (Lv {ar['gem_level']}) | `{u_dps}` / `{n_dps}` / `{p_dps}` | "
                f"`{req_100}` / `{req_60}` | {ok_100} / {ok_60} | `{max_str}` | `{cmax_str}` | {unk_str} |"
            )
        lines.append("")

    return "\n".join(lines)


_CACHED_PACK: CampaignBossPack | None = None
_CACHED_RUNTIME_META: dict[str, Any] | None = None


def get_cached_campaign_boss_pack() -> tuple[CampaignBossPack, dict[str, Any]] | tuple[None, None]:
    """Return cached `(CampaignBossPack, runtime_metadata)` per process, or `(None, None)` if pack is absent."""
    global _CACHED_PACK, _CACHED_RUNTIME_META
    if _CACHED_PACK is not None and _CACHED_RUNTIME_META is not None:
        return _CACHED_PACK, _CACHED_RUNTIME_META
    try:
        pack = load_campaign_boss_pack()
        meta = collect_runtime_pin_metadata(pack)
        _CACHED_PACK = pack
        _CACHED_RUNTIME_META = meta
        return pack, meta
    except Exception:
        return None, None


def _humanize_boss_skill_id(skill_id: str, boss_name: str) -> str:
    """Turn internal monster skill IDs like `'GADoryaniCrabExplodeSmash'` into `'Crab Explode Smash'`."""
    s = re.sub(r"^(GA|GS|GT|EAS|EAA|MPA|MPS|MAS|MAAS|DTT|TC|SO|CGE)", "", str(skill_id or "").strip())
    for prefix in (
        "BaronCorruptWolf",
        "BaronBossHuman",
        "BaronBoss",
        "BaronHuman",
        "BaronWolf",
        "PerennialKing",
        "DoryaniMech",
        "Doryani",
        "KaruiCaptainBoss",
        "LumeriusBossP2",
        "LumeriusBossP1",
        "LumeriusBoss",
        "TheBeastPhase1",
        "TheBeastPhase2",
        "TheBeastPhase3",
        "TheBeast",
        boss_name.replace(" ", ""),
    ):
        if prefix and s.startswith(prefix):
            s = s[len(prefix) :]
            break
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s).strip()
    return spaced or str(skill_id)


def evaluate_compact_campaign_boss_summary(
    worker: PoBWorker,
    gd: GameData,
    econ: EconomySnapshot,
    cls: ClassInfo,
    asc: AscendancyInfo,
    entry: Any,
    stages: list[dict[str, Any]],
    s1b: bool,
) -> dict[str, Any] | None:
    """Fast per-build Act 1-6 Boss Pace & Single-Slam Check for static website exports.

    Strictly isolated from `score_evaluation` and leaderboard ranking (`rankingEnabled = False`),
    marked `provisional = True` with Steam/PoB provenance pins, preserves unsampled boss phases as
    `unknownForms` (never `0` incoming damage), and never publishes synthetic survival probabilities.
    """
    pack, meta = get_cached_campaign_boss_pack()
    if pack is None or meta is None or not stages:
        return None

    build_stub = {
        "id": f"{asc.name}::{entry.main_skill}",
        "className": cls.name,
        "ascendancy": asc.name,
        "mainSkill": entry.main_skill,
        "startSkill": str(stages[0].get("skill") or entry.main_skill),
        "defenseProfile": getattr(entry, "defense_profile", "") or "",
        "offenseProfile": getattr(entry, "offense_profile", "") or "",
        "oneButton": bool(s1b),
        "levelingStages": stages,
        "mainNodes": list(getattr(entry, "main_nodes", ()) or ()),
        "ascNodes": list(getattr(entry, "ascendancy_nodes", ()) or ()),
        "attrChoices": {str(k): int(v) for k, v in (getattr(entry, "attribute_choices", None) or {}).items()},
    }

    acts_out: list[dict[str, Any]] = []
    for act in range(1, 7):
        fight = pack.encounter_for_act(act)
        enemy_lvl = int(fight["area_level"])
        ckpt = construct_act_checkpoint_spec(
            worker,
            gd,
            econ,
            build_stub,
            act=act,
            encounter_area_level=enemy_lvl,
            player_level=enemy_lvl,
            use_roadmap_checkpoint=False,
            fast_mode=True,
        )

        ordered_forms: list[str] = []
        for p in fight.get("pools") or []:
            fn = str(p["form"])
            if fn not in ordered_forms:
                ordered_forms.append(fn)

        # Deduplicate identical defence tuples within the same Act so multi-phase bosses with
        # identical form defences (e.g. Act 6 The Beast Phases 1-3) evaluate once in PoB2.
        eval_by_def_key: dict[tuple[Any, ...], dict[str, Any]] = {}
        form_evals: dict[str, dict[str, Any]] = {}
        primary_spec: dict[str, Any] | None = None

        for fn in ordered_forms:
            fstat = fight["form_stats"][fn]
            _, def_sum = build_act_boss_form_config(
                ckpt["witnessed_base_config"], fstat, resistance_mode="unique_low", armour_model="additive_inc"
            )
            res_t = def_sum["applied_resists"]
            dkey = (
                int(def_sum["enemy_level"]),
                res_t["fire"],
                res_t["cold"],
                res_t["lightning"],
                res_t["chaos"],
                int(def_sum["applied_armour"]),
                int(def_sum["applied_evasion"]),
            )
            if dkey not in eval_by_def_key:
                eval_by_def_key[dkey] = evaluate_form_dps_in_pob(
                    worker, gd, ckpt, fstat, resistance_mode="unique_low", armour_model="additive_inc"
                )
            fev = eval_by_def_key[dkey]
            form_evals[fn] = fev
            if primary_spec is None:
                primary_spec = fev["_last_spec"]

        dps_map = {fn: float(form_evals[fn]["delivered_contact_dps"]) for fn in ordered_forms}
        pace_100 = replay_act_encounter(fight, dps_by_form=dps_map, busy_uptime=1.0, limited_uptime=0.0)
        pace_60 = replay_act_encounter(fight, dps_by_form=dps_map, busy_uptime=0.6, limited_uptime=0.0)

        # Identify the binding (tightest ratio) pool across the encounter
        binding_idx = 0
        min_ratio = float("inf")
        for idx_p, pool_r in enumerate(pace_100["pools"]):
            req_v = float(pool_r["required_dps"]) if isinstance(pool_r["required_dps"], (int, float)) else 1e9
            inp_v = float(pool_r["input_dps"] or 0.0)
            ratio_v = inp_v / max(1.0, req_v)
            if ratio_v < min_ratio:
                min_ratio = ratio_v
                binding_idx = idx_p

        bind_p100 = pace_100["pools"][binding_idx]
        bind_p60 = pace_60["pools"][binding_idx]
        delivered_dps = round(float(bind_p100["input_dps"] or 0.0), 0)
        req_100 = round(float(bind_p100["required_dps"]), 0) if isinstance(bind_p100["required_dps"], (int, float)) else 0.0
        req_60 = round(float(bind_p60["required_dps"]), 0) if isinstance(bind_p60["required_dps"], (int, float)) else 0.0
        pace_mult = round(delivered_dps / max(1.0, req_100), 2)

        assert primary_spec is not None
        hit_tol = evaluate_encounter_hit_tolerance(worker, pack, fight, primary_spec)
        high_trials = [t for t in hit_tol["trials"] if t["roll"] in ("max", "centre_max")]
        survives_all = all(bool(t["survivesUnavoided"]) for t in high_trials) if high_trials else True
        worst_t = (
            max(
                high_trials,
                key=lambda r: (
                    0 if r["survivesUnavoided"] else 1,
                    float(r["overkillDamage"]),
                    float(r["poolFractionLost"]),
                    float(r["mitigatedTotal"]),
                ),
            )
            if high_trials
            else None
        )

        pstats = form_evals[ordered_forms[0]]["player_stats"]
        acts_out.append({
            "act": act,
            "boss": str(fight["boss"]),
            "areaLvl": enemy_lvl,
            "playerLvl": ckpt["player_level"],
            "skill": ckpt["active_gem"].name,
            "gemLvl": ckpt["gem_level"],
            "dps": delivered_dps,
            "reqDps100": req_100,
            "reqDps60": req_60,
            "paceMult": pace_mult,
            "pass100": bool(pace_100["all_pools_cleared_on_schedule"]),
            "pass60": bool(pace_60["all_pools_cleared_on_schedule"]),
            "life": round(float(pstats["life"]), 0),
            "es": round(float(pstats["es"]), 0),
            "survivesAllSampled": survives_all,
            "worstSkill": _humanize_boss_skill_id(worst_t["skill"], str(fight["boss"])) if worst_t else None,
            "worstRoll": str(worst_t["roll"]) if worst_t else None,
            "worstMit": round(float(worst_t["mitigatedTotal"]), 0) if worst_t else None,
            "worstPoolPct": round(float(worst_t["poolFractionLost"]) * 100.0, 1) if worst_t else None,
            "cannotBlock": bool(worst_t["cannotBlock"]) if worst_t else False,
            "unknownForms": list(hit_tol["unsampled_forms"]),
        })

    return {
        "provisional": True,
        "rankingEnabled": False,
        "steamBuild": str(meta["snapshot_steam_build"]),
        "pobRev": str(meta["pob_revision"]),
        "actsCleared100": sum(1 for a in acts_out if a["pass100"]),
        "actsCleared60": sum(1 for a in acts_out if a["pass60"]),
        "allSampledHitsSurvived": all(bool(a["survivesAllSampled"]) for a in acts_out),
        "acts": acts_out,
    }


_CACHED_XESHT_DATA: dict[str, Any] | None = None


def get_cached_xesht_data() -> dict[str, Any] | None:
    """Load and cache offline Xesht Lv 82 + Lv 79 control records if available in the benchmark pack."""
    global _CACHED_XESHT_DATA
    if _CACHED_XESHT_DATA is not None:
        return _CACHED_XESHT_DATA
    x82_path = DEFAULT_PACK_DIR / "xesht82.json"
    x79_path = DEFAULT_PACK_DIR / "Neon-Xesht-baseline-27379638.json"
    xtl_path = DEFAULT_PACK_DIR / "xesht-timeline.csv"
    if not (x82_path.is_file() and x79_path.is_file() and xtl_path.is_file()):
        return None
    try:
        x82 = json.loads(x82_path.read_text(encoding="utf-8-sig"))
        x79 = json.loads(x79_path.read_text(encoding="utf-8-sig"))
        xtl = list(csv.DictReader(io.StringIO(xtl_path.read_text(encoding="utf-8-sig"))))
        _CACHED_XESHT_DATA = {"x82": x82, "x79": x79, "timeline": xtl}
        return _CACHED_XESHT_DATA
    except Exception:
        return None


def _humanize_xesht_skill_id(skill_id: str) -> str:
    s = re.sub(r"^(GA|GS|GT|EAS|EDA|MPA|MPS|GPS|MAAS|CGE)", "", str(skill_id or "").strip())
    if s.startswith("BreachBoss"):
        s = s[len("BreachBoss") :]
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s).strip()
    return spaced or str(skill_id)


def evaluate_act_stage_on_existing_spec(
    worker: PoBWorker,
    gd: GameData,
    spec: dict[str, Any],
    active_gem: GemInfo,
    sup_objs: list[GemInfo],
    offense_profile: str,
    s1b: bool,
    act: int,
) -> tuple[float, Any, dict[str, Any]] | None:
    """Evaluate an already-constructed campaign stage spec (`act in 1..6`) against its real Act Boss.

    Returns `(delivered_contact_dps, primary_ev, boss_check_dict)` without re-synthesizing gear.
    """
    pack, meta = get_cached_campaign_boss_pack()
    if pack is None or meta is None or act not in range(1, 7):
        return None

    fight = pack.encounter_for_act(act)
    enemy_lvl = int(fight["area_level"])
    base_player_cfg = build_act_encounter_player_config(act, enemy_lvl)

    # Re-witness earned config under this Act's exact resistancePenalty & prior-Act quest Spirit
    work_spec = copy.deepcopy(spec)
    work_spec["config"] = dict(base_player_cfg)
    work_spec["includeGroupWitness"] = True
    work_spec["includeExports"] = False
    ev0 = worker.evaluate_spec(work_spec)
    if not ev0.ok:
        return None
    if ev0.stats.spirit_unreserved < -1e-4:
        ev0 = _enforce_non_negative_spirit(worker, work_spec, ev0, gd)

    active_sp_objs = [
        gd.gems_by_name[str(sgrp["gems"][0].get("name", ""))]
        for sgrp in (work_spec.get("skills") or [])[1:]
        if sgrp.get("gems")
        and str(sgrp["gems"][0].get("name", "")) in gd.gems_by_name
        and gd.gems_by_name[str(sgrp["gems"][0].get("name", ""))].spirit_cost > 0
    ]
    w_cfg, _ = witness_earned_config(
        base_player_cfg,
        active_gem,
        active_sp_objs,
        (work_spec.get("skills") or [])[1:],
        ev0.stats,
        group_witnesses=ev0.group_witnesses,
        one_button=s1b,
        supports=sup_objs,
        game_data=gd,
    )
    for k, v in base_player_cfg.items():
        if k == "resistancePenalty" or k.startswith("quest"):
            w_cfg[k] = v
    work_spec["config"] = w_cfg
    sync_main_skill_stat_set(work_spec, active_gem, offense_profile, game_data=gd)

    ordered_forms: list[str] = []
    for p in fight.get("pools") or []:
        fn = str(p["form"])
        if fn not in ordered_forms:
            ordered_forms.append(fn)

    eval_by_def_key: dict[tuple[Any, ...], tuple[float, Any, dict[str, Any]]] = {}
    dps_map: dict[str, float] = {}
    primary_ev: Any = None
    primary_spec: dict[str, Any] | None = None

    for fn in ordered_forms:
        fstat = fight["form_stats"][fn]
        form_cfg, def_sum = build_act_boss_form_config(
            w_cfg, fstat, resistance_mode="unique_low", armour_model="additive_inc"
        )
        res_t = def_sum["applied_resists"]
        dkey = (
            int(def_sum["enemy_level"]),
            res_t["fire"],
            res_t["cold"],
            res_t["lightning"],
            res_t["chaos"],
            int(def_sum["applied_armour"]),
            int(def_sum["applied_evasion"]),
        )
        if dkey not in eval_by_def_key:
            f_spec = copy.deepcopy(work_spec)
            f_spec["config"] = form_cfg
            f_spec["includeGroupWitness"] = True
            f_spec["includeExports"] = False
            f_ev = worker.evaluate_spec(f_spec)
            if not f_ev.ok:
                f_ev = ev0
            unfrozen_fb: float | None = None
            if form_cfg.get("conditionEnemyFrozen"):
                uf_spec = copy.deepcopy(f_spec)
                uf_cfg = dict(form_cfg)
                uf_cfg["conditionEnemyFrozen"] = False
                uf_spec["config"] = uf_cfg
                sync_main_skill_stat_set(uf_spec, active_gem, offense_profile, game_data=gd)
                ev_uf = worker.evaluate_spec(uf_spec)
                if ev_uf.ok:
                    unfrozen_fb = float(ev_uf.stats.effective_dps)
            paid_f = evaluate_paid_boss_cycle(
                active_gem,
                sup_objs,
                f_ev.stats,
                f_ev.group_witnesses,
                game_data=gd,
                one_button=s1b,
                unfrozen_fallback_dps=unfrozen_fb,
            )
            deliv = float(paid_f.realized_paid_dps if paid_f.realized_paid_dps > 0 else f_ev.stats.effective_dps)
            eval_by_def_key[dkey] = (deliv, f_ev, f_spec)
        deliv_f, fev_f, fspec_f = eval_by_def_key[dkey]
        dps_map[fn] = deliv_f
        if primary_ev is None:
            primary_ev = fev_f
            primary_spec = fspec_f

    pace_100 = replay_act_encounter(fight, dps_by_form=dps_map, busy_uptime=1.0, limited_uptime=0.0)
    pace_70 = replay_act_encounter(fight, dps_by_form=dps_map, busy_uptime=0.7, limited_uptime=0.0)
    pace_60 = replay_act_encounter(fight, dps_by_form=dps_map, busy_uptime=0.6, limited_uptime=0.0)

    binding_idx = 0
    min_ratio = float("inf")
    for idx_p, pool_r in enumerate(pace_70["pools"]):
        req_v = float(pool_r["required_dps"]) if isinstance(pool_r["required_dps"], (int, float)) else 1e9
        inp_v = float(pool_r["input_dps"] or 0.0)
        if inp_v / max(1.0, req_v) < min_ratio:
            min_ratio = inp_v / max(1.0, req_v)
            binding_idx = idx_p

    bind_p100 = pace_100["pools"][binding_idx]
    bind_p70 = pace_70["pools"][binding_idx]
    bind_p60 = pace_60["pools"][binding_idx]
    delivered_dps = round(float(bind_p70["input_dps"] or 0.0), 0)
    req_100 = round(float(bind_p100["required_dps"]), 0) if isinstance(bind_p100["required_dps"], (int, float)) else 1.0
    req_70 = round(float(bind_p70["required_dps"]), 0) if isinstance(bind_p70["required_dps"], (int, float)) else 1.0
    req_60 = round(float(bind_p60["required_dps"]), 0) if isinstance(bind_p60["required_dps"], (int, float)) else 1.0

    assert primary_spec is not None and primary_ev is not None
    hit_tol = evaluate_encounter_hit_tolerance(worker, pack, fight, primary_spec)
    high_trials = [t for t in hit_tol["trials"] if t["roll"] in ("max", "centre_max")]
    survives_all = all(bool(t["survivesUnavoided"]) for t in high_trials) if high_trials else True
    worst_t = (
        max(
            high_trials,
            key=lambda r: (
                0 if r["survivesUnavoided"] else 1,
                float(r["overkillDamage"]),
                float(r["poolFractionLost"]),
                float(r["mitigatedTotal"]),
            ),
        )
        if high_trials
        else None
    )

    boss_check = {
        "provisional": True,
        "steamBuild": str(meta["snapshot_steam_build"]),
        "pobRev": str(meta["pob_revision"]),
        "kind": "act_boss",
        "act": act,
        "boss": str(fight["boss"]),
        "areaLvl": enemy_lvl,
        "targetHp": round(float(pace_100["total_target_life"]), 0),
        "dps": delivered_dps,
        "reqDps100": req_100,
        "reqDps70": req_70,
        "reqDps60": req_60,
        "paceMult": round(delivered_dps / max(1.0, req_70), 2),
        "pass100": bool(pace_100["all_pools_cleared_on_schedule"]),
        "pass60": bool(pace_60["all_pools_cleared_on_schedule"]),
        "survivesAllSampled": survives_all,
        "worstSkill": _humanize_boss_skill_id(worst_t["skill"], str(fight["boss"])) if worst_t else None,
        "worstRoll": str(worst_t["roll"]) if worst_t else None,
        "worstMit": round(float(worst_t["mitigatedTotal"]), 0) if worst_t else None,
        "worstPoolPct": round(float(worst_t["poolFractionLost"]) * 100.0, 1) if worst_t else None,
        "cannotBlock": bool(worst_t["cannotBlock"]) if worst_t else False,
        "unknownForms": list(hit_tol["unsampled_forms"]),
    }
    return delivered_dps, primary_ev, boss_check


def evaluate_xesht_stage_check(
    worker: PoBWorker | None,
    evaluated_spec: dict[str, Any] | None,
    delivered_dps: float,
    *,
    scenario_level: int = 82,
) -> dict[str, Any] | None:
    """Evaluate provisional Xesht Lv 79 (Quest control) or Lv 82 (Solo Repeat proxy + single-hit checks).

    Strictly isolated from `score_evaluation` and leaderboard ranking (`provisional = True`).
    """
    xdata = get_cached_xesht_data()
    _, meta = get_cached_campaign_boss_pack()
    if xdata is None:
        return None
    pob_rev = str((meta or {}).get("pob_revision") or "unknown")
    steam_b = str(xdata["x82"].get("steam_build") or "27379638")

    if scenario_level == 79:
        ctrl = xdata["x79"]
        hp79 = float(ctrl["estimated_solo_life"])  # 10,378,195
        es79 = float(ctrl.get("area_listing_es") or 17893)
        tot79 = hp79 + es79
        # Use same 44s active / 35.2s 60%-busy reference window scaled to Lv 79 quest pool
        req100 = round(tot79 / 44.0, 0)
        req60 = round(tot79 / 35.2, 0)
        return {
            "provisional": True,
            "steamBuild": steam_b,
            "pobRev": pob_rev,
            "kind": "xesht_quest_control",
            "boss": "Xesht (Quest Control)",
            "areaLvl": 79,
            "targetHp": round(tot79, 0),
            "dps": round(float(delivered_dps), 0),
            "reqDps100": req100,
            "reqDps60": req60,
            "paceMult": round(float(delivered_dps) / max(1.0, req60), 2),
            "pass100": float(delivered_dps) >= req100,
            "pass60": float(delivered_dps) >= req60,
            "survivesAllSampled": None,
            "worstSkill": None,
            "worstRoll": None,
            "worstMit": None,
            "worstPoolPct": None,
            "cannotBlock": False,
            "unknownForms": ["Lv79HitsSeparate"],
        }

    # Level 82 Solo Repeat Proxy (`long` historical repeat run: 22 active + 22 busy + 22 limited + 5 unknown)
    x82 = xdata["x82"]
    hp82 = float(x82["stats"]["estimated_solo_life"])  # 13,762,426
    es82 = 23728.0
    tot82 = hp82 + es82
    runs_by_id = {r["id"]: r for r in x82["runs"]}
    r_long = runs_by_id["long"]
    active_clear_s = 0
    busy_s = 0
    for row in xdata["timeline"]:
        if row["run"] != "long" or not (int(r_long["zero_s"]) <= int(row["video_s"]) < int(r_long["bar_gone_s"])):
            continue
        if row["access"] == "active":
            if row["pressure"]:
                busy_s += 1
            else:
                active_clear_s += 1
    eff_100 = float(active_clear_s + busy_s)  # 44.0s (gap_excluded)
    eff_60 = float(active_clear_s) + 0.6 * float(busy_s)  # 35.2s (gap_excluded)
    req100 = round(tot82 / max(1.0, eff_100), 0)
    req60 = round(tot82 / max(1.0, eff_60), 0)

    survives_all: bool | None = None
    worst_t: dict[str, Any] | None = None
    worst_name: str | None = None
    if worker is not None and evaluated_spec is not None:
        ev = worker.evaluate_spec(evaluated_spec)
        if ev.ok:
            payload: list[dict[str, Any]] = []
            meta_rows: list[dict[str, Any]] = []
            for idx_h, h in enumerate(x82.get("hit_profiles") or []):
                if h.get("role") != "single_component":
                    continue
                actor = str(h.get("actor") or "boss")
                el = str(h.get("element") or "physical").lower()
                # Helpers (Tul/Esh/Portal) tested at scenario_100 per XESHT.md; Boss main moves at scenario_065 max
                use_100 = actor in ("tul", "esh", "portal")
                raw_max = float(h["scenario_100_max"] if use_100 else h["scenario_065_max"])
                pen = float(h.get("phys_reduction_penalty_pct") or 0.0)
                ht_item = {
                    "id": f"X82_{idx_h}_{h['skill']}",
                    "physical_raw": raw_max if el == "physical" else 0.0,
                    "fire_raw": raw_max if el == "fire" else 0.0,
                    "cold_raw": raw_max if el == "cold" else 0.0,
                    "lightning_raw": raw_max if el == "lightning" else 0.0,
                    "chaos_raw": raw_max if el == "chaos" else 0.0,
                    "cannot_block_flag": int(h.get("cannot_block_flag") or 0),
                    "cannot_parry_flag": int(h.get("cannot_parry_flag") or 0),
                    "phys_reduction_penalty_pct": pen,
                    "kind": str(h.get("kind") or "attack"),
                }
                payload.append(ht_item)
                meta_rows.append(h)
            if payload:
                h_res = worker.evaluate_hit_tests(payload)
                if h_res.get("ok"):
                    outs = h_res.get("results") or []
                    survives_all = all(bool(r["survivesUnavoided"]) for r in outs)
                    best_idx = max(
                        range(len(outs)),
                        key=lambda i: (
                            0 if outs[i]["survivesUnavoided"] else 1,
                            float(outs[i]["overkillDamage"]),
                            float(outs[i]["poolFractionLost"]),
                            float(outs[i]["mitigatedTotal"]),
                        ),
                    )
                    worst_t = outs[best_idx]
                    worst_name = _humanize_xesht_skill_id(meta_rows[best_idx]["skill"])

    return {
        "provisional": True,
        "steamBuild": steam_b,
        "pobRev": pob_rev,
        "kind": "xesht_lv82_proxy",
        "boss": "Lv 82 Xesht (Historical Proxy)",
        "areaLvl": 82,
        "targetHp": round(tot82, 0),
        "dps": round(float(delivered_dps), 0),
        "reqDps100": req100,
        "reqDps60": req60,
        "paceMult": round(float(delivered_dps) / max(1.0, req60), 2),
        "pass100": float(delivered_dps) >= req100,
        "pass60": float(delivered_dps) >= req60,
        "survivesAllSampled": survives_all,
        "worstSkill": worst_name,
        "worstRoll": "scenario_065_max" if worst_t else None,
        "worstMit": round(float(worst_t["mitigatedTotal"]), 0) if worst_t else None,
        "worstPoolPct": round(float(worst_t["poolFractionLost"]) * 100.0, 1) if worst_t else None,
        "cannotBlock": bool(worst_t["cannotBlock"]) if worst_t else False,
        "unknownForms": [],
    }
