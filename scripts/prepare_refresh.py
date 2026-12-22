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


# The engine knows about 500 uniques. A snapshot with a handful of prices charges every other one a flat guess.
MINIMUM_PRICES = 200


def market(path, allow_unpriced=False):
    """Prices for the campaign. Standard has almost no listings, so another league's prices may stand in, by name."""
    raw = json.loads(path.read_bytes())
    count = len(raw.get("unique_prices_divine") or {})
    if count < MINIMUM_PRICES and not allow_unpriced:
        raise ValueError(f"{path.name} prices only {count} items, so budgets would be guesses. Fetch the current league")
    if raw.get("league") != "Standard":
        # The engine looks its snapshot up as Standard. The source keeps saying where the numbers came from.
        raw.update(source=f"{raw.get('source')}, prices from {raw['league']}", league="Standard")
    return raw


def prepare(dest, previous, preview, economy, *, repriced=None, search='official', replay_source=None, steam=None,
            allow_unpriced=False, policy='hybrid'):
    source_root = replay_source or ROOT
    if not (source_root / "src/poe2_engine/run_context.py").is_file():
        raise ValueError("That engine predates pinned runs, so its results cannot be qualified. Rescore with this engine")
    if replay_source:
        if not repriced:
            raise ValueError("A frozen replay source requires newly scored archives")
        # An optimizer or registry edit in the working tree must not change
        # the code used to reproduce the training rewards.
        original = json.loads((replay_source / "campaign.json").read_bytes())
        if original["python"] != sys.version or original["preview"] != git(preview, "rev-parse", "HEAD"):
            raise ValueError("Select the original Preview revision and Python version")
        economy = replay_source / "data/cache/economy_Standard.json"
    research = search in ("split", "experimental")
    if repriced and previous and research:
        raise ValueError("Experimental lanes do not take hints from old campaigns")
    if research and not repriced:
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
    priced = market(economy, allow_unpriced or replay_source is not None)
    prices = EconomySnapshot.from_dict(priced)
    from poe2_engine.input_manifest import REVISION_FILE, client_identity, git_identity
    index = source_root / "build/game-index/game.sqlite"
    if not index.is_file() and not replay_source and os.environ.get("POE2_GAME_INDEX_DB"):
        index = Path(os.environ["POE2_GAME_INDEX_DB"])  # a linked worktree shares the main checkout's index
    if steam:
        if client_identity(index, steam=steam)["validation"]["mode"] != "steam_current":
            raise ValueError("The game index does not match the installed client. Rebuild it first")
    meta = dict(engine=original["engine"] if replay_source else git(ROOT, "rev-parse", "HEAD"),
                preview=git(preview, "rev-parse", "HEAD"), steam=str(steam) if steam else None,
                allocation=search, hours=8, policy=policy, iterations=40, priority="low", lanes={},
                price_count=len(prices.unique_prices_divine), price_source=prices.source,
                price_time=prices.fetched_at, python=sys.version)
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
        for folder, record in ((stage, dict(commit=meta["engine"]) if replay_source else git_identity(ROOT)),
                               (stage / "preview", git_identity(preview))):
            (folder / REVISION_FILE).write_text(json.dumps(record), encoding="utf8")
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
        if json.loads(economy.read_bytes()) == priced:
            shutil.copyfile(economy, frozen / "economy_Standard.json")
        else:
            (frozen / "economy_Standard.json").write_text(json.dumps(priced, indent=2), encoding="utf-8")
        if repriced:
            check_replay_inputs(stage, report["replay"])
            if research and not report["replay"].get("paired"):
                raise ValueError("Missing paired results")
        hint_sources = {}
        for budget, playstyle, single, workers, experimental in allocation(search):
            path = archive_path_for_budget(budget, cache, single, playstyle)
            # A budget nobody has trained yet starts from the endgame winners, rebuilt with its own money and level.
            origin = path
            if previous and not single and not (previous / path.stem).is_dir():
                origin = archive_path_for_budget("endgame", cache, single, playstyle)
            name = ("experimental_" if experimental else "") + path.stem
            archive_key = ("experimental/" if experimental else "") + path.name
            lane = stage / "lanes" / name
            shutil.copytree(frozen, lane / "cache")
            snapshotted = not repriced and (previous / origin.stem / "snapshot.json").is_file()
            source = (repriced / archive_key if repriced else
                      previous / origin.stem / origin.name if snapshotted or not single else path)
            checksum = digest(source)
            if repriced:
                if report["archives"][archive_key]["sha256"] != checksum:
                    raise ValueError(f"Repriced archive changed: {path.name}")
                shutil.copyfile(source, lane / "initial.json")
            elif snapshotted or not single:
                manifest = json.loads((source.parent / "snapshot.json").read_bytes())
                if manifest["sha256"] != checksum:
                    raise ValueError(f"Checkpoint mismatch: {source}")
            if repriced:
                count = report["archives"][archive_key]["archetypes"]
                old = previous / origin.stem / origin.name if previous else None
                if old is not None and old.is_file():
                    # Old builds stay available as parents and hints. Nothing from them is scored or replayed.
                    if json.loads((old.parent / "snapshot.json").read_bytes())["sha256"] != digest(old):
                        raise ValueError(f"Checkpoint mismatch: {old}")
                    prepare_candidates(old, lane / "candidates.jsonl", budget)
                    hint_sources.setdefault("past " + origin.stem, old)
                else:
                    (lane / "candidates.jsonl").touch()
            else:
                count = prepare_candidates(source, lane / "candidates.jsonl", budget)
                hint_sources.setdefault("past " + origin.stem, source)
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
                                            one_button=single, workers=workers, policy=policy,
                                            source_sha256=checksum, candidates=count, repriced=bool(repriced))
        if hint_sources:
            # Old scores only say which pairs to try first. They never enter an archive.
            from poe2_engine import arm_hints
            meta["hints"] = arm_hints.write(stage / "hints-initial.json", hint_sources)
        meta["missing_discoveries"] = [k for k in ("discovered_combos", "discovered_mechanisms_v2")
                                       if not (frozen / (k + ".json")).is_file()]
        if repriced:
            meta["repriced"] = dict(sim=SIM_VERSION, results_sha256=report["results_sha256"])
        meta["inputs"] = fingerprint(stage)
        (stage / "campaign.json").write_text(json.dumps(meta, indent=2), encoding="utf8")
        stage.rename(dest)
    return meta


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay-source", type=Path, help="Reuse a frozen engine with matching replay hashes")
    parser.add_argument("--search", choices=("official", "half", "split", "experimental"), default="official")
    parser.add_argument("--policy", choices=("hybrid", "evolution"), default="hybrid",
                        help="evolution is plain training without the discovery search. Use it as the control")
    parser.add_argument("--dest", type=Path, required=True)
    parser.add_argument("--previous", type=Path, help="Checkpoint to replay. With --repriced it only supplies hints and parents")
    parser.add_argument("--repriced", type=Path, help="Continue from verified, newly scored archives")
    parser.add_argument("--preview", type=Path, default=ROOT / "vendor/PathOfBuilding-PoE2")
    parser.add_argument("--economy", type=Path, default=ROOT / "data/cache/economy_Standard.json")
    parser.add_argument("--allow-unpriced", action="store_true", help="Accept a snapshot with almost no prices")
    parser.add_argument("--steam-dir", type=Path, help="Installed game. Required for results that can count as current")
    args = parser.parse_args()
    if not args.previous and not args.repriced:
        parser.error("Pass --previous, --repriced or both")
    print(json.dumps(prepare(args.dest.resolve(), args.previous and args.previous.resolve(),
                             args.preview.resolve(), args.economy.resolve(),
                             search=args.search, policy=args.policy, repriced=args.repriced and args.repriced.resolve(),
                             replay_source=args.replay_source and args.replay_source.resolve(),
                             steam=args.steam_dir and args.steam_dir.resolve(),
                             allow_unpriced=args.allow_unpriced), indent=2))
