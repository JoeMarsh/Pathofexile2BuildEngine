import copy
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from poe2_engine.config import HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import load_game_data
from poe2_engine.lifecycle_curve import recheck_site_conditions
from poe2_engine.optimizer import infer_earned_config
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness
from poe2_engine.pob_xml import decode_pob_code, encode_pob_code
from poe2_engine.site_exporter import _fresh_site_evaluation
from poe2_engine.research_search import experiment
from poe2_engine.site_mechanics import apply_variant_mechanics, explain_mechanics
from poe2_engine.verifier import (
    _charged_mark_source, boss_witnesses, restore_earned_mark_buffs, suspend_mark_buffs, witness_earned_config,
)


@pytest.fixture(scope="module")
def snipe():
    return load_game_data(auto_extract=False).find_gem("Snipe")


@pytest.fixture
def boss_stays():
    """Open the rule. Even then the ground never counts as Shock for a whole fight."""
    with experiment({"charged_mark_shocked_ground"}):
        yield


def activated(util, main, groups, freeze, one_button=False):
    return bool(_charged_mark_source(util, main, boss_witnesses(groups, one_button), freeze, one_button))


def mark_group(mark="Freezing Mark"):
    return {"label": "Mark", "gems": [{"name": mark}, {"name": "Charged Mark"}]}


def setup(mark="Freezing Mark", rate=1.066, **stats):
    main = BuildStats.from_dict({
        "speed": 1.14, "critChance": 26.1, "averageDamage": 500, "hitChance": 100, "skillFlags": {"attack": True},
        "coldCannotFreeze": True, "coldCanIgnite": True,
        "cannotFreeze": True, "consumesFreeze": True, "igniteChance": 100, "igniteDPS": 599892,
        **stats,
    })
    return main, [
        GroupWitness(1, "Main", "Snipe", consumes_freeze=True, speed=main.speed),
        GroupWitness(2, "Combo", "Escape Shot", freeze_buildup_avg=rate, speed=1),
        GroupWitness(3, "Mark", mark, is_mark=True, gems=[mark, "Charged Mark"]),
    ]


@pytest.mark.parametrize("mark,rate,stats,expected", [
    ("Freezing Mark", 1.066, {}, False),
    ("Freezing Mark", 4, {}, False),  # Possible eventually, insufficient for steady ground.
    ("Freezing Mark", 50, {}, True),
    ("Freezing Mark", 0, {"shockChance": 50}, False),
    ("Sniper's Mark", 0, {"critChance": 0}, False),
    ("Sniper's Mark", 0, {"averageDamage": 0}, False),
    ("Sniper's Mark", 0, {"hitChance": 0}, False),
    ("Sniper's Mark", 0, {}, True),
    ("Voltaic Mark", 50, {}, False),
    ("Voltaic Mark", 0, {"electrocuteBuildupAvg": 20}, True),
    ("Assassin's Mark", 0, {"pinBuildupAvg": 20}, True),
    ("Bloodhound's Mark", 50, {}, False),
])
def test_activation_evidence(snipe, boss_stays, mark, rate, stats, expected):
    main, groups = setup(mark, rate, **stats)
    inherited = {"conditionEnemyShocked": True, "ShockStacks": 2}
    util = [mark_group(mark)]
    cfg, dc = witness_earned_config(inherited, snipe, [], util, main, groups)
    assert activated(util, main, groups, dc) is expected
    assert bool(cfg.get("conditionEnemyShocked")) is ("shockChance" in stats)
    assert cfg.get("conditionEnemyIgnited") and "ShockStacks" not in cfg
    if rate == 1.066:
        assert not dc.can_freeze_pinnacle
    inferred = infer_earned_config(inherited, snipe, [], util, main, group_witnesses=groups)
    assert bool(inferred.get("conditionEnemyShocked")) is ("shockChance" in stats)


@pytest.mark.parametrize("case", ["disabled", "support", "clear", "separate", "one_button", "unlinked", "herald"])
def test_no_cross_group_or_inactive_credit(snipe, boss_stays, case):
    main, groups = setup(rate=45)
    util = [mark_group()]
    assert activated(util, main, groups, witness_earned_config({}, snipe, [], util, main, groups)[1])
    if case == "disabled":
        util[0]["enabled"] = False
    if case == "support":
        util[0]["gems"][1]["enabled"] = False
    if case == "clear":
        util[0]["label"] = "Set-2 Clear"
    if case == "separate":
        util.append({"gems": [util[0]["gems"].pop()]})
    if case == "unlinked":
        groups[2].gems.pop()
    if case == "herald":
        groups[1].is_herald = True
        groups[1].shock_chance = 100
    cfg, freeze = witness_earned_config({}, snipe, [], util, main, groups, one_button=case == "one_button")
    assert activated(util, main, groups, freeze, case == "one_button") is False
    assert "conditionEnemyShocked" not in cfg


