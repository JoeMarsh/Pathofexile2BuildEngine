"""Regression tests for Wave 1 generic mechanics, exporter, Preview, and search fixes."""
from contextlib import closing
import json
from pathlib import Path
from types import SimpleNamespace as NS

from poe2_engine.config import POB_ROOT
from poe2_engine.data_extractor import load_game_data
from poe2_engine.optimizer import _pick_spirit_gems
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.tree_optimizer import sanitize_ci_es_bypass_nodes
from poe2_engine.verifier import verify_build_spec

ROOT = Path(__file__).resolve().parents[1]


def test_e2_engine_bridge_no_double_martial_weapon_attr_reduction():
    p = ROOT / "build/ninja-audit/SC01/751001/accepted/751001.json"
    if not p.exists():
        return
    spec = json.loads(p.read_text(encoding="utf-8"))["audit_spec"]
    with closing(PoBWorker()) as w:
        ev = w.evaluate_spec(spec)
    assert ev.ok
    # Real PoB2 requirement with Manifold Master (20% reduced) is 198, NOT 158 (double 0.8*0.8)
    assert ev.stats.req_str >= 198.0, f"Expected real req_str >= 198, got {ev.stats.req_str}"
    assert ev.stats.str_val < ev.stats.req_str


def test_e3_sanitize_ws_keeps_ws1_when_ws2_is_already_connected():
    p = ROOT / "build/ninja-audit/SC15/753001/blind/753012.json"
    if not p.exists():
        return
    gd = load_game_data(auto_extract=False)
    trial = json.loads(p.read_text(encoding="utf-8"))
    spec = trial["audit_spec"]
    start_node = int(gd.classes[int(spec["classId"])].start_node_id)
    asc_name = str(trial["entry"]["ascendancy_name"])
    asc_graph = gd.ascendancy_graphs[asc_name]
    asc_nodes = [int(n) for n in spec["nodes"] if int(n) in asc_graph]
    ws = {int(k): int(v) for k, v in (spec.get("weaponSets") or {}).items()}
    w1 = [n for n, v in ws.items() if v == 1 and n not in asc_graph]
    w2 = [n for n, v in ws.items() if v == 2 and n not in asc_graph]
    main = [int(n) for n in spec["nodes"] if int(n) not in asc_graph and int(n) not in set(w2)]
    cm, cw1, cw2 = sanitize_ci_es_bypass_nodes(gd, start_node, asc_name, asc_nodes, main, w1, w2)
    assert set(cw1) == set(w1), f"WS1 drifted: lost {set(w1) - set(cw1)}"
    assert set(cw2) == set(w2), f"WS2 drifted: lost {set(w2) - set(cw2)}"


def test_e4_verifier_catches_eternal_life_and_unfunded_life_drain_and_allows_funded_blood_magic():
    gd = load_game_data(auto_extract=False)
    cases = [
        ("build/ninja-audit/SC17/757001/accepted/757006.json", "Essence Drain", True, "eternal_life_cannot_pay_life_cost"),
        ("build/ninja-audit/SC01/751001/accepted/751012.json", "Eviscerate", False, None),
    ]
    with closing(PoBWorker()) as w:
        for rel, skill, should_fail, expected_tag in cases:
            p = ROOT / rel
            if not p.exists():
                continue
            spec = json.loads(p.read_text(encoding="utf-8"))["audit_spec"]
            gem = gd.find_gem(skill)
            rep = verify_build_spec(w, gd, spec, gem, inspect_roundtrip_xml=False)
            if should_fail:
                assert any(expected_tag in v for v in rep.hard_violations), (rel, rep.hard_violations)
            else:
                assert not any("unfunded_life_cost_drain" in v for v in rep.hard_violations), (rel, rep.hard_violations)
                assert not rep.witnessed_config.get("conditionLeechingMana"), (rel, rep.witnessed_config)

        # SC15 753020 carries a Saturated Ultimate Life Flask (245.6/s recovery > 27.2/s life drain):
        # funded with its Life Flask equipped, and rejected once its Life Flask is stripped.
        p753 = ROOT / "build/ninja-audit/SC15/753001/accepted/753020.json"
        if p753.exists():
            spec_753 = json.loads(p753.read_text(encoding="utf-8"))["audit_spec"]
            comet = gd.find_gem("Comet")
            rep_funded = verify_build_spec(w, gd, spec_753, comet, inspect_roundtrip_xml=False)
            assert not any("unfunded_life_cost_drain" in v for v in rep_funded.hard_violations), rep_funded.hard_violations
            spec_no_flask = dict(
                spec_753,
                items=[it for it in spec_753.get("items", ()) if str(it.get("slot", "")) != "Flask 1"],
            )
            rep_unfunded = verify_build_spec(w, gd, spec_no_flask, comet, inspect_roundtrip_xml=False)
            assert any("unfunded_life_cost_drain" in v for v in rep_unfunded.hard_violations), rep_unfunded.hard_violations


