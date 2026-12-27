"""Regression checks for the Conquerors trade ladder comparison."""

import csv
import random
from dataclasses import replace

import pytest

from poe2_engine import audit
from poe2_engine.config import PROJECT_ROOT
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import _weapon_type_for_skill, synthesize_gear_plan
from poe2_engine.optimizer import (
    _SECONDARY_FREEZE_ENABLERS,
    _compute_main_skill_count,
    _has_unblocked_ailment_enabler,
    _pick_utility_skill_groups,
    enumerate_archetypes,
    is_viable_main_skill,
)
from poe2_engine.site_exporter import _weapon_matches_gem
from poe2_engine.pob_runtime import BuildStats, EvaluationResult
from poe2_engine.synergy import candidate_clear_skills
from poe2_engine.trainer import MAPElitesArchive, TournamentController
from poe2_engine.verifier import verify_build_spec, witness_earned_config


@pytest.fixture(scope="module")
def data():
    return load_game_data()


def test_starters_cover_ranked_pairs_without_bypassing_filters(data):
    with (PROJECT_ROOT / "docs/research/ninja-top20.csv").open(encoding="utf-8") as file:
        rows = [r for r in csv.DictReader(file) if r["rank"]]
    assert len(rows) == 25
    expected = {(r["ascendancy"], r["main_skill"]) for r in rows}
    for broad in (True, False):
        pairs = [(a.name, g.name) for _, a, g in enumerate_archetypes(data, all_skills=broad)]
        for pair in expected:
            if pair[1] == "Shrapnel Trap" and not is_viable_main_skill(data.find_gem(pair[1])):
                continue  # Official has no Preview trap weapon metadata.
            assert pairs.count(pair) == 1, pair
    filtered = enumerate_archetypes(data, ascendancy_filter="Infiltrator", skill_filter="Gas Arrow")
    assert [(a.name, g.name) for _, a, g in filtered] == [("Infiltrator", "Gas Arrow")]
    assert all("spell" in g.tags for _, _, g in enumerate_archetypes(data, tag_filter="spell"))
    assert _compute_main_skill_count(data.find_gem("Ravenous Swarm"), [], 350) == 1


def test_tournament_screens_untried_cross_class_build_once(tmp_path):
    archive = MAPElitesArchive(tmp_path / "empty.json")
    keys = [f"{i}::Gas Arrow" for i in range(5)] + ["Infiltrator::Gas Arrow"]
    ctrl = TournamentController(archive, keys, 500, 20, "endgame")
    archive.arm_pulls[keys[0]] = 1
    assert ctrl.select_wave(1, 1, random.Random(1))[0] == [keys[-1]]
    archive.arm_pulls[keys[-1]] = 1
    assert keys[-1] not in ctrl.select_wave(2, 1, random.Random(1))[0]


def test_trap_base_and_clear_skills(data):
    shrapnel = data.find_gem("Shrapnel Trap")
    assert not is_viable_main_skill(replace(shrapnel, weapon_types=["Dagger"]))
    assert not _weapon_matches_gem("Trap", ["Dagger"])
    assert _weapon_matches_gem("TrapTool", ["Trap"])
    if "Trap" not in shrapnel.weapon_types:
        pytest.skip("Preview trap metadata required")
    assert is_viable_main_skill(shrapnel)
    for name in ("Shrapnel Trap", "Cluster Trap", "Freezing Trap"):
        gem = data.find_gem(name)
        assert _weapon_type_for_skill(gem, data) == "Trap"
        assert "Dagger" not in gem.weapon_types
        assert all("Trap" in g.weapon_types for g in candidate_clear_skills(gem, data))


def test_freezing_mark_does_not_replace_an_ice_shot_primer():
    groups = [{"gems": [{"name": "Freezing Mark"}]}, {"gems": [{"name": "Snipe"}]}]
    assert not _has_unblocked_ailment_enabler(groups, _SECONDARY_FREEZE_ENABLERS)
    groups.append({"gems": [{"name": "Ice Shot"}, {"name": "Elemental Focus"}]})
    assert not _has_unblocked_ailment_enabler(groups, _SECONDARY_FREEZE_ENABLERS)
    groups[-1]["gems"].pop()
    assert _has_unblocked_ailment_enabler(groups, _SECONDARY_FREEZE_ENABLERS)


