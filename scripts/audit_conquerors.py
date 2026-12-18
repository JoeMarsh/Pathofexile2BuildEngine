"""Replay the ranked catalog exports and optionally run isolated endgame episodes.

The popularity snapshot is offline. No leaderboard, archive or campaign is updated.
"""
import argparse
import csv
import json
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ProcessPoolExecutor
from contextlib import chdir, closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from poe2_engine.config import BUDGET_TIERS, CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.optimizer import enumerate_archetypes
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import decode_pob_code, encode_pob_code
from poe2_engine.site_exporter import _reconstruct_spec_and_gear
from poe2_engine.trainer import (
    ArchiveEntry, _parallel_episode_entrypoint, archive_path_for_budget,
    fit_off_attribute_gem_levels, sync_main_skill_stat_set,
)
from poe2_engine.verifier import verify_build_spec

ECONOMY = EconomySnapshot("Standard", 0, 457.7)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def restored_partner(entry, spec, groups):
    """Distinguish a rejected combo partner from a separately verified utility group."""
    if not entry.pruned_partner:
        return False
    matches = [g for g in groups if g.find("Gem") is not None
               and g.find("Gem").get("nameSpec") == entry.pruned_partner]
    if not matches:
        return False
    if len(matches) != 1 or matches[0].get("includeInFullDPS") == "true":
        return True
    names = [g.get("nameSpec") for g in matches[0].findall("Gem") if g.get("enabled") != "false"]
    return not any(
        saved in spec["skills"] and saved.get("enabled") and not saved.get("includeInFullDPS")
        and [g["name"] for g in saved["gems"] if g.get("enabled", True)] == names
        for saved in entry.mark_herald_groups or ()
    )


def check_trial_stats(label, expected, actual):
    """Include the original trial in the comparison. A lossy reconstruction can round-trip perfectly."""
    for field in ("effective_dps", "life", "energy_shield", "spirit_unreserved"):
        observed = getattr(actual, field)
        if abs(observed - expected[field]) >= (1 if field == "effective_dps" else 0.01):
            raise ValueError(f"{label} changed {field} from {expected[field]} to {observed}")


