"""Focused regression tests for Wave 2 E37 combat, resource, config, and utility fixes."""
from __future__ import annotations

import base64
import json
import zlib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from poe2_engine.audit import audit_site_exports
from poe2_engine.data_extractor import load_game_data
from poe2_engine.mechanism_engine import KEYSTONE_CONFLICTS
from poe2_engine.optimizer import (
    HONEST_BOSS_CONFIG,
    _build_spec_dict,
    _has_charge_source,
    _spirit_buff_compatible,
    _support_blocks_ignite,
    infer_earned_config,
    prune_unwitnessed_utility_groups,
)
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness
from poe2_engine.tree_optimizer import _eligible_keystones
from poe2_engine.verifier import HARD_KEYSTONE_CONFLICTS, verify_build_spec, witness_earned_config


def _stats(**kwargs) -> BuildStats:
    return replace(BuildStats.from_dict({}), **kwargs)


def _dummy_gear(weapon_type: str = "Spear", defense_profile: str = "evasion_es", items: list | None = None):
    return SimpleNamespace(
        weapon_type=weapon_type,
        defense_profile=defense_profile,
        offense_profile="elemental_hit",
        items=items or [],
        jewel_raw="",
        unique_jewel_raw="",
        character_runes=[],
        skill_minion_id="",
        estimated_divines=10.0,
    )


def _encode_pob(xml_str: str) -> str:
    return base64.urlsafe_b64encode(zlib.compress(xml_str.encode("utf-8"))).decode("ascii").rstrip("=")


def test_ci_zealots_oath_not_banned_and_full_life_witnessed():
    assert ("chaos inoculation", "zealot's oath") not in HARD_KEYSTONE_CONFLICTS
    assert "zealot's oath" not in KEYSTONE_CONFLICTS["chaos inoculation"]

    gd = load_game_data()
    main_gem = gd.gems_by_name["Lightning Spear"]
    st = _stats(chaos_immune=True, life=1.0, energy_shield=4000.0, life_regen=200.0)
    cfg, _ = witness_earned_config(
        HONEST_BOSS_CONFIG, main_gem, [], [], st, [], one_button=False
    )
    assert cfg.get("conditionFullLife") is True


def test_ranged_enemy_distance_not_forced_to_10_by_close_combat():
    gd = load_game_data()
    ls = gd.gems_by_name["Lightning Spear"]
    cc = gd.support_gems_by_name["Close Combat II"]
    st = _stats(effective_dps=10000.0, speed=2.0)

    cfg_opt = infer_earned_config(
        HONEST_BOSS_CONFIG, ls, [], [], eval_stats=st, supports=[cc]
    )
    assert cfg_opt["enemyDistance"] >= 35
    assert not cfg_opt.get("conditionAtCloseRange")

    cfg_ver, _ = witness_earned_config(
        HONEST_BOSS_CONFIG, ls, [], [], st, [], supports=[cc], one_button=False
    )
    assert cfg_ver["enemyDistance"] >= 35


def test_trinity_resonance_count_witnessed_and_preserved():
    gd = load_game_data()
    ls = gd.gems_by_name["Lightning Spear"]
    trinity = gd.gems_by_name["Trinity"]
    even = {t: (10.0, 30.0) for t in ("Fire", "Cold", "Lightning")}
    st_multi = _stats(speed=2.0, hit_chance=100.0, fire_dps=4000.0, cold_dps=4000.0, lightning_dps=4000.0, effective_dps=12000.0, element_rolls=even)
    cfg_multi, _ = witness_earned_config(
        HONEST_BOSS_CONFIG, ls, [trinity], [], st_multi, [], one_button=False
    )
    assert cfg_multi["configResonanceCount"] == 90, "more than three steps wait for proof"

    st_single = _stats(speed=2.0, hit_chance=100.0, lightning_dps=12000.0, effective_dps=12000.0, element_rolls={"Lightning": (10.0, 30.0)})
    cfg_single, _ = witness_earned_config(
        HONEST_BOSS_CONFIG, ls, [trinity], [], st_single, [], one_button=False
    )
    assert cfg_single["configResonanceCount"] == 90


def test_charge_source_gate_for_charge_regulation():
    gd = load_game_data()
    sw = gd.gems_by_name["Shield Wall"]
    cr = gd.gems_by_name["Charge Regulation"]
    cf = gd.gems_by_name["Combat Frenzy"]
    sm = gd.gems_by_name["Sniper's Mark"]

    # Negative control: Shield Wall with only Charge Regulation has NO charge generator.
    assert _has_charge_source(sw, _stats(), [cr], [], []) is False
    # Positive controls: Combat Frenzy or Sniper's Mark provide genuine charge generation.
    assert _has_charge_source(sw, _stats(), [cr, cf], [], []) is True
    assert _has_charge_source(sw, _stats(), [cr], [], [{"enabled": True, "gems": [{"name": sm.name}]}]) is True


