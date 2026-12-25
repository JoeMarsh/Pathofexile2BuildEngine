"""Bit-exact parity, GC RAM stability, and latency tests for Lua bridge optimizations (#1, #5a, #5b, #5c)."""
from __future__ import annotations

import ctypes
import re
import sys
import time
from collections import deque
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from poe2_engine.config import LUA_BRIDGE_PATH
from poe2_engine.data_extractor import load_game_data
from poe2_engine.optimizer import HONEST_BOSS_CONFIG
from poe2_engine.pob_runtime import PoBWorker


class _PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


def _get_process_memory_mb() -> dict[str, float] | None:
    if sys.platform != "win32":
        return None
    k32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
    psapi.GetProcessMemoryInfo.restype = ctypes.c_int
    pmc = _PROCESS_MEMORY_COUNTERS_EX()
    pmc.cb = ctypes.sizeof(pmc)
    if not psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
        return None
    return {
        "private_mb": pmc.PrivateUsage / (1024.0 * 1024.0),
        "working_set_mb": pmc.WorkingSetSize / (1024.0 * 1024.0),
        "peak_ws_mb": pmc.PeakWorkingSetSize / (1024.0 * 1024.0),
    }


def _shortest_path(graph: Any, start: int, target: int) -> list[int]:
    if start == target:
        return [start]
    q = deque([(start, [start])])
    seen = {start}
    while q:
        cur, path = q.popleft()
        nbrs = graph.neighbors(cur) if hasattr(graph, "neighbors") else graph.get(cur, ())
        for nxt in sorted(nbrs):
            if nxt in seen:
                continue
            npath = path + [nxt]
            if nxt == target:
                return npath
            seen.add(nxt)
            q.append((nxt, npath))
    raise RuntimeError(f"No path from {start} to {target}")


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


def _find_node_id(gd: Any, *, name: str | None = None, stat_substr: str | None = None) -> int:
    for nid, n in gd.nodes.items():
        nm = (n.get("name") or "").lower()
        st = " ".join(n.get("stats") or ()).lower()
        if name and nm == name.lower():
            return int(nid)
        if stat_substr and stat_substr.lower() in st:
            return int(nid)
    raise AssertionError(f"Passive node not found: name={name!r}, stat={stat_substr!r}")


def _normalize_inspection(obj: Any) -> Any:
    """Sort Lua pairs()-ordered lists inside inspection dicts for deterministic equality checks."""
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


def _common_gear(gd: Any) -> list[dict[str, str]]:
    body_base = _pick_base(gd, "Body Armour")
    helm_base = _pick_base(gd, "Helmet")
    boots_base = _pick_base(gd, "Boots")
    amulet_base = _pick_base(gd, "Amulet")
    ring_base = _pick_base(gd, "Ring")
    return [
        {
            "slot": "Body Armour",
            "raw": _make_item(
                "RARE", "Perf Chest", body_base,
                ["+120 to maximum Life", "+40% to Fire Resistance", "+40% to Cold Resistance",
                 "+60 to Strength", "+60 to Dexterity", "+60 to Intelligence"],
            ),
        },
        {
            "slot": "Helmet",
            "raw": _make_item(
                "RARE", "Perf Helm", helm_base,
                ["+90 to maximum Life", "+40% to Lightning Resistance",
                 "+60 to Strength", "+60 to Dexterity", "+60 to Intelligence"],
            ),
        },
        {
            "slot": "Boots",
            "raw": _make_item(
                "RARE", "Perf Boots", boots_base,
                ["+80 to maximum Life", "30% increased Movement Speed",
                 "+40 to Strength", "+40 to Dexterity", "+40 to Intelligence"],
            ),
        },
        {
            "slot": "Amulet",
            "raw": _make_item(
                "RARE", "Perf Amulet", amulet_base,
                ["+60 to Spirit", "+50 to all Attributes", "+70 to maximum Life"],
            ),
        },
        {
            "slot": "Ring 1",
            "raw": _make_item(
                "RARE", "Perf Ring One", ring_base,
                ["+60 to maximum Life", "+30% to Fire Resistance", "+30 to all Attributes"],
            ),
        },
        {
            "slot": "Ring 2",
            "raw": _make_item(
                "RARE", "Perf Ring Two", ring_base,
                ["+60 to maximum Life", "+30% to Cold Resistance", "+30 to all Attributes"],
            ),
        },
    ]


