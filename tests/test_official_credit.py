"""M3: favourable effects priced outside the proxy pricer need a verified rule. Hypotheses, unknown
and disproved rules earn nothing in official evaluation, and every decision is traceable."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from poe2_engine import mechanic_primitives as mp
from poe2_engine import official_credit, sim
from poe2_engine.data_extractor import load_game_data
from poe2_engine.research_search import ASSUMPTIONS, experiment
from poe2_engine.scoring import honest_meta_dps_multiplier
from poe2_engine.sim import simulate_build_suite, simulate_map_suite
from test_sim_v3 import _make_eval, _make_stats

REGISTRY = Path(mp.__file__).with_name("verified_interactions.json")
OBSERVED = [{"kind": "observed", "namespace": "observation", "source": "fixture recording", "conditions": "fixture"}]


def _support(part):
    part.update(state="supported", evidence=OBSERVED)


NAME_RULES = {
    "mirage archer": ("mirage_archer_uptime_credit", 1.30),
    "projected mirage": ("mirage_archer_uptime_credit", 1.30),
    "mirage deadeye": ("mirage_deadeye_uptime_credit", 1.25),
    "fire spell on hit": ("fire_spell_on_hit_trigger_credit", 1.20),
}


@pytest.fixture
def edited_registry(monkeypatch, tmp_path):
    """Swap in a registry with chosen edits. Restores the real one afterwards."""
    def apply(edit):
        raw = json.loads(REGISTRY.read_text(encoding="utf-8"))
        edit({r["id"]: r for r in raw["interactions"]})
        path = tmp_path / "registry.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        monkeypatch.setattr(mp, "_DEFAULT_REGISTRY_CACHE", mp.load_verified_interactions(path))
    return apply


# --- the gate ---------------------------------------------------------------------------------


def test_supported_part_of_a_verified_rule_is_allowed_and_an_unresolved_part_is_not():
    with official_credit.trace() as rows:
        assert official_credit.allowed("orb_of_storms_cast_trigger", "interval_bolts", amount=3, unit="events")
        assert not official_credit.allowed("orb_of_storms_cast_trigger", "cast_trigger_frequency")
        assert not official_credit.allowed("orb_of_storms_cast_trigger", "a_part_nobody_declared")
    assert [(r.component, r.allowed, r.reason) for r in rows] == [
        ("interval_bolts", True, ""),
        ("cast_trigger_frequency", False, "part_not_supported:cast_trigger_frequency"),
        ("a_part_nobody_declared", False, "part_not_supported:a_part_nobody_declared"),
    ]
    assert all(r.status == "verified" for r in rows)


def test_hypothesis_unknown_and_disproved_rules_earn_nothing_officially():
    reg = mp.load_verified_interactions()
    disproved = reg.by_status("disproved")[0].id
    with official_credit.trace() as rows:
        assert not official_credit.allowed("blink_roll_availability", "map_move_speed", amount=1.22)
        assert not official_credit.allowed("no_such_rule", "anything")
        assert not official_credit.allowed(disproved, "anything")
    assert [r.reason for r in rows] == ["rule_unverified", "rule_unknown", "rule_disproved"]
    assert rows[0].denied_amount == 1.22 and rows[0].amount == 0


def test_every_hypothesis_is_denied_whatever_its_coverage_or_parts_say():
    reg = mp.load_verified_interactions()
    for rule in reg.hypotheses():
        for part in ("", *[p for p in rule.parts]):
            assert not official_credit.allowed(rule.id, getattr(part, "id", part)), rule.id


def test_experiment_applies_only_listed_hypotheses_and_never_disproved(edited_registry):
    with experiment({"blink_roll_availability"}) as applied, official_credit.trace() as rows:
        assert official_credit.allowed("blink_roll_availability", "map_move_speed")
        assert not official_credit.allowed("ghost_dance_shroud_recovery", "opening_stock")
    assert applied == {"blink_roll_availability"}
    assert rows[0].allowed is False and rows[0].reason == "rule_unverified:applied_in_experiment_only"
    edited_registry(lambda by: by["blink_roll_availability"].update(status="disproved"))
    with pytest.raises(ValueError):
        with experiment({"blink_roll_availability"}):
            pass
    assert not official_credit.allowed("blink_roll_availability", "map_move_speed")


def test_promotion_enables_only_supported_parts(edited_registry):
    def promote(by):
        rule = by["blink_roll_availability"]
        rule["status"] = "verified"
        _support(rule["parts"]["map_move_speed"])
    edited_registry(promote)
    assert official_credit.allowed("blink_roll_availability", "map_move_speed")
    assert not official_credit.allowed("blink_roll_availability", "dodge_adjustment"), \
        "recovering one part must not reactivate the others"
    assert not official_credit.allowed("blink_roll_availability", "evasive_travel")


def test_coverage_cannot_promote(edited_registry):
    def all_tested(by):
        cells = by["mirage_archer_uptime_credit"]["coverage"]["systems"]
        for name in cells:
            cells[name]["state"] = "not_applicable"
    edited_registry(all_tested)
    assert not official_credit.allowed("mirage_archer_uptime_credit", "uptime_multiplier")


# --- Blink ------------------------------------------------------------------------------------


def _suite(buffs, **kw):
    blink_cd = 3.5 if any(b.lower() == "blink" for b in buffs) else 0.0
    ev = _make_eval(_make_stats(active_buffs=list(buffs), blink_cooldown=blink_cd), "Deadeye", "Lightning Arrow")
    gem = load_game_data().find_gem("Lightning Arrow")
    return simulate_build_suite(ev, main_gem=gem, boss_runs=10, map_runs=6, seed=99, **kw)


def test_blink_name_gives_no_official_map_or_dodge_credit():
    plain = _suite([])
    with official_credit.trace() as rows:
        blink = _suite(["Blink"])
    assert blink.t15_map.maps_per_hour == plain.t15_map.maps_per_hour
    # A used Blink cannot dodge again until it is ready. A sturdy build then takes the slam and keeps attacking.
    assert blink.combined_sim_score == pytest.approx(plain.combined_sim_score, abs=.5)
    denied = {r.component for r in rows if not r.allowed and r.rule_id == "blink_roll_availability"}
    assert "map_move_speed" in denied and all(r.reason == "rule_unverified" for r in rows)
    with experiment({"blink_roll_availability"}) as applied:
        research = _suite(["Blink"])
    assert applied == {"blink_roll_availability"}
    assert research.t15_map.maps_per_hour > plain.t15_map.maps_per_hour, "the model is still available for research"


def test_blink_credit_returns_when_the_rule_and_part_are_verified(edited_registry):
    plain = _suite([])
    def promote(by):
        by["blink_roll_availability"]["status"] = "verified"
        for part in by["blink_roll_availability"]["parts"].values():
            _support(part)
    edited_registry(promote)
    assert _suite(["Blink"]).t15_map.maps_per_hour > plain.t15_map.maps_per_hour


# --- Ghost Dance ------------------------------------------------------------------------------


def test_ghost_dance_opens_empty_officially_and_full_only_in_experiment():
    assert sim._opening_shrouds(True) == 0
    assert sim._opening_shrouds(False) == 0
    assert sim._opening_shrouds(True, {"ghost_shrouds": 2}) == 2, "carried state is used as given"
    assert sim._opening_shrouds(True, {"ghost_shrouds": 0}) == 0
    with experiment({"ghost_dance_shroud_recovery"}) as applied:
        assert sim._opening_shrouds(True) == 3
        assert sim._opening_shrouds(False) == 0
    assert applied == {"ghost_dance_shroud_recovery"}
    with official_credit.trace() as rows:
        sim._opening_shrouds(True)
    assert [(r.rule_id, r.component, r.allowed, r.denied_amount, r.unit) for r in rows] == [
        ("ghost_dance_shroud_recovery", "opening_stock", False, 3.0, "shrouds")]


# --- name multipliers -------------------------------------------------------------------------


@pytest.mark.parametrize("buff", sorted(NAME_RULES))
def test_name_multipliers_need_a_verified_rule(buff, edited_registry):
    rule_id, factor = NAME_RULES[buff]
    skill_flags = {"melee": True, "attack": True} if buff == "fire spell on hit" else {}
    stats = NS(active_buffs=[buff.title()], skill_trigger_rate=0.0, effective_dps=1000.0, skill_flags=skill_flags)
    if buff == "mirage deadeye":
        witnesses = [
            NS(index=2, label="Mirage Deadeye", gem_name="Mirage Deadeye",
               granted_effect_id="MetaMirageDeadeyePlayer", gems=("Mirage Deadeye", "Lightning Arrow"),
               own_dps=500.0, duration=5.0, cooldown=10.0)
        ]
    elif buff in ("mirage archer", "projected mirage"):
        witnesses = [
            NS(index=2, label="Projected Mirage", gem_name=buff.title(),
               granted_effect_id="MetaMirageArcherPlayer", gems=(buff.title(), "Explosive Shot"),
               own_dps=500.0, duration=6.0, cooldown=10.0)
        ]
    else:
        witnesses = [
            NS(index=2, label="Fire Spell on Hit", gem_name="Fire Spell on Hit",
               granted_effect_id="MetaCastFireSpellOnHitPlayer", gems=("Fire Spell on Hit", "Fireball"),
               own_dps=200.0, average_damage=400.0, trigger_rate=0.5)
        ]
    with official_credit.trace() as rows:
        assert honest_meta_dps_multiplier(None, stats, group_witnesses=witnesses) == 1.0
    assert [(r.rule_id, r.allowed, pytest.approx(r.denied_amount)) for r in rows] == [(rule_id, False, factor)]
    with experiment({rule_id}):
        assert honest_meta_dps_multiplier(None, stats, group_witnesses=witnesses) == pytest.approx(factor)
        assert honest_meta_dps_multiplier(None, stats, group_witnesses=None) == 1.0, "empty/missing witness pays nothing"
        assert honest_meta_dps_multiplier(None, stats, group_witnesses=witnesses, for_pack=True) == 1.0, "never on packs"
    assert rule_id in ASSUMPTIONS and mp.load_verified_interactions().get(rule_id).tier == 2

    def promote(by):
        by[rule_id]["status"] = "verified"
        by[rule_id]["coverage"].pop("parked", None)
        if "validation" in by[rule_id]:
            by[rule_id]["validation"]["level"] = "strong"
        _support(by[rule_id]["parts"]["uptime_multiplier"])
        by[rule_id]["evidence"]["url"] = "https://example.invalid/fixture-recording"
    edited_registry(promote)
    assert honest_meta_dps_multiplier(None, stats, group_witnesses=witnesses) == pytest.approx(factor), "a supported effect works"


def test_all_unresolved_name_credit_removed_together_and_adverse_throttles_kept():
    stats = NS(active_buffs=["Projected Mirage", "Mirage Deadeye", "Fire Spell on Hit", "Ghost Dance"],
               skill_trigger_rate=0.0, crit_chance=7.0, effective_dps=1000.0,
               skill_flags={"melee": True, "attack": True})
    witnesses = [
        NS(index=2, label="Projected Mirage", gem_name="Projected Mirage",
           granted_effect_id="MetaMirageArcherPlayer", gems=("Projected Mirage", "Explosive Shot"),
           own_dps=500.0, duration=6.0, cooldown=10.0),
        NS(index=3, label="Mirage Deadeye", gem_name="Mirage Deadeye",
           granted_effect_id="MetaMirageDeadeyePlayer", gems=("Mirage Deadeye", "Lightning Arrow"),
           own_dps=500.0, duration=5.0, cooldown=10.0),
        NS(index=4, label="Fire Spell on Hit", gem_name="Fire Spell on Hit",
           granted_effect_id="MetaCastFireSpellOnHitPlayer", gems=("Fire Spell on Hit", "Fireball"),
           own_dps=200.0, average_damage=400.0, trigger_rate=0.5),
    ]
    assert honest_meta_dps_multiplier(None, stats, group_witnesses=witnesses) == 1.0
    coc = NS(name="Cast on Critical", description="")
    assert honest_meta_dps_multiplier(coc, stats, group_witnesses=witnesses) == pytest.approx(0.20), "a penalty is not gated"
    with experiment() as applied:
        assert honest_meta_dps_multiplier(None, stats, group_witnesses=witnesses) == pytest.approx(1.30 * 1.25 * 1.20)
    assert {"mirage_archer_uptime_credit", "mirage_deadeye_uptime_credit", "fire_spell_on_hit_trigger_credit"} <= applied


def test_no_ungated_name_multiplier_remains_in_scoring_or_sim():
    scoring_src = Path(official_credit.__file__).with_name("scoring.py").read_text(encoding="utf-8")
    sim_src = Path(sim.__file__).read_text(encoding="utf-8")
    for deleted in ("mult *= 1.28", "mult *= 1.15"):
        assert deleted not in scoring_src, f"disproved flat multiplier {deleted} must be deleted"
    assert "move_mps *= 1.22" not in sim_src, "disproved flat 1.22x Blink multiplier must be deleted"
    for needle in ("mult *= ma_ceiling", "mult *= md_ceiling", "mult *= fsoh_ceiling"):
        i = scoring_src.index(needle)
        assert "_name_credit(" in scoring_src[max(0, i - 260):i], needle
    for i in [j for j in range(len(sim_src)) if sim_src.startswith("move_mps *= _blink_mult", j)]:
        assert "_blink_credit(" in sim_src[max(0, i - 100):i]
    assert sim_src.count("move_mps *= _blink_mult") == 2


def test_promotion_without_evidence_is_rejected_at_load(edited_registry):
    def lazy(by):
        by["blink_roll_availability"]["status"] = "verified"
        by["blink_roll_availability"]["parts"]["map_move_speed"]["state"] = "supported"
    with pytest.raises(ValueError, match="supported part needs evidence"):
        edited_registry(lazy)
    assert not official_credit.allowed("blink_roll_availability", "map_move_speed")


# --- every proxy mode reconciles ---------------------------------------------------------------


def test_every_proxy_mode_emits_a_delta_that_reconciles_with_the_score():
    """Each active result carries a `bonus_dps` decision equal to the lift applied. A hypothesis that is
    explored records its delta as denied, so nothing unverified can reconcile as earned."""
    from poe2_engine.credit_decisions import reconcile
    from poe2_engine.proxy_rotation import ProxyActor, price_proxy_rotation
    from test_mechanic_primitives import (_make_frost_wall_obj, _make_hollow_focus_obj, _make_shield_wall_obj,
                                          _make_tempest_bell_obj)

    reg = mp.load_verified_interactions()
    objects = {"Frost Wall": _make_frost_wall_obj(), "Shield Wall": _make_shield_wall_obj(),
               "Tempest Bell": _make_tempest_bell_obj(), "Hollow Focus": _make_hollow_focus_obj()}
    seen_modes, earned, explored = set(), 0, 0
    for rule in reg.interactions:
        if rule.is_disproved:
            continue
        for name, obj in objects.items():
            if name.lower() not in rule.producer.name.lower():
                continue
            consumer_name = rule.consumer.name.split("|")[0]
            spawner = ProxyActor(name=name, average_hit=40_000.0, speed=1.2, mana_cost=40.0, tags=("attack", "melee"))
            for tags in (("attack", "strike", "melee"), ("attack", "slam", "melee"), ("warcry",), ("spell",)):
                consumer = ProxyActor(name=consumer_name, average_hit=15_000.0, own_dps=45_000.0, speed=3.0,
                                      mana_cost=10.0, tags=tags, stat_ids=("fixture_stat",))
                res = price_proxy_rotation(obj, spawner, consumer, registry=reg, rule_id=rule.id, allow_tier2=True)
                if not res.active:
                    assert res.bonus_dps == 0.0
                    continue
                seen_modes.add(res.details["mode"])
                delta = [d for d in res.decisions if d.component == "bonus_dps"]
                assert len(delta) == 1 and delta[0].unit == "dps"
                if rule.is_verified:
                    earned += 1
                    assert delta[0].allowed and delta[0].amount == pytest.approx(res.bonus_dps, abs=0.01)
                    assert reconcile(res.decisions, res.bonus_dps).ok
                    assert not reconcile(res.decisions, res.bonus_dps * 1.5 + 100).ok, "extra score is unexplained"
                else:
                    explored += 1
                    assert not delta[0].allowed and delta[0].reason == "rule_unverified"
                    assert delta[0].denied_amount == pytest.approx(res.bonus_dps, abs=0.01)
                    assert reconcile(res.decisions, 0.0).ok
                    assert res.bonus_dps == 0 or not reconcile(res.decisions, res.bonus_dps).ok
                    strict = price_proxy_rotation(obj, spawner, consumer, registry=reg, rule_id=rule.id)
                    assert not strict.active and strict.bonus_dps == 0.0
    assert earned and explored and {"shatter_burst", "shockwave_on_hit"} <= seen_modes, (earned, explored, seen_modes)


def test_infusion_supply_rates_are_gated():
    """Remnant supply keyed on a supplier's name is an estimate. Official runs credit none of it."""
    with official_credit.trace() as rows:
        assert not official_credit.allowed("infusion_remnant_supply_rates", "supply_rate", actor="Orb of Storms")
    assert rows[0].reason == "rule_unverified"
    with experiment({"infusion_remnant_supply_rates"}):
        assert official_credit.allowed("infusion_remnant_supply_rates", "supply_rate")
    src = Path(official_credit.__file__).with_name("rotation_optimizer.py").read_text(encoding="utf-8")
    gate = src.index('"infusion_remnant_supply_rates"')
    for deleted in ("inf_supply_per_s += 0.35", "inf_supply_per_s += 0.28", "inf_supply_per_s += 0.32"):
        assert deleted not in src, f"disproved fixed rate {deleted} must be deleted"
    for rate in ("inf_supply_per_s += ail_p * max(0.35, stats.speed) * siphon_chance",
                 "inf_supply_per_s += 1.0 / oos_dur",
                 "inf_supply_per_s += 1.0 / fb_cd", "inf_supply_per_s += 0.20"):
        assert src.index(rate) > gate, "every bounded rate sits behind the gate"
    assert "if fire_payoff or supply_denied or inf_supply_per_s > 0.0:" in src, \
        "a denied supplier prices the cast as uninfused instead of leaving the infused value untouched"


