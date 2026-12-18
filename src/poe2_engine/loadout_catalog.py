"""Run independent, resumable per-variant loadout searches before publishing a catalog."""
from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
from pathlib import Path

from poe2_engine.config import LUA_BRIDGE_PATH, POB_ROOT
from poe2_engine.economy import EconomySnapshot
from poe2_engine.loadout_search import Context, search_loadouts
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.route_search import routes


def search_revision(cache_dir, economy, *, guide=False):
    """Include the resolved local PoB commit, not just its branch name."""
    try:
        rev = subprocess.check_output(["git", "-C", str(POB_ROOT), "rev-parse", "HEAD"],
                                      stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        rev = str(POB_ROOT).encode()
    h = hashlib.sha256(rev)
    common = ("mark_search", "rotation_optimizer", "verifier", "synergy", "sim",
                 "uniques", "combo_discovery", "data_extractor", "config", "trainer", "optimizer",
                 "pob_runtime", "skill_profiles", "economy", "scoring",
                 "rage", "rage_pricing", "rage_actions",
                 "melee_cadence", "melee_discovery", "herald_chains", "site_mechanics", "loadout_catalog")
    extra = (("site_exporter", "lifecycle_curve", "gear", "campaign_boss_benchmark") if guide else
             ("loadout_search", "route_search", "waystone_map_benchmark", "pob_optimizer"))
    for name in (*common, *extra):
        h.update(Path(__file__).with_name(name + ".py").read_bytes().replace(b"\r\n", b"\n"))
    for source in (LUA_BRIDGE_PATH, *(cache_dir / f"{n}.json" for n in
                                    ("gems", "uniques", "tree", "bases", "beasts_spectres", "constants"))):
        if source.exists():
            h.update(source.read_bytes())
    h.update(json.dumps(economy.unique_prices_divine, sort_keys=True).encode())
    if not guide:
        h.update(json.dumps(routes(), sort_keys=True).encode())
    return h.hexdigest()


def cache_key(revision, ctx, variant):
    payload = (revision, asdict(ctx), variant["pobCode"], variant["dps"])
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _checksum(result):
    return hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()


def _route_valid(report, value):
    if not report or report.get("mapsPerHour") != value:
        return False
    elapsed = report["elapsed"]
    return (0 <= report["deathless"] <= report["completed"] <= report["attempts"]
            and report["attempts"] > 0 and elapsed > 0 and 0 <= report["combat"] <= elapsed
            and len(report["batchRates"]) == 2
            # Elapsed time is rounded to milliseconds and throughput to 4 places.
            and abs(value * elapsed - 3600 * report["completed"]) <= .00051 * value + .000051 * elapsed
            and math.isclose(report["mappingDps"] * report["combat"], report["clearedHp"],
                             abs_tol=1 + .51 * report["combat"] + .001 * report["mappingDps"]))


def _valid(result, expected, hardcore=False):
    if result.get("status") != "tested":
        return result in ({"status": "unsupported socket layout"}, {"status": "baseline unavailable"})
    for mode in ("mapping", "boss"):
        pick = result.get(mode, {})
        if pick == {"status": "baseline unavailable"}:
            continue
        baseline, value = pick.get("baseline", 0), pick.get("value", 0)
        if not (math.isfinite(value) and 0 <= baseline <= value and 1 <= pick.get("trials", 0) <= result["attempted"]):
            return False
        if mode == "boss" and (baseline <= 0 or not math.isclose(baseline, expected, rel_tol=.001, abs_tol=1)):
            return False
        if mode == "mapping":
            base, winner = pick.get("baseRoute"), pick.get("route")
            if not _route_valid(base, baseline) or not _route_valid(winner, value):
                return False
            if pick.get("status") == "selected" and (
                winner["attempts"] != base["attempts"] or winner["completed"] < base["completed"]
                or hardcore and winner["deathless"] < winner["attempts"]
                or any(x <= y for x, y in zip(winner["batchRates"], base["batchRates"]))
            ):
                return False
        if pick.get("status") == "kept":
            if baseline != value or pick.get("changes") or pick.get("pobCode"):
                return False
        elif (pick.get("status") != "selected" or not pick.get("pobCode") or not pick.get("changes")
              or value <= baseline or not all(0 <= c.get("without", -1) < value for c in pick["changes"])):
            return False
        else:
            before = [pick["baseEhp"], *pick["baseMaxHits"]]
            after = [pick["ehp"], *pick["maxHits"]]
            # Allow for rounding to whole HP in the exported evidence.
            if len(before) != 4 or len(after) != 4 or any(
                new + 1 < old * (1 if hardcore else .95) for old, new in zip(before, after)
            ):
                return False
    return True


def _cached(dest, digest, expected, hardcore=False):
    try:
        rec = json.loads(dest.read_bytes())
        result = rec["result"]
        if rec["key"] == digest and rec["checksum"] == _checksum(result) and _valid(result, expected, hardcore):
            return result
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


_worker = None
_data = None
_econ = None


def _start(directory, prices):
    from poe2_engine.trainer import _get_worker_game_data
    global _data, _econ
    _data = _get_worker_game_data(directory)
    _econ = EconomySnapshot.from_dict(prices)


def _run(ctx, code, dps):
    global _worker
    for attempt in range(2):
        if _worker is None:
            _worker = PoBWorker()
        result = search_loadouts(_worker, _data, _econ, ctx, code, dps)
        if result["status"] != "source import failed":
            return result
        _worker.close()
        _worker = None
    raise RuntimeError(f"Unable to import source for {ctx.main} after retry")


def enrich_loadouts(builds, exports, cache_dir, economy, workers, enrich_pob, progress_cb=None, depth=1):
    """Attach the winning import codes to full guides only. Never change the common build in-place."""
    directory = cache_dir / "loadout_search"
    directory.mkdir(exist_ok=True, parents=True)
    revision = search_revision(cache_dir, economy)
    pending = {}
    for bid, row in builds.items():
        variants = exports[bid]["variants"]
        for key in ("softcore", "hardcore", "balanced"):
            variant = variants[key]
            ctx = Context(row["mainSkill"], len(variant["skillGroups"]), row["weaponType"],
                          row["offenseProfile"], row["defenseProfile"], float(variant["divines"]),
                          bool(row["oneButton"]), hardcore=key == "hardcore", depth=depth)
            digest = cache_key(revision, ctx, variant)
            dest = directory / (digest + ".json")
            if dest.is_file():
                result = _cached(dest, digest, variant["dps"], ctx.hardcore)
                if result:
                    variant["loadouts"] = result
                    continue
            pending.setdefault(digest, (ctx, []))[1].append((bid, key, variant))
    if pending and not enrich_pob:
        raise RuntimeError(f"Loadout cache is missing {len(pending)} results. Run export-site with PoB enrichment.")
    if pending:
        size = min(len(pending), workers or min(22, max(1, (os.cpu_count() or 8) - 4)))
        with ProcessPoolExecutor(max_workers=size, initializer=_start,
                                 initargs=(str(cache_dir), economy.to_dict())) as pool:
            jobs = {}
            for digest, (ctx, refs) in pending.items():
                v = refs[0][2]
                jobs[pool.submit(_run, ctx, v["pobCode"], v["dps"])] = digest
            errors = []
            for n, future in enumerate(as_completed(jobs), 1):
                digest = jobs[future]
                refs = pending[digest][1]
                bid, key, _ = refs[0]
                try:
                    result = future.result()
                    if not _valid(result, refs[0][2]["dps"], pending[digest][0].hardcore):
                        raise ValueError("Invalid loadout comparison")
                except Exception as exc:
                    errors.append(f"{bid}/{key} {exc}")
                    if progress_cb:
                        progress_cb(n, len(jobs), errors[-1])
                    continue
                dest = directory / (digest + ".json")
                tmp = dest.with_suffix(f".{os.getpid()}.tmp")
                record = {"key": digest, "checksum": _checksum(result), "result": result}
                tmp.write_text(json.dumps(record, separators=(",", ":")), encoding="utf-8")
                tmp.replace(dest)
                for _, _, variant in refs:
                    variant["loadouts"] = result
                if progress_cb:
                    progress_cb(n, len(jobs), f"{bid}/{key} · {result['status']}")
            if errors:
                raise RuntimeError(f"{len(errors)} loadout searches failed. " + " / ".join(errors[:4]))
    for bid, exp in exports.items():
        variants = exp["variants"]
        row = builds[bid]
        for key, summary in row["variantsSummary"].items():
            plans = variants[key].get("loadouts", {})
            selected = {
                mode: {**{k: plans[mode][k] for k in ("baseline", "value", "status")},
                       **({"metric": "mapsPerHour"} if mode == "mapping" else {}),
                       "changes": [{"to": c["to"]} for c in plans[mode]["changes"]]}
                for mode in ("boss", "mapping") if plans.get(mode, {}).get("status") == "selected"
            }
            if selected:
                summary["loadouts"] = selected
                if key == "softcore":
                    row["loadouts"] = selected
    return len(pending)
