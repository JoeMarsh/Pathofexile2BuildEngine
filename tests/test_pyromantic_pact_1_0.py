"""Tests for PoE2 1.0 Pyromantic Pact rework (no Infernal Flame) and optimizer 2A/2D hooks."""

from __future__ import annotations

import json
import sys
import types
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace as NS

import networkx as nx
import pytest

from poe2_engine.audit import audit_site_exports
from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import (
    has_pyromantic_pact,
    has_pyromantic_pact_1_0,
    load_game_data,
)
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import GearPlan, synthesize_gear_plan
from poe2_engine.optimizer import (
    _build_spec_dict,
    _pick_utility_skill_groups,
    optimize_support_gems,
    prune_unwitnessed_utility_groups,
)
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, PoBWorker
from poe2_engine.pob_xml import encode_pob_code
from poe2_engine.scoring import score_evaluation
from poe2_engine.site_exporter import _reconstruct_spec_and_gear
from poe2_engine.trainer import ArchiveEntry

PYROMANTIC_PACT_1_0_NODE = 34419
INFERNALIST_START_NODE = 32699
INFERNALIST_MANA_SMALL_NODE = 24135
MIND_OVER_MATTER_NODE = 45918


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def _dummy_entry(gd, *, main_nodes: list[int], asc_nodes: list[int], spirit_gems: list[str]) -> ArchiveEntry:
    cls = gd.find_class("Witch")
    asc = gd.find_ascendancy(cls, "Infernalist")
    return ArchiveEntry(
        archetype_key="Infernalist::Spark",
        behavior_cell="boss_fast|map_fast|tank_mid",
        class_id=cls.id,
        class_name=cls.name,
        ascendancy_id=asc.id,
        ascendancy_name=asc.name,
        main_skill="Spark",
        supports=["Lightning Mastery"],
        spirit_gems=list(spirit_gems),
        main_nodes=list(main_nodes),
        ascendancy_nodes=list(asc_nodes),
        attribute_choices={},
        budget_tier="endgame",
        estimated_divines=5.0,
        pob_score=50.0,
        sim_combined=50.0,
        sim_bosser=50.0,
        sim_mapper=50.0,
        sim_tank=50.0,
        effective_dps=100_000.0,
        total_ehp=20_000.0,
        pinnacle_ttk=30.0,
        pinnacle_kill_rate=1.0,
        maps_per_hour=20.0,
        map_survival_rate=1.0,
        fitness=50.0,
        defense_profile="es_hybrid",
        offense_profile="hit_crit",
        keystones=["Mind Over Matter"],
        character_level=95,
    )


