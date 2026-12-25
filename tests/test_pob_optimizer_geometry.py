"""Regression tests for `pob_optimizer.py` geometry wiring, witness refresh, and verified pass checkpoints."""

from __future__ import annotations

from contextlib import closing
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_optimizer import (
    _classify_opt_skill_role,
    _parse_xml_tree_and_skills,
    optimize_pob_xml,
)
from poe2_engine.pob_xml import load_xml_or_code
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.rotation_optimizer import candidate_partner_sustain_supports


def _resolve_cache_dir() -> Path:
    if (CACHE_DIR / "gems.json").exists():
        return CACHE_DIR
    sibling = Path(r"G:\Pathofexile2BuildEngine\data\cache")
    if (sibling / "gems.json").exists():
        return sibling
    return CACHE_DIR


def _connected_warrior_nodes(count: int = 80, gd=None) -> list[int]:
    """Deterministically collect `count` connected non-keystone main-tree nodes from Warrior start."""
    gd = gd or load_game_data(cache_dir=_resolve_cache_dir(), auto_extract=False)
    warrior = next(c for c in gd.classes.values() if c.name == "Warrior")
    start = int(warrior.start_node_id)
    visited: list[int] = [start]
    seen: set[int] = {start}
    idx = 0
    while idx < len(visited) and len(visited) < count + 1:
        cur = visited[idx]
        idx += 1
        nd = gd.nodes.get(cur) or {}
        for nb in nd.get("linked", []):
            nb_i = int(nb)
            if nb_i in seen:
                continue
            nb_nd = gd.nodes.get(nb_i) or {}
            if (
                nb_nd.get("ascendancyName")
                or nb_nd.get("isKeystone")
                or nb_nd.get("isClassStart")
                or nb_nd.get("isAscendancyStart")
                or nb_nd.get("isJewelSocket")
            ):
                continue
            seen.add(nb_i)
            visited.append(nb_i)
            if len(visited) >= count + 1:
                break
    return visited[1:]


