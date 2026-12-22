"""Build the open-question queue from the registry, check evidence records and summarise yield.

    python scripts/evidence_queue.py build --out queue.json
    python scripts/evidence_queue.py build --archives lane/map_elites_endgame.json ... --out queue.json
    python scripts/evidence_queue.py brief --queue queue.json --rule RULE_ID --run BATCH
    python scripts/evidence_queue.py status --queue queue.json --run BATCH
    python scripts/evidence_queue.py check --queue queue.json records.jsonl
    python scripts/evidence_queue.py summary --queue queue.json records.jsonl --out summary.json

Nothing here edits the registry or grants credit.
"""
import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from poe2_engine import evidence_queue as eq  # noqa: E402
from poe2_engine.mechanic_primitives import DEFAULT_INTERACTIONS_PATH  # noqa: E402


def _records(path: Path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--registry", type=Path, default=DEFAULT_INTERACTIONS_PATH)
    b.add_argument("--out", type=Path)
    b.add_argument("--archives", type=Path, nargs="+", default=[], help="Order the queue by how many good builds a rule touches")
    b.add_argument("--data", type=Path, default=ROOT / "data/cache", help="Folder with tree.json, to name passives")
    b = sub.add_parser("brief", help="Print the full assignment for one rule")
    b.add_argument("--registry", type=Path, default=DEFAULT_INTERACTIONS_PATH)
    b.add_argument("--rule", required=True)
    s = sub.add_parser("status", help="Tickets of a batch, their evidence and what is missing")
    for c in (b, s):
        c.add_argument("--queue", type=Path, required=True)
        c.add_argument("--run", type=Path, required=True)
        c.add_argument("--out", type=Path)
    for name in ("check", "summary"):
        c = sub.add_parser(name)
        c.add_argument("--queue", type=Path, required=True)
        c.add_argument("records", type=Path)
        c.add_argument("--out", type=Path)
    args = ap.parse_args()
    if args.cmd == "build":
        raw = json.loads(args.registry.read_text(encoding="utf-8"))
        data = eq.build(raw)
        if args.archives:
            tree = json.loads((args.data / "tree.json").read_text(encoding="utf-8"))
            names = {int(k): v.get("name", "") for k, v in tree["nodes"].items()}
            entries = [e for a in args.archives for e in json.loads(a.read_text(encoding="utf-8"))["archetypes"].values()]
            data = eq.rank(data, eq.exposure(raw, entries, names))
        code = 0
    elif args.cmd == "brief":
        print(eq.brief(json.loads(args.registry.read_text(encoding="utf-8")),
                       json.loads(args.queue.read_text(encoding="utf-8")), args.rule, args.run.resolve().as_posix()))
        return 0
    elif args.cmd == "status":
        data = eq.batch_status(args.run, json.loads(args.queue.read_text(encoding="utf-8")), time.time())
        code = 1 if any(t["problems"] for t in data["tickets"]) else 0
    else:
        queue = json.loads(args.queue.read_text(encoding="utf-8"))
        records = _records(args.records)
        if args.cmd == "check":
            data = [{"question_id": r.get("question_id"), "problems": eq.validate_record(r, queue)} for r in records]
            code = 1 if any(d["problems"] for d in data) else 0
        else:
            data = eq.summarize(queue, records)
            code = 0
    text = json.dumps(data, indent=1)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
        print(json.dumps(data.get("counts") or data.get("states") or {"records": len(data)}) if isinstance(data, dict) else len(data))
    else:
        print(text)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