def test_pyromantic_pact_1_0_live_preview_and_pipeline(gd, tmp_path: Path):
    """Live PoB2 Preview control: 1.0 Pyromantic Pact (34419) has no Infernal Flame and allows Mana gems + MoM."""
    cls = gd.find_class("Witch")
    asc = gd.find_ascendancy(cls, "Infernalist")
    spark = gd.find_gem("Spark")
    archmage = gd.find_gem("Archmage")
    mana_remnants = gd.find_gem("Mana Remnants")
    tier = BUDGET_TIERS["endgame"]

    asc_nodes = [INFERNALIST_START_NODE, INFERNALIST_MANA_SMALL_NODE, PYROMANTIC_PACT_1_0_NODE]
    mom_path = [
        n for n in nx.shortest_path(gd.main_graph, cls.start_node_id, MIND_OVER_MATTER_NODE)
        if n != cls.start_node_id
    ]
    all_nodes = [*mom_path, *asc_nodes]

    # 1. Data extractor detects 1.0 Pyromantic Pact positively and does NOT treat it as Infernal Flame
    assert has_pyromantic_pact(gd, all_nodes) is False
    assert has_pyromantic_pact_1_0(gd, all_nodes) is True

    # 2. _pick_utility_skill_groups & _build_spec_dict preserve Archmage, Mana Remnants, and (when explicitly allowed) Mana Tempest
    from poe2_engine import official_credit
    gear = synthesize_gear_plan(gd, spark, tier_name=tier.rare_tier, char_level=95, ascendancy_name=asc.name)
    # Official mode does not auto-socket unverified Mana Tempest:
    u_official = _pick_utility_skill_groups(
        gd, spark, gem_level=20, gem_quality=20, spirit_gems=[archmage, mana_remnants],
        max_spirit=240, weapon_type=gear.weapon_type, offense_profile="hit_crit",
        ascendancy_name=asc.name, allocated_keystones={"mind over matter", "pyromantic pact"},
        gear=gear, has_infernal_flame=False,
    )
    assert not any((g.get("gems") or [{}])[0].get("name") == "Mana Tempest" for g in u_official)
    # When mana_tempest_step_out is explicitly allowed, 1.0 Pyromantic Pact preserves Mana Tempest:
    _orig_allowed = official_credit.allowed
    official_credit.allowed = lambda r, p="", **kw: True if r == "mana_tempest_step_out" else _orig_allowed(r, p, **kw)
    try:
        u_groups = _pick_utility_skill_groups(
            gd,
            spark,
            gem_level=20,
            gem_quality=20,
            spirit_gems=[archmage, mana_remnants],
            max_spirit=240,
            weapon_type=gear.weapon_type,
            offense_profile="hit_crit",
            ascendancy_name=asc.name,
            allocated_keystones={"mind over matter", "pyromantic pact"},
            gear=gear,
            has_infernal_flame=False,
        )
    finally:
        official_credit.allowed = _orig_allowed
    assert any(
        (g.get("gems") or [{}])[0].get("name") == "Mana Tempest" for g in u_groups
    ), "1.0 Pyromantic Pact must NOT suppress Mana Tempest when allowed"

    spec = _build_spec_dict(
        cls,
        asc,
        95,
        spark,
        [],
        [archmage, mana_remnants],
        gear,
        all_nodes,
        {},
        20,
        20,
        dict(HONEST_BOSS_CONFIG),
        utility_groups=u_groups,
        game_data=gd,
    )
    spec_gem_names = {
        str(g.get("name", ""))
        for grp in spec["skills"]
        for g in (grp.get("gems") or ())
    }
    assert "Archmage" in spec_gem_names
    assert "Mana Remnants" in spec_gem_names
    assert "Mana Tempest" in spec_gem_names

    # 3. Live PoB2 Preview evaluation confirms has_infernal_flame == False and MoM works with Mana
    spec["includeExports"] = True
    with closing(PoBWorker()) as worker:
        ev = worker.evaluate_spec(spec)
    assert ev.ok, f"Live Preview evaluation failed: {ev.error}"
    assert ev.stats.has_infernal_flame is False
    assert ev.stats.mana > 0.0
    assert ev.stats.mind_over_matter_pct >= 50.0
    assert ev.pob_xml

    # 4. Scoring does NOT raise Infernal Flame + MoM violation
    sc = score_evaluation(ev, tier, spark, 5.0)
    assert not any("Infernal Flame + Mind Over Matter" in v for v in sc.violations)
    assert not any("Pyromantic Pact + Mind Over Matter" in v for v in sc.violations)

    # 5. Export audit raises ZERO pyromantic_pact_mana_gem_clash on the live 1.0 Pyromantic Pact XML
    exports_dir = tmp_path / "builds"
    exports_dir.mkdir(parents=True, exist_ok=True)
    pob_code = encode_pob_code(ev.pob_xml)
    (exports_dir / "infernalist_spark_1_0.json").write_text(
        json.dumps({"id": "infernalist_spark_1_0", "pobCode": pob_code}),
        encoding="utf-8",
    )
    audit_rep = audit_site_exports(exports_dir, gd)
    assert audit_rep.scanned_files == 1
    assert not audit_rep.violations.get("pyromantic_pact_mana_gem_clash")

    # 6. site_exporter._reconstruct_spec_and_gear preserves Archmage, Mana Remnants, and Mana Tempest
    entry = _dummy_entry(gd, main_nodes=mom_path, asc_nodes=asc_nodes, spirit_gems=["Archmage", "Mana Remnants"])
    econ = EconomySnapshot(league="Test", fetched_at=0.0, source="test")
    rec_spec, _, _, _ = _reconstruct_spec_and_gear(
        gd, econ, entry, "endgame", is_1b=False, eval_stats=ev.stats, include_exports=False, max_spirit=240,
    )
    rec_gem_names = {
        str(g.get("name", ""))
        for grp in rec_spec["skills"]
        for g in (grp.get("gems") or ())
    }
    assert "Archmage" in rec_gem_names
    assert "Mana Remnants" in rec_gem_names
    assert "Mana Tempest" not in rec_gem_names, "Official reconstruction must not auto-socket unverified Mana Tempest"


