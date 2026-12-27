"""Offline Waystone Mapping Benchmark for PoE2 1.0 (Steam snapshot 27379638).

Loads, validates, and runs the 5 offline Waystone mapping scenarios (`t1`, `t5`, `t10`,
`t15`, `t15_juiced`) across 30 deterministic synthetic routes (`compact` and `extended`
variants) and 610 pre-split single-hit tests (`map-hits.csv`).

Guardrails (per MAPPING.md & NEON-HANDOFF.md):
- Works 100% offline from extracted directory or `.zip` bundle.
- Keeps unvalidated Waystone scenarios strictly separate from `score_evaluation`,
  training rewards, and public build rankings (`benchmark_enabled_in_ranking = False`).
- Uses effective monster level (`65, 69, 74, 79`) and base accuracy (`1114, 1300, 1572, 1893`)
  for evasion/hit checks so a cached Lv 79/82 evade chance cannot mask level differences.
- Separates boss defeat, last required rare, objective completion (`required_through`), and
  optional tail clearing; never equates total remaining monsters with required kills.
- Reports raw completed maps divided by elapsed hours separately from weighted `maps_per_hour`.
- Applies `t15_juiced` `manual_only` modifiers (`+12%` speed, `+37` elemental resistance points,
  `-38%` player Life/ES recovery, shocked ground) once in the combat model — never double-applying
  to DPS already evaluated under those modifiers.
"""

from __future__ import annotations

import csv
import io
import json
import math
import random
import statistics
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from poe2_engine.config import DATA_DIR, POB_SRC, PROJECT_ROOT
from poe2_engine.data_extractor import GameData, GemInfo, load_game_constants
from poe2_engine.pob_runtime import BuildStats, PoBWorker
from poe2_engine.sim import _mitigated_damage, _skill_coverage_factor

DEFAULT_WAYSTONE_PACK_DIR = DATA_DIR / "benchmarks" / "campaign_bosses_27379638"
WAYSTONE_FALLBACK_ZIP_PATHS: tuple[Path, ...] = (
    DATA_DIR / "output" / "Neon-PoE2-Acts-Maps-Xesht82-2026-12-15.zip",
    PROJECT_ROOT / "data" / "output" / "Neon-PoE2-Acts-Maps-Xesht82-2026-12-15.zip",
    PROJECT_ROOT.parent.parent / "data" / "output" / "Neon-PoE2-Acts-Maps-Xesht82-2026-12-15.zip",
)

EXPECTED_SCENARIO_IDS: tuple[str, ...] = ("t1", "t5", "t10", "t15", "t15_juiced")
EXPECTED_LEVEL_ACCURACIES: dict[int, int] = {
    65: 1114,
    69: 1300,
    74: 1572,
    79: 1893,
}

# Primary representative area per scenario for compact UI badges (all 3 layouts are also evaluated)
PRIMARY_AREA_BY_SCENARIO: dict[str, str] = {
    "t1": "MapBloomingField",
    "t5": "MapEpitaph",
    "t10": "MapGreenhouse",
    "t15": "MapHeadland",
    "t15_juiced": "MapHeadland",
}

AREA_DISPLAY_NAMES: dict[str, str] = {
    "MapBloomingField": "Blooming Field",
    "MapBackwash": "Backwash",
    "MapWetlands": "Wetlands",
    "MapGreenhouse": "Greenhouse",
    "MapEpitaph": "Epitaph",
    "MapPenitentiary": "Penitentiary",
    "MapSnowfall": "Snowfall",
    "MapHeadland": "Headland",
    "MapBloodwood": "Bloodwood",
}


@dataclass(frozen=True)
class WaystoneMapPack:
    source_path: Path
    source_kind: str  # "directory" | "zip"
    mapping_doc: dict[str, Any]
    routes_doc: dict[str, Any]
    catalog_doc: dict[str, Any]
    evidence_doc: dict[str, Any]
    levels_rows: list[dict[str, str]]
    areas_rows: list[dict[str, str]]
    rolls_rows: list[dict[str, str]]
    hits_rows: list[dict[str, str]]
    markers_rows: list[dict[str, str]]
    observations_rows: list[dict[str, str]]
    markdown_doc: str = ""
    second_pass_markdown_doc: str = ""
    runs_doc: dict[str, Any] = field(default_factory=dict)
    supplement_doc: dict[str, Any] = field(default_factory=dict)
    run_events_rows: list[dict[str, str]] = field(default_factory=list)

    @property
    def scenarios(self) -> list[dict[str, Any]]:
        return list(self.mapping_doc.get("scenarios") or [])

    @property
    def routes(self) -> list[dict[str, Any]]:
        return list(self.routes_doc.get("routes") or [])

    def scenario_by_id(self, scenario_id: str) -> dict[str, Any]:
        for s in self.scenarios:
            if str(s.get("id")) == str(scenario_id):
                return s
        raise KeyError(f"Unknown Waystone scenario: {scenario_id}")

    def route_by_id(self, route_id: str) -> dict[str, Any]:
        for r in self.routes:
            if str(r.get("id")) == str(route_id):
                return r
        raise KeyError(f"Unknown Waystone route: {route_id}")

    def routes_for_scenario(self, scenario_id: str, variant: str | None = None) -> list[dict[str, Any]]:
        out = [r for r in self.routes if str(r.get("scenario")) == str(scenario_id)]
        if variant is not None:
            suffix = f"-{variant}"
            out = [r for r in out if str(r.get("id", "")).endswith(suffix)]
        return out


_CACHED_WAYSTONE_PACK: WaystoneMapPack | None = None


