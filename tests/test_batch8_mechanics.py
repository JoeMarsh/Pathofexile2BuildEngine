"""Focused unit & regression tests for Batch 8 daytime improvements (ModCache guard, E32-E34)."""

from __future__ import annotations

from pathlib import Path

from poe2_engine.affix_witness import explain_explicit
from poe2_engine.charge_cycle import charge_regulation_interval_s
from poe2_engine.config import POB_SRC
from poe2_engine.gear import prune_dead_gear_slots


def test_modcache_critical_poeengine_entries_non_nil():
    """Guard against future origin/dev merges silently zeroing poeengine-1.0 ModCache entries."""
    modcache_path = POB_SRC / "Data" / "ModCache.lua"
    txt = modcache_path.read_text(encoding="utf-8", errors="replace")
    by_key: dict[str, str] = {}
    for ln in txt.splitlines():
        if ln.startswith('c["') and "]=" in ln:
            k, v = ln.split("]=", 1)
            by_key[k + "]"] = v

    required_keys = [
        'c["Tame Beast can capture Unique Beasts"]',
        'c["Can have up to one Unique Tamed Beast summoned"]',
        'c["Grants Skill: Kelari\'s Deception"]',
        'c["Grants Skill: Kelari\'s Judgement"]',
        'c["Grants Skill: Navira\'s Fracturing"]',
        'c["Grants Skill: Navira\'s Oasis"]',
        'c["Grants Skill: Navira\'s Well"]',
        'c["Grants Skill: Ruzhan\'s Fury"]',
        'c["Grants Skill: Ruzhan\'s Gambit"]',
        'c["Grants Skill: Ruzhan\'s Reckoning"]',
        'c["Critical Hits Impale"]',
        'c["Adapt to the highest Elemental Damage Type of each Hit you take"]',
        'c["Can only use a Normal Body Armour"]',
        'c["Chaos Damage from Hits also Contributes to Flammability and Ignite Magnitudes"]',
    ]
    for rk in required_keys:
        val = by_key.get(rk)
        assert val is not None, f"Missing ModCache key: {rk}"
        assert val.startswith("{{"), f"Regressed ModCache key {rk} -> {val[:80]}"


def test_e32_blood_magic_replaces_dead_mana_leech_with_legal_ring_suffix():
    ring_raw = "\n".join([
        "Rarity: RARE",
        "Engine Ring II",
        "Sapphire Ring",
        "Quality: 0",
        "Implicits: 1",
        "+25% to Cold Resistance",
        "+80 to maximum Life",
        "+215 to Evasion Rating",
        "+30% to Cold Resistance",
        "Leech 6.5% of Physical Attack Damage as Mana",
        "+22% to Chaos Resistance",
    ])
    items = [{"slot": "Ring 2", "raw": ring_raw}]
    pruned = prune_dead_gear_slots(items, blood_magic=True)
    new_raw = pruned[0]["raw"]
    assert "as Mana" not in new_raw
    assert "18 Life Regeneration per second" in new_raw

    # Verify rewritten explicit affixes pass ModItem.lua legality check
    exp_lines = new_raw.splitlines()[6:]
    witness = explain_explicit(exp_lines, ["ring"], item_level=82)
    assert witness is not None, f"Rewritten Ring 2 failed affix_witness: {exp_lines}"

    # Non-Blood-Magic builds keep Mana Leech untouched
    kept = prune_dead_gear_slots(items, blood_magic=False)
    assert "as Mana" in kept[0]["raw"]


def test_e33_charge_regulation_interval_formula():
    assert charge_regulation_interval_s([]) == 0.0
    assert abs(charge_regulation_interval_s([{"enabled": True, "gems": [{"name": "Charge Regulation", "quality": 0}]}]) - 10.0) < 1e-6
    assert abs(charge_regulation_interval_s([{"enabled": True, "gems": [{"name": "Charge Regulation", "quality": 20}]}]) - 12.4) < 1e-6
    assert charge_regulation_interval_s([{"enabled": False, "gems": [{"name": "Charge Regulation", "quality": 20}]}]) == 0.0