def test_legacy_infernal_flame_negative_control(gd, tmp_path: Path):
    """Negative control: a synthetic legacy Infernal Flame node STILL triggers every Infernal Flame guard."""
    legacy_nid = 999_001
    fake_nodes = dict(gd.nodes)
    fake_nodes[legacy_nid] = {
        "id": legacy_nid,
        "name": "Pyromantic Pact",
        "ascendancyName": "Infernalist",
        "isNotable": True,
        "stats": [
            "Replaces Maximum Mana with Infernal Flame",
            "Take 100% of Maximum Life and Energy Shield as Fire Damage when Infernal Flame reaches maximum",
        ],
    }
    fake_gd = replace(gd, nodes=fake_nodes)

    # 1. Data extractor detects legacy Infernal Flame node and rejects it as 1.0 Pyromantic Pact
    assert has_pyromantic_pact(fake_gd, [legacy_nid]) is True
    assert has_pyromantic_pact_1_0(fake_gd, [legacy_nid]) is False

    # 2. _build_spec_dict and prune_unwitnessed_utility_groups strip Archmage / Mana Remnants / Mana Tempest
    cls = fake_gd.find_class("Witch")
    asc = fake_gd.find_ascendancy(cls, "Infernalist")
    spark = fake_gd.find_gem("Spark")
    archmage = fake_gd.find_gem("Archmage")
    mana_remnants = fake_gd.find_gem("Mana Remnants")
    gear = synthesize_gear_plan(fake_gd, spark, tier_name="endgame", char_level=95, ascendancy_name=asc.name)

    mt_group = {"label": "Empower (Mana Tempest)", "enabled": True, "gems": [{"name": "Mana Tempest"}]}
    spec_legacy = _build_spec_dict(
        cls, asc, 95, spark, [], [archmage, mana_remnants], gear, [legacy_nid], {},
        20, 20, dict(HONEST_BOSS_CONFIG), utility_groups=[mt_group], game_data=fake_gd,
    )
    legacy_gems = {
        str(g.get("name", ""))
        for grp in spec_legacy["skills"]
        for g in (grp.get("gems") or ())
    }
    assert "Archmage" not in legacy_gems
    assert "Mana Remnants" not in legacy_gems
    assert "Mana Tempest" not in legacy_gems

    pruned = prune_unwitnessed_utility_groups(
        [
            {"label": "Archmage", "gems": [{"name": "Archmage"}]},
            {"label": "Mana Remnants", "gems": [{"name": "Mana Remnants"}]},
            mt_group,
        ],
        {},
        game_data=fake_gd,
        has_infernal_flame=True,
        main_gem=spark,
    )
    assert pruned == []

    # 3. _pick_utility_skill_groups suppresses Mana Tempest when has_infernal_flame=True
    u_legacy = _pick_utility_skill_groups(
        fake_gd, spark, gem_level=20, gem_quality=20,
        spirit_gems=[], max_spirit=240, weapon_type=gear.weapon_type,
        offense_profile="hit_crit", ascendancy_name=asc.name, gear=gear,
        has_infernal_flame=True,
    )
    assert not any((g.get("gems") or [{}])[0].get("name") == "Mana Tempest" for g in u_legacy)

    # 4. site_exporter._reconstruct_spec_and_gear strips Archmage & Mana Remnants on legacy Infernal Flame
    entry = _dummy_entry(fake_gd, main_nodes=[], asc_nodes=[legacy_nid], spirit_gems=["Archmage", "Mana Remnants"])
    econ = EconomySnapshot(league="Test", fetched_at=0.0, source="test")
    rec_spec, _, _, _ = _reconstruct_spec_and_gear(
        fake_gd, econ, entry, "endgame", is_1b=False, eval_stats=None, include_exports=False, max_spirit=240,
    )
    rec_names = {
        str(g.get("name", ""))
        for grp in rec_spec["skills"]
        for g in (grp.get("gems") or ())
    }
    assert "Archmage" not in rec_names
    assert "Mana Remnants" not in rec_names
    assert "Mana Tempest" not in rec_names

    # 5. audit_site_exports STILL flags pyromantic_pact_mana_gem_clash on a synthetic Infernal Flame build XML
    xml_str = (
        f'<PathOfBuilding2>'
        f'<Build level="95" className="Witch" ascendClassName="Infernalist"/>'
        f'<Tree activeSpec="1"><Spec nodes="{legacy_nid}"/></Tree>'
        f'<Skills><Skill enabled="true" label="Main Skill" includeInFullDPS="true">'
        f'<Gem enabled="true" nameSpec="Spark"/></Skill>'
        f'<Skill enabled="true" label="Archmage"><Gem enabled="true" nameSpec="Archmage"/></Skill>'
        f'<Skill enabled="true" label="Mana Remnants"><Gem enabled="true" nameSpec="Mana Remnants"/></Skill>'
        f'</Skills><Items/><Config/>'
        f'</PathOfBuilding2>'
    )
    exports_dir = tmp_path / "legacy_builds"
    exports_dir.mkdir(parents=True, exist_ok=True)
    (exports_dir / "legacy_infernal_flame.json").write_text(
        json.dumps({"id": "legacy_infernal_flame", "pobCode": encode_pob_code(xml_str)}),
        encoding="utf-8",
    )
    rep_legacy = audit_site_exports(exports_dir, fake_gd)
    assert rep_legacy.violations.get("pyromantic_pact_mana_gem_clash"), (
        "Synthetic legacy Infernal Flame node must still trigger pyromantic_pact_mana_gem_clash"
    )

    # 6. Scoring STILL flags Infernal Flame + Mind Over Matter
    st_if = BuildStats.from_dict({
        "effectiveDPS": 200_000.0,
        "speed": 2.0,
        "life": 2500.0,
        "lifeUnreserved": 2500.0,
        "energyShield": 1000.0,
        "mana": 1500.0,
        "manaUnreserved": 1500.0,
        "mindOverMatterPct": 100.0,
        "hasInfernalFlame": True,
        "fireRes": 75.0,
        "coldRes": 75.0,
        "lightningRes": 75.0,
        "chaosRes": 50.0,
        "totalEHP": 30_000.0,
        "physMaxHit": 8000.0,
        "fireMaxHit": 20_000.0,
        "coldMaxHit": 20_000.0,
        "lightningMaxHit": 20_000.0,
        "chaosMaxHit": 15_000.0,
    })
    ev_if = EvaluationResult(
        ok=True, character_level=95, class_name="Witch", ascendancy_name="Infernalist",
        main_skill_name="Spark", used_passives=100, used_ascendancy=8, stats=st_if,
    )
    sc_if = score_evaluation(ev_if, BUDGET_TIERS["endgame"], spark, 5.0)
    assert any("Infernal Flame + Mind Over Matter" in v for v in sc_if.violations)


