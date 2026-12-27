"""Automated PoB2 Mechanical Coverage Audit & Reference PoB (poe.ninja/Maxroll) Diff Engine."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from poe2_engine.config import CACHE_DIR, HONEST_BOSS_CONFIG, POB_SRC
from poe2_engine.data_extractor import GameData
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.optimizer import (
    _build_spec_dict,
    _compute_main_skill_count,
    _pick_spirit_gems,
    _pick_utility_skill_groups,
    _solve_exact_minion_count,
    infer_earned_config,
)
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import load_xml_or_code
from poe2_engine.sim import pinnacle_suite_life_and_immunity
from poe2_engine.trainer import archive_path_for_budget, MAPElitesArchive


# Config checkboxes commonly used for paper stat-padding on ladder PoBs unless backed by equipped skills/gear
POTENTIAL_PADDING_KEYS = {
    "decayConsumed",
    "conditionEnemyAlwaysDecayed",
    "decayInflictedPerSecond",
    "heraldOfChayulaDecay",
    "hazardTriggersPerSecond",
    "configResonanceCount",
    "pustuleDamageTaken",
    "conditionEnemyHasOpenWeakness",
    "conditionOpenWeaknessEnemyPresence",
    "multiplierTailwind",
    "conditionEnemyFullLife",
    "conditionEnemyLowLife",
    "conditionLowLife",
    "conditionFullLife",
    "conditionFullEnergyShield",
    "conditionEnemyIntimidated",
    "conditionEnemyUnnerved",
    "conditionEnemyMaimed",
    "conditionEnemyBlinded",
    "conditionOnConsecratedGround",
    "conditionFocused",
    "conditionLeeching",
    "conditionKilledRecently",
    "conditionHitRecently",
    # Charges, Rage, and Combat Buffs (PoB2 ConfigOptions.lua)
    "usePowerCharges",
    "useFrenzyCharges",
    "useEnduranceCharges",
    "multiplierRage",
    "multiplierMinionRage",
    "buffOnslaught",
    "buffArcaneSurge",
    # Enemy Ailments & Armour Break (PoB2 ConfigOptions.lua)
    "conditionEnemyShocked",
    "conditionEnemyIgnited",
    "conditionEnemyChilled",
    "conditionEnemyFrozen",
    "conditionEnemyBleeding",
    "conditionEnemyPoisoned",
    "conditionEnemyElectrocuted",
    "conditionEnemyArmourBroken",
    "conditionEnemySunderedArmour",
    "conditionUsedSkillFromReadyStanceRecently",
    "conditionEnemyFireExposure",
    "conditionEnemyColdExposure",
    "conditionEnemyLightningExposure",
    "conditionEnemyCriticalWeakness",
    "conditionEnemyPinned",
    "conditionReloadedRecently",
    "TriggeredTrapsRecently",
    "conditionHaveTotem",
    "conditionImpaledRecently",
    "flameWallAddedDamage",
    "multiplierChannelling",
    "conditionLeechingLife",
    "conditionLeechingMana",
    "conditionLeechingEnergyShield",
}

# Capability-earned PoB2 ConfigOptions.lua variables explicitly managed by `infer_earned_config()`
EARNED_CAPABILITY_CONFIG_VARS: frozenset[str] = frozenset({
    "enemyDistance",
    "conditionAtCloseRange",
    "conditionEnemyIsolated",
    "sigilOfPowerStages",
    "whirlwindStages",
    "conditionHitMeleeRecently",
    "multiplierCombo",
    "multiplierChannelling",
    "multiplierMinionsInPresence",
    "configResonanceCount",
    "twisterFire",
    "twisterCold",
    "twisterLightning",
    "conditionEnemyShocked",
    "conditionEnemyChilled",
    "conditionEnemyFrozen",
    "conditionFrozenEnemyRecently",
    "conditionEnemyIgnited",
    "conditionEnemyBleeding",
    "conditionBleedAggravated",
    "conditionEnemyPoisoned",
    "multiplierWitheredStackCount",
    "conditionEnemyArmourBroken",
    "conditionEnemySunderedArmour",
    "conditionUsedSkillFromReadyStanceRecently",
    "multiplierUruksSmeltingStacks",
    "conditionFullMana",
    "useFrenzyCharges",
    "usePowerCharges",
    "useEnduranceCharges",
    "multiplierRage",
    "multiplierMinionRage",
    "conditionReloadedRecently",
    "multiplierBoltsReloadedPer4Seconds",
    "multiplierBoltsReloadedPer8Seconds",
    "TriggeredTrapsRecently",
    "conditionThrownTrapOrMineRecently",
    "multiplierTrapTriggeredRecently",
    "conditionHaveTotem",
    "conditionSummonedTotemRecently",
    # PoB defaults this to true and gates it on HaveCompanion. It is
    # inert without a companion, so it is excluded from POTENTIAL_PADDING_KEYS.
    "companionInPresence",
    "conditionEnemyCursed",
    "conditionCursedEnemyRecently",
    "conditionCastMarkRecently",
    "conditionUsedWarcryRecently",
    "conditionUsedWarcryInPast8Seconds",
    "flameWallAddedDamage",
    "risingTempestFire",
    "risingTempestCold",
    "risingTempestLightning",
    "conditionEnemyFireExposure",
    "conditionEnemyColdExposure",
    "conditionEnemyLightningExposure",
    "conditionEnemyCriticalWeakness",
    "enemyCriticalWeaknessStacks",
    "multiplierCorrosionStackCount",
    "scavengedPlatingStacks",
    "conditionLeeching",
    "conditionLeechingLife",
    "conditionLeechingMana",
    "conditionLeechingEnergyShield",
    "conditionImpaledRecently",
    "conditionEnemyBlinded",
    "conditionEnemyMaimed",
    "conditionEnemyIntimidated",
    "conditionEnemyPinned",
    "conditionPinnedEnemyRecently",
    "conditionHaveEnergyShield",
    "conditionCritRecently",
    "conditionEnemyHasOpenWeakness",
    "conditionOpenWeaknessEnemyPresence",
    "ShockStacks",
    "multiplierTailwind",
    "Unbound",
    "buffQuicksandHourglass",
    "SecondsSinceInevitableCrit",
    "purpleFlameStacks",
    "multiplierDarkWhisper",
    "demonFormStacks",
    "inDemonForm",
    "conditionInfusionConsumedRecently",
    "conditionHaveFireInfusion",
    "conditionCollectedFireInfusionInPast8Sec",
    "firestormFireInfused",
})


def scan_config_options_coverage(pob_src: Path = POB_SRC) -> dict[str, Any]:
    """Parse PoB2's live `ConfigOptions.lua` and verify capability/baseline coverage across all options."""
    cfg_lua = Path(pob_src) / "Modules" / "ConfigOptions.lua"
    if not cfg_lua.exists():
        return {"total_vars": 0, "earned_vars": 0, "baseline_vars": 0, "unchecked_vars": []}
    txt = cfg_lua.read_text(encoding="utf-8", errors="replace")
    all_vars = sorted(set(re.findall(r'var\s*=\s*"([^"]+)"', txt)))
    baseline_vars = set(HONEST_BOSS_CONFIG.keys())
    covered = EARNED_CAPABILITY_CONFIG_VARS | baseline_vars
    unchecked = [v for v in all_vars if v not in covered]
    return {
        "total_vars": len(all_vars),
        "earned_vars": len(EARNED_CAPABILITY_CONFIG_VARS & set(all_vars)),
        "baseline_vars": len(baseline_vars & set(all_vars)),
        "unchecked_count": len(unchecked),
        "unchecked_sample": unchecked[:20],
    }


@dataclass
class AuditCheck:
    subsystem: str
    status: str  # "PASS", "PARTIAL", "MISSING"
    details: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EngineAuditReport:
    tree_version: str
    checks: list[AuditCheck]
    sample_builds: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PoBDiffReport:
    reference_class: str
    reference_ascendancy: str
    reference_skill: str
    reference_level: int
    reference_stats: dict[str, Any]
    reference_inspection: dict[str, Any]
    potential_padding_flags: list[str]
    engine_match_tier: str | None
    engine_stats: dict[str, Any] | None
    gaps_detected: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def scan_patch_special_cases(game_data: GameData) -> dict[str, Any]:
    """Scan PoB2's extracted tree & gems for patch special-case mechanics (delayed hits, keystones, self-damage).

    Runs automatically in `poe2-engine audit` and `poe2-engine update` so whenever a new PoE2 patch
    (e.g. 1.0) adds or changes stagger/tradeoff mechanics, they are immediately surfaced.
    """
    stagger_nodes: list[str] = []
    dodge_or_flask_nodes: list[str] = []
    watchlist_nodes: list[str] = []

    stagger_re = re.compile(
        r"(\d+)\s+seconds?\s+after being damaged by an enemy hit,\s+take damage equal to\s+(\d+)%"
        r"|(\d+)%\s+of life loss from hits is prevented,\s+then that much life is lost over\s+(\d+)\s+seconds?"
    )
    watch_triggers = (
        "when infernal flame reaches maximum",
        "if your current mana is higher than your current life",
        "cannot recover energy shield to above",
        "take 50% more damage over time",
        "your life cannot change while you have energy shield",
        "life recharges instead of energy shield",
        "become ignited when you deal a critical hit",
        "sacrifice 5% of maximum energy shield",
        "after being damaged",
        "take damage equal to",
        "delayed",
    )

    for node in game_data.nodes.values():
        if not (node.get("isNotable") or node.get("isKeystone")):
            continue
        if not (node.get("ascendancyName") or node.get("isKeystone")):
            continue
        name = str(node.get("name", ""))
        scope = str(node.get("ascendancyName") or "Keystone")
        label = f"{scope}: {name}"
        stats = [str(s) for s in (node.get("stats") or [])]
        joined = " | ".join(stats).lower()

        if stagger_re.search(joined):
            stagger_nodes.append(label)
        elif (
            "cannot dodge roll" in joined
            or "dodge roll cannot avoid damage" in joined
            or "cannot recover life other than from leech" in joined
        ):
            dodge_or_flask_nodes.append(label)
        elif any(trig in joined for trig in watch_triggers):
            watchlist_nodes.append(label)

    charge_or_expiry_skills: list[str] = []
    for g in game_data.active_gems:
        dlow = (g.description or "").lower()
        tags = set(g.tags)
        if (
            "half of the duration has expired" in dlow
            or "lengthy charging" in dlow
            or ("channelling" in tags and "sustained" not in tags and "travel" not in tags)
        ):
            charge_or_expiry_skills.append(g.name)

    return {
        "tree_version": game_data.tree_version,
        "auto_modeled_stagger": sorted(set(stagger_nodes)),
        "auto_modeled_restrictions": sorted(set(dodge_or_flask_nodes)),
        "patch_watchlist": sorted(set(watchlist_nodes)),
        "auto_modeled_charge_or_expiry_skills": sorted(set(charge_or_expiry_skills)),
    }


