"""Migration report for the interaction registry. Reports first, enforces nothing.

    python scripts/registry_migration.py [--db game.sqlite] [--out report.json] [--strict]

--strict exits 1 on any error or credit blocker (the same checks the loader enforces without a game index,
plus the client identifier check).
"""
import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from poe2_engine import registry_validation as rv  # noqa: E402
from poe2_engine.mechanic_primitives import DEFAULT_INTERACTIONS_PATH  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--registry", type=Path, default=DEFAULT_INTERACTIONS_PATH)
    ap.add_argument("--db", type=Path, default=Path(os.environ.get("POE2_GAME_INDEX") or ROOT / "build/game-index/game.sqlite"))
    ap.add_argument("--out", type=Path)
    ap.add_argument("--strict", action="store_true")
    args = ap.parse_args()
    raw = json.loads(args.registry.read_text(encoding="utf-8"))
    stats = rv.client_stat_names(args.db) if args.db.is_file() else None
    found = rv.validate(raw, root=ROOT, client_stats=stats)
    rules = []
    for row in raw["interactions"]:
        if row.get("status") != "verified":
            continue
        parts = row.get("parts") or {}
        ev = row.get("evidence") or {}
        rules.append({
            "id": row["id"],
            "evidence_patch": ev.get("patch"),
            "stat_ids": len(ev.get("stat_ids") or []),
            "parts": {state: sorted(k for k, p in parts.items() if p.get("state") == state)
                      for state in rv.PART_STATES if any(p.get("state") == state for p in parts.values())},
            "credit_blockers": found.credit_blockers.get(row["id"], []),
            "notes": found.notes.get(row["id"], []),
            "safe_to_enforce": not found.credit_blockers.get(row["id"]),
        })
    report = {
        "registry": str(args.registry), "game_patch": raw.get("game_patch"),
        "client_index_checked": stats is not None,
        "counts": {s: sum(r.get("status") == s for r in raw["interactions"]) for s in rv.STATUSES},
        "errors": found.errors, "verified_rules": rules,
        "blocked_non_verified": {k: v for k, v in found.credit_blockers.items() if k not in {r["id"] for r in rules}},
        "hypothesis_notes": {k: v for k, v in found.notes.items() if k not in {r["id"] for r in rules}},
    }
    text = json.dumps(report, indent=1)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text if not args.out else json.dumps({"errors": len(found.errors), "blocked": sorted(found.credit_blockers),
                                               "out": str(args.out)}))
    return 1 if args.strict and not found.ok else 0


if __name__ == "__main__":
    raise SystemExit(main())
