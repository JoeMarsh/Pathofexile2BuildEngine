"""Bit-exact parity (0.00e+00 / <1e-12 drift) and speedup tests for Wave-2 LuaJIT / PoB2 bridge optimizations."""
from __future__ import annotations

import json
import math
import time
from collections import deque
from contextlib import closing
from typing import Any

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.optimizer import HONEST_BOSS_CONFIG
from poe2_engine.pob_runtime import PoBWorker


def _pick_base(gd: Any, item_type: str, *, exclude_subtype: str | None = None) -> str:
    for b in gd.bases_by_type.get(item_type) or ():
        sub = (b.get("subType") if isinstance(b, dict) else getattr(b, "sub_type", "")) or ""
        if exclude_subtype and sub == exclude_subtype:
            continue
        return b["name"] if isinstance(b, dict) else b.name
    raise AssertionError(f"No base found for {item_type}")


def _make_item(rarity: str, name: str, base: str, mods: list[str]) -> str:
    lines = [f"Rarity: {rarity}"]
    if rarity in ("RARE", "UNIQUE"):
        lines.append(name)
    lines.append(base)
    lines.append("Implicits: 0")
    lines.extend(mods)
    return "\n".join(lines)


def _grow_connected_tree(
    gd: Any,
    start_id: int,
    count: int,
    *,
    graph: Any = None,
    avoid_types: set[str] | None = None,
    prefer_sockets: bool = False,
) -> list[int]:
    """Deterministic BFS returning `count` connected non-start nodes (skipping keystones/variants by default)."""
    g = graph if graph is not None else gd.main_graph
    avoid = avoid_types or {"Keystone", "Mastery"}
    q: deque[int] = deque([start_id])
    seen = {start_id}
    picked: list[int] = []
    while q and len(picked) < count:
        cur = q.popleft()
        nbrs = sorted(int(n) for n in (g.neighbors(cur) if hasattr(g, "neighbors") else g.get(cur, ())))
        if prefer_sockets:
            nbrs.sort(key=lambda nid: (0 if (gd.nodes.get(nid) or {}).get("isJewelSocket") else 1, nid))
        for nxt in nbrs:
            if nxt in seen:
                continue
            nd = gd.nodes.get(nxt) or {}
            if nd.get("type") in avoid or nd.get("isMultipleChoice") or nd.get("isMultipleChoiceOption") or nd.get("isMultipleChoiceVariant"):
                continue
            if nd.get("unlockConstraint") or nd.get("variantRequirement"):
                continue
            if graph is None and nd.get("ascendancyName"):
                continue
            seen.add(nxt)
            q.append(nxt)
            if not nd.get("isClassStart") and not nd.get("isAscendancyStart"):
                picked.append(nxt)
                if len(picked) >= count:
                    break
    return picked


def _shortest_path(graph: Any, start: int, target: int, gd: Any) -> list[int]:
    if start == target:
        return [start]
    q: deque[tuple[int, list[int]]] = deque([(start, [start])])
    seen = {start}
    while q:
        cur, path = q.popleft()
        nbrs = sorted(int(n) for n in (graph.neighbors(cur) if hasattr(graph, "neighbors") else graph.get(cur, ())))
        for nxt in nbrs:
            if nxt in seen:
                continue
            nd = gd.nodes.get(nxt) or {}
            if nd.get("ascendancyName") or nd.get("type") in ("Keystone", "Mastery") or nd.get("isMultipleChoiceVariant"):
                continue
            npath = path + [nxt]
            if nxt == target:
                return npath
            seen.add(nxt)
            q.append((nxt, npath))
    raise RuntimeError(f"No path from {start} to {target}")


def _common_gear(gd: Any) -> list[dict[str, str]]:
    body_base = _pick_base(gd, "Body Armour")
    helm_base = _pick_base(gd, "Helmet")
    gloves_base = _pick_base(gd, "Gloves")
    boots_base = _pick_base(gd, "Boots")
    belt_base = _pick_base(gd, "Belt")
    amulet_base = _pick_base(gd, "Amulet")
    ring_base = _pick_base(gd, "Ring")
    return [
        {
            "slot": "Body Armour",
            "raw": _make_item(
                "RARE", "Wave2 Plate", body_base,
                ["+130 to maximum Life", "+42% to Fire Resistance", "+42% to Cold Resistance",
                 "+65 to Strength", "+65 to Dexterity", "+65 to Intelligence"],
            ),
        },
        {
            "slot": "Helmet",
            "raw": _make_item(
                "RARE", "Wave2 Crown", helm_base,
                ["+95 to maximum Life", "+42% to Lightning Resistance", "+120 to maximum Energy Shield",
                 "+60 to Strength", "+60 to Dexterity", "+60 to Intelligence"],
            ),
        },
        {
            "slot": "Gloves",
            "raw": _make_item(
                "RARE", "Wave2 Grips", gloves_base,
                ["+80 to maximum Life", "16% increased Attack Speed", "+35% to Fire Resistance",
                 "+40 to Strength", "+40 to Dexterity"],
            ),
        },
        {
            "slot": "Boots",
            "raw": _make_item(
                "RARE", "Wave2 Greaves", boots_base,
                ["+85 to maximum Life", "30% increased Movement Speed", "+35% to Cold Resistance",
                 "+40 to Intelligence"],
            ),
        },
        {
            "slot": "Belt",
            "raw": _make_item(
                "RARE", "Wave2 Sash", belt_base,
                ["+100 to maximum Life", "+35% to Lightning Resistance", "+25% to Chaos Resistance"],
            ),
        },
        {
            "slot": "Amulet",
            "raw": _make_item(
                "RARE", "Wave2 Talisman", amulet_base,
                ["+65 to Spirit", "+55 to all Attributes", "+75 to maximum Life", "+2 to Level of all Spell Skills"],
            ),
        },
        {
            "slot": "Ring 1",
            "raw": _make_item(
                "RARE", "Wave2 Band One", ring_base,
                ["+70 to maximum Life", "+30% to Fire Resistance", "+35 to all Attributes", "45% increased Mana Regeneration Rate"],
            ),
        },
        {
            "slot": "Ring 2",
            "raw": _make_item(
                "RARE", "Wave2 Band Two", ring_base,
                ["+70 to maximum Life", "+30% to Cold Resistance", "+35 to all Attributes", "45% increased Mana Regeneration Rate"],
            ),
        },
    ]