def _make_six_group_spark_spec(gd: Any, *, include_exports: bool = True) -> dict[str, Any]:
    wand_base = _pick_base(gd, "Wand")
    focus_base = _pick_base(gd, "Focus")
    return {
        "level": 90,
        "classId": 7,
        "ascendancyId": 1,
        "nodes": [],
        "config": dict(HONEST_BOSS_CONFIG),
        "items": [
            {
                "slot": "Weapon 1",
                "raw": _make_item(
                    "RARE", "Arc Wand", wand_base,
                    ["+4 to Level of all Lightning Spell Skills", "80% increased Spell Damage", "25% increased Cast Speed"],
                ),
            },
            {
                "slot": "Weapon 2",
                "raw": _make_item(
                    "RARE", "Arc Focus", focus_base,
                    ["+2 to Level of all Spell Skills", "60% increased Spell Damage", "+150 to maximum Energy Shield"],
                ),
            },
            *_common_gear(gd),
        ],
        "skills": [
            {"label": "Main", "enabled": True, "includeInFullDPS": True,
             "gems": [{"name": "Spark", "level": 20}, {"name": "Arcane Tempo", "level": 1}]},
            {"label": "Trigger", "enabled": True,
             "gems": [{"name": "Cast on Elemental Ailment", "level": 20}, {"name": "Comet", "level": 20}]},
            {"label": "Curse", "enabled": True, "gems": [{"name": "Conductivity", "level": 20}]},
            {"label": "Orb", "enabled": True, "gems": [{"name": "Orb of Storms", "level": 20}]},
            {"label": "Bomb", "enabled": True, "gems": [{"name": "Frost Bomb", "level": 20}]},
            {"label": "Buff", "enabled": True, "gems": [{"name": "Archmage", "level": 20}]},
        ],
        "mainSocketGroup": 1,
        "includeExports": include_exports,
    }


