"""Pay for movement through a flammable gas cloud with an active fire trail."""
from __future__ import annotations

from dataclasses import replace
from math import isfinite

from .data_extractor import GameData, GemInfo, load_game_constants
from .pob_runtime import BuildStats, EvaluationResult


def gas_stat_sets(gem: GemInfo) -> tuple[int, int] | None:
    """Use Preview's native stat classifications, with support for older caches."""
    parts = {s["gasPart"]: s["index"] for s in gem.stat_sets if s.get("gasPart")}
    if not parts:
        parts = {s["label"].lower(): s["index"] for s in gem.stat_sets if s.get("label")}
    cloud = parts.get("cloud") or parts.get("gas cloud")
    blast = parts.get("explosion") or parts.get("gas explosion")
    return (cloud, blast) if cloud and blast else None


def gas_parts(gd: GameData, gem: GemInfo) -> tuple[int, int] | None:
    """Resolve the cloud and explosion separately from the attack or throw."""
    return gas_stat_sets(gem) if gd.gem_has_skill_type(gem, "CreatesGasCloud") else None


def needs_poisoned_target(gem: GemInfo) -> bool:
    """Pestilent Volley and Acidic Concoction leave a cloud only on an enemy that something else poisoned."""
    return "poisoned" in (gem.description or "").lower()


def has_ignited_trail(gd: GameData, skill: GemInfo | None) -> bool:
    """Persistent ground created while moving is distinct from an Ignite or Fire hit."""
    if not skill or not all(gd.gem_has_skill_type(skill, tag) for tag in (
        "Persistent", "CreatesGroundEffect", "Fire",
    )):
        return False
    desc = (skill.description or "").lower()
    return "ignited ground" in desc and any(s in desc for s in ("every step", "while moving", "trail"))


def has_direct_cloud(gd: GameData, gem: GemInfo) -> bool:
    """Avoid assuming a poisoned target, trap trigger, flask charge or corpse."""
    return bool(gas_parts(gd, gem) and "projectile" in gem.tags and gem.tier > 0
                and not needs_poisoned_target(gem))


def growing_cloud(gd: GameData, main: GemInfo) -> GemInfo | None:
    """The skill whose cloud makes Toxic Pustules grow, if the rule that pays for it is open."""
    from .official_credit import allowed

    if main.name != "Toxic Growth" or not allowed("toxic_growth_outside_poison", "growth", action=main.name,
                                                  source="search"):
        return None
    return max((g for g in gd.active_gems if set(g.weapon_types) & set(main.weapon_types) and has_direct_cloud(gd, g)),
               key=lambda g: (g.tier, g.name), default=None)


PUSTULES_ALIVE = 12
PUSTULE_SECONDS = 1.6  # until the Poison of a gas cloud has set one off


def pustules_grow(gd: GameData, main: GemInfo, witnesses) -> bool:
    """A gas cloud cast by hand poisons Toxic Pustules, which then grow and burst. Its time and mana are paid as a
    partner's. Clouds of a mirage or of the other weapon set are not assumed to lie under them."""
    from .official_credit import allowed

    if main.name != "Toxic Growth":
        return False
    own = next((w for w in witnesses or () if w.index == 1), None)
    source = own and next((
        w for w in witnesses if w.index != 1 and w.weapon_set == own.weapon_set and w.speed > 0
        and not w.is_meta and not w.is_reservation and not w.trigger_rate
        and not str(w.label or "").strip().lower().startswith(("clear", "set-2 clear", "travel (", "spirit (", "mirage"))
        and w.gem_name in gd.gems_by_name
        and has_direct_cloud(gd, gd.gems_by_name[w.gem_name])), None)
    return bool(source and allowed("toxic_growth_outside_poison", "growth", actor=source.gem_name, action=main.name,
                                   source="gas_rotation"))


def pustules_kept(main: GemInfo, stats: BuildStats, witnesses) -> float:
    """Share of the pustules that burst before newer ones take their place.

    Covers both main-skill Toxic Growth (`index == 1`) and secondary `includeInFullDPS=True` Toxic Growth groups.
    """
    tg_groups = [
        w for w in (witnesses or ())
        if w.gem_name == "Toxic Growth" and w.stat_set == 2
        and (w.index == 1 or w.included_in_full_dps)
    ]
    if not tg_groups:
        return 1.0
    worst = 1.0
    for tg in tg_groups:
        spd = stats.speed if (tg.index == 1 and main.name == "Toxic Growth") else tg.speed
        projs = max(1.0, tg.projectile_count, stats.projectile_count if tg.index == 1 else 1.0)
        alive = spd * projs * PUSTULE_SECONDS
        if alive > 0:
            worst = min(worst, PUSTULES_ALIVE / alive)
    return worst