def _make_builds(gd: Any) -> dict[str, dict[str, Any]]:
    common = _common_gear(gd)
    wand_base = _pick_base(gd, "Wand")
    focus_base = _pick_base(gd, "Focus")
    mace1h_base = _pick_base(gd, "One Hand Mace")
    mace2h_base = _pick_base(gd, "Two Hand Mace")
    shield_base = next(
        (b["name"] if isinstance(b, dict) else b.name)
        for b in (gd.bases_by_type.get("Shield") or ())
        if "tower shield" in (b["name"] if isinstance(b, dict) else b.name).lower()
    )
    sceptre_base = _pick_base(gd, "Sceptre")

    # 1. Spark + CoEA + Comet (multi-group FullDPS + Energy trigger)
    sorc_start = gd.classes[7].start_node_id
    spark_nodes = _grow_connected_tree(gd, sorc_start, 55)
    spark_coea = {
        "level": 92,
        "classId": 7,
        "ascendancyId": 1,
        "nodes": spark_nodes,
        "config": dict(HONEST_BOSS_CONFIG),
        "items": [
            {
                "slot": "Weapon 1",
                "raw": _make_item(
                    "RARE", "Spark Wand", wand_base,
                    ["+4 to Level of all Lightning Spell Skills", "90% increased Spell Damage",
                     "25% increased Cast Speed", "45% increased Critical Hit Chance for Spells"],
                ),
            },
            {
                "slot": "Weapon 2",
                "raw": _make_item(
                    "RARE", "Spark Focus", focus_base,
                    ["+2 to Level of all Spell Skills", "70% increased Spell Damage", "+180 to maximum Energy Shield"],
                ),
            },
            *common,
        ],
        "skills": [
            {
                "label": "Trigger",
                "enabled": True,
                "includeInFullDPS": True,
                "mainActiveSkill": 2,
                "gems": [
                    {"name": "Cast on Elemental Ailment", "level": 20},
                    {"name": "Comet", "level": 20},
                    {"name": "Controlled Destruction", "level": 1},
                ],
            },
            {
                "label": "Driver",
                "enabled": True,
                "includeInFullDPS": True,
                "gems": [
                    {"name": "Spark", "level": 20},
                    {"name": "Arcane Tempo", "level": 1},
                    {"name": "Acceleration", "level": 1},
                ],
            },
            {"label": "Curse", "enabled": True, "gems": [{"name": "Conductivity", "level": 20}]},
            {"label": "Orb", "enabled": True, "gems": [{"name": "Orb of Storms", "level": 20}]},
            {"label": "Exposure", "enabled": True, "gems": [{"name": "Frost Bomb", "level": 20}]},
            {"label": "Buff", "enabled": True, "gems": [{"name": "Archmage", "level": 20}]},
        ],
        "mainSocketGroup": 1,
        "includeExports": False,
        "includeGroupWitness": True,
    }

    # 2. Shield Wall + Earthquake FullDPS (multi-group melee/slam FullDPS)
    war_start = gd.classes[6].start_node_id
    war_nodes = _grow_connected_tree(gd, war_start, 55)
    shield_wall = {
        "level": 92,
        "classId": 6,
        "ascendancyId": 1,
        "nodes": war_nodes,
        "config": dict(HONEST_BOSS_CONFIG),
        "items": [
            {
                "slot": "Weapon 1",
                "raw": _make_item(
                    "RARE", "Breaker Mace", mace1h_base,
                    ["140% increased Physical Damage", "Adds 25 to 50 Physical Damage", "18% increased Attack Speed"],
                ),
            },
            {
                "slot": "Weapon 2",
                "raw": _make_item(
                    "RARE", "Iron Bulwark", shield_base,
                    ["+900 to Armour", "120% increased Armour", "+110 to maximum Life", "+12% to Block Chance"],
                ),
            },
            *common,
        ],
        "skills": [
            {
                "label": "Shield Wall",
                "enabled": True,
                "includeInFullDPS": True,
                "gems": [{"name": "Shield Wall", "level": 20}, {"name": "Brutality", "level": 1}],
            },
            {
                "label": "Earthquake",
                "enabled": True,
                "includeInFullDPS": True,
                "gems": [{"name": "Earthquake", "level": 20}, {"name": "Heavy Swing", "level": 1}],
            },
            {"label": "Cry", "enabled": True, "gems": [{"name": "Seismic Cry", "level": 20}]},
            {"label": "Break", "enabled": True, "gems": [{"name": "Armour Breaker", "level": 20}]},
            {"label": "Herald", "enabled": True, "gems": [{"name": "Herald of Ash", "level": 20}]},
        ],
        "mainSocketGroup": 1,
        "includeExports": False,
        "includeGroupWitness": True,
    }

    # 3. Flameblast / Fireball (spell + ignite + single FullDPS)
    flameblast = {
        "level": 92,
        "classId": 7,
        "ascendancyId": 1,
        "nodes": spark_nodes[:50],
        "config": dict(HONEST_BOSS_CONFIG),
        "items": [
            {
                "slot": "Weapon 1",
                "raw": _make_item(
                    "RARE", "Pyre Wand", wand_base,
                    ["+4 to Level of all Fire Spell Skills", "95% increased Fire Damage", "22% increased Cast Speed"],
                ),
            },
            {
                "slot": "Weapon 2",
                "raw": _make_item(
                    "RARE", "Pyre Focus", focus_base,
                    ["+2 to Level of all Spell Skills", "65% increased Spell Damage", "+160 to maximum Energy Shield"],
                ),
            },
            *common,
        ],
        "skills": [
            {
                "label": "Main",
                "enabled": True,
                "includeInFullDPS": True,
                "gems": [{"name": "Flameblast", "level": 20}, {"name": "Controlled Destruction", "level": 1}],
            },
            {"label": "Clear", "enabled": True, "gems": [{"name": "Fireball", "level": 20}]},
            {"label": "Curse", "enabled": True, "gems": [{"name": "Flammability", "level": 20}]},
            {"label": "Wall", "enabled": True, "gems": [{"name": "Flame Wall", "level": 20}]},
            {"label": "Orb", "enabled": True, "gems": [{"name": "Solar Orb", "level": 20}]},
        ],
        "mainSocketGroup": 1,
        "includeExports": False,
        "includeGroupWitness": True,
    }

    # 4. Minion (Skeletal Sniper + Arsonist)
    witch_start = gd.classes[9].start_node_id
    witch_nodes = _grow_connected_tree(gd, witch_start, 45)
    minion = {
        "level": 90,
        "classId": 9,
        "ascendancyId": 1,
        "nodes": witch_nodes,
        "config": dict(HONEST_BOSS_CONFIG),
        "items": [
            {
                "slot": "Weapon 1",
                "raw": _make_item(
                    "RARE", "Bone Sceptre", sceptre_base,
                    ["+3 to Level of all Minion Skills", "80% increased Spirit", "Allies in your Presence deal 60% increased Damage"],
                ),
            },
            {
                "slot": "Weapon 2",
                "raw": _make_item(
                    "RARE", "Bone Shield", shield_base,
                    ["+100 to maximum Life", "+40% to Fire Resistance"],
                ),
            },
            *common,
        ],
        "skills": [
            {
                "label": "Snipers",
                "enabled": True,
                "includeInFullDPS": True,
                "gems": [{"name": "Skeletal Sniper", "level": 20, "count": 4}, {"name": "Martial Tempo", "level": 1}],
            },
            {"label": "Offering", "enabled": True, "gems": [{"name": "Pain Offering", "level": 20}]},
            {"label": "Curse", "enabled": True, "gems": [{"name": "Vulnerability", "level": 20}]},
        ],
        "mainSocketGroup": 1,
        "includeExports": False,
        "includeGroupWitness": True,
    }

    # 5. Weapon Set 2 (weapon-set split passives + activeWeaponSet=2)
    ws_nodes = war_nodes[:35]
    # Mark last 4 leaf-ish nodes as Weapon Set 2
    ws_map = {str(nid): 2 for nid in ws_nodes[-4:]}
    weapon_set_2 = {
        "level": 90,
        "classId": 6,
        "ascendancyId": 1,
        "nodes": ws_nodes,
        "weaponSets": ws_map,
        "activeWeaponSet": 2,
        "config": dict(HONEST_BOSS_CONFIG),
        "items": [
            {
                "slot": "Weapon 1",
                "raw": _make_item("RARE", "Set1 Mace", mace1h_base, ["120% increased Physical Damage"]),
            },
            {
                "slot": "Weapon 2",
                "raw": _make_item("RARE", "Set1 Shield", shield_base, ["+500 to Armour", "+90 to maximum Life"]),
            },
            {
                "slot": "Weapon 1 Swap",
                "raw": _make_item("RARE", "Set2 Maul", mace2h_base, ["160% increased Physical Damage", "Adds 35 to 70 Physical Damage"]),
            },
            *common,
        ],
        "skills": [
            {
                "label": "Swap Slam",
                "enabled": True,
                "includeInFullDPS": True,
                "set1": False,
                "set2": True,
                "gems": [{"name": "Sunder", "level": 20}],
            },
            {
                "label": "Main Mace",
                "enabled": True,
                "set1": True,
                "set2": False,
                "gems": [{"name": "Rolling Slam", "level": 20}],
            },
        ],
        "mainSocketGroup": 1,
        "includeExports": False,
        "includeGroupWitness": True,
    }

    # 6. Jewel Sockets (allocated tree jewel sockets with rare jewels)
    socket_ids = sorted(
        int(nid) for nid, nd in gd.nodes.items()
        if nd.get("isJewelSocket") and not nd.get("ascendancyName")
    )
    best_sock_path: list[int] | None = None
    best_sock_id: int | None = None
    for sid in socket_ids:
        try:
            p = _shortest_path(gd.main_graph, sorc_start, sid, gd)
        except RuntimeError:
            continue
        if best_sock_path is None or len(p) < len(best_sock_path):
            best_sock_path = p
            best_sock_id = sid
    assert best_sock_path is not None and best_sock_id is not None
    jewel_nodes = list(dict.fromkeys([*spark_nodes[:30], *[n for n in best_sock_path if n != sorc_start]]))
    rare_jewel_raw = _make_item(
        "RARE", "Cobalt Spark", "Sapphire",
        ["12% increased Spell Damage", "10% increased Maximum Energy Shield", "6% increased Cast Speed"],
    )
    jewel_sockets = {
        **flameblast,
        "nodes": jewel_nodes,
        "jewelTemplate": rare_jewel_raw,
        "socketJewels": {str(best_sock_id): rare_jewel_raw},
    }

    return {
        "spark_coea": spark_coea,
        "shield_wall": shield_wall,
        "flameblast": flameblast,
        "minion": minion,
        "weapon_set_2": weapon_set_2,
        "jewel_sockets": jewel_sockets,
    }


