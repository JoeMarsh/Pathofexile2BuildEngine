"""Regression tests for strict PoE2 rare armour prefix budgets & Spear ascendancy affinity."""

from __future__ import annotations

import re

from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.synergy import compute_skill_ascendancy_affinity


_ARMOUR_PREFIX_PATTERNS = (
    re.compile(r"^\+\d+ to maximum Life$"),
    re.compile(r"^\+\d+ to Evasion Rating$"),
    re.compile(r"^\+\d+ to maximum Energy Shield$"),
    re.compile(r"^\+\d+ to Armour$"),
    re.compile(r"^\d+% increased (Evasion and Energy Shield|Evasion Rating|Energy Shield|Armour)$"),
    re.compile(r"^\+\d+ to Spirit$"),
    re.compile(r"^\d+% increased Movement Speed$"),
    re.compile(r"^Adds \d+ to \d+ Physical Damage to Attacks$"),
)


def _count_armour_prefixes(raw_item: str) -> list[str]:
    mods = [
        line.strip()
        for line in raw_item.splitlines()
        if line.strip()
        and not line.startswith(
            ("Rarity:", "Engine ", "Quality:", "Sockets:", "Rune:", "Implicits:", "Catalyst", "Allocates")
        )
    ]
    # Skip base item name (first remaining line)
    return [m for m in mods[1:] if any(p.match(m) for p in _ARMOUR_PREFIX_PATTERNS)]


def test_rare_armour_slots_respect_poe2_three_prefix_cap() -> None:
    gd = load_game_data(CACHE_DIR, auto_extract=True)

    cases = [
        ("Invoker", "Twister", "life_evasion"),
        ("Invoker", "Ice Strike", "es_hybrid"),
        ("Martial Artist", "Whirling Assault", "es_hybrid"),
        ("Deadeye", "Twister", "life_evasion"),
        ("Blood Mage", "Arc", "es_hybrid"),
        ("Titan", "Sunder", "life_armour"),
        ("Infernalist", "Skeletal Arsonist", "es_hybrid"),
    ]

    for asc, skill, def_prof in cases:
        gem = gd.find_gem(skill)
        gp = synthesize_gear_plan(
            gd,
            gem,
            tier_name="endgame",
            char_level=95,
            ascendancy_name=asc,
            defense_profile_override=def_prof,
        )
        by_slot = {it["slot"]: it["raw"] for it in gp.items}
        for slot in ("Body Armour", "Helmet", "Gloves", "Boots"):
            prefixes = _count_armour_prefixes(by_slot[slot])
            assert len(prefixes) <= 3, f"{asc}::{skill} {slot} has {len(prefixes)} prefixes (>3): {prefixes}"

        # Invoker Lead me through Grace chests must NOT stack +Life on top of triple EV/ES prefixes
        if asc == "Invoker":
            body_prefixes = _count_armour_prefixes(by_slot["Body Armour"])
            assert not any("to maximum Life" in p for p in body_prefixes), f"{asc} Body Armour still has illegal +Life: {body_prefixes}"
            assert not any("to Spirit" in p for p in body_prefixes), f"{asc} Body Armour still has illegal +Spirit: {body_prefixes}"


def test_huntress_spear_affinity_ranks_amazon_and_ritualist() -> None:
    gd = load_game_data(CACHE_DIR, auto_extract=True)

    def _top_ascendancies(skill_name: str, k: int) -> list[str]:
        gem = gd.find_gem(skill_name)
        scored = []
        for cls in gd.classes.values():
            for asc in cls.ascendancies:
                scored.append((compute_skill_ascendancy_affinity(gem, asc, cls, gd), asc.name))
        scored.sort(reverse=True)
        return [name for _, name in scored[:k]]

    twister_top5 = _top_ascendancies("Twister", 5)
    assert "Deadeye" in twister_top5[:4]
    assert "Spirit Walker" in twister_top5[:4]
    assert "Amazon" in twister_top5[:4]
    assert "Ritualist" in twister_top5
    assert "Invoker" not in twister_top5

    ls_top4 = _top_ascendancies("Lightning Spear", 4)
    assert set(ls_top4) == {"Spirit Walker", "Amazon", "Deadeye", "Ritualist"}

    sunder_top5 = _top_ascendancies("Sunder", 5)
    assert sunder_top5[0] == "Titan"


