from contextlib import closing

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.offering import missing_offering_targets
from poe2_engine.optimizer import (
    _pick_spirit_gems, _pick_utility_skill_groups, _solve_exact_minion_count, infer_earned_config,
)
from poe2_engine.pob_runtime import BuildStats, PoBWorker
from poe2_engine.trainer import solve_companion_minion_army_count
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
        assert {"Minion Mastery", "Heavy Swing", "Rage III"} <= pool(name)
        # Patch 1.0.1 made the swarm undamagable (PoB2 skill type 214), and Feeding Frenzy excludes such minions.
        undamagable = 214 in data.find_gem(name).skill_types
        assert ("Feeding Frenzy II" in pool(name)) is not undamagable
        assert name == "Ravenous Swarm" or not undamagable
    assert "Brutality II" in pool("Ravenous Swarm")
    caster = pool("Skeletal Storm Mage")
    assert {"Rapid Casting II", "Feeding Frenzy II"} <= caster
    assert "Rage III" not in caster
    for name in ("Pain Offering", "Grim Feast"):
        assert not pool(name) & {"Feeding Frenzy II", "Minion Mastery", "Rage III", "Brutality II"}


def test_cast_set_needs_enough_enabled_skeletons(data):
    army = {"gems": [{"name": "Skeletal Warrior", "count": 4}], "set2": False}
    offering = {"gems": [{"name": "Pain Offering"}, {"name": "Danse Macabre"}]}
    groups = [{"gems": [{"name": "Ravenous Swarm"}]}, army, offering]
    assert not missing_offering_targets(data, groups)
    assert not classify_weapon_set2_candidates(groups, data)["group_indices"]
    offering["set1"] = False
    assert missing_offering_targets(data, groups) == {2: (0, 4)}
    army["set2"] = True
    army["gems"][0]["count"] = 2
    assert missing_offering_targets(data, groups) == {2: (2, 4)}
    offering["gems"][1]["enabled"] = False
    assert not missing_offering_targets(data, groups)
    army["enabled"] = False
    assert missing_offering_targets(data, groups) == {2: (0, 2)}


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
    monkeypatch.setattr(gem, "stat_sets", [{"freeInitialMinions": 4}])
    items = [{"slot": "Weapon 1 Set 3", "raw": "Grants Skill: Level 20 Skeletal Warrior Minion"}]
    offering = {"gems": [{"name": "Pain Offering"}, {"name": "Danse Macabre"}]}
    groups = [offering, {"gems": [{"name": "Unknown"}]}]
    assert missing_offering_targets(data, groups, 1, items) == {0: (0, 4)}
    assert not missing_offering_targets(data, groups, 3, items)
    groups.append({"grantSlot": "Weapon 1 Set 3", "gems": [{"name": "Skeletal Warrior Minion", "count": 1}]})
    assert missing_offering_targets(data, groups, 3, items) == {0: (1, 4)}
    assert missing_offering_targets(data, groups, 2, items) == {0: (0, 4)}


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


def test_one_actor_ramp_and_independent_player_rage(data):
    from dataclasses import replace
    from poe2_engine.minion_rage import minion_contact, minion_ramp_stacks

    gem = data.find_gem("Ravenous Swarm")
    stats = BuildStats.from_dict({
        "minionRageOnHit": 5, "minionMaximumRage": 30, "minionInherentRageLossDelay": 4,
        "minionInherentRageLoss": 5, "minionHitChance": 100, "minionSpeed": 4, "minionHitDPS": 10,
        "activeMinionLimit": 5, "skillCooldown": 0.5,
    })
    trace = minion_contact(gem, stats)
    assert trace.time_to_cap == pytest.approx(2.75)  # 11th attack, excluding first spawn
    assert minion_ramp_stacks(gem, stats) == 13  # 0, 5, 5, ... 25, 25
    assert minion_ramp_stacks(gem, replace(stats, active_minion_limit=1)) == 13
    assert minion_contact(gem, stats, seconds=60, active_window=3, gap=10).mean < trace.mean
    for changes in (dict(minion_hit_chance=0), dict(minion_rage_cost=1), dict(minion_summon_duration=5),
                    dict(minion_rage_on_hit=0, rage_on_hit=5), dict(spirit_unreserved=-1)):
        assert minion_ramp_stacks(gem, replace(stats, **changes)) == 0
    base = {"multiplierRage": 30, "multiplierMinionRage": 30}
    for cfg in (infer_earned_config(base, gem, [], [], stats),
                witness_earned_config(base, gem, [], [], stats, game_data=data)[0]):
        assert cfg["multiplierMinionRage"] == 13
        assert not cfg.get("multiplierRage")