def _assert_close_recursive(actual: Any, expected: Any, path: str = "", rtol: float = 1e-12, atol: float = 1e-12) -> None:
    if isinstance(expected, bool) or isinstance(actual, bool):
        assert actual is expected, f"Mismatch at {path}: {actual!r} != {expected!r}"
        return
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        if math.isnan(expected):
            assert math.isnan(actual), f"Expected NaN at {path}, got {actual!r}"
            return
        diff = abs(float(actual) - float(expected))
        tol = max(atol, rtol * max(abs(float(expected)), abs(float(actual)), 1.0))
        assert diff <= tol, f"Drift at {path}: actual={actual!r} expected={expected!r} diff={diff:.3e}"
        return
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f"Type mismatch at {path}: {type(actual)} != dict"
        assert set(actual.keys()) == set(expected.keys()), (
            f"Keys mismatch at {path}: extra={set(actual)-set(expected)} missing={set(expected)-set(actual)}"
        )
        for k in sorted(expected.keys()):
            _assert_close_recursive(actual[k], expected[k], f"{path}.{k}" if path else str(k), rtol=rtol, atol=atol)
        return
    if isinstance(expected, list):
        assert isinstance(actual, list), f"Type mismatch at {path}: {type(actual)} != list"
        assert len(actual) == len(expected), f"Len mismatch at {path}: {len(actual)} != {len(expected)}"
        for i, (a, e) in enumerate(zip(actual, expected)):
            _assert_close_recursive(a, e, f"{path}[{i}]", rtol=rtol, atol=atol)
        return
    assert actual == expected, f"Value mismatch at {path}: {actual!r} != {expected!r}"