def test_optimizer_2a_payoff_ctx_and_standalone_spark_repeat_hooks(gd, monkeypatch):
    """Verify opt-in 2A payoff_ctx (CoEA exclusion, ailment seeding, group witness, joint value) and standalone Spark."""
    cls = gd.find_class("Sorceress")
    asc = gd.find_ascendancy(cls, "Stormweaver")
    spark = gd.find_gem("Spark")
    tier = BUDGET_TIERS["endgame"]
    gear = GearPlan([], 0, "Wand", "es_hybrid")

    # 1. Standalone Spark (payoff_ctx=None) values Prolonged Duration II via verified spark_repeat_hits
    class SparkRepeatMockWorker:
        def evaluate_spec(self, spec):
            return EvaluationResult.from_raw({
                "ok": True,
                "stats": {
                    "effectiveDPS": 1000.0, "speed": 3.0, "life": 2000.0,
                    "skillDuration": 2.0, "projectileSpeedMod": 2.5, "projectileCount": 12.0,
                },
            })

        def witness_groups(self):
            return []

        def score_supports(self, **kwargs):
            return {}

        def evaluate_skills_fast(self, skills, main_index, config):
            names = [g.get("name") for g in skills[main_index - 1]["gems"][1:]]
            # Prolonged Duration II leaves single-hit DPS identical (1000) but raises skillDuration 2.0 -> 3.6!
            dur = 3.6 if "Prolonged Duration II" in names else 2.0
            return EvaluationResult.from_raw({
                "ok": True,
                "stats": {
                    "effectiveDPS": 1000.0, "speed": 3.0, "life": 2000.0,
                    "skillDuration": dur, "projectileSpeedMod": 2.5, "projectileCount": 12.0,
                },
            })

    sups_sp, _ = optimize_support_gems(
        SparkRepeatMockWorker(), gd, cls, asc, 95, spark, [], gear, [], {}, tier,
        max_supports=1, candidate_limit=4, preferred_supports={"Prolonged Duration II"},
        screen_clear_supports=False,
    )
    assert [s.name for s in sups_sp] == ["Prolonged Duration II"]

    # 2. energy_meta payoff_ctx: passes include_group_witness=True, excludes NO_AILMENTS on CoEA,
    #    seeds ailment supports, and evaluates joint value via driver_payoff.evaluate_joint_value
    @dataclass
    class FakeJV:
        realized_dps: float
        sustained_dps: float

    seen_gw_flags: list[bool] = []
    seen_sups_evaluated: set[str] = set()

    class EnergyMetaMockWorker:
        def evaluate_spec(self, spec):
            return EvaluationResult.from_raw({"ok": True, "stats": {"effectiveDPS": 1000.0, "life": 2000.0}})

        def witness_groups(self):
            return []

        def score_supports(self, **kwargs):
            return {}

        def evaluate_skills_fast(self, skills, main_index, config=None, include_group_witness=False):
            seen_gw_flags.append(bool(include_group_witness))
            names = [g.get("name") for g in skills[main_index - 1]["gems"][1:]]
            seen_sups_evaluated.update(names)
            # Mark Overcharge (an ailment support) with extra DPS via joint value check
            dps = 1800.0 if any("shock" in (gd.support_gems_by_name[n].description or "").lower() for n in names if n in gd.support_gems_by_name) else 1000.0
            return EvaluationResult.from_raw({"ok": True, "stats": {"effectiveDPS": dps, "life": 2000.0}})

    fake_dp = types.ModuleType("poe2_engine.driver_payoff")
    fake_dp.evaluate_joint_value = lambda _gd, _gem, ev, _ctx, upkeep_mana=0.0: FakeJV(
        realized_dps=float(ev.stats.effective_dps) * 1.5,
        sustained_dps=float(ev.stats.effective_dps) * 1.5,
    )
    monkeypatch.setitem(sys.modules, "poe2_engine.driver_payoff", fake_dp)

    payoff_ctx = NS(kind="energy_meta", host_gem=gd.find_gem("Cast on Elemental Ailment"), needs_group_witness=True)
    sups_em, _ = optimize_support_gems(
        EnergyMetaMockWorker(), gd, cls, asc, 95, spark, [], gear, [], {}, tier,
        max_supports=1, candidate_limit=8, preferred_supports={"Elemental Focus"},
        payoff_ctx=payoff_ctx, screen_clear_supports=False,
    )
    assert any(seen_gw_flags), "include_group_witness=True must be forwarded when payoff_ctx.needs_group_witness is True"
    assert "Elemental Focus" not in seen_sups_evaluated, "NO_AILMENTS must be excluded when host is Cast on Elemental Ailment"
    assert len(sups_em) == 1


