"""Recreate each archive entry from its verified candidate, then rebuild it without the audit spec."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

from poe2_engine.config import BUDGET_TIERS
from poe2_engine.charge_cycle import needs_frenzy
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import cap_charms_to_belt
from poe2_engine.jewel_search import verify_sockets
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import encode_pob_code
from poe2_engine.site_exporter import _reconstruct_spec_and_gear
from poe2_engine.trainer import ArchiveEntry, preserve_verified_loadout
from poe2_engine.verifier import verify_build_spec


def summarize(spec):
    items = {it["slot"]: it["raw"].strip() for it in spec["items"]}
    skills = [[(g["name"], g.get("level", 1), g.get("quality", 0)) for g in group["gems"]
               if g.get("enabled", True)] for group in spec["skills"] if group.get("enabled", True)]
    return items, skills


def replay_socket_dps(worker, gd, spec, entry):
    """Match the trainer's time-weighted objective without selecting a new setup."""
    from poe2_engine.mark_search import HONEST_BOSS_CONFIG, ICE, MARKS, THUNDER, measure_socket_setup, saved_sockets

    candidate = deepcopy(spec)
    groups = saved_sockets(candidate["skills"])
    names = [g["gems"][0]["name"] for g in groups]
    mark = next((name for name in names if name in MARKS), "")
    herald = next((name for name in names if name in (ICE, THUNDER)), "")
    candidate.update(config=dict(HONEST_BOSS_CONFIG), includeGroupWitness=True)
    loaded = worker.evaluate_spec(candidate)
    if not loaded.ok:
        return None
    supports = [gd.support_gems_by_name[name] for name in entry.supports]
    measured = measure_socket_setup(worker, gd, candidate, gd.find_gem(entry.main_skill), supports,
                                    entry.one_button, loaded.main_skill_name, mark=mark, herald=herald)
    # select_mark_herald stores the weighted trial to the nearest whole DPS.
    return round(measured[1]) if measured else None


def check(worker, gd, econ, path, out, *, as_saved=False):
    trial = json.loads(path.read_bytes())
    entry = ArchiveEntry.from_dict(trial["entry"])
    if not entry.verified:
        return dict(seed=path.stem, skipped=entry.verification_violations)
    original = deepcopy(trial["audit_spec"])
    def mapping(s, key):
        return {str(k): str(v) for k, v in (s.get(key) or {}).items()}
    if not as_saved:
        original["items"] = cap_charms_to_belt(original["items"])
        preserve_verified_loadout(entry, original)
    restored = ArchiveEntry.from_dict(json.loads(json.dumps(entry.to_dict())))
    spec, gear, _, _ = _reconstruct_spec_and_gear(gd, econ, restored, entry.budget_tier, entry.one_button)
    items, links = summarize(original)
    back, skills = summarize(spec)
    needs_payment = bool(original.get("requireIndependentCharges") or entry.charge_setup
                         or needs_frenzy(gd, gd.find_gem(entry.main_skill)))
    if needs_payment:
        spec["requireIndependentCharges"] = True
    spec["config"] = {k: v for k, v in original["config"].items()
                      if k in ("enemyIsBoss", "enemyLevel", "enemyDistance", "enemyPhysicalReduction")}
    report = verify_build_spec(worker, gd, spec, gd.find_gem(entry.main_skill),
                               tier=BUDGET_TIERS[entry.budget_tier], inspect_roundtrip_xml=True)
    result = dict(window=path.parent.name, seed=path.stem, as_saved=as_saved,
                  budget=entry.estimated_divines, rare_tier=entry.rare_tier,
                  changed_slots=sorted(k for k in items.keys() | back.keys() if items.get(k) != back.get(k)),
                  links=links == skills, nodes=set(spec["nodes"]) == set(original["nodes"]),
                  bindings=all(mapping(spec,k) == mapping(original,k) for k in ("weaponSets", "attributeChoices")),
                  sockets=(spec.get("socketJewels") or {}) == (original.get("socketJewels") or {}),
                  original=entry.effective_dps, dps=report.witnessed_effective_dps, issues=report.hard_violations,
                  warnings=report.warnings, xml=report.xml_roundtrip_checked and report.xml_roundtrip_ok,
                  needs_payment=needs_payment, payment=report.charge_payment)
    if report.valid and entry.mark_herald_groups is not None:
        result["snapshot_dps"] = result["dps"]
        result["dps"] = replay_socket_dps(worker, gd, spec, entry)
        if result["dps"] is None:
            result["issues"] = [*result["issues"], "socket_price_unavailable"]
    if report.valid and result["xml"] and (not needs_payment or report.charge_payment):
        export_cfg = dict(report.witnessed_config)
        if entry.mark_herald_groups is not None and "conditionEnemyShocked" not in (original.get("config") or {}):
            export_cfg.pop("conditionEnemyShocked", None)
            export_cfg.pop("ShockStacks", None)
        spec.update(config=export_cfg, includeExports=True)
        ev = worker.evaluate_spec(spec)
        assert ev.ok
        if original.get("socketJewels"):
            result["sockets"] &= verify_sockets(ev.pob_xml, original["socketJewels"])
        (out / (path.stem + ".pob")).write_text(encode_pob_code(ev.pob_xml), encoding="ascii")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("quotes", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("trials", nargs="+", type=Path)
    parser.add_argument("--as-saved", action="store_true", help="Use the original archived entry without migration")
    args = parser.parse_args()
    gd = load_game_data(auto_extract=False)
    econ = EconomySnapshot.from_dict(json.loads(args.quotes.read_bytes()))
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    paths = [p.resolve() for p in args.trials]
    rows = []
    with closing(PoBWorker()) as worker:
        for path in paths:
            row = check(worker, gd, econ, path, out, as_saved=args.as_saved)
            rows.append(row)
            print({k: v for k, v in row.items() if k != "payment"}, flush=True)
            (out / "archive.json").write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    if args.as_saved and any(r.get("skipped") is not None or r["changed_slots"] or not r["links"]
                             or not r["nodes"] or not r["bindings"] or not r["sockets"] or not r["xml"] or r["issues"]
                             or (r["needs_payment"] and not r["payment"])
                             or any(x.startswith("xml_roundtrip_dps_drift") for x in r["warnings"])
                             or r["original"] != r["dps"] for r in rows):
        raise SystemExit("Archive verification failed. See archive.json for individual differences.")
