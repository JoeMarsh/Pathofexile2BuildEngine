"""Run only from the prepared copy. Use --until-stopped for repeated one-hour blocks."""
import argparse
from collections import Counter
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
# Budget, playstyle, one button, workers. Launched in this order. Cheap budgets get their own small search, or a
# build that is only good on cheap gear would never be found by stripping an expensive one. Even counts, so "split"
# still uses every worker.
LANES = (("endgame", "softcore", False, 6), ("endgame", "hardcore", False, 6),
         ("endgame_ssf", "softcore", False, 2), ("endgame", "softcore", True, 2),
         ("mid_game", "softcore", False, 2), ("league_start", "softcore", False, 2))


def allocation(mode):
    """Keep the original playstyle proportions in each independent search.

    Two "half" campaigns fit side by side and compare two search policies in the same hours: five equal lanes of two
    workers. A lane of one worker would run without the pool that survives a crash, so the middle budget waits."""
    if mode not in ("official", "half", "split", "experimental"):
        raise ValueError("Invalid search allocation")
    for budget, playstyle, single, workers in LANES:
        if mode == "half":
            if budget == "mid_game":
                continue
            workers = 2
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
    if (root / "hints-initial.json").exists():
        h.update(digest(root / "hints-initial.json").encode())
    for lane in sorted((root / "lanes").iterdir()):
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
    """Free RAM, or what Windows can still promise to programs if that is less."""
    if os.name != "nt":
        return float("inf")
    buf = ctypes.create_string_buffer(64)
    ctypes.c_ulong.from_buffer(buf).value = 64
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(buf):
        raise OSError("Cannot query available RAM")
    return min(ctypes.c_ulonglong.from_buffer(buf, at).value for at in (16, 32)) / 2**30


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


# A try takes one to two minutes. Stop handing out work this long before the end, so a session finishes what it started.
DRAIN_SECONDS = 150
# Past winners each worker rebuilds first, about one hour of work. The rest wait as starting points for new tries.
REPLAY_PER_WORKER = 30
# A lane that ran this long was healthy, so its next crash is the first of a new series.
HEALTHY_SECONDS = 900


CLOSE_GB, DROP_GB = 5., 3.
# Each later lane gives way this much sooner, so a squeeze ends one lane at a time and not the whole campaign.
STEP_GB = .75


# Exit code of a lane that ends at the supervisor's request, to come back with more workers.
REGROW, REGROW_SECONDS = 3, 300


class Deadline:
    def __init__(self, end, rank=0, regrow=None):
        self.end, self.margin, self.regrow = end, rank * STEP_GB, regrow

    def growing(self):
        return self.regrow is not None and self.regrow.exists()

    def closing(self):
        """Finish running tries, start no new ones."""
        return (self.is_set() or time.time() >= self.end - DRAIN_SECONDS or free_gb() < CLOSE_GB + self.margin
                or self.growing())

    def is_set(self):
        """Drop everything now."""
        return time.time() >= self.end or (ROOT / "STOP").exists() or free_gb() < DROP_GB + self.margin


def log(event, **details):
    print(json.dumps(dict(event=event, timestamp=time.time(), **details)), flush=True)


WORKER_GB = 1.25
WARM_SECONDS = 60


