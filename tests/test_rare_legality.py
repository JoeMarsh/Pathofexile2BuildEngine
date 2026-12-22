"""Generated rares and jewels must be items that can drop in the current patch."""

from dataclasses import replace
import re
from types import SimpleNamespace

import pytest

from poe2_engine import rare_affix_optimizer as opt
from poe2_engine.config import BUDGET_TIERS, POB_SRC
from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import _attack_flat_ele_range, _attack_flat_phys_range, synthesize_rare_jewel, TIER_MODS
from poe2_engine.rare_legality import JEWEL_TAGS, closest, fitted, is_legal, join, parse
from poe2_engine.spatial_jewels import current_radius

pytestmark = pytest.mark.skipif(not (POB_SRC / "Data" / "ModJewel.lua").exists(), reason="needs PoB's modifier tables")

RING = ["+131 to maximum Life", "+42% to Cold Resistance", "+26% to Chaos Resistance", "Adds 3 to 64 Lightning Damage to Attacks",
        "Adds 26 to 41 Fire Damage to Attacks", "Adds 22 to 34 Cold Damage to Attacks"]
HEAD = ["Rarity: RARE", "Engine Ring I", "Prismatic Ring", "Quality: 0", "Implicits: 1", "+10% to all Elemental Resistances"]
JEWEL = ["Rarity: RARE", "Engine Jewel", "Emerald", "Quality: 0", "LevelReq: 0", "Implicits: 0"]
OLD_JEWEL = ["15% increased Projectile Damage", "15% increased Area Damage", "6% increased Attack Speed",
             "15% increased Critical Hit Chance"]


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.fixture(scope="module")
def bases(gd):
    return {b["name"]: b for b in gd.bases if not b.get("hidden")}


def test_a_jewel_keeps_only_rolls_this_patch_has(bases):
    emerald = bases["Emerald"]
    good = ["12% increased Projectile Damage", "18% increased Evasion Rating", "4% increased Attack Speed",
            "18% increased Critical Damage Bonus"]
    assert is_legal(emerald, good) and fitted(emerald, good) == good
    assert fitted(emerald, OLD_JEWEL) == ["12% increased Projectile Damage", "4% increased Attack Speed"], \
        "no critical hit chance on jewels since 1.0, and area damage belongs to no Emerald"
    assert not is_legal(bases["Sapphire"], ["4% increased Attack Speed"])


def test_a_ring_never_carries_more_than_three_prefixes(bases):
    ring = bases["Prismatic Ring"]
    assert not is_legal(ring, RING), "life and three kinds of added damage are four prefixes"
    assert fitted(ring, RING) == RING[:5]
    assert is_legal(ring, RING[:5]) and fitted(ring, RING[:5]) == RING[:5]


def test_a_roll_between_two_tiers_moves_to_one_of_them(bases):
    ring = bases["Prismatic Ring"]
    line = "Adds 20 to 32 Fire Damage to Attacks"
    assert not is_legal(ring, [line]) and is_legal(ring, [closest(line, "ring", "Ring")])
    for tier in TIER_MODS.values():
        for element in ("Fire", "Cold", "Lightning"):
            low, high = _attack_flat_ele_range(element, tier)
            assert is_legal(ring, [f"Adds {low} to {high} {element} Damage to Attacks"])
        low, high = _attack_flat_phys_range(tier)
        assert is_legal(ring, [f"Adds {low} to {high} Physical Damage to Attacks"])


@pytest.mark.parametrize("tier", ["endgame", "mid", "ssf", "starter"])
def test_the_search_only_offers_rolls_that_exist(bases, tier):
    for name in JEWEL_TAGS:
        lines = [line for side in opt._scaled_jewel_pools(tier, name) for _, line in side]
        assert len(lines) > 30 and all(is_legal(bases[name], [line]) for line in lines)
        assert not any("Critical Hit Chance" in line for line in lines)
    ring = [*opt._scaled_ring_prefix_pool(tier), *opt._scaled_ring_suffix_pool(tier)]
    assert [line for _, line in ring if not is_legal(bases["Prismatic Ring"], [line])] == []
    amulet = [row for side in opt._scaled_amulet_pools(tier) for row in side]
    assert [line for _, line in amulet if not is_legal(bases["Solar Amulet"], [line])] == []