def _normalize_poe2_json(raw_json: str) -> dict[str, Any]:
    parsed = json.loads(raw_json)
    if isinstance(parsed.get("inventory_slots"), list):
        parsed["inventory_slots"].sort(key=lambda row: json.dumps(row, sort_keys=True))
    return parsed


def _normalize_inspection(obj: Any) -> Any:
    if isinstance(obj, dict):
        out = {k: _normalize_inspection(v) for k, v in obj.items()}
        if "equippedSlots" in out and isinstance(out["equippedSlots"], list):
            out["equippedSlots"] = sorted(out["equippedSlots"], key=lambda x: x.get("slot", ""))
        if "keystones" in out and isinstance(out["keystones"], list):
            out["keystones"] = sorted(out["keystones"])
        return out
    if isinstance(obj, list):
        return [_normalize_inspection(x) for x in obj]
    return obj


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.fixture(scope="module")
def builds(gd):
    return _make_builds(gd)


def test_headless_eval_spec_and_build_output_bit_exact_all_archetypes(builds):
    timings_off: dict[str, float] = {}
    timings_on: dict[str, float] = {}

    with closing(PoBWorker()) as w_off, closing(PoBWorker()) as w_on:
        assert w_off._call_json("ENGINE_SET_SAVINGS", "off")["savings"] is False
        assert w_on._call_json("ENGINE_SET_SAVINGS", "on")["savings"] is True

        for name, base_spec in builds.items():
            for exports in (False, True):
                spec = {**base_spec, "includeExports": exports, "includeGroupWitness": True}
                t0 = time.perf_counter()
                ref = w_off._call_json("ENGINE_EVAL_SPEC", json.dumps(spec))
                dt_off = (time.perf_counter() - t0) * 1000.0

                t0 = time.perf_counter()
                act = w_on._call_json("ENGINE_EVAL_SPEC", json.dumps(spec))
                dt_on = (time.perf_counter() - t0) * 1000.0

                assert ref.get("ok") and act.get("ok"), f"{name} exports={exports}: {act.get('error') or ref.get('error')}"
                assert act["stats"]["effectiveDPS"] > 0, f"{name} effectiveDPS must be > 0"
                assert act["stats"]["totalEHP"] > 0, f"{name} totalEHP must be > 0"
                if exports:
                    assert act.get("pobXml") == ref.get("pobXml"), f"{name}: pobXml mismatch"
                    assert _normalize_poe2_json(act["poe2BuildJson"]) == _normalize_poe2_json(ref["poe2BuildJson"])
                    ref_cmp = {k: v for k, v in ref.items() if k not in ("pobXml", "poe2BuildJson")}
                    act_cmp = {k: v for k, v in act.items() if k not in ("pobXml", "poe2BuildJson")}
                else:
                    ref_cmp, act_cmp = ref, act
                _assert_close_recursive(act_cmp, ref_cmp, path=f"eval_spec[{name},exp={exports}]")
                if not exports:
                    timings_off[name] = dt_off
                    timings_on[name] = dt_on

    avg_off = sum(timings_off.values()) / len(timings_off)
    avg_on = sum(timings_on.values()) / len(timings_on)
    print(f"\n[Wave2 EVAL_SPEC] avg off={avg_off:.1f}ms -> on={avg_on:.1f}ms ({avg_off/max(avg_on,0.1):.2f}x)")
    for name in builds:
        print(f"  {name:14s}: off={timings_off[name]:6.1f}ms -> on={timings_on[name]:6.1f}ms ({timings_off[name]/max(timings_on[name],0.1):.2f}x)")
    assert avg_on < avg_off


