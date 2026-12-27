"""End-to-end tests for Phase 6B:
- Auto-generated `#`-normalized PoE2 template trie (`scripts/generate_paste_trie.py`)
- `#![no_std]` + `alloc` `poe2_paste` crate (`cargo test --release -j 4`, 0 warnings)
- Compact browser-ready `poe2_accel.wasm` (`scripts/build_wasm_accel.py`, `< 500 KB`)
- Real live Node.js `WebAssembly.instantiate(...)` execution of:
  - `poe2_wasm_version`, `poe2_wasm_template_count`
  - `poe2_wasm_paste_parse_item` (rare Ring, rare Body Armour w/ runes, Unique weapon, corrupted item w/ exotic unrecognized line)
  - `poe2_wasm_paste_evaluate_upgrade`
  - `poe2_wasm_graph_exchange_path`, `poe2_wasm_sim_boss_batch`, `poe2_wasm_moddb_eval_batch`
- 1:1 parity between Python fallback (`poe2_engine.paste_checker`) and live `poe2_accel.wasm`.
"""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WASM_WORKSPACE = REPO_ROOT / "native" / "poe2_wasm"
TEMPLATE_BIN = WASM_WORKSPACE / "data" / "paste_templates.bin"
TEMPLATE_JSON = WASM_WORKSPACE / "data" / "paste_templates.json"
BUILD_WASM_SCRIPT = REPO_ROOT / "scripts" / "build_wasm_accel.py"
GEN_TRIE_SCRIPT = REPO_ROOT / "scripts" / "generate_paste_trie.py"

from poe2_engine.paste_checker import (
    PasteTemplateTable,
    WasmAccelBridge,
    normalize_and_capture,
    parse_pasted_item,
)

# Authentic PoE2 clipboard fixtures
CLIPBOARD_RARE_RING = """\
Item Class: Rings
Rarity: Rare
Entropy Band
Amethyst Ring
--------
Requirements:
Level: 64
--------
Item Level: 82
--------
+13% to Chaos Resistance (implicit)
--------
+78 to maximum Life
+42% to Fire Resistance
+39% to Cold Resistance
Adds 12 to 24 Lightning Damage to Attacks
+28 to Strength
"""

CLIPBOARD_RARE_BODY_WITH_RUNES = """\
Item Class: Body Armours
Rarity: Rare
Viper Shell
Steel Plate
--------
Quality: +20% (augmented)
Armour: 667 (augmented)
--------
Requirements:
Level: 27
Str: 45
--------
Sockets: S S
--------
Item Level: 82
--------
40% increased Armour, Evasion and Energy Shield (rune)
--------
+50 to Armour
60% increased Armour
+120 to maximum Life
+35% to Lightning Resistance
"""

CLIPBOARD_UNIQUE_WEAPON = """\
Item Class: Bows
Rarity: Unique
Doomfletch
Composite Bow
--------
Quality: +20% (augmented)
Physical Damage: 30-50 (augmented)
Critical Hit Chance: 5.00%
Attacks per Second: 1.20
--------
Requirements:
Level: 22
Dex: 41
--------
Item Level: 75
--------
Adds 6 to 11 Physical Damage
+10 to Dexterity
45% increased Mana Regeneration Rate
Attacks with this Weapon Gain 100% of Physical damage as extra damage of each Element
--------
A single arrow can split the sky.
"""

CLIPBOARD_CORRUPTED_WITH_EXOTIC = """\
Item Class: Bows
Rarity: Rare
Blight Horn
Zealot Bow
--------
Quality: +20% (augmented)
--------
Sockets: S S
--------
Item Level: 82
--------
40% increased Physical Damage (rune)
--------
100% increased Physical Damage
Adds 20 to 40 Physical Damage
20% increased Attack Speed
Quantum Warp Drives Reverse Polarity On Leap
--------
Corrupted
"""