def _make_slot_unlock_specs(gd: Any) -> dict[str, dict[str, Any]]:
    common = _common_gear(gd)
    bow_base = _pick_base(gd, "Bow")
    quiver_base = _pick_base(gd, "Quiver")
    wand_base = _pick_base(gd, "Wand")
    focus_base = _pick_base(gd, "Focus")
    mace1h_base = _pick_base(gd, "One Hand Mace")
    mace2h_base = _pick_base(gd, "Two Hand Mace")
    shield_base = _pick_base(gd, "Shield")
    staff_base = _pick_base(gd, "Staff", exclude_subtype="Warstaff")
    talisman_base = _pick_base(gd, "Talisman")
    sceptre_base = _pick_base(gd, "Sceptre")
    ring_base = _pick_base(gd, "Ring")
    body_base = _pick_base(gd, "Body Armour")
    helm_base = _pick_base(gd, "Helmet")
    amulet_base = _pick_base(gd, "Amulet")

    # Ordinary builds (pre-item probe skipped)
    bow_spec = {
        "level": 90, "classId": 2, "ascendancyId": 1, "nodes": [],
        "config": dict(HONEST_BOSS_CONFIG),
        "items": [
            {"slot": "Weapon 1", "raw": _make_item("RARE", "Storm Bow", bow_base, ["120% increased Physical Damage", "Adds 30 to 60 Lightning Damage"])},
            {"slot": "Weapon 2", "raw": _make_item("RARE", "Storm Quiver", quiver_base, ["Adds 15 to 30 Lightning Damage to Attacks", "+50 to maximum Life"])},
            *common,
        ],
        "skills": [{"label": "Main", "enabled": True, "includeInFullDPS": True, "gems": [{"name": "Lightning Arrow", "level": 20}]}],
        "mainSocketGroup": 1, "includeExports": True,
    }
    mace_shield_spec = {
        "level": 90, "classId": 6, "ascendancyId": 1, "nodes": [],
        "config": dict(HONEST_BOSS_CONFIG),
        "items": [
            {"slot": "Weapon 1", "raw": _make_item("RARE", "Steel Mace", mace1h_base, ["120% increased Physical Damage"])},
            {"slot": "Weapon 2", "raw": _make_item("RARE", "Steel Shield", shield_base, ["+100 to maximum Life"])},
            *common,
        ],
        "skills": [{"label": "Main", "enabled": True, "includeInFullDPS": True, "gems": [{"name": "Rolling Slam", "level": 20}]}],
        "mainSocketGroup": 1, "includeExports": True,
    }

    # Giant's Blood (2H Mace + Shield) WITH & WITHOUT keystone
    gb_nid = _find_node_id(gd, name="Giant's Blood")
    gb_path = _shortest_path(gd.main_graph, gd.classes[6].start_node_id, gb_nid)
    gb_items = [
        {"slot": "Weapon 1", "raw": _make_item("RARE", "Titan Maul", mace2h_base, ["150% increased Physical Damage"])},
        {"slot": "Weapon 2", "raw": _make_item("RARE", "Titan Bulwark", shield_base, ["+100 to maximum Life", "+500 to Armour"])},
        {"slot": "Body Armour", "raw": _make_item("RARE", "Titan Plate", body_base, ["+350 to Strength", "+120 to maximum Life"])},
        {"slot": "Helmet", "raw": _make_item("RARE", "Titan Helm", helm_base, ["+350 to Strength", "+90 to maximum Life"])},
        {"slot": "Amulet", "raw": _make_item("RARE", "Titan Amulet", amulet_base, ["+350 to Strength", "+60 to Spirit"])},
    ]
    gb_with = {
        "level": 90, "classId": 6, "ascendancyId": 1, "nodes": gb_path,
        "config": dict(HONEST_BOSS_CONFIG), "items": gb_items,
        "skills": [{"label": "Main", "enabled": True, "includeInFullDPS": True, "gems": [{"name": "Rolling Slam", "level": 20}]}],
        "mainSocketGroup": 1, "includeExports": True,
    }
    gb_without = {**gb_with, "nodes": gb_path[:-1]}

    # Instruments of Power (Staff + Focus) WITH & WITHOUT ascendancy notable
    iop_nid = _find_node_id(gd, name="Instruments of Power")
    iop_start = next(a.start_node_id for a in gd.classes[7].ascendancies if a.name == "Disciple of Varashta")
    iop_path = _shortest_path(gd.ascendancy_graphs["Disciple of Varashta"], iop_start, iop_nid)
    iop_with = {
        "level": 90, "classId": 7, "ascendancyId": 3, "nodes": iop_path,
        "config": dict(HONEST_BOSS_CONFIG),
        "items": [
            {"slot": "Weapon 1", "raw": _make_item("RARE", "Grand Staff", staff_base, ["+4 to Level of all Spell Skills", "100% increased Spell Damage"])},
            {"slot": "Weapon 2", "raw": _make_item("RARE", "Varashta Focus", focus_base, ["+2 to Level of all Spell Skills", "+150 to maximum Energy Shield"])},
            *common,
        ],
        "skills": [{"label": "Main", "enabled": True, "includeInFullDPS": True, "gems": [{"name": "Fireball", "level": 20}]}],
        "mainSocketGroup": 1, "includeExports": True,
    }
    iop_without = {**iop_with, "nodes": iop_path[:-1]}

    # Lord of the Wilds (Talisman + Sceptre) WITH & WITHOUT keystone
    lotw_nid = _find_node_id(gd, name="Lord of the Wilds")
    lotw_path = _shortest_path(gd.main_graph, gd.classes[11].start_node_id, lotw_nid)
    lotw_with = {
        "level": 90, "classId": 11, "ascendancyId": 1, "nodes": lotw_path,
        "config": dict(HONEST_BOSS_CONFIG),
        "items": [
            {"slot": "Weapon 1", "raw": _make_item("RARE", "Wild Talisman", talisman_base, ["100% increased Physical Damage"])},
            {"slot": "Weapon 2", "raw": _make_item("RARE", "Wild Sceptre", sceptre_base, ["Allies in your Presence deal 40% increased Damage", "+60 to Spirit"])},
            *common,
        ],
        "skills": [{"label": "Main", "enabled": True, "includeInFullDPS": True, "gems": [{"name": "Skeletal Sniper", "level": 20}]}],
        "mainSocketGroup": 1, "includeExports": True,
    }
    lotw_without = {**lotw_with, "nodes": lotw_path[:-1]}

    # Arcane Archery (Bow + Wand) WITH & WITHOUT keystone
    aa_nid = _find_node_id(gd, name="Arcane Archery")
    aa_path = _shortest_path(gd.main_graph, gd.classes[2].start_node_id, aa_nid)
    aa_with = {
        "level": 90, "classId": 2, "ascendancyId": 1, "nodes": aa_path,
        "config": dict(HONEST_BOSS_CONFIG),
        "items": [
            {"slot": "Weapon 1", "raw": _make_item("RARE", "Arcane Bow", bow_base, ["120% increased Physical Damage"])},
            {"slot": "Weapon 2", "raw": _make_item("RARE", "Arcane Wand", wand_base, ["60% increased Spell Damage"])},
            *common,
        ],
        "skills": [{"label": "Main", "enabled": True, "includeInFullDPS": True, "gems": [{"name": "Lightning Arrow", "level": 20}]}],
        "mainSocketGroup": 1, "includeExports": True,
    }
    aa_without = {**aa_with, "nodes": aa_path[:-1]}

    # Ritualist Ring 3 (AdditionalRingSlot) WITH & WITHOUT ascendancy notable + auto-equip Ring 3
    rit_nid = _find_node_id(gd, stat_substr="+1 ring slot")
    rit_start = next(a.start_node_id for a in gd.classes[8].ascendancies if a.name == "Ritualist")
    rit_path = _shortest_path(gd.ascendancy_graphs["Ritualist"], rit_start, rit_nid)
    rit_base_items = [
        {"slot": "Weapon 1", "raw": _make_item("RARE", "Ritual Bow", bow_base, ["120% increased Physical Damage"])},
        {"slot": "Weapon 2", "raw": _make_item("RARE", "Ritual Quiver", quiver_base, ["+50 to maximum Life"])},
        *common,
    ]
    rit_with = {
        "level": 90, "classId": 8, "ascendancyId": 3, "nodes": rit_path,
        "config": dict(HONEST_BOSS_CONFIG),
        "items": [*rit_base_items, {"slot": "Ring 3", "raw": _make_item("RARE", "Third Ring", ring_base, ["+120 to maximum Life"])}],
        "skills": [{"label": "Main", "enabled": True, "includeInFullDPS": True, "gems": [{"name": "Lightning Arrow", "level": 20}]}],
        "mainSocketGroup": 1, "includeExports": True,
    }
    rit_without = {**rit_with, "nodes": rit_path[:-1]}
    rit_auto_equip = {
        **rit_with,
        "items": [*rit_base_items, {"raw": _make_item("RARE", "Auto Ring Three", ring_base, ["+120 to maximum Life"])}],
    }

    return {
        "bow": bow_spec,
        "mace_shield": mace_shield_spec,
        "gb_with": gb_with,
        "gb_without": gb_without,
        "iop_with": iop_with,
        "iop_without": iop_without,
        "lotw_with": lotw_with,
        "lotw_without": lotw_without,
        "aa_with": aa_with,
        "aa_without": aa_without,
        "rit_with": rit_with,
        "rit_without": rit_without,
        "rit_auto_equip": rit_auto_equip,
    }


