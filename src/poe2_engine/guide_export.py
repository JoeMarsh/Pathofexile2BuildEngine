"""Export one validated route while preserving other variants and their URLs."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace
from copy import deepcopy

from .guide_progression import import_checkpoint
from .lifecycle_curve import is_hardcore_viable_stats, normalize_catalog_power_curves
from .pob_xml import encode_pob_code, decode_pob_code
from .site_exporter import _parse_item_summary, _attach_trade_links, _format_skill_groups


def _stats(st):
    return dict(pobDps=round(st.effective_dps), ehp=round(st.total_ehp),
                physMaxHit=round(st.phys_max_hit), eleMaxHit=round(st.min_ele_max_hit), chaosMaxHit=round(st.chaos_max_hit),
                life=st.life, es=st.energy_shield, fireRes=st.fire_res, coldRes=st.cold_res,
                lightningRes=st.lightning_res, chaosRes=st.chaos_res, evadePct=st.evade_chance,
                blockPct=st.block_chance, deflectPct=st.deflect_chance, critChance=round(st.crit_chance, 2),
                critMult=round(st.crit_multiplier, 2), speed=round(st.speed, 2),
                moveSpeedPct=round((st.move_speed_mod-1)*100), lifeRegen=st.life_regen, manaRegen=st.mana_regen,
                spirit=st.spirit, spiritUnreserved=st.spirit_unreserved)


def _suite(bench):
    suite, paid = bench["suite"], bench["payment"]
    p, m, stress = suite["pinnacle_boss"], suite["t15_map"], suite["hc_stress"]
    return dict(dps=round(paid["dps"]), bossKillPct=round(p["kill_rate"]*100, 1),
                bossFirstAttemptPct=round(p["first_attempt_rate"]*100, 1),
                bossDeathlessPct=round(p["deathless_rate"]*100, 1), bossTtk=p["kill_ttk_seconds"],
                bossKillTtk=p["kill_ttk_seconds"], bossKillsPerHour=p["kills_per_hour"],
                oneShotDeaths=p["one_shot_deaths"], mapsPerHour=m["completed_maps_per_elapsed_hour"],
                mapSurvivalPct=round(100*m["deathless_rate"], 1), mapDeathlessPct=round(100*m["deathless_rate"], 1),
                xpEfficiencyPct=round(m["xp_efficiency_factor"]*100), allHcScenariosPassed=m["all_hc_scenarios_passed"],
                hcStressPassed=stress["passed"], hcStressMargin=stress["margin_score"],
                manaPct=round(100*(1-paid["waiting"]/paid["seconds"]), 1),
                score=round(suite["combined_sim_score"], 2), simBosser=suite["bosser_sim_score"],
                simMapper=suite["mapper_sim_score"], simTank=suite["tank_sim_score"])


def validate_stage(worker, gd, stage, ev):
    code = stage["pobCode"]
    other = worker.evaluate_xml(decode_pob_code(code))
    if not other.ok or other.main_skill_name != stage["skill"]:
        raise ValueError(f"Import failed at level {stage['level']}: {other.error}")
    for key in ("effective_dps", "total_ehp", "life", "mana", "spirit_unreserved", "str_val", "dex_val", "int_val"):
        if abs(getattr(ev.stats, key)-getattr(other.stats, key)) > .01:
            raise ValueError(f"PoB import changed {key} at level {stage['level']}")
    parsed = import_checkpoint(stage)
    if parsed["attributeChoices"] != stage["attrChoices"]:
        raise ValueError("PoB attribute choices differ from the site")
    groups = [[x["name"] for x in group["gems"] if x.get("enabled", True)] for group in parsed["skills"]]
    if groups != [[x["name"], *x["supports"]] for x in stage["skillGroups"]]:
        raise ValueError("PoB skills differ from the site")
    build = stage["poe2BuildJson"]
    ids = {x["id"]: x for x in build["passives"]}
    for node in stage["nodes"]:
        if gd.nodes[node]["stringId"] not in ids:
            raise ValueError(f"Missing exported node {node}")
    for n, choice in stage["attrChoices"].items():
        node = gd.nodes[int(n)]
        name = next(o["name"] for o in node["options"] if o["index"] == int(choice))
        if ids[node["stringId"]].get("additional_text") != "Allocate " + name:
            raise ValueError(f"Missing attribute advice for {n} in .build")
    listed = {x["id"] for x in build["skills"]}
    if any(group["gems"][0]["id"] not in listed for group in parsed["skills"]):
        raise ValueError("Missing .build skill")


def advice(gd, row, check, *, switch_at, target, bench):
    stage, selection, spec = row["stage"], row["selection"], row["spec"]
    paid = bench["payment"] if bench else row.get("rotation")
    skill = stage["skill"]
    play, boss, notes = [], [], []
    cfg = spec["config"]
    label = skill
    clear = selection.get("starter")
    if clear:
        links = " and ".join(clear["supports"])
        play.append(f"Start with {clear['skill']} for packs. Add {links} as you find support gems." if links
                    else f"Start with {clear['skill']} for packs.")
    elif selection.get("clearSkill"):
        play.append(f"Use {selection['clearSkill']} to clear packs.")
    if check and "timedDps" in check:
        unlock = gd.gems_by_name[skill].unlock_level
        play.append(f"Add {skill} at level {unlock} for bosses. Dodge between attacks.")
        boss.append(f"Release on the perfect timing cue. Ordinary releases model {check['bossDps']:,.0f} DPS "
                    f"and perfect releases {check['timedDps']:,.0f}. Channeling costs {check['manaPerSecond']:.1f} "
                    f"mana/s against {check['manaRegen']:.1f} regen. Pause or use a mana flask.")
        label += " · timed release"
    if stage["pivotedFrom"] or clear:
        play.append(f"Switch to {target} from level {switch_at} once you have the gem and "
                    f"{row['targetWeapon']}. Keep {stage['pivotedFrom'] or skill} until then.")
        if row.get("requiresLeech"):
            play.append("Get a shield with a strong flat Armour roll and link Mana Leech first. Use two supports per skill until you add sockets.")
    if paid:
        label += " + " + paid["partner"]
        play.append(f"Place {skill} beside the pack and slam it with {paid['partner']} before it expires.")
        shield = next((g["raw"] for g in spec["items"] if g["slot"] == "Weapon 2" and "Shield" in g["raw"]), "")
        quality = re.search(r"Quality: [+]?(\d+)", shield)
        if quality and int(quality[1]) > 0:
            play.append(f"Use Armourer's Scraps to reach {quality[1]}% shield quality.")
        if paid["curse"]:
            boss.append(f"Refresh {paid['curse']} when it expires.")
        boss.append(f"Aim {paid['partner']} to hit both {skill} and the boss. "
                    f"Budget {paid['wall_cost']:.0f} + {paid['slam_cost']:.0f} mana. "
                    f"Wait for a safe opening if the boss moves.")
        if paid.get("extra_triggers"):
            boss.append(f"Set off further walls with {' and '.join(paid['extra_triggers'])} whenever they are ready.")
        if paid["has_break"]:
            boss.append(f"From zero Rage the replay averages {paid['mean_rage']:.1f} Rage "
                        f"and {100*paid['uptime']:.0f}% fully broken Armour.")
        if paid["slam_rage_cost"]:
            boss.append(f"{paid['partner']} can pay its Rage cost on {100*paid['impact_funded']:.0f}% of uses.")
        notes.append(f"Solo, no adds or flasks. Mana waits take {paid['waiting']:.1f}s per minute. "
                     "Each wall hits once. Stay close for the slam and delayed hits. Damage starts lower while Rage builds.")
    travel = selection.get("movement")
    if travel:
        cost = (f"{travel['manaPerSecond']:.0f} mana/s" if travel["manaPerSecond"] else f"{travel['mana']:.0f} mana")
        play.append(f"Use {travel['skill']} in short bursts to reposition ({cost}).")
    for item in spec["items"]:
        if item["slot"] == "Body Armour" and item["raw"].startswith("Rarity: NORMAL"):
            from .progression_gear import _normal_body_required
            if _normal_body_required(gd, spec["nodes"]):
                play.append("Wear NORMAL body armour after the first trial.")
        for line in item["raw"].splitlines():
            if "leech" in line.lower() and "as mana" in line.lower():
                notes.append(f"{item['slot']} supplies mana leech. Keep a mana leech support until your gear covers it.")
            if "to Spirit" in line:
                notes.append(f"The {item['slot'].lower()} adds Spirit. Delay optional links if Spirit is short.")
    if stage["spiritGems"]:
        play.append(f"Reserve {', '.join(stage['spiritGems'])} as Spirit becomes available.")
    if "Ring 3" in {g["slot"] for g in spec["items"]}:
        play.append("Equip the third ring only after unlocking its slot.")
    if check:
        notes.append(f"Campaign boss at area level {check['bossCheck']['areaLvl']}. "
                     "The benchmark uses provisional boss data and sampled hits.")
    else:
        notes.append(f"EHP uses a level {cfg.get('enemyLevel')} {cfg.get('enemyIsBoss')} enemy. "
                     "Campaign EHP uses a lower-level opponent.")
    if bench:
        p = bench["suite"]["pinnacle_boss"]
        fails = round(p["runs"]*(1-p["first_attempt_rate"]))
        notes.append(f"{fails} of {p['runs']:,} simulated pinnacles failed on the first attempt. "
                     f"With six-second gaps after ten seconds of contact, DPS falls to {bench['phased']['dps']:,.0f}.")
        if bench.get("miss") and bench["miss"]["dps"] < .95 * paid["dps"]:
            notes.append(f"If all delayed hits miss, sustained DPS falls to {bench['miss']['dps']:,.0f}.")
    return dict(playTip=" ".join(play), bossTip=" ".join(boss), feelLabel=label, assumptions=" ".join(notes))

def export_route(worker, gd, meta, export, mode, rows, checks, bench, *, switch_at, budgets=None):
    """Refresh a single playstyle from validated checkpoints and full encounter results."""
    routes = export.setdefault("routes", {})
    if len(rows) != len(routes.get(mode, export)["levelingStages"]):
        raise ValueError("Incomplete checkpoint series")
    end = rows[-1]
    target = end["stage"]["skill"]
    pivot = next(r for r in rows if r["stage"]["skill"] == target)
    weapon = " + ".join(pivot["selection"]["weapons"])
    stages = []
    variant = export["variants"][mode]
    for i, row in enumerate(rows, 1):
        spec, stage = row["spec"], deepcopy(row["stage"])
        for ws in (1, 2):
            stage[f"ws{ws}"] = [int(n) for n, k in spec.get("weaponSets", {}).items() if k == ws]
        for key in ("waystoneCheck", "bossCheck", "bossKillPct", "mapSurvivalPct", "mapsPerHour", "bossTtk",
                    "offPar", "defPar", "overallPar", "curveNote", "futureNodes", "futureChoices"):
            stage.pop(key, None)
        ev = worker.evaluate_spec(dict(spec, includeExports=True))
        if not ev.ok or not ev.pob_xml or not ev.poe2_build_json or not row["evidence"]["valid"]:
            raise ValueError(f"Unverified stage {i}")
        plan = json.loads(ev.poe2_build_json)
        power = _stats(ev.stats)
        stage.update(power, weaponType=" + ".join(row["selection"]["weapons"]), pobEhp=power["ehp"],
                     rawPobDps=power["pobDps"], pobCode=encode_pob_code(ev.pob_xml), poe2BuildJson=plan)
        stage["gearSlots"] = _attach_trade_links(
            [_parse_item_summary(item["raw"], item["slot"]) for item in spec["items"]],
            gd=gd, max_level=stage["level"], stage_tier=stage["gearTier"], drop_swaps=True)
        check = checks.get(i)
        if check:
            stage.update(bossCheck=check["bossCheck"], pobDps=round(check["bossDps"]),
                         clearDps=round(check["clearDps"]), benchmarkLabel=f"{check['boss']} · provisional campaign model")
        elif row is end or i in (budgets or {}):
            power.update(_suite(bench if row is end else budgets[i]))
            stage.update(pobDps=power["dps"], benchmarkLabel="Solo rotation with mana waits and timed impacts",
                         **{k: power[k] for k in ("bossKillPct", "mapSurvivalPct", "mapsPerHour", "bossTtk")})
        else:
            stage.update(pobDps=round(row["rotation"]["dps"]), benchmarkLabel="60s solo rotation including mana waits")
        advice_row = dict(row, targetWeapon=weapon, requiresLeech="Mana Leech" in pivot["stage"]["supports"])
        stage.update(advice(gd, advice_row, check, switch_at=switch_at, target=target,
                            bench=bench if row is end else None))
        plan.update(name=f"{meta['ascendancy']} - {stage['skill']} ({mode}, Lv {stage['level']})",
                    description=stage["playTip"]+" "+stage["bossTip"], author="PoE2 Build Engine")
        validate_stage(worker, gd, stage, ev)
        stages.append(stage)
    unique_items = [g for g in stage["gearSlots"] if g["rarity"].lower() == "unique"]
    power.update(divines=stage.get("divines", variant.get("divines", 0)), uniquesCount=len(unique_items))
    groups = _format_skill_groups(gd, spec["skills"], SimpleNamespace(main_skill=target))
    asc = [n for n in stage["nodes"] if gd.nodes[n].get("ascendancyName")]
    main = [n for n in stage["nodes"] if n not in asc and str(n) not in spec.get("weaponSets", {})]
    keystones = [n for n in main if gd.nodes[n].get("isKeystone")]
    stats = dict(power, mainNodes=main, ascNodes=asc, ws1Nodes=stage["ws1"], ws2Nodes=stage["ws2"],
                 attrChoices=stage["attrChoices"], uniques=unique_items, skillGroups=groups)
    passed = is_hardcore_viable_stats(power)
    # Discard cached searches tied to the previous gear, skills and tree.
    for field in ("loadouts", "markSearch", "mechanicCombos", "discovered_combo",
                  "stageTrees", "anoint", "anointNodeId", "ws1Label", "ws2Label", "ws2Skills"):
        variant.pop(field, None)
    if mode == "softcore":
        for field in ("loadouts", "markSearch", "mechanicCombos", "discovered_combo"):
            meta.pop(field, None)
    variant.update(stats, gearSlots=stage["gearSlots"], pobCode=stage["pobCode"],
                   rotationGuide=dict(feelLabel=stage["feelLabel"], clear=stage["playTip"], boss=stage["bossTip"]))
    checkpoints = {s["budgetKey"]: dict(dps=s["pobDps"], ehp=s["pobEhp"], physMaxHit=s["physMaxHit"],
                   eleMaxHit=s["eleMaxHit"], chaosMaxHit=s["chaosMaxHit"], divines=s.get("divines", 0),
                   uniquesCount=sum(g["rarity"].lower()=="unique" for g in s["gearSlots"]))
                   for s in stages if s.get("budgetKey")}
    for i, result in (budgets or {}).items():
        key = stages[i-1]["budgetKey"]
        checkpoint = checkpoints[key]
        checkpoint.update(_suite(result))
        checkpoint["hcViable"] = passed and is_hardcore_viable_stats(checkpoint, stage=key)
    checkpoints["endgame"] = dict(power, hcViable=passed)
    starter = rows[0]["selection"].get("starter", {}).get("skill") or stages[0]["skill"]
    info = dict(stats, startSkill=starter, mainSkill=target, weaponType=stage["weaponType"],
                pivotLevel=switch_at, unlockLevel=gd.gems_by_name[target].unlock_level,
                pivotCount=sum(bool(s["pivotedFrom"]) for s in stages), sameSkillStartToEnd=starter == target,
                endgameDps=power["dps"], endgameEhp=power["ehp"], endgameScore=power["score"], fitness=power["score"],
                keystoneNodes=keystones, keystones=[gd.nodes[n]["name"] for n in keystones],
                ascNotableNodes=[n for n in asc if gd.nodes[n].get("isNotable")],
                comboPartner=bench["payment"]["partner"], comboMechanic="wall_shatter", clearSkill="",
                starterViable=None, midViable=None, hcViable=passed, anoint=None, anointNodeId=None,
                ws2Skills=[g["gems"][0]["name"] for g in spec["skills"] if g.get("set2") and not g.get("set1")],
                ws1Label=weapon, ws2Label="Weapon Set 2")
    route = dict(levelingStages=stages, checkpoints=checkpoints, gearSlots=stage["gearSlots"],
                 pobCode=stage["pobCode"], poe2BuildJson=plan, metadata=info, nodeImpacts={})
    normalize_catalog_power_curves({meta["id"]: dict(info)}, {meta["id"]: route})
    if switch_at != pivot["stage"]["level"]:
        curve = route["powerCurve"]
        curve["spikes"] = [s for s in curve["spikes"] if "Pivots to" not in s]
        curve["spikes"].insert(0, f"Lv {switch_at} · {target} with the required gear")
    routes[mode] = route
    summary = meta["variantsSummary"][mode]
    meta["variantsSummary"][mode] = {k: power[k] for k in summary if k in power}
    if mode == "hardcore":
        meta["hcViable"] = export["variants"]["hc_viable"] = passed
        meta["hardcoreCheckpoints"] = checkpoints
        meta["hardcoreSummary"] = {k: info[k] for k in ("weaponType", "comboPartner", "comboMechanic",
            "startSkill", "pivotLevel", "unlockLevel", "sameSkillStartToEnd", "keystones", "anoint", "uniques",
            "ws1Label", "ws2Label", "ws2Skills")}
        meta["starterHcViable"] = checkpoints.get("starter", {}).get("hcViable", False)
        meta["midHcViable"] = checkpoints.get("mid_game", {}).get("hcViable", False)
    elif mode == "softcore":
        info["hcViable"] = meta.get("hcViable", False)
        export.update({k: v for k, v in route.items() if k != "metadata"})
        export["variants"]["balanced"] = deepcopy(variant)
        for k in info:
            if k in meta and k not in ("starterViable", "midViable"):
                meta[k] = info[k]
        meta.update(checkpoints=checkpoints, powerCurve=route["powerCurve"])
        if "balanced" in meta["variantsSummary"]:
            meta["variantsSummary"]["balanced"] = deepcopy(meta["variantsSummary"][mode])
    return route
