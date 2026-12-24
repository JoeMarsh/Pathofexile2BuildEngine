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


def _verified_entry(**values):
    from dataclasses import MISSING, fields
    from poe2_engine.trainer import ArchiveEntry
    empty = {"str": "", "int": 0, "float": 0.0, "bool": False}
    required = {f.name: empty.get(str(f.type), []) for f in fields(ArchiveEntry)
                if f.default is MISSING and f.default_factory is MISSING}
    return ArchiveEntry(**{**required, "verified": True, **values})


def test_archive_preserves_verified_swap_and_bound_utility(gd):
    from poe2_engine.charge_discovery import equip_charge_setup
    from poe2_engine.trainer import preserve_verified_loadout
    entry = _verified_entry(custom_rare_items={},
                            charge_setup=dict(item="Greentusk", skill="Engage", weapon_set=3))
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
    assert [g["slot"] for g in after["items"]] == ["Weapon 1 Swap", "Weapon 1 Set 3", "Weapon 2 Set 3"]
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
    from poe2_engine.trainer import preserve_verified_loadout

    entry = _verified_entry(custom_rare_items={}, charge_setup=None,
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
    from poe2_engine.trainer import preserve_verified_loadout

    entry = _verified_entry(custom_rare_items={}, charge_setup=None,
                            one_button=False, main_skill="A", budget_tier="endgame",
                            combo_partner="B", partner_supports=["Removed"])
    group = {"gems": [{"name": "B"}, {"name": "Valid"}, {"name": "Disabled", "enabled": False}]}
    spec = dict(level=95, skills=[{"gems": [{"name": "A"}]}, group], items=[])
    preserve_verified_loadout(entry, spec)
    assert entry.partner_supports == ["Valid"]
    group["enabled"] = False
    preserve_verified_loadout(entry, spec)
    assert entry.partner_supports == []


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("other,expected", [(True, "Heavy Swing"), (False, "Medved's Felling")])
def test_witnessed_rescore_charges_auxiliary_links_and_refunds_main(gd, monkeypatch, fallback, other, expected):
    from types import SimpleNamespace
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.rotation_optimizer import rescore_main_supports_for_witnessed_state

    paid, free = [gd.find_gem(n) for n in ("Medved's Felling", "Heavy Swing")]
    assert paid.is_lineage and not free.is_lineage
    economy = EconomySnapshot("test", 0, unique_prices_divine={paid.name: 7.25})
    spec = {"skills": [{"gems": [{"name": "Eviscerate"}, {"name": paid.name}]},
                       {"enabled": other, "gems": [{"name": paid.name}]}]}
    monkeypatch.setattr(gd, "get_compatible_supports", lambda *a, **k: [paid, free])
    monkeypatch.setattr(gd, "can_support_gem", lambda *a: True)
    worker = SimpleNamespace(
        evaluate_spec=lambda spec: SimpleNamespace(ok=True, stats=SimpleNamespace(effective_dps=100)),
        score_supports=lambda **kw: {"scores": {} if fallback else {
            1: {"name": paid.name, "dps": 150}, 2: {"name": free.name, "dps": 120}}},
    )
    trace = {}
    links = rescore_main_supports_for_witnessed_state(
        worker, gd, spec, gd.find_gem("Eviscerate"), [paid], BUDGET_TIERS["endgame"],
        link_budget=7.25, economy=economy, trace=trace, can_freeze_pinnacle=True)
    assert links[0].name == expected
    assert trace["available"] == (0 if other else 7.25)
    if other:
        assert trace["exclusions"][paid.name] == dict(reason="over_budget", price=7.25, available=0)


@pytest.mark.parametrize("budget,used,expected", [
    (10, "", {"Tul's Stillness", "Dialla's Desire"}),  # the game allows one copy of each
    (7, "", {"Tul's Stillness", "Heavy Swing"}),  # one budget pays for both
    (None, "", {"Tul's Stillness", "Heavy Swing"}),  # nobody checks the price
    (10, "Dialla's Desire", {"Tul's Stillness", "Heavy Swing"})])
def test_two_different_lineage_supports_share_one_budget(gd, monkeypatch, budget, used, expected):
    from types import SimpleNamespace
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.rotation_optimizer import rescore_main_supports_for_witnessed_state

    pool = [gd.find_gem(n) for n in ("Tul's Stillness", "Dialla's Desire", "Heavy Swing")]
    economy = EconomySnapshot("test", 0, unique_prices_divine={g.name: 0 if used == g.name else 5 for g in pool[:2]})
    spec = {"skills": [{"gems": [{"name": "Comet"}]}, {"gems": [{"name": "Arc"}, {"name": used}]}]}
    monkeypatch.setattr(gd, "get_compatible_supports", lambda *a, **k: pool)
    monkeypatch.setattr(gd, "can_support_gem", lambda *a: True)
    worker = SimpleNamespace(
        evaluate_spec=lambda spec: SimpleNamespace(ok=True, stats=SimpleNamespace(effective_dps=100)),
        score_supports=lambda **kw: {"scores": {i: {"name": g.name, "dps": 180 - i} for i, g in enumerate(pool)}})
    links = rescore_main_supports_for_witnessed_state(
        worker, gd, spec, gd.find_gem("Comet"), pool[1:], BUDGET_TIERS["endgame"], link_budget=budget, economy=economy,
        can_freeze_pinnacle=True)
    assert {g.name for g in links} == expected


def test_unique_replacement_cannot_inherit_granted_sockets():
    from poe2_engine.uniques import format_unique_for_pob

    previous = "Rarity: UNIQUE\nDonor\nPlate\nSockets: S S S S\nRune: Iron Rune"
    replacement = "Receiver\nPlate\n+25 to Strength"
    result = format_unique_for_pob(replacement, replaced_rare_raw=previous, slot="Body Armour")
    assert "Sockets:" not in result and "Rune:" not in result
    rare = "Rarity: RARE\nEngine Chest\nPlate\nSockets: S S\nRune: Iron Rune"
    result = format_unique_for_pob(replacement, replaced_rare_raw=rare, slot="Body Armour")
    assert "Sockets: S S" in result and "Rune: Iron Rune" in result


def test_replay_preserves_offhand_when_a_unique_displaced_a_shield(gd):
    from poe2_engine.trainer import _apply_saved_uniques

    def plan(offhand):
        return synthesize_gear_plan(gd, gd.find_gem("Comet"), "endgame", 95,
                                    weapon_type_override="Wand", explore_offhand=offhand)

    def hands(gear):
        equipped = _apply_saved_uniques(gd, gear, [dict(slot="Weapon 2", name="Threaded Light")])
        return [i["raw"] for i in equipped.items if i["slot"].startswith("Weapon 2")]

    from dataclasses import MISSING, fields
    from poe2_engine.site_exporter import _reconstruct_spec_and_gear

    cls, asc = next((c, a) for c in gd.classes.values() for a in c.ascendancies if a.name == "Stormweaver")
    data = {field.name: 0 for field in fields(ArchiveEntry)
            if field.default is MISSING and field.default_factory is MISSING}
    data.update(class_id=cls.id, ascendancy_name=asc.name, main_skill="Comet", synthesis_offhand="Shield",
                supports=[], spirit_gems=[], main_nodes=[], ascendancy_nodes=[], attribute_choices={},
                budget_tier="endgame", weapon_family="Wand", equipped_uniques=[dict(slot="Weapon 2",
                            name="Threaded Light", base="Woven Focus", divines=0.1)])
    entry = ArchiveEntry.from_dict(data)
    original = hands(plan("Shield"))
    assert original and original[0] == original[1]
    _, replay, _, _ = _reconstruct_spec_and_gear(gd, EconomySnapshot("test", 0), entry, "endgame", False)
    assert [i["raw"] for i in replay.items if i["slot"].startswith("Weapon 2")] == original
    assert ArchiveEntry.__dataclass_fields__["synthesis_offhand"].default == ""