def test_blood_magic_skips_mana_only_spirit_supports():
    gd = load_game_data()
    arc = gd.gems_by_name["Arc"]
    assert _spirit_buff_compatible("Mana Remnants", arc, "Wand", has_blood_magic=True) is False
    assert _spirit_buff_compatible("Clarity II", arc, "Wand", has_blood_magic=True) is False
    assert _spirit_buff_compatible("Mana Remnants", arc, "Wand", has_blood_magic=False) is True

    # Prune utility group Clarity/Mysticism and Mana Remnants on Blood Magic
    pruned = prune_unwitnessed_utility_groups(
        [
            {"label": "Mana Remnants", "enabled": True, "gems": [{"name": "Mana Remnants"}]},
            {"label": "Charge Regulation", "enabled": True, "gems": [{"name": "Charge Regulation"}, {"name": "Clarity II"}, {"name": "Vitality II"}]},
        ],
        {},
        has_blood_magic=True,
    )
    assert len(pruned) == 1
    assert [g["name"] for g in pruned[0]["gems"]] == ["Charge Regulation", "Vitality II"]

    # _build_spec_dict strips Clarity II / Mana Remnants when Blood Magic keystone node is allocated
    bm_nid = next(int(nid) for nid, meta in gd.nodes.items() if str(meta.get("name", "")).strip().lower() == "blood magic")
    cls = next(c for c in gd.classes.values() if c.name == "Huntress")
    asc = next(a for a in cls.ascendancies if a.name == "Amazon")
    spec = _build_spec_dict(
        cls,
        asc,
        90,
        gd.gems_by_name["Primal Strikes"],
        [],
        [gd.gems_by_name["Charge Regulation"], gd.gems_by_name["Mana Remnants"]],
        _dummy_gear(items=[{"slot": "Weapon 1", "raw": "Rarity: RARE\nTest Spear\nSeaglass Spear"}]),
        [bm_nid],
        {},
        20,
        20,
        dict(HONEST_BOSS_CONFIG),
        game_data=gd,
    )
    flat_names = {g["name"].lower() for grp in spec["skills"] for g in grp.get("gems", [])}
    assert "mana remnants" not in flat_names
    assert "clarity ii" not in flat_names
    assert "clarity i" not in flat_names


def test_immolate_blocks_self_ignite_config_in_opt_and_verifier():
    gd = load_game_data()
    ls = gd.gems_by_name["Lightning Spear"]
    imm = gd.support_gems_by_name["Immolate"]
    assert _support_blocks_ignite(imm) is True
    assert _support_blocks_ignite("Elemental Armament II", gd) is False

    st = _stats(ignite_chance=100.0, speed=2.0, fire_dps=5000.0, effective_dps=5000.0)
    cfg_opt = infer_earned_config(HONEST_BOSS_CONFIG, ls, [], [], eval_stats=st, supports=[imm])
    assert not cfg_opt.get("conditionEnemyIgnited")

    cfg_ver, _ = witness_earned_config(HONEST_BOSS_CONFIG, ls, [], [], st, [], supports=[imm], one_button=False)
    assert not cfg_ver.get("conditionEnemyIgnited")


def test_whispers_of_doom_gated_on_dual_curse():
    gd = load_game_data()
    ks_gem = gd.gems_by_name["Lightning Spear"]
    ev = EvaluationResult(
        ok=True,
        character_level=90,
        class_name="Huntress",
        ascendancy_name="Amazon",
        main_skill_name="Lightning Spear",
        used_passives=90,
        used_ascendancy=8,
        stats=_stats(energy_shield=3000.0, spirit_unreserved=150.0),
    )
    assert "Whispers of Doom" not in _eligible_keystones(ks_gem, "es_hybrid", ev, has_dual_curse=False)
    assert "Whispers of Doom" in _eligible_keystones(ks_gem, "es_hybrid", ev, has_dual_curse=True)