def test_native_rage_belongs_only_to_the_supported_minion(data):
    from contextlib import closing
    from poe2_engine.minion_rage import minion_ramp_stacks
    from poe2_engine.pob_runtime import PoBWorker

    gem = data.find_gem("Ravenous Swarm")
    with closing(PoBWorker()) as worker:
        def evaluate(stacks, linked=True):
            gems = [dict(name=gem.name, level=20)]
            if linked:
                gems.append(dict(name="Rage III", level=1))
            ev = worker.evaluate_spec(dict(
                classId=2, ascendancyId=0, level=90, nodes=[], items=[], skills=[dict(gems=gems)],
                activeWeaponSet=1, mainSocketGroup=1,
                config=dict(customMods="+500 to Spirit", multiplierMinionRage=stacks),
            ))
            assert ev.ok, ev.error
            return ev.stats

        cold = evaluate(0)
        assert cold.minion_rage_on_hit == 5 and not cold.rage_on_hit
        ramp = minion_ramp_stacks(gem, cold)
        assert 0 < ramp < cold.minion_maximum_rage
        warm, full = evaluate(ramp), evaluate(30)
        assert warm.minion_rage == ramp and not warm.current_rage
        assert cold.effective_dps < warm.effective_dps < full.effective_dps
        assert cold.minion_speed == warm.minion_speed > full.minion_speed
        unlinked = evaluate(30, linked=False)
        assert not unlinked.minion_rage_on_hit and not unlinked.minion_rage


@pytest.mark.parametrize("provider", ["Corrosion", "Armour Demolisher II"])
def test_branch_baseline_and_conditional_socket_exchange(data, monkeypatch, provider):
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.gear import GearPlan
    from poe2_engine.optimizer import optimize_support_gems
    from poe2_engine.pob_runtime import EvaluationResult

    gains = {"Brutality II": 40, "Feeding Frenzy II": 30, provider: 10}

    class Worker:
        def witness_groups(self):
            return []

        def score_supports(self, **kwargs):
            return {"scores": {name: {"name": name, "dps": 100 + gain} for name, gain in gains.items()}}

        def evaluate_spec(self, spec):
            return self.evaluate_skills_fast(spec["skills"], 1, spec["config"])

        def evaluate_skills_fast(self, skills, index, config):
            names = {g["name"] for g in skills[index - 1]["gems"][1:]}
            dps = 100 + sum(gains.get(name, 0) for name in names)
            if provider in names and "Feeding Frenzy II" in names:
                dps += 80
            return EvaluationResult.from_raw({"ok": True, "stats": {
                "effectiveDPS": dps,
                "minionArmourBreak": 1 if "Armour Demolisher II" in names else 0,
            }})

    pool = [data.support_gems_by_name[n] for n in gains]
    monkeypatch.setattr(data, "get_compatible_supports", lambda *a, **k: pool)
    c = next(c for c in data.classes.values() if c.name == "Witch")
    logs = []
    links, result = optimize_support_gems(
        Worker(), data, c, c.ascendancies[0], 95, data.find_gem("Ravenous Swarm"), [],
        GearPlan([], 1, "Sceptre", "es_hybrid", "minion_spirit"), [], {}, BUDGET_TIERS["endgame"],
        2, screen_log=logs,
    )
    assert {s.name for s in links} == {"Feeding Frenzy II", provider}
    assert result.stats.effective_dps == 220
    stack = logs[0]["stack"]
    if provider == "Corrosion":
        assert next(row for row in stack if row["branch"] == "alternative")["before"] == 100
    else:
        wins = [row for row in stack if row["branch"] == "exchange" and row["status"] == "accepted"]
        assert wins[0]["before"] == 170 and wins[0]["replacing"] == "Brutality II"


def test_ravenous_swarm_spends_the_free_spirit_on_an_army(data):
    def army(name):
        gem = data.find_gem(name)
        spirit = _pick_spirit_gems(data, gem, max_spirit=190, defense_profile="es_hybrid", weapon_type="Sceptre")
        return [g for g in _pick_utility_skill_groups(data, gem, 20, 20, max_spirit=190, spirit_gems=spirit, weapon_type="Sceptre")
                if g["label"].startswith("Minion Army (")]

    assert [g["includeInFullDPS"] for g in army("Ravenous Swarm")] == [True]
    assert not army("Skeletal Reaver") and not army("Tamed Companion"), "they need the Spirit themselves"

    groups = [{"gems": [{"name": "Ravenous Swarm", "level": 20, "quality": 0}], "includeInFullDPS": True}, *army("Ravenous Swarm")]
    amulet = {"slot": "Amulet", "raw": "Rarity: RARE\nTest\nJade Amulet\nImplicits: 0\n+200 to Spirit"}
    spec = dict(classId=1, ascendancyId=0, level=90, nodes=[], items=[amulet], config={}, mainSocketGroup=1, skills=groups)
    with closing(PoBWorker()) as worker:
        alone = worker.evaluate_spec({**spec, "skills": groups[:1]}).stats
        assert _solve_exact_minion_count(worker, spec) == 1, "all swarms share one reservation"
        count, ev = solve_companion_minion_army_count(worker, spec)
    each = (alone.spirit_unreserved - ev.stats.spirit_unreserved) / count
    assert count > 1 and 0 <= ev.stats.spirit_unreserved < each
    assert ev.stats.effective_dps > 1.2 * alone.effective_dps


def test_blade_of_night_gets_no_eclipse_without_a_way_into_stealth(data):
    groups = _pick_utility_skill_groups(data, data.find_gem("Blade of Night"), 20, 20, weapon_type="Dagger")
    assert groups and not [g for g in groups if g["gems"][0]["name"] == "Eclipse"]
