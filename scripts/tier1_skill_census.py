"""Reusable Tier-1 100%-skill census for PoE Engine.

Subcommands:
  list    - Enumerate every distinct trainable main skill paired with its highest-affinity ascendancy.
  sweep   - Run 1 blind verified episode per skill (isolated output, BelowNormal workers, resumable)
            and check 8 hard automated invariants (verified, ModItem.lua rare legality, live XML
            roundtrip, DPS floor, >=4 links, dead slots/anoints, res/regen, HC stress).
  archive - Audit an existing data/cache/map_elites_*.json archive in seconds without PoB2 workers.

Never writes to data/cache/ or modifies production archives.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

# Ensure src/ is importable when invoked directly as `python scripts/tier1_skill_census.py`
_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))


_DEAD_MANA_LEECH_RE = re.compile(
    r"^(?:Leech|Leeches)\s+[\d.]+%\s+of\s+Physical(?:\s+Attack)?\s+Damage\s+as\s+Mana$",
    re.IGNORECASE,
)

# Per-worker cached state (initialized once per ProcessPool worker process)
_W_STATE: dict[str, Any] = {}


def _set_below_normal_priority() -> None:
    try:
        import ctypes

        ctypes.windll.kernel32.SetPriorityClass(
            ctypes.windll.kernel32.GetCurrentProcess(), 0x00004000
        )
    except Exception:
        pass


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_") or "skill"


def _select_skill_homes(
    gd: Any,
    *,
    skill_filter: str | None = None,
    limit: int = 0,
    one_button: bool = False,
) -> list[dict[str, Any]]:
    from poe2_engine.trainer import compute_skill_ascendancy_affinity, enumerate_archetypes

    archetypes = enumerate_archetypes(
        gd,
        skill_filter=skill_filter,
        all_skills=True,
        one_button=one_button,
    )
    by_skill: dict[str, tuple[float, Any, Any, Any]] = {}
    for cls, asc, gem in archetypes:
        aff = float(compute_skill_ascendancy_affinity(gem, asc, cls, gd))
        prev = by_skill.get(gem.name)
        if prev is None or aff > prev[0]:
            by_skill[gem.name] = (aff, cls, asc, gem)

    rows = [
        {
            "skill": gem.name,
            "class_id": cls.id,
            "class_name": cls.name,
            "ascendancy": asc.name,
            "affinity": round(aff, 3),
        }
        for _, (aff, cls, asc, gem) in sorted(by_skill.items(), key=lambda kv: kv[0].lower())
    ]
    if limit > 0:
        rows = rows[:limit]
    return rows


def _init_worker(cache_dir_str: str) -> None:
    os.environ["PYTHONHASHSEED"] = "0"
    _set_below_normal_priority()
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.economy import load_economy_snapshot
    from poe2_engine.pob_runtime import PoBWorker

    cache_dir = Path(cache_dir_str)
    bases_path = cache_dir / "bases.json"
    bases_by_name = (
        {b["name"]: b for b in json.loads(bases_path.read_text(encoding="utf-8"))["bases"]}
        if bases_path.is_file()
        else {}
    )
    _W_STATE["gd"] = load_game_data(cache_dir, auto_extract=False)
    _W_STATE["econ"] = load_economy_snapshot(cache_dir=cache_dir, allow_network=False).to_dict()
    _W_STATE["bases_by_name"] = bases_by_name
    _W_STATE["worker"] = PoBWorker()


def _check_dead_slots(
    items: list[dict[str, Any]],
    *,
    blood_magic: bool,
    chaos_immune: bool,
    anoint: str,
    main_sups: list[str],
) -> list[str]:
    flags: list[str] = []
    has_brutality = any("brutality" in s.lower() for s in main_sups)
    if anoint.strip().lower() == "forces of nature" and has_brutality:
        flags.append("dead_anoint:forces_of_nature_with_brutality")
    for it in items:
        slot = str(it.get("slot") or "")
        raw = str(it.get("raw") or "")
        is_unique = "Rarity: UNIQUE" in raw
        if slot == "Flask 1" and chaos_immune and not is_unique and "Life Flask" in raw:
            flags.append("dead_slot:life_flask_on_ci")
        if slot == "Flask 2" and blood_magic and not is_unique and "Mana Flask" in raw:
            flags.append("dead_slot:mana_flask_on_bm")
        if blood_magic and not is_unique and slot.startswith("Ring ") and "Rarity: RARE" in raw:
            for ln in raw.splitlines():
                if _DEAD_MANA_LEECH_RE.match(ln.strip()):
                    flags.append(f"dead_affix:mana_leech_on_bm:{slot}")
                    break
    return sorted(set(flags))


def _classify_row(row: dict[str, Any], *, playstyle: str, dps_floor: float) -> tuple[str, list[str], list[str]]:
    reds: list[str] = []
    yellows: list[str] = []

    if row.get("error"):
        reds.append("crash")
    if not row.get("verified"):
        reds.append("unverified")
    if int(row.get("illegal_rares") or 0) > 0:
        reds.append("illegal_rares")
    if row.get("xml_ok") is False:
        reds.append("xml_roundtrip_fail")
    drift = row.get("xml_drift_pct")
    if drift is not None and float(drift) >= 0.5:
        reds.append("xml_drift>=0.5%")
    if float(row.get("effective_dps") or 0.0) < dps_floor:
        reds.append(f"dps<{int(dps_floor)}")

    if int(row.get("main_support_count") or 0) < 4:
        yellows.append("links<4")
    if row.get("dead_flags"):
        yellows.append("dead_slot_or_anoint")
    res_vals = [row.get("fire_res"), row.get("cold_res"), row.get("lightning_res")]
    if all(v is not None for v in res_vals) and min(float(v) for v in res_vals) < 74.0:
        yellows.append("ele_res<74")
    if (
        not row.get("chaos_immune")
        and row.get("life_regen") is not None
        and float(row.get("life_regen") or 0.0) < -1.0
    ):
        yellows.append("neg_life_regen")
    if playstyle == "hardcore" and not row.get("hc_stress_passed"):
        yellows.append("hc_stress_fail")

    status = "RED" if reds else ("YELLOW" if yellows else "GREEN")
    return status, reds, yellows


def _eval_one_skill(job: dict[str, Any]) -> dict[str, Any]:
    from poe2_engine.affix_witness import audit_generated_rare_items
    from poe2_engine.trainer import _execute_episode_core

    if "worker" not in _W_STATE:
        _init_worker(job["cache_dir"])

    gd = _W_STATE["gd"]
    econ = _W_STATE["econ"]
    bases_by_name = _W_STATE["bases_by_name"]
    worker = _W_STATE["worker"]

    skill = job["skill"]
    playstyle = job["playstyle"]
    dps_floor = float(job["dps_floor"])
    out_file = Path(job["out_file"])

    t0 = time.time()
    row: dict[str, Any] = {
        "skill": skill,
        "class_name": job["class_name"],
        "ascendancy": job["ascendancy"],
        "affinity": job["affinity"],
        "seed": job["seed"],
        "budget": job["budget"],
        "playstyle": playstyle,
        "elapsed_s": 0.0,
        "verified": False,
        "violations": [],
        "hc_stress_passed": False,
        "effective_dps": 0.0,
        "total_ehp": 0.0,
        "life": 0.0,
        "es": 0.0,
        "fire_res": None,
        "cold_res": None,
        "lightning_res": None,
        "chaos_res": None,
        "life_regen": None,
        "chaos_immune": False,
        "blood_magic": False,
        "main_support_count": 0,
        "main_sups": [],
        "illegal_rares": 0,
        "illegal_rare_details": [],
        "xml_ok": None,
        "xml_drift_pct": None,
        "xml_err": None,
        "anoint": "",
        "dead_flags": [],
        "error": None,
    }
    try:
        task: dict[str, Any] = {
            "ep_idx": 0,
            "arm_key": f"{job['ascendancy']}::{skill}",
            "class_id": job["class_id"],
            "ascendancy_name": job["ascendancy"],
            "main_skill": skill,
            "budget_name": job["budget"],
            "mode": job["budget"],
            "tree_iterations": job["iterations"],
            "playstyle": playstyle,
            "one_button": bool(job["one_button"]),
            "seed": job["seed"],
            "enable_uniques": True,
            "enable_weapon_sets": True,
            "enable_crossover": False,
            "audit_map_runs": 10,
            "economy": econ,
        }
        if job["unlimited"]:
            task["max_divines_override"] = 100000.0

        res = _execute_episode_core(worker, gd, task)
        e = res.get("entry") or {}
        spec = res.get("audit_spec") or {}
        st = res.get("pob_stats") or {}

        skills = spec.get("skills") or []
        main_idx = max(0, int(spec.get("mainSocketGroup", 1) or 1) - 1)
        main_grp = skills[main_idx] if main_idx < len(skills) else (skills[0] if skills else {})
        main_sups = [str(g.get("name") or "") for g in (main_grp.get("gems") or [])[1:] if g.get("name")]

        row["verified"] = bool(e.get("verified"))
        row["violations"] = list(e.get("verification_violations") or [])
        row["hc_stress_passed"] = bool(e.get("hc_stress_passed"))
        row["effective_dps"] = round(float(st.get("effective_dps") or e.get("effective_dps") or 0.0), 1)
        row["total_ehp"] = round(float(st.get("total_ehp") or e.get("total_ehp") or 0.0), 1)
        row["life"] = round(float(st.get("life") or 0.0), 1)
        row["es"] = round(float(st.get("energy_shield") or 0.0), 1)
        row["fire_res"] = round(float(st.get("fire_res") or 0.0), 1) if "fire_res" in st else None
        row["cold_res"] = round(float(st.get("cold_res") or 0.0), 1) if "cold_res" in st else None
        row["lightning_res"] = round(float(st.get("lightning_res") or 0.0), 1) if "lightning_res" in st else None
        row["chaos_res"] = round(float(st.get("chaos_res") or 0.0), 1) if "chaos_res" in st else None
        row["life_regen"] = round(float(st.get("life_regen") or 0.0), 1) if "life_regen" in st else None
        row["chaos_immune"] = bool(st.get("chaos_immune"))
        row["blood_magic"] = bool(st.get("blood_magic"))
        row["main_sups"] = main_sups
        row["main_support_count"] = len(main_sups)
        row["anoint"] = str(e.get("anoint_notable") or "")

        # Invariant 2: ModItem.lua rare legality
        items = list(spec.get("items") or [])
        if items and bases_by_name:
            try:
                aud = audit_generated_rare_items(spec, bases_by_name)
                bad_rares = [
                    {"slot": r.get("slot"), "base": r.get("base"), "lines": r.get("lines")}
                    for r in aud
                    if r.get("witness") is None
                ]
                row["illegal_rares"] = len(bad_rares)
                row["illegal_rare_details"] = bad_rares
            except Exception as exc:
                row["illegal_rare_details"] = [{"error": f"{type(exc).__name__}: {exc}"}]

        # Invariant 3: Live PoB2 XML round-trip fidelity
        if spec:
            try:
                ev_exp = worker.evaluate_spec(dict(spec, includeExports=True))
                if ev_exp.ok and ev_exp.pob_xml:
                    ev_x = worker.evaluate_xml(ev_exp.pob_xml)
                    row["xml_ok"] = bool(ev_x.ok)
                    row["xml_err"] = ev_x.error
                    d0 = float(ev_exp.stats.effective_dps or 0.0)
                    if ev_x.ok and d0 > 0:
                        d1 = float(ev_x.stats.effective_dps or 0.0)
                        row["xml_drift_pct"] = round(abs(d1 - d0) / d0 * 100.0, 4)
                    elif ev_x.ok:
                        row["xml_drift_pct"] = 0.0
                    # Fill resistances/regen from live eval if omitted in pob_stats dict
                    if row["fire_res"] is None:
                        row["fire_res"] = round(float(ev_exp.stats.fire_res or 0.0), 1)
                        row["cold_res"] = round(float(ev_exp.stats.cold_res or 0.0), 1)
                        row["lightning_res"] = round(float(ev_exp.stats.lightning_res or 0.0), 1)
                        row["chaos_res"] = round(float(ev_exp.stats.chaos_res or 0.0), 1)
                    if row["life_regen"] is None:
                        row["life_regen"] = round(float(ev_exp.stats.life_regen or 0.0), 1)
                    row["chaos_immune"] = bool(ev_exp.stats.chaos_immune)
                    row["blood_magic"] = bool(ev_exp.stats.blood_magic)
                else:
                    row["xml_ok"] = False
                    row["xml_err"] = ev_exp.error or "missing_pob_xml"
            except Exception as exc:
                row["xml_ok"] = False
                row["xml_err"] = f"{type(exc).__name__}: {exc}"

        # Invariant 6: Dead slots / dead anoints
        row["dead_flags"] = _check_dead_slots(
            items,
            blood_magic=bool(row["blood_magic"]),
            chaos_immune=bool(row["chaos_immune"]),
            anoint=row["anoint"],
            main_sups=main_sups,
        )
    except Exception as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"

    row["elapsed_s"] = round(time.time() - t0, 1)
    status, reds, yellows = _classify_row(row, playstyle=playstyle, dps_floor=dps_floor)
    row["status"] = status
    row["red_flags"] = reds
    row["yellow_flags"] = yellows

    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(row, indent=2), encoding="utf-8")
    return row


def _write_reports(
    out_dir: Path,
    rows: list[dict[str, Any]],
    *,
    mode: str,
    total_elapsed_s: float,
    meta: dict[str, Any],
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    rows_sorted = sorted(rows, key=lambda r: ({"RED": 0, "YELLOW": 1, "GREEN": 2}.get(r["status"], 3), r["skill"].lower()))
    status_counts = Counter(r["status"] for r in rows_sorted)
    flag_counts = Counter()
    for r in rows_sorted:
        for fl in (*r.get("red_flags", ()), *r.get("yellow_flags", ())):
            flag_counts[fl] += 1

    summary = {
        "mode": mode,
        "total_elapsed_s": round(total_elapsed_s, 1),
        "total_skills": len(rows_sorted),
        "green": status_counts.get("GREEN", 0),
        "yellow": status_counts.get("YELLOW", 0),
        "red": status_counts.get("RED", 0),
        "flag_counts": dict(flag_counts.most_common()),
        "meta": meta,
        "rows": rows_sorted,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    csv_cols = [
        "status", "skill", "ascendancy", "class_name", "verified", "effective_dps", "total_ehp",
        "main_support_count", "illegal_rares", "xml_ok", "xml_drift_pct",
        "fire_res", "cold_res", "lightning_res", "chaos_res", "life_regen",
        "hc_stress_passed", "elapsed_s", "red_flags", "yellow_flags", "violations", "dead_flags", "error",
    ]
    with (out_dir / "scorecard.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=csv_cols)
        w.writeheader()
        for r in rows_sorted:
            out_r = {k: r.get(k, "") for k in csv_cols}
            for k in ("red_flags", "yellow_flags", "violations", "dead_flags"):
                out_r[k] = ";".join(str(x) for x in (r.get(k) or ()))
            w.writerow(out_r)

    md_lines = [
        f"# Tier-1 Skill Census Report ({mode})",
        "",
        f"- **Skills Audited:** `{len(rows_sorted)}` | **GREEN:** `{summary['green']}` | **YELLOW:** `{summary['yellow']}` | **RED:** `{summary['red']}`",
        f"- **Elapsed:** `{summary['total_elapsed_s']}s`",
        f"- **Meta:** `{json.dumps(meta)}`",
        "",
        "## Failure & Warning Buckets",
        "",
        "| Flag | Count |",
        "|---|---:|",
    ]
    if flag_counts:
        for fl, cnt in flag_counts.most_common():
            md_lines.append(f"| `{fl}` | {cnt} |")
    else:
        md_lines.append("| *(none)* | 0 |")

    for bucket in ("RED", "YELLOW"):
        sub = [r for r in rows_sorted if r["status"] == bucket]
        md_lines.extend(["", f"## {bucket} Skills ({len(sub)})", ""])
        if not sub:
            md_lines.append("*(none)*")
            continue
        md_lines.append("| Skill | Ascendancy | Verified | DPS | eHP | Links | Illegal Rares | XML Drift | Flags |")
        md_lines.append("|---|---|---|---:|---:|---:|---:|---:|---|")
        for r in sub:
            flags = ", ".join([*(r.get("red_flags") or ()), *(r.get("yellow_flags") or ())])
            drift_s = f"{r['xml_drift_pct']:.3f}%" if r.get("xml_drift_pct") is not None else "n/a"
            md_lines.append(
                f"| `{r['skill']}` | {r['ascendancy']} | {r.get('verified')} | "
                f"{float(r.get('effective_dps') or 0.0):,.0f} | {float(r.get('total_ehp') or 0.0):,.0f} | "
                f"{r.get('main_support_count', 0)} | {r.get('illegal_rares', 0)} | {drift_s} | {flags} |"
            )

    (out_dir / "report.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")


def cmd_list(args: argparse.Namespace) -> int:
    from poe2_engine.data_extractor import load_game_data

    gd = load_game_data(Path(args.cache_dir), auto_extract=False)
    rows = _select_skill_homes(gd, skill_filter=args.skill, limit=args.limit, one_button=args.one_button)
    print(f"Total distinct trainable main skills: {len(rows)}" + (f" (limited to {args.limit})" if args.limit else ""))
    print(f"{'Skill':32s} {'Class':11s} {'Ascendancy':22s} {'Affinity':>8s}")
    print("-" * 78)
    for r in rows:
        print(f"{r['skill']:32s} {r['class_name']:11s} {r['ascendancy']:22s} {r['affinity']:8.3f}")
    return 0


def cmd_sweep(args: argparse.Namespace) -> int:
    from poe2_engine.data_extractor import load_game_data

    _set_below_normal_priority()
    cache_dir = Path(args.cache_dir)
    out_dir = Path(args.out_dir)
    skills_dir = out_dir / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)

    gd = load_game_data(cache_dir, auto_extract=False)
    homes = _select_skill_homes(gd, skill_filter=args.skill, limit=args.limit, one_button=args.one_button)

    results: list[dict[str, Any]] = []
    jobs: list[dict[str, Any]] = []
    for idx, h in enumerate(homes):
        out_file = skills_dir / f"{_slug(h['skill'])}.json"
        if args.resume and out_file.is_file():
            results.append(json.loads(out_file.read_text(encoding="utf-8")))
            continue
        jobs.append({
            **h,
            "seed": args.seed + idx,
            "budget": args.budget,
            "playstyle": args.playstyle,
            "iterations": args.iterations,
            "one_button": args.one_button,
            "unlimited": args.unlimited,
            "dps_floor": args.dps_floor,
            "cache_dir": str(cache_dir),
            "out_file": str(out_file),
        })

    print(
        f"Tier-1 sweep: {len(homes)} skills ({len(results)} resumed, {len(jobs)} to run) | "
        f"workers={args.workers} iters={args.iterations} budget={args.budget} playstyle={args.playstyle} "
        f"unlimited={args.unlimited} -> {out_dir}",
        flush=True,
    )
    t0 = time.time()
    if jobs:
        if args.workers <= 1:
            _init_worker(str(cache_dir))
            try:
                for i, job in enumerate(jobs, 1):
                    r = _eval_one_skill(job)
                    results.append(r)
                    print(
                        f"[{i}/{len(jobs)}] {r['status']:6s} {r['skill']:28s} ({r['ascendancy']}) "
                        f"{r['elapsed_s']:5.1f}s dps={r['effective_dps']:,.0f} sups={r['main_support_count']} "
                        f"ill={r['illegal_rares']} drift={r['xml_drift_pct']} flags={r['red_flags'] + r['yellow_flags']}",
                        flush=True,
                    )
            finally:
                w = _W_STATE.pop("worker", None)
                if w is not None:
                    w.close()
        else:
            with ProcessPoolExecutor(
                max_workers=args.workers,
                initializer=_init_worker,
                initargs=(str(cache_dir),),
            ) as ex:
                futs = {ex.submit(_eval_one_skill, job): job["skill"] for job in jobs}
                for i, fut in enumerate(as_completed(futs), 1):
                    r = fut.result()
                    results.append(r)
                    print(
                        f"[{i}/{len(jobs)}] {r['status']:6s} {r['skill']:28s} ({r['ascendancy']}) "
                        f"{r['elapsed_s']:5.1f}s dps={r['effective_dps']:,.0f} sups={r['main_support_count']} "
                        f"ill={r['illegal_rares']} drift={r['xml_drift_pct']} flags={r['red_flags'] + r['yellow_flags']}",
                        flush=True,
                    )

    meta = {
        "budget": args.budget,
        "playstyle": args.playstyle,
        "iterations": args.iterations,
        "workers": args.workers,
        "seed_base": args.seed,
        "unlimited": args.unlimited,
        "dps_floor": args.dps_floor,
    }
    _write_reports(out_dir, results, mode="sweep", total_elapsed_s=time.time() - t0, meta=meta)
    c = Counter(r["status"] for r in results)
    print(
        f"DONE in {round(time.time() - t0, 1)}s | GREEN={c.get('GREEN', 0)} "
        f"YELLOW={c.get('YELLOW', 0)} RED={c.get('RED', 0)} -> {out_dir / 'report.md'}",
        flush=True,
    )
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    t0 = time.time()
    arch_path = Path(args.archive)
    out_dir = Path(args.out_dir)
    if not arch_path.is_file():
        print(f"ERROR: Archive not found: {arch_path}", file=sys.stderr)
        return 1

    data = json.loads(arch_path.read_text(encoding="utf-8"))
    entries = list((data.get("archetypes") or {}).values())
    best_by_skill: dict[str, dict[str, Any]] = {}
    for e in entries:
        if not isinstance(e, dict) or not e.get("main_skill"):
            continue
        sk = str(e["main_skill"])
        prev = best_by_skill.get(sk)
        if prev is None or float(e.get("fitness") or 0.0) > float(prev.get("fitness") or 0.0):
            best_by_skill[sk] = e

    playstyle = str(args.playstyle)
    dps_floor = float(args.dps_floor)
    rows: list[dict[str, Any]] = []
    for sk, e in sorted(best_by_skill.items(), key=lambda kv: kv[0].lower()):
        sups = [str(s) for s in (e.get("supports") or ())]
        anoint = str(e.get("anoint_notable") or "")
        dead_flags: list[str] = []
        if anoint.strip().lower() == "forces of nature" and any("brutality" in s.lower() for s in sups):
            dead_flags.append("dead_anoint:forces_of_nature_with_brutality")
        row: dict[str, Any] = {
            "skill": sk,
            "class_name": str(e.get("class_name") or ""),
            "ascendancy": str(e.get("ascendancy_name") or ""),
            "verified": bool(e.get("verified")),
            "violations": list(e.get("verification_violations") or ()),
            "effective_dps": round(float(e.get("effective_dps") or 0.0), 1),
            "total_ehp": round(float(e.get("total_ehp") or 0.0), 1),
            "main_sups": sups,
            "main_support_count": len(sups),
            "anoint": anoint,
            "dead_flags": dead_flags,
            "illegal_rares": 0,
            "xml_ok": None,
            "xml_drift_pct": None,
            "fire_res": None,
            "cold_res": None,
            "lightning_res": None,
            "chaos_res": None,
            "life_regen": None,
            "chaos_immune": False,
            "hc_stress_passed": bool(e.get("hc_stress_passed")),
            "elapsed_s": 0.0,
            "error": None,
        }
        status, reds, yellows = _classify_row(row, playstyle=playstyle, dps_floor=dps_floor)
        row["status"] = status
        row["red_flags"] = reds
        row["yellow_flags"] = yellows
        rows.append(row)

    meta = {
        "archive": str(arch_path),
        "total_episodes": data.get("total_episodes"),
        "playstyle": playstyle,
        "dps_floor": dps_floor,
    }
    _write_reports(out_dir, rows, mode="archive", total_elapsed_s=time.time() - t0, meta=meta)
    c = Counter(r["status"] for r in rows)
    print(
        f"ARCHIVE AUDIT ({arch_path.name}): {len(rows)} skills | "
        f"GREEN={c.get('GREEN', 0)} YELLOW={c.get('YELLOW', 0)} RED={c.get('RED', 0)} "
        f"-> {out_dir / 'report.md'}"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Tier-1 100%-skill census for PoE Engine")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List distinct trainable main skills and natural-home ascendancies")
    p_list.add_argument("--cache-dir", default=str(_REPO_ROOT / "data" / "cache"))
    p_list.add_argument("--skill", default=None, help="Optional single skill filter")
    p_list.add_argument("--limit", type=int, default=0, help="Optional max skills to display")
    p_list.add_argument("--one-button", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_sw = sub.add_parser("sweep", help="Run 1 blind verified episode per trainable main skill")
    p_sw.add_argument("--cache-dir", default=str(_REPO_ROOT / "data" / "cache"))
    p_sw.add_argument("--out-dir", default=str(_REPO_ROOT / "build" / "ninja-audit" / "tier1-census"))
    p_sw.add_argument("--budget", default="endgame")
    p_sw.add_argument("--playstyle", default="softcore", choices=["softcore", "hardcore", "balanced"])
    p_sw.add_argument("--iterations", type=int, default=10)
    p_sw.add_argument("--workers", type=int, default=8)
    p_sw.add_argument("--seed", type=int, default=910001)
    p_sw.add_argument("--unlimited", action="store_true", help="Override budget ceiling to 100,000 divines")
    p_sw.add_argument("--dps-floor", type=float, default=5000.0)
    p_sw.add_argument("--resume", action="store_true", help="Skip skills with existing JSON in <out-dir>/skills/")
    p_sw.add_argument("--skill", default=None, help="Optional single skill filter")
    p_sw.add_argument("--limit", type=int, default=0, help="Optional max skills to run")
    p_sw.add_argument("--one-button", action="store_true")
    p_sw.set_defaults(func=cmd_sweep)

    p_ar = sub.add_parser("archive", help="Audit an existing map_elites_*.json archive without PoB2 workers")
    p_ar.add_argument("--archive", required=True, help="Path to map_elites_*.json")
    p_ar.add_argument("--out-dir", default=str(_REPO_ROOT / "build" / "ninja-audit" / "tier1-archive"))
    p_ar.add_argument("--playstyle", default="softcore", choices=["softcore", "hardcore", "balanced"])
    p_ar.add_argument("--dps-floor", type=float, default=5000.0)
    p_ar.set_defaults(func=cmd_archive)
    return p


def main() -> int:
    args = build_parser().parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