def test_charged_mark_does_not_guarantee_shocked_ground(data):
    groups = [{"gems": [{"name": "Bloodhound's Mark"}, {"name": "Charged Mark"}]}]
    for chance, expected in ((0, False), (50, True)):
        stats = BuildStats.from_dict({"shockChance": chance, "speed": 3})
        cfg, _ = witness_earned_config(
            {}, data.find_gem("Eviscerate"), [], groups, stats, game_data=data
        )
        assert bool(cfg.get("conditionEnemyShocked")) == expected


def test_sustained_deflect_consumes_only_a_witnessed_opening_guarantee(data):
    for conditional in (False, True):
        stats = BuildStats.from_dict({"conditionalDeflect": conditional, "deflectChance": 100})
        cfg, _ = witness_earned_config(
            {"ascDeflectedRecently": not conditional}, data.find_gem("Ice Shot"), [], [], stats, game_data=data
        )
        assert bool(cfg.get("ascDeflectedRecently")) == conditional


def test_rejected_snipe_is_not_automatically_reinserted(data):
    groups = _pick_utility_skill_groups(data, data.find_gem("Ice Shot"), allow_auto_combo=False)
    assert all(g["name"] != "Snipe" for group in groups for g in group["gems"])


@pytest.mark.parametrize("weapon", ["One Hand Sword", "Two Hand Sword"])
def test_eviscerate_shield_allows_parry(data, weapon):
    gear = synthesize_gear_plan(
        data, data.find_gem("Eviscerate"), tier_name="endgame", char_level=95,
        economy=EconomySnapshot("Standard", 0), max_divines=150, ascendancy_name="Master at Arms",
        weapon_type_override=weapon, giants_blood_shield=weapon == "Two Hand Sword",
        defense_profile_override="life_armour",
    )
    shield = next(it["raw"] for it in gear.items if it["slot"] == "Weapon 2")
    assert "Grants Skill: Parry" in shield
    assert "Grants Skill: Raise Shield" not in shield


@pytest.mark.parametrize("profile, expected", [("hit_crit", 3), ("poison", 2)])
def test_gas_arrow_recomputes_explosion_when_detonator_is_removed(data, profile, expected):
    observed = []

    class Recorder:
        def evaluate_spec(self, spec):
            observed.append(spec["skills"][0]["gems"][0].get("statSet"))
            return EvaluationResult.from_raw({
                "ok": True, "stats": {"speed": 2, "effectiveDPS": 200},
                "groupWitnesses": [
                    {"gemName": "Gas Arrow", "weaponSet": 1, "duration": 4},
                    {"gemName": "Detonating Arrow", "index": 2, "weaponSet": 1, "averageDamage": 10,
                     "speed": 2, "maxStages": 5, "channelTime": 0.5},
                ],
            })

    from poe2_engine.research_search import experiment

    spec = {"offenseProfile": profile, "skills": [
        {"gems": [{"name": "Gas Arrow"}]},
        {"label": "Combo (Detonating Arrow)", "gems": [{"name": "Detonating Arrow"}]},
    ]}
    # Official mode gates `gas_cloud_detonation`, so Gas Arrow stays on its cloud statSet=2.
    off_res = verify_build_spec(Recorder(), data, spec, data.find_gem("Gas Arrow"), run_partner_ablation=True)
    assert observed[1] == 2 and off_res.detonation_cycle is None

    observed.clear()
    with experiment({"gas_cloud_detonation"}):
        result = verify_build_spec(Recorder(), data, spec, data.find_gem("Gas Arrow"), run_partner_ablation=True)
        if expected == 3:
            assert observed[1:3] == [2, 3]  # Measure cloud lifetime before crediting the explosion.
            assert result.detonation_cycle.speed == pytest.approx(1 / 3)
        else:
            assert observed[1] == expected and result.detonation_cycle is None
        assert observed[-1] == 2  # Without the detonator only the cloud remains.
        for field in (spec, spec["skills"][1], spec["skills"][1]["gems"][0]):
            observed.clear()
            key = "one_button" if field is spec else "enabled"
            field[key] = field is spec
            verify_build_spec(Recorder(), data, spec, data.find_gem("Gas Arrow"), run_partner_ablation=True)
            assert observed[1] == 2
            if key == "enabled":
                assert len(observed) == 2  # A disabled partner needs no ablation.
            del field[key]