def test_optimizer_2d_clear_support_screen_hooks(gd, monkeypatch):
    """Verify 2D batch delta classification retains repeat-hit supports and invokes clear swap post-check cleanly."""
    cls = gd.find_class("Sorceress")
    asc = gd.find_ascendancy(cls, "Stormweaver")
    spark = gd.find_gem("Spark")
    tier = BUDGET_TIERS["endgame"]
    gear = GearPlan([], 0, "Wand", "es_hybrid")
    pd2 = gd.gems_by_name["Prolonged Duration II"]
    chain3 = gd.gems_by_name.get("Chain III") or gd.gems_by_name.get("Chain II") or gd.gems_by_name.get("Chain I")
    lm = gd.gems_by_name["Lightning Mastery"]
    la = gd.gems_by_name["Lightning Attunement"]
    assert pd2 is not None and chain3 is not None

    swap_calls: list[list[str]] = []

    fake_css = types.ModuleType("poe2_engine.clear_support_screen")

    def fake_classify(_gem, _base_stats, rows):
        out = []
        for row in rows.values():
            nm = str(row.get("name", ""))
            if nm == pd2.name:
                out.append(NS(
                    support_name=nm, is_repeat_hit_support=True,
                    is_coverage_support=False, pack_throughput_ratio=1.0,
                ))
            elif nm == chain3.name:
                out.append(NS(
                    support_name=nm, is_repeat_hit_support=False,
                    is_coverage_support=True, pack_throughput_ratio=1.80,
                ))
        return out

    def fake_swap(_worker, _gd, _spec, _gem, current_supports, coverage_cands, **_kwargs):
        swap_calls.append([c.name for c in coverage_cands])
        return ([current_supports[0], coverage_cands[0]], {"swapped": coverage_cands[0].name})

    fake_css.classify_support_row_deltas = fake_classify
    fake_css.screen_clear_support_swaps = fake_swap
    monkeypatch.setitem(sys.modules, "poe2_engine.clear_support_screen", fake_css)

    class BatchClearMockWorker:
        def evaluate_spec(self, spec):
            return EvaluationResult.from_raw({
                "ok": True,
                "stats": {
                    "effectiveDPS": 1000.0, "speed": 3.0, "life": 2000.0,
                    "skillDuration": 2.0, "projectileSpeedMod": 2.5, "projectileCount": 12.0,
                },
            })

        def witness_groups(self):
            return []

        def score_supports(self, **kwargs):
            # Both Prolonged Duration II and Chain report 1000.0 single-target DPS (<= 1.005 * base)
            return {
                "scores": {
                    pd2.id: {"name": pd2.name, "dps": 1000.0},
                    chain3.id: {"name": chain3.name, "dps": 950.0},
                }
            }

        def evaluate_skills_fast(self, skills, main_index, config=None):
            names = [g.get("name") for g in skills[main_index - 1]["gems"][1:]]
            dps = 1000.0
            if lm.name in names:
                dps *= 1.30
            if la.name in names:
                dps *= 1.25
            dur = 3.6 if pd2.name in names else 2.0
            return EvaluationResult.from_raw({
                "ok": True,
                "stats": {
                    "effectiveDPS": dps, "speed": 3.0, "life": 2000.0,
                    "skillDuration": dur, "projectileSpeedMod": 2.5, "projectileCount": 12.0,
                },
            })

    # With screen_clear_supports=True and no Set-2 clear skill:
    # - pd2 enters candidates via is_repeat_hit_support despite r_dps == 1000
    # - chain3 enters clear_candidates and triggers screen_clear_support_swaps!
    screen_log: list[dict] = []
    sups_swapped, _ = optimize_support_gems(
        BatchClearMockWorker(), gd, cls, asc, 95, spark, [], gear, [], {}, tier,
        max_supports=2, candidate_limit=2, screen_log=screen_log, screen_clear_supports=True,
    )
    assert pd2.name in screen_log[0]["shortlist"], "Repeat-hit support must not be dropped by raw DPS batch filter"
    assert swap_calls == [[chain3.name]]
    assert chain3.name in [s.name for s in sups_swapped]
    assert screen_log[0].get("clear_swap") == {"swapped": chain3.name}

    # Negative control: when a Set-2 Clear utility group is already present, clear swap post-check is skipped!
    swap_calls.clear()
    sups_set2, _ = optimize_support_gems(
        BatchClearMockWorker(), gd, cls, asc, 95, spark, [], gear, [], {}, tier,
        max_supports=2, candidate_limit=2,
        utility_groups=[{"label": "Set-2 Clear (Arc)", "enabled": True, "gems": [{"name": "Arc"}]}],
        screen_clear_supports=True,
    )
    assert swap_calls == [], "Must skip main-skill clear swap when a Set-2 Clear skill is already assigned"
    assert chain3.name not in [s.name for s in sups_set2]