def bundle_candidates(out, checks, gd):
    """Reconstruct each isolated trial and verify its share code before writing the ZIP."""
    codes = {}
    exports = []
    with chdir(Path.cwd()), closing(PoBWorker()) as worker:
        for check in checks:
            label = f"{check['league']}-{check['rank']}"
            result = read_json(out / f"{label}.json")
            entry = ArchiveEntry.from_dict(result["entry"])
            if entry.archetype_key != check["pair"] or not entry.verified:
                raise ValueError(f"{label} requires a verified trial for {check['pair']}")
            gem = gd.find_gem(entry.main_skill)
            spec = result.get("audit_spec")
            if not spec:
                spec, _, _, _ = _reconstruct_spec_and_gear(
                    gd, ECONOMY, entry, "endgame", False, include_exports=False
                )
                spec, _, _ = fit_off_attribute_gem_levels(worker, gd, spec, worker.evaluate_spec(spec))
            report = verify_build_spec(
                worker, gd, spec, gem, tier=BUDGET_TIERS["endgame"], inspect_roundtrip_xml=True
            )
            if not (report.valid and report.xml_roundtrip_checked and report.xml_roundtrip_ok):
                raise ValueError(f"{label} failed mechanical verification {report.hard_violations}")
            if not result.get("audit_spec"):
                spec.update(config=report.witnessed_config)
                sync_main_skill_stat_set(spec, gem, entry.offense_profile, gd)
            spec.update(includeExports=True)
            exported = worker.evaluate_spec(spec)
            if not exported.ok or not exported.pob_xml:
                raise ValueError(f"{label} could not export {exported.error}")
            code = encode_pob_code(exported.pob_xml)
            xml = decode_pob_code(code)
            groups = [g for g in ET.fromstring(xml).findall(".//Skill") if g.get("enabled") != "false"]
            if not any(
                g.get("includeInFullDPS") == "true" and any(
                    gem.get("nameSpec") == entry.main_skill and gem.get("enabled") != "false"
                    for gem in g.findall("Gem")
                ) for g in groups
            ):
                raise ValueError(f"{label} missing main skill in Full DPS")
            if restored_partner(entry, spec, groups):
                raise ValueError(f"{label} restored a rejected partner as an active group")
            imported = worker.evaluate_xml(xml)
            if not (imported.ok and imported.stats.spirit_unreserved >= 0
                    and imported.stats.effective_dps > 0
                    and abs(imported.stats.effective_dps - exported.stats.effective_dps) < 1):
                raise ValueError(f"{label} could not reproduce its exported DPS and Spirit")
            name = f"{check['league']}-{int(check['rank']):02} {entry.ascendancy_name} {entry.main_skill}"
            codes[name + ".txt"] = code
            if "map_inputs" in result:
                boss = result.get("pob_stats", result["map_inputs"]["boss"])
                check_trial_stats(label, boss, imported.stats)
                exports.append(dict(
                    build=label, trial_pob_dps=round(boss["effective_dps"]),
                    imported_pob_dps=round(imported.stats.effective_dps),
                    trial_life=round(boss["life"]), imported_life=round(imported.stats.life),
                    trial_es=round(boss["energy_shield"]), imported_es=round(imported.stats.energy_shield),
                    trial_free_spirit=boss["spirit_unreserved"], imported_free_spirit=imported.stats.spirit_unreserved,
                ))
            print(name, round(imported.stats.effective_dps), flush=True)
    if exports:
        with (out / "exports.csv").open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=list(exports[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(exports)
    with zipfile.ZipFile(out / "preview-candidates.zip", "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("README.txt", (
            "Import each text code into the patched PoB2 Preview used for this run. SC and HC describe search "
            "objectives. These are isolated test candidates. Check deathless and stress results before use. "
            "See engine-comparison.csv for trial results. Validation rates use 1,000 maps where provided. "
            "Rage in each code is a static snapshot. The engine weights damage across actual uses. The codes describe the boss setup. Separate map clear rotations are simulation inputs.\n"
        ))
        archive.write(out / "comparison.csv", "engine-comparison.csv")
        if exports:
            archive.write(out / "exports.csv", "exports.csv")
        for filename, code in codes.items():
            archive.writestr(filename, code)


def replay(worker, bid, mode, row):
    export = read_json(ROOT / "site/data/exports" / f"{bid}.json")
    variant = export["variants"][mode]
    xml = decode_pob_code(variant.get("pobCode") or export["pobCode"])
    result = worker.evaluate_xml(xml)
    if not result.ok:
        raise RuntimeError(f"{bid}: {result.error}")
    stats = result.stats
    root = ET.fromstring(xml)
    skills = root.find("Skills")
    active = skills.find(f"SkillSet[@id='{skills.get('activeSkillSet')}']")
    groups = [
        [g.get("nameSpec") for g in group.findall("Gem") if g.get("enabled") != "false"]
        for group in active.findall("Skill") if group.get("enabled") != "false"
    ]
    main = next((g for g in groups if row["main_skill"] in g), [])
    names = {name for group in groups for name in group}
    top_links = re.findall(r"(?:^|, )(.+?) \d+%", row["linked_gems"])
    parry = root.find(".//Input[@name='parryActive'][@boolean='true']")
    without_parry = ""
    if parry is not None and "Engage" in names:
        parry.set("boolean", "false")
        probe = worker.evaluate_xml(ET.tostring(root, encoding="unicode"))
        if not probe.ok:
            raise RuntimeError(probe.error)
        without_parry = round(probe.stats.effective_dps)
    return dict(
        catalog_id=bid, catalog_pob_dps=round(variant["pobDps"]),
        replay_pob_dps=round(stats.effective_dps), without_parry=without_parry,
        life=round(stats.life), es=round(stats.energy_shield),
        weapon=stats.equipped_weapon1_type, free_spirit=stats.spirit_unreserved,
        attribute_deficit=max(0, stats.req_str - stats.str_val, stats.req_dex - stats.dex_val,
                              stats.req_int - stats.int_val),
        stress=variant["hcStressPassed"], all_hc=variant["allHcScenariosPassed"],
        matching_links=", ".join(n for n in top_links if n in main),
        active_gems=", ".join(g[0] for g in groups if g and g[0]),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", action="store_true", help="Run one fresh 12-step episode per ranked row")
    parser.add_argument("--bundle", action="store_true", help="Verify and package trials from --probe")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--map-runs", type=int, default=0, help="Give every probe the same T15 budget after screening")
    parser.add_argument("--seed", type=int, default=125, help="Build search seed, independent of simulation seeds")
    parser.add_argument("--output", type=Path, default=ROOT / "build/conquerors")
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    with (ROOT / "docs/research/ninja-top20.csv").open(encoding="utf-8") as file:
        rows = [r for r in csv.DictReader(file) if r["rank"]]
    if args.bundle and not args.probe:
        with (out / "comparison.csv").open(encoding="utf-8") as file:
            saved = list(csv.DictReader(file))
        if [(r["league"], r["rank"], r["pair"]) for r in saved] != [
            (r["league"], r["rank"], r["ascendancy"] + "::" + r["main_skill"]) for r in rows
        ]:
            raise ValueError("Saved comparison does not match the ranked pairs. Run --probe first.")
        return bundle_candidates(out, saved, load_game_data(auto_extract=False))
    builds = read_json(ROOT / "site/data/builds_index.json")["builds"]
    bids = {b["archetypeKey"]: bid for bid, b in builds.items() if not bid.startswith("1b_")}
    for bid, build in builds.items():
        bids.setdefault(build["archetypeKey"], bid)
    archives = {}
    for mode in ("softcore", "hardcore"):
        path = archive_path_for_budget("endgame", playstyle=mode)
        if path.exists():
            archives[mode] = read_json(path)
    gd = load_game_data(auto_extract=False)
    eligible = {f"{a.name}::{g.name}": c.id for c, a, g in enumerate_archetypes(gd)}
    checks, tasks = [], []
    with chdir(Path.cwd()), closing(PoBWorker()) as worker:
        for row in rows:
            key = row["ascendancy"] + "::" + row["main_skill"]
            mode = "hardcore" if row["league"] == "HC" else "softcore"
            archive = archives.get(mode)
            check = dict(league=row["league"], rank=row["rank"], pair=key, eligible=key in eligible,
                         pulls=archive["arm_pulls"].get(key, 0) if archive else "")
            if key in bids:
                check.update(replay(worker, bids[key], mode, row))
            checks.append(check)
            if args.probe:
                if key not in eligible:
                    raise ValueError(f"{key} unavailable. Check Preview and re-extract the gem cache.")
                tasks.append(dict(
                    cache_dir=str(CACHE_DIR), ep_idx=1, arm_key=key, class_id=eligible[key],
                    ascendancy_name=row["ascendancy"], main_skill=row["main_skill"],
                    budget_name="endgame", mode="explore", tree_iterations=12, playstyle=mode,
                    seed=args.seed, audit_map_runs=args.map_runs, economy=ECONOMY.to_dict(),
                ))
    if tasks:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            for check, result in zip(checks, pool.map(_parallel_episode_entrypoint, tasks)):
                if not result["ok"]:
                    raise RuntimeError(result["error"])
                entry = result["entry"]
                check.update(probe_dps=round(entry["effective_dps"]), verified=entry["verified"],
                             issues=", ".join(entry["verification_violations"]),
                             probe_map_survival=entry["map_survival_rate"],
                             probe_hc_stress=entry["hc_stress_passed"],
                             probe_boss_deathless=entry["pinnacle_deathless_rate"],
                             probe_supports=", ".join(entry["supports"]),
                             probe_partner=entry["combo_partner"],
                             pruned=result["verification"]["pruned_partner"],
                             probe_clear=entry["clear_skill"],
                             probe_offense=entry["offense_profile"],
                             probe_defense=entry["defense_profile"])
                name = f"{check['league']}-{check['rank']}.json"
                (out / name).write_text(json.dumps(result, indent=2), encoding="utf-8")
                if args.map_runs:
                    report = result["sim"]["t15_map"]
                    check.update(screen_deathless=result["screen"]["t15_map"]["deathless_rate"],
                                 probe_completion=report["completion_rate"], map_runs=args.map_runs,
                                 **report["first_failure_counts"])
                print(name, entry["verified"], entry["map_survival_rate"], flush=True)
    fields = dict.fromkeys(k for check in checks for k in check)
    with (out / "comparison.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(fields))
        writer.writeheader()
        writer.writerows(checks)
    if args.bundle:
        bundle_candidates(out, checks, gd)


if __name__ == "__main__":
    main()