def test_targeted_group_witnesses_bit_exact_and_faster(builds):
    spark = builds["spark_coea"]
    flame = builds["flameblast"]

    with closing(PoBWorker()) as w_off, closing(PoBWorker()) as w_on:
        assert w_off._call_json("ENGINE_SET_SAVINGS", "off")["savings"] is False
        assert w_on._call_json("ENGINE_SET_SAVINGS", "on")["savings"] is True

        for label, spec, target_idxs in (
            ("spark_coea", spark, [1, 2]),
            ("flameblast", flame, [1, 2]),
        ):
            ref_eval = w_off._call_json("ENGINE_EVAL_SPEC", json.dumps({**spec, "includeGroupWitness": True}))
            full_on = w_on._call_json("ENGINE_EVAL_SPEC", json.dumps({**spec, "includeGroupWitness": True}))
            assert ref_eval["ok"] and full_on["ok"]
            _assert_close_recursive(full_on["groupWitnesses"], ref_eval["groupWitnesses"], f"witness_all[{label}]")

            expected_subset = [w for w in ref_eval["groupWitnesses"] if w["index"] in set(target_idxs)]
            assert len(expected_subset) == len(target_idxs)

            # 1) ENGINE_EVAL_SPEC with witnessGroupIndices
            targ_spec = w_on._call_json(
                "ENGINE_EVAL_SPEC",
                json.dumps({**spec, "includeGroupWitness": True, "witnessGroupIndices": target_idxs}),
            )
            assert targ_spec["ok"]
            _assert_close_recursive(targ_spec["groupWitnesses"], expected_subset, f"witness_spec_targeted[{label}]")

            # 2) ENGINE_EVAL_SKILLS_FAST with witnessGroupIndices
            skills_payload = {
                "skills": spec["skills"],
                "mainSocketGroup": spec["mainSocketGroup"],
                "includeGroupWitness": True,
                "witnessGroupIndices": target_idxs,
            }
            targ_skills = w_on._call_json("ENGINE_EVAL_SKILLS_FAST", json.dumps(skills_payload))
            assert targ_skills["ok"]
            _assert_close_recursive(targ_skills["groupWitnesses"], expected_subset, f"witness_skills_targeted[{label}]")

            # 3) ENGINE_EVAL_TREE_FAST with witnessGroupIndices
            tree_payload = {
                "classId": spec["classId"],
                "ascendancyId": spec["ascendancyId"],
                "nodes": spec["nodes"],
                "includeGroupWitness": True,
                "witnessGroupIndices": target_idxs,
            }
            targ_tree = w_on._call_json("ENGINE_EVAL_TREE_FAST", json.dumps(tree_payload))
            assert targ_tree["ok"]
            _assert_close_recursive(targ_tree["groupWitnesses"], expected_subset, f"witness_tree_targeted[{label}]")

            # 4) ENGINE_WITNESS_GROUPS with & without witnessGroupIndices
            wg_targ = w_on._call_json("ENGINE_WITNESS_GROUPS", json.dumps({"witnessGroupIndices": target_idxs}))
            wg_all = w_on._call_json("ENGINE_WITNESS_GROUPS")
            assert wg_targ["ok"] and wg_all["ok"]
            _assert_close_recursive(wg_targ["groupWitnesses"], expected_subset, f"wg_targeted[{label}]")
            _assert_close_recursive(wg_all["groupWitnesses"], ref_eval["groupWitnesses"], f"wg_all[{label}]")

            # Timing comparison (5 warm reps)
            t_off_all, t_on_all, t_on_2 = [], [], []
            for _ in range(5):
                t0 = time.perf_counter()
                w_off._call_json("ENGINE_WITNESS_GROUPS")
                t_off_all.append((time.perf_counter() - t0) * 1000.0)
                t0 = time.perf_counter()
                w_on._call_json("ENGINE_WITNESS_GROUPS")
                t_on_all.append((time.perf_counter() - t0) * 1000.0)
                t0 = time.perf_counter()
                w_on._call_json("ENGINE_WITNESS_GROUPS", json.dumps({"witnessGroupIndices": target_idxs}))
                t_on_2.append((time.perf_counter() - t0) * 1000.0)
            m_off = sum(t_off_all) / len(t_off_all)
            m_on_all = sum(t_on_all) / len(t_on_all)
            m_on_2 = sum(t_on_2) / len(t_on_2)
            print(f"\n[Wave2 WITNESS {label}] off_all={m_off:.2f}ms -> on_all={m_on_all:.2f}ms ({m_off/max(m_on_all,0.01):.2f}x) -> on_2grp={m_on_2:.2f}ms ({m_off/max(m_on_2,0.01):.2f}x)")
            assert m_on_all < m_off
            assert m_on_2 < m_on_all


