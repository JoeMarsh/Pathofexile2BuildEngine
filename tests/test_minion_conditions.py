import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.offering import missing_offering_targets
from poe2_engine.optimizer import infer_earned_config
from poe2_engine.pob_runtime import BuildStats
from poe2_engine.tree_optimizer import classify_weapon_set2_candidates
from poe2_engine.verifier import witness_earned_config


@pytest.fixture(scope="module")
def data():
    return load_game_data(auto_extract=False)


def test_child_skill_types_drive_minion_support_pool(data):
    def pool(name):
        return {s.name for s in data.get_compatible_supports(
            data.find_gem(name), limit=999, allow_lineage=True, offense_profile="minion_spirit",
        )}

    for name in ("Ravenous Swarm", "Raging Spirits", "Skeletal Warrior"):
        assert {"Feeding Frenzy II", "Minion Mastery", "Heavy Swing", "Rage III"} <= pool(name)
    assert "Brutality II" in pool("Ravenous Swarm")
    caster = pool("Skeletal Storm Mage")
    assert {"Rapid Casting II", "Feeding Frenzy II"} <= caster
    assert "Rage III" not in caster
    for name in ("Pain Offering", "Grim Feast"):
        assert not pool(name) & {"Feeding Frenzy II", "Minion Mastery", "Rage III", "Brutality II"}


def test_cast_set_needs_enough_enabled_skeletons(data):
    army = {"gems": [{"name": "Skeletal Warrior", "count": 2}], "set2": False}
    offering = {"gems": [{"name": "Pain Offering"}, {"name": "Danse Macabre"}]}
    groups = [{"gems": [{"name": "Ravenous Swarm"}]}, army, offering]
    assert not missing_offering_targets(data, groups)
    assert not classify_weapon_set2_candidates(groups, data)["group_indices"]
    offering["set1"] = False
    assert missing_offering_targets(data, groups) == {2: (0, 2)}
    army["set2"] = True
    army["gems"][0]["count"] = 1
    assert missing_offering_targets(data, groups) == {2: (1, 2)}
    offering["gems"][1]["enabled"] = False
    assert not missing_offering_targets(data, groups)
    army["enabled"] = False
    assert missing_offering_targets(data, groups) == {2: (0, 1)}


@pytest.mark.parametrize("name,earned", [("Ravenous Swarm", False), ("Armour Breaker", True)])
def test_player_break_flag_is_not_a_minion_break_witness(data, name, earned):
    gem = data.find_gem(name)
    stats = BuildStats.from_dict({"canArmourBreak": True})
    for cfg in (
        infer_earned_config({}, gem, [], [], stats),
        witness_earned_config({}, gem, [], [], stats, game_data=data)[0],
    ):
        assert bool(cfg.get("conditionEnemyArmourBroken")) == earned


def test_skeleton_grants_are_weapon_bound_and_not_double_counted(data, monkeypatch):
    gem = data.find_gem("Skeletal Warrior")
    monkeypatch.setattr(gem, "stat_sets", [{"freeInitialMinions": 2}])
    items = [{"slot": "Weapon 1 Set 3", "raw": "Grants Skill: Level 20 Skeletal Warrior Minion"}]
    offering = {"gems": [{"name": "Pain Offering"}, {"name": "Danse Macabre"}]}
    groups = [offering, {"gems": [{"name": "Unknown"}]}]
    assert missing_offering_targets(data, groups, 1, items) == {0: (0, 2)}
    assert not missing_offering_targets(data, groups, 3, items)
    groups.append({"grantSlot": "Weapon 1 Set 3", "gems": [{"name": "Skeletal Warrior Minion", "count": 1}]})
    assert missing_offering_targets(data, groups, 3, items) == {0: (1, 2)}
    assert missing_offering_targets(data, groups, 2, items) == {0: (0, 2)}


@pytest.mark.parametrize("amount,earned", [(0, False), (500, False), (850, True)])
def test_minion_must_cross_armour_threshold_and_sustain_break(data, amount, earned):
    gem = data.find_gem("Ravenous Swarm")
    stats = BuildStats.from_dict({
        "minionArmourBreak": amount, "minionEnemyArmour": 8063, "minionHitChance": 100,
        "minionSpeed": 2.2, "minionHitDPS": 10119, "minionBreakDuration": 15,
        "activeMinionLimit": 6, "skillCooldown": 0.429, "canArmourBreak": amount == 0,
    })
    for cfg in (
        infer_earned_config({}, gem, [], [], stats),
        witness_earned_config({}, gem, [], [], stats, game_data=data)[0],
    ):
        assert bool(cfg.get("conditionEnemyArmourBroken")) == earned


@pytest.mark.parametrize("incoming", [True, False])
def test_each_support_earns_its_own_minion_break(data, monkeypatch, incoming):
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.gear import GearPlan
    from poe2_engine.optimizer import optimize_support_gems
    from poe2_engine.pob_runtime import EvaluationResult

    class ScreenWorker:
        def witness_groups(self):
            return []

        def score_supports(self, **kwargs):
            return {"scores": {
                "provider": {"name": "Armour Demolisher II", "dps": 100, "minionArmourBreak": 850},
                "consumer": {"name": "Exploit Weakness", "dps": 100},
            }}

        def evaluate_spec(self, spec):
            return self.evaluate_skills_fast(spec["skills"], 1, spec["config"])

        def evaluate_skills_fast(self, skills, index, config):
            if config is not None:
                self.config = config
            names = [g["name"] for g in skills[index - 1]["gems"]]
            amount = 850 if "Armour Demolisher II" in names else 0 if "Exploit Weakness" in names else 500
            dps = 140 if not amount else 115
            return EvaluationResult.from_raw({"ok": True, "stats": {
                "effectiveDPS": dps if self.config.get("conditionEnemyArmourBroken") else 100,
                "minionArmourBreak": amount, "minionEnemyArmour": 8063, "minionHitChance": 100,
                "minionSpeed": 2.2, "minionHitDPS": 100, "minionBreakDuration": 15,
                "activeMinionLimit": 6, "skillCooldown": 0.429,
            }})

    pool = [data.support_gems_by_name[n] for n in ("Armour Demolisher II", "Exploit Weakness")]
    monkeypatch.setattr(data, "get_compatible_supports", lambda *a, **k: pool)
    config = {"conditionEnemyArmourBroken": incoming}
    c = next(c for c in data.classes.values() if c.name == "Witch")
    links, result = optimize_support_gems(
        ScreenWorker(), data, c, c.ascendancies[0], 95, data.find_gem("Ravenous Swarm"), [],
        GearPlan([], 1, "Sceptre", "es_hybrid", "minion_spirit"), [], {}, BUDGET_TIERS["endgame"],
        1, config=config, preferred_supports={"Exploit Weakness"},
    )
    assert config == {"conditionEnemyArmourBroken": incoming}
    assert [s.name for s in links] == ["Armour Demolisher II"]
    assert result.stats.effective_dps == 115
