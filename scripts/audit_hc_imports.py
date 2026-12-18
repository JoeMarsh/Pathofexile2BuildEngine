"""Replay local public poe.ninja PoB exports, preserving their gear, levels and trees."""
from __future__ import annotations

import argparse
import json
from copy import deepcopy
from dataclasses import asdict, replace
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import xml.etree.ElementTree as ET

from audit_conquerors import ROOT
from audit_t15 import write_rows
from hc_melee_import import melee_import, xml_attack
from poe2_engine.trigger_rotation import triggered_stats
from poe2_engine.granted_synergies import _role
from poe2_engine.gas_rotation import gas_parts, paid_ground_stats
from poe2_engine.config import HONEST_BOSS_CONFIG
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.pob_xml import decode_pob_code
from poe2_engine.rotation_optimizer import rare_rotation_stats
from poe2_engine.sim import simulate_map_suite

FOCUS = {"bv": "Blade Vortex", "gas": "Gas Arrow", "trap": "Shrapnel Trap",
         "freezing": "Freezing Trap", "sunder": "Sunder", "perforate": "Perforate",
         "cyclone": "Cyclone", "sc-cyclone": "Cyclone"}


def select_part(gem, index):
    for child in list(gem):
        if child.tag in ("StatSetIndex", "StatSetCalcsIndex"):
            gem.remove(child)
    for tag in ("StatSetIndex", "StatSetCalcsIndex"):
        ET.SubElement(gem, tag, grantedEffect=gem.get("skillId"), index=str(index))


def normalize(root, skill):
    groups = root.find("Skills/SkillSet")
    assert groups.get("id") == root.find("Skills").get("activeSkillSet")
    # poe.ninja serializes a supported group and an unlinked, source-bound
    # group separately. Only merge unambiguous exact skill-id matches.
    for source in list(groups):
        if not source.get("source") or len(source) != 1 or not source[0].get("skillId"):
            continue
        peers = [g for g in groups if not g.get("source") and len(g)
                 and g[0].get("skillId") == source[0].get("skillId")]
        if len(peers) == 1:
            peer = peers[0]
            for key in ("source", "slot", "set1", "set2", "set3"):
                if key in source.attrib:
                    peer.set(key, source.get(key))
            groups.remove(source)
    main = max((g for g in groups if len(g) and g[0].get("nameSpec") == skill
                and g.get("enabled") == "true"), key=len)
    root.find("Build").set("mainSocketGroup", str(list(groups).index(main) + 1))
    items = root.find("Items/ItemSet")
    sets = [str(i) for i, suffix in enumerate(("", " Swap", " Set 3"), 1)
            if main.get(f"set{i}") == "true" and
            items.find(f"Slot[@name='Weapon 1{suffix}']").get("itemId") != "0"]
    for group in groups:
        group.set("includeInFullDPS", "true" if group is main else "false")
        if not len(group):
            continue
        name = group[0].get("nameSpec")
        if name in ("Blazing Vortex", "Herald of Chayula", "Blade Vortex"):
            select_part(group[0], 2)
        if name == "Blazing Vortex" and skill == "Gas Arrow":
            sets = [s for s in sets if group.get("set" + s) == "true"]
    chosen = root.find("Items").get("weaponSet")
    if chosen not in sets:
        chosen = sets[0]
    for node in (root.find("Items"), items):
        node.set("weaponSet", chosen)
    cfg = root.find("Config/ConfigSet")
    for item in list(cfg):
        if not item.get("name", "").startswith(("quest", "resistancePenalty", "DisableEHPGainOnBlock")):
            cfg.remove(item)
    return main, chosen


def evaluate(worker, root, config):
    cfg = root.find("Config/ConfigSet")
    extra = []
    for key, value in config.items():
        attr = "boolean" if isinstance(value, bool) else "string" if isinstance(value, str) else "number"
        extra.append(ET.SubElement(cfg, "Input", name=key, **{attr: str(value).lower() if attr == "boolean" else str(value)}))
    raw = worker.inspect_xml(ET.tostring(root, encoding="unicode"))
    for item in extra:
        cfg.remove(item)
    ev = EvaluationResult.from_raw(raw)
    if not ev.ok:
        raise ValueError(ev.error)
    if not ev.group_witnesses:
        ev.group_witnesses = worker.witness_groups()
    return ev, raw["inspection"]


def replay(st, pack, gem, runs, profile="waystone_t15_juiced"):
    return simulate_map_suite(pack, profile=profile, main_gem=gem, boss_stats=st,
                              rare_stats=rare_rotation_stats(st, gem, 1.0), playstyle="hardcore",
                              runs=runs, seed=3700123)


