"""Resume a fixed-budget, offline reprice without modifying the input archives.

Run from the engine checkout with POE2_POB_ROOT pointing to the chosen PoB.
Each output line is an independently committed result, keyed by input identity.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
LOW_MEMORY = 75


def canonical_id(entry):
    data = json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


def read_inputs(paths):
    rows = {}
    for path in paths:
        with path.open(encoding="utf-8-sig") as src:
            if path.suffix.lower() == ".jsonl":
                records = (json.loads(line) for line in src if line.strip())
            else:
                archive = json.load(src)
                records = ({"table": table, "key": key, "entry": entry}
                           for table in ("archetypes", "cells", "partner_elites")
                           for key, entry in archive.get(table, {}).items())
            for record in records:
                entry = record["entry"]
                identity = canonical_id(entry)
                if record.get("id", identity) != identity:
                    raise ValueError(f"Incorrect canonical id in {path} for {record.get('key')}")
                source = record.get("source", str(path.resolve()))
                table = record.get("table", "archetypes")
                key = record.get("key", entry.get("archetype_key", identity))
                origins = record.get("origins") or [[source, table, key]]
                if identity in rows:
                    existing = rows[identity]["origins"]
                    existing.extend(o for o in origins if o not in existing)
                else:
                    rows[identity] = dict(id=identity, entry=entry, source=source, table=table,
                                          key=key, origins=origins)
    if not rows:
        raise ValueError("No candidates found")
    return rows


def file_hash(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def tree_hash(root, extensions):
    hashes = {str(f.relative_to(root)): file_hash(f) for f in root.rglob("*")
              if f.suffix.lower() in extensions and f.is_file()}
    if not hashes:
        raise ValueError(f"No runtime inputs under {root}")
    return canonical_id(hashes)


def manifest(args):
    from poe2_engine.config import LUA_BRIDGE_PATH, POB_ROOT
    from poe2_engine.mechanic_primitives import default_game_sqlite_path
    from poe2_engine.sim import SIM_VERSION
    from poe2_engine.skill_geometry import default_game_index_path
    databases = {p.resolve() for p in (default_game_index_path(), default_game_sqlite_path())
                 if p and p.is_file()}
    if len(databases) != 1:
        raise ValueError("Set POE2_GAME_INDEX and POE2_GAME_INDEX_DB to the same extracted game.sqlite")
    game = databases.pop()
    os.environ["POE2_GAME_INDEX"] = os.environ["POE2_GAME_INDEX_DB"] = str(game)
    files = ("tree.json", "bases.json", "uniques.json", "gems.json", "constants.json",
             "beasts_spectres.json", "discovered_combos.json", "economy_Standard.json")
    return dict(schema=1, paired=getattr(args, 'paired', False), seed=args.seed, boss_runs=args.boss_runs, map_runs=args.map_runs,
                sim=SIM_VERSION, engine=tree_hash(ROOT / "src/poe2_engine", {".py", ".lua", ".json"}),
                script=file_hash(Path(__file__)), bridge=file_hash(LUA_BRIDGE_PATH),
                preview=tree_hash(POB_ROOT / "src", {".lua", ".json", ".zip"}),
                runtime=tree_hash(POB_ROOT / "runtime", {".dll", ".so", ".dylib", ".lua"}),
                game=file_hash(game), cache={n: file_hash(args.cache_dir / n)
                                            for n in files if (args.cache_dir / n).is_file()},
                inputs=[dict(path=str(p.resolve()), sha256=file_hash(p)) for p in args.input])


def atomic_write(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, allow_nan=False), encoding="utf-8")
    tmp.replace(path)


@contextmanager
def output_lock(folder):
    # OS locks are released even if the coordinator is interrupted.
    with (folder / ".writer").open("a+b") as f:
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def resume(folder, expected, rows, *, retry_errors=False):
    info, log = folder / "manifest.json", folder / "results.jsonl"
    if info.exists():
        previous = json.loads(info.read_bytes())
        if previous != expected:
            changed = sorted(k for k in set(previous) | set(expected) if previous.get(k) != expected.get(k))
            raise ValueError(f"Cannot mix replay inputs or settings ({changed}). Use a new --out.")
    elif log.exists():
        raise ValueError("Missing manifest for existing results")
    else:
        atomic_write(info, expected)
    done, counts = set(), Counter()
    if log.exists():
        with log.open("r+b") as src:
            while line := src.readline():
                if not line.endswith(b"\n"):
                    # An interrupted final write is uncommitted. Do not ignore any complete bad line.
                    src.seek(-len(line), os.SEEK_CUR)
                    src.truncate()
                    break
                record = json.loads(line)
                key, status = record["id"], record["status"]
                if key not in rows or key in done or status not in {"accepted", "rejected", "error"}:
                    raise ValueError(f"Unexpected result {key}")
                if status == "accepted" and not (
                    (record.get("entry") or {}).get("verified")
                    and record.get("xml_roundtrip_checked") and record.get("xml_roundtrip_ok")
                ):
                    raise ValueError(f"Unverified accepted result {key}")
                done.add(key)
                counts[status] += 1
    if retry_errors and counts["error"]:
        tmp = folder / "retry.tmp"
        with log.open("rb") as src, tmp.open("wb") as target:
            for line in src:
                record = json.loads(line)
                if record["status"] == "error":
                    done.remove(record["id"])
                else:
                    target.write(line)
            target.flush()
            os.fsync(target.fileno())
        tmp.replace(log)
        counts["error"] = 0
    return done, counts


def free_gb():
    if os.name == "nt":
        import ctypes
        buf = ctypes.create_string_buffer(64)
        ctypes.c_ulong.from_buffer(buf).value = 64
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(buf):
            raise OSError("Cannot query available RAM")
        return ctypes.c_ulonglong.from_buffer(buf, 16).value / 2**30
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        for line in meminfo.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 2**20
    return float("inf")


def init_worker(cache, settings):
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.economy import load_economy_snapshot
    from poe2_engine.pob_runtime import PoBWorker, apply_process_priority
    if not apply_process_priority("low"):
        raise RuntimeError("Could not lower worker priority")
    global _worker, _data, _economy, _settings
    _data = load_game_data(cache, auto_extract=False)
    _economy = load_economy_snapshot(cache_dir=cache, allow_network=False)
    _worker = PoBWorker()
    _settings = settings


def execute(row):
    from poe2_engine.archive_reprice import reprice_entry, Rejected
    start = time.monotonic()
    record = {k: v for k, v in row.items() if k != "entry"}
    record.update(entry=None, original_fitness=row["entry"].get("fitness"), **_settings)
    try:
        entry, checks = reprice_entry(_worker, _data, _economy, row["entry"],
                                      derived_one_button=row.get("table") == "derived", **_settings)
        record.update(status="accepted", reasons=[], entry=entry, **checks)
        json.dumps(record, allow_nan=False)
    except Rejected as exc:
        record.update(status="rejected", reasons=list(exc.args))
    except Exception as exc:
        record.update(status="error", entry=None, reasons=[f"{type(exc).__name__}: {exc}"])
    record["seconds"] = round(time.monotonic() - start, 3)
    return record


def _worker_cap(out_dir: Path, max_workers: int) -> int:
    """Read optional `WORKERS` control file to cap active in-flight tasks without tearing down the pool."""
    control = out_dir / "WORKERS"
    try:
        if control.is_file():
            raw = control.read_text(encoding="utf-8-sig").strip()
            if raw:
                return max(1, min(max_workers, int(raw)))
    except (OSError, ValueError):
        pass
    return max_workers


def run(args):
    rows = read_inputs(args.input)
    args.out.mkdir(exist_ok=True, parents=True)
    with output_lock(args.out):
        settings = dict(seed=args.seed, boss_runs=args.boss_runs, map_runs=args.map_runs)
        pin = manifest(args)
        if pin.get('paired'):
            settings['paired'] = True
        done, counts = resume(args.out, pin, rows, retry_errors=args.retry_errors)
        priority = set()
        for source in args.input:
            catalog = source.with_name("catalogue.json")
            if source.name == "entries.jsonl" and catalog.is_file():
                priority.update(i for ids in json.loads(catalog.read_bytes()).values() for i in ids)
        remaining = iter(rows[key] for key in sorted(rows, key=lambda uid: uid not in priority)
                         if key not in done)
        pending = set()
        dispatched = len(done)

        def progress():
            summary = dict(total=len(rows), completed=sum(counts.values()), workers=args.workers,
                           **{key: counts[key] for key in ("accepted", "rejected", "error")})
            atomic_write(args.out / "summary.json", summary)
            print(json.dumps(summary), flush=True)

        progress()
        with (args.out / "results.jsonl").open("ab") as log, ProcessPoolExecutor(
            max_workers=args.workers, initializer=init_worker, initargs=(args.cache_dir, settings),
        ) as pool:
            while dispatched < len(rows) or pending:
                paused = (args.out / "PAUSE").exists()
                cap = _worker_cap(args.out, args.workers)
                while not paused and dispatched < len(rows) and len(pending) < cap and free_gb() >= args.min_free_gb:
                    pending.add(pool.submit(execute, next(remaining)))
                    dispatched += 1
                if not pending:
                    if paused:
                        progress()
                        return LOW_MEMORY
                    if dispatched >= len(rows):
                        break
                    if getattr(args, "dynamic_throttle", True):
                        grace = max(0.0, float(getattr(args, "low_ram_grace_seconds", 30.0)))
                        poll = max(0.05, float(getattr(args, "low_ram_poll_seconds", 3.0)))
                        critical_gb = (
                            max(4.0, float(args.min_free_gb) - 4.0)
                            if float(args.min_free_gb) > 4.0
                            else float(args.min_free_gb) * 0.5
                        )
                        deadline = time.monotonic() + grace
                        recovered = False
                        while True:
                            if (args.out / "PAUSE").exists():
                                progress()
                                return LOW_MEMORY
                            avail = free_gb()
                            if avail >= args.min_free_gb:
                                recovered = True
                                break
                            if avail < critical_gb or time.monotonic() >= deadline:
                                break
                            remaining_wait = deadline - time.monotonic()
                            time.sleep(min(poll, max(0.0, remaining_wait)))
                        if recovered:
                            continue
                    # The workers themselves can hold the machine below the reserve.
                    # Exit the pool so a smaller resume can actually make progress.
                    progress()
                    print("RAM below reserve. Workers released on exit. Resume with fewer --workers.",
                          file=sys.stderr, flush=True)
                    return LOW_MEMORY
                ready, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in ready:
                    result = future.result()
                    log.write(json.dumps(result, ensure_ascii=False, allow_nan=False).encode() + b"\n")
                    log.flush()
                    os.fsync(log.fileno())
                    counts[result["status"]] += 1
                    if sum(counts.values()) % 10 == 0:
                        progress()
        progress()
        return int(bool(counts["error"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, action="append", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--paired", action="store_true", help="Also evaluate an isolated research scenario")
    parser.add_argument("--retry-errors", action="store_true", help="Retry only exceptions and unfinished work")
    parser.add_argument("--cache-dir", type=Path, default=ROOT / "data/cache")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--min-free-gb", type=float, default=10)
    parser.add_argument("--dynamic-throttle", action=argparse.BooleanOptionalAction, default=True,
                        help="Wait through transient low-RAM spikes before releasing the worker pool")
    parser.add_argument("--low-ram-grace-seconds", type=float, default=30.0,
                        help="Grace window (seconds) before exiting when RAM stays below --min-free-gb")
    parser.add_argument("--low-ram-poll-seconds", type=float, default=3.0,
                        help="Polling interval (seconds) during the low-RAM grace window")
    parser.add_argument("--seed", type=int, default=1701)
    parser.add_argument("--boss-runs", type=int, default=24)
    parser.add_argument("--map-runs", type=int, default=24)
    args = parser.parse_args()
    if min(args.workers, args.boss_runs, args.map_runs) < 1 or args.min_free_gb < 0:
        parser.error("Use positive workers and simulation budgets and a nonnegative memory reserve.")
    os.environ["PYTHONHASHSEED"] = "0"
    os.environ["POE2_WORKER_PRIORITY"] = "low"
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
