"""Training may add a skill for packs. The file of the build has to hold it, or it shows a slower build than the list."""
from types import SimpleNamespace

import pytest

from poe2_engine import pob_optimizer as opt
from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
from poe2_engine.trainer import PricedEncounter
from test_imported_fights import RING, file_of, gd, worker  # noqa: F401 (fixtures)

TALISMAN = "Rarity: RARE\nTest\nChangeling Talisman\nImplicits: 0\nAdds 300 to 500 Fire Damage"


def encounter(clear=None, group=None):
    return PricedEncounter(None, None, clear and SimpleNamespace(name=clear), None, 1., "", None, "", "", None, None, None,
                           [], clear_group=group)


def test_the_file_holds_the_skill_that_clears_the_maps_in_the_set_of_the_main_skill():
    spec = dict(skills=[dict(label="Main Skill", set1=True, set2=False, gems=[dict(name="Snap")])], mainSocketGroup=1)
    links = dict(label="Main Skill", includeInFullDPS=True, gems=[dict(name="Arc", level=20), dict(name="Elemental Focus")])
    gems = [dict(name="Arc", level=20, enableGlobal1=False), dict(name="Elemental Focus")]
    main, clear = encounter("Arc", links).published(spec)["skills"]
    assert main is spec["skills"][0] and len(spec["skills"]) == 1, "the priced loadout stays as it is"
    assert clear == dict(label="Set-2 Clear (Arc)", set1=True, set2=False, enabled=True, includeInFullDPS=False, gems=gems)
    assert encounter().published(spec) is spec
    assert encounter(None, links).published(spec) is spec, "the maps chose the main skill in the end"


def test_a_skill_for_packs_does_not_freeze_the_boss(gd):  # noqa: F811
    stats = BuildStats.from_dict(dict(effectiveDPS=100000, speed=2, hitChance=100, mana=5000, manaRegen=5000, critChance=30))
    main = GroupWitness(1, "", "Comet", speed=2)

    def primer(label):
        cold = GroupWitness(2, label, "Ice Nova", speed=2, hit_chance=100, freeze_buildup_per_use=60, average_damage=1e5)
        return evaluate_paid_boss_cycle(gd.find_gem("Comet"), [], stats, [main, cold], game_data=gd).primer_group_index
    assert primer("") == 2 and primer("Set-2 Clear (Ice Nova)") != 2


def test_a_skill_for_packs_does_not_become_the_main_skill(gd, worker):  # noqa: F811
    xml = file_of(worker, gd, ("Elemental Weakness",), ("Arc", "Magnified Area I", dict(label="Set-2 Clear (Arc)")))
    inspected, ev = worker.inspect_xml(xml), worker.evaluate_xml(xml)
    for label, switches in (("Set-2 Clear (Arc)", False), ("", True)):
        text = xml.replace('label="Set-2 Clear (Arc)"', f'label="{label}"')
        kept, note = opt._auto_select_primary_dps_group(text, opt._parse_xml_tree_and_skills(text, gd), ev, inspected, gd)
        assert (kept != text) is switches, note


def test_a_skill_for_packs_does_not_cover_the_boss_in_oil(gd, worker):  # noqa: F811
    """Oil exposes enemies to Elemental damage. The boss never sees it, but PoB counts it from any group."""
    gem = lambda name: dict(name=name, id=gd.find_gem(name).id, level=20, quality=0)
    spec = dict(classId=2, level=95, nodes=[], mainSocketGroup=1, items=[
        dict(slot="Weapon 1", raw=TALISMAN), dict(slot="Ring 1", raw=RING)],
                config=dict(enemyIsBoss="Pinnacle"), skills=[dict(label="Main Skill", gems=[gem("Rend")])])
    price = lambda s: worker.evaluate_spec(s).stats.effective_dps
    oil = dict(gems=[gem("Oil Barrage")])
    assert price(dict(spec, skills=[*spec["skills"], oil])) > 1.05 * price(spec)
    priced = encounter("Oil Barrage", oil)
    assert price(priced.published(spec)) == pytest.approx(price(spec))
    xml = worker.evaluate_spec(dict(priced.published(spec), includeExports=True)).pob_xml
    build = opt._ImportedLoadout(worker, gd, gd.find_gem("Rend"), xml)
    alone = build.alone(gd.find_gem("Oil Barrage"), [], dict(enemyIsBoss="None"))
    assert alone["skills"][0]["gems"][0]["enableGlobal1"], "on packs its own Oil counts"
    assert build.alone(gd.find_gem("Rend"), [], {})["skills"][0]["gems"][0]["name"] == "Rend"


def test_the_play_tip_names_the_skill_for_packs(gd):  # noqa: F811
    from poe2_engine.site_exporter import _build_stage_play_tip
    groups = [dict(name="Maul", role="main"), dict(name="Oil Barrage", role="clear"), dict(name="Sniper's Mark", role="mark")]
    tip = lambda *rows: _build_stage_play_tip(gd, gd.find_gem("Maul"), list(rows), None, 95)
    assert "Clear packs with Oil Barrage. Use Maul on bosses" in tip(*groups)
    assert "1-button pack clear" in tip(groups[0], groups[2])
