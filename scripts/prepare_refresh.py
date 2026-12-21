"""Freeze a refresh campaign. Never start training or reuse an existing destination."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from run_refresh import digest, fingerprint, allocation

ROOT = Path(__file__).resolve().parents[1]


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def check_replay_inputs(stage, replay):
    """Only carry rewards into the same scoring environment that produced them."""
    from reprice_archives import tree_hash

    checks = {
        "engine": tree_hash(stage / "src/poe2_engine", {".py", ".lua", ".json"}),
        "bridge": digest(stage / "lua/engine_bridge.lua"),
        "game": digest(stage / "build/game-index/game.sqlite"),
        "preview": tree_hash(stage / "preview/src", {".lua", ".json", ".zip"}),
        "runtime": tree_hash(stage / "preview/runtime", {".dll", ".so", ".dylib", ".lua"}),
        "cache": {name: digest(stage / "data/cache" / name) for name in replay["cache"]},
    }
    changed = [key for key, value in checks.items() if replay.get(key) != value]
    if changed:
        raise ValueError(f"Replay inputs changed: {changed}")


def prepare(dest, previous, preview, economy, *, repriced=None, search='official', replay_source=None):
    source_root = replay_source or ROOT
    if replay_source:
        if not repriced:
            raise ValueError("A frozen replay source requires newly scored archives")
        # An optimizer or registry edit in the working tree must not change
        # the code used to reproduce the training rewards.
        original = json.loads((replay_source / "campaign.json").read_bytes())
        if original["python"] != sys.version or original["preview"] != git(preview, "rev-parse", "HEAD"):
            raise ValueError("Select the original Preview revision and Python version")
        economy = replay_source / "data/cache/economy_Standard.json"
    if search != 'official' and not repriced:
        raise ValueError('Experimental training requires a paired replay')
    if dest.exists():
        raise FileExistsError(dest)
    if git(preview, "branch", "--show-current") != "poeengine-1.0":
        raise ValueError("Expected the pinned Preview checkout")
    if git(preview, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Preview has modified tracked files")
    sys.path.insert(0, str(source_root / "src"))
    os.environ["POE2_POB_ROOT"] = str(preview)
    from poe2_engine.economy import EconomySnapshot
    from poe2_engine.trainer import archive_path_for_budget
    from poe2_engine.sim import SIM_VERSION
    from refresh_candidates import prepare_candidates

    cache = source_root / "data/cache"
    if repriced:
        report = json.loads((repriced / "repriced.json").read_bytes())
        if report["sim"] != SIM_VERSION or report["outcomes"].get("error"):
            raise ValueError("Repricing is incomplete or used a different simulator")
    prices = EconomySnapshot.from_dict(json.loads(economy.read_bytes()))
    if prices.league != "Standard":
        raise ValueError("Expected Standard economy snapshot")
    meta = dict(engine=original["engine"] if replay_source else git(ROOT, "rev-parse", "HEAD"),
                preview=git(preview, "rev-parse", "HEAD"),
                allocation=search, hours=8, policy="hybrid", iterations=40, priority="low", lanes={},
                price_count=len(prices.unique_prices_divine), python=sys.version)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp) / "refresh"
        for root, sub in [(source_root, "src/poe2_engine"), (source_root, "lua"),
                          (preview, "src"), (preview, "runtime")]:
            target = stage / ("preview" if root == preview else "") / sub
            shutil.copytree(root / sub, target, ignore=shutil.ignore_patterns(
                "__pycache__", "build", "*.pyc", "AGENTS.md", ".git"))
        scripts = stage / "scripts"
        scripts.mkdir()
        for name in ("run_refresh", "refresh_candidates", "snapshot_archive"):
            shutil.copyfile(ROOT / "scripts" / (name + ".py"), scripts / (name + ".py"))
        index = source_root / "build/game-index/game.sqlite"
        pinned = stage / "build/game-index/game.sqlite"
        pinned.parent.mkdir(parents=True)
        shutil.copyfile(index, pinned)
        if digest(index) != digest(pinned) or Path(str(index) + "-wal").exists():
            raise ValueError("Game index is being updated")
        frozen = stage / "data/cache"
        frozen.mkdir(parents=True)
        for key in ("bases", "gems", "tree", "uniques", "beasts_spectres", "constants",
                    "discovered_combos", "discovered_mechanisms_v2"):
            file = cache / (key + ".json")
            if file.exists() or not key.startswith("discovered_"):
                shutil.copyfile(file, frozen / file.name)
        shutil.copyfile(economy, frozen / "economy_Standard.json")
        if repriced:
            check_replay_inputs(stage, report["replay"])
            if search != "official" and not report["replay"].get("paired"):
                raise ValueError("Missing paired results")
        for budget, playstyle, single, workers, experimental in allocation(search):
            path = archive_path_for_budget(budget, cache, single, playstyle)
            name = ("experimental_" if experimental else "") + path.stem
            archive_key = ("experimental/" if experimental else "") + path.name
            lane = stage / "lanes" / name
            shutil.copytree(frozen, lane / "cache")
            source = repriced / archive_key if repriced else (path if single else previous / path.stem / path.name)
            checksum = digest(source)
            if repriced:
                if report["archives"][archive_key]["sha256"] != checksum:
                    raise ValueError(f"Repriced archive changed: {path.name}")
                shutil.copyfile(source, lane / "initial.json")
            elif not single:
                manifest = json.loads((source.parent / "snapshot.json").read_bytes())
                if manifest["sha256"] != checksum:
                    raise ValueError(f"Checkpoint mismatch: {source}")
            if repriced:
                count = report["archives"][archive_key]["archetypes"]
                (lane / "candidates.jsonl").touch()
            else:
                count = prepare_candidates(source, lane / "candidates.jsonl")
            if not count or digest(source) != checksum:
                raise ValueError(f"Empty or unstable source: {source}")
            baseline_hash = None
            if search == "experimental":
                baseline_hash = report["archives"][path.name]["sha256"]
                shutil.copyfile(repriced / path.name, lane / "baseline.json")
                if digest(lane / "baseline.json") != baseline_hash:
                    raise ValueError("Baseline checksum mismatch")
            meta["lanes"][name] = dict(budget=budget, playstyle=playstyle,
                                            experimental_search=experimental, baseline_sha256=baseline_hash,
                                            one_button=single, workers=workers,
                                            source_sha256=checksum, candidates=count, repriced=bool(repriced))
        if repriced:
            meta["repriced"] = dict(sim=SIM_VERSION, results_sha256=report["results_sha256"])
        meta["inputs"] = fingerprint(stage)
        (stage / "campaign.json").write_text(json.dumps(meta, indent=2), encoding="utf8")
        stage.rename(dest)
    return meta


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay-source", type=Path, help="Reuse a frozen engine with matching replay hashes")
    parser.add_argument("--search", choices=("official", "split", "experimental"), default="official")
    parser.add_argument("--dest", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--previous", type=Path)
    source.add_argument("--repriced", type=Path, help="Continue from verified, newly scored archives")
    parser.add_argument("--preview", type=Path, default=ROOT / "vendor/PathOfBuilding-PoE2")
    parser.add_argument("--economy", type=Path, default=ROOT / "data/cache/economy_Standard.json")
    args = parser.parse_args()
    print(json.dumps(prepare(args.dest.resolve(), args.previous and args.previous.resolve(),
                             args.preview.resolve(), args.economy.resolve(),
                             search=args.search, repriced=args.repriced and args.repriced.resolve(),
                             replay_source=args.replay_source and args.replay_source.resolve()), indent=2))