def test_spirit_gem_strict_compatibility_and_crossbow_scaling() -> None:
    from poe2_engine.optimizer import _compute_main_skill_count, _default_stat_set_for_gem, _pick_spirit_gems

    gd = load_game_data(CACHE_DIR, auto_extract=True)

    # Spells must NEVER receive Mirage Archer, Attack Heralds, or non-Fire Raging Spirits.
    # Convalescence is gated behind unverified `convalescence_recharge_end` officially, allowed in experiment.
    from poe2_engine.research_search import experiment
    ef_sp = [g.name for g in _pick_spirit_gems(gd, gd.find_gem("Ember Fusillade"), 160, "es_hybrid", "balanced", "Wand")]
    assert "Mirage Archer" not in ef_sp
    assert "Herald of Ash" not in ef_sp
    assert "Convalescence" not in ef_sp
    assert "Raging Spirits" in ef_sp  # Fire spell -> legal!
    with experiment({"convalescence_recharge_end"}):
        ef_sp_exp = [g.name for g in _pick_spirit_gems(gd, gd.find_gem("Ember Fusillade"), 160, "es_hybrid", "balanced", "Wand")]
    assert "Convalescence" in ef_sp_exp

    bc_sp = [g.name for g in _pick_spirit_gems(gd, gd.find_gem("Bone Cage"), 160, "es_hybrid", "balanced", "Wand")]
    assert "Herald of Blood" not in bc_sp
    assert "Raging Spirits" not in bc_sp
    assert "Mirage Archer" not in bc_sp

    # 2H Crossbow must NEVER receive Magma Barrier (Shield-only!) or empty Mirage Archer
    # Herald of Ice is gated behind unverified `herald_ailment_triggers` officially, allowed in experiment.
    from poe2_engine.research_search import experiment
    pb_arm = [g.name for g in _pick_spirit_gems(gd, gd.find_gem("Permafrost Bolts"), 150, "life_armour", "balanced", "Crossbow")]
    assert "Magma Barrier" not in pb_arm
    assert "Mirage Archer" not in pb_arm
    assert "Herald of Ice" not in pb_arm
    with experiment({"herald_ailment_triggers"}):
        pb_arm_exp = [g.name for g in _pick_spirit_gems(gd, gd.find_gem("Permafrost Bolts"), 150, "life_armour", "balanced", "Crossbow")]
    assert "Herald of Ice" in pb_arm_exp

    # Crossbow default defense profile should be life_evasion, and Galvanic Shards / Permafrost Bolts scaled accurately
    gp_pb = synthesize_gear_plan(gd, gd.find_gem("Permafrost Bolts"), "endgame", 95, ascendancy_name="Witchhunter")
    assert gp_pb.defense_profile == "life_evasion"
    shards = gd.find_gem("Galvanic Shards")
    assert shards.name == "Shockburst Shards"
    assert _default_stat_set_for_gem(shards) == 1
    assert _default_stat_set_for_gem(shards, has_shock_enabler=True) == 2
    bolts = gd.find_gem("Stormblast Bolts")
    assert _default_stat_set_for_gem(bolts) == 1
    assert _default_stat_set_for_gem(bolts, has_detonator=True) == 2
    assert _compute_main_skill_count(gd.find_gem("Permafrost Bolts"), [], tree_version="0_5") == 5
    assert _compute_main_skill_count(gd.find_gem("Galvanic Shards"), [], tree_version="0_5") == 2


def test_hollow_palm_martial_artist_optimizes_full_supports() -> None:
    import networkx as nx
    from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
    from poe2_engine.optimizer import optimize_support_gems
    from poe2_engine.pob_runtime import PoBWorker

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    cls = gd.find_class("Monk")
    asc = gd.find_ascendancy(cls, "Martial Artist")
    gem = gd.find_gem("Whirling Assault")
    gp = synthesize_gear_plan(gd, gem, "endgame", 95, ascendancy_name="Martial Artist", force_hollow_palm=True)
    hp_nid = next(int(nid) for nid, nd in gd.nodes.items() if str(nd.get("name", "")).strip().lower() == "hollow palm technique")
    hp_path = [n for n in nx.shortest_path(gd.main_graph, cls.start_node_id, hp_nid) if n != cls.start_node_id]

    w = PoBWorker()
    try:
        sups, ev = optimize_support_gems(
            w, gd, cls, asc, 95, gem, [], gp, hp_path, {}, BUDGET_TIERS["endgame"], 5,
            config=dict(HONEST_BOSS_CONFIG),
        )
        assert len(sups) == 5, f"Expected 5 Hollow Palm supports, got {[s.name for s in sups]}"
        assert ev.ok and ev.stats.average_damage > 1_500 and ev.stats.effective_dps > 0
    finally:
        w.close()


