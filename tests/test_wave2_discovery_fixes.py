"""Focused regression tests for Wave 2 E38 gear, unique, tree bias, and cleanup fixes."""
from __future__ import annotations

from types import SimpleNamespace

from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.optimizer import HONEST_BOSS_CONFIG, _build_spec_dict
from poe2_engine.pob_runtime import BuildStats, EvaluationResult
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.tree_optimizer import _eligible_keystones
from poe2_engine.economy import EconomySnapshot
from poe2_engine.uniques import _slot_compatible, format_unique_for_pob, rank_candidate_uniques
from dataclasses import replace


def _stats(**kwargs) -> BuildStats:
    return replace(BuildStats.from_dict({}), **kwargs)


def test_spear_melee_vs_projectile_weapon_level_affix():
    gd = load_game_data()
    tier = BUDGET_TIERS["endgame"]

    # Melee Spear (Primal Strikes, G08) must roll +Melee, NOT dead +Projectile.
    ps = gd.gems_by_name["Primal Strikes"]
    plan_ps = synthesize_gear_plan(
        gd, ps, tier_name="endgame", char_level=90, ascendancy_name="Amazon",
        defense_profile_override="evasion_es", offense_profile_override="elemental_hit",
        weapon_type_override="Spear",
    )
    w1_ps = next(it["raw"] for it in plan_ps.items if it["slot"] == "Weapon 1")
    assert "to Level of all Melee Skills" in w1_ps
    assert "to Level of all Projectile Skills" not in w1_ps

    # Projectile Spear (Lightning Spear, G11) must KEEP +Projectile.
    ls = gd.gems_by_name["Lightning Spear"]
    plan_ls = synthesize_gear_plan(
        gd, ls, tier_name="endgame", char_level=90, ascendancy_name="Ritualist",
        defense_profile_override="evasion_es", offense_profile_override="elemental_hit",
        weapon_type_override="Spear",
    )
    w1_ls = next(it["raw"] for it in plan_ls.items if it["slot"] == "Weapon 1")
    assert "to Level of all Projectile Skills" in w1_ls


def test_trenchtimbre_slot_compatible_only_for_minion_sceptre():
    gd = load_game_data()
    one_h_maces = {str(b.get("name", "")).strip().lower() for b in gd.bases_by_type.get("One Hand Mace", [])}
    two_h_maces = {str(b.get("name", "")).strip().lower() for b in gd.bases_by_type.get("Two Hand Mace", [])}
    tt = gd.uniques_by_name["Trenchtimbre"]

    # Positive control: minion Sceptre build allows 1H Mace Trenchtimbre in Weapon 1
    assert (
        _slot_compatible(
            "mace", "Sceptre", base=tt["base"], raw=tt["raw"],
            one_hand_mace_bases=one_h_maces, two_hand_mace_bases=two_h_maces,
            is_minion=True,
        )
        == "Weapon 1"
    )
    # Negative controls: non-minion Sceptre and 2H mace remain disallowed
    assert (
        _slot_compatible(
            "mace", "Sceptre", base=tt["base"], raw=tt["raw"],
            one_hand_mace_bases=one_h_maces, two_hand_mace_bases=two_h_maces,
            is_minion=False,
        )
        is None
    )


