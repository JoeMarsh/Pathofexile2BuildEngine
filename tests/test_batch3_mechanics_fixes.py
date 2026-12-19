"""Regression tests for Batch 3 generic mechanics & diagnostic fixes (P4, E10-E14, D2)."""
import base64
import contextlib
import json
import zlib
from pathlib import Path
from types import SimpleNamespace

from discovery_preferences import displaced
from poe2_engine.affix_witness import audit_generated_rare_items
from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.optimizer import infer_earned_config
from poe2_engine.pob_runtime import BuildStats, PoBWorker
from poe2_engine.sim import run_deterministic_hc_stress_test
from poe2_engine.trainer import _infer_weapon_type_for_unique
from poe2_engine.verifier import verify_build_spec, witness_earned_config

ROOT = Path(__file__).resolve().parents[1]


def _bases():
    data = json.loads((CACHE_DIR / "bases.json").read_text(encoding="utf-8"))
    return {b["name"]: b for b in data["bases"]}


def test_e10_no_illegal_projectile_skills_on_dagger_and_no_dead_melee_on_bv():
    gd = load_game_data(auto_extract=False)
    bases = _bases()
    econ = EconomySnapshot(league="audit", fetched_at=0.0, source="test")
    # Ethereal Knives (Projectile + Dagger) must not roll +Projectile Skills on Dagger
    ek = gd.find_gem("Ethereal Knives")
    ek_plan = synthesize_gear_plan(
        gd, ek, tier_name="endgame", char_level=95, economy=econ, max_divines=1e9,
        ascendancy_name="Acolyte of Chayula", weapon_type_override="Dagger", dual_wield=True,
    )
    ek_recs = audit_generated_rare_items({"items": ek_plan.items}, bases, include_veiled=True)
    for rec in ek_recs:
        assert rec["witness"] is not None, (rec["slot"], rec["base"], rec["lines"])
        if rec["slot"].startswith("Weapon "):
            assert not any("Projectile Skills" in ln for ln in rec["lines"]), rec["lines"]
    # Blade Vortex (non-Melee Attack + Dagger) must not roll +Melee Skills
    bv = gd.find_gem("Blade Vortex")
    bv_plan = synthesize_gear_plan(
        gd, bv, tier_name="endgame", char_level=95, economy=econ, max_divines=1e9,
        ascendancy_name="Acolyte of Chayula", weapon_type_override="Dagger", dual_wield=True,
    )
    for it in bv_plan.items:
        if it["slot"].startswith("Weapon ") or it["slot"] == "Amulet":
            assert "to Level of all Melee Skills" not in it["raw"], (it["slot"], it["raw"])


def test_e11_optimizer_exploit_weakness_and_choice_of_power_stacks():
    gd = load_game_data(auto_extract=False)
    gem = gd.find_gem("Blade Vortex")
    ew = gd.support_gems_by_name["Exploit Weakness"]
    st_ew = BuildStats.from_dict({
        "mana": 500.0, "canArmourBreak": True, "speed": 2.0,
        "allocatedAscNotables": ["Waking Dream", "Choice of Power"],
    })
    cfg_opt = infer_earned_config(
        {}, gem, [], [], eval_stats=st_ew, supports=[ew],
    )
    assert not cfg_opt.get("conditionEnemyArmourBroken")
    assert cfg_opt.get("purpleFlameStacks") == 10
    cfg_ver, _ = witness_earned_config({}, gem, [], [], st_ew, supports=[ew], game_data=gd)
    assert not cfg_ver.get("conditionEnemyArmourBroken")
    assert cfg_ver.get("purpleFlameStacks") == 10


def test_e12_aberrant_sledge_is_two_hand_mace():
    meta = {"category": "mace", "base": "Aberrant Sledge", "raw": "Twisted Empyrean\nAberrant Sledge"}
    assert _infer_weapon_type_for_unique(meta) == "Two Hand Mace"


def test_e13_hc_stress_rejects_unprotected_passive_es_recharge_only():
    st = BuildStats.from_dict({
        "life": 1.0, "energyShield": 6000.0, "chaosImmune": True,
        "esRechargeRate": 1500.0, "esRechargeDelay": 3.5,
        "esRegen": 0.0, "esLeechRate": 0.0, "lifeRegen": 0.0, "lifeLeechRate": 0.0,
        "totalEHP": 30000.0, "physMaxHit": 12000.0, "fireMaxHit": 25000.0,
        "coldMaxHit": 25000.0, "lightningMaxHit": 25000.0, "chaosMaxHit": 999999.0,
        "fireRes": 75.0, "coldRes": 75.0, "lightningRes": 75.0, "chaosRes": 100.0,
    })
    rep = run_deterministic_hc_stress_test(st)
    assert not rep.passed
    assert any("weak_reduced_recovery" in f for f in rep.failed_checks)


def test_e14_dual_wield_deduplicates_limited_beast_runes():
    gd = load_game_data(auto_extract=False)
    econ = EconomySnapshot(league="audit", fetched_at=0.0, source="test")
    sunder = gd.find_gem("Sunder")
    plan = synthesize_gear_plan(
        gd, sunder, tier_name="endgame", char_level=95, economy=econ, max_divines=1e9,
        ascendancy_name="Titan", offense_profile_override="elemental_hit",
        weapon_type_override="Two Hand Mace", dual_wield=True,
    )
    w1 = next(it["raw"] for it in plan.items if it["slot"] == "Weapon 1")
    w2 = next(it["raw"] for it in plan.items if it["slot"] == "Weapon 2")
    assert "Saqawal's Rune of the Sky" in w1
    assert "Saqawal's Rune of the Sky" not in w2
    assert "Farrul's Rune of the Hunt" in w1
    assert "Farrul's Rune of the Hunt" not in w2


def test_d2_displaced_accepts_list_refunded():
    gd = load_game_data(auto_extract=False)
    node_ids = sorted(gd.nodes)[:2]
    before, _ = displaced(gd, {"entry": {}, "audit_spec": {"items": []}}, {"kind": "ascendancy", "name": "Order of the Keepers"}, {"refunded": node_ids})
    assert all(str(n) in before for n in node_ids)


def test_p4_and_e14_live_pob_checks():
    sc07_c = ROOT / "build/ninja-audit/refs/SC07/sc07-c.json"
    sc07_767004 = ROOT / "build/ninja-audit/SC07/767001/accepted/767004.json"
    if not sc07_c.exists() or not sc07_767004.exists():
        return
    gd = load_game_data(auto_extract=False)
    c_data = json.loads(sc07_c.read_text(encoding="utf8"))
    c_xml = zlib.decompress(base64.urlsafe_b64decode(c_data["code"].strip() + "===")).decode("utf8")
    d04 = json.loads(sc07_767004.read_text(encoding="utf8"))
    with contextlib.closing(PoBWorker()) as w:
        res_c = w.evaluate_xml(c_xml)
        assert res_c.ok
        assert "Weapon 2" not in res_c.stats.disabled_item_slots
        assert res_c.stats.equipped_weapon2_type == "Shield"
        rep04 = verify_build_spec(w, gd, d04["audit_spec"], gd.find_gem("Sunder"))
        assert "duplicate_limited_augment" in rep04.hard_violations