def test_recheck_after_final_equipment_changes(snipe):
    main, groups = setup()
    spec = {
        "skills": [{"gems": [{"name": "Snipe"}]}, mark_group()],
        "includeExports": True,
        "config": {"conditionEnemyShocked": True, "ShockStacks": 2, "conditionEnemyIgnited": True},
    }
    calls = []

    class Worker:
        def evaluate_spec(self, spec):
            calls.append(copy.deepcopy(spec))
            result = EvaluationResult.from_raw({"ok": True})
            result.stats, result.group_witnesses = main, groups
            return result

    worker = Worker()
    ev = worker.evaluate_spec(spec)
    recheck_site_conditions(worker, None, spec, ev, snipe, [], False)
    assert calls[1]["config"] == HONEST_BOSS_CONFIG and not calls[1]["includeExports"]
    assert len(calls) == 3 and calls[-1]["includeExports"]
    assert calls[-1]["config"]["conditionEnemyIgnited"]
    assert "conditionEnemyShocked" not in calls[-1]["config"]
    assert "ShockStacks" not in calls[-1]["config"]
    assert all(not c["skills"][1]["gems"][0]["enableGlobal1"] for c in calls[1:])


def test_site_cache_requires_current_variant_evidence():
    rec = {"sig": "old", "lifecycle": {"stages": [{}]}, "variants": {
        k: {"pobCode": "code", "mechanicEvidence": {"shock": False}} for k in ("balanced", "softcore", "hardcore")
    }}
    assert not _fresh_site_evaluation(rec, "current")
    rec["sig"] = "current"
    assert _fresh_site_evaluation(rec, "current")
    sc = rec["variants"]["softcore"]
    sc["dps"] = 200
    sc["markSearch"] = {"dps": 100, "trials": [{"dps": 100}], "groundPct": 65}
    assert not _fresh_site_evaluation(rec, "current")
    sc["dps"] = 100
    assert _fresh_site_evaluation(rec, "current")
    sc["mechanicEvidence"]["shock"] = True
    assert not _fresh_site_evaluation(rec, "current")
    sc["mechanicEvidence"]["shock"] = False
    sc["markSearch"]["mark"] = "Sniper's Mark"
    assert not _fresh_site_evaluation(rec, "current")
    del sc["markSearch"]
    rec["variants"]["softcore"]["skillGroups"] = [{"gems": [{"n": "Voltaic Mark"}]}]
    assert not _fresh_site_evaluation(rec, "current")
    rec["variants"]["softcore"]["mechanicEvidence"]["suppressedMarks"] = ["Voltaic Mark"]
    assert _fresh_site_evaluation(rec, "current")
    del rec["variants"]["hardcore"]["mechanicEvidence"]
    assert not _fresh_site_evaluation(rec, "current")


@pytest.mark.parametrize("name", ["Freezing Mark", "Voltaic Mark"])
@pytest.mark.parametrize("rate,allow", [(0, False), (6.9, False), (8, True), (12, True)])
def test_post_activation_buff_is_earned_separately_from_ground(snipe, boss_stays, name, rate, allow):
    util = [mark_group(name)]
    main, groups = setup(name, rate if name == "Freezing Mark" else 0,
                         electrocuteBuildupAvg=rate / 1.14 if name == "Voltaic Mark" else 0)
    suspended = suspend_mark_buffs(util)
    assert suspended and not suspended[0]["enableGlobal1"]
    cfg, freeze = witness_earned_config({}, snipe, [], util, main, groups)
    ev = EvaluationResult.from_raw({"ok": True})
    ev.stats, ev.group_witnesses = main, groups
    restore_earned_mark_buffs(suspended, freeze, ev, False)
    assert suspended[0]["enableGlobal1"] is allow
    assert activated(util, main, groups, freeze) == (rate >= 12) and "conditionEnemyShocked" not in cfg


def test_three_dragons_emergent_combo_requires_live_output():
    gear = [{"name": "The Three Dragons", "rarity": "UNIQUE", "slot": "Helmet",
             "mods": ["Cold Damage from Hits Contributes to Flammability and Ignite Magnitudes"]}]
    evidence = {"coldCanIgnite": True, "coldDps": 10000, "igniteDps": 599892, "consumesFreeze": True}
    variant = {"mechanicEvidence": evidence, "pobCode": "code", "skillGroups": [
        {"gems": [{"n": "Snipe"}, {"n": "Cold Attunement"}]},
        {"gems": [{"n": "Freezing Mark"}, {"n": "Charged Mark"}]},
    ]}
    combo, = explain_mechanics(variant, gear, "Snipe")
    assert combo["pieces"] == ["Snipe", "The Three Dragons", "Cold Attunement"]
    assert combo["metric"] == "599,892 Ignite DPS" and "Shock is excluded" in combo["note"]
    assert "dps_lift" not in combo and "synergy_ratio" not in combo
    assert not explain_mechanics(variant, [], "Snipe")
    for override in ({"igniteDps": 0}, {"coldDps": 0}, {"coldCanIgnite": False}, {"disabledSlots": ["Helmet"]}):
        assert not explain_mechanics(dict(variant, mechanicEvidence=evidence | override), gear, "Snipe")