def test_the_first_jewel_of_a_build_can_drop(gd, bases):
    for skill in ("Rapid Shot", "Comet", "Shield Wall", "Essence Drain"):
        for tier in ("endgame", "mid", "ssf"):
            for profile in ("hit_crit", "poison", "ignite", "bleed", "minion_spirit"):
                raw = synthesize_rare_jewel(gd.find_gem(skill), "life_evasion", tier, offense_profile=profile)
                if raw:
                    header, lines = parse(raw)
                    assert lines and is_legal(bases[header[2]], lines), (skill, tier, profile, lines)


def test_a_free_place_is_filled_without_breaking_the_item(bases):
    ring = bases["Prismatic Ring"]
    kept = ["+131 to maximum Life", "+42% to Cold Resistance"]
    wanted = [RING[3], RING[4], RING[5], "+33 to Dexterity"]
    lines = opt._filled(ring, kept, wanted, 6)
    assert lines == [*kept, RING[3], RING[4], "+33 to Dexterity"], "the fourth prefix is skipped, the suffix still fits"


class Calculator:
    """Counts the calls and likes added damage best."""
    def __init__(self, stats):
        self.stats, self.calls = stats, 0

    def evaluate_spec(self, spec):
        self.calls += 1
        return SimpleNamespace(ok=True, stats=self.stats, spec=spec)

    def score_candidate_mods(self, lines):
        self.calls += 1
        return {"scores": {x: [.2 if "Damage" in x else .01, 0, 0, 0, 0, 0] for x in lines}}


def test_saved_builds_are_repaired_and_sound_ones_left_alone(gd, bases):
    from test_sim_v3 import _make_stats
    calc = Calculator(replace(_make_stats(), req_dex=150., dex_val=130.))
    tier, gem = BUDGET_TIERS["endgame"], gd.find_gem("Rapid Shot")
    fix = lambda spec: opt.repair_saved_rares(calc, gd, spec, tier, "softcore", gem)
    unique = {"slot": "Belt", "raw": "Rarity: UNIQUE\nHeadhunter\nHeavy Belt\nImplicits: 0\n+999 to maximum Life"}
    today = {"rareRolls": opt.RARE_ROLLS}  # made with today's roll tables, so nothing has to come down
    sound = {**today, "items": [{"slot": "Ring 1", "raw": join(HEAD, RING[:5])}, unique], "jewelTemplate": ""}
    assert fix(sound) == (sound, []) and calc.calls == 0

    saved = {**today, "items": [{"slot": "Ring 1", "raw": join(HEAD, RING)}, unique], "jewelTemplate": join(JEWEL, OLD_JEWEL)}
    before = saved["items"][0]["raw"]
    out, changed = fix(saved)
    assert changed == ["Ring 1", "Jewel"] and saved["items"][0]["raw"] == before, "the saved loadout itself stays"
    header, lines = parse(out["items"][0]["raw"])
    assert header == HEAD and lines[:5] == RING[:5] and is_legal(bases["Prismatic Ring"], lines)
    assert len(lines) == 6 and lines[5].endswith("to Dexterity"), "the free suffix covers the missing attribute first"
    header, lines = parse(out["jewelTemplate"])
    assert len(lines) == 4 and is_legal(bases[header[2]], lines)
    assert out["items"][1] == unique


def test_a_hardcore_build_keeps_the_jewel_line_it_survives_with(gd, bases, monkeypatch):
    from test_sim_v3 import _make_stats
    from poe2_engine import sim
    faster = "14% faster start of Energy Shield Recharge"
    lines = ["18% increased maximum Energy Shield", faster, "12% increased Spell Damage", "18% increased Critical Damage Bonus"]
    assert not is_legal(bases["Sapphire"], lines) and all(is_legal(bases["Sapphire"], [line]) for line in lines), "three prefixes"
    calc = Calculator(_make_stats())
    calc.evaluate_spec = lambda spec: SimpleNamespace(
        ok=True, spec=spec, stats=replace(calc.stats, es_recharge_delay=3. if faster in spec["jewelTemplate"] else 5.))
    monkeypatch.setattr(sim, "run_deterministic_hc_stress_test", lambda st, *a, **k: SimpleNamespace(passed=st.es_recharge_delay < 4))
    monkeypatch.setattr(opt, "score_evaluation", lambda ev, *a, **k: SimpleNamespace(overall=ev.stats.es_recharge_delay))
    spec = {"items": [], "jewelTemplate": join(["Rarity: RARE", "Engine Jewel", "Sapphire", "Implicits: 0"], lines)}
    for playstyle in ("hardcore", "softcore"):
        out, changed = opt.repair_saved_rares(calc, gd, spec, BUDGET_TIERS["endgame"], playstyle, gd.find_gem("Rapid Shot"), keep_jewel=True)
        header, new = parse(out["jewelTemplate"])
        assert changed == ["Jewel"] and is_legal(bases[header[2]], new) and len(new) == 4
        assert (faster in new) == (playstyle == "hardcore"), "elsewhere the score decides"