def test_eviscerate_cannot_generate_its_initial_charge_from_its_own_hits(data, monkeypatch):
    from poe2_engine import official_credit
    from poe2_engine.pob_runtime import GroupWitness

    class Worker:
        def evaluate_spec(self, spec):
            enabled_names = {
                g["name"]
                for grp in spec.get("skills", [])
                if grp.get("enabled", True)
                for g in grp.get("gems", [])
                if g.get("enabled", True)
            }
            witnesses = []
            if "Greentusk Pair" in enabled_names:
                witnesses.append(
                    GroupWitness(
                        index=3, label="Refill", gem_name="Engage",
                        speed=2.0, hit_chance=100.0,
                        frenzy_on_parried_consumption=3,
                        applies_parried_on_hit=True,
                        counts_as_consuming_parried=True,
                    )
                )
            return EvaluationResult.from_raw({
                "ok": True,
                "stats": {
                    "canParry": True, "critChance": 90, "speed": 10,
                    "frenzyCapacity": 3, "removableFrenzy": 3,
                },
            }) if not witnesses else EvaluationResult(
                ok=True, character_level=90, class_name="", ascendancy_name="",
                main_skill_name="Eviscerate", used_passives=0, used_ascendancy=0,
                stats=EvaluationResult.from_raw({
                    "ok": True,
                    "stats": {
                        "canParry": True, "critChance": 90, "speed": 10,
                        "frenzyCapacity": 3, "removableFrenzy": 3,
                    },
                }).stats,
                group_witnesses=witnesses,
            )

    spec = {"skills": [{"gems": [{"name": "Eviscerate"}]}, {"gems": [{"name": "Sniper's Mark"}]}]}
    gem = data.find_gem("Eviscerate")
    report = verify_build_spec(Worker(), data, spec, gem)
    assert "eviscerate_without_frenzy_source" in report.hard_violations
    # Buckler-Parry (Engage) alone is unverified officially (eviscerate_frenzy_supply),
    # and passes when explicitly allowed or with a witnessed independent Greentusk-pair refill.
    spec["skills"].append({"gems": [{"name": "Engage"}]})
    assert "eviscerate_without_frenzy_source" in verify_build_spec(Worker(), data, spec, gem).hard_violations
    orig_allowed = official_credit.allowed
    monkeypatch.setattr(official_credit, "allowed", lambda r, *a, **kw: True if r == "eviscerate_frenzy_supply" else orig_allowed(r, *a, **kw))
    assert verify_build_spec(Worker(), data, spec, gem).valid
    monkeypatch.setattr(official_credit, "allowed", orig_allowed)
    spec["skills"].append({"gems": [{"name": "Greentusk Pair"}]})
    assert verify_build_spec(Worker(), data, spec, gem).valid
    spec["skills"][-1]["gems"][0]["enabled"] = False
    assert not verify_build_spec(Worker(), data, spec, gem).valid


def test_reference_audit_flags_consumed_parry_and_ignores_inert_companion(monkeypatch, tmp_path):
    config = {"companionInPresence": True, "parryActive": True, "useFrenzyCharges": True}

    class Worker:
        def inspect_xml(self, xml):
            return {
                "ok": True, "mainSkillName": "Eviscerate", "stats": {"canParry": True},
                "inspection": {
                    "configInputs": config,
                    "socketGroups": [{"gems": [{"name": "Engage"}]}],
                },
            }

        def close(self):
            pass

    monkeypatch.setattr(audit, "PoBWorker", Worker)
    xml = "<PathOfBuilding2></PathOfBuilding2>"
    # Officially, Buckler Parry (Engage) is NOT an earned Frenzy source for Eviscerate -> both parryActive & useFrenzyCharges flag!
    assert set(audit.audit_reference_pob(xml, cache_dir=tmp_path).potential_padding_flags) == {"parryActive", "useFrenzyCharges"}
    config["parryActive"] = False
    assert audit.audit_reference_pob(xml, cache_dir=tmp_path).potential_padding_flags == ["useFrenzyCharges"]
