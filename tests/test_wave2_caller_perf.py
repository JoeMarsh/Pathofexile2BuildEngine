"""Bit-exact parity & fast-path unit/integration tests for Wave-2 P3 caller optimizations.

Covers:
- pob_runtime.py: witness_group_indices forwarding + PoBWorker.export_xml_fast() fallback/success
- tune_search.py: includeGroupWitness=False screen fix + score_passive_nodes/score_candidate_mods dedup
- energy_trigger.py: targeted witness_group_indices ({main, trigger, driver}) + look() memo cache + mock guard
- optimizer.py: targeted [partner_idx] witness_group_indices in _measure_primer_buildup_score / _primer_evaluator
- verifier.py: export_xml_fast() direct XML export + clean fallback + reverted-probe guard
- archive_reprice.py: non-witness probe flags & bit-exact socket/WS2 eval reuse
"""
from __future__ import annotations

import copy
import json
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from poe2_engine import (
    archive_reprice,
    energy_trigger as et,
    optimizer,
    trainer,
    tune_search,
    verifier,
)
from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import GameData, has_pyromantic_pact, load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.pob_runtime import (
    BuildStats,
    EvaluationResult,
    GroupWitness,
    PoBRuntimeError,
    PoBWorker,
)
from poe2_engine.synergy import get_synergy_graph
from test_saved_loadout import TRAP, econ, entry, gd  # noqa: F401


# ---------------------------------------------------------------------------
# 1. pob_runtime.py: witness_group_indices & export_xml_fast()
# ---------------------------------------------------------------------------
def test_pob_worker_witness_group_indices_payload_and_export_xml_fast():
    calls: list[tuple[str, str | None]] = []

    worker = object.__new__(PoBWorker)
    worker._has_export_xml_fast = None

    def fake_call(fn_name: str, arg: str | None = None):
        calls.append((fn_name, arg))
        if fn_name == "ENGINE_EXPORT_XML":
            return {"ok": True, "pobXml": "<PathOfBuilding2/>", "poe2BuildJson": '{"ok":1}'}
        return {"ok": True, "stats": {}}

    worker._call_json = fake_call  # type: ignore[method-assign]

    # Omit witnessGroupIndices when None or empty.
    spec = {"classId": 2, "nodes": [1], "skills": []}
    worker.evaluate_spec(spec)
    assert "witnessGroupIndices" not in json.loads(calls[-1][1] or "{}")
    worker.evaluate_spec(spec, witness_group_indices=[])
    assert "witnessGroupIndices" not in json.loads(calls[-1][1] or "{}")

    # Forward deduplicated 1-based witnessGroupIndices alongside includeGroupWitness=True without mutating caller spec.
    worker.evaluate_spec(spec, witness_group_indices=[1, 4, 1, 0, -2, 3])
    p_spec = json.loads(calls[-1][1] or "{}")
    assert p_spec["includeGroupWitness"] is True
    assert p_spec["witnessGroupIndices"] == [1, 4, 3]
    assert "witnessGroupIndices" not in spec and "includeGroupWitness" not in spec

    # evaluate_skills_fast
    worker.evaluate_skills_fast([{"gems": []}], 1, None, include_group_witness=False)
    p_sf0 = json.loads(calls[-1][1] or "{}")
    assert "witnessGroupIndices" not in p_sf0 and "includeGroupWitness" not in p_sf0

    worker.evaluate_skills_fast([{"gems": []}], 1, None, witness_group_indices=(2, 5, 2))
    p_sf1 = json.loads(calls[-1][1] or "{}")
    assert p_sf1["includeGroupWitness"] is True
    assert p_sf1["witnessGroupIndices"] == [2, 5]

    # evaluate_tree_fast
    worker.evaluate_tree_fast(2, 1, [10], witness_group_indices=[1])
    p_tf = json.loads(calls[-1][1] or "{}")
    assert p_tf["includeGroupWitness"] is True
    assert p_tf["witnessGroupIndices"] == [1]

    # export_xml_fast success
    xml, jtxt = worker.export_xml_fast(export_name="TestBuild", include_poe2_json=True)
    assert xml == "<PathOfBuilding2/>" and jtxt == '{"ok":1}'
    assert worker._has_export_xml_fast is True
    p_exp = json.loads(calls[-1][1] or "{}")
    assert p_exp["includePoe2BuildJson"] is True
    assert p_exp["exportName"] == "TestBuild"

    # export_xml_fast missing Lua function caches unavailability and falls back cleanly.
    worker2 = object.__new__(PoBWorker)
    worker2._has_export_xml_fast = None
    nil_calls = 0

    def missing_call(fn_name: str, arg: str | None = None):
        nonlocal nil_calls
        nil_calls += 1
        raise PoBRuntimeError("Lua error in ENGINE_EXPORT_XML: attempt to call a nil value")

    worker2._call_json = missing_call  # type: ignore[method-assign]
    assert worker2.export_xml_fast() == ("", "")
    assert worker2._has_export_xml_fast is False
    # Second call short-circuits without hitting Lua again.
    assert worker2.export_xml_fast() == ("", "")
    assert nil_calls == 1