def run(worker, gd, path, skill, runs, capture=None):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    doc = decode_pob_code(data["code"])
    default = worker.evaluate_xml(doc)
    root = ET.fromstring(doc)
    main, chosen = normalize(root, skill)
    gem = gd.find_gem(skill)
    boss, inspection = evaluate(worker, root, HONEST_BOSS_CONFIG)
    if boss.main_skill_name != skill or boss.active_weapon_set != int(chosen):
        raise ValueError(f"{path.stem} wrong skill or set {boss.main_skill_name} {boss.active_weapon_set}")
    original_spirit = boss.stats.spirit_unreserved
    raw = boss.stats
    pack_cfg = {"enemyIsBoss": "None", "enemyLevel": 82}
    raw_pack, _ = evaluate(worker, root, pack_cfg)
    as_equipped = replay(raw, raw_pack.stats, gem, runs)
    removed = []
    # Public snapshots often have every aura enabled on every weapon set.
    # Disable optional reservations only, largest first, logging every change.
    groups = root.find("Skills/SkillSet")
    for group in sorted(groups, key=lambda g: getattr(gd.gems_by_name.get(g[0].get("nameSpec")), "spirit_cost", 0)
                        if len(g) else 0, reverse=True):
        if boss.stats.spirit_unreserved >= 0:
            break
        if not len(group) or group is main or group.get("source") or group.get("set"+chosen) == "false":
            continue
        name = group[0].get("nameSpec")
        obj = gd.gems_by_name.get(name)
        if not obj or "persistent" not in obj.tags or group.get("enabled") == "false":
            continue
        group.set("enabled", "false")
        candidate = worker.evaluate_xml(ET.tostring(root, encoding="unicode"))
        if candidate.ok and candidate.stats.spirit_unreserved > boss.stats.spirit_unreserved:
            removed.append(name)
            boss = candidate
        else:
            group.set("enabled", "true")
    if removed:
        boss, inspection = evaluate(worker, root, HONEST_BOSS_CONFIG)
    pack = evaluate(worker, root, pack_cfg)[0] if removed else raw_pack
    if pack.stats.spirit_unreserved < 0 or boss.stats.spirit_unreserved < 0:
        raise ValueError(f"{path.stem} has unresolved reservations")
    baseline = replay(boss.stats, pack.stats, gem, runs)
    plain = boss.stats.effective_dps

    def probe(base, weapon=None, payoff=None):
        def calc(extra, active):
            doc = deepcopy(root)
            if weapon:
                for node in doc.find("Items"), doc.find("Items/ItemSet"):
                    node.set("weaponSet", str(weapon))
                doc.find("Build").set("mainSocketGroup", str(payoff))
            if active:
                for g in doc.find("Skills/SkillSet"):
                    if len(g) and g[0].get("nameSpec") == active:
                        g.set("mainActiveSkill", "2")
                        g.set("mainActiveSkillCalcs", "2")
            result, info = evaluate(worker, doc, {**base, **extra})
            if weapon and info.get("disabledItemSlots"):
                return replace(result, ok=False)
            return result
        return calc

    def other_payoffs(base):
        for i, g in enumerate(root.find("Skills/SkillSet"), 1):
            obj = gd.gems_by_name.get(g[0].get("nameSpec")) if len(g) else None
            if not obj or g.get("enabled") == "false" or _role(gem, obj) != "decay":
                continue
            for weapon, suffix in enumerate(("", " Swap", " Set 3"), 1):
                slot = root.find(f"Items/ItemSet/Slot[@name='Weapon 1{suffix}']")
                if (weapon != boss.active_weapon_set and g.get(f"set{weapon}") == "true"
                        and slot is not None and slot.get("itemId", "0") != "0"):
                    yield weapon, probe(base, weapon, i)

    if "melee" in gem.tags:
        boss, mult, notes = melee_import(worker, gd, root, main, gem, boss, evaluate)
        st = replace(boss.stats, effective_dps=boss.stats.effective_dps * mult)
        supports = [g for entry in main[1:] if entry.get("enabled") != "false"
                    and (g := gd.support_gems_by_name.get(entry.get("nameSpec")))]
        clear, pack_notes = xml_attack(worker, root, gem, supports, pack, pack_cfg, evaluate, pack=True)
    else:
        st, notes = triggered_stats(gd, gem, boss, probe(HONEST_BOSS_CONFIG),
                                    payoff_probes=other_payoffs(HONEST_BOSS_CONFIG))
        clear, pack_notes = triggered_stats(gd, gem, pack, probe(pack_cfg), pack=True,
                                            payoff_probes=other_payoffs(pack_cfg))
    sensitivity = no_contact = ""
    parts = gas_parts(gd, gem)
    if parts:
        # Keep a no-contact control and an instantaneous upper scenario.
        no_contact = round(replay(st, clear, gem, runs).deathless_rate * runs)
        select_part(main[0], parts[0])
        cloud, _ = evaluate(worker, root, HONEST_BOSS_CONFIG)
        cloud_pack, _ = evaluate(worker, root, pack_cfg)
        select_part(main[0], parts[1])
        blast, _ = evaluate(worker, root, HONEST_BOSS_CONFIG)
        blast_pack, _ = evaluate(worker, root, pack_cfg)
        paid, contact = paid_ground_stats(gd, gem, boss, cloud, blast)
        if contact:
            st, notes = paid, contact
        paid_pack, contact_pack = paid_ground_stats(gd, gem, pack, cloud_pack, blast_pack, pack=True)
        if contact_pack:
            clear, pack_notes = paid_pack, contact_pack
        blast_clear, _ = triggered_stats(gd, gem, blast_pack, probe(pack_cfg), pack=True)
        extreme = replay(blast.stats, blast_clear, gem, runs)
        sensitivity = round(extreme.deathless_rate * runs)
    rep = replay(st, clear, gem, runs)
    if capture is not None:
        capture.mkdir(exist_ok=True, parents=True)
        name = path.stem + "-" + skill.replace(" ", "-") + ".json"
        (capture / name).write_text(json.dumps({
            "entry": {"main_skill": skill, "playstyle": "hardcore"},
            "map_inputs": {"pack": asdict(clear), "boss": asdict(st),
                           "rare": asdict(rare_rotation_stats(st, gem, 1.0)),
                           "clear": "", "rotation": 1.0},
        }), encoding="utf-8")
    normal = replay(st, clear, gem, runs, profile="waystone_t15")
    print(path.stem, skill, chosen, original_spirit, removed, st.spirit_unreserved, round(plain),
          round(st.effective_dps), notes, pack_notes, rep.deathless_rate, flush=True)
    return dict(export=path.stem, league="SC" if path.stem.startswith("sc-") else "HC",
                level=boss.character_level, ascendancy=boss.ascendancy_name, skill=skill,
                default=default.main_skill_name, selected=boss.main_skill_name, weapon_set=boss.active_weapon_set,
                dropped_slots=len(inspection.get("droppedSlots", [])), dropped_nodes=len(inspection.get("droppedNodes", [])),
                original_spirit=original_spirit, reservations_off=", ".join(removed), spirit=st.spirit_unreserved,
                disabled_slots=", ".join(inspection.get("disabledItemSlots", [])), raw_dps=round(raw.effective_dps),
                base_dps=round(plain), dps=round(st.effective_dps), boss_setup=notes, pack_setup=pack_notes,
                pack_dps=round(clear.effective_dps), runs=runs, before_reservation_fix=round(as_equipped.deathless_rate * runs),
                baseline=round(baseline.deathless_rate * runs), ehp=round(st.total_ehp), deathless=round(rep.deathless_rate * runs),
                normal_t15=round(normal.deathless_rate * runs), no_ground_contact=no_contact,
                assume_gas_explosion=sensitivity,
                **rep.first_failure_counts, supports=", ".join(g.get("nameSpec") for g in main[1:]), url=data["url"])