def test_eval_tree_fast_incremental_bit_exact_and_faster(builds, gd):
    with closing(PoBWorker()) as w_off, closing(PoBWorker()) as w_on:
        assert w_off._call_json("ENGINE_SET_SAVINGS", "off")["savings"] is False
        assert w_on._call_json("ENGINE_SET_SAVINGS", "on")["savings"] is True

        for name, base_spec in builds.items():
            base_no_wit = {**base_spec, "includeGroupWitness": False, "includeExports": False}
            assert w_off._call_json("ENGINE_EVAL_SPEC", json.dumps(base_no_wit))["ok"]
            assert w_on._call_json("ENGINE_EVAL_SPEC", json.dumps(base_no_wit))["ok"]

            nodes = list(base_spec["nodes"])
            # Construct leaf-drop and leaf-restore mutations (always connected!)
            variants = [
                nodes[:-1],
                nodes[:-2],
                nodes[:-3],
                nodes[:-2],
                nodes[:-1],
                nodes,
            ]
            # Also add one extra connected neighbor node if available
            alloc_set = set(nodes)
            extra_node = None
            for nid in reversed(nodes):
                for nbr in sorted(int(x) for x in gd.main_graph.neighbors(nid)):
                    nd = gd.nodes.get(nbr) or {}
                    if (
                        nbr not in alloc_set
                        and not nd.get("ascendancyName")
                        and not nd.get("isClassStart")
                        and nd.get("type") not in ("Keystone", "Mastery", "Socket")
                        and not nd.get("isMultipleChoiceVariant")
                        and not nd.get("unlockConstraint")
                        and not nd.get("variantRequirement")
                    ):
                        extra_node = nbr
                        break
                if extra_node is not None:
                    break
            if extra_node is not None:
                variants.extend([nodes + [extra_node], nodes[:-1] + [extra_node], nodes])

            t_off_list, t_on_list = [], []
            for idx, v_nodes in enumerate(variants):
                patch: dict[str, Any] = {
                    "classId": base_spec["classId"],
                    "ascendancyId": base_spec["ascendancyId"],
                    "nodes": v_nodes,
                }
                if base_spec.get("weaponSets"):
                    patch["weaponSets"] = {k: v for k, v in base_spec["weaponSets"].items() if int(k) in set(v_nodes)}
                if base_spec.get("activeWeaponSet"):
                    patch["activeWeaponSet"] = base_spec["activeWeaponSet"]

                # Compare against unoptimized ENGINE_EVAL_TREE_FAST AND full ENGINE_EVAL_SPEC on selected steps
                t0 = time.perf_counter()
                ref = w_off._call_json("ENGINE_EVAL_TREE_FAST", json.dumps(patch))
                t_off_list.append((time.perf_counter() - t0) * 1000.0)

                t0 = time.perf_counter()
                act = w_on._call_json("ENGINE_EVAL_TREE_FAST", json.dumps(patch))
                t_on_list.append((time.perf_counter() - t0) * 1000.0)

                assert ref["ok"] and act["ok"], f"{name} step {idx}: {act.get('error')}"
                _assert_close_recursive(act, ref, path=f"tree_fast[{name}][{idx}]")

                if idx in (0, len(variants) - 2):
                    full_spec = {**base_no_wit, "nodes": v_nodes}
                    if "weaponSets" in patch:
                        full_spec["weaponSets"] = patch["weaponSets"]
                    full_ref = w_off._call_json("ENGINE_EVAL_SPEC", json.dumps(full_spec))
                    assert full_ref["ok"]
                    _assert_close_recursive(act["stats"], full_ref["stats"], path=f"tree_vs_spec[{name}][{idx}]")

            m_off = sum(t_off_list) / len(t_off_list)
            m_on = sum(t_on_list) / len(t_on_list)
            print(f"\n[Wave2 TREE_FAST {name:14s}] off={m_off:.2f}ms -> on={m_on:.2f}ms ({m_off/max(m_on,0.01):.2f}x)")
            assert m_on < m_off


