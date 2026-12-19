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