def load_waystone_map_pack(pack_path: Path | str | None = None, use_cache: bool = True) -> WaystoneMapPack:
    """Load the offline Waystone mapping benchmark pack from a directory or `.zip` archive."""
    global _CACHED_WAYSTONE_PACK
    if pack_path is None and use_cache and _CACHED_WAYSTONE_PACK is not None:
        return _CACHED_WAYSTONE_PACK

    candidates: list[Path] = []
    if pack_path is not None:
        candidates.append(Path(pack_path))
    else:
        candidates.append(DEFAULT_WAYSTONE_PACK_DIR)
        candidates.extend(WAYSTONE_FALLBACK_ZIP_PATHS)

    chosen: Path | None = None
    for cand in candidates:
        if cand.is_dir() and (cand / "mapping.json").exists() and (cand / "map-routes.json").exists():
            chosen = cand
            break
        if cand.is_file() and cand.suffix.lower() == ".zip":
            chosen = cand
            break

    if chosen is None:
        raise FileNotFoundError(
            "Waystone mapping benchmark pack not found; expected mapping.json & map-routes.json in "
            f"{DEFAULT_WAYSTONE_PACK_DIR} or {WAYSTONE_FALLBACK_ZIP_PATHS[0]}"
        )

    required_json = ("mapping.json", "map-routes.json", "map-catalog.json", "map-evidence.json")
    required_csv = (
        "map-levels.csv",
        "map-areas.csv",
        "map-rolls.csv",
        "map-hits.csv",
        "map-markers.csv",
        "map-observations.csv",
    )

    if chosen.is_dir():
        source_kind = "directory"

        def _read_text(name: str) -> str:
            return (chosen / name).read_text(encoding="utf-8-sig")

        def _has_file(name: str) -> bool:
            return (chosen / name).exists()
    else:
        source_kind = "zip"
        zf = zipfile.ZipFile(chosen, "r")
        names_by_base = {Path(n).name: n for n in zf.namelist() if not n.endswith("/")}

        def _read_text(name: str) -> str:
            member = names_by_base.get(name)
            if member is None:
                raise FileNotFoundError(f"Missing {name} inside {chosen}")
            return zf.read(member).decode("utf-8-sig")

        def _has_file(name: str) -> bool:
            return name in names_by_base

    json_docs = {name: json.loads(_read_text(name)) for name in required_json}
    csv_docs = {name: list(csv.DictReader(io.StringIO(_read_text(name)))) for name in required_csv}
    md_text = _read_text("MAPPING.md") if _has_file("MAPPING.md") else ""
    md_pass2 = _read_text("MAPPING-SECOND-PASS.md") if _has_file("MAPPING-SECOND-PASS.md") else ""
    runs_doc = json.loads(_read_text("map-runs.json")) if _has_file("map-runs.json") else {}
    supp_doc = json.loads(_read_text("map-supplement.json")) if _has_file("map-supplement.json") else {}
    run_events = (
        list(csv.DictReader(io.StringIO(_read_text("map-run-events.csv"))))
        if _has_file("map-run-events.csv")
        else []
    )
    if source_kind == "zip":
        zf.close()

    pack = WaystoneMapPack(
        source_path=chosen,
        source_kind=source_kind,
        mapping_doc=json_docs["mapping.json"],
        routes_doc=json_docs["map-routes.json"],
        catalog_doc=json_docs["map-catalog.json"],
        evidence_doc=json_docs["map-evidence.json"],
        levels_rows=csv_docs["map-levels.csv"],
        areas_rows=csv_docs["map-areas.csv"],
        rolls_rows=csv_docs["map-rolls.csv"],
        hits_rows=csv_docs["map-hits.csv"],
        markers_rows=csv_docs["map-markers.csv"],
        observations_rows=csv_docs["map-observations.csv"],
        markdown_doc=md_text,
        second_pass_markdown_doc=md_pass2,
        runs_doc=runs_doc,
        supplement_doc=supp_doc,
        run_events_rows=run_events,
    )
    if pack_path is None and use_cache:
        _CACHED_WAYSTONE_PACK = pack
    return pack