def run_engine_mechanical_audit(
    game_data: GameData,
    economy: EconomySnapshot,
) -> EngineAuditReport:
    """Introspect Headless PoB2 live against synthetic probes across all major PoE2 0.5 subsystems."""
    checks: list[AuditCheck] = []
    samples: dict[str, dict[str, Any]] = {}

    w = PoBWorker()
    try:
        # Probe 1: Ritualist (Ring 3 + Catalysts + Flasks + Charms + Spirit Supports + Earned Shock)
        hunt = game_data.find_class("Huntress")
        rit = game_data.find_ascendancy(hunt, "Ritualist")
        ls = game_data.find_gem("Lightning Spear")
        gear_rit = synthesize_gear_plan(game_data, ls, tier_name="endgame", char_level=95, economy=economy, ascendancy_name="Ritualist")
        sp_rit = _pick_spirit_gems(game_data, ls, max_spirit=190, defense_profile=gear_rit.defense_profile)
        ut_rit = _pick_utility_skill_groups(game_data, ls, gem_level=20, gem_quality=20)
        cfg_rit = infer_earned_config(HONEST_BOSS_CONFIG, ls, sp_rit, ut_rit)
        spec_rit = _build_spec_dict(
            hunt, rit, 95, ls, game_data.get_compatible_supports(ls, limit=5)[:5], sp_rit, gear_rit,
            [], {}, 20, 20, cfg_rit, include_exports=True, utility_groups=ut_rit, game_data=game_data,
        )
        ev_rit = w.evaluate_spec(spec_rit)
        ins_rit = w.inspect_xml(ev_rit.pob_xml or "") if ev_rit.pob_xml else {}
        insp = ins_rit.get("inspection", {})
        slot_names = {s["slot"] for s in insp.get("equippedSlots", [])}
        has_catalysts = any(s.get("catalystQuality", 0) > 0 for s in insp.get("equippedSlots", []))
        has_runes = any(s.get("hasRunes") for s in insp.get("equippedSlots", []))
        has_anoint = any(s.get("hasAnoint") for s in insp.get("equippedSlots", []))
        has_spirit_sups = any(
            len(g.get("gems", [])) >= 2 and g.get("label") not in ("Main Skill",) and "Curse" not in g.get("label", "") and "Exposure" not in g.get("label", "")
            for g in insp.get("socketGroups", [])
        )
        samples["Ritualist::Lightning Spear"] = {
            "dps": ev_rit.stats.effective_dps,
            "deflect": ev_rit.stats.deflect_chance,
            "slots": sorted(slot_names),
        }

        checks.append(AuditCheck(
            "Core + Ascendancy Equipment Slots (incl. Ring 3, Flasks, Charms)",
            "PASS" if {"Weapon 1", "Body Armour", "Ring 3", "Flask 1", "Flask 2", "Charm 1", "Charm 2"}.issubset(slot_names) else "PARTIAL",
            f"Populated {len(slot_names)} slots on Ritualist: {', '.join(sorted(slot_names))}",
        ))
        checks.append(AuditCheck(
            "Gear Crafting Layers (Crit, Runes/Soul Cores, 20% Catalysts, Anoints)",
            "PASS" if (has_runes and has_catalysts and has_anoint) else "PARTIAL",
            f"Runes={has_runes}, Catalysts={has_catalysts}, Amulet Anoint={has_anoint} ({gear_rit.anoint_notable})",
        ))
        checks.append(AuditCheck(
            "Spirit Skill Support Gems (Clarity/Vitality/Precision/Cannibalism)",
            "PASS" if has_spirit_sups else "MISSING",
            f"Spirit groups with supports detected={has_spirit_sups}",
        ))

        # Probe 2: Minion Dynamic Spirit Count (Skeletal Arsonist)
        witch = game_data.find_class("Witch")
        inf = game_data.find_ascendancy(witch, "Infernalist")
        ars = game_data.find_gem("Skeletal Arsonist")
        gear_min = synthesize_gear_plan(game_data, ars, tier_name="endgame", char_level=95, economy=economy, ascendancy_name="Infernalist")
        sp_min = _pick_spirit_gems(game_data, ars, max_spirit=240, defense_profile=gear_min.defense_profile)
        ut_min = _pick_utility_skill_groups(game_data, ars, gem_level=20, gem_quality=20)
        min_sups = [
            game_data.gems_by_name[n]
            for n in ("Feeding Frenzy II", "Fire Penetration II", "Concentrated Area", "Rapid Attacks II", "Elemental Armament II")
            if n in game_data.gems_by_name
        ]
        probe_min_spec = _build_spec_dict(
            witch, inf, 95, ars, min_sups, sp_min, gear_min,
            [], {}, 20, 20, HONEST_BOSS_CONFIG, utility_groups=ut_min, game_data=game_data, main_count=1,
        )
        mc = _solve_exact_minion_count(w, probe_min_spec)
        cfg_min = infer_earned_config(HONEST_BOSS_CONFIG, ars, sp_min, ut_min, main_count=mc)
        ev_min = w.evaluate_spec(_build_spec_dict(
            witch, inf, 95, ars, min_sups, sp_min, gear_min,
            [], {}, 20, 20, cfg_min, utility_groups=ut_min, game_data=game_data, main_count=mc,
        ))
        samples["Infernalist::Skeletal Arsonist"] = {
            "count": mc,
            "dps": ev_min.stats.effective_dps,
            "spirit": ev_min.stats.spirit,
            "spirit_unreserved": ev_min.stats.spirit_unreserved,
        }
        checks.append(AuditCheck(
            "Dynamic Minion Counts (Spirit-based gem.count + Pain Offering)",
            "PASS" if (mc >= 6 and ev_min.stats.effective_dps > 15_000 and ev_min.stats.spirit_unreserved >= 0) else "PARTIAL",
            f"Exact legal army={mc} Arsonists | Spirit={ev_min.stats.spirit_unreserved:.0f}/{ev_min.stats.spirit:.0f} | Base DPS (0 passives)={ev_min.stats.effective_dps:,.0f}",
        ))

        # Probe 3: Unarmed Hollow Palm Technique + Hollow Form Martial Artist (Whirling Assault)
        import networkx as nx
        from poe2_engine.tree_optimizer import choose_ascendancy_nodes
        monk = game_data.find_class("Monk")
        ma = game_data.find_ascendancy(monk, "Martial Artist")
        wa = game_data.find_gem("Whirling Assault")
        gear_ma = synthesize_gear_plan(
            game_data, wa, tier_name="endgame", char_level=95, economy=economy,
            ascendancy_name="Martial Artist", force_hollow_palm=True,
        )
        sp_ma = _pick_spirit_gems(game_data, wa, max_spirit=190, defense_profile=gear_ma.defense_profile)
        ut_ma = _pick_utility_skill_groups(game_data, wa, gem_level=20, gem_quality=20)
        mc_ma = _compute_main_skill_count(wa, sp_ma, ascendancy_name="Martial Artist")
        cfg_ma = infer_earned_config(HONEST_BOSS_CONFIG, wa, sp_ma, ut_ma, main_count=mc_ma)
        hp_path = [n for n in nx.shortest_path(game_data.main_graph, monk.start_node_id, 64601) if n != monk.start_node_id]
        asc_ma = choose_ascendancy_nodes(game_data, ma, 8, [("hollow form", 12.0), ("runic meridians", 10.0), ("unarmed", 8.0)])
        ev_ma = w.evaluate_spec(_build_spec_dict(
            monk, ma, 95, wa, game_data.get_compatible_supports(wa, limit=5)[:5], sp_ma, gear_ma,
            hp_path + asc_ma, {}, 20, 20, cfg_ma, utility_groups=ut_ma, game_data=game_data, main_count=mc_ma,
        ))
        cfg_ma = infer_earned_config(HONEST_BOSS_CONFIG, wa, sp_ma, ut_ma, main_count=mc_ma, eval_stats=ev_ma.stats)
        unarmed_ok = (gear_ma.weapon_type == "Unarmed") and not any(it["slot"].startswith("Weapon") for it in gear_ma.items)
        samples["Martial Artist::Whirling Assault"] = {
            "dps": ev_ma.stats.effective_dps,
            "unarmed": unarmed_ok,
            "count": mc_ma,
            "chakra_runes": len(gear_ma.character_runes),
            "earned_cfg_keys": sorted(k for k in cfg_ma if k not in HONEST_BOSS_CONFIG),
        }
        has_snipers_mark = any(
            any(str(g.get("name", "")).lower() == "sniper's mark" for g in (grp.get("gems") or ()))
            for grp in ut_ma
        )
        checks.append(AuditCheck(
            "Earned Combat Conditions (Ailments, Charges, Combo, Stages — Zero Padding)",
            "PASS" if (
                not cfg_ma.get("useFrenzyCharges")
                and not cfg_ma.get("usePowerCharges") and cfg_ma.get("multiplierCombo")
            ) else "PARTIAL",
            f"Martial Artist earned keys: {', '.join(sorted(k for k in cfg_ma if k not in HONEST_BOSS_CONFIG))} | "
            f"Sniper's Mark ({has_snipers_mark}) crit {ev_ma.stats.crit_chance:.0f}% @ {ev_ma.stats.speed:.2f}/s",
        ))
        checks.append(AuditCheck(
            "Ascendancy-Specific & Unarmed Hollow Palm (Ring 3, Chakra Runes, Hollow Palm + Form)",
            "PASS" if (len(gear_ma.character_runes) == 5 and "Ring 3" in slot_names and unarmed_ok and ev_ma.stats.average_damage > 1_200) else "PARTIAL",
            f"Ritualist Ring 3={'Ring 3' in slot_names} | MA Chakra={len(gear_ma.character_runes)}/5 | Unarmed Hollow Palm WA (x{mc_ma})={ev_ma.stats.average_damage:,.0f} per hit, {ev_ma.stats.effective_dps:,.0f} DPS",
        ))
        # Verify real runtime Keystones in loaded tree + searchable keystone candidates + multi-hit table
        from poe2_engine.optimizer import MULTI_HIT_SKILL_COUNTS
        from poe2_engine.pob_runtime import BuildStats, EvaluationResult
        from poe2_engine.tree_optimizer import _eligible_keystones

        tree_keystones = {
            str(n.get("name", ""))
            for n in game_data.nodes.values()
            if n.get("isKeystone") and n.get("name")
        }
        probe_ev = EvaluationResult(
            True, 95, "Witch", "Infernalist", "Spark", 0, 0,
            BuildStats.from_dict({"energyShield": 3000.0, "mana": 1500.0, "lifeRegen": 100.0}),
        )
        searchable_ks: set[str] = set()
        for probe_gem in game_data.active_gems:
            for def_prof in ("es_hybrid", "life_evasion", "life_armour"):
                searchable_ks |= _eligible_keystones(probe_gem, def_prof, probe_ev, offense_profile="bleed")
        valid_searchable_ks = sorted(searchable_ks & tree_keystones)
        missing_searchable_ks = sorted(searchable_ks - tree_keystones)
        ks_ok = bool(valid_searchable_ks) and not missing_searchable_ks and len(MULTI_HIT_SKILL_COUNTS) > 0
        checks.append(AuditCheck(
            "PoB2 Multi-Hit / 2-Skill Combos & Keystone / Dual Weapon-Set Search",
            "PASS" if ks_ok else "PARTIAL",
            f"Multi-hit skills={len(MULTI_HIT_SKILL_COUNTS)} | Searchable Keystones={len(valid_searchable_ks)}/{len(searchable_ks)} "
            f"verified in tree ({len(tree_keystones)} total Keystones in {game_data.tree_version}) | Dual Weapon-Set Splits active"
            + (f" | Missing={missing_searchable_ks}" if missing_searchable_ks else ""),
        ))

        # Probe 4: Meta-Trigger Loop (Cast on Critical + Comet triggered by Spark)
        sorc = game_data.find_class("Sorceress")
        sw = game_data.find_ascendancy(sorc, "Stormweaver")
        coc = game_data.find_gem("Cast on Critical")
        gear_coc = synthesize_gear_plan(game_data, coc, tier_name="endgame", char_level=95, economy=economy, ascendancy_name="Stormweaver")
        sp_coc = _pick_spirit_gems(game_data, coc, max_spirit=200, defense_profile=gear_coc.defense_profile)
        ut_coc = _pick_utility_skill_groups(game_data, coc, gem_level=20, gem_quality=20)
        cfg_coc = infer_earned_config(HONEST_BOSS_CONFIG, coc, sp_coc, ut_coc)
        coc_sups = [
            game_data.gems_by_name[n]
            for n in ("Boundless Energy II", "Concentrated Area", "Cold Penetration", "Cold Attunement")
            if n in game_data.gems_by_name
        ]
        ev_coc = w.evaluate_spec(_build_spec_dict(
            sorc, sw, 95, coc, coc_sups, sp_coc, gear_coc,
            [], {}, 20, 20, cfg_coc, utility_groups=ut_coc, game_data=game_data,
        ))
        coc_trig_rate = ev_coc.stats.skill_trigger_rate
        samples["Stormweaver::Cast on Critical"] = {
            "dps": ev_coc.stats.effective_dps,
            "spirit_unreserved": ev_coc.stats.spirit_unreserved,
            "skill_trigger_rate": coc_trig_rate,
        }
        # PoB2 #2589+ natively computes PoE2 Meta Energy / SkillTriggerRate (0-passive CoC Comet + Spark
        # produces ~4.6k FullDPS with TrigRate > 0); older PoB2 reported unthrottled self-cast Comet (~48k).
        coc_ok = (
            ev_coc.ok
            and ev_coc.stats.spirit_unreserved >= 0
            and (
                (ev_coc.stats.effective_dps > 2_000 and ev_coc.stats.total_dps > 0)
                if coc_trig_rate > 0.0
                else (ev_coc.stats.effective_dps > 30_000)
            )
        )
        trig_suffix = f" | TrigRate={coc_trig_rate:.4f}/s" if coc_trig_rate > 0.0 else ""
        checks.append(AuditCheck(
            "Meta-Trigger Loops (Cast on Critical / Cast on Elemental Ailment + Comet)",
            "PASS" if coc_ok else "PARTIAL",
            f"CoC Comet + Spark Base FullDPS (0 passives)={ev_coc.stats.effective_dps:,.0f}{trig_suffix} | Spirit={ev_coc.stats.spirit_unreserved:.0f}/{ev_coc.stats.spirit:.0f}",
        ))

        # Probe 5: Patch Special-Case & Unmodeled Mechanic Scanner (stagger hits, dodge/flask restrictions, watchlist)
        patch_scan = scan_patch_special_cases(game_data)
        samples["PatchSpecialCases"] = patch_scan
        checks.append(AuditCheck(
            "Patch Special-Case & Delayed-Damage Scanner (Auto-Parsed from Tree/Gems)",
            "PASS" if patch_scan["auto_modeled_stagger"] else "PARTIAL",
            f"Auto-modeled stagger={len(patch_scan['auto_modeled_stagger'])} ({', '.join(patch_scan['auto_modeled_stagger'][:3])}) | "
            f"Restrictions={len(patch_scan['auto_modeled_restrictions'])} | "
            f"Watchlist={len(patch_scan['patch_watchlist'])} ({', '.join(patch_scan['patch_watchlist'][:3])})",
        ))

        cfg_cov = scan_config_options_coverage()
        samples["ConfigOptionsCoverage"] = cfg_cov
        checks.append(AuditCheck(
            "PoB2 ConfigOptions.lua Capability & Anti-Padding Gate",
            "PASS" if cfg_cov["total_vars"] >= 100 and cfg_cov["earned_vars"] >= 50 else "PARTIAL",
            f"Parsed {cfg_cov['total_vars']} ConfigOptions.lua vars | "
            f"Capability-earned={cfg_cov['earned_vars']} | Baseline={cfg_cov['baseline_vars']} | "
            f"Strict-OFF situational/manual={cfg_cov['unchecked_count']}",
        ))

        return EngineAuditReport(tree_version=w.tree_version, checks=checks, sample_builds=samples)
    finally:
        w.close()


