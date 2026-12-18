"""Expense reductions must change the plan that will actually be exported."""
import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot, equipped_lineage_cost
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.trainer import ArchiveEntry


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.mark.parametrize("skill", ["Eviscerate", "Ice Shot", "Spark"])
def test_lower_ceiling_generates_different_gear_and_preserves_true_floor(gd, skill):
    def plan(limit, tier="endgame"):
        return synthesize_gear_plan(gd, gd.find_gem(skill), tier, 95, max_divines=limit)

    full, half, impossible = plan(800), plan(28.335), plan(.01)
    assert full.estimated_divines > 28.335 and full.rare_tier == "endgame"
    assert half.estimated_divines <= 28.335 and half.rare_tier == "mid"
    assert full.items != half.items
    assert impossible.estimated_divines > .01 and impossible.rare_tier == "super_budget"
    assert plan(0, "ssf").estimated_divines == 0
    assert plan(0, "mid").estimated_divines == 0  # endgame SSF


def test_replacement_prices_only_installed_lineage_supports(gd):
    economy = EconomySnapshot("test", 0, unique_prices_divine={"Medved's Felling": 7.25})
    linked = {"name": "Medved's Felling"}
    main = {"gems": [{"name": "Eviscerate"}, linked]}
    auxiliary = {"gems": [{"name": "Engage"}, dict(linked, enabled=False)]}
    spec = {"skills": [main, auxiliary, dict(main, enabled=False)]}
    assert equipped_lineage_cost(gd, spec, economy) == 7.25
    main["gems"][1] = {"name": "Heavy Swing"}
    assert equipped_lineage_cost(gd, spec, economy) == 0
    assert ArchiveEntry.__dataclass_fields__["rare_tier"].default == ""


def test_archive_preserves_verified_swap_and_bound_utility(gd):
    from types import SimpleNamespace
    from poe2_engine.charge_discovery import equip_charge_setup
    from poe2_engine.trainer import preserve_verified_loadout
    entry = SimpleNamespace(verified=True, custom_rare_items={},
                            charge_setup=dict(item="Greentusk", skill="Engage", weapon_set=3, hands=[1]))
    swap = dict(slot="Weapon 1 Swap", raw="Rarity: RARE\nChanged\nGreatsword")
    main = dict(gems=[dict(name="Eviscerate")])
    curse = dict(gems=[dict(name="Blasphemy"), dict(name="Vulnerability")])
    producer = dict(gems=[dict(name="Engage")], set1=False, set2=False, set3=True)
    before = dict(level=95, skills=[main, producer, curse], items=[swap])
    preserve_verified_loadout(entry, before)
    assert entry.custom_rare_items[swap["slot"]] == swap["raw"]
    after = dict(level=95, skills=[main, producer, dict(gems=[dict(name="Vulnerability")])], items=[swap])
    assert equip_charge_setup(gd, after, entry.charge_setup)
    assert after["skills"][2] == curse
    assert [g["slot"] for g in after["items"]] == ["Weapon 1 Swap", "Weapon 1 Set 3"]
    after["skills"][2]["gems"].pop()
    assert entry.charge_setup["verified_groups"][1] == curse


def test_support_screen_prices_whole_trial_and_records_actual_room(gd):
    from poe2_engine.optimizer import _affordable_supports

    gem = gd.support_gems_by_name
    first, second = gem["Medved's Felling"], gem["Uul-Netol's Embrace"]
    free = gem["Heavy Swing"]
    economy = EconomySnapshot("test", 0, unique_prices_divine={first.name: 4.25, second.name: 6})
    screen = {"exclusions": {}}
    assert _affordable_supports([first, free], 4.25, economy, screen)
    assert _affordable_supports([second], 6, economy, screen)
    assert not _affordable_supports([first, second], 10, economy, screen)
    assert screen["budget_rejections"] == [
        dict(supports=[first.name, second.name], required=10.25, available=10)
    ]
    assert not screen["exclusions"]
    assert not _affordable_supports([second], 5.99, economy, screen)
    assert screen["exclusions"] == {second.name: "over_budget"}
    assert _affordable_supports([free], 0, None)
    assert _affordable_supports([first], None, None)
    assert not _affordable_supports([first], 0, None)


def test_cold_start_spreads_blueprints_before_repeating():
    from poe2_engine.trainer import _prioritize_blueprints
    pool = [("a", "a1"), ("a", "a2"), ("b", "b1"), ("c", "c1"), ("a", "a3")]
    pulls = {"b": 1, "c": 2}
    assert _prioritize_blueprints(pool, {}) == [pool[0], pool[2], pool[3], pool[1]]
    assert _prioritize_blueprints(pool, pulls) == [pool[0], pool[1], pool[2]]
    assert pulls == {"b": 1, "c": 2}


def test_verified_utilities_survive_without_charge_setup():
    from types import SimpleNamespace
    from poe2_engine.trainer import preserve_verified_loadout

    entry = SimpleNamespace(verified=True, custom_rare_items={}, charge_setup=None,
                            one_button=False, main_skill="A", budget_tier="endgame")
    skills = [{"gems": [{"name": "A"}]}, {"gems": [{"name": "B"}]}]
    spec = dict(level=95, skills=skills, items=[])
    preserve_verified_loadout(entry, spec)
    assert entry.charge_setup is None
    assert entry.verified_utilities["groups"] == skills[1:]
    skills[1]["gems"].append({"name": "C"})
    assert entry.verified_utilities["groups"][0]["gems"] == [{"name": "B"}]
    spec["skills"] = skills[:1]
    preserve_verified_loadout(entry, spec)
    assert entry.verified_utilities["groups"] == []

def test_partner_summary_uses_only_verified_enabled_links():
    from types import SimpleNamespace
    from poe2_engine.trainer import preserve_verified_loadout

    entry = SimpleNamespace(verified=True, custom_rare_items={}, charge_setup=None,
                            one_button=False, main_skill="A", budget_tier="endgame",
                            combo_partner="B", partner_supports=["Removed"])
    group = {"gems": [{"name": "B"}, {"name": "Valid"}, {"name": "Disabled", "enabled": False}]}
    spec = dict(level=95, skills=[{"gems": [{"name": "A"}]}, group], items=[])
    preserve_verified_loadout(entry, spec)
    assert entry.partner_supports == ["Valid"]
    group["enabled"] = False
    preserve_verified_loadout(entry, spec)
    assert entry.partner_supports == []
