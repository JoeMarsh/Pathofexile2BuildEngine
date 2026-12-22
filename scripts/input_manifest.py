"""Capture or compare input manifests.

    python scripts/input_manifest.py capture --mode production --steam "<Path of Exile 2>" --out manifest.json
    python scripts/input_manifest.py capture --mode analysis --historical "replay of campaign X" --out pinned.json
    python scripts/input_manifest.py compare pinned.json live.json [--purpose current|historical_replay]
"""
import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from poe2_engine import input_manifest as im  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    cap = sub.add_parser("capture")
    cap.add_argument("--mode", choices=im.MODES, required=True)
    cap.add_argument("--steam", type=Path)
    cap.add_argument("--historical", default="", help="Why these inputs are historical")
    cap.add_argument("--db", type=Path, default=Path(os.environ.get("POE2_GAME_INDEX") or ROOT / "build/game-index/game.sqlite"))
    cap.add_argument("--preview", type=Path, default=Path(os.environ.get("POE2_POB_ROOT") or ROOT / "vendor/PathOfBuilding-PoE2"))
    cap.add_argument("--cache", type=Path, default=ROOT / "data/cache")
    cap.add_argument("--market", type=Path)
    cap.add_argument("--seed", type=int, action="append", default=[])
    cap.add_argument("--workload", default="{}", help="JSON object")
    cap.add_argument("--cohort", default="{}", help="JSON object: campaign, lane, mode")
    cap.add_argument("--log", type=Path, action="append", default=[])
    cap.add_argument("--build", type=Path, action="append", default=[])
    cap.add_argument("--out", type=Path, required=True)
    cmp_ = sub.add_parser("compare")
    cmp_.add_argument("pinned", type=Path)
    cmp_.add_argument("live", type=Path)
    cmp_.add_argument("--purpose", choices=("current", "historical_replay"), default="current")
    args = ap.parse_args()

    if args.cmd == "capture":
        if args.out.exists():
            raise SystemExit(f"{args.out} exists. Manifests are immutable, choose a new path.")
        market = args.market or (args.cache / "economy_Standard.json")
        manifest = im.capture(
            mode=args.mode, engine_root=ROOT, registry_path=ROOT / "src/poe2_engine/verified_interactions.json",
            preview_root=args.preview, game_index_db=args.db, steam=args.steam, historical_reason=args.historical,
            catalogue_dir=args.cache, market_file=market, workload=json.loads(args.workload), seeds=args.seed,
            cohort=json.loads(args.cohort), source_logs=args.log, builds=args.build,
        )
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        print(json.dumps({k: manifest[k] for k in ("id", "mode", "historical", "captured_at")}))
        return 0
    pinned, live = (json.loads(p.read_text(encoding="utf-8")) for p in (args.pinned, args.live))
    try:
        verdict = im.require_current(pinned, live, purpose=args.purpose)
    except im.StaleInputsError as exc:
        changes = im.compare(pinned, live)
        print(json.dumps({"usable": False, "reason": str(exc), "changes": changes,
                          "affected_rules": im.affected_rules(changes, ROOT / "src/poe2_engine/verified_interactions.json")}, indent=1))
        return 1
    print(json.dumps(verdict, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