def audit_reference_pob(
    xml_text: str,
    budget_tier: str = "endgame",
    cache_dir: Path = CACHE_DIR,
) -> PoBDiffReport:
    """Deeply inspect any external PoB2 XML, file path, or share code (poe.ninja/Maxroll/Mobalytics) & diff against engine archives."""
    resolved_xml = load_xml_or_code(xml_text)
    w = PoBWorker()
    try:
        raw = w.inspect_xml(resolved_xml)
    finally:
        w.close()

    if not raw.get("ok"):
        raise RuntimeError(f"Reference PoB inspection failed: {raw.get('error')}")

    stats = raw.get("stats", {})
    insp = raw.get("inspection", {})
    cls_name = str(raw.get("className", ""))
    asc_name = str(raw.get("ascendancyName", ""))
    skill_name = str(raw.get("mainSkillName", ""))
    char_lvl = int(raw.get("characterLevel", 1))

    cfg_in = insp.get("configInputs", {})
    equipped_gems_low = {
        str(g.get("name", "")).lower()
        for grp in insp.get("socketGroups", [])
        for g in grp.get("gems", [])
    }
    equipped_gems_low.add(skill_name.lower())
    from .official_credit import allowed as _audit_allowed
    has_resonance = bool(stats.get("resonanceKeystone", False))
    gen_frenzy = "combat frenzy" in equipped_gems_low
    if skill_name.lower() in ("eviscerate", "slicing winds", "wind serpent's fury", "viridi's wrath"):
        gws_raw = raw.get("groupWitnesses") or ()
        has_indep_frenzy = any(
            int(gw.get("frenzyOnParriedConsumption", 0) or 0) > 0
            and bool(gw.get("appliesParried", False) or any(gw2.get("appliesParried", False) for gw2 in gws_raw))
            for gw in gws_raw
        )
        has_greentusk_pair = (
            sum(1 for s in (insp.get("equippedSlots") or ()) if "greentusk" in str(s.get("name", "")).lower()) >= 2
        )
        gen_frenzy = (
            has_indep_frenzy
            or (has_greentusk_pair and "engage" in equipped_gems_low)
            or (
                "engage" in equipped_gems_low
                and bool(stats.get("canParry", False))
                and _audit_allowed("eviscerate_frenzy_supply", "", actor="Engage", action=skill_name, source="audit")
            )
        )
    from .combat_mechanics import illusion_charges
    gen_power = illusion_charges(equipped_gems_low) or ("siphoning strike" in equipped_gems_low)
    backed_earned: set[str] = set()
    if (
        float(stats.get("freezeChance", 0.0) or 0.0) > 0.0
        or any(any(w in g for w in ("ice", "cold", "frost", "chill", "freez", "glacial", "comet", "permafrost")) for g in equipped_gems_low)
    ):
        backed_earned.add("conditionEnemyChilled")
    if float(stats.get("freezeChance", 0.0) or 0.0) >= 15.0:
        backed_earned.add("conditionEnemyFrozen")
    if (
        float(stats.get("shockChance", 0.0) or 0.0) >= 10.0
        or "voltaic mark" in equipped_gems_low
        or any(any(w in g for w in ("lightning", "shock", "thunder", "spark", "arc", "galvanic", "storm")) for g in equipped_gems_low)
    ):
        backed_earned.add("conditionEnemyShocked")
    if (
        float(stats.get("igniteChance", 0.0) or 0.0) >= 10.0
        or any(any(w in g for w in ("fire", "ignite", "flame", "ember", "incinerate", "volcano", "arsonist")) for g in equipped_gems_low)
    ):
        backed_earned.add("conditionEnemyIgnited")
    if float(stats.get("bleedChance", 0.0) or 0.0) >= 10.0 or any("bleed" in g or "blood" in g for g in equipped_gems_low):
        backed_earned.add("conditionEnemyBleeding")
    if float(stats.get("poisonChance", 0.0) or 0.0) >= 10.0 or any("poison" in g or "plague" in g or "gas" in g for g in equipped_gems_low):
        backed_earned.add("conditionEnemyPoisoned")
    if any("electrocute" in g for g in equipped_gems_low):
        backed_earned.add("conditionEnemyElectrocuted")
    if bool(stats.get("canArmourBreak", False)) or any("armour breaker" in g or "eroding sands" in g for g in equipped_gems_low):
        backed_earned.add("conditionEnemyArmourBroken")
        if (
            "uruk's smelting" in equipped_gems_low
            and _audit_allowed("uruks_smelting_stacks", "one_per_full_break", actor="Uruk's Smelting", source="audit")
        ):
            raw_wits = raw.get("groupWitnesses") or ()
            if raw_wits:
                from poe2_engine.boss_states import smelting_stacks
                from poe2_engine.data_extractor import load_game_data
                from poe2_engine.pob_runtime import BuildStats, GroupWitness

                gd_us = load_game_data(cache_dir, auto_extract=False)
                wits_us = [GroupWitness.from_dict(w) for w in raw_wits if isinstance(w, dict)]
                max_us = smelting_stacks(gd_us.gems_by_name.get(skill_name), BuildStats.from_dict(stats), wits_us)
                req_us = int(cfg_in.get("multiplierUruksSmeltingStacks") or 0)
                if max_us > 0 and 0 < req_us <= max_us:
                    backed_earned.add("multiplierUruksSmeltingStacks")
            elif int(cfg_in.get("multiplierUruksSmeltingStacks") or 0) <= 2:
                backed_earned.add("multiplierUruksSmeltingStacks")
    if (cfg_in.get("conditionUsedSkillFromReadyStanceRecently") or cfg_in.get("conditionEnemySunderedArmour")
            or cfg_in.get("multiplierMinionRage")):
        from poe2_engine.data_extractor import load_game_data
        from poe2_engine.melee_discovery import applies_sundered_armour

        gd = load_game_data(cache_dir, auto_extract=False)
        main = gd.gems_by_name.get(skill_name)
        if main and cfg_in.get("multiplierMinionRage"):
            from .minion_rage import minion_ramp_stacks
            from .pob_runtime import BuildStats

            if float(cfg_in["multiplierMinionRage"]) <= minion_ramp_stacks(main, BuildStats.from_dict(stats)):
                backed_earned.add("multiplierMinionRage")
        active = [gd.gems_by_name.get(w.get("gemName")) for w in raw.get("groupWitnesses", [])
                  if float(w.get("speed") or 0) > 0]
        if gd.gem_has_skill_type(main, "ReadiedSkill") and any(
            gd.gem_has_skill_type(g, "EntersReadiedStance") for g in active
        ):
            backed_earned.add("conditionUsedSkillFromReadyStanceRecently")
        if (main and applies_sundered_armour(main) and cfg_in.get("conditionEnemyArmourBroken")
                and not cfg_in.get("multiplierArmourBreak")
                and any(float(w.get("armourBreakPerHit") or 0) > 0 and float(w.get("speed") or 0) > 0
                        for w in raw.get("groupWitnesses", []))):
            backed_earned.add("conditionEnemySunderedArmour")
    if (gen_frenzy and not has_resonance):
        backed_earned.add("useFrenzyCharges")
    if (gen_power and not has_resonance) or (gen_frenzy and has_resonance):
        backed_earned.add("usePowerCharges")
    if gen_power and has_resonance:
        backed_earned.add("useEnduranceCharges")
    if (bool(stats.get("canGainRage", False)) or stats.get("rageOnHit")
            or any(w.get("rageOnHit") for w in raw.get("groupWitnesses", []))
            or equipped_gems_low.intersection({"eternal rage", "raging cry"})):
        backed_earned.add("multiplierRage")
    raw_wits_aud = raw.get("groupWitnesses") or ()
    exp_lasts_ok = False
    if any(bool(stats.get(f"canApply{e}Exposure", False)) for e in ("Fire", "Cold", "Lightning")):
        from poe2_engine.boss_states import exposure_lasts
        from poe2_engine.pob_runtime import GroupWitness

        wits_exp = [GroupWitness.from_dict(w) for w in raw_wits_aud if isinstance(w, dict)]
        has_native_exp = bool(stats.get("hasNativeExposure", False))
        if wits_exp:
            exp_lasts_ok = exposure_lasts(wits_exp, wits_exp, has_native_exposure=has_native_exp)
        else:
            has_exp_sup_only = any(
                g in ("fire exposure", "cold exposure", "lightning exposure") for g in equipped_gems_low
            )
            exp_lasts_ok = has_native_exp or ("exposing cry" in equipped_gems_low) or (
                not has_exp_sup_only
                or _audit_allowed("exposure_support_ailment", "own_ailment_uptime", actor="Exposure", source="audit")
            )
    if exp_lasts_ok and bool(stats.get("canApplyFireExposure", False)):
        backed_earned.add("conditionEnemyFireExposure")
    if exp_lasts_ok and bool(stats.get("canApplyColdExposure", False)):
        backed_earned.add("conditionEnemyColdExposure")
    if exp_lasts_ok and bool(stats.get("canApplyLightningExposure", False)):
        backed_earned.add("conditionEnemyLightningExposure")
    asc_notables_aud = {str(x).strip().lower() for x in (stats.get("allocatedAscNotables") or ())}
    if "predatory instinct" in asc_notables_aud and _audit_allowed(
        "open_weakness_window", "share_of_life", actor="Predatory Instinct", source="audit"
    ):
        backed_earned.update(("conditionEnemyHasOpenWeakness", "conditionOpenWeaknessEnemyPresence"))
    if "gathering winds" in asc_notables_aud and _audit_allowed(
        "tailwind_between_hits", "stacks_held", actor="Gathering Winds", source="audit"
    ):
        from poe2_engine.official_credit import cautious_rate as _tw_cautious

        req_tw = float(cfg_in.get("multiplierTailwind") or 0.0)
        if 0.0 < req_tw <= float(_tw_cautious("tailwind_between_hits")):
            backed_earned.add("multiplierTailwind")
    if "trinity" in equipped_gems_low and cfg_in.get("configResonanceCount"):
        from poe2_engine.combat_mechanics import paid_affinity
        from poe2_engine.pob_runtime import BuildStats

        max_aff = paid_affinity(BuildStats.from_dict(stats))
        req_aff = float(cfg_in.get("configResonanceCount") or 0.0)
        if max_aff > 0 and 0.0 < req_aff <= float(max_aff):
            backed_earned.add("configResonanceCount")
    if (
        "toxic growth" in equipped_gems_low
        and any(g in equipped_gems_low for g in ("gas arrow", "gas grenade", "decomposing arrow"))
        and _audit_allowed("toxic_growth_outside_poison", "growth", actor="Toxic Growth", source="audit")
    ):
        backed_earned.add("pustuleDamageTaken")
    if bool(stats.get("canApplyCriticalWeakness", False)):
        backed_earned.add("conditionEnemyCriticalWeakness")
    if bool(stats.get("canImpale", False)):
        backed_earned.add("conditionImpaledRecently")
    if bool(stats.get("canBlind", False)) or any("blind" in g for g in equipped_gems_low):
        backed_earned.add("conditionEnemyBlinded")
    if bool(stats.get("canMaim", False)) or "maim" in equipped_gems_low:
        backed_earned.add("conditionEnemyMaimed")
    if bool(stats.get("canIntimidate", False)):
        backed_earned.add("conditionEnemyIntimidated")
    if float(stats.get("pinBuildupAvg", 0.0) or 0.0) >= 15.0 and _oc_audit.allowed(
        "pin_and_pacify", "boss_uptime", actor="Pin", source="audit"
    ):
        backed_earned.add("conditionEnemyPinned")
    if float(stats.get("lifeLeechRate", 0.0) or 0.0) > 0.0:
        backed_earned.update(("conditionLeeching", "conditionLeechingLife"))
    if float(stats.get("manaLeechRate", 0.0) or 0.0) > 0.0:
        backed_earned.update(("conditionLeeching", "conditionLeechingMana"))
    if float(stats.get("esLeechRate", 0.0) or 0.0) > 0.0:
        backed_earned.update(("conditionLeeching", "conditionLeechingEnergyShield"))
    sf_raw = stats.get("skillFlags") or {}
    if sf_raw.get("crossbow") or float(stats.get("reloadTime", 0.0) or 0.0) > 0.0:
        backed_earned.add("conditionReloadedRecently")
    if sf_raw.get("trap") or any("trap" in g for g in equipped_gems_low):
        backed_earned.add("TriggeredTrapsRecently")
    if sf_raw.get("totem") or float(stats.get("activeTotemLimit", 0.0) or 0.0) >= 1.0:
        backed_earned.add("conditionHaveTotem")
    if "flame wall" in equipped_gems_low and sf_raw.get("projectile"):
        backed_earned.add("flameWallAddedDamage")
    if (
        cfg_in.get("multiplierChannelling")
        and any("burgeon" in g for g in equipped_gems_low)
        and sf_raw.get("channel")
        and not sf_raw.get("sustained")
        and _audit_allowed("burgeon_channel_seconds", "whole_seconds", actor=skill_name, source="audit")
    ):
        backed_earned.add("multiplierChannelling")

    padding = [
        k for k, v in cfg_in.items()
        if k in POTENTIAL_PADDING_KEYS
        and k not in backed_earned
        and (v is True or (isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0))
    ]
    # Engage consumes Parried. A fresh Parry before Eviscerate would need
    # separate evidence, even when the equipped sword permits it.
    if (skill_name.lower() == "eviscerate" and "engage" in equipped_gems_low
            and cfg_in.get("parryActive") is True):
        padding.append("parryActive")

    # Look up matching archetype in our trained per-tier archive
    arch_path = archive_path_for_budget(budget_tier, cache_dir)
    engine_stats: dict[str, Any] | None = None
    matched_tier: str | None = None
    if arch_path.exists():
        arch = MAPElitesArchive(path=arch_path)
        key = f"{asc_name}::{skill_name}"
        ent = arch.archetypes.get(key)
        if ent is None:
            # Try skill-only fallback
            cands = [e for e in arch.archetypes.values() if e.main_skill.lower() == skill_name.lower()]
            if cands:
                cands.sort(key=lambda x: x.effective_dps, reverse=True)
                ent = cands[0]
        if ent is not None:
            matched_tier = budget_tier
            engine_stats = {
                "archetype": ent.archetype_key,
                "effective_dps": ent.effective_dps,
                "total_ehp": ent.total_ehp,
                "maps_per_hour": ent.maps_per_hour,
                "mana_uptime": ent.mana_uptime,
                "deflect_chance": ent.deflect_chance,
                "uniques": [u.get("name") for u in ent.equipped_uniques],
                "keystones": ent.keystones,
                "anoint": ent.anoint_notable,
            }

    gaps: list[str] = []
    if padding:
        gaps.append(f"Reference PoB ticks {len(padding)} conditional/padding config box(es): {', '.join(padding)}")

    ref_uniques = [
        f"{s['name']} ({s['slot']})"
        for s in insp.get("equippedSlots", [])
        if str(s.get("rarity", "")).upper() == "UNIQUE"
    ]
    if ref_uniques:
        gaps.append(f"Reference uses {len(ref_uniques)} Unique(s): {', '.join(ref_uniques[:6])}")

    ref_ks = insp.get("keystones", [])
    if ref_ks:
        gaps.append(f"Reference allocates Keystones: {', '.join(ref_ks)}")

    multi_counts = [
        f"{g['name']} x{g['count']}"
        for grp in insp.get("socketGroups", [])
        for g in grp.get("gems", [])
        if not g.get("isSupport") and int(g.get("count", 1)) > 1
    ]
    if multi_counts:
        gaps.append(f"Reference sets gem count > 1 on: {', '.join(multi_counts)}")

    if engine_stats:
        ref_dps = float(stats.get("effectiveDPS", 0.0))
        eng_dps = float(engine_stats.get("effective_dps", 0.0))
        if ref_dps > 1 and eng_dps > 1:
            ratio = ref_dps / eng_dps
            gaps.append(f"DPS ratio (Reference / Engine {matched_tier}): {ratio:.2f}x ({ref_dps:,.0f} vs {eng_dps:,.0f})")

    return PoBDiffReport(
        reference_class=cls_name,
        reference_ascendancy=asc_name,
        reference_skill=skill_name,
        reference_level=char_lvl,
        reference_stats=stats,
        reference_inspection=insp,
        potential_padding_flags=padding,
        engine_match_tier=matched_tier,
        engine_stats=engine_stats,
        gaps_detected=gaps,
    )


