"""Focused regression tests for Wave 2 E40 holdout-audit fixes."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import GearPlan
from poe2_engine.optimizer import HONEST_BOSS_CONFIG, _build_spec_dict
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness
from poe2_engine.trainer import _apply_saved_uniques
from poe2_engine.verifier import verify_build_spec, witness_earned_config


def _stats(**kwargs) -> BuildStats:
    return replace(BuildStats.from_dict({}), **kwargs)


def test_rebuild_gear_from_entry_preserves_minion_kulemak_and_trenchtimbre_swap():
    gd = load_game_data()
    sceptre_raw = "Rarity: RARE\nEngine Weapon\nChronal Sceptre\nSockets: S\nRune: Xipocado's Soul Core of Dominion\nImplicits: 0\n+50 to Spirit"
    base_gear = GearPlan(
        weapon_type="Sceptre",
        defense_profile="ci_es",
        offense_profile="minion",
        stat_axis="",
        estimated_divines=10.0,
        items=[
            {"slot": "Weapon 1", "raw": sceptre_raw},
            {"slot": "Weapon 1 Swap", "raw": sceptre_raw},
            {"slot": "Weapon 2", "raw": "Rarity: RARE\nEngine Focus\nTasalian Focus"},
            {"slot": "Ring 1", "raw": "Rarity: RARE\nEngine Ring\nPrismatic Ring"},
        ],
        equipped_uniques=[],
        unique_jewel_raw="",
        jewel_raw="",
        anoint_notable="",
        character_runes={},
        empty_offhand=False,
        jewel_pool=[],
        giants_blood_shield=False,
        dual_wield=False,
        skill_minion_id="",
    )
    saved = [
        {"name": "Trenchtimbre", "slot": "Weapon 1", "base": "Spiked Club", "divines": 1.0},
        {"name": "Grip of Kulemak", "slot": "Ring 1", "base": "Abyssal Signet", "divines": 5.0},
    ]
    rebuilt = _apply_saved_uniques(gd, base_gear, saved, main_skill="Skeletal Arsonist", tier_name="endgame")
    by_slot = {it["slot"]: it["raw"] for it in rebuilt.items}
    assert "Trenchtimbre" in by_slot["Weapon 1"]
    assert "Rune:" not in by_slot["Weapon 1"]
    assert "Chronal Sceptre" in by_slot["Weapon 2"]
    assert "Xipocado's Soul Core of Dominion" in by_slot["Weapon 2"]
    # Minion Grip of Kulemak variants (Spirit / ES), NOT player DPS variants (Fire / Ignite)
    k_vars = [
        ln.split(":", 1)[1].strip().lower()
        for ln in gd.uniques_by_name["Grip of Kulemak"]["raw"].splitlines()
        if ln.strip().startswith("Variant:")
    ]
    def _kv(sub: str) -> int:
        return next(i for i, v in enumerate(k_vars, start=1) if sub in v)

    assert f"Selected Variant: {_kv('amanamu increased spirit percent')}" in by_slot["Ring 1"]
    assert f"Selected Alt Variant: {_kv('amanamu spirit efficiency')}" in by_slot["Ring 1"]
    assert f"Selected Alt Variant Two: {_kv('kurgal flat spirit if at least 200 intelligence')}" in by_slot["Ring 1"]
    assert f"Selected Alt Variant Three: {_kv('kurgal increased energy shield percent')}" in by_slot["Ring 1"]


def test_build_spec_dict_strips_berserk_on_ci():
    gd = load_game_data()
    ci_nid = next(int(nid) for nid, m in gd.nodes.items() if str(m.get("name", "")).strip().lower() == "chaos inoculation")
    cls = next(c for c in gd.classes.values() if c.name == "Druid")
    asc = next(a for a in cls.ascendancies if a.name == "Shaman")
    gear = SimpleNamespace(
        weapon_type="Talisman", defense_profile="ci_es", offense_profile="hit_crit",
        items=[], jewel_raw="", unique_jewel_raw="", character_runes=[], skill_minion_id="", estimated_divines=5.0,
    )
    spec = _build_spec_dict(
        cls, asc, 90, gd.gems_by_name["Furious Slam"], [],
        [gd.gems_by_name["Berserk"], gd.gems_by_name["Wind Dancer"]],
        gear, [ci_nid], {}, 20, 20, dict(HONEST_BOSS_CONFIG), game_data=gd,
    )
    flat = {g["name"].lower() for grp in spec["skills"] for g in grp.get("gems", [])}
    assert "berserk" not in flat
    assert "wind dancer" in flat


def test_verifier_trinity_via_utility_group_and_ci_berserk_guard():
    gd = load_game_data()
    ls = gd.gems_by_name["Lightning Spear"]
    st = _stats(speed=2.0, hit_chance=100.0, fire_dps=4000.0, cold_dps=4000.0, lightning_dps=4000.0, effective_dps=12000.0,
                element_rolls={t: (10.0, 30.0) for t in ("Fire", "Cold", "Lightning")})
    # Trinity passed via utility_groups instead of spirit_gems still witnesses the Affinity of the rolls
    cfg, _ = witness_earned_config(
        HONEST_BOSS_CONFIG, ls, [], [{"label": "Trinity", "enabled": True, "gems": [{"name": "Trinity"}]}], st, [], one_button=False
    )
    assert cfg["configResonanceCount"] == 90

    # CI + Berserk triggers ci_berserk_life_drain violation
    ber = gd.gems_by_name["Berserk"]
    spec = {
        "nodes": [], "items": [],
        "skills": [
            {"label": "Main", "enabled": True, "gems": [{"id": ls.id, "name": ls.name, "level": 20, "quality": 0}]},
            {"label": "Berserk", "enabled": True, "gems": [{"id": ber.id, "name": ber.name, "level": 20, "quality": 0}]},
        ],
        "mainSocketGroup": 1, "config": {}, "activeWeaponSet": 1,
    }
    ev = EvaluationResult(
        ok=True, character_level=90, class_name="Druid", ascendancy_name="Shaman",
        main_skill_name=ls.name, used_passives=90, used_ascendancy=8,
        stats=_stats(chaos_immune=True, life=1.0, energy_shield=4000.0, effective_dps=50000.0, speed=1.0),
        group_witnesses=[
            GroupWitness(index=1, label="Main", gem_name=ls.name),
            GroupWitness(index=2, label="Berserk", gem_name="Berserk", is_reservation=True),
        ],
    )

    class _FakeWorker:
        def evaluate_spec(self, *_a, **_kw):
            return ev

    rep = verify_build_spec(_FakeWorker(), gd, spec, ls, run_partner_ablation=False, inspect_roundtrip_xml=False)
    assert "ci_berserk_life_drain" in rep.hard_violations