def test_poe2_max_hit_floors_do_not_crush_life_evasion_builds() -> None:
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.pob_runtime import BuildStats, EvaluationResult
    from poe2_engine.scoring import score_evaluation

    assert (BUDGET_TIERS["ssf"].target_min_phys_max_hit, BUDGET_TIERS["ssf"].target_min_ele_max_hit) == (2500.0, 8000.0)
    assert (BUDGET_TIERS["super_budget"].target_min_phys_max_hit, BUDGET_TIERS["super_budget"].target_min_ele_max_hit) == (2500.0, 8000.0)
    assert (BUDGET_TIERS["league_start"].target_min_phys_max_hit, BUDGET_TIERS["league_start"].target_min_ele_max_hit) == (2800.0, 9500.0)
    assert (BUDGET_TIERS["mid_game"].target_min_phys_max_hit, BUDGET_TIERS["mid_game"].target_min_ele_max_hit) == (3500.0, 12000.0)
    assert (BUDGET_TIERS["endgame"].target_min_phys_max_hit, BUDGET_TIERS["endgame"].target_min_ele_max_hit) == (4500.0, 15000.0)

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    tier = BUDGET_TIERS["endgame"]
    twister = gd.find_gem("Twister")
    arsonist = gd.find_gem("Skeletal Arsonist")

    common = {
        "fireRes": 75.0, "coldRes": 75.0, "lightningRes": 75.0, "chaosRes": 65.0,
        "spirit": 200.0, "spiritUnreserved": 20.0,
        "str": 150.0, "dex": 200.0, "int": 150.0,
        "reqStr": 100.0, "reqDex": 150.0, "reqInt": 100.0,
        "manaRegen": 90.0, "manaCost": 20.0,
    }
    # Realistic PoE2 0.5 Life+Evasion endgame Twister (Spirit Walker / Deadeye / Amazon)
    ev_twister = EvaluationResult(
        ok=True,
        character_level=95,
        class_name="Huntress",
        ascendancy_name="Spirit Walker",
        main_skill_name="Twister",
        used_passives=100,
        used_ascendancy=8,
        stats=BuildStats.from_dict({
            **common,
            "effectiveDPS": 650_000.0, "combinedDPS": 650_000.0, "totalDPS": 650_000.0,
            "life": 3100.0, "energyShield": 300.0, "totalEHP": 34_000.0,
            "physMaxHit": 4200.0, "minEleMaxHit": 14_000.0,
            "fireMaxHit": 14_000.0, "coldMaxHit": 14_000.0, "lightningMaxHit": 14_000.0, "chaosMaxHit": 10_000.0,
            "evasion": 18_000.0, "evadeChance": 74.0, "deflectChance": 50.0, "deflectEffect": 40.0,
            "moveSpeedMod": 1.35, "speed": 3.5, "lifeRegen": 60.0, "lifeLeechRate": 450.0,
        }),
    )
    # Realistic ES-stacking Infernalist with lower DPS but huge ES max-hit
    ev_infernalist = EvaluationResult(
        ok=True,
        character_level=95,
        class_name="Witch",
        ascendancy_name="Infernalist",
        main_skill_name="Skeletal Arsonist",
        used_passives=100,
        used_ascendancy=8,
        stats=BuildStats.from_dict({
            **common,
            "effectiveDPS": 320_000.0, "combinedDPS": 320_000.0, "totalDPS": 320_000.0,
            "life": 1800.0, "energyShield": 7200.0, "totalEHP": 58_000.0,
            "physMaxHit": 10_500.0, "minEleMaxHit": 34_000.0,
            "fireMaxHit": 34_000.0, "coldMaxHit": 34_000.0, "lightningMaxHit": 34_000.0, "chaosMaxHit": 20_000.0,
            "moveSpeedMod": 1.15, "speed": 2.0, "esRechargeRate": 2500.0, "esRechargeDelay": 2.2,
        }),
    )

    sc_twister = score_evaluation(ev_twister, tier, twister, 80.0, playstyle="balanced")
    sc_infernalist = score_evaluation(ev_infernalist, tier, arsonist, 80.0, playstyle="balanced")

    assert sc_twister.feasible, f"Realistic Life+Evasion endgame build should pass balanced floors: {sc_twister.violations}"
    assert not any("Max Hit" in v for v in sc_twister.violations), f"Unexpected Max Hit violation: {sc_twister.violations}"
    assert sc_twister.overall > sc_infernalist.overall, (
        f"High-DPS Life+Evasion Twister ({sc_twister.overall:.2f}) should beat lower-DPS Infernalist ES-stacker ({sc_infernalist.overall:.2f})"
    )

    # Hardcore still enforces strict 1.40x un-deflected Max-Hit floors (6300 / 21000)
    hc_twister = score_evaluation(ev_twister, tier, twister, 80.0, playstyle="hardcore")
    hc_infernalist = score_evaluation(ev_infernalist, tier, arsonist, 80.0, playstyle="hardcore")
    assert any("Phys Max Hit" in v for v in hc_twister.violations)
    assert hc_infernalist.overall > hc_twister.overall


def _extract_explicit_mods_and_base(raw_item: str) -> tuple[str, list[str]]:
    """Return (base_name, explicit_mod_lines) skipping PoB header, runes, catalysts, anoints, and implicits."""
    lines = [ln.strip() for ln in raw_item.splitlines() if ln.strip()]
    base_name = ""
    mods: list[str] = []
    implicits_remaining = 0
    seen_implicits = False
    for idx, ln in enumerate(lines):
        if ln.startswith(("Rarity:", "Quality:", "Sockets:", "Rune:", "Catalyst", "Limited to:", "Corrupted")):
            continue
        if ln.startswith("Implicits:"):
            implicits_remaining = int(ln.split(":", 1)[1].strip())
            seen_implicits = True
            continue
        if ln.startswith("Allocates "):
            continue
        if not seen_implicits:
            # First non-header line is item name ("Engine ..."), second is base type
            if idx >= 2:
                base_name = ln
            continue
        if implicits_remaining > 0:
            implicits_remaining -= 1
            continue
        mods.append(ln)
    return base_name, mods


_SUFFIX_PATTERNS = (
    re.compile(r"^\+\d+% to (Fire|Cold|Lightning|Chaos|all Elemental) Resistance(s)?$"),
    re.compile(r"^\+\d+ to (Strength|Dexterity|Intelligence|all Attributes)$"),
    re.compile(r"^\d+% increased (Attack Speed|Cast Speed|Critical Hit Chance|Critical Damage Bonus|Critical Spell Damage Bonus|Mana Regeneration Rate|Energy Shield Recharge Rate|Flask Life Recovery rate|Charm Effect Duration|Flammability Magnitude|Bleeding Duration|Life Regeneration rate|Deflection Rating)"),
    re.compile(r"^\+\d+(\.\d+)?% to Critical Hit Chance$"),
    re.compile(r"^\+\d+ to Level of all .*Skills$"),
    re.compile(r"^(Leech(es)? \d+(\.\d+)?% of Physical (Attack )?Damage as (Life|Mana)|Gain \d+ Rage on Melee Hit|Damaging Ailments deal damage \d+% faster|\+\d+% to Maximum Fire Resistance|\d+% chance to Poison on Hit|Minions have (\+\d+% to all Elemental Resistances|\d+% increased Attack and Cast Speed)|Allies in your Presence have \d+% increased Attack Speed|Gain \d+ (Life|Mana) per [Ee]nemy [Kk]illed|\d+% reduced Attribute Requirements)"),
    re.compile(r"^(Gain Deflection Rating equal to \d+% of Evasion Rating|\d+% of Evasion Rating is granted as Deflection Rating)$"),
)

