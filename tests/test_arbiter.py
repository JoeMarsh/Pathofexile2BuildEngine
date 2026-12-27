from dataclasses import replace
import json

import pytest

from poe2_engine import pinnacle, sim
from poe2_engine.pob_runtime import BuildStats


def _build(**kwargs):
    return replace(BuildStats.from_dict(dict(life=5000, mana=500, manaUnreserved=500,
        speed=2, effectiveDPS=300_000, moveSpeedMod=1.2, physMaxHit=50_000,
        fireMaxHit=100_000, minEleMaxHit=100_000, chaosMaxHit=30_000)), **kwargs)


def test_arbiter_shared_contract():
    profile = json.loads(json.dumps(pinnacle.arbiter_profile()))
    boss = sim.BOSS_PROFILES["pinnacle_arbiter"]
    assert profile["hp"] == boss.hp == 9_400_000 and profile["refill"]
    assert pinnacle.damage_to_kill() == 15_322_000
    assert profile["level"] == boss.enemy_level == 82
    assert profile["thresholds"] == list(boss.phase_thresholds) == [.37]
    assert profile["revives"] == boss.retries_allowed == 2
    assert [a["phase"] for a in profile["attacks"] if a["opens"]] == [1]
    for attack in profile["attacks"]:
        landings = [move["windup"] for move in attack["hits"]]
        assert landings == sorted(landings) and all(0 < w < attack["busy"] + 1 for w in landings), attack
        assert attack["busy"] < attack["cooldown"]
        assert all(move["chaos"] == move["cold"] == move["lightning"] == 0 for move in attack["hits"])
    slam = pinnacle.SWORD[0]
    assert slam.heavy and slam.phys == 1448 and slam.fire == 2483  # with the client's 35% cut for unique monsters
    assert pinnacle.BEAM.fire == 15352, "de-mitigated raw Fire hit from 3838 post-75%-res player damage"
    assert any(m["safeZone"] for a in profile["attacks"] for m in a["hits"])
    # Every attack that covers the arena deals the damage of the client's effectiveness 200 records.
    assert profile["corridor"]["fire"] == profile["seedChain"]["fire"] == pinnacle.OPENING[2].fire == 18736
    for barrage in (profile["corridor"], profile["seedChain"]):
        assert barrage["windup"] + barrage["spacing"] * (barrage["count"] - 1) < barrage["immune"]


@pytest.fixture
def quiet(monkeypatch):
    """The fight without its random patterns, for exact timings."""
    monkeypatch.setattr(pinnacle, "CORRIDOR", replace(pinnacle.CORRIDOR, chance=0.))
    monkeypatch.setattr(pinnacle, "SEED_CHAIN", replace(pinnacle.SEED_CHAIN, chance=0.))
    monkeypatch.setattr(pinnacle, "AWAY", 0.)


def test_arbiter_fire_defences_and_scripted_downtime(quiet, monkeypatch):
    def fight(**kw):
        return sim.simulate_boss_encounter(_build(**kw), "pinnacle_arbiter", runs=8, seed=83,
                                           extra_portals_override=0)
    healthy = fight()
    assert healthy.kill_rate == 1
    assert fight(chaos_max_hit=1, min_ele_max_hit=1) == healthy
    assert fight(fire_max_hit=100).kill_rate < healthy.kill_rate
    monkeypatch.setattr(pinnacle, "DOWNTIME", 0.)
    assert healthy.avg_ttk_seconds - fight().avg_ttk_seconds == pytest.approx(10., abs=.4)


def _ttk(dps, seed=5, **kw):
    r = sim.simulate_boss_encounter(_build(effective_dps=dps, **kw), "pinnacle_arbiter", runs=20, seed=seed,
                                    extra_portals_override=0)
    assert r.kill_rate == 1
    return r.kill_ttk_seconds


def test_life_refills_so_damage_past_the_threshold_is_lost(quiet, monkeypatch):
    """Footage: one boss fell to 0.5% before it locked, did not die, and refilled (og-6SiNDKxo at 0:11 and 0:27)."""
    assert pinnacle.DOWNTIME < _ttk(1e9) < pinnacle.DOWNTIME + 1.5  # one hit cannot kill through the phase change
    contact = [_ttk(dps) - pinnacle.DOWNTIME for dps in (400_000, 800_000)]
    assert contact[0] == pytest.approx(2 * contact[1], rel=.12)
    assert contact[0] > pinnacle.damage_to_kill() / 400_000
    monkeypatch.setattr(pinnacle, "damage_to_kill", lambda: pinnacle.HP)
    assert _ttk(1e9) > pinnacle.DOWNTIME  # the kill condition itself does not read the reporting total


@pytest.mark.parametrize("name", ["CORRIDOR", "SEED_CHAIN"])
def test_a_barrage_lands_while_the_boss_is_immune(quiet, monkeypatch, name):
    hits = []
    monkeypatch.setattr(sim, "_build_telegraph_dodge_profile", lambda *a, **kw: (0., 0.))
    monkeypatch.setattr(pinnacle, name, replace(getattr(pinnacle, name), chance=1., fire=77))
    monkeypatch.setattr(sim, "_prepare_mitigation", lambda *a, **kw: lambda raw: raw)
    apply = sim._apply_hit_damage
    monkeypatch.setattr(sim, "_apply_hit_damage", lambda amount, *a, **kw: hits.append(amount) or apply(0., *a, **kw))
    before = _ttk(1e9)
    barrage = [h for h in hits if 77 * .8 <= h <= 77 * 1.2]
    # One missed position check is one hit per run, although the boss cannot be damaged then. The last rings
    # of a chain fall after the refill, so a build that kills at once can be spared those.
    assert len(barrage) == 20 if name == "CORRIDOR" else 12 <= len(barrage) < 20
    extra = pinnacle.CORRIDOR.immune if name == "CORRIDOR" else 0.
    assert before == pytest.approx(pinnacle.DOWNTIME + extra, abs=1.5)


