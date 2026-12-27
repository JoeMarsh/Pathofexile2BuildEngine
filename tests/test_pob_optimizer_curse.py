"""An imported manual Elemental Weakness is a boss utility, not a free pack action."""
from contextlib import closing
from xml.etree import ElementTree as ET

import pytest

from poe2_engine import pob_optimizer as opt, trainer
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from test_pob_optimizer_geometry import _resolve_cache_dir


@pytest.fixture(scope="module")
def gd():
    return load_game_data(cache_dir=_resolve_cache_dir(), auto_extract=False)


@pytest.fixture(scope="module")
def worker():
    with closing(PoBWorker()) as w:
        yield w


def _xml(worker, gd, *groups, orb=False, active=1, mana=0):
    def group(*names, **kwargs):
        return dict(gems=[dict(name=n, id=gd.find_gem(n).id,
                               level=1 if n in ("Heightened Curse", "Focused Curse") else (30 if n == "Orb of Storms" else 20),
                               quality=20 if n == "Elemental Weakness" else 0) for n in names], **kwargs)
    skills = [group("Firestorm" if orb else "Comet", set1=active == 1, set2=active == 2)]
    if orb:
        skills.append(group("Orb of Storms"))
    for link, attrs in groups:
        skills.append(group(*link, **attrs))
    # Synthetic amplifier keeps the isolated Orb above the standalone DPS threshold.
    ring = f"Rarity: RARE\nTest\nGold Ring\nImplicits: 0\n250% increased Spell Damage\n+{mana} to maximum Mana"
    items = [dict(slot="Ring 1", raw=ring)] if orb else []
    result = worker.evaluate_spec(dict(classId=2, level=95, items=items, nodes=[], skills=skills,
                                       activeWeaponSet=active, mainSocketGroup=1,
                                       config=dict(enemyIsBoss="Pinnacle"),
                                       includeExports=True, includeGroupWitness=True))
    assert result.ok and result.pob_xml
    return result.pob_xml


@pytest.mark.parametrize("active,group_set", [(1, 1), (2, 2), (1, 2)])
def test_comet_import_pack_reprices_manual_curse_without_changing_boss(worker, gd, active, group_set):
    gem = gd.find_gem("Comet")
    link = ["Elemental Weakness", "Heightened Curse", "Focused Curse"]
    xml = _xml(worker, gd, (link, dict(set1=group_set == 1, set2=group_set == 2)), active=active)
    base = _xml(worker, gd, active=active)
    _, original, _, _, _ = opt._price_xml_rotation(worker, gd, gem, [], xml, 1)
    _, control, expected, _, _ = opt._price_xml_rotation(worker, gd, gem, [], base, 1)
    raw, dps, _, _ = opt._pack_without_elemental_weakness(worker, gd, gem, xml)
    assert raw.active_weapon_set == active
    assert raw.stats.effective_dps == pytest.approx(control.stats.effective_dps)
    assert raw.stats.effective_dps < original.stats.effective_dps
    assert dps == pytest.approx(expected)
    assert "Elemental Weakness" not in raw.stats.active_buffs
    assert worker.evaluate_xml(xml).stats.effective_dps == pytest.approx(original.stats.effective_dps)


def test_trigger_aura_multiple_curses_and_disabled_groups_are_not_rewritten(worker, gd):
    gem = gd.find_gem("Comet")
    curse = "Elemental Weakness"
    for groups in (
        ((["Blasphemy", curse], {}),),
        ((["Hand of Chayula", curse], {}),),
        (([curse], {"enabled": False}),),
    ):
        xml = _xml(worker, gd, *groups)
        assert opt._pack_without_elemental_weakness(worker, gd, gem, xml) is None
    # Multi-curse manual setups (Whispers of Doom) strip ALL manual curses on white packs (v3.39 Wave G):
    xml_two = _xml(worker, gd, ([curse], {}), (["Vulnerability"], {}))
    stripped_two = opt._pack_without_elemental_weakness(worker, gd, gem, xml_two)
    assert stripped_two is not None
    assert curse not in stripped_two[0].stats.active_buffs
    assert "Vulnerability" not in stripped_two[0].stats.active_buffs
    root = ET.fromstring(_xml(worker, gd, ([curse], {})))
    node = next(g for g in root.findall(".//Skill") if g.find("Gem").get("nameSpec") == curse)
    node.set("trigger", "onHit")
    assert opt._pack_without_elemental_weakness(worker, gd, gem, ET.tostring(root, encoding="unicode")) is None


def test_xml_optimizer_uses_uncursed_partner_and_combo_for_both_scores(worker, gd, monkeypatch):
    curse = "Elemental Weakness"
    # The curse costs so much that a small pool leaves none for the storm. Here it can be paid.
    xml = _xml(worker, gd, ([curse, "Heightened Curse", "Focused Curse"], {}), orb=True, mana=3000)
    observed = []
    simulate = trainer.simulate_build_suite

    def capture(boss, **kwargs):
        pack = kwargs["map_evaluation"]
        assert curse in boss.stats.active_buffs
        assert pack is not None and curse not in pack.stats.active_buffs
        assert boss.stats.curse_by_hand and not pack.stats.curse_by_hand, "a boss is cursed for a share of the fight"
        options = kwargs["pack_clear_options"]
        assert all(curse not in option.stats.active_buffs for option in options)
        observed.append({o.mode for o in options})
        return simulate(boss, **kwargs)

    monkeypatch.setattr(trainer, "simulate_build_suite", capture)
    result = opt.optimize_pob_xml(xml, game_data=gd, auto_fill_missing=False, optimize_tree=False,
                                  optimize_supports=False, optimize_anoint=False, compare_experimental=True)
    assert result["ok"] and result["experimental"]["status"] in ("compared", "no_assumptions")
    assert len(observed) >= 3 and all({"partner", "combo"} <= modes for modes in observed)
    assert curse in opt.load_xml_or_code(result["optimized"]["pob_code"])


@pytest.mark.parametrize("manual", [False, True])
def test_import_uses_paid_rare_rotation_independently_of_manual_pack_ablation(worker, gd, monkeypatch, manual):
    links = [(["Elemental Weakness", "Heightened Curse", "Focused Curse"], {})] if manual else []
    xml = _xml(worker, gd, *links, orb=True)
    observed = []
    simulate = trainer.simulate_build_suite

    def capture(boss, **kwargs):
        from poe2_engine.rotation_optimizer import rare_rotation_stats

        assert "Elemental Weakness" not in kwargs["map_evaluation"].stats.active_buffs
        rare = kwargs["rare_stats"]
        assert rare is not None
        # The fights charge the duty cycle, so the boss gets the damage before it and rares the paid damage.
        paid = boss.stats.effective_dps * kwargs["combo_rotation_mult"]
        expected = rare_rotation_stats(boss.stats, kwargs["main_gem"], 1.0, paid)
        assert rare.effective_dps == pytest.approx(expected.effective_dps, rel=1e-4)  # the share is rounded
        assert ("Elemental Weakness" in rare.active_buffs) == manual
        observed.append(boss.stats.upkeep_mana)
        return simulate(boss, **kwargs)

    monkeypatch.setattr(trainer, "simulate_build_suite", capture)
    result = opt.optimize_pob_xml(xml, game_data=gd, auto_fill_missing=False, optimize_tree=False,
                                  optimize_supports=False, optimize_anoint=False, compare_experimental=True)
    assert result["ok"] and len(observed) >= 3
    assert all((mana > 0) == manual for mana in observed)  # the fights take the curse from the live Mana pool