def test_e34_rage_pricing_fast_probe_parity():
    """Verify evaluate_skills_fast matches evaluate_spec across multiplierRage probes."""
    from poe2_engine.pob_runtime import PoBWorker

    spear_raw = "\n".join([
        "Rarity: RARE",
        "Test Spear",
        "Winged Spear",
        "Quality: 20",
        "Implicits: 0",
        "Adds 40 to 80 Physical Damage",
        "120% increased Physical Damage",
        "20% increased Attack Speed",
    ])
    spec = {
        "className": "Huntress",
        "ascendName": "Amazon",
        "level": 90,
        "nodes": [],
        "items": [{"slot": "Weapon 1", "raw": spear_raw}],
        "skills": [
            {
                "label": "Main",
                "enabled": True,
                "slot": "",
                "gems": [
                    {"name": "Eviscerate", "level": 20, "quality": 20, "enabled": True},
                    {"name": "Rageforged I", "level": 20, "quality": 20, "enabled": True},
                ],
            }
        ],
        "mainSocketGroup": 1,
        "config": {"enemyIsBoss": "Pinnacle", "multiplierRage": 0},
        "includeGroupWitness": True,
        "includeExports": False,
    }

    worker = PoBWorker()
    try:
        ev_prime = worker.evaluate_spec(spec)
        assert ev_prime.ok, ev_prime.error
        for rage_val in (0, 10, 25):
            cfg_n = dict(spec["config"], multiplierRage=rage_val)
            ev_full = worker.evaluate_spec(dict(spec, config=cfg_n))
            ev_fast = worker.evaluate_skills_fast(
                spec["skills"],
                1,
                config=cfg_n,
                include_group_witness=True,
                include_exports=False,
            )
            assert ev_full.ok and ev_fast.ok
            full_dps = float(ev_full.stats.effective_dps or 0.0)
            fast_dps = float(ev_fast.stats.effective_dps or 0.0)
            assert abs(full_dps - fast_dps) <= 1e-4 * max(1.0, full_dps), (
                f"DPS drift at Rage={rage_val}: full={full_dps} vs fast={fast_dps}"
            )
            assert ev_full.stats.current_rage == ev_fast.stats.current_rage, (
                f"Rage mismatch at Rage={rage_val}: full={ev_full.stats.current_rage} vs fast={ev_fast.stats.current_rage}"
            )
            assert ev_full.stats.maximum_rage == ev_fast.stats.maximum_rage
            assert ev_full.stats.rage_cost == ev_fast.stats.rage_cost
            assert ev_full.stats.rage_on_hit == ev_fast.stats.rage_on_hit
            assert ev_full.stats.rage_regen == ev_fast.stats.rage_regen
    finally:
        worker.close()


def test_e35_trainer_reverify_guard_only_triggers_for_unearned_conditions():
    """Verify E35 re-verifies sanitized specs only when every violation is unearned_condition:*."""
    src = (Path(__file__).resolve().parents[1] / "src" / "poe2_engine" / "trainer.py").read_text(encoding="utf-8")
    assert 'all(v.startswith("unearned_condition:") for v in ver_rep.hard_violations)' in src
    assert "inspect_roundtrip_xml=True" in src
    # Also verify logic truth table directly
    for viols, expected in (
        (["unearned_condition:conditionEnemyShocked"], True),
        (["unearned_condition:conditionEnemyShocked", "unearned_condition:usePowerCharges"], True),
        (["unearned_condition:conditionEnemyShocked", "budget_exceeded:10>5"], False),
        (["mana_starved"], False),
        ([], False),
    ):
        assert (bool(viols) and all(v.startswith("unearned_condition:") for v in viols)) is expected


def test_wasm_transpiler_handles_pluto_const_and_calcoffence():
    """Verify transpile_pob_lua_for_lua54 rewrites Pluto const declarations cleanly without touching strings/comments."""
    import re
    from poe2_engine.wasm_packager import transpile_pob_lua_for_lua54

    sample = "\n".join([
        '\tconst base = skillModList:Sum("BASE", skillCfg, "CorruptedBlood")',
        '\tconst inc, more = calcLib.mods(skillModList, skillCfg, "CorruptedBlood")',
        '\tlocal msg = "const foo = 1"',
        '\t-- const bar = 2',
        '\tlocal x <const> = 3',
    ])
    out = transpile_pob_lua_for_lua54(sample)
    lines = out.splitlines()
    assert lines[0] == '\tlocal base = skillModList:Sum("BASE", skillCfg, "CorruptedBlood")'
    assert lines[1] == '\tlocal inc, more = calcLib.mods(skillModList, skillCfg, "CorruptedBlood")'
    assert lines[2] == '\tlocal msg = "const foo = 1"'
    assert lines[3] == '\t-- const bar = 2'
    assert lines[4] == '\tlocal x <const> = 3'

    calc_offence = (POB_SRC / "Modules" / "CalcOffence.lua").read_text(encoding="utf-8", errors="replace")
    transpiled = transpile_pob_lua_for_lua54(calc_offence)
    leftover = re.findall(r"^[ \t]*const[ \t]+[A-Za-z_]", transpiled, re.MULTILINE)
    assert not leftover, f"Untranspiled const declarations left in CalcOffence.lua: {leftover}"


