"""Run only from the prepared copy. Use --until-stopped for repeated one-hour blocks."""
import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing, contextmanager
import ctypes
import hashlib
import itertools
import json
import shutil
import os
from pathlib import Path
import subprocess
import sys
import time

from snapshot_archive import snapshot

ROOT = Path(__file__).resolve().parents[1]
LANES = (("endgame", "softcore", False, 8), ("endgame", "hardcore", False, 6),
         ("endgame_ssf", "softcore", False, 4), ("endgame", "softcore", True, 2))


def allocation(mode):
    """Keep the original playstyle proportions in each independent search."""
    if mode not in ("official", "split", "experimental"):
        raise ValueError("Invalid search allocation")
    for budget, playstyle, single, workers in LANES:
        for experimental in ((False, True) if mode == "split" else (mode == "experimental",)):
            yield budget, playstyle, single, workers // 2 if mode == "split" else workers, experimental


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def fingerprint(root):
    """Include dirty engine code, Lua, Preview runtime, immutable inputs and replay queues."""
    h = hashlib.sha256()
    for folder in ("src", "lua", "scripts", "preview", "data/cache", "build/game-index"):
        for path in sorted((root / folder).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                h.update(path.relative_to(root).as_posix().encode())
                h.update(digest(path).encode())
    for lane in sorted((root / "lanes").iterdir()):
        h.update(lane.name.encode())
        h.update(digest(lane / "candidates.jsonl").encode())
        if (lane / "initial.json").exists():
            h.update(digest(lane / "initial.json").encode())
        if (lane / "baseline.json").exists():
            h.update(digest(lane / "baseline.json").encode())
        for src in (root / "data/cache").glob("*.json"):
            if digest(lane / "cache" / src.name) != digest(src):
                raise ValueError(f"Changed lane input: {lane.name}/{src.name}")
    return h.hexdigest()


def check(root):
    meta = json.loads((root / "campaign.json").read_bytes())
    if meta["python"] != sys.version or meta["inputs"] != fingerprint(root):
        raise ValueError("Frozen environment or input changed. Prepare a new campaign.")
    expected = set(allocation(meta.get("allocation", "official")))
    actual = {(lane["budget"], lane["playstyle"], lane["one_button"], lane["workers"], lane.get("experimental_search", False))
              for lane in meta["lanes"].values()}
    if (expected != actual or len(meta["lanes"]) != len(expected)
            or set(meta["lanes"]) != {p.name for p in (root / "lanes").iterdir()}):
        raise ValueError("Invalid lane layout")
    return meta


@contextmanager
def lock(path):
    with path.open("a+b") as f:
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def free_gb():
    if os.name != "nt":
        return float("inf")
    buf = ctypes.create_string_buffer(64)
    ctypes.c_ulong.from_buffer(buf).value = 64
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(buf):
        raise OSError("Cannot query available RAM")
    return ctypes.c_ulonglong.from_buffer(buf, 16).value / 2**30


def low_priority():
    from poe2_engine.pob_runtime import apply_process_priority
    if not apply_process_priority("low"):
        raise RuntimeError("Unable to set low priority")
    if os.name == "nt":
        k = ctypes.windll.kernel32
        k.GetCurrentProcess.restype = ctypes.c_void_p
        k.GetPriorityClass.argtypes = [ctypes.c_void_p]
        if k.GetPriorityClass(k.GetCurrentProcess()) != 0x40:
            raise RuntimeError("Worker is not running at Low priority")


def probe(i):
    low_priority()
    from poe2_engine.pob_runtime import PoBWorker
    with closing(PoBWorker()) as worker:
        result = worker.evaluate_spec(dict(classId=2, ascendancyId=0, level=90, nodes=[],
                                           mainSocketGroup=1, skills=[dict(gems=[dict(name="Comet", level=15)])]))
        if not result.ok or result.stats.effective_dps <= 0:
            raise RuntimeError(f"Probe {i}: {result.error}")
        return os.getpid(), result.stats.effective_dps, free_gb()


def smoke(count):
    # Startup alone used ~0.63 GiB per worker. Live lanes reserve more for search.
    if free_gb() < count + 5:
        raise RuntimeError("Insufficient headroom for simultaneous Preview smoke")
    with ProcessPoolExecutor(max_workers=count) as pool:
        results = list(pool.map(probe, range(count)))
    if len({p for p, _, _ in results}) != count or len({d for _, d, _ in results}) != 1:
        raise RuntimeError(f"Unexpected worker count or inconsistent results: {results}")
    print(f"{count} low priority Preview workers, Comet DPS {results[0][1]}, "
          f"minimum observed free RAM {min(x[2] for x in results):.1f} GiB")


class Deadline:
    def __init__(self, end):
        self.end = end

    def is_set(self):
        return time.time() >= self.end or (ROOT / "STOP").exists() or free_gb() < 4


def log(event, **details):
    print(json.dumps(dict(event=event, timestamp=time.time(), **details)), flush=True)


def launch_limit(requested, free):
    """Reserve room for other applications and budget 2 GiB per trainer."""
    if free >= 6 + 2 * requested:
        return requested
    return max(0, int((free - 6) // 2))


def seed_lane(lane, path, info):
    """Copy the verified starting archive only once. Never reset a resumed lane."""
    if not info.get("repriced") or path.exists():
        return
    initial = lane / "initial.json"
    temp = path.with_suffix(".seed.tmp")
    shutil.copyfile(initial, temp)
    if digest(temp) != info["source_sha256"]:
        raise ValueError("Starting archive checksum mismatch")
    temp.replace(path)


def run_lane(name, info, start, end, iterations, cap=None):
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.economy import load_economy_snapshot
    from poe2_engine.trainer import MAPElitesArchive, train_on_simulator
    from refresh_candidates import run_refresh_slice
    lane = ROOT / "lanes" / name
    cache = lane / "cache"
    path = cache / (name.removeprefix("experimental_") + ".json")
    hybrid = lane / "hybrid.started"
    workers = info["workers"] if cap is None else cap
    if not 1 <= workers <= info["workers"]:
        raise ValueError("Invalid worker count")
    seed_lane(lane, path, info)
    if path.exists():
        previous = json.loads(path.read_bytes())
        if MAPElitesArchive(path=path).total_episodes != previous["total_episodes"]:
            raise ValueError("Unreadable archive")
    shadow = None
    if info.get("baseline_sha256"):
        baseline = lane / "baseline" / path.name
        baseline.parent.mkdir(exist_ok=True)
        if not baseline.exists():
            if digest(lane / "baseline.json") != info["baseline_sha256"]:
                raise ValueError("Incorrect baseline seed")
            shutil.copyfile(lane / "baseline.json", baseline)
        shadow = MAPElitesArchive(path=baseline)
        if shadow.experimental_search or not shadow.total_episodes:
            raise ValueError("Invalid baseline archive")
    gd = load_game_data(cache, auto_extract=False)
    if not info.get("repriced") and not hybrid.exists() and time.time() < start + 3600:
        log("replay", **run_refresh_slice(
            lane / "candidates.jsonl", cache, info["budget"], info["playstyle"],
            info["one_button"], workers, start + 3600, cancel_event=Deadline(start + 3600),
            tree_iterations=iterations, game_data=gd))
        if end - time.time() <= 90:
            return
    if workers < info["workers"]:
        # Only constrained lanes turn over at the hour. Give them another
        # chance to fill their allocation after foreground workloads finish.
        elapsed = time.time() - start
        end = min(end, start + (int((elapsed + 90) // 3600) + 1) * 3600)
    deadline = Deadline(end)
    if deadline.is_set():
        return
    hybrid.touch()
    economy = load_economy_snapshot(cache_dir=cache, allow_network=False)

    def report(i, total, entry, cell, improved, archive):
        if shadow is not None:
            shadow.record(entry)
        if i == 1 or i % 5 == 0:
            archive.save()
            if shadow is not None:
                shadow.save()
            log("progress", episodes=archive.total_episodes, archetypes=len(archive.archetypes))

    while not deadline.is_set():
        result = train_on_simulator(
            gd, economy, episodes=10000, workers=workers, top_n=0, tree_iterations=iterations,
            budget_name=info["budget"], playstyle=info["playstyle"], one_button=info["one_button"],
            all_skills=True, search_policy="hybrid", reset_archive=False, cache_dir=cache,
            archive_path=path, experience_path=cache / "sim_experience.jsonl", out_dir=lane / "output",
            experimental_search=info.get("experimental_search", False),
            cancel_event=deadline, episode_cb=report)
        if shadow is not None:
            shadow.save()
        log("saved", completed=result.episodes_run)
        if not result.episodes_run:
            break


def state(root, meta, resume, until_stopped=False):
    path = root / "state.json"
    revision = digest(root / "campaign.json")
    if (root / "STOP").exists():
        raise ValueError("STOP present")
    if resume:
        data = json.loads(path.read_bytes())
        if data["revision"] != revision or (data["end"] is not None and data["end"] <= time.time()):
            raise ValueError("Expired or mismatched campaign")
        return data
    if path.exists() or any((root / "lanes").glob("*/cache/map_elites*.json")):
        raise FileExistsError("Use --resume or prepare a fresh destination")
    start = time.time()
    data = dict(start=start, end=None if until_stopped else start + meta["hours"] * 3600, revision=revision)
    with path.open("x") as f:
        json.dump(data, f)
    return data


def supervise(meta, session):
    processes = {}
    retries = {name: 0 for name in meta["lanes"]}
    end = session["end"]
    try:
        hours = itertools.count(1) if end is None else range(1, meta["hours"] + 1)
        for hour in hours:
            until = session["start"] + hour * 3600
            if time.time() >= until:
                continue
            while time.time() < until and not (ROOT / "STOP").exists():
                for name, lane in meta["lanes"].items():
                    if name in processes:
                        if processes[name].poll() is None:
                            continue
                        if processes[name].returncode:
                            retries[name] += 1
                        if retries[name] > 3:
                            raise RuntimeError(f"Repeated exits in {name}, inspect its log")
                        del processes[name]
                    cap = launch_limit(lane["workers"], free_gb())
                    if time.time() >= (end or until) - 90 or not cap or (ROOT / "STOP").exists():
                        continue
                    log("launch", lane=name, workers=cap)
                    with (ROOT / "lanes" / name / "progress.log").open("ab") as out:
                        processes[name] = subprocess.Popen(
                            [sys.executable, "-u", __file__, "--lane", name, "--cap", str(cap),
                             "--block-end", str(end or until)],
                            stdout=out, stderr=subprocess.STDOUT,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    time.sleep(5)
                time.sleep(min(10, max(0, until - time.time())))
            stopped = (ROOT / "STOP").exists()
            if stopped or end is None or hour == meta["hours"]:
                for proc in processes.values():
                    proc.wait()
            target = ROOT / "checkpoints" / ("stopped-" + str(int(time.time())) if stopped else f"hour-{hour:02d}")
            failures = []
            for name in meta["lanes"]:
                file = ROOT / "lanes" / name / "cache" / (name.removeprefix("experimental_") + ".json")
                try:
                    log("snapshot", hour=hour, **snapshot(file, target / name, session["revision"]))
                    if meta["lanes"][name].get("baseline_sha256"):
                        baseline = file.parent.parent / "baseline" / file.name
                        log("baseline_snapshot", hour=hour, **snapshot(
                            baseline, target / file.stem, session["revision"]))
                    if end is None:
                        for audit in file.parent.glob("*.discovery.jsonl"):
                            shutil.copyfile(audit, target / name / audit.name)
                except (ValueError, OSError) as exc:
                    log("snapshot_error", lane=name, error=str(exc))
                    failures.append(name)
            if not stopped and end is not None and hour == meta["hours"] and failures:
                raise RuntimeError(f"Missing final snapshots: {failures}")
            if stopped:
                return
    except BaseException:
        (ROOT / "STOP").touch()
        raise
    finally:
        for proc in processes.values():
            proc.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    for action in ("check", "smoke", "start", "resume"):
        group.add_argument("--" + action, action="store_true")
    group.add_argument("--lane", help=argparse.SUPPRESS)
    parser.add_argument("--cap", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--block-end", type=float, help=argparse.SUPPRESS)
    parser.add_argument("--until-stopped", action="store_true", help="Repeat one-hour blocks until STOP")
    args = parser.parse_args()
    if args.until_stopped and not args.start:
        parser.error("--until-stopped requires --start")
    if not (ROOT / "campaign.json").is_file():
        parser.error("Use the copy under your prepared campaign directory")
    index = str(ROOT / "build/game-index/game.sqlite")
    os.environ.update(POE2_WORKER_PRIORITY="low", POE2_POB_ROOT=str(ROOT / "preview"),
                      POE2_GAME_INDEX=index, POE2_GAME_INDEX_DB=index,
                      PYTHONPATH=str(ROOT / "src") + os.pathsep + str(ROOT / "scripts"), PYTHONHASHSEED="0")
    sys.path.insert(0, str(ROOT / "src"))
    os.chdir(ROOT)
    if args.lane:
        meta = json.loads((ROOT / "campaign.json").read_bytes())
        info = meta["lanes"][args.lane]
        low_priority()
        with lock(ROOT / "lanes" / args.lane / "writer.lock"):
            session = state(ROOT, meta, True)
            run_lane(args.lane, info, session["start"], session["end"] or args.block_end, meta["iterations"], args.cap)
        return
    with lock(ROOT / "supervisor.lock"):
        meta = check(ROOT)
        low_priority()
        print(json.dumps(meta, indent=2))
        if args.smoke:
            smoke(sum(l["workers"] for l in meta["lanes"].values()))
        elif args.start or args.resume:
            supervise(meta, state(ROOT, meta, args.resume, args.until_stopped))


if __name__ == "__main__":
    main()
