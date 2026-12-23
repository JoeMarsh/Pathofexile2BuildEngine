"""A skill that a unique grants can be the main damage skill only with that unique, at its level and with its sockets."""

from dataclasses import asdict

import pytest

from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.granted_synergies import granted_support_sockets, item_skill_grant, item_skill_source
from poe2_engine.optimizer import _build_spec_dict, enumerate_archetypes
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.research_search import experiment
from poe2_engine.trainer import _apply_saved_uniques, _resolve_blueprint_uniques, _run_loadout
from poe2_engine.uniques import _locked_unique_slots, format_unique_for_pob
from poe2_engine.verifier import verify_build_spec

SKILL, SWORD = "Tear Through Reality", "Benevolence"


@pytest.fixture(autouse=True)
def open_rule():
    with experiment({"item_granted_main_skill"}):
        yield


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.fixture(scope="module")
def economy():
    return EconomySnapshot(league="Test", fetched_at=0.0, unique_prices_divine={SWORD: 3.0})


@pytest.fixture(scope="module")
def worker():
    instance = PoBWorker()
    yield instance
    instance.close()


@pytest.fixture(scope="module")
def acolyte(gd):
    return next((cls, asc) for cls in gd.classes.values() for asc in cls.ascendancies if asc.name == "Acolyte of Chayula")


def rare_gear(gd, economy, budget="endgame"):
    return synthesize_gear_plan(
        gd, gd.gems_by_name[SKILL], tier_name=budget, char_level=95, economy=economy, max_divines=100.0,
        ascendancy_name="Acolyte of Chayula", weapon_type_override="One Hand Sword")


def with_sword(gd, economy, budget="endgame"):
    uniques, price, _ = _resolve_blueprint_uniques(gd, economy, [SWORD])
    assert price == 3.0
    return _apply_saved_uniques(gd, rare_gear(gd, economy, budget), uniques, main_skill=SKILL, tier_name=budget)


def spec(gd, acolyte, gear):
    gem = gd.gems_by_name[SKILL]
    supports = [s for s in gd.get_compatible_supports(gem, limit=40) if "Mastery" not in s.name][:5]
    return _build_spec_dict(*acolyte, 95, gem, supports, [], gear, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)


def test_skill_needs_its_unique(gd, economy, acolyte, worker):
    gem = gd.gems_by_name[SKILL]
    built = spec(gd, acolyte, with_sword(gd, economy))
    group = built["skills"][0]
    assert group["grantSlot"] == "Weapon 1" and group["enabled"]
    assert (group["gems"][0]["level"], group["gems"][0]["quality"]) == (19, 0)
    assert len(group["gems"]) - 1 <= 4
    assert not any("main_skill_without" in v or "granted_skill_sockets" in v
                   for v in verify_build_spec(worker, gd, built, gem, tier=BUDGET_TIERS["endgame"]).hard_violations)
    # The same spec with a rare sword, for example after a later gear step, is refused.
    rare = next(i for i in rare_gear(gd, economy).items if i["slot"] == "Weapon 1")
    swapped = {**built, "items": [rare if i["slot"] == "Weapon 1" else i for i in built["items"]]}
    report = verify_build_spec(worker, gd, swapped, gem, tier=BUDGET_TIERS["endgame"])
    assert not report.valid and f"main_skill_without_its_item:{SKILL}" in report.hard_violations
    assert not spec(gd, acolyte, rare_gear(gd, economy))["skills"][0]["enabled"]


def test_ignite_magnitude_of_the_weapon_counts(gd, economy, acolyte, worker):
    built = spec(gd, acolyte, with_sword(gd, economy))
    line = "250% increased Magnitude of Ignite inflicted with this weapon"

    def ignite(new):
        items = [{**i, "raw": i["raw"].replace("(200-300)% increased Magnitude of Ignite inflicted with this weapon", new)}
                 if i["slot"] == "Weapon 1" else i for i in built["items"]]
        return worker.evaluate_spec({**built, "items": items}).stats.ignite_dps

    assert ignite(line) == pytest.approx(ignite("250% increased Ignite Magnitude"))
    assert ignite(line) > 1.5 * ignite("")


def test_more_supports_than_the_item_has_sockets_are_refused(gd, economy, acolyte, worker):
    assert [granted_support_sockets(level) for level in (1, 9, 10, 14, 15, 19, 20)] == [2, 2, 3, 3, 4, 4, 5]
    gem = gd.gems_by_name[SKILL]
    gear = with_sword(gd, economy)
    built = spec(gd, acolyte, gear)
    low = [{**i, "raw": i["raw"].replace("Level 19", "Level 9")} for i in built["items"]]
    report = verify_build_spec(worker, gd, {**built, "items": low}, gem, tier=BUDGET_TIERS["endgame"])
    assert any(v.startswith("granted_skill_sockets:") for v in report.hard_violations)


def test_closed_rule_offers_no_such_build(gd, economy):
    from poe2_engine.official_credit import allowed
    with experiment(frozenset()):
        assert not allowed("item_granted_main_skill", "dash")
        assert item_skill_source(gd, gd.gems_by_name[SKILL], economy, 100.0) is None


def test_unique_cannot_be_swapped_away(gd, economy):
    gear = with_sword(gd, economy)
    assert "Weapon 1" in _locked_unique_slots(gear.items, locked_uniques={SWORD})
    assert item_skill_grant(gear.items, gd.gems_by_name[SKILL]) == ("Weapon 1", 19)
    # A sword that only the other weapon set holds grants nothing.
    other_set = [dict(slot="Weapon 1 Swap", raw=next(i for i in gear.items if i["slot"] == "Weapon 1")["raw"])]
    assert item_skill_grant(other_set, gd.gems_by_name[SKILL]) is None
    assert item_skill_grant(other_set, gd.gems_by_name[SKILL], active_set=2) == ("Weapon 1 Swap", 19)
    assert gear.estimated_divines >= 3.0


def test_budget_must_pay_for_the_unique(gd, economy, acolyte):
    gem = gd.gems_by_name[SKILL]
    assert item_skill_source(gd, gem, economy, 3.0) == SWORD
    assert item_skill_source(gd, gem, economy, 2.9) is None
    for budget, uniques in (("endgame", False), ("endgame_ssf", True), ("league_start", True)):
        with pytest.raises(ValueError, match="needs a unique item"):
            _run_loadout(None, gd, dict(
                ep_idx=1, arm_key="test", class_id=acolyte[0].id, ascendancy_name=acolyte[1].name, main_skill=SKILL,
                budget_name=budget, mode="explore", tree_iterations=1, seed=1, enable_uniques=uniques,
                economy=asdict(economy)))


def test_normal_builds_are_unchanged(gd):
    gem = gd.gems_by_name[SKILL]

    def key(rows):
        return [(asc.name, g.name) for _, asc, g in rows]

    before = enumerate_archetypes(gd, all_skills=True)
    after = enumerate_archetypes(gd, all_skills=True, item_skills=(gem,))
    assert SKILL not in {g.name for _, _, g in before}
    assert [row for row in key(after) if row[1] != SKILL] == key(before)
    assert not enumerate_archetypes(gd, skill_filter=SKILL)
    # The sword keeps its open level range for every other main skill.
    sword = gd.uniques_by_name[SWORD]["raw"]
    assert "Level (1-20) Tear" in format_unique_for_pob(sword, main_gem_name="Cyclone", tier_name="endgame")
    assert "Level 18 Tear" in format_unique_for_pob(sword, main_gem_name=SKILL, tier_name="mid_game")
