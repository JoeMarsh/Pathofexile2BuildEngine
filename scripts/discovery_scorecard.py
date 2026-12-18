"""Report first attempts for truly unseen families separately from previously touched builds."""
import argparse
import csv
import json
from pathlib import Path


def summarize(rows):
    seen = set()
    attempted = wins = repeated = technical = unresolved = 0
    families = []
    for row in rows:
        key = tuple(row[name].strip().casefold() for name in ("ascendancy", "skill"))
        if not all(key) or key in seen:
            raise ValueError(f"Missing or duplicate family {key}")
        seen.add(key)
        exposure, verdict = row["exposure"], row["first_pass"]
        if exposure not in ("pilot", "catalogue", "unseen"):
            raise ValueError(f"Unknown exposure for {key}")
        if verdict not in ("planned", "unresolved", "technical", "failed", "passed"):
            raise ValueError(f"Unknown outcome for {key}")

        def number(name):
            raw = row[name].strip()
            if raw and not raw.isdecimal():
                raise ValueError(f"Invalid {name} for {key}")
            return int(raw) if raw else None

        seeds = number("passing_seeds")
        counts = {part: number(part + "_fixes") for part in ("engine", "preview", "diagnostic")}
        if verdict == "planned":
            if seeds is not None or any(n is not None for n in counts.values()):
                raise ValueError(f"Planned family already has results {key}")
            continue
        if not row["record"].strip():
            raise ValueError(f"Missing evidence for {key}")
        if verdict == "passed" and (not seeds or counts["engine"] != 0 or counts["preview"] != 0):
            raise ValueError(f"Passing first attempts require evidence of a zero-fix seed {key}")
        families.append(dict(family=" / ".join((row["ascendancy"], row["skill"])),
                             exposure=exposure, first_pass=verdict, fixes=counts))
        if exposure == "unseen":
            attempted += 1
            wins += verdict == "passed"
            repeated += verdict == "passed" and seeds >= 2
            unresolved += verdict == "unresolved"
            technical += verdict == "technical"
    return dict(unseen_attempts=attempted, zero_fix=wins, repeatable=repeated,
                unresolved=unresolved, technical=technical,
                rate=wins / attempted if attempted else None, families=families)


if __name__ == "__main__":
    default = Path(__file__).resolve().parents[1] / "docs/research/discovery-transfer.csv"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path, nargs="?", default=default)
    with parser.parse_args().ledger.open(encoding="utf-8-sig", newline="") as stream:
        print(json.dumps(summarize(csv.DictReader(stream)), indent=2))
