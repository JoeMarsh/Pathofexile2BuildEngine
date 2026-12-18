"""Export stat IDs and tier thresholds from the installed client for the Preview calculator."""
import argparse
import json
from pathlib import Path

from poe2_engine.game_index import GameIndex


def export(db):
    entries = []
    for hit in db.search("Affinity", table="Affinities", limit=10000):
        row = db.row("Affinities", hit["rid"])
        tag = db.row("Tags", db.row("AffinityTypes", row["AffinityType"])["Tag"])["Id"]
        count = db.row("AffinityTiers", row["AffinityTier"])["BonusCount"]
        effects = []
        for i in range(1, count + 1):
            stat = db.row("Stats", row[f"Stat{i}"])["Id"]
            effects.append("{ [" + json.dumps(stat) + "] = " + str(row[f"Value{i}"]) + " }")
        entries.append("\t[" + json.dumps(row["Id"].lower()) + "] = { tag = " + json.dumps(tag)
                       + ", " + ", ".join(effects) + " },")
    if not entries:
        raise ValueError("Rebuild the game index with the Affinities tables")
    return "-- Generated from the game Affinities and AffinityTypes tables.\nreturn {\n" + "\n".join(sorted(entries)) + "\n}\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with GameIndex(args.db) as db:
        args.output.write_text(export(db), encoding="utf-8")
