"""Test only a requested ascendancy effect against saved engine candidates."""
import argparse
from contextlib import closing
import json
from pathlib import Path

from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import encode_pob_code
from poe2_engine.variant_goal import prove_goal


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("target", help="Exact effect name or effect ID")
    p.add_argument("out", type=Path)
    p.add_argument("files", nargs="+", type=Path, help="Saved engine trials containing audit_spec and entry")
    p.add_argument("--freeze-nodes", action="store_true", help="Forbid allocating or refunding nodes")
    p.add_argument("--lock", type=int, action="append", default=[], help="Protect a node and its effect")
    args = p.parse_args()
    out = args.out.resolve()
    files = [f.resolve() for f in args.files]
    if len(set(f.stem for f in files)) != len(files):
        p.error("Use distinct filenames for the input trials")
    out.mkdir(parents=True, exist_ok=False)
    gd = load_game_data(auto_extract=False)
    rows = {}
    with closing(PoBWorker()) as w:
        for path in files:
            source = json.loads(path.read_bytes())
            result = prove_goal(w, gd, source, args.target, BUDGET_TIERS[source["entry"]["budget_tier"]],
                                locked=args.lock, freeze=args.freeze_nodes)
            row = rows[path.stem] = result.trace
            if result.xml:
                (out / (path.stem + ".pob")).write_text(encode_pob_code(result.xml), encoding="ascii")
            (out / "report.json").write_text(json.dumps(rows, indent=2)+"\n", encoding="utf8")
            print(path.stem, row["status"], row["blockers"], len(row["attempts"]), flush=True)
    return int(any(r["status"] != "verified" for r in rows.values()))


if __name__ == "__main__":
    raise SystemExit(main())