def test_plaguefinger_uses_poison_component_only():
    gear = [{"name": "Plaguefinger", "rarity": "UNIQUE", "slot": "Gloves",
             "mods": ["All Damage from Hits Contributes to Poison Magnitude"]}]
    for poison in (0, 13000):
        code = encode_pob_code(f'<PathOfBuilding><Build><PlayerStat stat="PoisonDPS" value="{poison}"/>'
                               '<PlayerStat stat="WithPoisonDPS" value="500000"/></Build></PathOfBuilding>')
        variant = {"mechanicEvidence": {"shock": False}, "pobCode": code, "skillGroups": [{"gems": [{"n": "Comet"}]}]}
        combos = explain_mechanics(variant, gear, "Comet")
        assert [c["metric"] for c in combos] == (["13,000 Poison DPS"] if poison else [])


def test_variant_uses_own_gear_and_keeps_unearned_sockets_as_utility():
    variant = {
        "pobCode": "code", "gearSlots": [],
        "mechanicEvidence": {"freeze": False, "coldCanIgnite": True, "coldDps": 5, "igniteDps": 5},
        "skillGroups": [
            {"role": "main", "gems": [{"n": "Snipe"}]},
            {"role": "combo", "gems": [{"n": "Escape Shot"}]},
            {"role": "mark", "gems": [{"n": "Freezing Mark"}]},
        ],
    }
    mask = {"name": "The Three Dragons", "rarity": "UNIQUE", "slot": "Helmet",
            "mods": ["Cold Damage from Hits Contributes to Flammability and Ignite Magnitudes"]}
    apply_variant_mechanics(variant, [mask], "Snipe", "Escape Shot", "freeze")
    assert "mechanicCombos" not in variant and not variant["comboPartner"]
    assert variant["skillGroups"][1]["role"] == "utility"
    assert all(not g["bossSetup"] for g in variant["skillGroups"][1:])


def test_published_combos_match_exported_damage_and_conditions():
    """Audit the shipped catalog without starting a worker or retraining anything."""
    data = Path(__file__).resolve().parents[1] / "site" / "data"
    if not (data / "builds_index.json").is_file():
        pytest.skip("Requires a local export-site catalogue")
    builds = json.loads((data / "builds_index.json").read_bytes())["builds"]
    for bid, build in builds.items():
        summaries = build.get("variantsSummary", {})
        export = json.loads((data / "exports" / f"{bid}.json").read_bytes())
        assert build.get("mechanicCombos") == export.get("mechanicCombos") == summaries["softcore"].get("mechanicCombos")
        for key, summary in summaries.items():
            v = export["variants"][key]
            assert (v["dps"], v["pobDps"]) == (summary["dps"], summary["pobDps"]), (bid, key)
            assert v.get("mechanicCombos") == summary.get("mechanicCombos"), (bid, key)
            root = ET.fromstring(decode_pob_code(v["pobCode"]))
            cfg = {i.get("name") for i in root.findall(".//Config//Input") if i.get("boolean") == "true"}
            choice = v.get("markSearch")
            if choice:
                assert choice["dps"] == v["dps"], (bid, key)
                assert any(choice == {**t, "trials": choice["trials"]} for t in choice["trials"])
                names = {skill[0].get("nameSpec") for skill in root.findall("./Skills/SkillSet/Skill") if len(skill)}
                for name in (choice["mark"], choice["herald"]):
                    if name:
                        assert name in names, (bid, key, name)
                if build["oneButton"]:
                    assert not any(t["mark"] for t in choice["trials"]), (bid, key)
                if "groundPct" in choice:
                    assert ("conditionEnemyShocked" in cfg) == (choice["groundPct"] >= 70), (bid, key)
            for group in v.get("skillGroups", []):
                if not group.get("gems") or group.get("bossSetup") is not False:
                    continue
                name = group["gems"][0]["n"]
                if name in {"Freezing Mark", "Voltaic Mark"}:
                    gem = root.find(f".//Gem[@nameSpec='{name}']")
                    assert gem is not None and gem.get("enableGlobal1") == "false", (bid, key, name)
            stats = {s.get("stat"): s.get("value") for s in root.findall("./Build/PlayerStat")}
            for combo in v.get("mechanicCombos", []):
                assert "synergy_ratio" not in combo and "dps_lift" not in combo
                if combo.get("scope") == "mapping":
                    assert "Herald of Thunder" in combo["pieces"] and combo["steps"]
                    assert "kill" in combo["metric"].lower()
                    continue
                if "Charged Mark" in combo["pieces"]:
                    assert "conditionEnemyShocked" in cfg and combo["steps"], (bid, key)
                elif combo["label"] == "Freeze → Payoff":
                    assert "conditionEnemyFrozen" in cfg, (bid, key)
                else:
                    dot = "Poison" if "Plaguefinger" in combo["pieces"] else "Ignite"
                    amount = round(float(stats[dot + "DPS"]))
                    assert combo["metric"] == f"{amount:,} {dot} DPS", (bid, key)
                if "sustained Shock is excluded" in combo.get("note", ""):
                    assert "conditionEnemyShocked" not in cfg, (bid, key)
