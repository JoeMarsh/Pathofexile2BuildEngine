"""Reprice fixed generated builds while changing only the native Rage setting."""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

from poe2_engine.config import PROJECT_ROOT
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.rage_pricing import RageCurve, has_rage


def replay(worker, gd, path, *, exact=False):
    doc = json.loads(path.read_bytes())
    spec = doc["audit_spec"]
    cfg = spec["config"]

    def probe(n):
        return worker.evaluate_spec(dict(spec, includeGroupWitness=True, includeExports=False,
                                         config=dict(cfg, multiplierRage=n)))

    initial = cfg.get("multiplierRage", 0)
    ev = probe(initial)
    if not ev.ok or int(ev.stats.current_rage) != initial:
        raise ValueError(f"{path.stem} failed initial native replay")
    gem = gd.find_gem(doc["entry"]["main_skill"])
    group = next(w for w in ev.group_witnesses if w.index == spec.get("mainSocketGroup", 1))
    curve = RageCurve(gd, gem, group.gems[1:], ev, probe)
    before = curve.paid.realized_paid_dps
    result = curve.price(exact=exact) if has_rage(ev.stats, ev.group_witnesses) else None
    zero = curve.point(0)[1].realized_paid_dps if initial else before
    return dict(build=path.stem, skill=gem.name, old_stacks=initial, prior=round(before),
                zero=round(zero), weighted=round(result.dps if result else before),
                pct=round(100*(result.factor-1), 2) if result else 0,
                mean=round(result.trace.mean, 2) if result else 0,
                main_bonus_pct=round(100*result.uptime(group.index), 2) if result and group.rage_cost else "",
                gain=round(result.trace.gain_per_second, 3) if result else 0,
                spend=round(result.trace.spend_per_second, 3) if result else 0,
                decay=round(result.trace.loss_per_second, 3) if result else 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prior", type=Path, default=PROJECT_ROOT/"build/balance/final")
    parser.add_argument("--out", type=Path, default=PROJECT_ROOT/"build/rage/fixed.csv")
    parser.add_argument("--exact", action="store_true", help="Request each observed integer from PoB")
    args = parser.parse_args()
    # Native PoB can change the process directory while loading scripts.
    args.out = args.out.resolve()
    files = sorted(args.prior.resolve().glob("*-*.json"), key=lambda f: (f.stem[:2], int(f.stem[3:])))
    gd = load_game_data(auto_extract=False)
    worker = PoBWorker()
    rows = [replay(worker, gd, path, exact=args.exact) for path in files]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(rows)} fixed variants replayed")


if __name__ == "__main__":
    main()