def _build_portable_shield_wall_stampede_hc_xml(worker=None, gd=None) -> str:
    """Build a self-contained, portable Lv 92 Smith of Kitava — Shield Wall + 6-link Stampede PoB2 XML."""
    spec = {
        "classId": 6,
        "ascendancyId": 3,
        "level": 92,
        "nodes": _connected_warrior_nodes(80, gd=gd),
        "items": [
            {
                "slot": "Weapon 1",
                "raw": (
                    "Rarity: RARE\n"
                    "Ironbreaker\n"
                    "Wooden Club\n"
                    "Quality: 20\n"
                    "Implicits: 0\n"
                    "Adds 220 to 420 Physical Damage\n"
                    "220% increased Physical Damage\n"
                    "22% increased Attack Speed\n"
                    "+5 to Level of all Melee Skills"
                ),
            },
            {
                "slot": "Weapon 2",
                "raw": (
                    "Rarity: RARE\n"
                    "Fortress Bulwark\n"
                    "Splintered Tower Shield\n"
                    "Quality: 20\n"
                    "Implicits: 0\n"
                    "+1650 to Armour\n"
                    "130% increased Armour\n"
                    "+160 to maximum Life\n"
                    "Regenerate 65 Life per second\n"
                    "+45% to Fire Resistance\n"
                    "+45% to Cold Resistance\n"
                    "+45% to Lightning Resistance"
                ),
            },
            {
                "slot": "Body Armour",
                "raw": (
                    "Rarity: RARE\n"
                    "Titan Plate\n"
                    "Iron Cuirass\n"
                    "Quality: 20\n"
                    "Implicits: 0\n"
                    "+800 to Armour\n"
                    "+180 to maximum Life\n"
                    "+60 to Spirit\n"
                    "+45% to Fire Resistance\n"
                    "+45% to Cold Resistance\n"
                    "+45% to Lightning Resistance\n"
                    "+30% to Chaos Resistance"
                ),
            },
            {
                "slot": "Helmet",
                "raw": (
                    "Rarity: RARE\n"
                    "Warlord Crown\n"
                    "Elite Greathelm\n"
                    "Implicits: 0\n"
                    "+350 to Armour\n"
                    "+120 to maximum Life\n"
                    "+50 to Strength\n"
                    "+35% to Fire Resistance\n"
                    "+35% to Cold Resistance\n"
                    "+35% to Lightning Resistance"
                ),
            },
            {
                "slot": "Gloves",
                "raw": (
                    "Rarity: RARE\n"
                    "Crusher Grips\n"
                    "Moulded Mitts\n"
                    "Implicits: 0\n"
                    "+100 to maximum Life\n"
                    "+45 to Strength\n"
                    "14% increased Attack Speed\n"
                    "+30% to Chaos Resistance"
                ),
            },
            {
                "slot": "Boots",
                "raw": (
                    "Rarity: RARE\n"
                    "Marching Greaves\n"
                    "Bronze Greaves\n"
                    "Implicits: 0\n"
                    "30% increased Movement Speed\n"
                    "+110 to maximum Life\n"
                    "+40 to Strength\n"
                    "+30% to Lightning Resistance"
                ),
            },
            {
                "slot": "Amulet",
                "raw": (
                    "Rarity: RARE\n"
                    "Stone Pendant\n"
                    "Amber Amulet\n"
                    "Implicits: 2\n"
                    "+30 to Strength\n"
                    "Allocates Beef\n"
                    "+110 to maximum Life\n"
                    "+45 to Spirit\n"
                    "+55 to Strength\n"
                    "40% increased Mana Regeneration Rate"
                ),
            },
            {
                "slot": "Ring 1",
                "raw": (
                    "Rarity: RARE\n"
                    "Brawn Band\n"
                    "Iron Ring\n"
                    "Implicits: 0\n"
                    "+90 to maximum Life\n"
                    "+110 to maximum Mana\n"
                    "55% increased Mana Regeneration Rate\n"
                    "+250 to Strength"
                ),
            },
            {
                "slot": "Ring 2",
                "raw": (
                    "Rarity: RARE\n"
                    "Grit Loop\n"
                    "Amethyst Ring\n"
                    "Implicits: 0\n"
                    "+90 to maximum Life\n"
                    "+110 to maximum Mana\n"
                    "+30% to Chaos Resistance\n"
                    "+180 to Strength"
                ),
            },
            {
                "slot": "Belt",
                "raw": (
                    "Rarity: RARE\n"
                    "Heavy Buckle\n"
                    "Plate Belt\n"
                    "Implicits: 0\n"
                    "+140 to maximum Life\n"
                    "+350 to Armour\n"
                    "+45 to Strength\n"
                    "+35% to Fire Resistance"
                ),
            },
        ],
        "skills": [
            {
                "label": "Main Skill",
                "enabled": True,
                "includeInFullDPS": True,
                "gems": [
                    {"name": "Shield Wall", "level": 20, "quality": 20},
                    {"name": "Rageforged II", "level": 20, "quality": 0},
                    {"name": "Close Combat II", "level": 20, "quality": 0},
                    {"name": "Brutality II", "level": 20, "quality": 0},
                    {"name": "Efficiency II", "level": 20, "quality": 0},
                ],
            },
            {
                "label": "Eternal Rage",
                "enabled": True,
                "gems": [{"name": "Eternal Rage", "level": 20, "quality": 0}],
            },
            {
                "label": "Magma Barrier",
                "enabled": True,
                "gems": [{"name": "Magma Barrier", "level": 20, "quality": 0}],
            },
            {
                "label": "Co-DPS (Stampede [wall_shatter])",
                "enabled": True,
                "includeInFullDPS": True,
                "gems": [
                    {"name": "Stampede", "level": 20, "quality": 20},
                    {"name": "Culling Strike II", "level": 20, "quality": 0},
                    {"name": "Exploit Weakness", "level": 20, "quality": 0},
                    {"name": "Rageforged II", "level": 20, "quality": 0},
                    {"name": "Brutality II", "level": 20, "quality": 0},
                    {"name": "Close Combat II", "level": 20, "quality": 0},
                ],
            },
        ],
        "mainSocketGroup": 1,
        "activeWeaponSet": 1,
        "config": {
            "enemyIsBoss": "Pinnacle",
            "enemyLevel": 82,
            "conditionShieldWallSlammed": True,
        },
        "includeGroupWitness": True,
        "includeExports": True,
    }
    if worker is not None:
        ev = worker.evaluate_spec(spec)
        assert ev.ok and ev.pob_xml, ev.error
        return ev.pob_xml
    with closing(PoBWorker()) as w:
        ev = w.evaluate_spec(spec)
        assert ev.ok and ev.pob_xml, ev.error
        return ev.pob_xml