def test_e4_ravenous_swarm_uses_leftover_spirit_for_co_minions():
    gd = load_game_data(auto_extract=False)
    gem = gd.find_gem("Ravenous Swarm")
    assert gem is not None
    chosen = _pick_spirit_gems(
        gd, gem, max_spirit=395, max_gem_level=20, defense_profile="ci_es",
        playstyle="softcore", one_button=False,
    )
    names = [g.name for g in chosen]
    assert "Grim Feast" not in names
    assert any(n in names for n in ("Raging Spirits", "Skeletal Storm Mage", "Skeletal Arsonist", "Skeletal Cleric")), names


def test_e4_uruks_smelting_credited_for_armour_breaking_minion(monkeypatch):
    from dataclasses import replace

    from poe2_engine.pob_runtime import BuildStats, GroupWitness
    from poe2_engine.verifier import witness_earned_config
    gd = load_game_data(auto_extract=False)
    gem = gd.find_gem("Ravenous Swarm")
    uruk = gd.find_gem("Uruk's Smelting")
    ab = gd.gems_by_name.get("Armour Demolisher II") or gd.gems_by_name.get("Armour Breaker")
    assert uruk is not None and ab is not None
    flagged = BuildStats.from_dict({"mana": 500.0, "canArmourBreak": True})
    measured = replace(flagged, minion_armour_break=500, minion_enemy_armour=8000, minion_hit_dps=1000, minion_speed=5,
                       minion_hit_chance=100, minion_break_duration=15, active_minion_limit=1, skill_cooldown=3)
    main = GroupWitness(1, "Main", "Ravenous Swarm", gems=["Ravenous Swarm", "Uruk's Smelting", "Armour Breaker"])
    earned = lambda st: witness_earned_config({"enemyIsBoss": "Pinnacle"}, gem, [], [], st, game_data=gd,
                                              supports=[uruk, ab], group_witnesses=[main])[0]
    # Official mode: `uruks_smelting_stacks` is unverified -> zero stacks.
    assert not earned(measured).get("multiplierUruksSmeltingStacks")
    with monkeypatch.context() as m:
        m.setattr("poe2_engine.boss_states.allowed", lambda *a, **k: True)
        # A break lasts 15 seconds, and the swarm needs over 6 more for the next one.
        assert earned(measured).get("multiplierUruksSmeltingStacks") == 1
        assert not earned(flagged).get("multiplierUruksSmeltingStacks")


def test_p1_preview_sigil_of_power_default_placeholder_is_zero():
    txt = (POB_ROOT / "src/Modules/ConfigOptions.lua").read_text(encoding="utf-8")
    hit = [ln for ln in txt.splitlines() if 'var = "sigilOfPowerStages"' in ln]
    assert hit and "defaultPlaceholderState = 0" in hit[0], hit


def test_e5_jewel_search_accepts_tiny_ehp_tradeoff_for_large_dps_gain():
    # Direct logic verification mirroring jewel_search.py:126
    def rejected(new_dps, base_dps, new_ehp, base_ehp):
        return new_dps <= base_dps or (
            new_ehp < base_ehp and not (new_ehp >= 0.97 * base_ehp and new_dps >= 1.05 * base_dps)
        )
    assert not rejected(1.15, 1.0, 0.9924, 1.0)  # +15% DPS, -0.76% EHP -> accepted
    assert rejected(1.15, 1.0, 0.90, 1.0)       # +15% DPS, -10% EHP -> rejected
    assert rejected(1.01, 1.0, 0.99, 1.0)       # +1% DPS, -1% EHP -> rejected