def test_pob_optimizer_shield_wall_detonator_league_start_and_monotonic_leveling():
    """End-to-end regression test for the 3 live browser optimizer bugs on Smith of Kitava Shield Wall."""
    import json
    import pytest
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.pob_optimizer import optimize_pob_xml

    export_path = Path("G:/PoEEngine-Web/site/data/exports/smith_of_kitava_shield_wall.json")
    if not export_path.is_file():
        pytest.skip("PoEEngine-Web smith_of_kitava_shield_wall.json export not present")

    data = json.loads(export_path.read_text(encoding="utf-8"))
    code = data["variants"]["softcore"]["pobCode"]
    gd = load_game_data(auto_extract=False)

    res = optimize_pob_xml(
        code,
        mode="keep_gear",
        playstyle="softcore",
        budget_name="league_start",
        tree_iterations=5,
        optimize_supports=True,
        optimize_tree=False,
        optimize_anoint=False,
        optimize_skill_kit=True,
        optimize_gear=False,
        build_leveling=True,
        game_data=gd,
    )
    assert res.get("ok"), res.get("error")
    opt = res["optimized"]

    # 1. Must preserve/include a valid wall_shatter detonator (Slam, Warcry, or Shield Charge)
    skill_groups = opt.get("skill_groups") or opt.get("skills") or []
    lead_gems = []
    main_sups = []
    for grp in skill_groups:
        if isinstance(grp, dict):
            gems = grp.get("gems") or []
            if gems:
                nm = str(gems[0].get("name") or gems[0].get("n") if isinstance(gems[0], dict) else gems[0])
                lead_gems.append(nm)
                if nm.lower() == "shield wall":
                    main_sups = [
                        str(g.get("name") or g.get("n") if isinstance(g, dict) else g)
                        for g in gems[1:]
                    ]
    has_detonator = False
    for nm in lead_gems:
        nl = nm.lower()
        if nl == "shield charge" or nl.endswith(" cry"):
            has_detonator = True
            break
        go = gd.gems_by_name.get(nm)
        if go is not None and ({"slam", "warcry"} & {t.lower() for t in go.tags}):
            has_detonator = True
            break
    # Fallback: parse optimized pob_code XML if skill_groups dict has a different shape
    if not lead_gems or not main_sups:
        import base64, zlib, xml.etree.ElementTree as ET
        pcode = opt.get("pob_code") or res.get("pob_code") or ""
        assert pcode, f"No skill_groups or pob_code in result keys={list(opt.keys())}"
        xml = zlib.decompress(base64.urlsafe_b64decode(pcode + "==")).decode("utf-8", errors="replace")
        root = ET.fromstring(xml)
        lead_gems = []
        for sk in root.findall(".//Skill"):
            if str(sk.attrib.get("enabled", "true")).lower() == "false":
                continue
            gs = [g.attrib.get("nameSpec") or "" for g in sk.findall("Gem") if g.attrib.get("nameSpec")]
            if not gs:
                continue
            lead_gems.append(gs[0])
            if gs[0].lower() == "shield wall":
                main_sups = gs[1:]
            nl = gs[0].lower()
            if nl == "shield charge" or nl.endswith(" cry"):
                has_detonator = True
            go = gd.gems_by_name.get(gs[0])
            if go is not None and ({"slam", "warcry"} & {t.lower() for t in go.tags}):
                has_detonator = True

    print("OPT_LEAD_GEMS:", lead_gems)
    print("OPT_MAIN_SUPS:", main_sups)
    assert has_detonator, f"Missing Shield Wall detonator! lead_gems={lead_gems}"

    # 2. League Start must swap out Lineage supports on Shield Wall
    lineage_in_main = [
        sn for sn in main_sups
        if (
            (so := gd.support_gems_by_name.get(sn)) is not None
            and ("lineage" in {str(t).lower() for t in (getattr(so, "tags", None) or ())} or int(getattr(so, "tier", 1) or 0) == 0)
        )
    ]
    assert not lineage_in_main, f"League Start kept Lineage supports on Shield Wall: {lineage_in_main} (all={main_sups})"

    # 3. Monotonic Spirit progression across S1->S8 (no Spirit buff drops at Sk and returns at S>k)
    stages = opt.get("leveling_stages") or []
    assert stages, "Missing leveling_stages in optimized output"
    seen_ever: set[str] = set()
    dropped: set[str] = set()
    for st in stages:
        cur_sp = {str(s).strip().lower() for s in (st.get("spiritGems") or [])}
        reappeared = cur_sp & dropped
        assert not reappeared, (
            f"Spirit gem(s) flipped off then back on at lv={st.get('level')}: {sorted(reappeared)} | "
            f"all={[ (s.get('level'), s.get('spiritGems')) for s in stages ]}"
        )
        dropped.update(seen_ever - cur_sp)
        seen_ever.update(cur_sp)
    print("LEVELING_SPIRITS:", [(st.get("level"), st.get("spiritGems")) for st in stages])

    # 4. S2 (Lv 31): no Swift Affliction on hit Shield Wall & Normal Body Armour when Smith's Masterwork allocated
    s2 = next((st for st in stages if int(st.get("level") or 0) == 31), None)
    assert s2 is not None, "Missing S2 (Lv 31) leveling stage"
    s2_sw_sups = []
    for sg in (s2.get("skillGroups") or []):
        if str(sg.get("name") or "").lower() == "shield wall":
            s2_sw_sups = [str(x) for x in (sg.get("supports") or [])]
    print("S2_SHIELD_WALL_SUPS:", s2_sw_sups)
    assert not any("swift affliction" in s.lower() for s in s2_sw_sups), (
        f"S2 Shield Wall received DoT support Swift Affliction: {s2_sw_sups}"
    )
    s2_body = next((it for it in (s2.get("gearSlots") or []) if str(it.get("slot") or "") == "Body Armour"), None)
    if s2_body is not None:
        s2_asc_names = {str(gd.nodes.get(int(n), {}).get("name", "")).lower() for n in (s2.get("ascNodes") or [])}
        if any("smith's masterwork" in nm for nm in s2_asc_names):
            print("S2_BODY_RARITY:", s2_body.get("rarity"), s2_body.get("base"))
            assert str(s2_body.get("rarity") or "").lower() == "normal", (
                f"S2 Smith's Masterwork equipped non-Normal Body Armour: {s2_body}"
            )


