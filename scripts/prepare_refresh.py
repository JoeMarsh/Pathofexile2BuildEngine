"""Freeze a refresh campaign. Never start training or reuse an existing destination."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from run_refresh import digest, fingerprint, LANES

ROOT = Path(__file__).resolve().parents[1]


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def prepare(dest, previous, preview, economy):
    if dest.exists():
        raise FileExistsError(dest)
    if git(preview, "branch", "--show-current") != "poeengine-1.0":
        raise ValueError("Expected the pinned Preview checkout")
    if git(preview, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Preview has modified tracked files")
    sys.path.insert(0, str(ROOT / "src"))
    os.environ["POE2_POB_ROOT"] = str(preview)
    from poe2_engine.economy import EconomySnapshot
    from poe2_engine.trainer import archive_path_for_budget
    from refresh_candidates import prepare_candidates

    cache = ROOT / "data/cache"
    prices = EconomySnapshot.from_dict(json.loads(economy.read_bytes()))
    if prices.league != "Standard":
        raise ValueError("Expected Standard economy snapshot")
    meta = dict(engine=git(ROOT, "rev-parse", "HEAD"), preview=git(preview, "rev-parse", "HEAD"),
                hours=8, policy="hybrid", iterations=40, priority="low", lanes={},
                price_count=len(prices.unique_prices_divine), python=sys.version)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp) / "refresh"
        for root, sub in [(ROOT, "src/poe2_engine"), (ROOT, "lua"),
                          (preview, "src"), (preview, "runtime")]:
            target = stage / ("preview" if root == preview else "") / sub
            shutil.copytree(root / sub, target, ignore=shutil.ignore_patterns(
                "__pycache__", "build", "*.pyc", "AGENTS.md", ".git"))
        scripts = stage / "scripts"
        scripts.mkdir()
        for name in ("run_refresh", "refresh_candidates", "snapshot_archive"):
            shutil.copyfile(ROOT / "scripts" / (name + ".py"), scripts / (name + ".py"))
        index = ROOT / "build/game-index/game.sqlite"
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
        for budget, playstyle, single, workers in LANES:
            path = archive_path_for_budget(budget, cache, single, playstyle)
            lane = stage / "lanes" / path.stem
            shutil.copytree(frozen, lane / "cache")
            source = path if single else previous / path.stem / path.name
            checksum = digest(source)
            if not single:
                manifest = json.loads((source.parent / "snapshot.json").read_bytes())
                if manifest["sha256"] != checksum:
                    raise ValueError(f"Checkpoint mismatch: {source}")
            count = prepare_candidates(source, lane / "candidates.jsonl")
            if not count or digest(source) != checksum:
                raise ValueError(f"Empty or unstable source: {source}")
            meta["lanes"][path.stem] = dict(budget=budget, playstyle=playstyle,
                                            one_button=single, workers=workers,
                                            source_sha256=checksum, candidates=count)
        meta["inputs"] = fingerprint(stage)
        (stage / "campaign.json").write_text(json.dumps(meta, indent=2), encoding="utf8")
        stage.rename(dest)
    return meta


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, required=True)
    parser.add_argument("--previous", type=Path, required=True)
    parser.add_argument("--preview", type=Path, default=ROOT / "vendor/PathOfBuilding-PoE2")
    parser.add_argument("--economy", type=Path, default=ROOT / "data/cache/economy_Standard.json")
    args = parser.parse_args()
    print(json.dumps(prepare(args.dest.resolve(), args.previous.resolve(),
                             args.preview.resolve(), args.economy.resolve()), indent=2))
