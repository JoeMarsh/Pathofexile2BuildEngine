"""Run the saved public variants through native Rage probes and the shared action simulator."""
from __future__ import annotations

import argparse
import csv
import json
from concurrent.futures import ProcessPoolExecutor
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from xml.etree import ElementTree as ET

from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import decode_pob_code
from poe2_engine.rage_pricing import RageCurve
from poe2_engine.rotation_optimizer import mana_sustainability_factor
from poe2_engine.config import CACHE_DIR, PROJECT_ROOT
from poe2_engine.trainer import _get_worker_game_data


def audit(task):
    worker = PoBWorker()
    try:
        return _audit(task, worker)
    finally:
        worker.close()


def _audit(task, worker):
    row, path, trials, exact = task
    gd = _get_worker_game_data(str(CACHE_DIR))
    variant = json.loads(path.read_bytes())["variants"][row["mode"]]
    if abs(float(variant["dps"]) - float(row["card"])) >= 1:
        raise ValueError(f"{path.stem} no longer matches the reference card")
    original = ET.fromstring(decode_pob_code(variant["pobCode"]))

    snapshots = {}

    def probe(n):
        if n in snapshots:
            return snapshots[n]
        doc = deepcopy(original)
        doc.find("Config/ConfigSet/Input[@name='multiplierRage']").set("number", str(n))
        result = worker.evaluate_xml(ET.tostring(doc, encoding="unicode"))
        if not result.ok:
            raise ValueError(f"{path.stem} {row['mode']} at {n} Rage: {result.error}")
        result.group_witnesses = worker.witness_groups()
        snapshots[n] = result
        return result

    cap = int(row["cap"])
    ref = probe(cap)
    main = next(g for g in ref.group_witnesses if g.index == 1)
    curve = RageCurve(gd, gd.find_gem(ref.main_skill_name), main.gems[1:], ref, probe)
    if not curve.schedule or ref.stats.current_rage != cap or curve.schedule.kind != "shatter":
        raise ValueError(f"Missing native rotation for {path.stem}")
    index = curve.paid.shatter_group_index
    slam = next(g for g in ref.group_witnesses if g.index == index)
    if slam.gem_name != row["slam"]:
        raise ValueError(f"Different shatter partner for {path.stem}")
    # Reconstruct the prior wall-only mana and single stat-set controls
    # independently of the corrected rotation before reporting a difference.
    for n, key in [(cap, "full_rage"), (0, "zero_rage")]:
        ev, paid = curve.point(n)
        wall = next(w for w in ev.group_witnesses if w.index == 1)
        partner = next(w for w in ev.group_witnesses if w.index == index)
        stats = ev.stats
        eta, _ = mana_sustainability_factor(stats.mana_cost, stats.speed, 1, False, stats)
        base = wall.own_dps * paid.shatter_overlap / wall.speed + partner.own_dps / partner.speed
        legacy = base / (1 / wall.speed + 1 / partner.speed) * eta * (1 - float(row["utility"]))
        if abs(legacy - float(row[key])) >= 1:
            raise ValueError(f"Prior {key} drift for {path.stem}: {legacy}")
    zero = curve.point(0)[1].realized_paid_dps

    def direct(n):
        ev = probe(n)
        groups = [replace(w, own_dps=w.impact_dps or w.own_dps,
                          detonation_damage=0, detonation_limit=0, detonation_time=0)
                  if w.index == index else w for w in ev.group_witnesses]
        return replace(ev, group_witnesses=groups)

    first = curve.price(exact=exact, seconds=20, trials=trials)
    priced = curve.price(exact=exact, seconds=60, trials=trials)
    sustained = curve.price(exact=exact, seconds=150, warmup=30, trials=trials)
    gaps = curve.price(exact=exact, seconds=150, warmup=30, trials=trials, active_window=10, gap=6)
    impact = sustained
    if slam.detonation_damage > 0:
        direct_curve = RageCurve(gd, gd.find_gem(ref.main_skill_name), main.gems[1:], direct(cap), direct)
        impact = direct_curve.price(exact=exact, seconds=150, warmup=30, trials=trials)
    trace = sustained.trace
    schedule = curve.schedule
    cycle = schedule.cycle_seconds / schedule.indices.count(1)
    skipped = sum(a.skipped for a in trace.actions)
    eligible = sum(a.eligible*a.uses for a in trace.actions)
    demand = sum(a.cost*(1-a.skip_chance) for a in schedule.actions)/schedule.cycle_seconds
    for report in (first, priced, sustained, gaps, impact):
        t = report.trace
        diff = t.gain_per_second - t.loss_per_second - t.spend_per_second - t.overflow_per_second
        if abs(t.start + t.seconds*diff - t.end) > 1e-5:
            raise ValueError(f"Unbalanced Rage for {path.stem}")
    def pct(price, w):
        return round(price.uptime(w.index)*100, 2) if w.rage_cost else ""
    return dict(ascendancy=row["ascendancy"], mode=row["mode"], trigger=slam.gem_name,
                card=row["card"], full=round(curve.paid.realized_paid_dps), zero=round(zero),
                prior_full=row["full_rage"], prior_zero=row["zero_rage"],
                prior_sustained=row["prior_sustained"], without_detonations=round(impact.dps),
                impact_wall_pct=pct(impact, main), impact_slam_pct=pct(impact, slam),
                mana_wall=main.mana_cost, mana_partner=slam.mana_cost,
                extra_hit=round(slam.detonation_damage, 2), opening_20s=round(first.dps),
                cold_60s=round(priced.dps), sustained=round(sustained.dps),
                delta_pct=round(100*(sustained.factor-1), 2), gap_active=round(gaps.dps),
                gap_elapsed=round(gaps.dps*gaps.trace.active_seconds/gaps.trace.seconds),
                cap=cap, mean=round(trace.mean, 2), at_cap_pct=round(100*trace.cap_fraction, 2),
                wall_pct=pct(sustained, main), slam_pct=pct(sustained, slam),
                gap_wall_pct=pct(gaps, main), gap_slam_pct=pct(gaps, slam),
                cycle=round(cycle, 3), mana_factor=curve.paid.mana_throttle_mult,
                wall_gain=main.rage_on_hit, slam_gain=slam.rage_on_hit, ignite=main.rage_on_ignite,
                regen=ref.stats.rage_regen, delay=slam.detonation_time, limit=slam.detonation_limit,
                wall_cost=main.rage_cost, slam_cost=slam.rage_cost,
                skip_pct=round(100*skipped/eligible, 2) if eligible else "",
                gain_hits_s=round(trace.hit_rate, 3), gross_s=round(trace.gain_per_second, 3),
                demand_s=round(demand, 3), spend_s=round(trace.spend_per_second, 3),
                decay_s=round(trace.loss_per_second, 3), overflow_s=round(trace.overflow_per_second, 3),
                gap_decay_s=round(gaps.trace.loss_per_second, 3),
                first_ten=round(trace.time_to_ten, 2) if trace.time_to_ten is not None else "",
                first_cap=round(trace.time_to_cap, 2) if trace.time_to_cap is not None else "",
                reached_cap_pct=round(100*trace.reached_cap, 2), url=row["url"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=PROJECT_ROOT/"build/contact/walls.csv")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--trials", type=int, default=256)
    parser.add_argument("--exact", action="store_true", help="Request each observed integer from PoB")
    args = parser.parse_args()
    with (PROJECT_ROOT/"docs/research/balance-wall-rage.csv").open(encoding="utf-8-sig") as file:
        inputs = list(csv.DictReader(file))
    with (PROJECT_ROOT/"docs/research/rage-walls.csv").open(encoding="utf-8-sig") as file:
        previous = {r["url"]: r["sustained"] for r in csv.DictReader(file)}
    tasks = [(dict(r, prior_sustained=previous[r["url"]]), PROJECT_ROOT/"site/data/exports"/(r["url"].split("build=")[1].split("&")[0]+".json"),
              args.trials, args.exact) for r in inputs]
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        rows = list(pool.map(audit, tasks))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(rows)} variants with verified controls")


if __name__ == "__main__":
    main()