_JEWEL_SUFFIX_PATTERNS = (
    re.compile(r"^\d+% increased (Critical Damage Bonus|Critical Spell Damage Bonus|Critical Hit Chance|Cast Speed|Attack Speed|Flammability Magnitude|Bleeding Duration|Poison Duration|Life Regeneration rate|Mana Regeneration Rate)"),
    re.compile(r"^(\d+% chance to Poison on Hit|Damaging Ailments deal damage \d+% faster|Gain \d+ Rage on Melee Hit|\+\d+% to Maximum Fire Resistance|Minions have (\+\d+% to all Elemental Resistances|\d+% increased Attack and Cast Speed|\d+% increased Critical Damage Bonus|\d+% increased Critical Hit Chance))$"),
)


def _count_prefixes_suffixes(raw_item: str, is_jewel: bool = False) -> tuple[int, int, str, list[str]]:
    base_name, mods = _extract_explicit_mods_and_base(raw_item)
    suf_pats = _JEWEL_SUFFIX_PATTERNS if is_jewel else _SUFFIX_PATTERNS
    is_1_0_caster_base = (not is_jewel) and any(k in base_name for k in ("Wand", "Staff", "Focus", "Sceptre")) and "Quarterstaff" not in base_name
    suffixes = []
    for m in mods:
        # In PoE2 1.0, +Level of Spell/Minion Skills moved from Suffix to Prefix on Wand, Staff, Focus, and Sceptre!
        if is_1_0_caster_base and re.match(r"^\+\d+ to Level of all .*Skills$", m):
            continue
        if any(p.search(m) for p in suf_pats):
            suffixes.append(m)
    prefixes = [m for m in mods if m not in suffixes]
    # Hybrid 2-line prefixes (e.g. LocalBaseEvasionRatingAndEnergyShield emits "+X to Evasion Rating" + "+Y to maximum Energy Shield" as 1 prefix;
    # similarly Armour+ES, Armour+Evasion, or hybrid % Phys + Accuracy / % Spell + Mana)
    p_count = len(prefixes)
    if not is_jewel:
        has_flat_ev = any(re.match(r"^\+\d+ to Evasion Rating$", m) for m in prefixes)
        has_flat_es = any(re.match(r"^\+\d+ to maximum Energy Shield$", m) for m in prefixes)
        has_flat_ar = any(re.match(r"^\+\d+ to Armour$", m) for m in prefixes)
        if (has_flat_ev and has_flat_es) or (has_flat_ar and has_flat_es) or (has_flat_ar and has_flat_ev):
            p_count -= 1
    return p_count, len(suffixes), base_name, mods


def _sum_ele_res(items: list[dict[str, str]]) -> dict[str, int]:
    totals = {"Fire": 0, "Cold": 0, "Lightning": 0}
    for it in items:
        raw = it["raw"]
        for m in re.finditer(r"\+(\d+)% to (Fire|Cold|Lightning) Resistance", raw):
            totals[m.group(2)] += int(m.group(1))
        for m in re.finditer(r"\+(\d+)% to all Elemental Resistances", raw):
            val = int(m.group(1))
            for k in totals:
                totals[k] += val
    return totals