def launch_limit(requested, free, rank=0):
    """Reserve room for other applications. A trainer peaks near 1 GB.

    A lane with one worker runs inside its own process and cannot give way in the middle of a try, so none starts.
    """
    fits = min(requested, int((free - CLOSE_GB - 2 - rank * STEP_GB) // WORKER_GB))
    return fits if fits >= 2 else 0


class Headroom:
    """How many workers may run beside the other programs on this computer.

    A new lane needs about a minute to take its memory, so its budget stays reserved until then. When a lane gives way
    to another program, nothing starts for three minutes and only as many workers run as were left. Every five calm
    minutes add four. That settles at a number which survives the other program's peaks, because a try lasts up to two
    minutes and is lost when its lane has to go.
    """
    HOLD, CALM, STEP, LEAST = 180, 300, 4, 4

    def __init__(self, total):
        self.total = self.ceiling = total
        self.started, self.until, self.calm = {}, 0, time.time()

    def launched(self, lane, workers):
        self.started[lane] = (time.time(), workers)

    def yielded(self, left):
        """A lane had to go and this many workers are left. Returns the seconds to wait."""
        now = time.time()
        self.ceiling = min(self.ceiling, max(self.LEAST, left))
        if now >= self.until:  # else the same squeeze
            self.until = self.calm = now + self.HOLD
        return self.until - now

    def share(self, workers):
        """A lane's part of the current ceiling. Two at least, because the lanes take turns below that."""
        if time.time() - self.calm >= self.CALM:
            self.ceiling, self.calm = min(self.total, self.ceiling + self.STEP), time.time()
        return min(workers, max(2, workers * self.ceiling // self.total))

    def limit(self, workers, rank, running):
        requested = self.share(workers)
        if time.time() < self.until:
            return 0
        return launch_limit(min(requested, self.ceiling - running), self.unclaimed(), rank)

    def unclaimed(self):
        warming = sum(n for at, n in self.started.values() if time.time() - at < WARM_SECONDS)
        return free_gb() - warming * WORKER_GB

    def can_grow(self, more, rank, running):
        """Room for this many more workers and one to spare, so no lane restarts for memory that is about to go."""
        return (time.time() >= self.until and self.ceiling - running >= more
                and launch_limit(more + 1, self.unclaimed(), rank) > more)


def archive_file(root, name):
    return root / "lanes" / name / "run" / "cache" / (name.removeprefix("experimental_") + ".json")


def baseline_file(root, name):
    path = archive_file(root, name)
    return path.parents[1] / "baseline" / path.name


def copy_seed(source, path, checksum, run=None):
    """Copy a starting archive once and hand it to the lane's run. Its entries keep the identity they were scored under."""
    data = source.read_bytes()
    if hashlib.sha256(data).hexdigest() != checksum:
        raise ValueError("Starting archive checksum mismatch")
    if run is not None:
        data = json.dumps(dict(json.loads(data), inputs=run.identity())).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".seed.tmp")
    temp.write_bytes(data)
    temp.replace(path)


def seed_lane(lane, path, info, run=None):
    """Copy the verified starting archive only once. Never reset a resumed lane."""
    if info.get("repriced") and not path.exists():
        copy_seed(lane / "initial.json", path, info["source_sha256"], run)


def open_run(root, name, meta):
    """Create or resume the pinned run that owns everything a lane writes. A changed input is refused."""
    from poe2_engine.run_context import RunContext
    lane, info = root / "lanes" / name, meta["lanes"][name]
    known = [f for f in ("discovered_combos.json", "discovered_mechanisms_v2.json") if (lane / "cache" / f).is_file()]
    if meta.get("steam"):
        source = dict(mode="production", steam=meta["steam"])
    else:
        source = dict(historical_reason="campaign prepared without validating the installed client")
    return RunContext.open(
        lane / "run", catalogue_source=lane / "cache", market_file="economy_Standard.json", discovery_files=known,
        engine_root=root, preview_root=root / "preview", game_index_db=root / "build/game-index/game.sqlite",
        workload=dict(campaign=digest(root / "campaign.json"), lane=name, **info,
                      candidates_sha256=digest(lane / "candidates.jsonl"),
                      discoveries={f: digest(lane / "cache" / f) for f in known}), **source)


def pin_lanes(root, meta):
    """Pin or recheck every lane before any of them starts, so a stale input is reported at once."""
    for name in meta["lanes"]:
        run = open_run(root, name, meta)
        log("pinned", lane=name, run=run.run_id, manifest=run.manifest_id, inputs=run.label)


def run_lane(name, info, start, end, iterations, cap=None, run=None, rank=0):
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.economy import load_economy_snapshot
    from poe2_engine.trainer import MAPElitesArchive, train_on_simulator
    from refresh_candidates import run_refresh_slice
    lane = ROOT / "lanes" / name
    path = archive_file(ROOT, name)
    cache = path.parent
    hybrid = lane / "hybrid.started"
    workers = info["workers"] if cap is None else cap
    if not 1 <= workers <= info["workers"]:
        raise ValueError("Invalid worker count")
    seed_lane(lane, path, info, run)
    if path.exists():
        previous = json.loads(path.read_bytes())
        if MAPElitesArchive(path=path).total_episodes != previous["total_episodes"]:
            raise ValueError("Unreadable archive")
    shadow = None
    if info.get("baseline_sha256"):
        baseline = baseline_file(ROOT, name)
        if not baseline.exists():
            copy_seed(lane / "baseline.json", baseline, info["baseline_sha256"], run)
        shadow = MAPElitesArchive(path=baseline)
        if shadow.experimental_search or not shadow.total_episodes:
            raise ValueError("Invalid baseline archive")
    gd = load_game_data(cache, auto_extract=False)
    known = [json.loads(line) for line in (lane / "candidates.jsonl").read_bytes().splitlines()]
    if not info.get("repriced") and not hybrid.exists():
        # A restart continues the queue where it stopped, however late that is.
        goal = min(len(known), REPLAY_PER_WORKER * info["workers"])
        done = run_refresh_slice(
            lane / "candidates.jsonl", cache, info["budget"], info["playstyle"],
            info["one_button"], workers, end, cancel_event=Deadline(end, rank),
            tree_iterations=iterations, goal=goal, game_data=gd, run=run)
        log("replay", goal=goal, **done)
        if done["completed"] < goal or Deadline(end, rank).closing():
            return
    if workers < info["workers"]:
        # Only constrained lanes turn over at the hour. Give them another
        # chance to fill their allocation after foreground workloads finish.
        elapsed = time.time() - start
        end = min(end, start + (int((elapsed + 90) // 3600) + 1) * 3600)
    deadline = Deadline(end, rank, lane / "regrow")
    if deadline.closing():
        return
    hybrid.touch()
    economy = load_economy_snapshot(cache_dir=cache, allow_network=False)
    from poe2_engine import arm_hints
    hints = arm_hints.load(ROOT / "hints.json", own_lane=name)

    def report(i, total, entry, cell, improved, archive):
        if shadow is not None:
            shadow.record(entry)
        if i == 1 or i % 5 == 0:
            archive.save()
            if shadow is not None:
                shadow.save()
            log("progress", episodes=archive.total_episodes, archetypes=len(archive.archetypes))

    parents = {row["arm_key"]: row["parent"] for row in known}
    from poe2_engine.discovery_scheduler import played_pairs
    played = None if info.get("experimental_search") else played_pairs(info["playstyle"])
    while not deadline.closing():
        result = train_on_simulator(
            gd, economy, episodes=10000, workers=workers, top_n=0, tree_iterations=iterations,
            budget_name=info["budget"], playstyle=info["playstyle"], one_button=info["one_button"],
            all_skills=True, search_policy=info.get("policy", "hybrid"), reset_archive=False, cache_dir=cache,
            archive_path=path, experience_path=run.experience_path, out_dir=run.output_dir, run=run,
            experimental_search=info.get("experimental_search", False),
            cancel_event=deadline, episode_cb=report, hints=hints, known_parents=parents,
            played_pairs=played)
        if shadow is not None:
            shadow.save()
        log("saved", completed=result.episodes_run)
        if not result.episodes_run:
            break
    return REGROW if deadline.growing() and not deadline.is_set() else None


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
    if path.exists() or any((root / "lanes").glob("*/run")) or any((root / "lanes").glob("*/cache/map_elites*.json")):
        raise FileExistsError("Use --resume or prepare a fresh destination")
    start = time.time()
    data = dict(start=start, end=None if until_stopped else start + meta["hours"] * 3600, revision=revision)
    with path.open("x") as f:
        json.dump(data, f)
    return data


def share_hints(root, meta):
    """Pool what every lane has learned about which pairs work, for the order of new tries only."""
    from poe2_engine import arm_hints
    initial = arm_hints.load(root / "hints-initial.json")
    return arm_hints.write(root / "hints.json", {n: archive_file(root, n) for n in meta["lanes"]}, initial)


def supervise(meta, session):
    processes, launched, caps, ranks = {}, {}, {}, {}
    headroom = Headroom(sum(lane["workers"] for lane in meta["lanes"].values()))
    retries, served = Counter(), Counter()

    def ended(name):
        served[name] += caps.pop(name) * (time.time() - launched[name])
        del processes[name], ranks[name]

    def behind(name):
        """Worker time so far for each planned worker. The lane with the least goes first."""
        now = caps[name] * (time.time() - launched[name]) if name in processes else 0
        return (served[name] + now) / meta["lanes"][name]["workers"]

    end = session["end"]
    try:
        hours = itertools.count(1) if end is None else range(1, meta["hours"] + 1)
        for hour in hours:
            until = session["start"] + hour * 3600
            if time.time() >= until:
                continue
            log("hints", hour=hour, pairs=share_hints(ROOT, meta))
            retries.clear()  # every lane gets a fresh chance each hour
            while time.time() < until and not (ROOT / "STOP").exists():
                for name in sorted(meta["lanes"], key=behind):
                    lane, regrow = meta["lanes"][name], ROOT / "lanes" / name / "regrow"
                    if name in processes:
                        if processes[name].poll() is None:
                            continue
                        if processes[name].returncode == REGROW:
                            log("regrow", lane=name, free_gb=round(free_gb(), 1))
                        elif processes[name].returncode:
                            healthy = time.time() - launched[name] > HEALTHY_SECONDS
                            retries[name] = 1 if healthy else retries[name] + 1
                            log("lane_failed", lane=name, code=processes[name].returncode, failures=retries[name])
                        elif time.time() < (end or until) - DRAIN_SECONDS - 60 and not (ROOT / "STOP").exists():
                            hold = headroom.yielded(sum(caps.values()) - caps[name])
                            log("yielded", lane=name, free_gb=round(free_gb(), 1), hold=round(hold),
                                ceiling=headroom.ceiling)
                        ended(name)
                    if retries[name] > 3:
                        # One broken lane must not end the others. It rests until the next hour.
                        if all(retries[n] > 3 for n in meta["lanes"]):
                            raise RuntimeError("Every lane keeps failing, inspect the lane logs")
                        continue
                    # The margin of memory that a lane keeps free depends on how many run, not on which it is.
                    rank = next(r for r in itertools.count() if r not in ranks.values())
                    cap = headroom.limit(lane["workers"], rank, sum(caps.values()))
                    if time.time() >= (end or until) - DRAIN_SECONDS - 60 or not cap or (ROOT / "STOP").exists():
                        continue
                    log("launch", lane=name, workers=cap, ceiling=headroom.ceiling)
                    regrow.unlink(missing_ok=True)
                    launched[name], caps[name], ranks[name] = time.time(), cap, rank
                    headroom.launched(name, cap)
                    with (ROOT / "lanes" / name / "progress.log").open("ab") as out:
                        processes[name] = subprocess.Popen(
                            [sys.executable, "-u", __file__, "--lane", name, "--cap", str(cap),
                             "--rank", str(rank), "--block-end", str(end or until)],
                            stdout=out, stderr=subprocess.STDOUT,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    time.sleep(5)
                if len(processes) == len(meta["lanes"]) and not any(
                        (ROOT / "lanes" / n / "regrow").exists() for n in processes):
                    # Every lane runs. Let the one that lacks the most come back larger once there is room to spare.
                    lack = {n: headroom.share(meta["lanes"][n]["workers"]) - caps[n] for n in processes
                            if time.time() - launched[n] > REGROW_SECONDS}
                    name = max(lack, key=lack.get, default=None)
                    if name and lack[name] > 0 and headroom.can_grow(lack[name], ranks[name], sum(caps.values())):
                        (ROOT / "lanes" / name / "regrow").touch()
                time.sleep(min(10, max(0, until - time.time())))
            stopped = (ROOT / "STOP").exists()
            if stopped or end is None or hour == meta["hours"]:
                for name in list(processes):
                    if processes[name].wait() == 0:  # done with its hour, which is not a squeeze
                        ended(name)
            target = ROOT / "checkpoints" / ("stopped-" + str(int(time.time())) if stopped else f"hour-{hour:02d}")
            failures = []
            for name in meta["lanes"]:
                file = archive_file(ROOT, name)
                try:
                    log("snapshot", hour=hour, **snapshot(file, target / name, session["revision"]))
                    if meta["lanes"][name].get("baseline_sha256"):
                        baseline = baseline_file(ROOT, name)
                        log("baseline_snapshot", hour=hour, **snapshot(
                            baseline, target / file.stem, session["revision"]))
                    if (manifest := file.parents[1] / "manifest.json").is_file():
                        shutil.copyfile(manifest, target / name / manifest.name)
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
    parser.add_argument("--rank", type=int, default=0, help=argparse.SUPPRESS)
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
            return run_lane(
                args.lane, info, session["start"], session["end"] or args.block_end, meta["iterations"], args.cap,
                open_run(ROOT, args.lane, meta), args.rank)
    with lock(ROOT / "supervisor.lock"):
        meta = check(ROOT)
        low_priority()
        print(json.dumps(meta, indent=2))
        if args.smoke:
            smoke(sum(l["workers"] for l in meta["lanes"].values()))
        elif args.start or args.resume:
            session = state(ROOT, meta, args.resume, args.until_stopped)
            pin_lanes(ROOT, meta)
            supervise(meta, session)


if __name__ == "__main__":
    sys.exit(main())