# ---------------------------------------------------------------------------
# 2. tune_search.py: leaked includeGroupWitness fix + score_nodes dedup
# ---------------------------------------------------------------------------
def test_spec_evaluator_blocks_leaked_group_witness_and_honors_required_witnesses():
    seen_spec_gw: list[bool] = []
    seen_fast_calls: list[tuple[str, dict]] = []
    ev_ok = NS(ok=True, stats=BuildStats.from_dict({"effectiveDPS": 1000.0}), group_witnesses=[])

    class RecWorker:
        def evaluate_spec(self, spec):
            seen_spec_gw.append(bool(spec.get("includeGroupWitness")))
            return ev_ok

        def evaluate_tree_fast(self, *args, **kwargs):
            seen_fast_calls.append(("tree", dict(kwargs)))
            return ev_ok

        def evaluate_skills_fast(self, skills, main_group=1, config=None, **kwargs):
            seen_fast_calls.append(("skills", dict(kwargs)))
            return ev_ok

    base = dict(
        classId=2, ascendancyId=1, level=95,
        items=[dict(slot="Ring 1", raw="Rarity: RARE\nA")],
        nodes=[1, 2], attributeChoices={}, weaponSets={},
        skills=[dict(gems=[dict(name="Arc"), dict(name="Heft")])],
        mainSocketGroup=1, config={"enemyLevel": 82},
        includeGroupWitness=True,  # leaked from restore_priced_build!
    )
    evaluator = tune_search._SpecEvaluator(RecWorker(), include_group_witness=False)
    evaluator.evaluate(base)
    evaluator.evaluate(dict(base, items=[dict(slot="Ring 1", raw="Rarity: RARE\nB")]))
    evaluator.evaluate(dict(base, items=[dict(slot="Ring 1", raw="Rarity: RARE\nB")], nodes=[1, 3]))
    evaluator.evaluate(dict(base, items=[dict(slot="Ring 1", raw="Rarity: RARE\nB")], nodes=[1, 3],
                            skills=[dict(gems=[dict(name="Arc"), dict(name="Controlled Destruction")])]))
    assert seen_spec_gw == [False, False]
    assert seen_fast_calls[0][0] == "tree" and not seen_fast_calls[0][1].get("include_group_witness")
    assert seen_fast_calls[1][0] == "skills" and not seen_fast_calls[1][1].get("include_group_witness")

    # When witnesses ARE required (e.g. untimed_ratio < 1.0 or mult > 1.0 without granted), GW=True is preserved.
    assert tune_search._needs_screen_witnesses(
        NS(evaluation=NS(stats=BuildStats.from_dict({})), mult=1.0, encounter=NS(granted=None))
    ) is False
    assert tune_search._needs_screen_witnesses(
        NS(evaluation=NS(stats=BuildStats.from_dict({"timedPart": True})), mult=1.0, encounter=NS(granted=None))
    ) is True
    assert tune_search._needs_screen_witnesses(
        NS(evaluation=NS(stats=BuildStats.from_dict({})), mult=1.4, encounter=NS(granted=None))
    ) is True
    assert tune_search._needs_screen_witnesses(
        NS(evaluation=NS(stats=BuildStats.from_dict({})), mult=1.4, encounter=NS(granted=ev_ok))
    ) is False

    seen_spec_gw.clear()
    seen_fast_calls.clear()
    ev_req = tune_search._SpecEvaluator(RecWorker(), include_group_witness=True)
    ev_req.evaluate(base)
    ev_req.evaluate(dict(base, nodes=[1, 9]))
    assert seen_spec_gw == [True]
    assert seen_fast_calls == [("tree", {"attribute_choices": {}, "weapon_sets": {}, "active_weapon_set": None,
                                         "include_exports": False, "include_group_witness": True})]
    # ensure_loaded never requests witnesses.
    ev_req.ensure_loaded(dict(base, items=[dict(slot="Ring 1", raw="Rarity: RARE\nC")]))
    assert seen_spec_gw[-1] is False


def test_wither_aura_does_not_leak_group_witness(gd):  # noqa: F811
    spec = trainer.saved_priced_spec(entry(TRAP))
    spec["includeGroupWitness"] = True
    spec["skills"] = [g for g in spec["skills"] if g["gems"][0]["name"] != "Withering Presence"]
    seen: list[bool] = []
    worker = NS(
        evaluate_spec=lambda s: (
            seen.append(bool(s.get("includeGroupWitness"))),
            NS(stats=BuildStats.from_dict(dict(effectiveDPS=100.0, totalDotDPS=80.0, spiritUnreserved=40.0))),
        )[1]
    )
    b = NS(tier=NS(gem_level=20, gem_quality=20, character_level=95), gem=gd.find_gem("Viper Strike"))
    assert tune_search._wither_aura(worker, gd, b, spec) is not None
    assert seen == [False]