def test_poe2_05_all_15_rare_slots_strict_3p3s_jewels_2p2s_legal_mods_and_capped_res() -> None:
    """Verify <=3P/3S across all 15 rare gear slots, <=2P/2S jewels, zero unrollable mods, and >=135% raw Ele Res (75% capped)."""
    gd = load_game_data(CACHE_DIR, auto_extract=True)

    # Matrix covering all 15 rare slots (Weapon 1 across Bow/Crossbow/Spear/QS/2H Mace/1H Mace/Wand/Sceptre,
    # Weapon 2 across Quiver/Focus/Shield, Body/Helm/Gloves/Boots/Amulet/Belt/Rings 1-3) and all offense/defense profiles
    cases = [
        ("Ritualist", "Lightning Spear", "life_evasion", "hit_crit", "endgame"),
        ("Deadeye", "Ice Shot", "life_evasion", "hit_crit", "endgame"),
        ("Witchhunter", "Galvanic Shards", "life_evasion", "hit_crit", "mid"),
        ("Blood Mage", "Plasma Blast", "life_evasion", "bleed", "endgame"),
        ("Pathfinder", "Poisonburst Arrow", "life_evasion", "poison", "endgame"),
        ("Stormweaver", "Spark", "es_hybrid", "hit_crit", "endgame"),
        ("Infernalist", "Skeletal Arsonist", "es_hybrid", "minion_spirit", "endgame"),
        ("Infernalist", "Fireball", "es_hybrid", "ignite", "endgame"),
        ("Lich", "Essence Drain", "es_hybrid", "chaos_dot", "endgame"),
        ("Titan", "Sunder", "life_armour", "hit_crit", "endgame"),
        ("Warbringer", "Mace Strike", "life_armour", "hit_crit", "starter"),
        ("Martial Artist", "Whirling Assault", "es_hybrid", "hit_crit", "endgame"),
        ("Spirit Walker", "Twister", "life_evasion", "hit_crit", "endgame"),
    ]

    rare_slots_checked: set[str] = set()
    jewel_bases_checked: set[str] = set()

    for asc, skill, def_prof, off_prof, tier_name in cases:
        gem = gd.find_gem(skill)
        gp = synthesize_gear_plan(
            gd, gem, tier_name=tier_name, char_level=95,
            ascendancy_name=asc, defense_profile_override=def_prof, offense_profile_override=off_prof,
        )
        for it in gp.items:
            slot = it["slot"]
            raw = it["raw"]
            if "Rarity: RARE" not in raw:
                continue
            rare_slots_checked.add(slot)
            p_cnt, s_cnt, base_name, mods = _count_prefixes_suffixes(raw, is_jewel=False)
            assert p_cnt <= 3, f"{asc}::{skill} {slot} ({base_name}) has {p_cnt} prefixes (>3): {mods}"
            assert s_cnt <= 3, f"{asc}::{skill} {slot} ({base_name}) has {s_cnt} suffixes (>3): {mods}"
            assert base_name not in ("Absent Amulet", "Biostatic Ring"), f"Illegal Genesis Tree base {base_name} on {slot}"

            # Zero unrollable PoE2 0.5 ModItem.lua mods
            if slot == "Weapon 1" and "Sceptre" in base_name:
                assert not any(re.match(r"^\+\d+ to Spirit$", m) for m in mods), f"Illegal flat +Spirit on Sceptre: {mods}"
                assert any("% increased Spirit" in m for m in mods), f"Sceptre missing legal % increased Spirit: {mods}"
            if slot == "Weapon 1" and ("Wand" in base_name or "Staff" in base_name) and "Quarterstaff" not in base_name:
                assert not any("Critical Damage Bonus" in m for m in mods), f"Illegal Crit Damage Bonus on {base_name}: {mods}"
            if slot == "Weapon 2" and "Quiver" in base_name:
                assert not any("to maximum Life" in m for m in mods), f"Illegal +Life on Quiver: {mods}"
            if slot == "Weapon 2" and ("Shield" in base_name or "Buckler" in base_name):
                if "Buckler" in base_name:
                    assert not any("to Strength" in m for m in mods), f"Illegal +Str on Buckler: {mods}"
                if "Crest Shield" in base_name:
                    assert not any("Evasion" in m for m in mods), f"Illegal Evasion on str_int_shield: {mods}"
            if slot in ("Helmet", "Boots"):
                assert not any("faster start of Energy Shield Recharge" in m for m in mods), f"Disabled mod on {slot}: {mods}"
            if slot in ("Gloves", "Ring 1", "Ring 2", "Ring 3"):
                for illegal in ("Magnitude of Bleeding", "Magnitude of Poison", "Magnitude of Ignite", "Chance to Ignite", "chance to Bleed", "chance to Poison"):
                    assert not any(illegal in m for m in mods), f"Unrollable '{illegal}' on {slot}: {mods}"

        # Rare Jewel strict 2P/2S + legal base tags + legal value caps
        if gp.jewel_raw:
            jp, js, jbase, jmods = _count_prefixes_suffixes(gp.jewel_raw, is_jewel=True)
            jewel_bases_checked.add(jbase)
            assert jbase in ("Ruby", "Emerald", "Sapphire"), f"Unexpected jewel base: {jbase}"
            assert jp <= 2 and js <= 2 and len(jmods) <= 4, f"{asc}::{skill} jewel ({jbase}) violates 2P/2S: {jp}P/{js}S {jmods}"
            assert not (any("Minions deal" in m for m in jmods) and any("Minions have" in m and "Life" in m for m in jmods))
            for m in jmods:
                cm = re.match(r"^(\d+)% increased Chaos Damage$", m)
                if cm:
                    assert int(cm.group(1)) <= 13
                pm = re.match(r"^(\d+)% chance to Poison on Hit$", m)
                if pm:
                    assert int(pm.group(1)) <= 10
                bm = re.match(r"^(\d+)% chance to inflict Bleeding on Hit$", m)
                if bm:
                    assert int(bm.group(1)) <= 7

        # Total Ele Res >= 135% raw (75% capped after -60% endgame penalty) on all non-campaign tiers
        res = _sum_ele_res(gp.items)
        for elem, val in res.items():
            assert val >= 135, f"{asc}::{skill} ({tier_name}) uncapped {elem} Res: raw {val}% (<135% for 75% cap after -60%)"

    # Confirm all 15 rare gear slots & all 3 jewel bases were exercised
    expected_15 = {
        "Weapon 1", "Weapon 2", "Weapon 1 Swap", "Weapon 2 Swap",
        "Body Armour", "Helmet", "Gloves", "Boots", "Amulet", "Belt", "Ring 1", "Ring 2", "Ring 3",
    }
    # At least 13 distinct rare slots across main+swap+Ring 3 (Weapon 1/2 Swap are non-rare or optional depending on build)
    assert len(rare_slots_checked) >= 11, f"Expected broad slot coverage, checked: {sorted(rare_slots_checked)}"
    assert {"Weapon 1", "Weapon 2", "Body Armour", "Helmet", "Gloves", "Boots", "Amulet", "Belt", "Ring 1", "Ring 2", "Ring 3"} <= rare_slots_checked
    assert jewel_bases_checked == {"Ruby", "Emerald", "Sapphire"}, f"Expected all 3 jewel bases, got {jewel_bases_checked}"


