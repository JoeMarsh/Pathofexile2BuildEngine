"""The Lua bridge reads the current Preview and a Preview with Path of Building 0.28 (patch 1.0.1) alike.

Every test here has to pass against both, whichever POE2_POB_ROOT names.
"""
import json
import re
from contextlib import closing

import pytest

from poe2_engine.pob_runtime import PoBWorker

# What each quest reward adds: option, stat of the engine, amount.
REWARDS = [
    ("questAct 1ClearfellBeira", "cold_res", 10),
    ("questAct 2Spires of DesharSisters of Garukhan Shrine", "lightning_res", 10),
    ("questAct 3Jiquani's MachinariumBlackjaw", "fire_res", 10),
    ("questAct 1FreythornKing In The Mists", "spirit", 30),
    ("questAct 3Azak BogIgnagduk", "spirit", 30),
    ("questAct 5Blighted CryptBlighted Revulsion", "spirit", 40),
]


@pytest.fixture(scope="module")
def worker():
    with closing(PoBWorker()) as w:
        yield w


def spec(*gems, items=(), config=None, **extra):
    return dict(classId=2, ascendancyId=0, level=90, nodes=[], mainSocketGroup=1, config=config or {},
                items=[{"slot": slot, "raw": f"Rarity: NORMAL\n{base}\nImplicits: 0"} for slot, base in items],
                skills=[{"gems": [{"name": n, "level": 20, "quality": 0}]} for n in gems], **extra)


def stats(worker, *gems, **kwargs):
    ev = worker.evaluate_spec(spec(*gems, **kwargs))
    assert ev.ok, ev.error
    return ev.stats


def rewards_are_options(worker):
    """Before 0.28 the option gives the Spirit of King in the Mists and its passive 46213 gives it once more."""
    return worker.evaluate_spec(dict(spec("Fireball"), nodes=[46213])).stats.spirit > stats(worker, "Fireball").spirit


@pytest.mark.parametrize("option,stat,amount", REWARDS)
def test_quest_rewards_count_unless_switched_off(worker, option, stat, amount):
    on, off = stats(worker, "Fireball"), stats(worker, "Fireball", config={option: False})
    assert getattr(on, stat) - getattr(off, stat) == pytest.approx(amount)


def test_quest_life_and_mana_count(worker):
    on = stats(worker, "Fireball")
    assert on.life > stats(worker, "Fireball", config={"questAct 1Ogham ManorCandlemass": False}).life
    assert on.life > stats(worker, "Fireball", config={"questAct 5The CisternsWaterwheel": False}).life
    assert on.mana > stats(worker, "Fireball", config={"questAct 4Eye of HinekoraSilent Hall": False}).mana


@pytest.mark.parametrize("option,choice,stat", [
    ("questAct 4Halls Of The DeadTawhoa's Test", "+5% to Lightning Resistance", "lightning_res"),
    ("questAct 4Halls Of The DeadTasalio's Test", "+5% to Cold Resistance", "cold_res"),
    ("questAct 4Halls Of The DeadNgamahu's Test", "+5% to Fire Resistance", "fire_res"),
])
def test_a_quest_choice_counts_only_when_it_is_made(worker, option, choice, stat):
    base, chosen = stats(worker, "Fireball"), stats(worker, "Fireball", config={option: choice})
    assert getattr(chosen, stat) - getattr(base, stat) == pytest.approx(5)
    assert getattr(stats(worker, "Fireball"), stat) == getattr(base, stat), "the next build starts without it"


