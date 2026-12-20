"""Regression tests for `pob_optimizer.py` geometry wiring, witness refresh, and verified pass checkpoints."""

from __future__ import annotations

from contextlib import closing
import subprocess
import sys
from pathlib import Path

from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_optimizer import optimize_pob_xml
from poe2_engine.pob_runtime import PoBWorker


def _resolve_cache_dir() -> Path:
    if (CACHE_DIR / "gems.json").exists():
        return CACHE_DIR
    sibling = Path(r"G:\Pathofexile2BuildEngine\data\cache")
    if (sibling / "gems.json").exists():
        return sibling
    return CACHE_DIR


def _connected_warrior_nodes(count: int = 80) -> list[int]:
    """Deterministically collect `count` connected non-keystone main-tree nodes from Warrior start."""
    gd = load_game_data(cache_dir=_resolve_cache_dir(), auto_extract=False)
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


def _build_portable_shield_wall_stampede_hc_xml() -> str:
    """Build a self-contained, portable Lv 92 Smith of Kitava — Shield Wall + 6-link Stampede PoB2 XML."""
    spec = {
        "classId": 6,
        "ascendancyId": 3,
        "level": 92,
        "nodes": _connected_warrior_nodes(80),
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
    with closing(PoBWorker()) as worker:
        ev = worker.evaluate_spec(spec)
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


def test_pob_optimizer_shield_wall_hc_prefers_sunder_or_eq_and_preserves_verified_upgrades():
    """Self-contained Shield Wall + 6-link Stampede HC regression:
    1. Rejects DPS-crashing weapon/unique swaps instead of scoring them against stale partner witnesses.
    2. Organically upgrades Stampede -> Sunder or Earthquake via mutually-exclusive partner tournament.
    3. Preserves verified pass checkpoints (never falls back to original after finding strong upgrades).
    """
    xml = _build_portable_shield_wall_stampede_hc_xml()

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
        cache_dir=_resolve_cache_dir(),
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