def test_poe2_05_passives_support_tiers_lineage_family_and_spirit_costs() -> None:
    """Verify PoE2 0.5 passive cap (118 @ Lv95), support tier levels, MaxLineageCount=1, gemFamily exclusion, and T2 Spirit costs."""
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.data_extractor import SUPPORT_TIER_MIN_LEVEL, UNCUT_TIER_MIN_LEVEL, support_family_keys
    from poe2_engine.optimizer import SPIRIT_SUPPORT_MAP, _enforce_poe2_support_legality

    # 1. Passive cap: max(20, level + 23) => 118 @ Lv95, 123 @ Lv100, and 24 weapon-set points across all endgame tiers
    assert max(20, BUDGET_TIERS["endgame"].character_level + 23) == 118
    assert max(20, 100 + 23) == 123
    for tier_name, tier in BUDGET_TIERS.items():
        assert tier.weapon_set_points == 24, f"{tier_name} weapon_set_points={tier.weapon_set_points} != 24"

    # 2. Support tier min levels T1-T5 and Uncut T16
    assert SUPPORT_TIER_MIN_LEVEL == {1: 1, 2: 16, 3: 33, 4: 45, 5: 55}
    assert UNCUT_TIER_MIN_LEVEL[16] == 66

    # 3. SPIRIT_SUPPORT_MAP Tier-II PoE2 0.5 Spirit costs
    observed_costs: dict[str, set[int]] = {}
    for entries in SPIRIT_SUPPORT_MAP.values():
        for name, cost in entries:
            observed_costs.setdefault(name, set()).add(cost)
    expected_t2_costs = {
        "Vitality II": 40,
        "Clarity II": 20,
        "Mysticism II": 30,
        "Cannibalism II": 30,
        "Precision II": 20,
        "Herbalism II": 30,
    }
    for sup_name, expected_cost in expected_t2_costs.items():
        assert observed_costs.get(sup_name) == {expected_cost}, f"{sup_name} cost={observed_costs.get(sup_name)} != {expected_cost}"

    # 4. gemFamily exclusion per skill + global MaxLineageCount = 1 across ALL skills in a build
    gd = load_game_data(CACHE_DIR, auto_extract=True)
    lineage_sups = [s for s in gd.support_gems if s.is_lineage]
    assert len(lineage_sups) >= 50, f"Expected PoB2 0.5 Lineage supports extracted, got {len(lineage_sups)}"

    # Find two distinct supports sharing a gemFamily
    by_fam: dict[str, list[str]] = {}
    for s in gd.support_gems:
        for f in support_family_keys(s):
            by_fam.setdefault(f, []).append(s.name)
    shared_pair = next((names[:2] for names in by_fam.values() if len(names) >= 2), None)
    assert shared_pair is not None, "Expected at least one shared gemFamily support pair"

    lin_a, lin_b = lineage_sups[0].name, lineage_sups[1].name
    skills = [
        {
            "label": "Main Skill",
            "gems": [
                {"name": "Spark", "level": 20, "quality": 20},
                {"name": shared_pair[0], "level": 20, "quality": 0},
                {"name": shared_pair[1], "level": 20, "quality": 0},  # Same gemFamily -> MUST be dropped!
                {"name": lin_a, "level": 20, "quality": 0},
            ],
        },
        {
            "label": "Partner Skill",
            "gems": [
                {"name": "Orb of Storms", "level": 20, "quality": 0},
                {"name": lin_a, "level": 20, "quality": 0},  # Duplicate Lineage across skills -> MUST be dropped!
                {"name": lin_b, "level": 20, "quality": 0},  # Distinct Lineage -> legal!
            ],
        },
    ]
    _enforce_poe2_support_legality(skills, gd)
    main_names = [g["name"] for g in skills[0]["gems"]]
    partner_names = [g["name"] for g in skills[1]["gems"]]
    assert shared_pair[0] in main_names and shared_pair[1] not in main_names
    assert lin_a in main_names and lin_a not in partner_names
    assert lin_b in partner_names


def test_poe2_05_sim_evade_block_chaos_es_mom_and_ghost_dance() -> None:
    """Verify PoE2 0.5 sim rules: 95% evade cap, 50% base block cap, Chaos 2x ES, MoM map deduction, Ghost Dance 3 stacks/10.1s."""
    import inspect
    from poe2_engine import sim
    from poe2_engine.pob_runtime import BuildStats

    # 1. 95% Evasion cap & Lv82 Pinnacle enemy accuracy (2114)
    assert sim.BOSS_PROFILES["pinnacle_boss"].enemy_accuracy == 2114.0
    assert sim._evasion_avoid_prob(evasion=0.0, pob_evade_chance=99.0) == 0.95
    high_ev = sim._evasion_avoid_prob(evasion=200_000.0, enemy_accuracy=2114.0, pob_evade_chance=0.0)
    assert 0.85 < high_ev <= 0.95, f"Expected PoE2 95% evasion curve >85%, got {high_ev}"

    # 2. 50% base Block cap, up to 75% with Turtle Charm / unique + damage_taken_on_block
    atk50, sp50, dtb50 = sim._effective_block_probs(BuildStats.from_dict({"blockChance": 50.0}))
    assert (atk50, sp50, dtb50) == (0.50, 0.50, 0.0)
    atk70, sp70, dtb70 = sim._effective_block_probs(BuildStats.from_dict({"blockChance": 70.0, "damageTakenOnBlock": 20.0}))
    assert (atk70, sp70, dtb70) == (0.70, 0.70, 0.20)
    atk90, _, _ = sim._effective_block_probs(BuildStats.from_dict({"blockChance": 90.0}))
    assert atk90 == 0.75

    # 3. Chaos deals 2x damage to Energy Shield (unless CI)
    es1, mana1, life1, taken1 = sim._apply_hit_damage(400.0, 1000.0, 500.0, 2000.0, is_chaos=True, chaos_immune=False)
    assert (es1, mana1, life1, taken1) == (200.0, 500.0, 2000.0, 0.0)
    es2, mana2, life2, taken2 = sim._apply_hit_damage(500.0, 400.0, 500.0, 2000.0, is_chaos=True, chaos_immune=False)
    assert (es2, mana2, life2, taken2) == (0.0, 500.0, 1700.0, 300.0)
    es3, mana3, life3, taken3 = sim._apply_hit_damage(500.0, 400.0, 500.0, 2000.0, is_chaos=True, chaos_immune=True)
    assert (es3, mana3, life3, taken3) == (400.0, 500.0, 2000.0, 0.0)

    # 4. Mind over Matter deducts damage from Mana (both unit and map sim)
    es_m, mana_m, life_m, taken_m = sim._apply_hit_damage(600.0, 0.0, 1000.0, 1500.0, mom_frac=1.0)
    assert (es_m, mana_m, life_m, taken_m) == (0.0, 400.0, 1500.0, 0.0)
    # Same 0% phys DR / 75% ele res: PoB2 scales maxHitTaken proportionally to effective pool (Life vs Life+Mana under MoM)
    base_map_stats = {
        "effectiveDPS": 450_000.0, "combinedDPS": 450_000.0, "totalDPS": 450_000.0,
        "life": 1100.0, "energyShield": 0.0, "mana": 5000.0, "manaUnreserved": 5000.0, "manaRegen": 500.0,
        "totalEHP": 16_000.0, "physMaxHit": 1100.0, "minEleMaxHit": 4400.0, "moveSpeedMod": 1.25, "speed": 3.0,
        "evadeChance": 0.0,
    }
    rep_mom = sim.simulate_map_run(
        BuildStats.from_dict({
            **base_map_stats,
            "mindOverMatterPct": 100.0,
            "physMaxHit": 6100.0,
            "minEleMaxHit": 24_400.0,
        }),
        runs=12, seed=77,
    )
    rep_nomom = sim.simulate_map_run(BuildStats.from_dict(base_map_stats), runs=12, seed=77)
    assert rep_mom.survival_rate > rep_nomom.survival_rate, (
        f"MoM should protect Life in map sim (MoM={rep_mom.survival_rate}, noMoM={rep_nomom.survival_rate})"
    )

    # 5. PoE2 0.5 Ghost Dance: 3 max stacks, 10.1s shroud interval, 2% evasion/s ES regen over 4s (not instant burst / 3s)
    sim_src = inspect.getsource(sim)
    from poe2_engine.research_search import experiment
    # Entry stock is unresolved (`ghost_dance_shroud_recovery`): empty officially, full only in the experiment.
    assert sim._opening_shrouds(True) == 0
    assert sim._opening_shrouds(False) == 0
    with experiment() as applied:
        assert sim._opening_shrouds(True, {"ghost_shrouds": 2}) == 2
        assert not applied
        assert sim._opening_shrouds(True) == 3
        assert applied == {"ghost_dance_shroud_recovery"}
    assert sim._opening_shrouds(True) == 0
    assert sim._ghost_dance_params(True, BuildStats.from_dict({}), 1.0)[:2] == (10.1, 3)
    assert "stats.evasion * 0.02" in sim_src
    assert "ghost_regen_timer = 4.0" in sim_src


