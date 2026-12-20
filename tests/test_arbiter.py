from dataclasses import replace
import json

from poe2_engine import pinnacle, sim
from poe2_engine.pob_runtime import BuildStats


def _build(**kwargs):
    return replace(BuildStats.from_dict(dict(life=5000, mana=500, manaUnreserved=500,
        speed=2, effectiveDPS=300_000, moveSpeedMod=1.2, physMaxHit=50_000,
        fireMaxHit=100_000, minEleMaxHit=100_000, chaosMaxHit=30_000)), **kwargs)


def test_arbiter_shared_contract():
    profile = json.loads(json.dumps(pinnacle.arbiter_profile()))
    boss = sim.BOSS_PROFILES["pinnacle_arbiter"]
    assert profile["hp"] == boss.hp == 5_040_000
    assert profile["level"] == boss.enemy_level == 82
    assert profile["thresholds"] == list(boss.phase_thresholds) == [.5]
    assert profile["revives"] == boss.retries_allowed == 2
    for move in profile["moves"]:
        assert 0 < move["windup"] < move["interval"]
        assert move["chaos"] == move["cold"] == move["lightning"] == 0
    slam = pinnacle.SWORD[0]
    assert slam.heavy and slam.phys == 2228 and slam.fire == 3820
    assert any(m["safeZone"] for m in profile["moves"])


def test_arbiter_fire_defences_and_scripted_downtime(monkeypatch):
    def fight(**kw):
        return sim.simulate_boss_encounter(_build(**kw), "pinnacle_arbiter", runs=8, seed=83,
                                           extra_portals_override=0)
    healthy = fight()
    assert healthy.kill_rate == 1
    assert fight(chaos_max_hit=1, min_ele_max_hit=1) == healthy
    assert fight(fire_max_hit=100).kill_rate < healthy.kill_rate
    monkeypatch.setattr(pinnacle, "DOWNTIME", 0.)
    assert healthy.avg_ttk_seconds - fight().avg_ttk_seconds > 3.8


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
    sim.simulate_boss_encounter(_build(), "pinnacle_arbiter", runs=1, seed=42)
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