@pytest.mark.parametrize("fits", (True, False))
def test_short_fights_choose_between_the_best_jewel_and_the_old_one(monkeypatch, fits):
    from poe2_engine import archive_reprice as reprice

    def build(jewel, fights):
        sim = SimpleNamespace(combined_sim_score=fights)
        return SimpleNamespace(spec={"jewelTemplate": jewel}, score=SimpleNamespace(overall=70.), report=SimpleNamespace(valid=True),
                               encounter=SimpleNamespace(simulate=lambda **_: sim))

    def restore(*_, keep_jewel):
        if not fits:
            raise reprice.Rejected("invalid")
        return build("old", 80.)

    monkeypatch.setattr(reprice, "restore_priced_build", restore)
    monkeypatch.setattr(reprice, "_priced_encounter", lambda *a: ("priced", a[-1].spec["jewelTemplate"]))
    choose = lambda first: reprice._with_the_better_jewel(None, None, None, None, first, 1)
    assert choose(build("new", 60.))[2] == ("old" if fits else "new")
    assert choose(build("new", 90.))[2] == "new"


def test_against_the_darkness_has_a_small_radius():
    old = "Rarity: UNIQUE\nAgainst the Darkness\nTime-Lost Diamond\nRadius: Large\nImplicits: 0\n" \
          "Notable Passive Skills in Radius also grant +12 to Spirit"
    new = current_radius(old)
    assert "Radius: Small" in new and "+8 to Spirit" in new and "Large" not in new
    assert current_radius(new) == new
    other = old.replace("Against the Darkness", "From Nothing")
    assert current_radius(other) == other


def test_a_saved_rare_follows_the_budget_one_step_down_and_only_once(gd, bases):
    from poe2_engine.rare_legality import one_tier_lower
    base = bases["Roaring Staff"]
    best = ["95% increased Spell Damage", "45% increased Cast Speed", "+33 to Intelligence", "+5 to Level of all Fire Spell Skills"]
    lines = fitted(base, best)
    lower = one_tier_lower(base, lines)
    number = lambda line: float(re.search(r"\d+", line)[0])
    assert is_legal(base, lower) and len(lower) == len(lines)
    for old, new in zip(lines, lower):
        assert number(new) == number(old) if "Intelligence" in old else number(new) < number(old), old
    raw = "\n".join(["Rarity: RARE", "Engine Staff", "Roaring Staff", "Implicits: 0", *lines])
    spec = {"items": [{"slot": "Weapon 1", "raw": raw}], "jewelTemplate": "", "uniqueJewel": ""}
    once, changed = opt.repair_saved_rares(None, gd, spec, None, "softcore", None)
    assert changed == ["Weapon 1"] and once["rareRolls"] == opt.RARE_ROLLS and once["items"][0]["raw"].endswith("\n".join(lower))
    assert "rareRolls" not in spec and spec["items"][0]["raw"] == raw, "the saved loadout itself stays"
    assert opt.repair_saved_rares(None, gd, once, None, "softcore", None) == (once, [])


def test_budgets_buy_rolls_in_order_and_keep_what_a_build_needs():
    order = ["campaign_mid", "super_budget", "starter", "mid", "endgame"]
    for key in ("life", "es", "spell_pct", "phys_pct", "gem_lvl", "spd", "ms", "crit_dmg", "scale"):
        values = [TIER_MODS[tier][key] for tier in order]
        assert values == sorted(values), key
    assert TIER_MODS["endgame"]["life"] == 120 and TIER_MODS["endgame"]["gem_lvl"] == 4, "no best tier for this money"
    assert TIER_MODS["endgame"]["res"] == 42 and TIER_MODS["endgame"]["spirit"] == 58
