"""Resume each saved inventory order after the greedy pass, with all rolls available."""
from gap_inventory import inventory, load, Path, closing, argparse, EconomySnapshot, json, BUDGET_TIERS
from gap_inventory import replace, verify_build_spec, PoBWorker, load_game_data
from poe2_engine.jewel_search import refine_rolls


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for arg in ("trial", "refs", "quotes", "ranked", "output"):
        p.add_argument(arg, type=Path)
    args = p.parse_args()
    data = load(args.trial)
    e = data["entry"]
    gd = load_game_data(auto_extract=False)
    gem = gd.find_gem(e["main_skill"])
    tier = BUDGET_TIERS[e["budget_tier"]]
    quotes = EconomySnapshot.from_dict(load(args.quotes))
    offers = inventory(args.refs, gem.name, quotes)
    out = args.output.resolve()
    results = []
    rows = load(args.ranked)[1:]
    with closing(PoBWorker()) as worker:
        for row in rows:
            econ = replace(quotes, jewel_offers=offers if row["scenario"] == "inventory" else offers[::-1])
            spec = dict(data["audit_spec"], socketJewels=row["selected"])
            base = verify_build_spec(worker, gd, spec, gem, tier=tier, inspect_roundtrip_xml=True)
            assert base.valid and base.charge_payment and base.witnessed_effective_dps == row["dps"]
            acquired = {r["socket"]:r for r in row["trace"] if r["status"]=="selected"}
            log = []
            final, report, cost = refine_rolls(worker, gd, spec, gem, tier, econ, 800-e["estimated_divines"],
                                               base, row["nominal_increment"], acquired, log)
            results.append(dict(scenario=row["scenario"], dps=report.witnessed_effective_dps,
                                ehp=report.total_ehp, nominal_increment=cost, xml=report.xml_roundtrip_ok,
                                trace=log, selected=final["socketJewels"]))
            print(row["scenario"], results[-1]["dps"], results[-1]["ehp"], flush=True)
            out.write_text(json.dumps(results,indent=2)+"\n",encoding="utf-8")
    assert results[0]["selected"] == results[1]["selected"]
    assert results[0]["dps"] == results[1]["dps"]