def process(args):
    from poe2_engine.pob_runtime import _get_process_worker
    from poe2_engine.trainer import _get_worker_game_data
    from poe2_engine.config import CACHE_DIR
    gd = _get_worker_game_data(str(CACHE_DIR))
    return run(_get_process_worker(), gd, *args)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--imports", type=Path, default=ROOT / "build/ladder")
    parser.add_argument("--out", type=Path, default=ROOT / "build/imports.csv")
    parser.add_argument("--runs", type=int, default=1000)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--alternates", action="store_true")
    parser.add_argument("--capture", type=Path, help="Save the final inputs for independent seed replays")
    args = parser.parse_args()
    if args.capture:
        args.capture = args.capture.resolve()
    files, out = sorted(args.imports.resolve().glob("*.json")), args.out.resolve()
    tasks = [(f, FOCUS[f.stem.rsplit("-", 1)[0]], args.runs) for f in files]
    tasks.append((next(f for f in files if f.stem == "trap-1"), FOCUS["freezing"], args.runs))
    if args.alternates:
        alternatives = {"sunder-1": "Earthshatter", "sunder-2": "Earthshatter",
                        "perforate-1": "Eviscerate", "perforate-2": "Stampede",
                        "cyclone-1": "Bloodied Blade", "cyclone-2": "Rending Dash",
                        "sc-cyclone-1": "Eviscerate", "sc-cyclone-2": "Eviscerate",
                        "trap-1": "Cluster Trap", "freezing-2": "Shrapnel Trap"}
        tasks = [(f, alternatives[f.stem], args.runs) for f in files if f.stem in alternatives]
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        write_rows(out, list(pool.map(process, [(*t, args.capture) for t in tasks])))