def test_guaranteed_ailment_lapses_when_hits_are_further_apart_than_its_duration():
    from poe2_engine.verifier import _probabilistic_uptime

    assert _probabilistic_uptime(100.0, 0.1, 4.0) == pytest.approx(0.4), "one hit every 10 s, 4 s effect"
    assert _probabilistic_uptime(100.0, 0.25, 4.0) == 1.0
    assert _probabilistic_uptime(100.0, 0.1, 4.0) < 0.70, "below the config threshold, so no Boolean is set"
    assert _probabilistic_uptime(40.0, 3.0, 2.0) > 0.95 and _probabilistic_uptime(0.0, 3.0, 2.0) == 0.0


def test_wind_dancer_brings_no_free_evasion_stages_to_candidates():
    """Any enemy hit removes every stage, so a permanent full stack is not earned. Candidates used to get it anyway."""
    from poe2_engine.config import CACHE_DIR
    from poe2_engine.optimizer import infer_earned_config

    gd = load_game_data(CACHE_DIR, auto_extract=False)
    dancer = gd.find_gem("Wind Dancer")
    for one_button in (False, True):
        cfg = infer_earned_config({"windDancerStacks": 3}, gd.find_gem("Ice Shot"), [dancer], [], one_button=one_button)
        assert not cfg.get("windDancerStacks")
