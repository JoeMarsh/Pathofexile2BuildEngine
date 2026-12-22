"""Phase A end-to-end rehearsal on one fixed candidate. No search, no training, no publishing.

    python scripts/phase_a_rehearsal.py --out FRESH_DIR [--runs 2] [--no-export]

Each run uses its own cache, archive and site folder under FRESH_DIR/run-N. It evaluates the fixed
candidate in Preview, prices its paid rotation, simulates it, saves and reloads an archive, runs an
independent held-out workload, exports locally and reimports every exported code. An invalid variant
goes through the same path and must be excluded. Mechanics decisions for one supported, one rejected
and one unresolved case are kept as a trace. Runs are compared field by field at the end.

Needs POE2_POB_ROOT (Preview) and the static catalogue in the engine cache. Refuses a non-empty --out.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts"), str(ROOT / "tests")]

FIX = ROOT / "tests" / "fixtures" / "artifact"
SIM_SEED, BOSS_RUNS, MAP_RUNS = 424_242, 24, 24
CATALOGUE = ("bases.json", "beasts_spectres.json", "constants.json", "gems.json", "tree.json", "uniques.json")


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]


def _clean(value):
    """JSON-safe copy. Non-finite numbers become strings so they compare exactly."""
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_clean(v) for v in (sorted(value, key=str) if isinstance(value, (set, frozenset)) else value)]
    return value


def _without(value, key):
    if isinstance(value, dict):
        return {k: _without(v, key) for k, v in value.items() if k != key}
    return [_without(v, key) for v in value] if isinstance(value, list) else value


def one_run(run_dir: Path, do_export: bool) -> dict:
    from poe2_engine import artifact_check as ac
    from poe2_engine import input_manifest, official_credit, qualification
    from poe2_engine.archive_store import ArchiveError
    from poe2_engine.certification import CertificationCache, certify_build, is_release_certified
    from poe2_engine.config import CACHE_DIR
    from poe2_engine.credit_decisions import reconcile
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.mechanic_primitives import DEFAULT_INTERACTIONS_PATH, load_verified_interactions
    from poe2_engine.pob_runtime import PoBWorker
    from poe2_engine.proxy_rotation import price_proxy_rotation
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
    from poe2_engine.sim import simulate_build_suite
    from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive, archive_path_for_budget

    cache_dir = run_dir / "cache"
    cache_dir.mkdir(parents=True)
    for name in CATALOGUE:
        if (CACHE_DIR / name).is_file():
            shutil.copyfile(CACHE_DIR / name, cache_dir / name)
    out: dict = {"stable": {}, "volatile": {"started": time.time(), "run_dir": str(run_dir)}}
    stable = out["stable"]

    # 1. Inputs
    preview = Path(os.environ["POE2_POB_ROOT"])
    index = Path(os.environ.get("POE2_GAME_INDEX") or ROOT / "build/game-index/game.sqlite")
    manifest = input_manifest.capture(
        mode="analysis", historical_reason="Phase A rehearsal on a stored fixture. The client is not revalidated here.",
        engine_root=ROOT, registry_path=DEFAULT_INTERACTIONS_PATH, preview_root=preview, game_index_db=index,
        catalogue_dir=cache_dir, workload={"boss_runs": BOSS_RUNS, "map_runs": MAP_RUNS, "qualification_stage": "contender"},
        seeds=(SIM_SEED,), captured_at=0.0)
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=1, default=str), encoding="utf-8")
    stable["manifest_id"] = manifest.get("id")
    stale = json.loads(json.dumps(manifest, default=str))
    stale["registry"]["sha256"] = "0" * 64
    stale["registry"]["rules"]["orb_of_storms_cast_trigger"] = {"status": "verified", "changed": True}
    stale["preview"]["commit"] = "0" * 40
    changes = input_manifest.compare(manifest, stale)
    stable["stale_input_detected"] = sorted({c["component"] for c in changes})
    try:
        input_manifest.require_current(manifest, stale)
        stable["stale_input"] = "ACCEPTED (defect)"
    except (input_manifest.StaleInputsError, input_manifest.ManifestError) as exc:
        stable["stale_input"] = "rejected: " + str(exc)[:160]
    replay = input_manifest.require_current(manifest, json.loads(json.dumps(manifest, default=str)), purpose="historical_replay")
    stable["matching_replay"] = {"changes": len(input_manifest.compare(manifest, json.loads(json.dumps(manifest, default=str)))),
                                 "label": {k: v for k, v in replay.items() if k != "changes"}}

    gd = load_game_data(cache_dir, auto_extract=False)
    gem = gd.find_gem("Lightning Arrow")
    cand = json.loads((FIX / "clean_candidate.json").read_text(encoding="utf-8"))
    xml = {"clean": (FIX / "clean.xml").read_bytes(), "invalid": (FIX / "bare.xml").read_bytes()}
    registry = load_verified_interactions()
    worker = PoBWorker()
    try:
        entries, alternatives = {}, {}
        for label, data in xml.items():
            # 2. Worker evaluation of the exact bytes, and what PoB changed on import
            ev = worker.evaluate_xml(data.decode("utf-8"))
            reopened = ac.reopen(worker, data)
            # 3. Paid rotation
            paid = evaluate_paid_boss_cycle(gem, [], ev.stats, ev.group_witnesses, gd)
            # 4. Simulation with every gated mechanics question recorded
            with official_credit.trace() as denials:
                suite = simulate_build_suite(ev, main_gem=gem, boss_runs=BOSS_RUNS, map_runs=MAP_RUNS, seed=SIM_SEED,
                                             playstyle="softcore")
            record = ac.record(data, variant="softcore", stage="endgame", effective_dps=ev.stats.effective_dps,
                               rotation=_clean(paid.__dict__ if hasattr(paid, "__dict__") else str(paid)), reopened=reopened)
            cls = gd.find_class(cand["class"])
            asc = gd.find_ascendancy(cls, cand["ascendancy"])
            entry = ArchiveEntry.from_dict({
                "archetype_key": f"{asc.name}::{gem.name}" + ("" if label == "clean" else "::invalid"),
                "behavior_cell": "0_0", "class_id": cls.id, "class_name": cls.name, "ascendancy_id": asc.id,
                "ascendancy_name": asc.name, "main_skill": gem.name, "supports": [], "spirit_gems": [],
                "main_nodes": cand["main_nodes"] if label == "clean" else [], "ascendancy_nodes": cand["ascendancy_nodes"] if label == "clean" else [],
                "attribute_choices": cand["attribute_choices"] if label == "clean" else {},
                "weapon_set1_nodes": cand["weapon_set1_nodes"], "weapon_set2_nodes": cand["weapon_set2_nodes"],
                "budget_tier": "endgame", "estimated_divines": cand["estimated_divines"],
                "pob_score": cand["pob_score"], "sim_combined": suite.combined_sim_score,
                "sim_bosser": suite.bosser_sim_score, "sim_mapper": suite.mapper_sim_score, "sim_tank": suite.tank_sim_score,
                "effective_dps": ev.stats.effective_dps, "total_ehp": ev.stats.total_ehp,
                "pinnacle_ttk": suite.pinnacle_boss.avg_ttk_seconds, "pinnacle_kill_rate": suite.pinnacle_boss.kill_rate,
                "maps_per_hour": suite.t15_map.maps_per_hour, "map_survival_rate": suite.t15_map.survival_rate,
                "mana_uptime": suite.pinnacle_boss.mana_uptime,
                "fitness": round(0.45 * cand["pob_score"] + 0.55 * suite.combined_sim_score, 4),
                "offense_profile": cand["offense_profile"], "defense_profile": cand["defense_profile"],
                "playstyle": "softcore", "character_level": cand["level"],
                # The import check is the verification here: a build PoB reopens with a problem is not verified.
                "verified": not reopened["problems"], "verification_violations": list(reopened["problems"]),
            })
            entries[label] = entry
            alternatives[label] = {
                "artifact": record.to_dict(), "reopened_problems": reopened["problems"],
                "effective_dps": ev.stats.effective_dps, "main_skill": ev.main_skill_name,
                "paid_rotation": _clean(paid.__dict__ if hasattr(paid, "__dict__") else str(paid)),
                "sim": {"seed": SIM_SEED, "boss_runs": suite.pinnacle_boss.runs, "map_runs": suite.t15_map.runs,
                        "combined": suite.combined_sim_score, "maps_per_hour": suite.t15_map.maps_per_hour,
                        "kill_rate": suite.pinnacle_boss.kill_rate},
                "fitness": entry.fitness, "verified": entry.verified,
                "mechanics_denials": [d.to_dict() for d in denials],
            }
        stable["alternatives"] = alternatives

        # 5. Save, reload and recovery
        path = archive_path_for_budget("endgame", cache_dir, one_button=False, playstyle="softcore")
        archive = MAPElitesArchive(path=path)
        archive.require_loaded()
        admitted = {label: list(archive.record(e)) for label, e in entries.items()}
        archive.save()
        reloaded = MAPElitesArchive(path=path)
        reloaded.require_loaded()
        kept = {k: e.to_dict() for k, e in reloaded.archetypes.items()}
        clean_key = entries["clean"].archetype_key
        stable["archive"] = {
            "admitted": admitted, "keys": sorted(kept),
            "round_trip_equal": kept.get(clean_key) == entries["clean"].to_dict(),
            "invalid_in_archive": entries["invalid"].archetype_key in kept,
            "content_digest": _sha(_without(json.loads(path.read_text(encoding="utf-8")), "updated_at")),
        }
        raw_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        out["volatile"]["archive_sha256"] = raw_sha
        damaged = run_dir / "damaged-copy.json"
        damaged.write_bytes(path.read_bytes()[: max(10, path.stat().st_size // 2)])
        broken = MAPElitesArchive(path=damaged)
        try:
            broken.require_loaded()
            stable["archive"]["damaged_copy"] = "LOADED (defect)"
        except ArchiveError as exc:
            stable["archive"]["damaged_copy"] = "blocked: " + type(exc).__name__
        stable["archive"]["original_untouched_by_damaged_copy"] = hashlib.sha256(path.read_bytes()).hexdigest() == raw_sha

        # 6. Qualification of both alternatives
        qualified, report = qualification.partition([(e.archetype_key, e) for e in entries.values()], role="softcore")
        stable["qualification"] = {"qualified": sorted(qualified), "summary": report.summary(), "exclusions": report.exclusions()}

        # 7. Independent workload on held-out seeds (not the simulation seed above)
        ev_clean = worker.evaluate_xml(xml["clean"].decode("utf-8"))
        cache = CertificationCache(path=run_dir / "certification-cache.json")
        cert = certify_build(ev_clean, gem, playstyle="softcore", stage="contender", clear_gem=gem, cache=cache)
        cache.save()
        again = certify_build(ev_clean, gem, playstyle="softcore", stage="contender", clear_gem=gem,
                              cache=CertificationCache(path=run_dir / "certification-cache.json"))
        stable["independent_workload"] = {
            **cert.to_dict(), "cached_equals_fresh": again.from_cache and again.to_dict() == cert.to_dict(),
            "release_certified": is_release_certified(cert, "softcore"),
        }

        # 8. Local export and reimport of the exported bytes
        if do_export:
            from poe2_engine import site_exporter
            import poe2_engine.loadout_catalog as lc
            import poe2_engine.wasm_packager as wp

            site_exporter.fetch_poe2_trade_leagues = lambda: ["Standard"]  # no network
            lc.enrich_loadouts = lambda *a, **k: 0  # no loadout search
            wp.build_wasm_bundles = lambda out_dir, cache_dir: {"ok": True}  # no browser bundle
            site = run_dir / "site"
            res = site_exporter.export_static_site(out_dir=site, cache_dir=cache_dir, enrich_pob=True, workers=1, loadout_depth=0)
            data_dir = site / "data"
            index_builds = json.loads((data_dir / "builds_index.json").read_text(encoding="utf-8")).get("builds", {})
            exported = {}
            for file in sorted((data_dir / "exports").glob("*.json")):
                payload = json.loads(file.read_text(encoding="utf-8"))
                stamps = {name: (row.get("artifact") or {}).get("id") for name, row in ac._export_rows(payload) if row.get("pobCode")}
                exported[file.stem] = {"artifacts": stamps, "reimport": ac.verify_export(payload, worker),
                                       "listed": file.stem in index_builds}
            qual_file = data_dir / "qualification.json"
            stable["export"] = {
                "ok": bool(res.get("ok")), "exported_builds": res.get("exported_builds"), "builds": exported,
                "invalid_variant_exported": any("invalid" in k for k in list(index_builds) + list(exported)),
                "qualification": json.loads(qual_file.read_text(encoding="utf-8")) if qual_file.is_file() else None,
            }
        else:
            stable["export"] = {"skipped": "--no-export"}
    finally:
        worker.close()

    # 9. Mechanics: one supported, one rejected, one unresolved case with their decisions
    from test_bell_forge_exclusions import BELL_ACTOR, FORGE_ACTOR, STRIKER, _bell

    cases = {}
    ok = price_proxy_rotation(_bell(per_cast_count=1), BELL_ACTOR, STRIKER, registry=registry)
    cases["supported: Ice Strike on Tempest Bell"] = {
        "rule": ok.rule_id, "active": ok.active, "bonus_dps": ok.bonus_dps,
        "reconciles": reconcile(ok.decisions, ok.bonus_dps).ok, "decisions": [d.to_dict() for d in ok.decisions]}
    no = price_proxy_rotation(_bell(per_cast_count=1), BELL_ACTOR, FORGE_ACTOR, registry=registry)
    cases["rejected: Molten Forge on Tempest Bell"] = {
        "rule": no.rule_id, "active": no.active, "bonus_dps": no.bonus_dps, "blocked_reason": no.blocked_reason,
        "decisions": [d.to_dict() for d in no.decisions]}
    three = price_proxy_rotation(_bell(per_cast_count=3), BELL_ACTOR, STRIKER, registry=registry)
    with official_credit.trace() as rows:
        blink = official_credit.allowed("blink_roll_availability", "map_move_speed", actor="Blink", amount=1.22)
    cases["unresolved: three-bell overlap and Blink travel"] = {
        "bells_priced": three.k_overlap, "bonus_equals_one_bell": three.bonus_dps == ok.bonus_dps,
        "blink_credit": blink, "decisions": [d.to_dict() for d in three.decisions if not d.allowed] + [d.to_dict() for d in rows]}
    stable["mechanics_cases"] = cases
    (run_dir / "denial-trace.json").write_text(json.dumps(_clean({
        "simulation": {k: v["mechanics_denials"] for k, v in stable["alternatives"].items()}, "cases": cases}), indent=1),
        encoding="utf-8")

    out["volatile"]["seconds"] = round(time.time() - out["volatile"]["started"], 1)
    out = _clean(out)
    out["stable_digest"] = _sha(out["stable"])
    (run_dir / "result.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
    return out


def diff(a, b, path=""):
    if type(a) is not type(b):
        return [f"{path}: type {type(a).__name__} vs {type(b).__name__}"]
    if isinstance(a, dict):
        return [d for k in sorted(set(a) | set(b)) for d in
                ([f"{path}/{k}: only in one run"] if (k in a) != (k in b) else diff(a[k], b[k], f"{path}/{k}"))]
    if isinstance(a, list):
        if len(a) != len(b):
            return [f"{path}: length {len(a)} vs {len(b)}"]
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in diff(x, y, f"{path}[{i}]")]
    return [] if a == b else [f"{path}: {a!r} vs {b!r}"]


def checks(result: dict) -> dict[str, bool]:
    s = result["stable"]
    exp = s["export"]
    out = {
        "stale input rejected": s["stale_input"].startswith("rejected") and s["stale_input_detected"] == ["preview", "registry"],
        "matching replay has no input change": s["matching_replay"]["changes"] == 0,
        "clean candidate reopens without problems": s["alternatives"]["clean"]["reopened_problems"] == [],
        "invalid variant flagged on import": bool(s["alternatives"]["invalid"]["reopened_problems"]),
        "archive round trip equal": s["archive"]["round_trip_equal"],
        "invalid variant not in archive": not s["archive"]["invalid_in_archive"],
        "damaged copy blocked and original untouched": s["archive"]["damaged_copy"].startswith("blocked")
        and s["archive"]["original_untouched_by_damaged_copy"],
        "only the clean candidate qualifies": len(s["qualification"]["qualified"]) == 1,
        "invalid variant excluded with a reason": bool(s["qualification"]["exclusions"]),
        "independent workload requested equals completed": s["independent_workload"]["map_runs_requested"]
        == s["independent_workload"]["map_runs_completed"] and s["independent_workload"]["boss_runs_requested"]
        == s["independent_workload"]["boss_runs_completed"],
        "cached equals fresh": s["independent_workload"]["cached_equals_fresh"],
        "promotion stage is not release certification": not s["independent_workload"]["release_certified"],
        "supported case earns and reconciles": s["mechanics_cases"]["supported: Ice Strike on Tempest Bell"]["bonus_dps"] > 0
        and s["mechanics_cases"]["supported: Ice Strike on Tempest Bell"]["reconciles"],
        "rejected case earns zero": s["mechanics_cases"]["rejected: Molten Forge on Tempest Bell"]["bonus_dps"] == 0,
        "unresolved case earns zero": s["mechanics_cases"]["unresolved: three-bell overlap and Blink travel"]["bells_priced"] == 1
        and not s["mechanics_cases"]["unresolved: three-bell overlap and Blink travel"]["blink_credit"],
    }
    if "skipped" not in exp:
        out["export ok"] = bool(exp["ok"])
        out["invalid variant not exported"] = not exp["invalid_variant_exported"]
        out["every exported code reimports as stamped"] = bool(exp["builds"]) and all(
            b["artifacts"] and not b["reimport"] for b in exp["builds"].values())
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--runs", type=int, default=2)
    ap.add_argument("--no-export", action="store_true")
    args = ap.parse_args()
    if args.out.exists() and any(args.out.iterdir()):
        ap.error(f"{args.out} is not empty. Use a fresh directory.")
    args.out.mkdir(parents=True, exist_ok=True)
    results = [one_run(args.out / f"run-{i + 1}", not args.no_export) for i in range(args.runs)]
    differences = [d for other in results[1:] for d in diff(results[0]["stable"], other["stable"])]
    verdicts = [checks(r) for r in results]
    summary = {
        "runs": len(results), "stable_digests": [r["stable_digest"] for r in results],
        "identical": not differences, "differences": differences[:200],
        "volatile_fields_excluded": ["started", "run_dir", "seconds",
                                     "archive_sha256 (the archive stores a wall-clock updated_at per entry; content without it is compared)"],
        "checks": verdicts[0], "all_checks_pass_in_every_run": all(all(v.values()) for v in verdicts),
        "seconds": [r["volatile"]["seconds"] for r in results],
    }
    (args.out / "comparison.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps(summary, indent=1))
    return 0 if summary["identical"] and summary["all_checks_pass_in_every_run"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