def _reconstruct_route(
    catalog: dict[str, Any],
    spec: dict[str, Any],
    layout: dict[str, Any],
    variant: dict[str, Any],
) -> dict[str, Any]:
    """Deterministic Python route constructor matching `map_replay.py:make_route`."""
    areas = catalog["areas"]
    packs_cat = catalog["packs"]
    actors = catalog["actors"]
    area = areas[layout["area_id"]]
    seed = int(variant["seed"]) + int(layout["seed_offset"])
    geom = random.Random(seed)
    mobs = random.Random(seed + 50000)
    marks = random.Random(seed + 90000)
    n = int(variant["contacts"])
    high = float(spec["special_scale"])
    nrare = round(int(variant["rares"]) * high)
    nmagic = round(int(variant["magic"]) * high)
    boss_at = round(n * float(layout["boss_at"]))
    last_rare = n if layout["cleanup"] else boss_at - 2
    indices = list(range(2, last_rare))
    marks.shuffle(indices)
    rares = set(indices[: nrare - 1] + [last_rare])
    magic = set(indices[nrare - 1 : nrare - 1 + nmagic])
    steps: list[dict[str, Any]] = []
    level = int(spec["level"])

    def _profile(actor_id: int, rarity: str) -> dict[str, Any]:
        base = catalog["levels"][str(level)]
        row = actors[str(actor_id)]
        tier = catalog["rarity"][rarity]
        life = base["life"] * row["life_pct"] / 100 * tier["life"] * spec["life_scale"]
        damage = base["damage"] * row["damage_pct"] / 100 * tier["damage"] * spec["damage_scale"]
        spread = row["spread_pct"] / 100
        return {
            "actor": actor_id,
            "rarity": rarity,
            "life": round(life),
            "attack_test_min": round(damage * (1 - spread), 2),
            "attack_test_max": round(damage * (1 + spread), 2),
        }

    def _add(kind: str, stage: str, distance: float, node: str, source: list[int], units: list[tuple[int, str]]) -> None:
        groups = [
            {"count": count, **_profile(actor_id, rarity)}
            for (actor_id, rarity), count in sorted(Counter(units).items())
        ]
        steps.append(
            {
                "index": len(steps) + 1,
                "kind": kind,
                "stage": stage,
                "incoming_m": distance,
                "node": node,
                "pack_ids": source,
                "enemies": groups,
            }
        )

    for idx in range(1, n + 1):
        segment = "outbound" if idx <= boss_at else ("cleanup" if layout["cleanup"] else "optional")
        if idx in (n // 3, 2 * n // 3):
            _add("return", segment, layout["backtrack_m"], "retrace", [], [])
        if idx == boss_at + 1:
            segment = "cleanup" if layout["cleanup"] else "optional"
        chosen_packs = [geom.choice(area["packs"]) for _ in range(1 + int(geom.random() < variant["merge"]))]
        gap = round(geom.uniform(*layout["gap_m"]), 2)
        units: list[tuple[int, str]] = []
        for pid in chosen_packs:
            pack = packs_cat[str(pid)]
            entries = pack["entries"]
            base_count = geom.randint(pack["min"], pack["max"])
            count = math.floor(base_count * spec["size_scale"] + geom.random())
            selection = mobs.choices(
                [e["actor"] for e in entries],
                weights=[e["weight"] for e in entries],
                k=count,
            )
            units.extend((actor_id, "magic" if idx in magic else "normal") for actor_id in selection)
        if idx in rares:
            units[0] = (units[0][0], "rare")
        kind = "rare" if idx in rares else "magic" if idx in magic else "pack"
        _add(kind, segment, gap, layout["nodes"][(idx - 1) * len(layout["nodes"]) // n], chosen_packs, units)
        if idx == boss_at:
            _add("boss", "objective", layout["arena_m"], "arena", [], [(area["bosses"][0], "unique")])

    finish = max(e["index"] for e in steps if e["kind"] in ("boss", "rare"))
    return {
        "id": f"{spec['id']}-{layout['area_id']}-{variant['id']}",
        "scenario": spec["id"],
        "kind": "synthetic",
        "area_id": layout["area_id"],
        "level": level,
        "seed": seed,
        "accuracy_base": catalog["levels"][str(level)]["accuracy"],
        "required_through": finish,
        "steps": steps,
    }


def validate_waystone_map_pack(pack: WaystoneMapPack) -> dict[str, Any]:
    """Run all offline integrity, route-reconstruction, hit-split, and paired-geometry checks."""
    cat = pack.catalog_doc
    spec_doc = pack.mapping_doc
    areas = cat["areas"]
    packs_cat = cat["packs"]
    actors = cat["actors"]

    reconstructed = [
        _reconstruct_route(cat, s, spec_doc["layouts"][area_id], variant)
        for s in spec_doc["scenarios"]
        for area_id in s["layouts"]
        for variant in spec_doc["variants"]
    ]
    if len({r["id"] for r in reconstructed}) != 30 or len(reconstructed) != 30:
        raise ValueError(f"Expected 30 unique Waystone routes, got {len(reconstructed)}")
    if reconstructed != pack.routes:
        raise ValueError("Reconstructed Waystone routes do not match map-routes.json byte-for-byte")

    scenario_ids = tuple(str(s["id"]) for s in spec_doc["scenarios"])
    if scenario_ids != EXPECTED_SCENARIO_IDS:
        raise ValueError(f"Unexpected Waystone scenarios: {scenario_ids}")

    samples = pack.evidence_doc["runs"]
    if not {s["id"] for s in samples}.issuperset(
        x for s in spec_doc["scenarios"] for x in s["comparisons"]
    ):
        raise ValueError("Missing video evidence run referenced by mapping.json")
    for s in samples:
        v_times = [o["video_s"] for o in s["samples"]]
        if v_times != sorted(set(v_times)):
            raise ValueError(f"Non-monotonic video timestamps in {s['id']}")

    obs_pairs_json = [(s["id"], o["link"], o["detail"]) for s in samples for o in s["samples"]]
    obs_pairs_csv = [(r["run"], r["link"], r["detail"]) for r in pack.observations_rows]
    if obs_pairs_json != obs_pairs_csv:
        raise ValueError("map-evidence.json samples do not match map-observations.csv")

    if len(pack.areas_rows) != len(areas):
        raise ValueError(f"map-areas.csv count {len(pack.areas_rows)} != catalog areas {len(areas)}")
    if not all(str(p) in packs_cat for a in areas.values() for p in a["packs"]):
        raise ValueError("Area references unknown pack ID")
    if not all(str(b) in actors for a in areas.values() for b in a["bosses"]):
        raise ValueError("Area references unknown boss actor ID")
    if not all(str(e["actor"]) in actors for p in packs_cat.values() for e in p["entries"]):
        raise ValueError("Pack entry references unknown actor ID")

    if not all(row["actor"] in actors and float(row["offset_s"]) >= 0.0 for row in pack.markers_rows):
        raise ValueError("Invalid actor or negative offset_s in map-markers.csv")

    hit_keys: set[tuple[str, ...]] = set()
    for h in pack.hits_rows:
        key = tuple(h[k] for k in ("scenario", "area", "actor", "rarity", "skill", "roll"))
        if key in hit_keys:
            raise ValueError(f"Duplicate hit test key: {key}")
        hit_keys.add(key)
        if h["skill"] not in actors[h["actor"]]["effects"]:
            raise ValueError(f"Skill {h['skill']} missing on actor {h['actor']}")
        effect = cat["effects"][h["skill"]]["levels"][h["level"]]
        if int(h["cooldown_ms"]) != int(effect["cooldown_ms"]):
            raise ValueError(f"Cooldown mismatch on {key}")
        split_sum = sum(float(h[c]) for c in ("physical", "fire", "cold", "lightning", "chaos"))
        if not math.isclose(split_sum, float(h["estimated_raw_total"]), rel_tol=1e-6, abs_tol=1e-3):
            raise ValueError(f"5-way damage split sum {split_sum} != {h['estimated_raw_total']} on {key}")
        if h["area"] not in areas or float(h["estimated_life"]) <= 0.0:
            raise ValueError(f"Invalid area or life on {key}")

    if len(hit_keys) != 610 or not all(
        k[:-1] + ("min",) in hit_keys and k[:-1] + ("max",) in hit_keys for k in hit_keys
    ):
        raise ValueError(f"Expected 610 paired min/max hit rows, got {len(hit_keys)}")

    expected_roll_rows = sum(len(m["values"]) for m in cat["modifier_candidates"].values())
    if len(pack.rolls_rows) != expected_roll_rows:
        raise ValueError(f"map-rolls.csv count {len(pack.rolls_rows)} != {expected_roll_rows}")

    for lvl, exp_acc in EXPECTED_LEVEL_ACCURACIES.items():
        actual_acc = int(cat["levels"][str(lvl)]["accuracy"])
        if actual_acc != exp_acc:
            raise ValueError(f"Level {lvl} accuracy {actual_acc} != expected {exp_acc}")

    for s in spec_doc["scenarios"]:
        if int(cat["levels"][str(s["level"])]["tier"]) != int(s["tier"]):
            raise ValueError(f"Tier mismatch on scenario {s['id']}")
        for mod_key, chosen in (s.get("rolls") or {}).items():
            mod = cat["modifier_candidates"][mod_key]
            if not (mod["values"][0]["min"] <= chosen <= mod["values"][0]["max"]):
                raise ValueError(f"Chosen modifier {mod_key}={chosen} out of local roll range")
            if "map_key_highest" not in mod["tier_tags"]:
                raise ValueError(f"Modifier {mod_key} missing map_key_highest tag")

    for row in pack.routes:
        for e in row["steps"]:
            if not set(e["pack_ids"]).issubset(areas[row["area_id"]]["packs"]):
                raise ValueError(f"Route {row['id']} step {e['index']} pack outside area")
            if float(e["incoming_m"]) < 0.0:
                raise ValueError(f"Negative incoming_m on {row['id']}")
            if not all(
                g["life"] > 0 and g["count"] > 0 and g["attack_test_min"] <= g["attack_test_max"]
                for g in e["enemies"]
            ):
                raise ValueError(f"Invalid enemy group in {row['id']}")
        if sum(e["kind"] == "boss" for e in row["steps"]) != 1:
            raise ValueError(f"Route {row['id']} must contain exactly 1 boss step")
        expected_req = max(e["index"] for e in row["steps"] if e["kind"] in ("rare", "boss"))
        if int(row["required_through"]) != expected_req:
            raise ValueError(f"Route {row['id']} required_through {row['required_through']} != {expected_req}")
        if row["scenario"] == "t15_juiced":
            twin = next(r for r in pack.routes if r["id"] == row["id"].replace("t15_juiced", "t15"))
            twin_path = [(st["incoming_m"], st["node"], st["pack_ids"]) for st in twin["steps"]]
            juiced_path = [(st["incoming_m"], st["node"], st["pack_ids"]) for st in row["steps"]]
            if twin_path != juiced_path:
                raise ValueError(f"Paired T15 geometry mismatch on {row['id']}")

    pass2_events_count = 0
    pass2_matched_counts: dict[str, int] = {}
    if pack.runs_doc and pack.supplement_doc:
        supp = pack.supplement_doc
        runs_ds = pack.runs_doc
        if not (runs_ds["steam_build"] == cat["steam_build"] == supp["steam_build"] == spec_doc["steam_build"]):
            raise ValueError("Second-pass steam_build mismatch")
        if set(supp["effects"]).intersection(cat["effects"]):
            raise ValueError("Overlap between map-catalog.json and map-supplement.json effects")
        merged_mods = dict(cat["modifier_candidates"]) | dict(supp["default_weight_modifiers"])
        merged_effects = dict(cat["effects"]) | dict(supp["effects"])
        runs_list = list(runs_ds.get("runs") or [])
        by_run_id = {r["id"]: r for r in runs_list}
        if len(by_run_id) != len(runs_list):
            raise ValueError("Duplicate run ID in map-runs.json")
        refs_by_scen = {s["id"]: s for s in spec_doc["scenarios"]}
        matched_cnt: Counter[str] = Counter()
        flat_ev: list[dict[str, Any]] = []
        for r in runs_list:
            rk, rs, revents = r["id"], r["scenario"], r["events"]
            if rk not in (refs_by_scen[rs].get("pass2_references") or ()):
                raise ValueError(f"Run {rk} missing from pass2_references of {rs}")
            if r["exact_hotfix"] is not None:
                raise ValueError(f"Run {rk} must keep exact_hotfix=None")
            a, b = r["entry_window_s"] or (None, None)
            c, d = r["completion_window_s"] or (None, None)
            times = [e["video_s"] for e in revents]
            if sorted(set(times)) != times:
                raise ValueError(f"Non-monotonic video_s in run {rk}")
            if b is not None and d is not None:
                if not (a <= b < c <= d and r["elapsed_video_range_s"] == [c - b, d - a]):
                    raise ValueError(f"Invalid elapsed bounds on {rk}")
            if r["in_scenario_count"]:
                matched_cnt[rs] += 1
            cand_bosses: set[int] = set()
            for cand_area in r["area_candidates"]:
                a_obj = areas[cand_area]
                if a_obj["label"] != r["area"]:
                    raise ValueError(f"Area label mismatch on {rk}:{cand_area}")
                cand_bosses.update(a_obj["bosses"])
            if sorted(cand_bosses) != r["boss_actor_candidates"]:
                raise ValueError(f"Boss candidate mismatch on {rk}")
            for b_act in cand_bosses:
                if not all(ef in merged_effects for ef in actors[str(b_act)]["effects"]):
                    raise ValueError(f"Missing boss effect in merged catalog+supplement on {rk}")
            for ev_row in revents:
                flat_ev.append({"run": rk, "scenario": rs, "area": r["area"], **ev_row})
            item_tt = r.get("tooltip")
            if item_tt is not None:
                t_grps = item_tt["groups"]
                if len({g["family"] for g in t_grps}) != len(t_grps):
                    raise ValueError(f"Duplicate modifier family on {rk}")
                t_totals: Counter[str] = Counter()
                for grp in t_grps:
                    if grp["example_id"] not in grp["possible_ids"]:
                        raise ValueError(f"example_id outside possible_ids on {rk}")
                    for line in merged_mods[grp["example_id"]]["values"]:
                        if line["min"] == line["max"]:
                            t_totals[line["stat"]] += line["min"]
                if t_totals["map_map_item_drop_chance_+%_final_from_map"] != item_tt["derived_drop_pct"]:
                    raise ValueError(f"Derived Waystone drop % mismatch on {rk}")
                if t_totals["map_pack_size_+%_final_from_map"] != item_tt["derived_pack_size_pct"]:
                    raise ValueError(f"Derived pack size % mismatch on {rk}")
        if len(pack.run_events_rows) != len(flat_ev):
            raise ValueError(f"map-run-events.csv count {len(pack.run_events_rows)} != {len(flat_ev)}")
        if len(by_run_id["arid"]["boss_actor_candidates"]) != 2:
            raise ValueError("Expected twin boss candidates on Arid Plains")
        pass2_events_count = len(flat_ev)
        pass2_matched_counts = dict(runs_ds.get("matched_counts") or {})

    return {
        "ok": True,
        "steam_build": str(spec_doc.get("steam_build", "27379638")),
        "scenarios": len(spec_doc["scenarios"]),
        "routes": len(pack.routes),
        "video_samples": len(pack.observations_rows),
        "pass2_run_events": pass2_events_count,
        "pass2_matched_counts": pass2_matched_counts,
        "areas": len(areas),
        "markers": len(pack.markers_rows),
        "hit_tests": len(pack.hits_rows),
        "level_accuracies": dict(EXPECTED_LEVEL_ACCURACIES),
    }


# Transcribed 6-mod Headland Dread Control Waystone (`ice` run, MAPPING-SECOND-PASS.md line 80).
# Apply to a neutral `t15` Headland route only — NEVER stack on top of `t15_juiced`.
HEADLAND_DREAD_CONTROL_MODS: dict[str, Any] = {
    "monster_damage_pct": 18,
    "monster_reduced_extra_crit_damage_pct": 30,
    "monster_attack_cast_move_pct": 15,
    "monster_poison_on_hit_chance_pct": 31,
    "monster_extra_es_pct_of_life": 14,
    "player_flask_charges_gained_pct": -35,
    "pack_size_pct": 23,
    "zero_revives": True,
}


def evaluate_route_synthetic_pace(
    route: dict[str, Any],
    *,
    dps: float,
    boss_dps: float | None = None,
    coverage: float = 3.0,
    speed_mps: float = 5.0,
    floor_s: float = 0.35,
    overlap: float = 0.0,
    include_trace: bool = False,
) -> dict[str, Any]:
    """Compute synthetic pace assuming survival, matching `map_replay.py:pace`."""
    eff_dps = max(1e-6, float(dps))
    eff_boss_dps = max(1e-6, float(boss_dps)) if boss_dps is not None else eff_dps
    eff_cov = max(1.0, float(coverage))
    eff_speed = max(0.1, float(speed_mps))
    eff_floor = max(0.0, float(floor_s))
    eff_overlap = min(1.0, max(0.0, float(overlap)))

    total = travel = fight = 0.0
    boss_end: float | None = None
    last_req_rare: float | None = None
    objective: float | None = None
    trace: list[dict[str, Any]] = []
    req_idx = int(route["required_through"])

    for step in route["steps"]:
        start = total
        walk = float(step["incoming_m"]) / eff_speed
        groups = step["enemies"]
        is_boss = step["kind"] == "boss"
        damage = eff_boss_dps if is_boss else eff_dps
        hp = sum(float(g["life"]) * int(g["count"]) for g in groups)
        biggest = max((float(g["life"]) for g in groups), default=0.0)
        work = max(biggest, hp / eff_cov)
        duration = max(eff_floor, work / damage) if groups else 0.0
        step_overlap = 0.0 if is_boss else eff_overlap * min(walk, duration)
        travel += walk
        fight += duration
        total += walk + duration - step_overlap
        if is_boss:
            boss_end = total
        if step["kind"] == "rare" and int(step["index"]) <= req_idx:
            last_req_rare = total
        if int(step["index"]) == req_idx:
            objective = total
        if include_trace:
            trace.append(
                {
                    "step": step["index"],
                    "travel_start": round(start, 3),
                    "contact_start": round(start + walk - step_overlap, 3) if groups else None,
                    "end": round(total, 3),
                    "kind": step["kind"],
                    "hp": round(hp),
                }
            )

    obj_val = float(objective if objective is not None else total)
    out: dict[str, Any] = {
        "id": route["id"],
        "scenario": route["scenario"],
        "area_id": route["area_id"],
        "level": int(route["level"]),
        "accuracy_base": int(route["accuracy_base"]),
        "total_monsters": sum(int(g["count"]) for e in route["steps"] for g in e["enemies"]),
        "travel_s": round(travel, 2),
        "combat_s": round(fight, 2),
        "overlap_s": round(travel + fight - total, 2),
        "boss_defeat_s": round(float(boss_end or 0.0), 2),
        "last_required_rare_s": round(float(last_req_rare or 0.0), 2),
        "objective_s": round(obj_val, 2),
        "route_s": round(total, 2),
        "completed_maps_per_elapsed_hour": round(3600.0 / max(1e-6, obj_val), 2),
        "cleanup_after_boss": bool(boss_end is not None and obj_val > boss_end + 1e-6),
    }
    if include_trace:
        out["trace"] = trace
    return out


def extract_scenario_strict_hit_tests(
    pack: WaystoneMapPack,
    scenario_id: str,
    *,
    area_id: str | None = None,
    rarity: str | None = "unique",
    roll: str = "max",
) -> list[dict[str, Any]]:
    """Extract strict single-set (`secondary_sets == 0`) pre-split hit profiles from `map-hits.csv`."""
    out: list[dict[str, Any]] = []
    for row in pack.hits_rows:
        if row["scenario"] != scenario_id:
            continue
        if area_id is not None and row["area"] != area_id:
            continue
        if rarity is not None and row["rarity"] != rarity:
            continue
        if row["roll"] != roll:
            continue
        if int(row.get("secondary_sets") or 0) > 0:
            continue
        out.append(
            {
                "id": f"{row['scenario']}:{row['area']}:{row['monster']}:{row['skill']}:{row['roll']}",
                "scenario": row["scenario"],
                "area": row["area"],
                "level": int(row["level"]),
                "actor": int(row["actor"]),
                "monster": row["monster"],
                "rarity": row["rarity"],
                "estimated_life": float(row["estimated_life"]),
                "skill": row["skill"],
                "kind": row["kind"],
                "roll": row["roll"],
                "raw_total": float(row["estimated_raw_total"]),
                "physical": float(row["physical"]),
                "fire": float(row["fire"]),
                "cold": float(row["cold"]),
                "lightning": float(row["lightning"]),
                "chaos": float(row["chaos"]),
                "cooldown_ms": int(row["cooldown_ms"]),
                "unblockable": bool(int(row.get("unblockable_flag") or 0)),
            }
        )
    return out


def evaluate_waystone_hits_analytical(
    hit_rows: list[dict[str, Any]],
    *,
    phys_max_hit: float,
    ele_max_hit: float,
    chaos_max_hit: float | None = None,
    pool: float = 3500.0,
    armour: float = 0.0,
    ele_res: float = 75.0,
    chaos_immune: bool = False,
) -> dict[str, Any]:
    """Evaluate 5-way pre-split map hit profiles against mitigated player hit pool."""
    eff_pool = max(1.0, float(pool))
    p_mh = max(1.0, float(phys_max_hit))
    e_mh = max(1.0, float(ele_max_hit))
    c_mh = max(1.0, float(chaos_max_hit)) if (chaos_max_hit and chaos_max_hit > 1.0) else min(p_mh, e_mh)

    worst: dict[str, Any] | None = None
    survives_all = True
    evaluated = 0
    for h in hit_rows:
        evaluated += 1
        mit_phys = _mitigated_damage(
            float(h["physical"]), p_mh, eff_pool, armour=armour, is_phys=True
        )
        raw_ele = float(h["fire"]) + float(h["cold"]) + float(h["lightning"])
        mit_ele = _mitigated_damage(raw_ele, e_mh, eff_pool, ele_res=ele_res)
        mit_chaos = 0.0 if chaos_immune else _mitigated_damage(float(h["chaos"]), c_mh, eff_pool)
        total_mit = mit_phys + mit_ele + mit_chaos
        pool_pct = (total_mit / eff_pool) * 100.0
        survives = total_mit < eff_pool
        if not survives:
            survives_all = False
        rec = {
            "monster": h["monster"],
            "area": h["area"],
            "skill": h["skill"],
            "rawTotal": round(float(h["raw_total"]), 1),
            "mitigated": round(total_mit, 1),
            "poolPct": round(pool_pct, 1),
            "survives": survives,
        }
        if worst is None or rec["poolPct"] > worst["poolPct"]:
            worst = rec

    return {
        "sampledHits": evaluated,
        "survivesAllSampled": survives_all if evaluated > 0 else None,
        "worst": worst,
    }


def _juiced_ele_res_dps_factor(
    extra_ele_res_pts: float,
    elemental_share: float = 0.75,
    base_enemy_ele_res: float = 30.0,
) -> float:
    """Adjust only the elemental share of already-mitigated DPS for `+37` map elemental res points."""
    if extra_ele_res_pts <= 0.0 or elemental_share <= 0.0:
        return 1.0
    e_share = min(1.0, max(0.0, float(elemental_share)))
    base_mult = max(0.10, 1.0 - min(75.0, base_enemy_ele_res) / 100.0)
    juiced_res = min(75.0, base_enemy_ele_res + extra_ele_res_pts)
    juiced_mult = max(0.10, 1.0 - juiced_res / 100.0)
    ele_ratio = juiced_mult / base_mult
    return max(0.15, (1.0 - e_share) + e_share * ele_ratio)


def evaluate_waystone_stage_summary(
    scenario_id: str,
    *,
    clear_dps: float,
    boss_dps: float | None = None,
    move_speed_mod: float = 1.0,
    coverage_factor: float = 3.5,
    pack_floor_s: float = 0.35,
    phys_max_hit: float = 4000.0,
    ele_max_hit: float = 12000.0,
    chaos_max_hit: float | None = None,
    pool: float = 3500.0,
    armour: float = 0.0,
    ele_res: float = 75.0,
    chaos_immune: bool = False,
    elemental_damage_share: float = 0.70,
    already_adjusted_for_juiced_res: bool = False,
    pack: WaystoneMapPack | None = None,
) -> dict[str, Any]:
    """Evaluate a build stage against all 3 compact routes & strict boss hits of a Waystone scenario.

    For `t15_juiced`, automatically includes a paired neutral `t15` comparison on identical route
    geometry (`MapSnowfall`, `MapHeadland`, `MapBloodwood`) and applies `+37` elemental resistance
    points once to the elemental share unless `already_adjusted_for_juiced_res=True`.
    """
    wpack = pack or load_waystone_map_pack()
    scen = wpack.scenario_by_id(scenario_id)
    gc = load_game_constants()
    base_ms = max(1.0, float(gc.get("baseMoveSpeed", 3.7)))
    speed_mps = max(2.0, base_ms * max(0.6, float(move_speed_mod or 1.0)))

    raw_clear_dps = max(1.0, float(clear_dps))
    raw_boss_dps = max(1.0, float(boss_dps if boss_dps is not None else clear_dps))

    manual_mods = scen.get("manual_only") or {}
    extra_ele_res = float(manual_mods.get("monster_additional_elemental_resist_pct", 0.0) or 0.0)
    res_dps_mult = (
        1.0
        if (already_adjusted_for_juiced_res or extra_ele_res <= 0.0)
        else _juiced_ele_res_dps_factor(extra_ele_res, elemental_share=elemental_damage_share)
    )
    eff_clear_dps = raw_clear_dps * res_dps_mult
    eff_boss_dps = raw_boss_dps * res_dps_mult

    compact_routes = wpack.routes_for_scenario(scenario_id, variant="compact")
    pace_runs = [
        evaluate_route_synthetic_pace(
            r,
            dps=eff_clear_dps,
            boss_dps=eff_boss_dps,
            coverage=coverage_factor,
            speed_mps=speed_mps,
            floor_s=pack_floor_s,
            overlap=0.0,
        )
        for r in compact_routes
    ]
    primary_area = PRIMARY_AREA_BY_SCENARIO.get(scenario_id, compact_routes[0]["area_id"])
    primary_run = next((p for p in pace_runs if p["area_id"] == primary_area), pace_runs[0])
    med_obj_s = round(float(statistics.median(p["objective_s"] for p in pace_runs)), 1)
    med_boss_s = round(float(statistics.median(p["boss_defeat_s"] for p in pace_runs)), 1)
    med_raw_mph = round(3600.0 / max(1.0, med_obj_s), 1)

    # Check both primary area boss and worst sampled boss across the 3 scenario layouts
    area_hits = extract_scenario_strict_hit_tests(wpack, scenario_id, area_id=primary_area, rarity="unique")
    all_boss_hits = extract_scenario_strict_hit_tests(wpack, scenario_id, rarity="unique")
    hit_eval_primary = evaluate_waystone_hits_analytical(
        area_hits,
        phys_max_hit=phys_max_hit,
        ele_max_hit=ele_max_hit,
        chaos_max_hit=chaos_max_hit,
        pool=pool,
        armour=armour,
        ele_res=ele_res,
        chaos_immune=chaos_immune,
    )
    hit_eval_all = evaluate_waystone_hits_analytical(
        all_boss_hits,
        phys_max_hit=phys_max_hit,
        ele_max_hit=ele_max_hit,
        chaos_max_hit=chaos_max_hit,
        pool=pool,
        armour=armour,
        ele_res=ele_res,
        chaos_immune=chaos_immune,
    )
    worst_primary = hit_eval_primary.get("worst") or {}
    worst_any = hit_eval_all.get("worst") or worst_primary

    tier_num = int(scen["tier"])
    lvl = int(scen["level"])
    area_label = AREA_DISPLAY_NAMES.get(primary_area, primary_area.replace("Map", ""))
    tier_title = f"T{tier_num} 6-Mod {area_label}" if scenario_id == "t15_juiced" else f"T{tier_num} {area_label}"

    paired_slowdown_pct: float | None = None
    neutral_obj_s: float | None = None
    if scenario_id == "t15_juiced":
        neutral_routes = wpack.routes_for_scenario("t15", variant="compact")
        neutral_runs = [
            evaluate_route_synthetic_pace(
                r,
                dps=raw_clear_dps,
                boss_dps=raw_boss_dps,
                coverage=coverage_factor,
                speed_mps=speed_mps,
                floor_s=pack_floor_s,
                overlap=0.0,
            )
            for r in neutral_routes
        ]
        neutral_obj_s = round(float(statistics.median(p["objective_s"] for p in neutral_runs)), 1)
        if neutral_obj_s > 0:
            paired_slowdown_pct = round(((med_obj_s - neutral_obj_s) / neutral_obj_s) * 100.0, 1)

    return {
        "scenario": scenario_id,
        "label": tier_title,
        "tier": tier_num,
        "areaLvl": lvl,
        "accuracyBase": int(EXPECTED_LEVEL_ACCURACIES.get(lvl, 1893)),
        "primaryArea": primary_area,
        "objectiveSec": med_obj_s,
        "primaryObjectiveSec": round(float(primary_run["objective_s"]), 1),
        "bossDefeatSec": med_boss_s,
        "routeSec": round(float(primary_run["route_s"]), 1),
        "completedMapsPerHour": med_raw_mph,
        "cleanupAfterBoss": bool(primary_run["cleanup_after_boss"]),
        "speedMps": round(speed_mps, 2),
        "coverage": round(float(coverage_factor), 2),
        "pairedNeutralSec": neutral_obj_s,
        "juicedSlowdownPct": paired_slowdown_pct,
        "worstBoss": worst_any.get("monster"),
        "worstSkill": worst_any.get("skill"),
        "worstMit": worst_any.get("mitigated"),
        "worstPoolPct": worst_any.get("poolPct"),
        "survivesAllSampled": hit_eval_all.get("survivesAllSampled"),
        "primaryBoss": worst_primary.get("monster"),
        "primarySkill": worst_primary.get("skill"),
        "primaryPoolPct": worst_primary.get("poolPct"),
        "provisional": True,
        "steamBuild": str(wpack.mapping_doc.get("steam_build", "27379638")),
    }


def run_waystone_pob_comparison(
    worker: PoBWorker,
    gd: GameData,
    spec: dict[str, Any],
    main_gem: GemInfo | None,
    *,
    clear_gem: GemInfo | None = None,
    scenarios: tuple[str, ...] = EXPECTED_SCENARIO_IDS,
    runs: int = 6,
    pack: WaystoneMapPack | None = None,
) -> dict[str, Any]:
    """Compare baseline vs opt-in interleaved Waystone simulations across scenarios in Headless PoB2.

    Evaluates PoB2 at each scenario's effective `enemyLevel` (`65, 69, 74, 79`) so `stats.evade_chance`
    and enemy armour/evasion reflect the real Waystone tier, and runs `ENGINE_EVAL_HIT_TESTS` on all
    strict single-set boss hits in `map-hits.csv`.
    """
    import copy
    from poe2_engine.campaign_boss_benchmark import _git_info
    from poe2_engine.sim import MAP_PROFILES, simulate_map_run

    wpack = pack or load_waystone_map_pack()
    validation = validate_waystone_map_pack(wpack)
    repo_sha, repo_ref = _git_info(PROJECT_ROOT)
    pob_sha, pob_ref = _git_info(POB_SRC.parent if POB_SRC.name == "src" else POB_SRC)

    profile_for_scenario = {
        "t1": "waystone_t1",
        "t5": "waystone_t1",
        "t10": "waystone_t10",
        "t15": "waystone_t15",
        "t15_juiced": "waystone_t15_juiced",
    }

    scenario_reports: list[dict[str, Any]] = []
    for scen_id in scenarios:
        scen = wpack.scenario_by_id(scen_id)
        lvl = int(scen["level"])
        manual_mods = dict(scen.get("manual_only") or {})

        # Evaluate in Headless PoB2 with effective monster level (and non-boss evade config for pack clear)
        pack_spec = copy.deepcopy(spec)
        pack_cfg = dict(pack_spec.get("config") or {})
        pack_cfg["enemyLevel"] = lvl
        pack_cfg["enemyIsBoss"] = False
        pack_spec["config"] = pack_cfg
        pack_spec["includeExports"] = False
        ev_pack = worker.evaluate_spec(pack_spec)

        boss_spec = copy.deepcopy(spec)
        boss_cfg = dict(boss_spec.get("config") or {})
        boss_cfg["enemyLevel"] = lvl
        boss_cfg["enemyIsBoss"] = "Boss"
        boss_spec["config"] = boss_cfg
        boss_spec["includeExports"] = False
        ev_boss = worker.evaluate_spec(boss_spec)

        if not (ev_pack.ok and ev_boss.ok):
            scenario_reports.append({"scenario": scen_id, "level": lvl, "ok": False})
            continue

        # Baseline simulation (opt-in switch OFF -> historical behavior preserved)
        base_rep = simulate_map_run(
            ev_pack.stats,
            main_gem=main_gem,
            profile=profile_for_scenario[scen_id],
            runs=runs,
            seed=4242,
            boss_stats=ev_boss.stats,
            clear_gem=clear_gem,
            interleaved=False,
        )

        # Opt-in interleaved route simulation across the 3 compact routes
        compact_routes = wpack.routes_for_scenario(scen_id, variant="compact")
        route_runs: list[dict[str, Any]] = []
        for r in compact_routes:
            inter_rep_obj = simulate_map_run(
                ev_pack.stats,
                main_gem=main_gem,
                profile=profile_for_scenario[scen_id],
                runs=runs,
                seed=4242,
                boss_stats=ev_boss.stats,
                clear_gem=clear_gem,
                interleaved=True,
                interleaved_route=r,
                stop_at_objective=True,
                pob_evade_enemy_level=lvl,
                scenario_modifiers=manual_mods,
                stats_already_adjusted_for_mods=False,
            )
            inter_rep_full = simulate_map_run(
                ev_pack.stats,
                main_gem=main_gem,
                profile=profile_for_scenario[scen_id],
                runs=runs,
                seed=4242,
                boss_stats=ev_boss.stats,
                clear_gem=clear_gem,
                interleaved=True,
                interleaved_route=r,
                stop_at_objective=False,
                pob_evade_enemy_level=lvl,
                scenario_modifiers=manual_mods,
                stats_already_adjusted_for_mods=False,
            )
            route_runs.append(
                {
                    "route_id": r["id"],
                    "area_id": r["area_id"],
                    "cleanup_after_boss": any(
                        st["kind"] == "rare" and st["index"] > next(b["index"] for b in r["steps"] if b["kind"] == "boss")
                        for st in r["steps"]
                    ),
                    "completion_rate": inter_rep_obj.completion_rate,
                    "survival_rate": inter_rep_obj.survival_rate,
                    "boss_defeat_s": inter_rep_obj.boss_defeat_seconds,
                    "last_required_rare_s": inter_rep_obj.last_required_rare_seconds,
                    "objective_s": inter_rep_obj.objective_seconds,
                    "full_route_s": inter_rep_full.full_route_seconds,
                    "weighted_maps_per_hour": inter_rep_obj.maps_per_hour,
                    "completed_maps_per_elapsed_hour": inter_rep_obj.completed_maps_per_elapsed_hour,
                    "mana_starved_contacts": inter_rep_obj.mana_starved_contacts,
                    "effective_evade_prob": inter_rep_obj.effective_evade_prob,
                }
            )

        # Exact PoB2 CalcDefence single-hit check across strict single-set unique boss hits
        strict_hits = extract_scenario_strict_hit_tests(wpack, scen_id, rarity="unique")
        pob_hit_res = worker.evaluate_hit_tests(boss_spec, strict_hits)
        worst_pob_hit: dict[str, Any] | None = None
        survives_all_pob = True
        if pob_hit_res.get("ok"):
            for h_in, h_out in zip(strict_hits, pob_hit_res.get("results") or []):
                surv = bool(h_out.get("survives", True))
                if not surv:
                    survives_all_pob = False
                cand = {
                    "monster": h_in["monster"],
                    "area": h_in["area"],
                    "skill": h_in["skill"],
                    "raw_total": round(h_in["raw_total"], 1),
                    "damage_taken": round(float(h_out.get("totalDamageTaken", 0.0)), 1),
                    "pool_lost_pct": round(float(h_out.get("poolFractionLost", 0.0)) * 100.0, 1),
                    "survives": surv,
                }
                if worst_pob_hit is None or cand["pool_lost_pct"] > worst_pob_hit["pool_lost_pct"]:
                    worst_pob_hit = cand

        scenario_reports.append(
            {
                "scenario": scen_id,
                "tier": int(scen["tier"]),
                "level": lvl,
                "accuracy_base": int(EXPECTED_LEVEL_ACCURACIES[lvl]),
                "ok": True,
                "pob_pack_dps": round(ev_pack.stats.effective_dps, 1),
                "pob_boss_dps": round(ev_boss.stats.effective_dps, 1),
                "pob_evade_chance_at_level": round(ev_pack.stats.evade_chance, 2),
                "baseline_grouped": {
                    "profile": MAP_PROFILES[profile_for_scenario[scen_id]].name,
                    "avg_clear_s": base_rep.avg_clear_seconds,
                    "weighted_maps_per_hour": base_rep.maps_per_hour,
                    "completion_rate": base_rep.completion_rate,
                    "survival_rate": base_rep.survival_rate,
                },
                "interleaved_compact_routes": route_runs,
                "pob_strict_boss_hits": {
                    "count": len(strict_hits),
                    "survives_all_sampled": survives_all_pob,
                    "worst_hit": worst_pob_hit,
                },
            }
        )

    return {
        "benchmark_enabled_in_ranking": False,
        "steam_build": validation["steam_build"],
        "engine_revision": {"sha": repo_sha, "ref": repo_ref},
        "pob_revision": {"sha": pob_sha, "ref": pob_ref},
        "validation": validation,
        "scenarios": scenario_reports,
    }