def test_score_supports_accelerated_bit_exact_including_ward_and_clear_fields(builds, gd):
    # Include Scouring Flame (color == 4 Ward support) + clear-speed supports (Acceleration, Persistence) + 60 diverse supports!
    all_sup_ids = [g.id for g in gd.support_gems]
    priority_names = {
        "scouring flame", "acceleration", "persistence", "fast forward", "arcane tempo",
        "controlled destruction", "brutality", "martial tempo", "concentrated effect",
        "magnified effect", "cold exposure", "fire exposure", "lightning exposure",
        "blind", "maim", "armour break", "corrosion", "vitality", "clarity", "precision",
        "inspiration", "lifetap", "blood magic", "elemental focus", "fork", "chain", "pierce",
    }
    picked: list[str] = []
    seen: set[str] = set()
    for g in gd.support_gems:
        if g.name.lower() in priority_names and g.id not in seen:
            picked.append(g.id)
            seen.add(g.id)
    for gid in all_sup_ids:
        if len(picked) >= 85:
            break
        if gid not in seen:
            picked.append(gid)
            seen.add(gid)

    with closing(PoBWorker()) as w_off, closing(PoBWorker()) as w_on:
        assert w_off._call_json("ENGINE_SET_SAVINGS", "off")["savings"] is False
        assert w_on._call_json("ENGINE_SET_SAVINGS", "on")["savings"] is True

        for label, spec_key, grp_idx in (
            ("spark_coea_g1_comet", "spark_coea", 1),
            ("spark_coea_g2_spark", "spark_coea", 2),
            ("flameblast_g1", "flameblast", 1),
            ("shield_wall_g1", "shield_wall", 1),
            ("minion_g1", "minion", 1),
        ):
            spec = {**builds[spec_key], "includeGroupWitness": False, "includeExports": False}
            assert w_off._call_json("ENGINE_EVAL_SPEC", json.dumps(spec))["ok"]
            assert w_on._call_json("ENGINE_EVAL_SPEC", json.dumps(spec))["ok"]

            payload = json.dumps({
                "socketGroupIndex": grp_idx,
                "candidateIds": picked,
                "supportLevel": 1,
                "supportQuality": 0,
            })
            t0 = time.perf_counter()
            ref = w_off._call_json("ENGINE_SCORE_SUPPORTS", payload)
            dt_off = (time.perf_counter() - t0) * 1000.0

            t0 = time.perf_counter()
            act = w_on._call_json("ENGINE_SCORE_SUPPORTS", payload)
            dt_on = (time.perf_counter() - t0) * 1000.0

            assert ref["ok"] and act["ok"], f"{label}: {act.get('error')}"
            assert len(act["scores"]) > 10, f"{label}: expected >10 legal supports"

            # Verify projectileSpeedMod & skillDuration are always preserved on every scored support!
            for gid, row in act["scores"].items():
                assert "projectileSpeedMod" in row and isinstance(row["projectileSpeedMod"], (int, float))
                assert "skillDuration" in row and isinstance(row["skillDuration"], (int, float))

            ref_cmp = {k: v for k, v in ref.items() if k != "elapsedMs"}
            act_cmp = {k: v for k, v in act.items() if k != "elapsedMs"}
            _assert_close_recursive(act_cmp, ref_cmp, path=f"score_supports[{label}]")
            print(
                f"\n[Wave2 SCORE_SUPPORTS {label:20s}] n={len(act['scores']):2d} "
                f"off={dt_off:.1f}ms -> on={dt_on:.1f}ms ({dt_off/max(dt_on,0.1):.2f}x)"
            )
            assert dt_on < dt_off


def test_export_xml_direct_bit_exact_and_faster(builds):
    with closing(PoBWorker()) as w:
        t_full_list, t_direct_list = [], []
        for name, base_spec in builds.items():
            spec_no_exp = {**base_spec, "includeExports": False, "includeGroupWitness": False}
            assert w._call_json("ENGINE_EVAL_SPEC", json.dumps(spec_no_exp))["ok"]

            # 1) Compare ENGINE_EVAL_SKILLS_FAST(includeExports=False) + ENGINE_EXPORT_XML() vs ENGINE_EVAL_SKILLS_FAST(includeExports=True)
            skills_fast_no_exp = {
                "skills": base_spec["skills"],
                "mainSocketGroup": base_spec["mainSocketGroup"],
                "includeExports": False,
            }
            assert w._call_json("ENGINE_EVAL_SKILLS_FAST", json.dumps(skills_fast_no_exp))["ok"]

            t0 = time.perf_counter()
            direct_xml = w._call_json("ENGINE_EXPORT_XML", "{}")
            dt_direct = (time.perf_counter() - t0) * 1000.0

            direct_both = w._call_json("ENGINE_EXPORT_XML", json.dumps({
                "includePoe2BuildJson": True,
                "exportName": "PoE2 Engine Optimized Build",
                "exportAuthor": "PoE Engine (M.E.T.A.)",
                "exportDescription": "",
            }))

            t0 = time.perf_counter()
            full_exp = w._call_json(
                "ENGINE_EVAL_SKILLS_FAST",
                json.dumps({**skills_fast_no_exp, "includeExports": True}),
            )
            dt_full = (time.perf_counter() - t0) * 1000.0

            assert direct_xml["ok"] and direct_both["ok"] and full_exp["ok"]
            assert direct_xml["pobXml"] == full_exp["pobXml"], f"{name}: ENGINE_EXPORT_XML pobXml mismatch!"
            assert "poe2BuildJson" not in direct_xml
            assert direct_both["pobXml"] == full_exp["pobXml"]
            assert _normalize_poe2_json(direct_both["poe2BuildJson"]) == _normalize_poe2_json(full_exp["poe2BuildJson"])

            # 2) Also verify ENGINE_EXPORT_XML right after incremental ENGINE_EVAL_TREE_FAST(includeExports=False)
            tree_patch = {
                "classId": base_spec["classId"],
                "ascendancyId": base_spec["ascendancyId"],
                "nodes": base_spec["nodes"][:-1],
            }
            if base_spec.get("weaponSets"):
                tree_patch["weaponSets"] = {k: v for k, v in base_spec["weaponSets"].items() if int(k) in set(tree_patch["nodes"])}
            if base_spec.get("activeWeaponSet"):
                tree_patch["activeWeaponSet"] = base_spec["activeWeaponSet"]

            assert w._call_json("ENGINE_EVAL_TREE_FAST", json.dumps({**tree_patch, "includeExports": False}))["ok"]
            tree_direct = w._call_json("ENGINE_EXPORT_XML", "{}")
            tree_full = w._call_json("ENGINE_EVAL_TREE_FAST", json.dumps({**tree_patch, "includeExports": True}))
            assert tree_direct["ok"] and tree_full["ok"]
            assert tree_direct["pobXml"] == tree_full["pobXml"], f"{name}: tree_fast ENGINE_EXPORT_XML pobXml mismatch!"

            t_full_list.append(dt_full)
            t_direct_list.append(dt_direct)
            print(f"\n[Wave2 EXPORT_XML {name:14s}] skills_exp={dt_full:.2f}ms -> direct={dt_direct:.2f}ms ({dt_full/max(dt_direct,0.01):.2f}x)")

        assert sum(t_direct_list) < sum(t_full_list)