def test_reading_a_barrage_avoids_all_of_it(quiet, monkeypatch):
    monkeypatch.setattr(sim, "_build_telegraph_dodge_profile", lambda *a, **kw: (1., 0.))
    monkeypatch.setattr(pinnacle, "CORRIDOR", replace(pinnacle.CORRIDOR, chance=1., fire=10**9))
    assert _ttk(1e9) > pinnacle.CORRIDOR.immune


def test_chain_follows_a_corridor_only_in_the_first_phase(quiet, monkeypatch):
    monkeypatch.setattr(sim, "_build_telegraph_dodge_profile", lambda *a, **kw: (1., 0.))
    without = _ttk(150_000 * 2.5)
    monkeypatch.setattr(pinnacle, "CORRIDOR", replace(pinnacle.CORRIDOR, chance=1.))
    slow = _ttk(150_000 * 2.5)
    assert slow - without == pytest.approx(pinnacle.CORRIDOR.immune + pinnacle.SEED_CHAIN.immune, abs=1.5)
    assert _ttk(1e9) == pytest.approx(pinnacle.DOWNTIME + pinnacle.CORRIDOR.immune, abs=1.5)


def test_boss_leaves_once_in_a_long_second_phase(quiet, monkeypatch):
    before = _ttk(400_000)
    monkeypatch.setattr(pinnacle, "AWAY", 13.5)
    assert _ttk(400_000) - before == pytest.approx(13.5, abs=1.5)


@pytest.mark.parametrize("profile", ["pinnacle_arbiter", "pinnacle_boss"])
def test_a_retry_meets_a_boss_with_full_life(monkeypatch, profile):
    """The build needs longer than it ever lives, so any number of retries must not add up to a kill."""
    build = _build(effective_dps=250_000, fire_max_hit=1, min_ele_max_hit=1, phys_max_hit=1, chaos_max_hit=1)
    monkeypatch.setattr(sim, "_build_telegraph_dodge_profile", lambda *a, **kw: (.5, 0.))
    r = sim.simulate_boss_encounter(replace(build), profile, runs=30, seed=3, extra_portals_override=100)
    assert r.kill_rate == 0 and r.one_shot_deaths > 60
    single = sim.simulate_boss_encounter(build, profile, runs=30, seed=3, extra_portals_override=0)
    assert single.boss_score <= r.boss_score < 16  # progress is that of the best attempt, never the sum


def test_chasm_slam_combines_damage_before_applying_one_hit(monkeypatch):
    recorded = []
    apply = sim._apply_hit_damage

    def capture(amount, *args, **kw):
        recorded.append(amount)
        return apply(amount, *args, **kw)

    def prepare(*args, is_phys=False, **kw):
        return lambda damage: (10. if is_phys else 1.) if damage else 0.

    monkeypatch.setattr(sim, "_apply_hit_damage", capture)
    monkeypatch.setattr(sim, "_build_telegraph_dodge_profile", lambda *a, **kw: (0., 0.))
    monkeypatch.setattr(sim, "_prepare_mitigation", prepare)
    sim.simulate_boss_encounter(_build(), "pinnacle_arbiter", runs=30, seed=42)
    assert 11. in recorded


def test_prepared_fire_mitigation_matches_original_hit_order(monkeypatch):
    """Reuse a defence snapshot across hits without regrouping float products."""
    monkeypatch.setattr(sim, "_constants", lambda: {"armourRatio": 10., "maxPlayerPDR": 90.})
    taken = sim._prepare_mitigation(12345.6, 4321., armour=34567., is_ele=True,
                                    armour_applies_to_ele_pct=37., ele_res=77.)
    armour = 34567. * (37. / 100.)

    def pdr(raw):
        return min(.9, armour / (armour + 10. * raw * (1. - 77. / 100.)))

    scale = 4321. / (12345.6 * (1. - pdr(12345.6)))
    for raw in (0., 1., 312.71, 3820.123, 12345.6, 26789.55):
        assert taken(raw) == raw * (1. - pdr(raw)) * scale


def test_practice_bosses_are_the_simulators_own_fights():
    from poe2_engine.practice_encounters import practice_bosses
    from poe2_engine.sim import BOSS_PROFILES, PINNACLE_SUITE_KEYS

    bosses = json.loads(json.dumps(practice_bosses()))
    assert list(bosses) == list(PINNACLE_SUITE_KEYS)
    for key, row in bosses.items():
        profile = BOSS_PROFILES[key]
        assert (row["hp"], row["level"], row["revives"]) == (profile.hp, profile.enemy_level, profile.retries_allowed)
        assert tuple(row["thresholds"]) == profile.phase_thresholds and row["refill"] == (profile.phases == 2)
        assert {a["phase"] for a in row["attacks"]} == set(range(1, profile.phases + 1))
        assert row["damageToKill"] >= row["hp"]
    means = [sum(b["resistances"][e] for b in bosses.values()) / 5 for e in ("fire", "cold", "lightning", "chaos")]
    assert means == [24, 0, 12, 0]  # what the bridge gives the calculator
    # The older contract stays as it was, so a Lab that only knows the Arbiter of Ash keeps working.
    old = json.loads(json.dumps(pinnacle.arbiter_profile()))
    assert {k: bosses["pinnacle_arbiter"][k] for k in old} == old