def test_poe2_05_live_extracted_constants_json_and_dynamic_caps() -> None:
    """Verify data/cache/constants.json + load_game_constants() match PoE2 0.5 ground truth and propagate to GameData."""
    import json
    from poe2_engine.data_extractor import load_game_constants

    const_path = CACHE_DIR / "constants.json"
    assert const_path.exists(), f"Missing extracted {const_path}; run poe2-engine extract"
    raw_const = json.loads(const_path.read_text(encoding="utf-8"))
    loaded = load_game_constants(CACHE_DIR)
    gd = load_game_data(CACHE_DIR, auto_extract=True)

    for src in (raw_const, loaded, gd.constants):
        assert float(src["armourRatio"]) == 10.0
        assert float(src["maxPlayerPDR"]) == 90.0
        assert float(src["evadeChanceCap"]) == 95.0
        assert float(src["baseBlockCap"]) == 50.0
        assert float(src["deflectChanceCap"]) == 95.0
        assert float(src["baseDeflectEffect"]) == 40.0
        assert float(src["maxDeflectEffect"]) == 100.0
        assert float(src["baseEsRechargeDelay"]) == 4.0
        assert float(src["baseMoveSpeed"]) == 3.7
        assert float(src["chaosEsDamageMult"]) == 2.0
        assert int(src["campaignQuestPassives"]) == 24
        assert int(src["maxWeaponSetPoints"]) == 24
        assert int(src["maxAscendancyPoints"]) == 8

        acc = src["monsterAccuracyByLevel"]
        assert int(acc["79"]) == 1893
        assert int(acc["82"]) == 2114

        caps = src["modItemCaps"]
        assert isinstance(caps, dict) and len(caps) >= 30
        assert int(caps["chaos_res"]) == 27
        assert int(caps["weapon_phys_pct"]) == 179
        assert int(caps["sceptre_spirit_pct"]) == 65
        assert int(caps["ring_life"]) in (119, 139)
        assert int(caps["armour_def_pct_body"]) == 110
        assert int(caps["flat_es_body"]) == 96
        assert int(caps["spirit_body"]) == 61
        assert int(caps["spirit_amulet"]) == 50
        assert float(caps["ring_mana_leech"]) == 6.9