def test_inspect_xml_without_witnesses_is_bit_exact_and_faster(gd):
    spec = _make_six_group_spark_spec(gd, include_exports=True)
    with closing(PoBWorker()) as w:
        ev = w.evaluate_spec(spec)
        assert ev.ok and ev.pob_xml
        xml = ev.pob_xml

        # Default (include_group_witness=True) vs include_group_witness=False
        res_true = w.inspect_xml(xml)
        res_false = w.inspect_xml(xml, include_group_witness=False)
        assert res_true.get("ok") and res_false.get("ok")
        assert len(res_true.get("groupWitnesses") or ()) >= 5
        assert res_false.get("groupWitnesses") == []

        expected = _normalize_inspection(dict(res_true))
        expected["groupWitnesses"] = []
        assert _normalize_inspection(res_false) == expected

        # Edge cases: viewMode="CALCS" and legacy XML without quest passives
        for variant_xml in (
            xml.replace('viewMode="TREE"', 'viewMode="CALCS"'),
            re.sub(r'nodes="[^"]*"', 'nodes=""', xml),
        ):
            vt = _normalize_inspection(w.inspect_xml(variant_xml, include_group_witness=True))
            vf = _normalize_inspection(w.inspect_xml(variant_xml, include_group_witness=False))
            assert vt["ok"] and vf["ok"] and vf["groupWitnesses"] == []
            vt["groupWitnesses"] = []
            assert vf == vt

        # Interleaved timing: skipping witnesses + CALCS must be faster on a 6-group build
        t_true, t_false = [], []
        for _ in range(4):
            t0 = time.perf_counter()
            assert w.inspect_xml(xml, include_group_witness=True)["ok"]
            t_true.append((time.perf_counter() - t0) * 1000.0)
            t0 = time.perf_counter()
            assert w.inspect_xml(xml, include_group_witness=False)["ok"]
            t_false.append((time.perf_counter() - t0) * 1000.0)
        assert (sum(t_false) / len(t_false)) < (sum(t_true) / len(t_true)), (
            f"Expected include_group_witness=False ({sum(t_false)/len(t_false):.1f} ms) "
            f"to be faster than True ({sum(t_true)/len(t_true):.1f} ms)"
        )