def test_pob_optimizer_imports_cleanly_without_sqlite3():
    """Pyodide WASM safety: `pob_optimizer` must import with `sqlite3` / `_sqlite3` completely blocked."""
    code = (
        "import sys\n"
        "class _BlockSqlite:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname in ('sqlite3', '_sqlite3') or fullname.startswith('sqlite3.'):\n"
        "            raise ModuleNotFoundError(f'Blocked {fullname}')\n"
        "        return None\n"
    ) + (
        "sys.meta_path.insert(0, _BlockSqlite())\n"
        "import poe2_engine.pob_optimizer as po\n"
        "assert hasattr(po, 'optimize_pob_xml')\n"
        "print('OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "OK" in proc.stdout


def test_pob_optimizer_shield_wall_hc_prefers_sunder_or_eq_and_preserves_verified_upgrades(game_data, economy, pob_worker):
    """Self-contained Shield Wall + 6-link Stampede HC regression:
    1. Rejects DPS-crashing weapon/unique swaps instead of scoring them against stale partner witnesses.
    2. Organically upgrades Stampede -> Sunder or Earthquake via mutually-exclusive partner tournament.
    3. Preserves verified pass checkpoints (never falls back to original after finding strong upgrades).
    """
    xml = _build_portable_shield_wall_stampede_hc_xml(worker=pob_worker, gd=game_data)

    res = optimize_pob_xml(
        xml,
        mode="keep_gear",
        playstyle="hardcore",
        budget_name="endgame",
        tree_iterations=1,
        optimize_tree=False,
        optimize_supports=True,
        optimize_anoint=True,
        optimize_skill_kit=True,
        optimize_gear=True,
        unlock_keystones_ascendancy=True,
        respec_penalty=0.0,
        build_leveling=False,
        game_data=game_data,
        economy=economy,
        cache_dir=_resolve_cache_dir(),
        worker=pob_worker,
    )
    assert res["ok"] is True, res.get("error")
    assert res["improved"] is True
    orig = res["original"]
    opt = res["optimized"]
    assert opt["fallback_to_original"] is False

    # Verified score and real paid DPS must strictly improve without losing EHP
    assert opt["score"] > orig["score"] + 1.0
    assert opt["stats"]["dps"] >= orig["stats"]["dps"] * 0.90
    assert (opt["stats"]["dps"] > orig["stats"]["dps"]) or (opt["stats"]["ehp"] > orig["stats"]["ehp"] * 1.15)
    assert opt["stats"]["ehp"] >= orig["stats"]["ehp"] * 0.98

    # Stale-witness low-DPS unique weapon swaps (e.g. The Empty Roar) must NOT poison Weapon 1
    assert "The Empty Roar" not in (opt.get("uniques") or [])

    # Mutually-exclusive partner tournament organically replaces Stampede with Sunder or Earthquake
    opt_partner = ((opt.get("rage") or {}).get("payment") or {}).get("partner", "")
    assert opt_partner in ("Sunder", "Earthquake"), f"Expected Sunder or Earthquake, got {opt_partner!r}"
    changes = res.get("changes") or {}
    assert "Stampede" in (changes.get("skills_removed") or [])
    assert opt_partner in (changes.get("skills_added") or [])

    # Geometry-aware HC Boss & Map safety improves cleanly
    assert opt["stats"]["boss_deathless_pct"] >= orig["stats"]["boss_deathless_pct"]
    assert opt["stats"]["maps_per_hour"] >= orig["stats"]["maps_per_hour"]


def test_candidate_partner_sustain_supports_generic_filtering(game_data):
    """Generic sustain support selector discovers cost/leech/regen supports from GameData descriptions."""
    gd = game_data
    sunder = gd.active_gems_by_name["Sunder"]
    comet = gd.active_gems_by_name["Comet"]

    # 1. Mana-starved melee attack: finds cost reduction, hit-based mana leech, and cost-to-life
    healthy = SimpleNamespace(life=2600.0, mana=420.0, chaos_immune=False, blood_magic=False, eternal_life=False)
    atk_sustain = [
        g.name
        for g in candidate_partner_sustain_supports(
            sunder, gd, max_level=95, stats=healthy, mana_starved=True, life_starved=False, limit=4,
        )
    ]
    assert "Efficiency II" in atk_sustain
    assert "Mana Leech" in atk_sustain
    assert "Lifetap" in atk_sustain
    assert "Efficiency I" not in atk_sustain  # deduplicated to highest tier in family
    assert "Life Leech III" not in atk_sustain  # not life-starved

    # 2. Low-level unlock cap falls back to lower tier in family automatically
    low_lvl = [
        g.name
        for g in candidate_partner_sustain_supports(
            sunder, gd, max_level=20, stats=healthy, mana_starved=True, life_starved=False, limit=4,
        )
    ]
    assert "Efficiency I" in low_lvl
    assert "Efficiency II" not in low_lvl

    # 3. CI / Blood Magic / Eternal Life / low-life guards forbid cost-to-life conversion
    for guarded_st in (
        SimpleNamespace(life=1.0, chaos_immune=True, blood_magic=False, eternal_life=False),
        SimpleNamespace(life=2600.0, chaos_immune=False, blood_magic=True, eternal_life=False),
        SimpleNamespace(life=2600.0, chaos_immune=False, blood_magic=False, eternal_life=True),
        SimpleNamespace(life=80.0, chaos_immune=False, blood_magic=False, eternal_life=False),
    ):
        names = [
            g.name
            for g in candidate_partner_sustain_supports(
                sunder, gd, max_level=95, stats=guarded_st, mana_starved=True, life_starved=False, limit=4,
            )
        ]
        assert "Lifetap" not in names
        assert "Efficiency II" in names

    # 4. Life-starved melee attack: includes hit-based Life Leech III and excludes Lifetap
    life_sustain = [
        g.name
        for g in candidate_partner_sustain_supports(
            sunder, gd, max_level=95, stats=healthy, mana_starved=False, life_starved=True, limit=4,
        )
    ]
    assert "Efficiency II" in life_sustain
    assert "Life Leech III" in life_sustain
    assert "Lifetap" not in life_sustain

    # 5. Mana-starved spell: includes cost reduction / spell mana regen, excludes attack-only Mana Leech
    spell_sustain = [
        g.name
        for g in candidate_partner_sustain_supports(
            comet, gd, max_level=95, stats=healthy, mana_starved=True, life_starved=False, limit=4,
        )
    ]
    assert "Efficiency II" in spell_sustain
    assert "Arcane Surge" in spell_sustain
    assert "Mana Leech" not in spell_sustain


def test_classify_opt_skill_role_preserves_partner_and_clear_roles():
    """Leveling roadmap role classifier preserves co_dps/combo/clear instead of demoting to utility."""
    sp = {"herald of ash", "scavenged plating"}
    partners = {"sunder", "earthquake"}

    assert _classify_opt_skill_role("Main Skill", "Shield Wall", is_main=True, spirit_names_low=sp) == "main"
    assert _classify_opt_skill_role("Spirit (Herald of Ash)", "Herald of Ash", is_main=False, spirit_names_low=sp) == "spirit"
    assert (
        _classify_opt_skill_role(
            "Co-DPS (Sunder [wall_shatter])", "Sunder", is_main=False, spirit_names_low=sp, include_in_full_dps=True,
        )
        == "co_dps"
    )
    assert (
        _classify_opt_skill_role(
            "Combo (Infernal Cry [warcry_shatter])", "Infernal Cry", is_main=False, spirit_names_low=sp,
        )
        == "combo"
    )
    assert (
        _classify_opt_skill_role(
            "Sunder", "Sunder", is_main=False, spirit_names_low=sp, partner_names_low=partners,
        )
        == "combo"
    )
    assert _classify_opt_skill_role("Set-2 Clear (Leap Slam)", "Leap Slam", is_main=False, spirit_names_low=sp) == "clear"
    assert _classify_opt_skill_role("Curse (Vulnerability)", "Vulnerability", is_main=False, spirit_names_low=sp) == "curse"
    assert _classify_opt_skill_role("Warcry (Seismic Cry)", "Seismic Cry", is_main=False, spirit_names_low=sp) == "empower"
    assert _classify_opt_skill_role("Mobility (Leap Slam)", "Leap Slam", is_main=False, spirit_names_low=sp) == "utility"


def _mana_starved_wall_spec(gd=None):
    """Self-contained Lv 92 Shield Wall + mana-starved 6-link Sunder (zero mana regen on rings/amulet)."""
    return {
        "classId": 6,
        "ascendancyId": 3,
        "level": 92,
        "nodes": _connected_warrior_nodes(80, gd=gd),
        "items": [
            {
                "slot": "Weapon 1",
                "raw": (
                    "Rarity: RARE\n"
                    "Ironbreaker\n"
                    "Wooden Club\n"
                    "Quality: 20\n"
                    "Implicits: 0\n"
                    "Adds 220 to 420 Physical Damage\n"
                    "220% increased Physical Damage\n"
                    "22% increased Attack Speed\n"
                    "+5 to Level of all Melee Skills"
                ),
            },
            {
                "slot": "Weapon 2",
                "raw": (
                    "Rarity: RARE\n"
                    "Fortress Bulwark\n"
                    "Splintered Tower Shield\n"
                    "Quality: 20\n"
                    "Implicits: 0\n"
                    "+1650 to Armour\n"
                    "130% increased Armour\n"
                    "+160 to maximum Life\n"
                    "Regenerate 110 Life per second\n"
                    "+45% to Fire Resistance\n"
                    "+45% to Cold Resistance\n"
                    "+45% to Lightning Resistance"
                ),
            },
            {
                "slot": "Body Armour",
                "raw": (
                    "Rarity: RARE\n"
                    "Titan Plate\n"
                    "Iron Cuirass\n"
                    "Quality: 20\n"
                    "Implicits: 0\n"
                    "+800 to Armour\n"
                    "+180 to maximum Life\n"
                    "+60 to Spirit\n"
                    "+45% to Fire Resistance\n"
                    "+45% to Cold Resistance\n"
                    "+45% to Lightning Resistance\n"
                    "+30% to Chaos Resistance"
                ),
            },
            {
                "slot": "Helmet",
                "raw": (
                    "Rarity: RARE\n"
                    "Warlord Crown\n"
                    "Elite Greathelm\n"
                    "Implicits: 0\n"
                    "+350 to Armour\n"
                    "+120 to maximum Life\n"
                    "+50 to Strength\n"
                    "+35% to Fire Resistance\n"
                    "+35% to Cold Resistance\n"
                    "+35% to Lightning Resistance"
                ),
            },
            {
                "slot": "Gloves",
                "raw": (
                    "Rarity: RARE\n"
                    "Crusher Grips\n"
                    "Moulded Mitts\n"
                    "Implicits: 0\n"
                    "+100 to maximum Life\n"
                    "+45 to Strength\n"
                    "14% increased Attack Speed\n"
                    "+30% to Chaos Resistance"
                ),
            },
            {
                "slot": "Boots",
                "raw": (
                    "Rarity: RARE\n"
                    "Marching Greaves\n"
                    "Bronze Greaves\n"
                    "Implicits: 0\n"
                    "30% increased Movement Speed\n"
                    "+110 to maximum Life\n"
                    "+40 to Strength\n"
                    "+30% to Lightning Resistance"
                ),
            },
            {
                "slot": "Amulet",
                "raw": (
                    "Rarity: RARE\n"
                    "Stone Pendant\n"
                    "Amber Amulet\n"
                    "Implicits: 2\n"
                    "+30 to Strength\n"
                    "Allocates Beef\n"
                    "+110 to maximum Life\n"
                    "+45 to Spirit\n"
                    "+55 to Strength\n"
                    "+3 to Level of all Melee Skills"
                ),
            },
            {
                "slot": "Ring 1",
                "raw": (
                    "Rarity: RARE\n"
                    "Brawn Band\n"
                    "Iron Ring\n"
                    "Implicits: 0\n"
                    "+90 to maximum Life\n"
                    "+250 to Strength\n"
                    "Regenerate 60 Life per second"
                ),
            },
            {
                "slot": "Ring 2",
                "raw": (
                    "Rarity: RARE\n"
                    "Grit Loop\n"
                    "Amethyst Ring\n"
                    "Implicits: 0\n"
                    "+90 to maximum Life\n"
                    "+30% to Chaos Resistance\n"
                    "+180 to Strength"
                ),
            },
            {
                "slot": "Belt",
                "raw": (
                    "Rarity: RARE\n"
                    "Heavy Buckle\n"
                    "Plate Belt\n"
                    "Implicits: 0\n"
                    "+140 to maximum Life\n"
                    "+350 to Armour\n"
                    "+45 to Strength\n"
                    "+35% to Fire Resistance"
                ),
            },
        ],
        "skills": [
            {
                "label": "Main Skill",
                "enabled": True,
                "includeInFullDPS": True,
                "gems": [
                    {"name": "Shield Wall", "level": 20, "quality": 20},
                    {"name": "Rageforged II", "level": 20, "quality": 0},
                    {"name": "Close Combat II", "level": 20, "quality": 0},
                    {"name": "Brutality II", "level": 20, "quality": 0},
                    {"name": "Efficiency II", "level": 20, "quality": 0},
                ],
            },
            {
                "label": "Eternal Rage",
                "enabled": True,
                "gems": [{"name": "Eternal Rage", "level": 20, "quality": 0}],
            },
            {
                "label": "Co-DPS (Sunder [wall_shatter])",
                "enabled": True,
                "includeInFullDPS": True,
                "gems": [
                    {"name": "Sunder", "level": 20, "quality": 20},
                    {"name": "Culling Strike II", "level": 20, "quality": 0},
                    {"name": "Heavy Swing", "level": 20, "quality": 0},
                    {"name": "Heft", "level": 20, "quality": 0},
                    {"name": "Brutality II", "level": 20, "quality": 0},
                    {"name": "Close Combat II", "level": 20, "quality": 0},
                ],
            },
        ],
        "mainSocketGroup": 1,
        "activeWeaponSet": 1,
        "config": {
            "enemyIsBoss": "Pinnacle",
            "enemyLevel": 82,
            "conditionShieldWallSlammed": True,
        },
        "includeGroupWitness": True,
        "includeExports": True,
    }


def _build_portable_mana_starved_shield_wall_sunder_xml(worker=None, gd=None) -> str:
    spec = _mana_starved_wall_spec(gd=gd)
    if worker is not None:
        ev = worker.evaluate_spec(spec)
        assert ev.ok and ev.pob_xml, ev.error
        return ev.pob_xml
    with closing(PoBWorker()) as w:
        ev = w.evaluate_spec(spec)
        assert ev.ok and ev.pob_xml, ev.error
        return ev.pob_xml


def test_early_screen_repairs_fixed_partner_without_mutating_seed(game_data, pob_worker):
    from copy import deepcopy
    from poe2_engine.partner_screen import screen_partner
    from poe2_engine.synergy import get_synergy_graph

    gd = game_data
    spec = _mana_starved_wall_spec(gd=gd)
    original = deepcopy(spec)
    main = gd.find_gem("Shield Wall")
    pairs = get_synergy_graph(gd).candidate_combo_partners(main, weapon_type="One Hand Mace", limit=6)
    sunder = next(p for p in pairs if p.partner_skill == "Sunder")
    links = [gd.find_gem(s["name"]) for s in spec["skills"][0]["gems"][1:]]
    trace = {}
    result = screen_partner(pob_worker, gd, spec, main, links, [gd.find_gem("Eternal Rage")], None,
                            [spec["skills"][-1]], sunder, pairs, 1, fixed_partner=True, trace=trace)
    assert spec == original
    assert result, trace
    pair, groups, supports, updated, ev = result
    assert pair.partner_skill == "Sunder"
    assert groups[0] == updated["skills"][-1] and ev.ok
    rows = trace["partner_screen"]
    assert 2 <= len(rows) <= 3 and {r["partner"] for r in rows} == {"Sunder"}
    winner = next(r for r in rows if r["links"] == supports)
    assert winner["dps"] > rows[0]["dps"]
    assert winner["waiting"] < rows[0]["waiting"]


def test_pob_optimizer_starved_partner_sustain_swap_and_leveling_roles(game_data, economy, pob_worker):
    """Mana-starved 6-link partner automatically swaps weakest damage support for a legal sustain support,
    cutting mana wait and lifting paid DPS, while leveling roadmap preserves its co_dps/combo role."""
    gd = game_data
    xml = _build_portable_mana_starved_shield_wall_sunder_xml(worker=pob_worker, gd=gd)

    res = optimize_pob_xml(
        xml,
        mode="keep_gear",
        playstyle="softcore",
        budget_name="league_start",
        tree_iterations=1,
        optimize_tree=False,
        optimize_supports=True,
        optimize_anoint=False,
        optimize_skill_kit=True,
        optimize_gear=False,
        build_leveling=True,
        game_data=gd,
        economy=economy,
        cache_dir=_resolve_cache_dir(),
        worker=pob_worker,
    )
    assert res["ok"] is True, res.get("error")
    orig = res["original"]
    opt = res["optimized"]
    pay_o = (orig.get("rage") or {}).get("payment") or {}
    pay_n = (opt.get("rage") or {}).get("payment") or {}

    assert float(pay_o.get("waiting", 0.0) or 0.0) > 10.0, f"Expected mana-starved baseline, got {pay_o}"
    assert float(pay_n.get("waiting", 0.0) or 0.0) < float(pay_o.get("waiting", 0.0)) * 0.5
    assert float(opt["stats"]["dps"]) > float(orig["stats"]["dps"]) * 1.25
    assert float(opt["score"]) > float(orig["score"]) + 2.0

    # Verify a sustain support was swapped into the winning partner group (replacing the weakest support)
    parsed = _parse_xml_tree_and_skills(load_xml_or_code(opt["pob_code"]), gd)
    partner_sups: list[str] = []
    for sk in parsed["skill_groups"]:
        gems = [
            str(g.attrib.get("nameSpec", "") or "").strip()
            for g in sk.findall("Gem")
            if str(g.attrib.get("enabled", "true")).lower() != "false"
        ]
        if gems and gems[0] in ("Sunder", "Earthquake"):
            partner_sups = gems[1:]
            break
    assert partner_sups, "Expected winning wall-shatter partner group in optimized XML"
    assert any(s in ("Lifetap", "Mana Leech", "Efficiency II", "Efficiency I") for s in partner_sups), (
        f"Expected legal sustain support in partner links, got {partner_sups}"
    )

    # Verify leveling stages preserve co_dps/combo role for the partner (never demoted to utility)
    stages = opt.get("leveling_stages") or []
    assert stages, "Expected leveling_stages when build_leveling=True"
    partner_roles = [
        str(sk.get("role") or "")
        for stg in stages
        for sk in (stg.get("skillGroups") or [])
        if str(sk.get("name") or "") in ("Sunder", "Earthquake")
    ]
    assert partner_roles, "Expected partner skill to appear in leveling stages"
    assert all(r in ("co_dps", "combo") for r in partner_roles), (
        f"Partner skill was demoted from co_dps/combo in leveling stages: {partner_roles}"
    )
    # Stage 2 (Lv 31): once Sunder/Earthquake unlocks, no duplicate companion should be injected alongside it
    stage2 = next((s for s in stages if int(s.get("level") or 0) >= 30 and int(s.get("level") or 0) <= 35), None)
    if stage2 is not None:
        s2_partners = [
            str(sk.get("name") or "")
            for sk in (stage2.get("skillGroups") or [])
            if str(sk.get("role") or "") in ("co_dps", "combo")
        ]
        assert len(s2_partners) == 1, f"Expected single unlocked combo partner at Stage 2, got {s2_partners}"