def _copied_clouds(gem: GemInfo, paid: BuildStats, blast_ev: EvaluationResult) -> tuple[BuildStats, str]:
    """Each cloud is hit apart, so one enemy takes several explosions of a ring. Two are paid, as on a pack."""
    from .official_credit import allowed
    from .rotation_optimizer import WEAPON_OR_SKILL_SWAP_SECONDS
    from .trigger_rotation import copied_pack_stats

    # It takes in arrows, spears and bolts. Its text does not name grenades.
    copier = None if "grenade" in gem.tags else next((w for w in blast_ev.group_witnesses if w.vortex_copies >= 2), None)
    if not copier or not allowed("blazing_vortex_copies", "one_enemy", actor=copier.gem_name, action=gem.name,
                                 source="gas_rotation"):
        return paid, ""
    swap = 0.0 if copier.weapon_set in (0, blast_ev.active_weapon_set) else 2 * WEAPON_OR_SKILL_SWAP_SECONDS
    updated = copied_pack_stats(paid, copier, renew=True, swap=swap)
    return updated, f", {copier.gem_name} copies" if updated is not paid else ""


def paid_ground_stats(
    gd: GameData, gem: GemInfo, base_ev: EvaluationResult, cloud_ev: EvaluationResult,
    blast_ev: EvaluationResult, *, pack: bool = False, copies: bool = False,
) -> tuple[BuildStats, str]:
    """Model an aimed, moving rotation. Other playstyles retain the base evaluation.

    For each shot place the cloud ahead, then travel one initial radius to
    overlap its edge. No simultaneous moving attacks, free repeats on residual
    terrain, self-detonation, or 20% bonus for a Detonator-tagged skill.
    `copies` asks for the clouds a Blazing Vortex adds on one enemy.
    """
    from .official_credit import allowed
    from .trigger_rotation import pack_copies

    st = base_ev.stats
    if not has_direct_cloud(gd, gem) or any(
        not e.ok or e.main_skill_name != gem.name or e.stats.spirit_unreserved < 0
        or e.active_weapon_set != base_ev.active_weapon_set for e in (base_ev, cloud_ev, blast_ev)
    ):
        return st, ""
    trail = next((w for w in base_ev.group_witnesses
                  if w.is_reservation and w.weapon_set == base_ev.active_weapon_set
                  and has_ignited_trail(gd, gd.gems_by_name.get(w.gem_name))), None)
    clouds = [w for w in cloud_ev.group_witnesses
              if w.gem_name == gem.name and w.weapon_set == base_ev.active_weapon_set]
    # The films show clouds of Gas Arrow. A grenade's cloud is a part of its own, closed until it has a film.
    part = "grenade_explosion" if "grenade" in gem.tags else "explosion"
    if not trail or len(clouds) != 1 or not allowed(
            "ignited_ground_gas_explosion", part, actor=trail.gem_name, action=gem.name, source="gas_rotation"):
        return st, ""
    cloud = clouds[0]
    blast = blast_ev.stats
    speed = st.move_speed_mod * load_game_constants()["baseMoveSpeed"]
    if any(not isfinite(x) or x <= 0 for x in (
        speed, cloud.area_radius, cloud.duration, blast.speed, blast.effective_dps,
    )):
        return st, ""
    travel = (cloud.area_radius / 10) / speed
    if travel >= cloud.duration:
        return st, ""
    # Speed can already be cooldown-limited. Never use a faster attack than
    # the PoB output. The explosion is the replacement damage event.
    rate = 1 / (1 / blast.speed + travel)
    uptime = rate / blast.speed
    paid = replace(blast, speed=rate, effective_dps=blast.effective_dps * uptime,
                   mana_per_second_cost=blast.mana_per_second_cost * uptime,
                   life_per_second_cost=blast.life_per_second_cost * uptime)
    note = f"{trail.gem_name} contact after {travel:.2f}s, {rate:.3f} explosions/s"
    if pack:
        for copier in blast_ev.group_witnesses:
            if copier.vortex_copies and copier.weapon_set == base_ev.active_weapon_set:
                updated = pack_copies(paid, copier, gem)
                if updated is not paid:
                    note += f", {copier.gem_name} pack copies"
                paid = updated
                break
    elif copies:
        paid, copied = _copied_clouds(gem, paid, blast_ev)
        note += copied
    return (paid, note) if paid.effective_dps > st.effective_dps else (st, "")