def test_campaign_gear_ilvl_legality_smith_masterwork_and_no_dot_support_on_hit():
    """Verify Act 1 (Lv 15) & Act 2 (Lv 31) campaign rares pass ModItem.lua ilvl legality and realistic mod caps."""
    import json
    from poe2_engine.config import CACHE_DIR
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.gear import synthesize_gear_plan

    bases = {b["name"]: b for b in json.loads((CACHE_DIR / "bases.json").read_text(encoding="utf-8"))["bases"]}
    gd = load_game_data(auto_extract=False)

    for skill_name, lvl, force_sm, max_mods in (
        ("Armour Breaker", 15, False, 4),
        ("Shield Wall", 31, True, 5),
    ):
        gem = gd.gems_by_name[skill_name]
        gp = synthesize_gear_plan(
            gd,
            gem,
            tier_name="campaign_early",
            char_level=lvl,
            ascendancy_name="Smith of Kitava",
            force_smith_masterwork=force_sm,
        )
        failures = []
        for it in gp.items:
            raw = str(it.get("raw") or "")
            lines = raw.splitlines()
            if not lines:
                continue
            if it.get("slot") == "Body Armour" and force_sm:
                assert lines[0] == "Rarity: NORMAL", f"Expected NORMAL Body Armour with Smith's Masterwork, got {lines[0]}"
            if lines[0] != "Rarity: RARE" or len(lines) < 3:
                continue
            base = bases.get(lines[2])
            if base is None:
                continue
            imp_idx = next((i for i, ln in enumerate(lines) if ln.startswith("Implicits:")), None)
            if imp_idx is None:
                continue
            start = imp_idx + 1 + int(lines[imp_idx].split(":", 1)[1].strip())
            exp_lines = [ln.strip() for ln in lines[start:] if ln.strip()]
            assert len(exp_lines) <= max_mods, f"Lv{lvl} {it['slot']} has {len(exp_lines)} mods > {max_mods}: {exp_lines}"
            if explain_explicit(exp_lines, base["tags"], item_level=lvl) is None:
                bad = [ln for ln in exp_lines if explain_explicit([ln], base["tags"], item_level=lvl) is None]
                failures.append((it["slot"], lines[2], bad))
        assert not failures, f"Lv{lvl} campaign rare(s) failed ModItem.lua ilvl={lvl}: {failures}"
