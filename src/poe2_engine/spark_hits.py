"""Cautious bounded-arena repeat boss hits for Spark (rule `spark_repeat_hits`).

Uses exact PoE2 1.0.1 client constants (build 27643583):
- Projectiles 16 (Metadata/Projectiles/Spark): base speed 9.2 m/s, collision radius 0.10 m
- GrantedEffectStatSets 42 (SparkPlayer): base duration 2.0 s, 1.0 s per-cast re-hit lockout
- Boss body radius 0.50 m -> contact cross-section 1.20 m
- Large Pinnacle bounded arena radius R = 13.0 m (validated on Arbiter of Ash ~10-12 m,
  Xesht ~10-12 m, Arbiter of Divinity ~14-18 m where outer rims reflect Sparks inward)

Formula is anchored strictly below the cautious `no_pierce_vanish` R = 13 m 2D simulation
(work-spark/arena_sim.py) across duration, projectile speed, and projectile count. Bosses only;
packs are untouched.
"""
from __future__ import annotations

import math
from dataclasses import replace

RULE = "spark_repeat_hits"
PART = "boss_repeat_hits"
SPARK_BASE_SPEED_MPS = 9.2
LOCKOUT_S = 1.0
PINNACLE_ARENA_RADIUS_M = 13.0
BOSS_CONTACT_WIDTH_M = 1.2  # 2 * (0.5 m boss body + 0.1 m Spark collision radius)


def boss_hit_multiplier(
    duration_s: float,
    proj_speed_mod: float,
    proj_count: float,
    *,
    arena_r: float = PINNACLE_ARENA_RADIUS_M,
) -> float:
    """Cautious expected effective boss hits per Spark cast in a bounded R=13m Pinnacle arena."""
    if not (math.isfinite(duration_s) and math.isfinite(proj_speed_mod) and math.isfinite(proj_count)):
        return 1.0
    if duration_s <= LOCKOUT_S + 0.05 or proj_speed_mod <= 0.0 or proj_count < 1.0 or arena_r <= 0.0:
        return 1.0
    v = SPARK_BASE_SPEED_MPS * proj_speed_mod
    t0 = min(0.5, 3.5 / max(0.1, v))
    if duration_s - t0 <= LOCKOUT_S:
        return 1.0
    # Cautious surviving projectiles after initial pass (~2.5 vanish on boss contact in no_pierce_vanish)
    n_surv = max(0.0, proj_count - 2.5)
    # Wall-bounce gate: zero repeat bonus when travel distance cannot cross the arena and return
    bounce_gate = max(0.0, min(1.0, (v * duration_s - 1.6 * arena_r) / (1.4 * arena_r)))
    area = math.pi * arena_r * arena_r
    lam_eff = 0.72 * n_surv * (BOSS_CONTACT_WIDTH_M * v) / area * bounce_gate
    if lam_eff <= 1e-6:
        return 1.0
    hits = 1.0
    t_cur = t0 + LOCKOUT_S
    while t_cur < duration_s and hits < 6.0:
        w = duration_s - t_cur
        p_hit = 1.0 - math.exp(-lam_eff * w)
        hits += p_hit
        ew = (1.0 / lam_eff) - w * math.exp(-lam_eff * w) / max(1e-9, p_hit)
        t_cur += ew + LOCKOUT_S
    ceiling = float(math.ceil(max(1.0, duration_s - t0)))
    return max(1.0, min(6.0, ceiling, hits))


def paid_spark_multiplier(
    gem_name: str,
    duration_s: float,
    proj_speed_mod: float,
    proj_count: float,
    *,
    action: str = "boss_hits",
) -> float:
    """Return the verified repeat-hit multiplier for Spark on a single boss, or 1.0 when gated/ineligible."""
    if str(gem_name or "").strip().lower() != "spark":
        return 1.0
    mult = boss_hit_multiplier(duration_s, proj_speed_mod, proj_count)
    if mult <= 1.0 + 1e-6:
        return 1.0
    from .official_credit import allowed

    if not allowed(RULE, PART, actor="Spark", action=action, source="spark_hits"):
        return 1.0
    return mult


def paid_spark_stats(gem, ev, st):
    """Apply verified Spark bounded-arena repeat boss hits strictly to Spark's own hit DPS.

    Leaves Ignite DoT, packs, and any secondary `includeInFullDPS=True` skills un-multiplied.
    Excludes Cold-Infused Spark (`statSet == 2` 360° nova), Totem Spark (`Spell Totem`), and triggered Spark.
    """
    if gem is None or str(gem.name or "").strip().lower() != "spark":
        return st, ""
    if st.effective_dps <= 0 or st.speed <= 0:
        return st, ""
    sf = getattr(st, "skill_flags", None) or {}
    if sf.get("totem") or sf.get("triggered") or float(getattr(st, "skill_trigger_rate", 0.0) or 0.0) > 0.0:
        return st, ""
    main = next(
        (w for w in (ev.group_witnesses or ()) if w.gem_name == gem.name and w.weapon_set in (0, ev.active_weapon_set)),
        None,
    )
    if main is not None and int(getattr(main, "stat_set", 0) or 0) == 2:
        return st, ""
    duration_s = st.skill_duration or (main.duration if main else 0.0)
    proj_speed_mod = st.projectile_speed_mod if st.projectile_speed_mod > 0 else (
        main.projectile_speed_mod if main and main.projectile_speed_mod > 0 else 1.0
    )
    proj_count = st.projectile_count if st.projectile_count > 1.0 else (
        main.projectile_count if main and main.projectile_count > 1.0 else 1.0
    )
    mult = paid_spark_multiplier(gem.name, duration_s, proj_speed_mod, proj_count, action="Spark")
    if mult <= 1.0 + 1e-6:
        return st, ""
    # Scale ONLY Spark's own DPS (never unrelated secondary `includeInFullDPS=True` skills!).
    own_dps = min(st.effective_dps, main.own_dps) if (main is not None and main.own_dps > 0.0) else st.effective_dps
    other_dps = max(0.0, st.effective_dps - own_dps)
    ignite = max(0.0, min(own_dps, float(st.ignite_dps or 0.0)))
    hit_dps = max(0.0, own_dps - ignite)
    new_dps = hit_dps * mult + ignite + other_dps
    if new_dps <= st.effective_dps:
        return st, ""
    return (
        replace(st, effective_dps=new_dps, pack_share=st.pack_share * st.effective_dps / new_dps),
        f"Spark repeat hits {mult:.2f}x",
    )