@dataclass
class ExportAuditReport:
    scanned_files: int
    violations: dict[str, list[str]] = field(default_factory=dict)

    @property
    def total_violations(self) -> int:
        return sum(len(v) for v in self.violations.values())

    @property
    def ok(self) -> bool:
        return self.total_violations == 0


def audit_site_exports(
    exports_dir: Path,
    game_data: GameData,
) -> ExportAuditReport:
    """Scan exported PoB2 build JSONs for mechanical, weapon, keystone, and config invariants."""
    import base64
    import json
    import xml.etree.ElementTree as ET
    import zlib
    from collections import defaultdict

    from poe2_engine.optimizer import (
        _ELE_RES_LOWERING_CURSES,
        _NO_ELE_AILMENT_SUPPORTS,
        _SECONDARY_CHILL_ENABLERS,
        _SECONDARY_IGNITE_ENABLERS,
        _SECONDARY_SHOCK_ENABLERS,
        is_viable_main_skill,
    )
    from poe2_engine.synergy import is_one_button_skill

    _ALL_CURSES = frozenset({
        "despair", "conductivity", "flammability", "hypothermia",
        "vulnerability", "enfeeble", "temporal chains", "elemental weakness",
    })
    _BRUTALITY_BLOCKED_SPIRIT = frozenset({
        "herald of thunder", "herald of ice", "herald of ash",
        "trinity", "elemental conflux", "archmage", "siphon elements",
    })

    violations: dict[str, list[str]] = defaultdict(list)
    scanned = 0
    if not exports_dir.exists():
        return ExportAuditReport(scanned_files=0, violations={})

    idx_fp = exports_dir.parent / "builds_index.json"
    if idx_fp.exists():
        try:
            idx_data = json.loads(idx_fp.read_text(encoding="utf-8"))
            for bid_idx, b_rec in (idx_data.get("builds") or {}).items():
                sp_unres = b_rec.get("spiritUnreserved")
                if sp_unres is not None and float(sp_unres) < 0:
                    violations["negative_spirit_unreserved"].append(
                        f"{bid_idx}: {b_rec.get('ascendancy')} {b_rec.get('mainSkill')} ({sp_unres} Spirit)"
                    )
        except Exception:
            violations["corrupt_builds_index"].append(idx_fp.name)

    for fp in sorted(exports_dir.glob("*.json")):
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            violations["corrupt_json"].append(fp.name)
            continue
        pob_code = str(data.get("pobCode") or "").strip()
        if not pob_code:
            continue
        scanned += 1
        bid = str(data.get("id") or fp.stem)
        is_1b_export = "_1b_" in bid.lower() or bid.lower().startswith("1b_")
        try:
            xml_str = zlib.decompress(base64.urlsafe_b64decode(pob_code + "===")).decode("utf-8", errors="replace")
            root = ET.fromstring(xml_str)
        except Exception:
            violations["corrupt_pob_xml"].append(bid)
            continue

        cfg: dict[str, Any] = {}
        for inp in root.findall(".//Config//Input"):
            nm = inp.attrib.get("name", "")
            if not nm:
                continue
            if "boolean" in inp.attrib:
                cfg[nm] = inp.attrib["boolean"].lower() == "true"
            elif "number" in inp.attrib:
                cfg[nm] = float(inp.attrib["number"])
            elif "string" in inp.attrib:
                cfg[nm] = inp.attrib["string"]

        build_el = root.find(".//Build")
        asc = build_el.attrib.get("ascendClassName", "") if build_el is not None else ""
        if build_el is not None:
            for pst in build_el.findall("PlayerStat"):
                if pst.attrib.get("stat") == "SpiritUnreserved":
                    try:
                        sp_xml_val = float(pst.attrib.get("value") or 0.0)
                        if sp_xml_val < -1e-4:
                            violations["negative_pob_xml_spirit_unreserved"].append(f"{bid}: {sp_xml_val} Spirit")
                    except ValueError:
                        pass
                    break

        groups: list[tuple[str, list[str]]] = []
        all_gems: set[str] = set()
        main_name = ""
        main_gems: set[str] = set()
        for sk in root.findall(".//Skills//Skill"):
            if sk.attrib.get("enabled", "true").lower() == "false":
                continue
            gs = [
                g.attrib.get("nameSpec", "")
                for g in sk.findall("Gem")
                if g.attrib.get("enabled", "true").lower() != "false" and g.attrib.get("nameSpec")
            ]
            if not gs:
                continue
            lbl = sk.attrib.get("label", "")
            groups.append((lbl, gs))
            for g in gs:
                all_gems.add(g.lower())
            if lbl == "Main Skill" or (not main_name and sk.attrib.get("includeInFullDPS", "false").lower() == "true"):
                main_name = gs[0]
                main_gems = {x.lower() for x in gs}
        if not main_name and groups:
            main_name = groups[0][1][0]
            main_gems = {x.lower() for x in groups[0][1]}

        # Equipped Weapon 1 raw text
        items_by_id = {it.attrib.get("id", ""): (it.text or "") for it in root.findall(".//Items/Item")}
        w1_id = ""
        for sl in root.findall(".//Items//Slot"):
            if sl.attrib.get("name") == "Weapon 1":
                w1_id = sl.attrib.get("itemId", "")
                break
        w1_low = items_by_id.get(w1_id, "").lower()

        # Allocated keystones
        ks_names: set[str] = set()
        alloc_node_names: set[str] = set()
        spec_el = root.find(".//Tree/Spec")
        if spec_el is not None:
            for tok in spec_el.attrib.get("nodes", "").split(","):
                tok = tok.strip()
                if tok.isdigit():
                    nd = game_data.nodes.get(int(tok))
                    if isinstance(nd, dict):
                        if nd.get("name"):
                            alloc_node_names.add(str(nd["name"]).lower())
                        sw = nd.get("switchOptions")
                        if isinstance(sw, dict):
                            for sv in sw.values():
                                if isinstance(sv, dict) and sv.get("name"):
                                    alloc_node_names.add(str(sv["name"]).lower())
                        if nd.get("isKeystone") and nd.get("name"):
                            ks_names.add(str(nd["name"]).lower())

        mg = game_data.gems_by_name.get(main_name)
        mtags = set(mg.tags) if mg else set()
        mlow = main_name.lower()

        # 1. Trigger-only / non-viable standalone main skill
        if mg is not None:
            is_granted = mg.tier == 0 and not ("shapeshift" in mtags and "attack" in mtags)
            if not is_viable_main_skill(mg, granted=is_granted):
                violations["non_viable_main_skill"].append(f"{bid}: {asc} {main_name}")

        # 2. One-button export using a mandatory 2-button skill
        if is_1b_export and mg is not None:
            ok_1b, reason_1b = is_one_button_skill(mg)
            if not ok_1b:
                violations["one_button_requires_setup"].append(f"{bid}: {main_name} ({reason_1b})")

        # 3. Cross-weapon utility mismatch (Crossbow / Quarterstaff gems on wrong weapon)
        if w1_low:
            if "emergency reload" in all_gems and "crossbow" not in w1_low:
                violations["cross_weapon_utility"].append(f"{bid}: Emergency Reload without Crossbow")
            if "shard scavenger" in all_gems and "crossbow" not in w1_low:
                violations["cross_weapon_utility"].append(f"{bid}: Shard Scavenger without Crossbow")
            if "charged staff" in all_gems and "quarterstaff" not in w1_low and "staff" not in w1_low:
                violations["cross_weapon_utility"].append(f"{bid}: Charged Staff without Quarterstaff")

        # 4. Brutality on main skill paired with dead elemental curses/heralds
        if any("brutality" in g for g in main_gems):
            bad_brut = sorted((all_gems & (_ELE_RES_LOWERING_CURSES | _BRUTALITY_BLOCKED_SPIRIT)))
            if bad_brut:
                violations["brutality_dead_ele_utility"].append(f"{bid}: {main_name} -> {bad_brut}")

        # 5. Rakiata's Flow paired with resistance-lowering curses
        if "rakiata's flow" in main_gems:
            bad_rak = sorted(all_gems & _ELE_RES_LOWERING_CURSES)
            if bad_rak:
                violations["rakiata_dead_ele_curse"].append(f"{bid}: {main_name} -> {bad_rak}")

        # 6. Elemental Focus on main skill with unearned elemental ailment config
        if any(g.startswith(("elemental focus", "elemental confluence")) for g in main_gems):
            sec_labeled = [
                (lbl, gs)
                for lbl, gs in groups
                if lbl != "Main Skill" and lbl != "" and not lbl.lower().startswith(("clear", "set-2 clear"))
            ]
            sec_groups = [gs for _lbl, gs in sec_labeled]
            def _has_sec(enablers: frozenset[str]) -> bool:
                return any(
                    ({x.lower() for x in gs} & enablers) and not ({x.lower() for x in gs} & _NO_ELE_AILMENT_SUPPORTS)
                    for gs in sec_groups
                )
            has_active_non_ef_partner = any(
                lbl.lower().startswith((
                    "combo", "co-dps", "muster minion", "minion army", "trigger", "exposure", "amplifier", "boss payoff",
                ))
                and gs[0].lower() != "arctic armour"
                and not ({x.lower() for x in gs} & _NO_ELE_AILMENT_SUPPORTS)
                for lbl, gs in sec_labeled
            )
            bad_ef = []
            if cfg.get("conditionEnemyShocked") is True and not (
                _has_sec(_SECONDARY_SHOCK_ENABLERS) or has_active_non_ef_partner
            ):
                bad_ef.append("Shocked")
            if cfg.get("conditionEnemyIgnited") is True and not (
                _has_sec(_SECONDARY_IGNITE_ENABLERS) or has_active_non_ef_partner
            ):
                bad_ef.append("Ignited")
            if cfg.get("conditionEnemyChilled") is True and not (
                _has_sec(_SECONDARY_CHILL_ENABLERS)
                or has_active_non_ef_partner
            ):
                bad_ef.append("Chilled")
            if bad_ef:
                violations["ele_focus_unearned_ailment"].append(f"{bid}: {main_name} -> {bad_ef}")

        # 7. Power-charge spender conflict with Charged Staff
        if mlow in ("falling thunder", "flicker strike") and "charged staff" in all_gems:
            violations["power_charge_conflict"].append(f"{bid}: {main_name} + Charged Staff")

        # 8. Keystone conflicts
        if "resolute technique" in ks_names and (cfg.get("conditionCritRecently") or "cast on critical" in all_gems):
            violations["keystone_conflict"].append(f"{bid}: Resolute Technique + Crit")
        if "chaos inoculation" in ks_names and ("blood magic" in ks_names or cfg.get("conditionLowLife")):
            violations["keystone_conflict"].append(f"{bid}: Chaos Inoculation + Blood Magic/LowLife")
        if "blood magic" in ks_names and ("mind over matter" in ks_names or "eldritch battery" in ks_names or cfg.get("conditionFullMana")):
            violations["keystone_conflict"].append(f"{bid}: Blood Magic + Mana keystone/FullMana")
        if "chaos inoculation" in ks_names and "mind over matter" in ks_names and "eldritch battery" not in ks_names:
            violations["ci_mom_without_eb"].append(f"{bid}: Chaos Inoculation + Mind Over Matter without Eldritch Battery")
        alloc_node_ids_aud = {
            int(tok.strip())
            for tok in ((spec_el.attrib.get("nodes", "") if spec_el is not None else "").split(","))
            if tok.strip().isdigit()
        }
        if (5817 in alloc_node_ids_aud or "mirage deadeye" in all_gems) and w1_low:
            if not any(wk in w1_low for wk in ("bow", "crossbow", "spear")):
                violations["incompatible_ascendancy_skill_weapon"].append(f"{bid}: Mirage Deadeye on non-Bow/Crossbow/Spear weapon")
        if mlow == "poison trap" and "despair" in all_gems:
            all_items_low_aud = " ".join(items_by_id.values()).lower()
            if ("herald of ash" in all_gems or "elemental weakness" in all_gems) and "plaguefinger" not in all_items_low_aud:
                violations["poison_trap_mismatched_herald_or_curse"].append(f"{bid}: Herald of Ash / Elemental Weakness on pure Poison Trap")
        if mlow == "ancestral warrior totem" and "lingering illusion" in all_gems:
            violations["lingering_illusion_on_endurance_totem"].append(f"{bid}: Lingering Illusion on Endurance-only Ancestral Warrior Totem")

        # 9. Wrong-ascendancy & unverified config flags
        if cfg.get("Unbound"):
            if asc != "Invoker":
                violations["wrong_ascendancy_config"].append(f"{bid}: Unbound on {asc}")
            else:
                from .official_credit import allowed as _unbound_allowed

                if not _unbound_allowed("unbound_cross_ailments", "", actor="Unbound Avatar", source="audit"):
                    violations["unverified_config_flag"].append(f"{bid}: Unbound on Invoker without verified Fury supply")
        if cfg.get("buffQuicksandHourglass") and asc != "Chronomancer":
            violations["wrong_ascendancy_config"].append(f"{bid}: QuicksandHourglass on {asc}")
        if cfg.get("multiplierTailwind"):
            if asc != "Deadeye" or "gathering winds" not in alloc_node_names:
                violations["wrong_ascendancy_config"].append(f"{bid}: Tailwind without Gathering Winds ({asc})")
            elif float(cfg.get("multiplierTailwind") or 0) > 3:
                violations["unverified_config_flag"].append(
                    f"{bid}: multiplierTailwind={cfg.get('multiplierTailwind')} exceeds cautious cap 3"
                )
        if cfg.get("conditionEnemyHasOpenWeakness") and (asc != "Amazon" or "predatory instinct" not in alloc_node_names):
            violations["wrong_ascendancy_config"].append(f"{bid}: OpenWeakness without Predatory Instinct ({asc})")
        if float(cfg.get("ShockStacks") or 0) >= 2 and asc != "Stormweaver":
            violations["wrong_ascendancy_config"].append(f"{bid}: 2x Shock on {asc}")

        # 10. Duplicate curses without Whispers of Doom or Incessant Cacophony (+1 Curse)
        eq_curses = sorted(all_gems & _ALL_CURSES)
        _has_extra_curse = (
            "whispers of doom" in ks_names
            or "incessant cacophony" in alloc_node_names
        )
        if len(eq_curses) > 1 and not _has_extra_curse:
            violations["duplicate_curses"].append(f"{bid}: {eq_curses}")

        # 11. Per-swing / per-volley charge-draining skills must never assume 100% max-charge boss uptime
        if mlow in ("falling thunder", "flicker strike", "bonestorm") and cfg.get("usePowerCharges") is True:
            violations["unearned_per_use_charges"].append(f"{bid}: {main_name} with usePowerCharges=True")
        if mlow in ("spiral volley", "glacial lance") and cfg.get("useFrenzyCharges") is True and not cfg.get("overrideFrenzyCharges"):
            violations["unearned_per_use_charges"].append(f"{bid}: {main_name} with useFrenzyCharges=True")

        # 12. Belt Charm Slots cap, Chaos Inoculation + ES-Bypass lethality, Sigil of Power without Chiming Staff,
        #     Set-2 Clear XML parity, and non-empty leveling Blasphemy / innate spells
        slots_by_name_aud: dict[str, str] = {}
        for sl in root.findall(".//Items//Slot"):
            snm = sl.attrib.get("name", "")
            iid = sl.attrib.get("itemId", "")
            if snm and iid and iid != "0" and snm not in slots_by_name_aud:
                slots_by_name_aud[snm] = items_by_id.get(iid, "")
        eq_charms = sum(1 for i in range(1, 7) if f"Charm {i}" in slots_by_name_aud)
        belt_txt = slots_by_name_aud.get("Belt", "")
        m_belt_cs = re.search(r"Charm Slots:\s*(\d+)", belt_txt)
        quest_slot = int(
            any("Medallion" in i.get("name", "") and "Charm Slot" in i.get("string", "")
                for i in root.iter("Input")) or 22820 in alloc_node_ids_aud  # a passive since PoB 0.28
        )
        # Include PoE2 1.0.1 passive/item sources of +Charm Slots (Hunter's Talisman 33099, Rune of Liberation,
        # Idol of Maxarius, Bloodmarked `of Blood`, AssassinCoinIntricateSigils1) up to Preview's 6-slot cap.
        passive_charm_slots = 1 if (33099 in alloc_node_ids_aud or "hunter's talisman" in alloc_node_names) else 0
        extra_item_charm_slots = 0
        for sname_c, raw_c in slots_by_name_aud.items():
            if sname_c.startswith("Charm ") or sname_c.endswith(" Swap"):
                continue
            for ln_c in raw_c.splitlines():
                clean_c = re.sub(r"\{[^}]+\}", "", ln_c).strip()
                m_add_c = re.match(r"^(?:Has\s+)?\+(\d+)\s+(?:to\s+)?Charm\s+Slots?$", clean_c, re.I)
                if m_add_c and sname_c != "Belt":
                    extra_item_charm_slots += int(m_add_c.group(1))
                elif m_add_c and sname_c == "Belt" and "of blood" in raw_c.lower():
                    # Bloodmarked `of Blood` adds global Stat[15677] num_charm_slots outside Belt's local Charm Slots header.
                    extra_item_charm_slots += int(m_add_c.group(1))
        if m_belt_cs:
            allowed_charms = min(6, int(m_belt_cs.group(1)) + quest_slot + passive_charm_slots + extra_item_charm_slots)
            if eq_charms > allowed_charms:
                violations["charm_slots_exceeded"].append(
                    f"{bid}: {eq_charms} charms > allowed {allowed_charms} "
                    f"(belt {m_belt_cs.group(1)} + quest {quest_slot} + passives {passive_charm_slots} + extra {extra_item_charm_slots})"
                )

        if "chaos inoculation" in ks_names and 27491 in alloc_node_ids_aud:
            violations["ci_es_bypass_lethal"].append(f"{bid}: Chaos Inoculation + Heavy Buffer (27491)")

        if "sigil of power" in all_gems:
            w1_swap_low = slots_by_name_aud.get("Weapon 1 Swap", "").lower()
            if "chiming staff" not in w1_low and "chiming staff" not in w1_swap_low:
                violations["sigil_without_chiming_staff"].append(f"{bid}: Sigil of Power without Chiming Staff")

        for stg_aud in (data.get("levelingStages") or ()):
            w1_stg = next((it for it in (stg_aud.get("gearSlots") or ()) if it.get("slot") == "Weapon 1"), None)
            w1_stg_mods = " | ".join(str(x) for x in ((w1_stg or {}).get("mods") or ()))
            for sgrp_aud in (stg_aud.get("skillGroups") or ()):
                gn_aud = str(sgrp_aud.get("name") or "")
                if gn_aud in ("Firebolt", "Freezing Shards", "Lightning Bolt", "Chaos Bolt"):
                    if "Grants Skill:" in w1_stg_mods and gn_aud not in w1_stg_mods:
                        violations["innate_spell_mismatch"].append(f"{bid} Lv{stg_aud.get('level')}: {gn_aud} vs {w1_stg_mods[:60]}")
                if gn_aud == "Blasphemy":
                    sups_aud = sgrp_aud.get("supports") or []
                    has_cu_aud = any(
                        (game_data.gems_by_name.get(str(sn)) is not None and not game_data.gems_by_name[str(sn)].is_support)
                        for sn in sups_aud
                    )
                    if not has_cu_aud:
                        violations["blasphemy_without_active_curse"].append(f"{bid} Lv{stg_aud.get('level')}: {sups_aud}")

        if idx_fp.exists() and "idx_data" in locals():
            b_idx_rec = (idx_data.get("builds") or {}).get(bid) or {}
            cs_nm = str(b_idx_rec.get("clearSkill") or "").strip()
            if cs_nm:
                if bool(b_idx_rec.get("oneButton")):
                    violations["one_button_has_clear_skill"].append(f"{bid}: {cs_nm}")
                if cs_nm.lower() not in all_gems:
                    violations["clear_skill_missing_from_xml"].append(f"{bid}: {cs_nm}")

        # 13. Check variant & stage PoB2 codes for negative SpiritUnreserved + 7-stage Power Curve presence
        for sub_lbl, sub_pob in [
            *[(f"variant:{vk}", str((vd or {}).get("pobCode") or "")) for vk, vd in ((data.get("variants") or {}).items()) if isinstance(vd, dict)],
            *[(f"stage:{st_d.get('stage')}", str(st_d.get("pobCode") or "")) for st_d in (data.get("levelingStages") or ()) if isinstance(st_d, dict)],
        ]:
            if not sub_pob:
                continue
            try:
                sub_xml = zlib.decompress(base64.urlsafe_b64decode(sub_pob + "===")).decode("utf-8", errors="replace")
                sub_root = ET.fromstring(sub_xml)
                sub_b = sub_root.find(".//Build")
                if sub_b is not None:
                    for pst_s in sub_b.findall("PlayerStat"):
                        if pst_s.attrib.get("stat") == "SpiritUnreserved":
                            if float(pst_s.attrib.get("value") or 0.0) < -1e-4:
                                violations["negative_variant_or_stage_spirit"].append(f"{bid} ({sub_lbl}): {pst_s.attrib.get('value')} Spirit")
                            break
            except Exception:
                violations["corrupt_variant_or_stage_pob_xml"].append(f"{bid} ({sub_lbl})")

        # 14. Per-node PoB2 impact sanity (prevent FullDPS vs CombinedDPS multi-count mismatch or dropped item-Spirit baseline)
        ni_map = data.get("nodeImpacts")
        if isinstance(ni_map, dict) and ni_map:
            from collections import Counter

            extreme_dps_counts: Counter[float] = Counter()
            large_spirit_counts: Counter[int] = Counter()
            for vec_ni in ni_map.values():
                if not isinstance(vec_ni, list) or len(vec_ni) < 2:
                    continue
                dps_ni = round(float(vec_ni[0] or 0.0), 1)
                if dps_ni >= 300.0:
                    extreme_dps_counts[dps_ni] += 1
                if len(vec_ni) >= 3:
                    sp_ni = int(round(float(vec_ni[2] or 0.0)))
                    if abs(sp_ni) >= 130:
                        large_spirit_counts[sp_ni] += 1
            for val_d, cnt_d in extreme_dps_counts.items():
                if cnt_d >= 4:
                    violations["spurious_identical_node_dps_impact"].append(f"{bid}: {cnt_d} nodes report +{val_d}% DPS")
            for val_s, cnt_s in large_spirit_counts.items():
                if cnt_s >= 4:
                    violations["spurious_identical_node_spirit_impact"].append(f"{bid}: {cnt_s} nodes report {val_s:+d} Spirit")

        # 15. PoE2 1.0 Runic Ward resource gate, Fuel-gated 1-Button guard, and 1.00x dead support check
        from poe2_engine.data_extractor import (
            is_unmodeled_dead_support,
            items_grant_runic_ward,
            requires_mana_fuel_spending,
            requires_runic_ward_pool,
        )

        has_ward_xml = items_grant_runic_ward(
            [{"raw": txt_it} for txt_it in items_by_id.values()],
            game_data=game_data,
            allocated_nodes=alloc_node_ids_aud,
        )
        if not has_ward_xml:
            for g_low in sorted(all_gems):
                g_obj_aud = next((gx for gx in game_data.gems_by_name.values() if gx.name.lower() == g_low), None)
                if g_obj_aud is not None and requires_runic_ward_pool(g_obj_aud):
                    violations["unpayable_runic_ward_gem"].append(f"{bid}: {g_obj_aud.name} with 0 Runic Ward")
        if is_1b_export and mg is not None and requires_mana_fuel_spending(mg):
            violations["one_button_fuel_gated_skill"].append(f"{bid}: {main_name} requires spending Mana on other skills for Fuel")
        for g_m_low in sorted(main_gems):
            g_m_obj = next((gx for gx in game_data.gems_by_name.values() if gx.name.lower() == g_m_low), None)
            if g_m_obj is not None and is_unmodeled_dead_support(g_m_obj):
                violations["dead_unmodeled_channel_support"].append(f"{bid}: {g_m_obj.name} in Main Skill")

        # 16. PoE2 1.0 [Detonator] tag integrity (Flame Wall is NOT a Gas Cloud detonator!) +
        #     Captured Spectre / Tamed Companion Act & area-level campaign spawn gate
        has_leave_no_trace = 52001 in alloc_node_ids_aud
        for lbl_d, gs_d in groups:
            if not gs_d:
                continue
            lbl_d_low = lbl_d.strip().lower()
            lead_low = gs_d[0].strip().lower()
            if lbl_d_low.startswith("detonator (") and not has_leave_no_trace:
                g_det = next((gx for gx in game_data.gems_by_name.values() if gx.name.lower() == lead_low), None)
                if g_det is None or "detonator" not in {t.lower() for t in g_det.tags}:
                    violations["non_detonator_labeled_detonator"].append(f"{bid}: {lbl_d} -> {gs_d[0]}")
            if (
                mlow in ("gas arrow", "gas grenade")
                and lbl_d_low.startswith("combo (")
                and lead_low == "flame wall"
                and not has_leave_no_trace
            ):
                violations["flame_wall_gas_combo_partner"].append(f"{bid}: {main_name} paired with {lbl_d}")

        if mlow in ("summon spectre", "tamed companion"):
            sm_nm_aud = str(data.get("skillMinionName") or "")
            if not sm_nm_aud and idx_fp.exists() and "idx_data" in locals():
                sm_nm_aud = str(((idx_data.get("builds") or {}).get(bid) or {}).get("skillMinionName") or "")
            cm_aud = game_data.resolve_captured_minion(
                skill_minion_name=sm_nm_aud,
                kind=("spectre" if mlow == "summon spectre" else "beast"),
            )
            if cm_aud is not None and cm_aud.min_spawn_level > 0:
                for stg_cm in (data.get("levelingStages") or ()):
                    st_lvl_cm = int(stg_cm.get("level") or 0)
                    st_sk_cm = str(stg_cm.get("skill") or "").strip().lower()
                    # Stage max_gem_req_level is up to 1 level below boss stage level (e.g. Act 4 Lv 53 stage covers Lv 52 areas)
                    if st_sk_cm == mlow and st_lvl_cm + 1 < cm_aud.min_spawn_level:
                        violations["premature_spectre_or_beast_stage"].append(
                            f"{bid} Stage {stg_cm.get('stage')} (Lv {st_lvl_cm}): {cm_aud.name} requires {cm_aud.min_spawn_zone} (Lv {cm_aud.min_spawn_level})"
                        )
            # 18. Reject suicide / self-destruct / unbindable / orphaned-banner captured minions (e.g. Zealous Excavator)
            from poe2_engine.data_extractor import is_unviable_sustained_captured_minion

            xml_sm_id = ""
            for gm_el in root.findall(".//Skills//Skill//Gem"):
                if gm_el.attrib.get("skillMinion"):
                    xml_sm_id = str(gm_el.attrib.get("skillMinion") or "").strip()
                    break
            cm_xml_aud = game_data.captured_minions_by_id.get(game_data.resolve_captured_minion_id(xml_sm_id)) if xml_sm_id else cm_aud
            if is_unviable_sustained_captured_minion(cm_xml_aud or cm_aud):
                violations["suicide_or_unbindable_captured_minion"].append(
                    f"{bid}: {sm_nm_aud or xml_sm_id or 'unknown'} ({getattr(cm_xml_aud or cm_aud, 'id', xml_sm_id)})"
                )

        # 17. Weapon Set 1 / Weapon Set 2 Trunk Invariance, Client Jewel/Keystone Law, Set-2 Skill Binding & Progressive Stage Ramp
        from poe2_engine.tree_optimizer import is_trunk_protected_node

        xml_ws1_ids: list[int] = []
        xml_ws2_ids: list[int] = []
        if spec_el is not None:
            for ws_el in spec_el.findall(".//WeaponSetNodes"):
                ws_id_str = str(ws_el.attrib.get("id", "")).strip()
                ws_nds = [int(t.strip()) for t in (ws_el.attrib.get("nodes", "") or "").split(",") if t.strip().isdigit()]
                if ws_id_str == "1":
                    xml_ws1_ids.extend(ws_nds)
                elif ws_id_str == "2":
                    xml_ws2_ids.extend(ws_nds)

        b_idx_ws = ((idx_data.get("builds") or {}).get(bid) or {}) if (idx_fp.exists() and "idx_data" in locals()) else {}
        rec_ws1_ids = [int(x) for x in (b_idx_ws.get("ws1Nodes") or xml_ws1_ids)]
        rec_ws2_ids = [int(x) for x in (b_idx_ws.get("ws2Nodes") or xml_ws2_ids)]

        if is_1b_export and (rec_ws1_ids or rec_ws2_ids or xml_ws2_ids):
            violations["one_button_has_weapon_set_split"].append(f"{bid}: ws1={len(rec_ws1_ids)} ws2={len(rec_ws2_ids)}")

        for wn1_aud in rec_ws1_ids:
            nd1_aud = game_data.nodes.get(wn1_aud, {})
            if is_trunk_protected_node(nd1_aud, allow_attribute_bridge=False):
                violations["trunk_protected_node_in_ws1"].append(f"{bid}: WS1 node {wn1_aud} ({nd1_aud.get('name')})")
        for wn2_aud in rec_ws2_ids:
            nd2_aud = game_data.nodes.get(wn2_aud, {})
            if is_trunk_protected_node(nd2_aud, allow_attribute_bridge=True):
                violations["trunk_protected_node_in_ws2"].append(f"{bid}: WS2 node {wn2_aud} ({nd2_aud.get('name')})")

        if rec_ws2_ids or xml_ws2_ids:
            has_bound_set2_skill = any(
                str(sk_el.attrib.get("enabled", "true")).lower() != "false"
                and str(sk_el.attrib.get("set1", "true")).lower() == "false"
                and str(sk_el.attrib.get("set2", "true")).lower() != "false"
                for sk_el in root.findall(".//Skills//Skill")
            )
            if not has_bound_set2_skill:
                violations["orphan_ws2_without_set2_skill"].append(f"{bid}: {len(rec_ws2_ids or xml_ws2_ids)} WS2 nodes with 0 Set-2 bound skills")

            stgs_ws_aud = data.get("levelingStages") or []
            if len(stgs_ws_aud) >= 9 and len(rec_ws2_ids) >= 6:
                mid_stg_ws2 = stgs_ws_aud[-2].get("ws2") or []
                if not mid_stg_ws2:
                    violations["abrupt_stage9_ws2_cliff"].append(f"{bid}: Stage 8 ws2=0 -> Stage 9 ws2={len(rec_ws2_ids)}")

        # 19. Boss TTK vs Displayed Effective DPS Consistency Gate (prevents double-counted shotgun / meta multipliers)
        if b_idx_ws:
            aud_dps = float(b_idx_ws.get("dps") or 0.0)
            aud_ttk = float(b_idx_ws.get("bossTtk") or 999.0)
            aud_kill = float(b_idx_ws.get("bossKillPct") or 0.0)
            life_aud, immune_aud = pinnacle_suite_life_and_immunity()
            if aud_kill >= 90.0 and aud_dps > 1.0 and aud_ttk > immune_aud + 0.1:
                implied_dps = life_aud / max(0.25, aud_ttk - immune_aud)
                if implied_dps > aud_dps * 1.70:
                    violations["double_counted_shotgun_or_meta_ttk"].append(
                        f"{bid}: TTK {aud_ttk:.1f}s implies {implied_dps:,.0f} DPS vs displayed {aud_dps:,.0f} ({implied_dps / aud_dps:.2f}x)"
                    )

        # 20. Dead Archmage (Channelling / Totem), Infernal Flame + Mana Gems clash, and Wildsurge on Sustained Storms
        from poe2_engine.data_extractor import has_pyromantic_pact

        mg_tags_aud = {t.lower() for t in (mg.tags if mg is not None else ())}
        has_infernal_flame_aud = has_pyromantic_pact(game_data, alloc_node_ids_aud) or bool(
            data.get("hasInfernalFlame")
        )
        if "archmage" in all_gems and ("channelling" in mg_tags_aud or "totem" in mg_tags_aud):
            violations["dead_archmage_on_channelling_or_totem"].append(
                f"{bid}: Archmage equipped on {main_name} (tags={sorted(mg_tags_aud & {'channelling', 'totem'})})"
            )
        if has_infernal_flame_aud:
            pyro_clashes = sorted(all_gems & {"archmage", "mana remnants", "mana tempest", "clarity i", "clarity ii"})
            if pyro_clashes:
                violations["pyromantic_pact_mana_gem_clash"].append(
                    f"{bid}: Infernal Flame paired with {pyro_clashes}"
                )
        if "storm" in mg_tags_aud and "duration" in mg_tags_aud:
            has_wildsurge_aud = any(
                str((game_data.nodes.get(int(nid_a)) or {}).get("name", "")).strip().lower() == "wildsurge incantation"
                for nid_a in alloc_node_ids_aud
            )
            if has_wildsurge_aud:
                violations["wildsurge_on_sustained_storm"].append(
                    f"{bid}: Wildsurge Incantation allocated on sustained storm {main_name}"
                )

        # 21. Dead Zenith on Totems & Unearned Charge-Gated Meta Totem Count (>1 without repeatable charge engine or Ancestral Bond)
        if "totem" in mg_tags_aud:
            dead_zen = sorted(main_gems & {"zenith i", "zenith ii"})
            if dead_zen:
                violations["dead_zenith_on_totem"].append(f"{bid}: {dead_zen} linked to {main_name}")
            if "conditional" in mg_tags_aud:
                xml_tot_cnt = 1
                for sk0_el in root.findall(".//Skills//Skill")[:1]:
                    for gm_t in sk0_el.findall("Gem"):
                        c_val = int(gm_t.attrib.get("count", "1") or "1")
                        if c_val > xml_tot_cnt:
                            xml_tot_cnt = c_val
                if xml_tot_cnt > 1:
                    has_ab_aud = any(
                        str((game_data.nodes.get(int(nid_a)) or {}).get("name", "")).strip().lower() == "ancestral bond"
                        for nid_a in alloc_node_ids_aud
                    )
                    has_res_aud = any(
                        str((game_data.nodes.get(int(nid_a)) or {}).get("name", "")).strip().lower() == "resonance"
                        for nid_a in alloc_node_ids_aud
                    )
                    raw_items_aud = " ".join(str(x).lower() for x in items_by_id.values())
                    has_rep_engine = (
                        has_ab_aud
                        or "voll's protector" in raw_items_aud
                        or "redflare conduit" in raw_items_aud
                        or "hateforge" in raw_items_aud
                        or "siphoning strike" in all_gems
                        or "enduring cry" in all_gems
                        or (has_res_aud and "combat frenzy" in all_gems)
                    )
                    if not has_rep_engine:
                        violations["unearned_charge_totem_count"].append(
                            f"{bid}: {main_name} count={xml_tot_cnt} without repeatable charge engine or Ancestral Bond"
                        )

        # 22. Combo Partner <-> Mechanic Label Integrity (e.g. Ball Lightning produces [shock], never [ignite]!)
        from poe2_engine.synergy import get_synergy_graph

        sg_aud = get_synergy_graph(game_data)
        cp_aud = str(data.get("comboPartner") or b_idx_ws.get("comboPartner") or "").strip()
        lp_aud = (
            sg_aud.resolve_combo_partner(mg, one_button=False, preferred_partner=cp_aud or None)
            if mg is not None
            else None
        )

        def _valid_mechs_for_pair(p_name_s: str) -> set[str]:
            if mg is None:
                return set()
            m_sm_x = sg_aud.mechanics.get(mg.name)
            p_sm_x = sg_aud.mechanics.get(p_name_s)
            sh_x: set[str] = set()
            if m_sm_x is not None and p_sm_x is not None:
                sh_x |= set((p_sm_x.produces & m_sm_x.consumes) | (m_sm_x.produces & p_sm_x.consumes))
            if lp_aud is not None and lp_aud.partner_skill.strip().lower() == p_name_s.strip().lower() and lp_aud.mechanic:
                sh_x.add(lp_aud.mechanic)
            return sh_x

        cp_aud = str(data.get("comboPartner") or b_idx_ws.get("comboPartner") or "").strip()
        cm_aud_str = str(data.get("comboMechanic") or b_idx_ws.get("comboMechanic") or "").strip()
        if cp_aud and cm_aud_str and mg is not None:
            shared_aud = _valid_mechs_for_pair(cp_aud)
            if shared_aud and cm_aud_str not in shared_aud:
                violations["mislabeled_combo_partner_mechanic"].append(
                    f"{bid}: {mg.name} + {cp_aud} labeled [{cm_aud_str}] (valid={sorted(shared_aud)})"
                )
        for lbl_cm, _gs_cm in groups:
            m_cl = re.match(r"^(?:Combo|Co-DPS) \(([^\[\]]+?) \[([^\]]+)\]\)$", lbl_cm.strip())
            if m_cl and mg is not None:
                p_lbl_nm, mech_lbl_nm = m_cl.group(1).strip(), m_cl.group(2).strip()
                shared_l = _valid_mechs_for_pair(p_lbl_nm)
                if shared_l and mech_lbl_nm not in shared_l:
                    violations["mislabeled_combo_partner_mechanic"].append(
                        f"{bid}: group '{lbl_cm}' mismatches valid={sorted(shared_l)}"
                    )

        # 23. Campaign Leveling Carry Skill Integrity (never assign combo-only/cooldown primers like Volcano/Frost Bomb/Snap as solo carries)
        from poe2_engine.leveling import _NON_CARRY_SETUP_SKILLS

        stgs_carry_aud = data.get("levelingStages") or []
        target_sk_aud = str(stgs_carry_aud[-1].get("skill") or main_name).strip() if stgs_carry_aud else main_name
        for s_idx_c, stg_c in enumerate(stgs_carry_aud[:6]):
            sk_c = str(stg_c.get("skill") or "").strip()
            if not sk_c or sk_c.lower() == target_sk_aud.lower():
                continue
            if sk_c.lower() in _NON_CARRY_SETUP_SKILLS:
                violations["banned_campaign_carry_skill"].append(
                    f"{bid}: Stage {s_idx_c + 1} (Lv {stg_c.get('level')}) uses primer/setup '{sk_c}' as carry for '{target_sk_aud}'"
                )

        # 24. Zero-Evasion Ghost Dance / Stalking Panther Mismatch (Ghost Dance heals 5% of Evasion; Stalking Panther doubles Helm/Glove/Boot Evasion)
        pob_evasion_aud = 0.0
        pob_evade_aud = 0.0
        for ps_el in root.findall(".//Build/PlayerStat"):
            st_nm = ps_el.attrib.get("stat", "")
            if st_nm == "Evasion":
                try:
                    pob_evasion_aud = float(ps_el.attrib.get("value", "0") or 0.0)
                except ValueError:
                    pass
            elif st_nm == "EvadeChance":
                try:
                    pob_evade_aud = float(ps_el.attrib.get("value", "0") or 0.0)
                except ValueError:
                    pass
        if pob_evasion_aud < 400.0 and pob_evade_aud < 4.0:
            if "ghost dance" in all_gems:
                violations["dead_zero_evasion_ghost_dance"].append(
                    f"{bid}: Ghost Dance reserved with Evasion={pob_evasion_aud:.0f} ({pob_evade_aud:.1f}% Evade)"
                )
            if 63254 in alloc_node_ids_aud:
                violations["dead_zero_evasion_stalking_panther"].append(
                    f"{bid}: Stalking Panther allocated with Evasion={pob_evasion_aud:.0f} ({pob_evade_aud:.1f}% Evade)"
                )

    return ExportAuditReport(scanned_files=scanned, violations=dict(violations))

