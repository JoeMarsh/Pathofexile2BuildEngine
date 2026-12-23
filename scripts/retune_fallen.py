"""Tune the builds that a rescoring took points from, and add the better versions to the rescored archives.

A rules change leaves saved builds with links and passives that were chosen for the old rules. Training tunes only builds
close to the best of their list, so a fallen build would wait for a lucky new try. Run this between rescoring and the next run:

    python scripts/retune_fallen.py --before OLD_ARCHIVES --archives RESCORED --out TUNED --workers 12

It plays the fights of the rescoring (same seed and number), so old and new versions compare directly. An interrupted pass goes
on from its log. Exit code 75 means that memory ran short: start it again.
"""
import argparse
import hashlib
import json
import shutil
import sys
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

import reprice_archives  # noqa: E402

LOW_MEMORY = 75


def fallen(before: list[Path], archives: Path, drop: float, floor: float) -> list[dict]:
    """Official builds with an exact loadout that scored `floor` in one of the older archives and lost `drop` points since,
    the strongest first."""
    rows = []
    for path in sorted(archives.glob("map_elites*.json")):
        was = [json.loads((b / path.name).read_text(encoding="utf8"))["archetypes"] for b in before if (b / path.name).is_file()]
        for key, entry in json.loads(path.read_text(encoding="utf8"))["archetypes"].items():
            score = max((float(a.get(key, {}).get("fitness") or 0.0) for a in was), default=0.0)
            if score >= floor and score - entry["fitness"] >= drop and entry.get("priced_spec") and not entry.get("experimental_rules"):
                rows.append(dict(lane=path.name, key=key, before=score, now=entry["fitness"], entry=entry))
    return sorted(rows, key=lambda r: (-r["before"], r["lane"], r["key"]))


def tune(row: dict, seconds: float) -> dict:
    from poe2_engine.tune_search import tune_entry

    record = {k: row[k] for k in ("lane", "key", "before", "now")}
    fights = {k: reprice_archives._settings[k] for k in ("seed", "boss_runs", "map_runs")}
    try:
        entry, info = tune_entry(reprice_archives._worker, reprice_archives._data, reprice_archives._economy, row["entry"],
                                 seconds=seconds, supports_first=True, **fights)
        steps = [s for r in info["rounds"] if r.get("status") == "kept" for s in r["steps"]]
        return dict(record, status="ok", after=entry["fitness"], steps=steps, entry=entry)
    except Exception as error:
        return dict(record, status="error", reason=f"{type(error).__name__}: {error}"[:300])


def apply(archives: Path, out: Path, results: list[dict]) -> dict:
    """Copy the archives, record the tuned versions and renew the checksums that the next run asks for."""
    from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive

    shutil.copytree(archives, out)
    report = json.loads((out / "repriced.json").read_text(encoding="utf8"))
    better = [r for r in results if r["status"] == "ok" and r["after"] > r["now"]]
    for name in sorted({r["lane"] for r in better}):
        archive = MAPElitesArchive(out / name)
        archive.require_loaded()
        for r in better:
            if r["lane"] == name:
                archive.record(ArchiveEntry.from_dict(r["entry"]))
        archive.save()
        (out / (name + ".bak")).unlink(missing_ok=True)
        report["archives"][name].update(sha256=hashlib.sha256((out / name).read_bytes()).hexdigest(), episodes=archive.total_episodes,
                                        archetypes=len(archive.archetypes), cells=len(archive.cells))
    report["retuned"] = dict(tried=len(results), better=len(better), errors=sum(r["status"] == "error" for r in results))
    (out / "repriced.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    return report["retuned"]


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--before", type=Path, action="append", required=True, help="Archives with the scores of older rules")
    cli.add_argument("--archives", type=Path, required=True, help="The same builds rescored, with repriced.json")
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--cache-dir", type=Path, default=ROOT / "data/cache")
    cli.add_argument("--workers", type=int, default=4)
    cli.add_argument("--seconds", type=float, default=110.0, help="Time for each build")
    cli.add_argument("--drop", type=float, default=3.0)
    cli.add_argument("--floor", type=float, default=45.0, help="Lowest score before the change")
    cli.add_argument("--min-free-gb", type=float, default=4.0)
    args = cli.parse_args()
    archives, out, cache = (p.resolve() for p in (args.archives, args.out, args.cache_dir))
    if out.exists():
        cli.error(f"{out} exists")
    replay = json.loads((archives / "repriced.json").read_text(encoding="utf8"))["replay"]
    settings = {k: replay[k] for k in ("seed", "boss_runs", "map_runs")}
    log = out.with_name(out.name + ".retune.jsonl")
    done = [json.loads(line) for line in log.open(encoding="utf8")] if log.exists() else []
    known = {(r["lane"], r["key"], r["now"]) for r in done}
    rows = [r for r in fallen(args.before, archives, args.drop, args.floor) if (r["lane"], r["key"], r["now"]) not in known]
    print(f"{len(rows)} fallen builds to tune, {len(done)} done", flush=True)
    if rows:
        with log.open("a", encoding="utf8", newline="\n") as sink, ProcessPoolExecutor(
                args.workers, initializer=reprice_archives.init_worker, initargs=(cache, settings)) as pool:
            queue, pending = iter(rows), set()
            left = len(rows)
            while left or pending:
                while left and len(pending) < args.workers and reprice_archives.free_gb() >= args.min_free_gb:
                    pending.add(pool.submit(tune, next(queue), args.seconds))
                    left -= 1
                if not pending:
                    print("Memory is low", flush=True)
                    return LOW_MEMORY
                ready, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in ready:
                    r = future.result()
                    done.append(r)
                    sink.write(json.dumps(r, ensure_ascii=False) + "\n")
                    sink.flush()
                    print(r["lane"], r["key"], round(r["before"], 1), round(r["now"], 1), "->", round(r.get("after", 0.0), 1),
                          r.get("steps") or r.get("reason", ""), flush=True)
    print(json.dumps(apply(archives, out, done)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