def test_fast_evaluations_and_files_keep_the_quest_rewards(worker):
    off = {"questAct 1FreythornKing In The Mists": False}
    full = worker.evaluate_spec(spec("Fireball", includeExports=True))
    less = worker.evaluate_spec(spec("Fireball", includeExports=True, config=off))
    assert full.stats.spirit - less.stats.spirit == 30
    for ev in (full, less):
        again = worker.evaluate_xml(ev.pob_xml)
        assert again.ok, again.error
        assert (again.stats.spirit, again.stats.life) == (ev.stats.spirit, ev.stats.life)
    assert worker.evaluate_spec(spec("Fireball")).ok
    tree = worker.evaluate_tree_fast(2, 0, [])
    assert (tree.stats.spirit, tree.stats.life) == (full.stats.spirit, full.stats.life)
    group = [{"gems": [{"name": "Fireball", "level": 20, "quality": 0}]}]
    assert worker.evaluate_skills_fast(group, config=off).stats.spirit == less.stats.spirit
    assert worker.evaluate_skills_fast(group, config={}).stats.spirit == full.stats.spirit


def test_a_file_from_before_the_quest_passives_keeps_its_rewards(worker):
    full = worker.evaluate_spec(spec("Fireball", includeExports=True))
    old = re.sub(r'(<Spec\b[^>]*\bnodes=")[^"]*"', r'\1"', full.pob_xml)
    old = re.sub(r"<Overrides>.*?</Overrides>", "", old, flags=re.S)
    again = worker.evaluate_xml(old)
    assert again.ok, again.error
    assert (again.stats.spirit, again.stats.life) == (full.stats.spirit, full.stats.life)


def test_a_reward_that_is_switched_off_beats_the_imported_passive(worker):
    """An imported 0.28 build lists its rewards among its passives, such as 46213 for King in the Mists."""
    if rewards_are_options(worker):
        pytest.skip("this Path of Building still has the rewards as options")
    off = {"questAct 1FreythornKing In The Mists": False}
    listed = worker.evaluate_spec(dict(spec("Fireball", config=off), nodes=[46213]))
    assert listed.ok and listed.stats.spirit == stats(worker, "Fireball", config=off).spirit


def test_barrage_pays_only_the_attacks_it_can_empower(worker):
    """Barrage empowers one attack per cooldown: 2 seconds and about four attack times at level 20, not every shot."""
    bow = [("Weapon 1", "Warmonger Bow")]
    alone = stats(worker, "Lightning Arrow", items=bow)
    helped = stats(worker, "Lightning Arrow", "Barrage", items=bow)
    assert alone.total_dps < helped.total_dps < 1.35 * alone.total_dps


@pytest.mark.parametrize("items,skill,main,off", [
    ([("Weapon 1", "Razor Quarterstaff")], "Tempest Flurry", "Staff", ""),
    ([("Weapon 1", "Akoyan Spear"), ("Weapon 2", "Blacksteel Tower Shield")], "Whirling Slash", "Spear", "Shield"),
    ([("Weapon 1", "Akoyan Spear"), ("Weapon 2", "Leather Buckler")], "Whirling Slash", "Spear", "Shield"),
])
def test_items_keep_the_type_names_the_engine_plans_with(worker, items, skill, main, off):
    st = stats(worker, skill, items=items)
    assert (st.equipped_weapon1_type, st.equipped_weapon2_type) == (main, off)
    assert st.total_dps > 0


def test_the_data_export_keeps_its_names_and_leaves_rewards_out(worker, tmp_path):
    """Both versions give the optimiser the same item names, and no campaign reward as a passive to plan with."""
    worker.extract_game_data(tmp_path)
    load = lambda name: json.loads((tmp_path / name).read_text(encoding="utf8"))
    types = {base["type"] for base in load("bases.json")["bases"]}
    assert {"Staff", "Shield"} <= types and not types & {"Quarterstaff", "Buckler", "Targe", "Tower Shield", "Crest Shield"}
    categories = {unique["category"] for unique in load("uniques.json")["uniques"]}
    assert {"staff", "shield"} <= categories
    assert not categories & {"quarterstaff", "buckler", "targe", "towershield", "crestshield"}
    if not rewards_are_options(worker):
        assert "46213" not in load("tree.json")["nodes"]