def test_grip_of_kulemak_minion_variants():
    gd = load_game_data()
    kulemak_raw = gd.uniques_by_name["Grip of Kulemak"]["raw"]
    variants = [
        ln.split(":", 1)[1].strip().lower()
        for ln in kulemak_raw.splitlines()
        if ln.strip().startswith("Variant:")
    ]
    def _vidx(sub: str) -> int:
        return next(i for i, v in enumerate(variants, start=1) if sub in v)

    minion_formatted = format_unique_for_pob(
        kulemak_raw, slot="Ring 1", tier_name="endgame",
        offense_profile="minion", defense_profile="ci_es", element="fire", is_minion=True,
    )
    # Must select spirit / ES variants rather than player damage-as-extra-fire / ignite magnitude
    assert f"Selected Variant: {_vidx('amanamu increased spirit percent')}" in minion_formatted
    assert f"Selected Alt Variant: {_vidx('amanamu spirit efficiency')}" in minion_formatted
    assert f"Selected Alt Variant Two: {_vidx('kurgal flat spirit if at least 200 intelligence')}" in minion_formatted
    assert f"Selected Alt Variant Three: {_vidx('kurgal increased energy shield percent')}" in minion_formatted

    # Non-minion fire build keeps fire/ignite variants
    fire_formatted = format_unique_for_pob(
        kulemak_raw, slot="Ring 1", tier_name="endgame",
        offense_profile="ignite", defense_profile="es_hybrid", element="fire", is_minion=False,
    )
    assert f"Selected Variant: {_vidx('amanamu damage as extra fire')}" in fire_formatted


def test_tangletongue_not_hardcoded_banned_on_elemental_hit():
    gd = load_game_data()
    ls = gd.gems_by_name["Lightning Spear"]
    tier = BUDGET_TIERS["endgame"]
    cands = rank_candidate_uniques(
        gd, EconomySnapshot(league="Standard", fetched_at=0.0), ls,
        weapon_type="Spear", defense_profile="evasion_es", tier=tier,
        remaining_divines=500.0, limit=100, offense_profile="elemental_hit",
        per_slot_limit=None,
    )
    names = {c.name.lower() for c in cands}
    assert "tangletongue" in names


def test_wildsurge_incantation_allowed_on_plant_excluded_on_storm():
    gd = load_game_data()
    entangle = gd.gems_by_name["Entangle"]
    firestorm = gd.gems_by_name["Firestorm"]
    ev = EvaluationResult(
        ok=True, character_level=90, class_name="Druid", ascendancy_name="Oracle",
        main_skill_name="Entangle", used_passives=90, used_ascendancy=8,
        stats=_stats(energy_shield=3000.0, spirit_unreserved=100.0),
    )
    assert "Wildsurge Incantation" in _eligible_keystones(entangle, "es_hybrid", ev)
    assert "Wildsurge Incantation" not in _eligible_keystones(firestorm, "es_hybrid", ev)


def test_build_spec_dict_prunes_orphan_attribute_choices():
    gd = load_game_data()
    cls = next(c for c in gd.classes.values() if c.name == "Huntress")
    asc = next(a for a in cls.ascendancies if a.name == "Ritualist")
    valid_nid = next(int(nid) for nid in gd.nodes.keys())
    gear = SimpleNamespace(
        weapon_type="Spear", defense_profile="evasion_es", offense_profile="elemental_hit",
        items=[], jewel_raw="", unique_jewel_raw="", character_runes=[], skill_minion_id="", estimated_divines=5.0,
    )
    spec = _build_spec_dict(
        cls, asc, 90, gd.gems_by_name["Lightning Spear"], [], [], gear,
        [valid_nid], {str(valid_nid): 2, "99999999": 1}, 20, 20, dict(HONEST_BOSS_CONFIG), game_data=gd,
    )
    assert spec["attributeChoices"] == {str(valid_nid): 2}


def test_bidding_iii_replaced_with_masters_will_and_family_preserved():
    from pathlib import Path
    from poe2_engine.data_extractor import support_family_keys

    gd = load_game_data()
    src = (Path(__file__).resolve().parent.parent / "src" / "poe2_engine" / "optimizer.py").read_text(encoding="utf-8")
    assert '"Bidding III"' not in src
    assert '"Master\'s Will"' in src
    # Family exclusion between Bidding II and Master's Will stays intact!
    b2 = gd.support_gems_by_name["Bidding II"]
    mw = gd.support_gems_by_name["Master's Will"]
    assert support_family_keys(b2) & support_family_keys(mw)