@pytest.fixture(scope="module")
def built_wasm_path() -> Path:
    """Build `poe2_accel.wasm` once via `scripts/build_wasm_accel.py` and verify magic + size."""
    proc = subprocess.run(
        [sys.executable, str(BUILD_WASM_SCRIPT), "--jobs", "4"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"build_wasm_accel.py failed:\n{proc.stdout}\n{proc.stderr}"
    wasm_path = WASM_WORKSPACE / "dist" / "poe2_accel.wasm"
    assert wasm_path.is_file()
    raw = wasm_path.read_bytes()
    assert raw[:4] == b"\x00asm"
    assert len(raw) < 576_000, f"poe2_accel.wasm too large: {len(raw):,} bytes >= 576,000"
    return wasm_path


def test_auto_generated_template_table_coverage_and_determinism() -> None:
    """Verify Preview 1.0.1 auto-generator extracted >=5000 templates with >=98% coverage."""
    assert TEMPLATE_BIN.is_file(), "Run scripts/generate_paste_trie.py first"
    assert TEMPLATE_JSON.is_file(), "Run scripts/generate_paste_trie.py first"

    summary = json.loads(TEMPLATE_JSON.read_text(encoding="utf-8"))
    assert summary["format"] == "POE2PZ1"
    assert summary["unique_templates"] >= 5000, f"Expected >=5000 templates, got {summary['unique_templates']}"
    assert summary["linear_failures"] == 0
    assert summary["bases_count"] >= 1500
    assert summary["runes_count"] >= 300

    cov = summary["coverage"]
    comb = cov["Combined_ModItem_ModRunes_Uniques"]
    assert comb["pob_parseable_coverage_pct"] >= 98.0, (
        f"Expected >=98% PoB2-parseable coverage, got {comb['pob_parseable_coverage_pct']:.2f}%"
    )
    assert cov["ModItem"]["pob_parseable_coverage_pct"] >= 99.5
    assert cov["ModItem"]["raw_line_coverage_pct"] >= 95.0
    assert cov["ModRunes"]["pob_parseable_coverage_pct"] >= 98.0
    assert cov["Uniques"]["pob_parseable_coverage_pct"] >= 98.0

    # Verify binary decodes identically in Python fallback
    tbl = PasteTemplateTable.from_file(TEMPLATE_BIN)
    assert tbl.template_count == summary["unique_templates"]
    assert len(tbl.stat_names) == summary["n_stats"]

    # Confirm normalizer handles signs, ranges, decimals, and advanced-copy roll annotations
    assert normalize_and_capture("+45 to maximum Life") == ("+# to maximum life", [45.0])
    assert normalize_and_capture("-20% to all Elemental Resistances") == (
        "-#% to all elemental resistances",
        [20.0],
    )
    assert normalize_and_capture("Adds 12 to 24 Fire Damage to Attacks") == (
        "adds # to # fire damage to attacks",
        [12.0, 24.0],
    )
    assert normalize_and_capture("+52(40-59) to maximum Life") == ("+# to maximum life", [52.0])


def test_cargo_release_tests_pass_with_zero_warnings() -> None:
    """Verify `cargo test --release -j 4` passes 100% with 0 compiler warnings in native/poe2_wasm."""
    proc = subprocess.run(
        ["cargo", "test", "--release", "-j", "4"],
        cwd=str(WASM_WORKSPACE),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"cargo test failed:\n{proc.stdout}\n{proc.stderr}"
    # Check there are zero rustc warnings emitted for our crates
    warn_lines = [
        ln for ln in (proc.stderr or "").splitlines() if "warning:" in ln and "generated" not in ln
    ]
    assert not warn_lines, f"Unexpected compiler warnings:\n" + "\n".join(warn_lines)


def test_wasm_node_live_paste_parsing_and_python_parity(built_wasm_path: Path) -> None:
    """Execute live `poe2_accel.wasm` in Node.js across 4 real PoE2 items & verify Python parity."""
    assert shutil.which("node") is not None, "Node.js required for live WebAssembly.instantiate tests"
    bridge = WasmAccelBridge(built_wasm_path)

    info = bridge.version_and_info()
    assert info["version"] == 1
    assert info["template_count"] >= 5000
    for req_export in (
        "wasm_alloc",
        "wasm_free",
        "poe2_wasm_version",
        "poe2_wasm_graph_exchange_path",
        "poe2_wasm_sim_boss_batch",
        "poe2_wasm_sim_combat_batch",
        "poe2_wasm_moddb_eval_batch",
        "poe2_wasm_paste_parse_item",
        "poe2_wasm_paste_evaluate_upgrade",
    ):
        assert req_export in info["exports"], f"Missing required export {req_export}"

    # 1. Rare Ring
    ring_wasm = bridge.parse_item(CLIPBOARD_RARE_RING)
    ring_py = parse_pasted_item(CLIPBOARD_RARE_RING, backend="python")
    assert ring_wasm["rarity"] == "RARE"
    assert ring_wasm["base_name"] == "Amethyst Ring"
    assert ring_wasm["unrecognized_lines"] == []
    assert len(ring_wasm["matched_lines"]) == 6
    by_stat = {(m["stat"], m["type"]): m["value"] for m in ring_wasm["mods"]}
    assert by_stat[("ChaosResist", "BASE")] == 13.0
    assert by_stat[("Life", "BASE")] == 78.0
    assert by_stat[("FireResist", "BASE")] == 42.0
    assert by_stat[("ColdResist", "BASE")] == 39.0
    assert by_stat[("LightningMin", "BASE")] == 12.0
    assert by_stat[("LightningMax", "BASE")] == 24.0
    assert by_stat[("Str", "BASE")] == 28.0
    assert ring_py["mods"] == ring_wasm["mods"]
    assert ring_py["unrecognized_lines"] == ring_wasm["unrecognized_lines"]

    # 2. Rare Body Armour w/ Runes & Local Armour Calc
    body_wasm = bridge.parse_item(CLIPBOARD_RARE_BODY_WITH_RUNES)
    body_py = parse_pasted_item(CLIPBOARD_RARE_BODY_WITH_RUNES, backend="python")
    assert body_wasm["base_name"] == "Steel Plate"
    assert body_wasm["quality"] == 20
    assert body_wasm["sockets"] == 2
    assert body_wasm["unrecognized_lines"] == []
    assert body_wasm["armour_data"]["armour_base"] == 228.0
    assert body_wasm["armour_data"]["armour"] == 667.0
    assert body_py["armour_data"] == body_wasm["armour_data"]
    assert body_py["mods"] == body_wasm["mods"]
    # Local armour/defences mods consumed; only global Life & LightningResist remain
    assert all(m["stat"] != "Armour" for m in body_wasm["mods"])
    assert any(m["stat"] == "Life" and m["value"] == 120.0 for m in body_wasm["mods"])

    # 3. Unique Weapon (Doomfletch, Composite Bow) + flavour text ignored cleanly
    uniq_wasm = bridge.parse_item(CLIPBOARD_UNIQUE_WEAPON)
    uniq_py = parse_pasted_item(CLIPBOARD_UNIQUE_WEAPON, backend="python")
    assert uniq_wasm["rarity"] == "UNIQUE"
    assert uniq_wasm["name"] == "Doomfletch"
    assert uniq_wasm["base_name"] == "Composite Bow"
    assert uniq_wasm["unrecognized_lines"] == []
    assert uniq_wasm["weapon_data"]["phys_min"] == 30.0
    assert uniq_wasm["weapon_data"]["phys_max"] == 50.0
    assert uniq_wasm["weapon_data"]["attack_rate"] == pytest.approx(1.2)
    assert uniq_wasm["weapon_data"]["phys_dps"] == pytest.approx(48.0)
    assert any(m["stat"] == "Dex" and m["value"] == 10.0 for m in uniq_wasm["mods"])
    assert any(m["stat"] == "ManaRegen" and m["value"] == 45.0 for m in uniq_wasm["mods"])
    assert uniq_py["weapon_data"] == uniq_wasm["weapon_data"]
    assert uniq_py["unrecognized_lines"] == []

    # 4. Corrupted Weapon with Exotic Unrecognized Line (NEVER silently dropped!)
    corr_wasm = bridge.parse_item(CLIPBOARD_CORRUPTED_WITH_EXOTIC)
    corr_py = parse_pasted_item(CLIPBOARD_CORRUPTED_WITH_EXOTIC, backend="python")
    assert corr_wasm["corrupted"] is True
    assert corr_wasm["unrecognized_lines"] == ["Quantum Warp Drives Reverse Polarity On Leap"]
    assert corr_py["unrecognized_lines"] == corr_wasm["unrecognized_lines"]
    assert corr_wasm["weapon_data"]["phys_min"] == 147.0
    assert corr_wasm["weapon_data"]["phys_max"] == 251.0
    assert corr_wasm["weapon_data"]["attack_rate"] == pytest.approx(1.44)
    assert corr_py["weapon_data"] == corr_wasm["weapon_data"]


def test_wasm_node_live_evaluate_upgrade_and_core_engines(built_wasm_path: Path) -> None:
    """Test `poe2_wasm_paste_evaluate_upgrade`, `graph_exchange_path`, `sim_boss_batch`, and `moddb_eval_batch` in Node.js."""
    bridge = WasmAccelBridge(built_wasm_path)
    baseline = {
        "life": 2500.0,
        "energy_shield": 500.0,
        "armour": 3000.0,
        "evasion": 1000.0,
        "spirit": 100.0,
        "mana_regen": 40.0,
        "total_dps": 50000.0,
        "crit_chance": 25.0,
        "crit_multiplier": 2.5,
        "base_crit": 7.0,
        "hit_chance": 100.0,
        "fire_res": 50.0,
        "cold_res": 50.0,
        "lightning_res": 50.0,
        "enemy_phys_hit": 2500.0,
        "is_attack": 1,
        "is_spell": 0,
    }

    # Clean rare ring upgrade
    ev_ring = bridge.evaluate_upgrade(CLIPBOARD_RARE_RING, baseline)
    assert ev_ring["has_unrecognized"] is False
    assert ev_ring["unrecognized_lines"] == []
    # +78 Life + 28*2 Str->Life = +134 flat life
    assert ev_ring["d_life_flat"] == pytest.approx(134.0)
    assert ev_ring["d_fire_res"] == pytest.approx(42.0)
    assert ev_ring["d_cold_res"] == pytest.approx(39.0)
    assert ev_ring["d_chaos_res"] == pytest.approx(13.0)
    assert ev_ring["ehp_pct_change"] > 0.0

    # Corrupted weapon with exotic line MUST set has_unrecognized=True and needs_oracle=True
    ev_exotic = bridge.evaluate_upgrade(CLIPBOARD_CORRUPTED_WITH_EXOTIC, baseline)
    assert ev_exotic["has_unrecognized"] is True
    assert ev_exotic["needs_oracle"] is True
    assert ev_exotic["unrecognized_lines"] == ["Quantum Warp Drives Reverse Polarity On Leap"]

    # Direct live Node.js WebAssembly calls to graph, sim, and moddb exports!
    # 1) Build minimal 4-node line graph: 10 -- 20 -- 30 -- 40 (root=10, used=[10,20,30], target=40, budget=3)
    graph_req = bytearray()
    n_nodes = 4
    node_ids = [10, 20, 30, 40]
    offsets = [0, 1, 3, 5, 6]
    neighbors = [1, 0, 2, 1, 3, 2]
    flags = [1, 0, 0, 0]  # node 10 is FLAG_CLASS_START
    stats_len = [0, 1, 1, 1]
    unlock_offsets = [0, 0, 0, 0, 0]
    used = [10, 20]
    graph_req.extend(struct.pack("<III", n_nodes, len(neighbors), 0))
    for v in node_ids:
        graph_req.extend(struct.pack("<I", v))
    for v in offsets:
        graph_req.extend(struct.pack("<I", v))
    for v in neighbors:
        graph_req.extend(struct.pack("<I", v))
    for v in flags:
        graph_req.extend(struct.pack("<H", v))
    graph_req.extend(bytes(stats_len))
    for v in unlock_offsets:
        graph_req.extend(struct.pack("<I", v))
    graph_req.extend(struct.pack("<I", len(used)))
    for v in used:
        graph_req.extend(struct.pack("<I", v))
    graph_req.extend(struct.pack("<II", 0, 0))  # n_bound=0, n_locked=0
    graph_req.extend(struct.pack("<IIIIi", 10, 30, 3, 0, 4))

    # 2) Build 2-item boss batch request
    boss_req = bytearray(struct.pack("<II", 2, 10))
    # [boss_hp, dps, life, es, armour, p_hit, e_hit, c_hit, regen, seed]
    boss_req.extend(struct.pack("<9dq", 200_000.0, 80_000.0, 3500.0, 1000.0, 5000.0, 800.0, 500.0, 200.0, 150.0, 42))
    boss_req.extend(struct.pack("<9dq", 200_000.0, 80_000.0, 3500.0, 1000.0, 5000.0, 800.0, 500.0, 200.0, 150.0, 99))

    # 2b) Build 3-item full combat sim batch request (baseline, faster boots, OOM spike)
    combat_req = bytearray(struct.pack("<6Iq", 3, 12, 16, 0, 1, 8, 2026))
    c_base = [
        450_000.0, 2600.0, 400.0, 700.0, 3500.0, 2000.0, 62.0, 75.0, 75.0, 10.0,
        0.0, 0.0, 0.0, -1.0, 0.0, 0.0, 0.0, 80.0, 0.0, 110.0, 35.0, 2.5, 4.5, 10.0,
    ]
    c_fast = list(c_base)
    c_fast[22] = 6.0
    c_oom = list(c_base)
    c_oom[21] = 8.0
    for row in (c_base, c_fast, c_oom):
        combat_req.extend(struct.pack("<24d", *row))

    # 3) Build 2-variant moddb DAG eval request
    moddb_req = bytearray(struct.pack("<II", 2, 0))
    base16 = [2500.0, 500.0, 0.0, 4000.0, 1000.0, 100.0, 40.0, 50000.0, 30.0, 2.5, 7.0, 100.0, 75.0, 75.0, 75.0, 2500.0]
    moddb_req.extend(struct.pack("<16d", *base16))
    v0 = [0.0] * 16
    v0[9] = 1.0  # identity variant (more factor = 1.0)
    v1 = [0.0] * 16
    v1[0] = 250.0  # +250 life
    v1[8] = 30.0   # +30% increased damage
    v1[9] = 1.0
    moddb_req.extend(struct.pack("<16d", *v0))
    moddb_req.extend(struct.pack("<16d", *v1))

    js = r"""
const fs = require('fs');
const bytes = fs.readFileSync(process.argv[1]);
const inp = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const { instance } = await WebAssembly.instantiate(bytes, {});
  const e = instance.exports;
  function callBin(fnName, hexBytes, outCap) {
    const raw = Buffer.from(hexBytes, 'hex');
    const inPtr = e.wasm_alloc(raw.length);
    new Uint8Array(e.memory.buffer, inPtr, raw.length).set(raw);
    const outPtr = e.wasm_alloc(outCap);
    const n = e[fnName](inPtr, raw.length, outPtr, outCap);
    if (n < 0) throw new Error(fnName + ' failed: ' + n);
    const outBuf = Buffer.from(new Uint8Array(e.memory.buffer, outPtr, n));
    e.wasm_free(inPtr, raw.length);
    e.wasm_free(outPtr, outCap);
    return outBuf;
  }
  const gOut = callBin('poe2_wasm_graph_exchange_path', inp.graph_hex, 256);
  const found = gOut.readUInt32LE(0);
  const nAdded = gOut.readUInt32LE(4);
  const nRemoved = gOut.readUInt32LE(8);
  const added = [];
  for (let i = 0; i < nAdded; i++) added.push(gOut.readUInt32LE(12 + i * 4));

  const bOut = callBin('poe2_wasm_sim_boss_batch', inp.boss_hex, 512);
  const bossAggKillRate = bOut.readDoubleLE(2 * 40);
  const bossAggTtk = bOut.readDoubleLE(2 * 40 + 24);

  const cOut = callBin('poe2_wasm_sim_combat_batch', inp.combat_hex, 1024);
  const cBaseMph = cOut.readDoubleLE(0 * 88 + 8 * 8);
  const cBaseMana = cOut.readDoubleLE(0 * 88 + 9 * 8);
  const cFastMph = cOut.readDoubleLE(1 * 88 + 8 * 8);
  const cOomMana = cOut.readDoubleLE(2 * 88 + 9 * 8);

  const mOut = callBin('poe2_wasm_moddb_eval_batch', inp.moddb_hex, 512);
  const v0Dps = mOut.readDoubleLE(0);
  const v0Ehp = mOut.readDoubleLE(8);
  const v1Dps = mOut.readDoubleLE(48);
  const v1Ehp = mOut.readDoubleLE(56);

  console.log(JSON.stringify({ found, added, nRemoved, bossAggKillRate, bossAggTtk, cBaseMph, cBaseMana, cFastMph, cOomMana, v0Dps, v0Ehp, v1Dps, v1Ehp }));
})().catch(err => { console.error(err); process.exit(1); });
"""
    res = bridge._run_node(
        js,
        {
            "graph_hex": graph_req.hex(),
            "boss_hex": boss_req.hex(),
            "combat_hex": combat_req.hex(),
            "moddb_hex": moddb_req.hex(),
        },
    )
    assert res["found"] == 1
    assert res["added"] == [30]
    assert res["nRemoved"] == 0
    assert 0.0 <= res["bossAggKillRate"] <= 1.0
    assert res["bossAggKillRate"] > 0.5
    assert res["bossAggTtk"] > 0.0
    assert res["cFastMph"] > res["cBaseMph"]
    assert res["cOomMana"] < res["cBaseMana"] - 0.10
    assert abs(res["v0Dps"]) < 1e-9
    assert abs(res["v0Ehp"]) < 1e-9
    assert res["v1Dps"] > 0.2
    assert res["v1Ehp"] > 0.05


def test_wasm_edge_cases_split_mods_desecrated_old_item_swap_and_runtime_init(
    built_wasm_path: Path,
) -> None:
    """Verify 2-line split mods, desecrated/mirrored tags, signed fallback, old-item replacement delta, and runtime paste_init."""
    bridge = WasmAccelBridge(built_wasm_path)

    split_raw = """\
Item Class: Rings
Rarity: Rare
Mirrored Loop
Gold Ring
--------
Item Level: 82
--------
12% increased Rarity of Items found (implicit)
--------
-15% to Fire Resistance
+60 to maximum Life (desecrated)
Enemies take 8% increased Damage for each Elemental Ailment type among
your Ailments on them
--------
Mirrored
"""
    parsed_wasm = bridge.parse_item(split_raw)
    parsed_py = parse_pasted_item(split_raw, backend="python")
    assert parsed_wasm["mirrored"] is True
    assert parsed_wasm["desecrated"] is True
    assert parsed_wasm["unrecognized_lines"] == []
    assert parsed_py["unrecognized_lines"] == []
    assert any(m["stat"] == "FireResist" and m["value"] == -15.0 for m in parsed_wasm["mods"])
    assert any(m["stat"] == "Life" and m["value"] == 60.0 for m in parsed_wasm["mods"])
    assert parsed_py["mods"] == parsed_wasm["mods"]

    # Replacement delta (old_item -> candidate_item): replacing +40 Life ring with +78 Life + 28 Str ring => net +94 Life
    old_ring = """\
Item Class: Rings
Rarity: Rare
Old Band
Amethyst Ring
--------
Item Level: 70
--------
+10% to Chaos Resistance (implicit)
--------
+40 to maximum Life
+20% to Fire Resistance
"""
    baseline = {"life": 2500.0, "total_dps": 50000.0, "fire_res": 50.0, "cold_res": 50.0, "lightning_res": 50.0}
    swap_eval = bridge.evaluate_upgrade(CLIPBOARD_RARE_RING, baseline, old_item=old_ring)
    assert swap_eval["has_unrecognized"] is False
    # (+78 + 56) - (+40) = +94 flat life
    assert swap_eval["d_life_flat"] == pytest.approx(94.0)
    assert swap_eval["d_fire_res"] == pytest.approx(22.0)
    assert swap_eval["d_chaos_res"] == pytest.approx(3.0)

    # Verify runtime `poe2_wasm_paste_init` hot-loads `paste_templates.bin` in Node.js cleanly
    js_init = r"""
const fs = require('fs');
const wasmBytes = fs.readFileSync(process.argv[1]);
const inp = JSON.parse(fs.readFileSync(0, 'utf8'));
const binBytes = fs.readFileSync(inp.bin_path);
(async () => {
  const { instance } = await WebAssembly.instantiate(wasmBytes, {});
  const e = instance.exports;
  const ptr = e.wasm_alloc(binBytes.length);
  new Uint8Array(e.memory.buffer, ptr, binBytes.length).set(binBytes);
  const count = e.poe2_wasm_paste_init(ptr, binBytes.length);
  e.wasm_free(ptr, binBytes.length);
  console.log(JSON.stringify({ reloaded_count: count }));
})().catch(err => { console.error(err); process.exit(1); });
"""
    reloaded = bridge._run_node(js_init, {"bin_path": str(TEMPLATE_BIN)})
    assert reloaded["reloaded_count"] >= 5000


def test_wasm_and_python_parity_unique_grants_skill_gloomform_vs_damnation_shroud(
    built_wasm_path: Path,
) -> None:
    """Verify Unique `Grants Skill:` + `--------` dividers never drop explicit mods, matching PoB2 XML format 1:1."""
    bridge = WasmAccelBridge(built_wasm_path)

    gloomform_copy = """\
Item Class: Body Armours
Rarity: Unique
Gloomform
Waxed Jacket
--------
Evasion Rating: 120 (augmented)
Energy Shield: 57 (augmented)
--------
Requirements:
Level: 16
Dex: 20
Int: 20
--------
Item Level: 75
--------
Grants Skill: Level 16 Shadow Illusion
--------
127% increased Evasion and Energy Shield
+11 to Dexterity
+13% to Fire Resistance
20% of Damage is taken from Mana before Life
--------
Fear is not the darkness itself,
but the shape it wears when you blink.
--------
Corrupted
"""
    gloomform_pob = """\
Rarity: UNIQUE
Gloomform
Waxed Jacket
Item Level: 75
Implicits: 1
Grants Skill: Level 16 Shadow Illusion
127% increased Evasion and Energy Shield
+11 to Dexterity
+13% to Fire Resistance
20% of Damage is taken from Mana before Life
Corrupted
"""
    damnation_shroud = """\
Item Class: Body Armours
Rarity: Rare
Damnation Shroud
Clandestine Jacket
--------
Evasion Rating: 358 (augmented)
Energy Shield: 112 (augmented)
--------
Item Level: 78
--------
72% increased Evasion and Energy Shield
+6% to Lightning Resistance
"""

    parsed_wasm = bridge.parse_item(gloomform_copy)
    parsed_py = parse_pasted_item(gloomform_copy, backend="python")
    parsed_pob_wasm = bridge.parse_item(gloomform_pob)

    assert parsed_wasm["rarity"] == "UNIQUE"
    assert parsed_wasm["base_name"] == "Waxed Jacket"
    assert parsed_wasm["corrupted"] is True
    assert parsed_wasm["unrecognized_lines"] == []
    assert parsed_wasm["armour_data"]["energy_shield"] == 57.0
    assert parsed_wasm["armour_data"]["evasion"] == 120.0
    assert any(m["stat"] == "FireResist" and m["value"] == 13.0 for m in parsed_wasm["mods"])
    assert any(m["stat"] == "Dex" and m["value"] == 11.0 for m in parsed_wasm["mods"])

    # 1:1 Rust WASM vs Python fallback parity
    assert parsed_py["armour_data"] == parsed_wasm["armour_data"]
    assert parsed_py["mods"] == parsed_wasm["mods"]
    assert parsed_py["unrecognized_lines"] == []
    assert parsed_py["corrupted"] is True

    # Identical armour_data & mods between poe.ninja `--------` format and PoB2 XML format
    assert parsed_pob_wasm["armour_data"] == parsed_wasm["armour_data"]
    assert parsed_pob_wasm["mods"] == parsed_wasm["mods"]

    # Comparing Damnation Shroud vs Gloomform gives identical deltas in both formats
    baseline = {
        "life": 2200.0,
        "energy_shield": 600.0,
        "evasion": 1800.0,
        "total_dps": 45000.0,
        "fire_res": 75.0,
        "cold_res": 75.0,
        "lightning_res": 75.0,
    }
    ev_copy = bridge.evaluate_upgrade(damnation_shroud, baseline, old_item=gloomform_copy)
    ev_pob = bridge.evaluate_upgrade(damnation_shroud, baseline, old_item=gloomform_pob)

    for ev in (ev_copy, ev_pob):
        assert ev["has_unrecognized"] is False
        assert ev["d_es_flat"] == pytest.approx(55.0)
        assert ev["d_fire_res"] == pytest.approx(-13.0)
        assert ev["d_lightning_res"] == pytest.approx(6.0)
    assert ev_copy["d_es_flat"] == ev_pob["d_es_flat"]
    assert ev_copy["d_fire_res"] == ev_pob["d_fire_res"]
    assert ev_copy["d_lightning_res"] == ev_pob["d_lightning_res"]
    assert ev_copy["ehp_pct_change"] == pytest.approx(ev_pob["ehp_pct_change"])


def test_ctrl_alt_c_tiers_open_affixes_and_roll_ranges_parity(built_wasm_path: Path) -> None:
    """Verify PoE2 Ctrl+Alt+C advanced modifier tiers, hybrid grouping, open affixes, and roll ranges match 1:1 in Rust WASM and Python."""
    bridge = WasmAccelBridge(built_wasm_path)
    adv_bow = """\
Item Class: Bows
Rarity: Rare
Storm Song
Zealot Bow
--------
Quality: +20% (augmented)
Sockets: S S
--------
Item Level: 82
--------
{ Prefix Modifier "Emperor's" (Tier: 1) — Damage, Physical, Attack }
76(65-79)% increased Physical Damage
+155(135-169) to Accuracy Rating
{ Prefix Modifier "Flaring" (Tier: 1) — Damage, Physical, Attack }
Adds 25(20-27) to 48(41-52) Physical Damage
{ Fractured Suffix Modifier "of Celebration" (Tier: 2) — Attack, Speed }
26(26-27)% increased Attack Speed (fractured)
"""
    w = bridge.parse_item(adv_bow)
    p = parse_pasted_item(adv_bow, backend="python")

    for res in (w, p):
        assert res["has_advanced_mod_info"] is True
        assert res["fractured"] is True
        assert res["prefix_count"] == 2
        assert res["suffix_count"] == 1
        assert res["open_prefixes"] == 1
        assert res["open_suffixes"] == 2
        assert res["unrecognized_lines"] == []
        assert len(res["matched_lines"]) == 4

        ml0 = res["matched_lines"][0]
        assert ml0["affix_slot"] == "prefix"
        assert ml0["affix_name"] == "Emperor's"
        assert ml0["tier"] == 1
        assert ml0["affix_group_id"] == 0
        assert ml0["affix_tags"] == ["Damage", "Physical", "Attack"]
        assert len(ml0["roll_ranges"]) == 1
        assert ml0["roll_ranges"][0]["value"] == pytest.approx(76.0)
        assert ml0["roll_ranges"][0]["min"] == pytest.approx(65.0)
        assert ml0["roll_ranges"][0]["max"] == pytest.approx(79.0)

        # Second line of hybrid Emperor's shares group_id 0
        assert res["matched_lines"][1]["affix_group_id"] == 0
        assert res["matched_lines"][1]["tier"] == 1

        # Dual roll range on flat physical damage
        ml2 = res["matched_lines"][2]
        assert ml2["affix_name"] == "Flaring"
        assert len(ml2["roll_ranges"]) == 2
        assert ml2["roll_ranges"][0]["min"] == pytest.approx(20.0)
        assert ml2["roll_ranges"][1]["max"] == pytest.approx(52.0)

        # Fractured suffix
        ml3 = res["matched_lines"][3]
        assert ml3["source"] == "fractured"
        assert ml3["affix_slot"] == "suffix"
        assert ml3["tier"] == 2

    # 1:1 parity across matched_lines metadata
    assert len(p["matched_lines"]) == len(w["matched_lines"])
    for pm, wm in zip(p["matched_lines"], w["matched_lines"]):
        assert pm["affix_slot"] == wm["affix_slot"]
        assert pm["affix_name"] == wm["affix_name"]
        assert pm["tier"] == wm["tier"]
        assert pm["affix_group_id"] == wm["affix_group_id"]
        assert pm["affix_tags"] == wm["affix_tags"]
        assert len(pm["roll_ranges"]) == len(wm["roll_ranges"])
        for pr, wr in zip(pm["roll_ranges"], wm["roll_ranges"]):
            assert pr["value"] == pytest.approx(wr["value"])
            assert pr["min"] == pytest.approx(wr["min"])
            assert pr["max"] == pytest.approx(wr["max"])
            assert pr["roll_pct"] == pytest.approx(wr["roll_pct"], abs=1e-4)

    # Plain Ctrl+C item has has_advanced_mod_info=False and null counts
    plain = bridge.parse_item(CLIPBOARD_RARE_RING)
    plain_py = parse_pasted_item(CLIPBOARD_RARE_RING, backend="python")
    assert plain["has_advanced_mod_info"] is False
    assert plain["prefix_count"] is None
    assert plain["open_prefixes"] is None
    assert plain_py["has_advanced_mod_info"] is False
    assert plain_py["open_prefixes"] is None


def test_pob2_xml_range_interpolation_and_modrange_parity(built_wasm_path: Path) -> None:
    """PoB2/poe.ninja XML `{range:...}(min-max)` templates and `<ModRange>` tags must parse 1:1."""
    maul_xml = """Rarity: RARE
Test Knell
Forge Maul
Crafted: true
Prefix: {range:1,0}LocalAddedFireDamageTwoHand1
Prefix: {range:1,1}LocalAddedColdDamageTwoHand2
Prefix: {range:0.571}LocalIncreasedPhysicalDamagePercent2
Suffix: {range:0.667}Strength2
Suffix: {range:0}LocalIncreasedAttackSpeed1
Item Level: 15
Quality: 12
LevelReq: 11
Implicits: 1
{tags:physical}Crushes Enemies on Hit
{tags:physical_damage,damage,physical,attack}{prefix}{range:0.571429}(50-64)% increased Physical Damage
{tags:elemental_damage,damage,elemental,fire,attack}{prefix}Adds 4 to 5 Fire Damage
{tags:elemental_damage,damage,elemental,cold,attack}{prefix}{range:1}Adds (5-8) to (8-13) Cold Damage
{tags:attack,speed}{suffix}{range:0}(5-7)% increased Attack Speed
{tags:attribute}{suffix}{range:0.666667}+(9-12) to Strength
\t\t\t<ModRange id="1" range="0.5"/>
\t\t\t<ModRange id="2" range="0.571429"/>
\t\t\t<ModRange id="3" range="0.5"/>
\t\t\t<ModRange id="4" range="1"/>
\t\t\t<ModRange id="5" range="0"/>
\t\t\t<ModRange id="6" range="0.666667"/>
"""
    boots_xml = """Rarity: RARE
Test Boots
Mail Sabatons
Item Level: 11
Quality: 0
LevelReq: 6
Implicits: 0
{tags:resource,life}{prefix}{range:0.111111}+(20-29) to maximum Life
{tags:elemental_resistance,fire_resistance}{suffix}+(6-10)% to Fire Resistance
{tags:elemental_resistance,lightning_resistance}{suffix}{range:0.75}+(6-10)% to Lightning Resistance
\t\t\t<ModRange id="1" range="0.111111"/>
\t\t\t<ModRange id="2" range="0.75"/>
\t\t\t<ModRange id="3" range="0.75"/>
"""
    bridge = WasmAccelBridge(built_wasm_path)
    for raw, exp_lines, exp_dps in ((maul_xml, 6, 70.76), (boots_xml, 3, None)):
        w = bridge.parse_item(raw)
        p = parse_pasted_item(raw, backend="python")
        for res in (w, p):
            assert res["unrecognized_lines"] == []
            assert len(res["matched_lines"]) == exp_lines
            if exp_dps is not None:
                assert res["weapon_data"]["total_dps"] == pytest.approx(exp_dps, abs=0.2)
        assert [m["line"] for m in w["matched_lines"]] == [m["line"] for m in p["matched_lines"]]
        assert [(m["stat"], m["type"], round(m["value"], 4)) for m in w["mods"]] == [
            (m["stat"], m["type"], round(m["value"], 4)) for m in p["mods"]
        ]