def test_score_nodes_fulldps_bit_exact_and_faster(builds, gd):
    # Pick 220 diverse passive nodes (allocated + unallocated, notables + normals + attributes)
    all_main_ids = [
        int(nid) for nid, nd in sorted(gd.nodes.items())
        if not nd.get("ascendancyName")
        and nd.get("type") not in ("ClassStart", "AscendClassStart", "Mastery", "Keystone", "Socket")
        and not nd.get("isMultipleChoiceVariant")
        and not nd.get("unlockConstraint")
    ]

    with closing(PoBWorker()) as w_off, closing(PoBWorker()) as w_on:
        assert w_off._call_json("ENGINE_SET_SAVINGS", "off")["savings"] is False
        assert w_on._call_json("ENGINE_SET_SAVINGS", "on")["savings"] is True

        for name in ("shield_wall", "spark_coea"):
            spec = {**builds[name], "includeGroupWitness": False, "includeExports": False}
            assert w_off._call_json("ENGINE_EVAL_SPEC", json.dumps(spec))["ok"]
            assert w_on._call_json("ENGINE_EVAL_SPEC", json.dumps(spec))["ok"]

            node_sample = list(dict.fromkeys([*spec["nodes"][:30], *all_main_ids[:200]]))
            payload = json.dumps({
                "nodeIds": node_sample,
                "includeAllocated": True,
                "includeKeystones": False,
                "useFullDps": True,
                "fast": True,
            })

            t0 = time.perf_counter()
            ref = w_off._call_json("ENGINE_SCORE_NODES", payload)
            dt_off = (time.perf_counter() - t0) * 1000.0

            t0 = time.perf_counter()
            act = w_on._call_json("ENGINE_SCORE_NODES", payload)
            dt_on = (time.perf_counter() - t0) * 1000.0

            assert ref["ok"] and act["ok"], f"{name}: {act.get('error')}"
            assert act["scoredCount"] > 100
            _assert_close_recursive(act["baseDps"], ref["baseDps"], f"score_nodes[{name}].baseDps")
            _assert_close_recursive(act["baseEhp"], ref["baseEhp"], f"score_nodes[{name}].baseEhp")
            _assert_close_recursive(act["scores"], ref["scores"], f"score_nodes[{name}].scores")
            print(
                f"\n[Wave2 SCORE_NODES FullDPS {name:12s}] keys={act['uniqueModKeys']:3d} "
                f"off={dt_off:.1f}ms -> on={dt_on:.1f}ms ({dt_off/max(dt_on,0.1):.2f}x)"
            )
            assert dt_on < dt_off


def test_inspect_xml_wave2_bit_exact_and_faster(builds):
    with closing(PoBWorker()) as w_off, closing(PoBWorker()) as w_on:
        assert w_off._call_json("ENGINE_SET_SAVINGS", "off")["savings"] is False
        assert w_on._call_json("ENGINE_SET_SAVINGS", "on")["savings"] is True

        for name in ("spark_coea", "shield_wall", "weapon_set_2", "jewel_sockets"):
            spec = {**builds[name], "includeExports": True, "includeGroupWitness": False}
            ev = w_on._call_json("ENGINE_EVAL_SPEC", json.dumps(spec))
            assert ev["ok"] and ev.get("pobXml")
            xml = ev["pobXml"]

            for inc_wit in (False, True):
                arg = xml if inc_wit else json.dumps({"xml": xml, "includeGroupWitness": False})
                t0 = time.perf_counter()
                ref = w_off._call_json("ENGINE_INSPECT_XML", arg)
                dt_off = (time.perf_counter() - t0) * 1000.0

                t0 = time.perf_counter()
                act = w_on._call_json("ENGINE_INSPECT_XML", arg)
                dt_on = (time.perf_counter() - t0) * 1000.0

                assert ref["ok"] and act["ok"], f"{name} wit={inc_wit}: {act.get('error')}"
                _assert_close_recursive(
                    _normalize_inspection(act),
                    _normalize_inspection(ref),
                    path=f"inspect_xml[{name},wit={inc_wit}]",
                )
                print(
                    f"\n[Wave2 INSPECT_XML {name:14s} wit={str(inc_wit):5s}] "
                    f"off={dt_off:.1f}ms -> on={dt_on:.1f}ms ({dt_off/max(dt_on,0.1):.2f}x)"
                )
                assert dt_on < dt_off
