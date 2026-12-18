"""Compare archived discovery scores to the latest independent native replay."""
import argparse
import csv
import json
from pathlib import Path


def rows(inputs):
    seen = set()
    for path in inputs:
        for result in json.loads(path.read_bytes()):
            identity = result["window"], result["seed"]
            if identity in seen:
                raise ValueError(f"Repeated archive entry {identity}")
            seen.add(identity)
            payment = result["payment"]
            buff = payment.get("setup_crit_buff", {})
            passed = bool(result["xml"] and payment and not result["issues"]
                          and not result["changed_slots"] and result["nodes"] and result["links"])
            old, current = result["original"], result["dps"]
            yield dict(window=identity[0], seed=identity[1], mode="as saved" if result.get("as_saved") else "migrated",
                       passed=passed, xml=result["xml"], cost_estimate=result["budget"], earlier_dps=old,
                       current_dps=current, change_pct=round((current / old - 1) * 100, 3) if old else "",
                       issues=" | ".join(result["issues"]), period=payment.get("period"),
                       life=payment.get("life"), mana=payment.get("mana"),
                       generator_crit_pct=buff.get("chance"), buff_share=buff.get("share"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("archives", nargs="+", type=Path)
    args = parser.parse_args()
    results = list(rows(args.archives))
    with args.output.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(results[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(results)
    print(sum(r["passed"] for r in results), "verified of", len(results))