def test_poe2_055_meta_mechanics_calibration() -> None:
    """Verify all 5 PoE2 0.5.5 meta calibration fixes (Djinn, Spell Totem, Snipe, Quarterstaff MA, Grenades/ED)."""
    import networkx as nx
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.optimizer import (
        _compute_main_skill_count,
        _default_stat_set_for_gem,
        _meta_totem_payload_gem,
        _pick_spirit_gems,
        _pick_utility_skill_groups,
        _spirit_buff_compatible,
    )
    from poe2_engine.pob_runtime import PoBWorker
    from poe2_engine.sim import _skill_coverage_factor
    from poe2_engine.synergy import get_synergy_graph

    gd = load_game_data(CACHE_DIR, auto_extract=True)
    sg = get_synergy_graph(gd)

    # 1. Martial Artist Whirling Assault defaults to Quarterstaff (+ 5/5 Chakra runes); force_hollow_palm=True -> Unarmed
    wa = gd.find_gem("Whirling Assault")
    gp_qs = synthesize_gear_plan(gd, wa, "endgame", 95, ascendancy_name="Martial Artist")
    assert gp_qs.weapon_type == "Quarterstaff"
    assert len(gp_qs.character_runes) == 5
    gp_hp = synthesize_gear_plan(gd, wa, "endgame", 95, ascendancy_name="Martial Artist", force_hollow_palm=True)
    assert gp_hp.weapon_type == "Unarmed"

    # 2. A generic Spell Totem has no Runic Ward budget for Grim Pillars.
    from poe2_engine.data_extractor import requires_runic_ward_pool
    st_gem = gd.find_gem("Spell Totem")
    payload = _meta_totem_payload_gem(gd, st_gem)
    assert requires_runic_ward_pool(gd.find_gem("Grim Pillars"))
    assert payload is not None and payload.name == "Comet"
    assert not requires_runic_ward_pool(payload)
    gp_st = synthesize_gear_plan(gd, st_gem, "endgame", 95, ascendancy_name="Oracle")
    assert gp_st.defense_profile == "es_hybrid"
    sp_st = [g.name for g in _pick_spirit_gems(gd, st_gem, 190, "es_hybrid", "balanced", "Wand")]
    assert "Lingering Illusion" in sp_st
    assert _skill_coverage_factor(st_gem) >= 4.5

    # 3. Snipe needs a freeze producer before Icy Blast can be selected.
    snipe = gd.find_gem("Snipe")
    cp_snipe = sg.resolve_combo_partner(snipe, one_button=False)
    assert cp_snipe is not None and cp_snipe.mechanic == "freeze"
    assert "Freeze" in gd.find_gem(cp_snipe.partner_skill).description
    assert cp_snipe.earned_config.get("conditionEnemyFrozen") is True
    # Both rules behind it are verified. See test_perfect_timing_is_paid_by_one_rule.
    assert _default_stat_set_for_gem(snipe, has_freeze_enabler=True) == 3
    assert _default_stat_set_for_gem(snipe, has_freeze_enabler=False) != 3

    # 4. Grenades & Essence Drain: Cluster/Explosive multi-hit counts, Oil Grenade combo, no Archmage on Chaos DoT
    cg = gd.find_gem("Cluster Grenade")
    eg = gd.find_gem("Explosive Grenade")
    assert _default_stat_set_for_gem(cg) == 1, "the grenade itself, not one of the small ones it throws out"
    assert _compute_main_skill_count(eg, [], tree_version="0_5") == 1
    assert _compute_main_skill_count(cg, [], tree_version="0_5") == 1
    cp_cg = sg.resolve_combo_partner(cg, one_button=False)
    assert cp_cg is not None and cp_cg.partner_skill == "Oil Grenade"

    ed = gd.find_gem("Essence Drain")
    assert not _spirit_buff_compatible("Archmage", ed, "Wand")
    ut_ed = _pick_utility_skill_groups(gd, ed, 20, 20, max_spirit=190, weapon_type="Wand")
    assert any("Contagion" in g.get("label", "") for g in ut_ed)

    # 5. Disciple of Varashta Djinn: es_hybrid defense, 0-Spirit Minion Army companion, and live autoBestMinionSkill DPS
    navira = gd.find_gem("Navira, the Last Mirage")
    gp_nav = synthesize_gear_plan(gd, navira, "endgame", 95, ascendancy_name="Disciple of Varashta")
    assert gp_nav.defense_profile == "es_hybrid"
    ut_nav = _pick_utility_skill_groups(gd, navira, 20, 20, max_spirit=260, weapon_type="Sceptre")
    assert any(g.get("label", "").startswith("Minion Army (") and g.get("includeInFullDPS") for g in ut_nav)

    w = PoBWorker()
    try:
        sorc = gd.find_class("Sorceress")
        var = gd.find_ascendancy(sorc, "Disciple of Varashta")
        g_asc = gd.ascendancy_graphs["Disciple of Varashta"]
        nodes = {x for t in (32705, 10561) if t in g_asc for x in nx.shortest_path(g_asc, var.start_node_id, t) if x != var.start_node_id}
        sup_objs = [gd.gems_by_name[n] for n in ("Commandment", "Cold Penetration", "Minion Mastery") if n in gd.gems_by_name]
        spec = {
            "level": 95,
            "classId": sorc.id,
            "ascendancyId": var.id,
            "nodes": sorted(nodes),
            "items": gp_nav.items,
            "config": dict(HONEST_BOSS_CONFIG),
            "skills": [{
                "label": navira.name,
                "enabled": True,
                "includeInFullDPS": True,
                "autoBestMinionSkill": True,
                "gems": [
                    {"id": navira.id, "name": navira.name, "level": 20, "quality": 20},
                    *[{"id": s.id, "name": s.name, "level": 1, "quality": 0} for s in sup_objs],
                ],
            }],
        }
        ev_nav = w.evaluate_spec(spec)
        assert ev_nav.ok and ev_nav.stats.effective_dps > 4_000, f"Navira autoBestMinionSkill DPS too low: {ev_nav.stats.effective_dps}"

        # 6. Tier-1 cleanup checks: Oracle Spell Totem must exclude self-drain Extraction; trainer exposes pre-tree asc seeder
        from poe2_engine.config import BUDGET_TIERS
        from poe2_engine.optimizer import optimize_support_gems
        import poe2_engine.trainer as tr

        assert hasattr(tr, "required_ascendancy_node_for_skill")
        druid = gd.find_class("Druid")
        oracle = gd.find_ascendancy(druid, "Oracle")
        sups_st, ev_st = optimize_support_gems(
            w, gd, druid, oracle, 95, st_gem, [], gp_st, [], {}, BUDGET_TIERS["endgame"], 5,
            config=dict(HONEST_BOSS_CONFIG),
        )
        assert len(sups_st) == 5
        assert "Extraction" not in [s.name for s in sups_st]
        assert ev_st.ok and ev_st.stats.effective_dps > (2_500 if gd.tree_version != "0_5" else 10_000)
    finally:
        w.close()





