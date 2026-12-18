"""Prepare independent exact jewel inventory, or appraise frozen PoB exports after search."""
import argparse
from pathlib import Path
import json

from audit_discovery import load, reference
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.market_quotes import listing_book, appraisal

if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("snapshot", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--offers", type=Path, help="Independent league listings as a JSON array")
    p.add_argument("--files", type=Path, nargs="+", help="Saved PoB codes or reference JSON, only after search")
    p.add_argument("--skill")
    args = p.parse_args()
    if args.files and not args.skill:
        p.error("Provide --skill with --files")
    gd = load_game_data(auto_extract=False)
    econ = EconomySnapshot.from_dict(load(args.snapshot))
    book = {}
    if args.offers:
        bases = {b["name"] for b in gd.bases_by_type["Jewel"]}
        econ, book = listing_book(econ, load(args.offers), bases)
    if not args.files:
        if not args.offers:
            p.error("Provide --offers or --files")
        result = econ.to_dict()
    else:
        result = {}
        for file in args.files:
            if file.stem in result:
                p.error("Duplicate input filename")
            raw = load(file) if file.suffix == ".json" else {"code":file.read_text(encoding="ascii").strip()}
            build = reference(raw, args.skill)
            row = appraisal(build["gear"], build["groups"], gd, econ, book)
            result[file.stem] = row
            print(file.stem, {k:v for k,v in row.items() if k != "rows"})
    args.out.write_text(json.dumps(result,indent=2)+"\n",encoding="utf8")