def test_score_supports_bit_exact_against_full_build_output(gd, tmp_path: Path):
    source = LUA_BRIDGE_PATH.read_text(encoding="utf-8")
    marker_def = "local function buildMainOutputDeferred()"
    marker_probe = "local function probeCandidateOutput()"
    assert marker_def in source and marker_probe in source
    ref_lua = tmp_path / "full_supports_bridge.lua"
    ref_source = source.replace(
        marker_def,
        marker_def + "\n\tdo return build.calcsTab:BuildOutput() end",
    ).replace(
        marker_probe,
        marker_probe + "\n\tdo return build.calcsTab:BuildOutput() end",
    )
    ref_lua.write_text(ref_source, encoding="utf-8")

    spec = _make_six_group_spark_spec(gd, include_exports=False)
    support_ids = [g.id for g in gd.support_gems[:30]]
    start_node = gd.classes[7].start_node_id

    def run_once(bridge_path: Path) -> dict[str, Any]:
        with closing(PoBWorker(bridge_path=bridge_path)) as w:
            ev = w.evaluate_spec(spec)
            assert ev.ok, ev.error
            scored = w.score_supports(
                candidate_ids=support_ids,
                socket_group_index=1,
                support_level=1,
                support_quality=0,
            )
            assert scored.get("ok") and scored.get("scores")
            scored.pop("elapsedMs", None)
            # Verify deferred miscCalculator still serves downstream consumers bit-exact
            witnesses = [asdict(gw) for gw in w.witness_groups()]
            node_scores = w.score_passive_nodes(node_ids=[start_node])
            assert node_scores.get("ok")
            node_scores.pop("elapsedMs", None)
            return {"scored": scored, "witnesses": witnesses, "node_scores": node_scores}

    actual = run_once(LUA_BRIDGE_PATH)
    reference = run_once(ref_lua)
    assert actual == reference