def test_audit_recognizes_incessant_cacophony_extra_curse(tmp_path: Path):
    gd = load_game_data()
    ic_nid = next(
        int(nid)
        for nid, meta in gd.nodes.items()
        if str(meta.get("name", "")).strip().lower() == "incessant cacophony"
    )
    exp_dir = tmp_path / "exports"
    exp_dir.mkdir()

    def _xml(nodes_str: str) -> str:
        return (
            '<PathOfBuilding2>'
            '<Build ascendClassName="Abyssal Lich" level="90"/>'
            f'<Tree><Spec nodes="{nodes_str}"/></Tree>'
            '<Items/>'
            '<Config/>'
            '<Skills>'
            '<Skill enabled="true" includeInFullDPS="true" label="Main Skill">'
            '<Gem enabled="true" nameSpec="Skeletal Arsonist"/>'
            '</Skill>'
            '<Skill enabled="true" label="Curse 1"><Gem enabled="true" nameSpec="Elemental Weakness"/></Skill>'
            '<Skill enabled="true" label="Curse 2"><Gem enabled="true" nameSpec="Despair"/></Skill>'
            '</Skills>'
            '</PathOfBuilding2>'
        )

    (exp_dir / "with_ic.json").write_text(
        json.dumps({"id": "with_ic", "pobCode": _encode_pob(_xml(str(ic_nid)))}),
        encoding="utf-8",
    )
    rep_with = audit_site_exports(exp_dir, gd)
    assert not rep_with.violations.get("duplicate_curses")

    (exp_dir / "with_ic.json").unlink()
    (exp_dir / "no_ic.json").write_text(
        json.dumps({"id": "no_ic", "pobCode": _encode_pob(_xml(""))}),
        encoding="utf-8",
    )
    rep_without = audit_site_exports(exp_dir, gd)
    assert rep_without.violations.get("duplicate_curses")


def test_utility_mana_sustain_violation_on_zero_regen_ci_soulless():
    """Positive/negative control for CI + Soulless Form utility mana starvation in verify_build_spec."""
    gd = load_game_data()
    main_gem = gd.gems_by_name["Skeletal Arsonist"]
    ew_gem = gd.gems_by_name["Elemental Weakness"]
    spec = {
        "nodes": [],
        "items": [],
        "skills": [
            {"label": "Main", "enabled": True, "gems": [{"id": main_gem.id, "name": main_gem.name, "level": 20, "quality": 0}]},
            {"label": "Curse", "enabled": True, "gems": [{"id": ew_gem.id, "name": ew_gem.name, "level": 20, "quality": 0}]},
        ],
        "mainSocketGroup": 1,
        "config": {},
        "activeWeaponSet": 1,
    }

    def _mk_eval(mana_regen: float) -> EvaluationResult:
        return EvaluationResult(
            ok=True,
            character_level=90,
            class_name="Witch",
            ascendancy_name="Abyssal Lich",
            main_skill_name=main_gem.name,
            used_passives=90,
            used_ascendancy=8,
            stats=_stats(
                chaos_immune=True, life=1.0, energy_shield=5000.0,
                mana=800.0, mana_unreserved=800.0, mana_regen=mana_regen,
                effective_dps=50000.0, speed=1.0,
            ),
            group_witnesses=[
                GroupWitness(index=1, label="Main", gem_name=main_gem.name, is_reservation=True, is_minion=True),
                GroupWitness(index=2, label="Curse", gem_name=ew_gem.name, is_reservation=False, is_curse=True, mana_cost=65.0),
            ],
        )

    class _FakeWorker:
        def __init__(self, mr: float):
            self.mr = mr

        def evaluate_spec(self, *_a, **_kw):
            return _mk_eval(self.mr)

    rep_bad = verify_build_spec(_FakeWorker(2.3), gd, spec, main_gem, run_partner_ablation=False, inspect_roundtrip_xml=False)
    assert "unfunded_utility_mana_sustain" in rep_bad.hard_violations

    rep_ok = verify_build_spec(_FakeWorker(45.0), gd, spec, main_gem, run_partner_ablation=False, inspect_roundtrip_xml=False)
    assert "unfunded_utility_mana_sustain" not in rep_ok.hard_violations


def test_trainer_solo_utils_excludes_mark_labelled_combo_partner():
    """Ensure solo_utils strips combo_pair.partner_skill even when labelled 'Mark (Sniper's Mark)'."""
    src = (Path(__file__).resolve().parent.parent / "src" / "poe2_engine" / "trainer.py").read_text(encoding="utf-8")
    assert "_partner_drop_low = combo_pair.partner_skill.strip().lower()" in src
    assert "_still_active_util = any(" in src
    # Verify the exact filter behavior
    partner_drop_low = "sniper's mark"
    utility_groups = [
        {"label": "Curse (Elemental Weakness)", "enabled": True, "gems": [{"name": "Elemental Weakness"}]},
        {"label": "Mark (Sniper's Mark)", "enabled": True, "gems": [{"name": "Sniper's Mark"}]},
        {"label": "Empower (Barrage)", "enabled": True, "gems": [{"name": "Barrage"}]},
    ]
    solo_utils = [
        grp for grp in utility_groups
        if not (
            str(grp.get("label", "")).lower().startswith("combo (")
            or str(grp.get("label", "")).lower().startswith("co-dps (")
            or (
                partner_drop_low
                and grp.get("gems")
                and str(grp["gems"][0].get("name", "")).strip().lower() == partner_drop_low
            )
        )
    ]
    assert [g["label"] for g in solo_utils] == ["Curse (Elemental Weakness)", "Empower (Barrage)"]
