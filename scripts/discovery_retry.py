"""Replay a support rescreen only where the saved loadout was left unchanged by that pass."""
import argparse
from contextlib import closing
from pathlib import Path

from audit_discovery import load
from discovery_benchmark import table, dump
from discovery_gate import require, state
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.support_recovery import improve_links


def replay(folder, prices, out):
    current = state(prices)
    expected = load(folder/"environment.json")
    require(dict(current,engine_sha256=expected["engine_sha256"]) == expected, "Other inputs changed")
    plan = load(folder/"accepted/plans.json")
    out.mkdir(exist_ok=False)
    dump(out/"environment.json", current)
    gd = load_game_data(auto_extract=False)
    rows = []
    with closing(PoBWorker()) as worker:
        for seed in sorted(plan["selected"]):
            trial = load(folder/f"accepted/{seed}.json")
            dep = trial["discovery"]["dependencies"]
            task = plan["tasks"][str(seed)]
            e = trial["entry"]
            old = dep.get("setup_rescreen")
            if not old or any(r["reason"] == "selected" for r in dep["setup_rechecks"]):
                continue
            require(old["baseline"] == e["effective_dps"], "Changed incumbent")
            require(not task.get("blueprint") and not e["one_button"], "Locked trial")
            remaining = task["max_divines_override"] - e["estimated_divines"]
            log, screen = [], {}
            better = improve_links(worker, gd, trial["audit_spec"], gd.find_gem(e["main_skill"]),
                                   BUDGET_TIERS[e["budget_tier"]], EconomySnapshot.from_dict(task["economy"]),
                                   remaining, log, limit=old["limit"], rescreen=screen)
            dump(out/f"{seed}.json", dict(log=log,screen=screen,original=dep["setup_rechecks"],
                                         proposed=better[0] if better else None))
            require(screen["baseline"] == old["baseline"], "Recomputed baseline changed")
            def initial(events):
                return [(r["support"],r["replacing"],r["dps"],r["reason"]) for r in events
                        if not r.get("slot_recheck")]
            require(initial(log) == initial(dep["setup_rechecks"]), f"First choices differ for {seed}")
            winner = next((r for r in log if r["reason"] == "selected"), {})
            row = dict(seed=seed, extra_checks=sum(bool(r.get("slot_recheck")) for r in log),
                       before=e["effective_dps"], after=winner.get("dps",e["effective_dps"]),
                       ehp_before=e["total_ehp"], ehp_after=better[1].total_ehp if better else e["total_ehp"],
                       added=winner.get("support"), removed=winner.get("replacing"),
                       extra_spend=winner.get("price",0))
            require(row["extra_spend"] <= remaining and row["ehp_after"] >= row["ehp_before"], "Gate failure")
            print(row,flush=True)
            rows.append(row)
            table(out/"replay.csv",rows)
    require(current==state(prices), "Environment changed during replay")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("folder", "prices", "out"):
        parser.add_argument(key, type=Path)
    args = parser.parse_args()
    replay(args.folder.resolve(), args.prices.resolve(), args.out.resolve())