def test_score_nodes_dedup_merges_anoint_and_tree_edits_with_bit_exact_output(gd, pob_worker):  # noqa: F811
    spec = trainer.saved_priced_spec(entry(TRAP))
    tier = BUDGET_TIERS["endgame"]

    # Baseline: direct uncached calls to pob_worker (2 separate ENGINE_SCORE_NODES RPCs).
    assert pob_worker.evaluate_spec(dict(spec, includeExports=False, includeGroupWitness=False)).ok
    ref_anoint = list(tune_search._anoint_edits(pob_worker, gd, spec, tier))
    ref_tree = list(tune_search._tree_edits(pob_worker, gd, spec))

    # Optimized: _SpecEvaluator + _prefetch_number_scores merges both into 1 RPC, and a 2nd round makes 0 RPCs!
    node_rpc_calls: list[tuple[int, bool]] = []

    class CountingProxy:
        def __init__(self, inner):
            self._inner = inner

        def score_passive_nodes(self, node_ids=None, **kwargs):
            node_rpc_calls.append((len(node_ids or ()), bool(kwargs.get("include_allocated", True))))
            return self._inner.score_passive_nodes(node_ids=node_ids, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    proxy = CountingProxy(pob_worker)
    evaluator = tune_search._SpecEvaluator(proxy, include_group_witness=False)
    assert evaluator.evaluate(spec).ok

    tune_search._prefetch_number_scores(evaluator, gd, spec, tier)
    opt_anoint = list(tune_search._anoint_edits(evaluator, gd, spec, tier))
    opt_tree = list(tune_search._tree_edits(evaluator, gd, spec))
    assert len(node_rpc_calls) == 1, f"Expected 1 merged score_passive_nodes call, got {node_rpc_calls}"

    # Second round on unchanged spec hits cache with 0 additional RPCs!
    tune_search._prefetch_number_scores(evaluator, gd, spec, tier)
    opt_anoint_2 = list(tune_search._anoint_edits(evaluator, gd, spec, tier))
    opt_tree_2 = list(tune_search._tree_edits(evaluator, gd, spec))
    assert len(node_rpc_calls) == 1

    # Exact bit-for-bit parity on edit lists (sorted by canonical key).
    key_fn = lambda row: (row[1], row[2], round(row[0], 10))
    assert sorted(opt_anoint, key=key_fn) == sorted(ref_anoint, key=key_fn)
    assert sorted(opt_tree, key=key_fn) == sorted(ref_tree, key=key_fn)
    assert sorted(opt_anoint_2, key=key_fn) == sorted(ref_anoint, key=key_fn)
    assert sorted(opt_tree_2, key=key_fn) == sorted(ref_tree, key=key_fn)


# ---------------------------------------------------------------------------
# 3. energy_trigger.py: targeted witness_group_indices + look() memo + parity
# ---------------------------------------------------------------------------
def test_energy_trigger_witness_indices_and_mock_worker_guard(gd, monkeypatch):  # noqa: F811
    def grp(name, label="", **kw):
        g = gd.gems_by_name[name]
        return dict(label=label or name, enabled=True, includeInFullDPS=False,
                    gems=[dict(id=g.id, name=g.name, level=20, quality=0)]) | kw

    coea = gd.gems_by_name["Cast on Elemental Ailment"]
    comet = gd.gems_by_name["Comet"]
    trig_grp = dict(
        label=f"{et.LABEL}Comet by Cast on Elemental Ailment)",
        enabled=True,
        includeInFullDPS=False,
        mainActiveSkill=2,
        gems=[
            dict(id=coea.id, name=coea.name, level=20, quality=0),
            dict(id=comet.id, name=comet.name, level=20, quality=0),
        ],
    )
    # 10-group Spark spec: main + 4 spirit auras + curse + blink + clear + driver + trigger
    skills = [
        grp("Spark", "Main Skill", includeInFullDPS=True),       # 1
        grp("Archmage"),                                         # 2 (spirit)
        grp("Elemental Conflux"),                                # 3 (spirit)
        grp("Convalescence"),                                    # 4 (spirit)
        grp("Mana Remnants"),                                    # 5 (spirit)
        grp("Elemental Weakness"),                               # 6 (curse)
        grp("Blink"),                                            # 7 (spirit/travel)
        grp("Frost Bomb", "Clear (Frost Bomb)"),                 # 8 (disallowed clear label)
        grp("Arc", f"{et.DRIVER_LABEL}Arc)"),                    # 9 (explicit driver)
        trig_grp,                                                # 10 (host trigger)
    ]
    spec = dict(mainSocketGroup=1, skills=skills)
    assert et._witness_indices_for_trial(gd, spec, one_button=True) == [1, 10]
    assert et._witness_indices_for_trial(gd, spec, one_button=False) == [1, 9, 10]

    # Existing eligible secondary player skill (non-clear) MUST be included in 2-button mode so zero drift!
    skills_with_secondary = list(skills)
    skills_with_secondary[7] = grp("Frost Bomb", "Combo (Frost Bomb)")
    assert et._witness_indices_for_trial(gd, dict(mainSocketGroup=1, skills=skills_with_secondary), one_button=False) == [1, 8, 9, 10]
    assert et._witness_indices_for_trial(gd, dict(mainSocketGroup=1, skills=skills_with_secondary), one_button=True) == [1, 10]

    # Verify trials() passes targeted witness_group_indices on real-signature worker and memoizes duplicates.
    spark = gd.find_gem("Spark")
    base_spec = dict(
        mainSocketGroup=1,
        items=[],
        config=dict(HONEST_BOSS_CONFIG),
        includeGroupWitness=True,
        skills=[
            grp("Spark", "Main Skill", includeInFullDPS=True),
            grp("Convalescence"),
            grp("Elemental Weakness"),
            grp("Blink"),
        ],
    )
    seen_spec_gw: list[bool] = []
    seen_witness_indices: list[list[int] | None] = []
    ev_stub = NS(
        ok=True,
        stats=BuildStats.from_dict({"effectiveDPS": 1000.0, "speed": 2.0, "spiritUnreserved": 120.0}),
        group_witnesses=[],
        active_weapon_set=1,
    )

    class TargetedWorker:
        def evaluate_spec(self, s):
            seen_spec_gw.append(bool(s.get("includeGroupWitness")))
            return ev_stub

        def evaluate_skills_fast(self, skills, main_group=1, config=None, include_group_witness=False,
                                 include_exports=False, witness_group_indices=None):
            seen_witness_indices.append(list(witness_group_indices) if witness_group_indices else None)
            return ev_stub

    monkeypatch.setattr(et, "open_rule", lambda **kw: True)
    monkeypatch.setattr(et, "HOSTS", ("Cast on Elemental Ailment", "Cast on Critical"))
    orig_is_payload = et.is_payload
    monkeypatch.setattr(et, "is_payload", lambda g_d, g: bool(g and g.name in ("Comet", "Arc") and orig_is_payload(g_d, g)))
    list(et.trials(TargetedWorker(), gd, NS(gem=spark, tier=NS(character_level=95, gem_level=20, gem_quality=0)), base_spec))
    assert seen_spec_gw == [False]
    # plain -> [1] (evaluated ONCE and memo-reused on 2nd host!); hosted Comet/Arc -> [1, 5] (skips Convalescence/Curse/Blink!)
    assert seen_witness_indices[0] == [1]
    assert all(wi == [1, 5] for wi in seen_witness_indices[1:])
    # 1 plain (shared across both hosts via memo cache!) + 2 payloads * 2 hosts = 5 total (instead of 6 without memo!)
    assert len(seen_witness_indices) == 5


def test_energy_trigger_live_pob_targeted_witness_zero_drift(gd, pob_worker):  # noqa: F811
    cls = next(c for c in gd.classes.values() if c.name == "Sorceress")
    ed = gd.find_gem("Essence Drain")
    spark = gd.find_gem("Spark")
    coea = gd.find_gem("Cast on Elemental Ailment")
    comet = gd.find_gem("Comet")
    conv = gd.find_gem("Convalescence")
    curse = gd.find_gem("Elemental Weakness")
    items = [
        dict(
            slot="Weapon 1",
            raw=(
                "Rarity: RARE\nTest Staff\nRoaring Staff\nImplicits: 0\n"
                "80% more Spell Damage\n"
                "+4 to Level of all Spell Skills\n"
                "300% increased chance to Shock\n"
                "200% increased Mana Regeneration Rate\n"
                "+1200 to maximum Mana\n"
                "+150 to Spirit"
            ),
        )
    ]
    skills = [
        dict(label="Essence Drain", enabled=True, includeInFullDPS=True,
             gems=[dict(id=ed.id, name=ed.name, level=20, quality=0, statSet=2)]),
        dict(label="Convalescence", enabled=True, includeInFullDPS=False,
             gems=[dict(id=conv.id, name=conv.name, level=20, quality=0)]),
        dict(label="Elemental Weakness", enabled=True, includeInFullDPS=False,
             gems=[dict(id=curse.id, name=curse.name, level=20, quality=0)]),
        dict(label=f"{et.DRIVER_LABEL}Spark)", enabled=True, includeInFullDPS=False,
             gems=[dict(id=spark.id, name=spark.name, level=20, quality=0)]),
        dict(label=f"{et.LABEL}Comet by Cast on Elemental Ailment)", enabled=True, includeInFullDPS=False,
             mainActiveSkill=2, pinMainActiveSkill=True,
             gems=[dict(id=coea.id, name=coea.name, level=20, quality=0),
                   dict(id=comet.id, name=comet.name, level=20, quality=0)]),
    ]
    spec = dict(classId=cls.id, level=95, nodes=[], items=items, skills=skills,
                mainSocketGroup=1, config=dict(HONEST_BOSS_CONFIG))
    assert pob_worker.evaluate_spec(dict(spec, includeExports=False, includeGroupWitness=False)).ok

    ev_full = pob_worker.evaluate_skills_fast(skills, 1, None, include_group_witness=True)
    wi = et._witness_indices_for_trial(gd, spec, one_button=False)
    assert wi == [1, 4, 5]
    ev_targeted = pob_worker.evaluate_skills_fast(skills, 1, None, include_group_witness=True, witness_group_indices=wi)

    assert et._value(gd, ed, ev_targeted, False) == et._value(gd, ed, ev_full, False)
    assert et.paid_stats(gd, ed, ev_targeted, ev_targeted.stats, one_button=False) == et.paid_stats(
        gd, ed, ev_full, ev_full.stats, one_button=False
    )


# ---------------------------------------------------------------------------
# 4. optimizer.py: _measure_primer_buildup_score & _primer_evaluator targeted witness
# ---------------------------------------------------------------------------
def test_primer_evaluator_passes_targeted_partner_witness_and_guards_mocks():
    seen_fast: list[tuple[tuple, dict]] = []
    seen_spec: list[dict] = []
    ev_ok = NS(ok=True, group_witnesses=[GroupWitness(3, "Partner", "Frost Bomb", speed=1.5)])

    class TargetedWorker:
        def evaluate_spec(self, spec):
            seen_spec.append(dict(spec))
            return ev_ok

        def evaluate_skills_fast(self, skills, main_group=1, config=None, include_group_witness=False,
                                 witness_group_indices=None):
            seen_fast.append(((main_group, include_group_witness), {"witness_group_indices": witness_group_indices}))
            return ev_ok

    ev_fn = optimizer._primer_evaluator(TargetedWorker())
    grp_main = {"gems": [{"name": "Arc"}]}
    grp_aura = {"gems": [{"name": "Archmage"}]}
    grp_partner = {"gems": [{"name": "Frost Bomb"}, {"name": "A"}]}
    spec = {
        "skills": [grp_main, grp_aura, grp_partner],
        "mainSocketGroup": 1,
        "config": {},
        "nodes": [1],
        "includeGroupWitness": True,
        "witnessGroupIndices": [3],
    }
    assert optimizer._partner_witness_index(spec["skills"], "frost bomb") == 3
    ev_fn(spec)
    grp_partner["gems"][1] = {"name": "B"}
    ev_fn(spec)
    assert seen_spec[0]["witnessGroupIndices"] == [3]
    assert seen_fast == [((1, True), {"witness_group_indices": [3]})]

    # Narrow mock without witness_group_indices parameter must NOT raise TypeError.
    narrow_calls = []

    class NarrowWorker:
        def evaluate_spec(self, s):
            return ev_ok

        def evaluate_skills_fast(self, skills, main_group=1, config=None, include_group_witness=False):
            narrow_calls.append(include_group_witness)
            return ev_ok

    narrow_fn = optimizer._primer_evaluator(NarrowWorker())
    narrow_fn(spec)
    grp_partner["gems"][1] = {"name": "C"}
    narrow_fn(spec)
    assert narrow_calls == [True]


def test_optimize_partner_supports_live_pob_targeted_witness_zero_drift(gd, pob_worker):  # noqa: F811
    tier = BUDGET_TIERS["endgame"]
    cls = next(c for c in gd.classes.values() if c.name == "Mercenary")
    asc = next(a for a in cls.ascendancies if a.name == "Tactician")
    main_gem = gd.find_gem("Fragmentation Rounds")
    partner_gem = gd.find_gem("Permafrost Bolts")
    cp = get_synergy_graph(gd).resolve_combo_partner(main_gem, one_button=False, preferred_partner=partner_gem.name)
    assert cp is not None and not cp.include_partner_in_full_dps

    gear = synthesize_gear_plan(gd, main_gem, tier_name=tier.rare_tier, char_level=tier.character_level, ascendancy_name=asc.name)
    main_sups = [gd.gems_by_name[n] for n in ("Heft", "Rapid Attacks II") if n in gd.gems_by_name]
    spirits = [gd.gems_by_name[n] for n in ("Herald of Ice", "Wind Dancer") if n in gd.gems_by_name]
    util = [
        dict(label=f"Combo ({partner_gem.name})", enabled=True, includeInFullDPS=False,
             gems=[dict(id=partner_gem.id, name=partner_gem.name, level=tier.gem_level, quality=tier.gem_quality)])
    ]
    cfg = optimizer.infer_earned_config(HONEST_BOSS_CONFIG, main_gem, spirits, util, combo_pair=cp, supports=main_sups, gear=gear)

    # Record targeted witness_group_indices during real optimize_partner_supports.
    recorded_wi: list[list[int]] = []

    class RecProxy:
        def __init__(self, inner, *, strip_wi: bool = False):
            self._inner = inner
            self._strip_wi = strip_wi

        def evaluate_spec(self, spec, *, witness_group_indices=None):
            if self._strip_wi:
                spec = dict(spec)
                spec.pop("witnessGroupIndices", None)
                return self._inner.evaluate_spec(spec)
            return self._inner.evaluate_spec(spec, witness_group_indices=witness_group_indices)

        def evaluate_skills_fast(self, skills, main_socket_group=1, config=None, include_group_witness=False,
                                 include_exports=False, witness_group_indices=None):
            if witness_group_indices:
                recorded_wi.append(list(witness_group_indices))
            return self._inner.evaluate_skills_fast(
                skills, main_socket_group, config,
                include_group_witness=include_group_witness,
                include_exports=include_exports,
                witness_group_indices=None if self._strip_wi else witness_group_indices,
            )

        def __getattr__(self, name):
            return getattr(self._inner, name)

    targeted_proxy = RecProxy(pob_worker, strip_wi=False)
    full_proxy = RecProxy(pob_worker, strip_wi=True)
    sups_t, _, ev_t = optimizer.optimize_partner_supports(
        targeted_proxy, gd, cls, asc, main_gem, main_sups, spirits, gear,
        [cls.start_node_id], {}, tier, cp, cfg, copy.deepcopy(util), candidate_limit=8,
    )
    sups_f, _, ev_f = optimizer.optimize_partner_supports(
        full_proxy, gd, cls, asc, main_gem, main_sups, spirits, gear,
        [cls.start_node_id], {}, tier, cp, cfg, copy.deepcopy(util), candidate_limit=8,
    )
    assert recorded_wi, "Expected targeted witness_group_indices during primer buildup scan"
    assert all(len(wi) == 1 and wi[0] >= 2 for wi in recorded_wi)
    assert sups_t == sups_f
    assert ev_t.stats.effective_dps == ev_f.stats.effective_dps


def test_spec_node_flags_matches_direct_scan(gd):  # noqa: F811
    bm_id = next((int(nid) for nid, nd in gd.nodes.items() if str(nd.get("name", "")).strip().lower() == "blood magic"), None)
    ci_id = next((int(nid) for nid, nd in gd.nodes.items() if str(nd.get("name", "")).strip().lower() == "chaos inoculation"), None)
    assert bm_id is not None and ci_id is not None
    assert optimizer._spec_node_flags(gd, [bm_id]) == (has_pyromantic_pact(gd, [bm_id]), True, False)
    assert optimizer._spec_node_flags(gd, [ci_id]) == (has_pyromantic_pact(gd, [ci_id]), False, True)
    assert optimizer._spec_node_flags(gd, [bm_id, ci_id]) == (has_pyromantic_pact(gd, [bm_id, ci_id]), True, True)
    # Synthetic mock GameData (non-GameData instance) works cleanly too.
    fake_gd = NS(nodes={1: {"name": "Blood Magic", "stats": ["Spend Life instead of Mana"]},
                        2: {"name": "Old Pact", "stats": ["Infernal Flame replaces maximum Mana"]}})
    assert optimizer._spec_node_flags(fake_gd, [1, 2]) == (True, True, False)


# ---------------------------------------------------------------------------
# 5. verifier.py: export_xml_fast() direct export & fallback parity
# ---------------------------------------------------------------------------
def test_verifier_uses_export_xml_fast_and_falls_back_cleanly(gd, pob_worker):  # noqa: F811
    spec = trainer.saved_priced_spec(entry(TRAP))
    gem = gd.find_gem(entry(TRAP).main_skill)
    tier = BUDGET_TIERS["endgame"]

    # First obtain exact reference XML + report via fallback path (export_xml_fast disabled).
    class FallbackWorker:
        def __init__(self, inner):
            self._inner = inner
            self.eval_export_calls = 0

        def export_xml_fast(self, *, export_name=None, include_poe2_json=False):
            return "", ""

        def evaluate_skills_fast(self, *args, **kwargs):
            if kwargs.get("include_exports"):
                self.eval_export_calls += 1
            return self._inner.evaluate_skills_fast(*args, **kwargs)

        def evaluate_spec(self, s, **kwargs):
            if s.get("includeExports"):
                self.eval_export_calls += 1
            return self._inner.evaluate_spec(s, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    fb_worker = FallbackWorker(pob_worker)
    evid_fb: dict = {}
    rep_fb = verifier.verify_build_spec(
        fb_worker, gd, spec, gem, tier=tier, inspect_roundtrip_xml=True, inspection_evidence=evid_fb,
    )
    assert rep_fb.valid and rep_fb.xml_roundtrip_checked and rep_fb.xml_roundtrip_ok
    assert fb_worker.eval_export_calls == 1
    ref_xml = evid_fb["xml"]
    assert ref_xml and "<PathOfBuilding2>" in ref_xml

    # Now simulate ENGINE_EXPORT_XML returning the exact XML directly: verify ZERO redundant include_exports evals!
    class FastXmlWorker:
        def __init__(self, inner, xml_payload: str):
            self._inner = inner
            self._xml = xml_payload
            self.export_fast_calls = 0
            self.eval_export_calls = 0

        def export_xml_fast(self, *, export_name=None, include_poe2_json=False):
            self.export_fast_calls += 1
            assert include_poe2_json is False
            return self._xml, ""

        def evaluate_skills_fast(self, *args, **kwargs):
            if kwargs.get("include_exports"):
                self.eval_export_calls += 1
            return self._inner.evaluate_skills_fast(*args, **kwargs)

        def evaluate_spec(self, s, **kwargs):
            if s.get("includeExports"):
                self.eval_export_calls += 1
            return self._inner.evaluate_spec(s, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    fast_worker = FastXmlWorker(pob_worker, ref_xml)
    evid_fast: dict = {}
    rep_fast = verifier.verify_build_spec(
        fast_worker, gd, spec, gem, tier=tier, inspect_roundtrip_xml=True, inspection_evidence=evid_fast,
    )
    assert fast_worker.export_fast_calls == 1
    assert fast_worker.eval_export_calls == 0
    assert evid_fast["xml"] == ref_xml
    assert rep_fast == rep_fb

    # Also run live PoBWorker directly (works whether P1's ENGINE_EXPORT_XML is present or falls back!).
    evid_live: dict = {}
    rep_live = verifier.verify_build_spec(
        pob_worker, gd, spec, gem, tier=tier, inspect_roundtrip_xml=True, inspection_evidence=evid_live,
    )
    assert rep_live == rep_fb
    assert evid_live["xml"] == ref_xml
    # When P1's ENGINE_EXPORT_XML is active, verify include_poe2_json=True also returns valid JSON!
    if pob_worker._has_export_xml_fast:
        assert pob_worker.evaluate_spec(dict(spec, includeExports=False, includeGroupWitness=False)).ok
        xml_fast, poe2_fast = pob_worker.export_xml_fast(include_poe2_json=True)
        assert "<PathOfBuilding2>" in xml_fast
        assert poe2_fast and json.loads(poe2_fast)


def test_verifier_skips_export_xml_fast_after_reverted_shock_probe(gd):  # noqa: F811
    """If a speculative Shock probe fails and reverts work_spec, verifier must NOT export stale XML."""
    arc = gd.find_gem("Arc")
    spec = dict(
        classId=4, ascendancyId=1, level=95, nodes=[], items=[],
        mainSocketGroup=1, config=dict(HONEST_BOSS_CONFIG),
        skills=[dict(label="Arc", enabled=True, includeInFullDPS=True,
                     gems=[dict(id=arc.id, name=arc.name, level=20, quality=0)])],
    )
    export_fast_calls = 0
    eval_export_calls = 0

    base_st_neutral = BuildStats.from_dict(dict(
        effectiveDPS=10000.0, speed=2.0, shockChance=0.0, mana=500.0, manaUnreserved=500.0,
        manaRegen=100.0, life=3000.0, str=50, dex=50, int=150,
    ))
    base_st_witnessed = BuildStats.from_dict(dict(
        effectiveDPS=12000.0, speed=2.0, shockChance=100.0, mana=500.0, manaUnreserved=500.0,
        manaRegen=100.0, life=3000.0, str=50, dex=50, int=150,
    ))
    gw_neutral = [GroupWitness(1, "Arc", "Arc", speed=2.0, shock_chance=0.0)]
    gw_witnessed = [GroupWitness(1, "Arc", "Arc", speed=2.0, shock_chance=100.0)]
    xml_ok = '<PathOfBuilding2><Tree activeSpec="1"><Spec nodes=""/></Tree></PathOfBuilding2>'

    class RevertedShockWorker:
        def evaluate_spec(self, s):
            return EvaluationResult(True, 95, "Sorceress", "Stormweaver", "Arc", 0, 0,
                                    base_st_neutral, group_witnesses=gw_neutral)

        def evaluate_skills_fast(self, skills, main_group=1, config=None,
                                 include_group_witness=False, include_exports=False):
            nonlocal eval_export_calls
            if include_exports:
                eval_export_calls += 1
                assert not (config or {}).get("conditionEnemyShocked")
                return EvaluationResult(True, 95, "Sorceress", "Stormweaver", "Arc", 0, 0,
                                        base_st_witnessed, pob_xml=xml_ok)
            if (config or {}).get("conditionEnemyShocked"):
                # Speculative shock probe fails -> work_spec reverts, worker state does NOT match work_spec!
                return EvaluationResult(False, 0, "", "", "", 0, 0, BuildStats.from_dict({}), error="shock_probe_fail")
            return EvaluationResult(True, 95, "Sorceress", "Stormweaver", "Arc", 0, 0,
                                    base_st_witnessed, group_witnesses=gw_witnessed)

        def export_xml_fast(self, *, export_name=None, include_poe2_json=False):
            nonlocal export_fast_calls
            export_fast_calls += 1
            return "<STALE/>", ""

        def inspect_xml(self, xml_text, include_group_witness=False):
            assert xml_text == xml_ok
            return {"ok": True, "inspection": {}, "stats": {"effectiveDPS": 12000.0, "str": 50, "dex": 50, "int": 150}}

    evid: dict = {}
    rep = verifier.verify_build_spec(
        RevertedShockWorker(), gd, spec, arc, inspect_roundtrip_xml=True, inspection_evidence=evid,
    )
    assert rep.valid and rep.xml_roundtrip_checked and rep.xml_roundtrip_ok
    assert export_fast_calls == 0
    assert eval_export_calls == 1
    assert evid["xml"] == xml_ok


# ---------------------------------------------------------------------------
# 6. archive_reprice.py: non-witness flags & live bit-exact parity
# ---------------------------------------------------------------------------
def test_archive_reprice_non_witness_probes_strip_leaked_gw():
    seen: list[tuple[int, bool, bool]] = []
    stats = BuildStats.from_dict({})

    def eval_spec(s):
        seen.append((int(s.get("mainSocketGroup") or 1), bool(s.get("includeGroupWitness")), bool(s.get("includeExports"))))
        return NS(ok=True, active_weapon_set=int(s.get("activeWeaponSet") or 1), stats=stats)

    worker = NS(evaluate_spec=eval_spec)
    spec = dict(
        mainSocketGroup=1,
        includeGroupWitness=True,
        includeExports=True,
        skills=[
            dict(set2=False, gems=[dict(name="Summon Spectre")]),
            dict(set2=True, gems=[dict(name="Grim Feast")]),
        ],
    )
    assert archive_reprice._set_two_clear(worker, spec) is None
    assert seen == [(2, False, False)]


import os
_REPO_ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_V320 = Path(
    os.environ.get("POE2_BENCH_ARCHIVE_V320")
    or next(
        (p / "build/phase-a2-defects/release/v320/tuned/map_elites_endgame.json" for p in (_REPO_ROOT, *_REPO_ROOT.parents)
         if (p / "build/phase-a2-defects/release/v320/tuned/map_elites_endgame.json").is_file()),
        _REPO_ROOT / "build/phase-a2-defects/release/v320/tuned/map_elites_endgame.json",
    )
)


@pytest.mark.skipif(not ARCHIVE_V320.is_file(), reason="local v320 tuned archive not present")
def test_archive_reprice_socket_measured_reuse_is_bit_exact(gd, econ, pob_worker):  # noqa: F811
    data = json.loads(ARCHIVE_V320.read_text(encoding="utf-8-sig"))
    for key in ("Ritualist::Explosive Spear", "Acolyte of Chayula::Comet"):
        raw = data["archetypes"][key]
        a = trainer.ArchiveEntry.from_dict(raw)
        b = archive_reprice.restore_priced_build(pob_worker, gd, econ, a)
        assert b.pricing == "socket" and b.report.valid and b.report.xml_roundtrip_ok
        # Compare restored b.evaluation against a fresh full worker.evaluate_spec(b.spec) — must be bit-exact!
        fresh = pob_worker.evaluate_spec(b.spec)
        assert fresh.ok
        assert b.evaluation.stats.effective_dps == pytest.approx(fresh.stats.effective_dps, rel=0.0, abs=1e-9)
        assert b.evaluation.stats.total_ehp == pytest.approx(fresh.stats.total_ehp, rel=0.0, abs=1e-9)
        assert b.evaluation.stats.current_rage == fresh.stats.current_rage
        assert len(b.evaluation.group_witnesses) == len(fresh.group_witnesses)