def test_evaluate_spec_slot_unlock_guard_bit_exact(gd, tmp_path: Path):
    source = LUA_BRIDGE_PATH.read_text(encoding="utf-8")
    marker = "\t-- 4. Items\n\tif spec.items then"
    assert marker in source
    ref_lua = tmp_path / "unconditional_preprobe_bridge.lua"
    ref_lua.write_text(
        source.replace(
            marker,
            "\tbuild.buildFlag = true\n\tprobeCandidateOutput()\n" + marker,
            1,
        ),
        encoding="utf-8",
    )

    specs = _make_slot_unlock_specs(gd)

    def run_all(bridge_path: Path) -> dict[str, Any]:
        out: dict[str, Any] = {}
        with closing(PoBWorker(bridge_path=bridge_path)) as w:
            for name, spec in specs.items():
                ev = w.evaluate_spec(spec)
                assert ev.ok, f"{name}: {ev.error}"
                out[name] = {
                    "stats": asdict(ev.stats),
                    "pob_xml": ev.pob_xml,
                    "used_passives": ev.used_passives,
                    "used_ascendancy": ev.used_ascendancy,
                }
        return out

    actual = run_all(LUA_BRIDGE_PATH)
    reference = run_all(ref_lua)
    assert actual == reference

    # Sanity assertions that every slot-unlock positive & negative control actually fired
    assert actual["gb_with"]["stats"]["equipped_weapon2_type"] == "Shield"
    assert "Weapon 2" in actual["gb_without"]["stats"]["disabled_item_slots"]
    assert actual["iop_with"]["stats"]["equipped_weapon2_type"] == "Focus"
    assert "Weapon 2" in actual["iop_without"]["stats"]["disabled_item_slots"]
    assert actual["lotw_with"]["stats"]["equipped_weapon2_type"] == "Sceptre"
    assert "Weapon 2" in actual["lotw_without"]["stats"]["disabled_item_slots"]
    assert actual["aa_with"]["stats"]["equipped_weapon2_type"] == "Wand"
    assert "Weapon 2" in actual["aa_without"]["stats"]["disabled_item_slots"]
    assert actual["rit_with"]["stats"]["life"] > actual["rit_without"]["stats"]["life"]
    assert "Ring 3" in actual["rit_without"]["stats"]["disabled_item_slots"]
    assert actual["rit_auto_equip"]["stats"]["life"] == actual["rit_with"]["stats"]["life"]


def test_worker_private_ram_and_latency_budget(gd):
    spec = _make_six_group_spark_spec(gd, include_exports=False)
    spec_export = {**spec, "includeExports": True}
    support_ids = [g.id for g in gd.support_gems[:30]]

    with closing(PoBWorker()) as w:
        mem_init = _get_process_memory_mb()
        xml = w.evaluate_spec(spec_export).pob_xml
        assert xml

        t_evals = []
        for _ in range(5):
            t0 = time.perf_counter()
            ev = w.evaluate_spec(spec)
            t_evals.append((time.perf_counter() - t0) * 1000.0)
            assert ev.ok, ev.error
        mem_after_5 = _get_process_memory_mb()

        t0 = time.perf_counter()
        insp_f = w.inspect_xml(xml, include_group_witness=False)
        t_insp_false = (time.perf_counter() - t0) * 1000.0
        assert insp_f.get("ok")

        t0 = time.perf_counter()
        sup = w.score_supports(support_ids, socket_group_index=1, support_level=1, support_quality=0)
        t_sup = (time.perf_counter() - t0) * 1000.0
        assert sup.get("ok") and sup.get("scores")

        assert all(ms > 0.0 for ms in t_evals) and t_insp_false > 0.0 and t_sup > 0.0
        if mem_init is not None and mem_after_5 is not None:
            # With boot GC + tightened setpause=115 / setstepmul=400, 5 consecutive builds
            # should not balloon Private OS RAM (previously grew +130..+400 MB toward 835-1250 MB).
            growth_mb = mem_after_5["private_mb"] - mem_init["private_mb"]
            assert growth_mb < 100.0, (
                f"Private RAM grew by {growth_mb:.1f} MB over 5 builds "
                f"(init={mem_init['private_mb']:.1f} MB, after_5={mem_after_5['private_mb']:.1f} MB)"
            )
            assert mem_after_5["private_mb"] < 650.0, (
                f"Private RAM too high after 5 builds: {mem_after_5['private_mb']:.1f} MB"
            )
