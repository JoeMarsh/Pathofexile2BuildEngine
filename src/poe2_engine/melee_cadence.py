"""Evaluate movement and timed final hits without granting a permanent stance."""
from dataclasses import replace

from .data_extractor import load_game_constants


def channel_contact(st, *, pack=False, seconds=None):
    """Bound a chosen hold by the time a full available mana pool can fund."""
    hold = seconds if seconds is not None else (1.0 if pack else 4.0)
    if not st.blood_magic and not st.has_infernal_flame and st.mana_per_second_cost > 0:
        drain = st.mana_per_second_cost - st.mana_regen - st.mana_leech_rate - st.mana_on_hit_rate
        pool = (st.mana_unreserved or st.mana) - st.mana_cost
        if drain > 0 and pool > 0:
            hold = min(hold, pool / drain)
    return hold


def sustained_attack(st, gem, supports, probe, *, pack=False):
    """Probe the same gear, enemy and skill with one different damage part or condition."""
    if st.speed <= 0 or st.spirit_unreserved < 0:
        return st, ""
    if (st.moving_skill_speed > 0 and st.skill_flags.get("channel")
            and any(s.name == "Momentum" for s in supports)):
        delay = 2 / (st.moving_skill_speed * load_game_constants()["baseMoveSpeed"])
        fraction = 1 - delay / channel_contact(st, pack=pack)
        if fraction > 0:
            moved = probe(None, {"momentumDamage": True})
            if moved and moved.effective_dps > st.effective_dps:
                dps = st.effective_dps + fraction * (moved.effective_dps - st.effective_dps)
                loss = st.blood_loss_hit_dps + fraction * (moved.blood_loss_hit_dps - st.blood_loss_hit_dps)
                return replace(st, effective_dps=dps, blood_loss_hit_dps=loss), f"Momentum after {delay:.2f}s"
    if not st.final_combo_part or "strike" not in gem.tags:
        return st, ""
    # Only use a distinct timed finisher. No Blood/Sand secondary projectiles.
    ready = bool(st.pulse_seconds)
    strike = probe(1, {}) if ready else st
    fin = st if ready else probe(st.final_combo_part, {})
    if (not strike or strike.speed <= 0 or strike.pulse_seconds or not fin
            or fin.pulse_seconds <= 0 or fin.speed <= 0):
        return st, ""
    # Bound contact by one attack window. A Ready opener has already
    # replaced the lead-in attacks and will be paid by melee_setup_costs.
    window = 1 / fin.speed
    pulses = max(1, window / fin.pulse_seconds)
    cycle = window if ready else 2 / strike.speed + window
    # The final strike both stabs and produces the additional drill hits.
    # PoB's dual-wield strike DPS includes both hands, but only one hits
    # on the opening attack. Ready skips the first two attacks.
    dual = strike.equipped_weapon1_type == strike.equipped_weapon2_type and bool(strike.equipped_weapon1_type)
    strikes = 1 if ready else (2.5 if dual else 3)
    hits = strike.total_dps * strikes / strike.speed + fin.total_dps * window * pulses
    uptime = min(1, fin.bleed_duration / cycle) * min(1, fin.hit_chance / 100)
    bleed = fin.bleed_dps * uptime
    if hits <= 0:
        return st, ""
    # CombinedDPS already contains hit and DoT damage. Recompose from
    # the unscaled components and apply target-life modifiers only once.
    # Amortize other ailments over their attack windows, never per pulse.
    secondary = (max(0, strike.total_dot_dps - strike.bleed_dps) * (cycle - window)
                 + max(0, fin.total_dot_dps - fin.bleed_dps) * window) / cycle
    dot = bleed + secondary
    dps = (hits / cycle + dot) * st.cull_multiplier * st.reservation_dps_multiplier
    return replace(st, effective_dps=dps, bleed_dps=bleed,
                   total_dot_dps=dot), f"{pulses:.2f} final pulses per {cycle:.2f}s"


def paid_blood_loss(st, groups, weapon_set, main_index=1):
    """Spend only hit-generated Blood Loss on one target during sustained contact."""
    if st.blood_loss_hit_dps <= 0 or st.speed <= 0 or st.spirit_unreserved < 0:
        return st, ""
    best, note = st, ""
    for w in groups:
        if (w.index == main_index or w.weapon_set not in (0, weapon_set)
                or w.trigger_rate or w.included_in_full_dps or w.is_meta
                or min(w.blood_loss_consumed, w.blood_loss_as_life_loss, w.blood_loss_rate_limit,
                       w.action_rate, w.speed, w.hit_chance, w.average_damage) <= 0):
            continue
        # Keep the same four-second contact window used to earn Momentum.
        # Pay animation time, not the whole cooldown, as lost contact.
        action = 1 / w.action_rate
        cycle = max(4 + action, 1 / w.speed, w.cooldown)
        contact = cycle - action
        duty = contact / cycle
        stored = min(st.total_dps, st.blood_loss_hit_dps) * contact
        consumed = stored * min(1, w.blood_loss_consumed) * min(1, w.hit_chance / 100)
        if consumed <= 0:
            continue
        # A surviving target has at least the life already lost to hits.
        # Cap delivery to the next consumption window at this lower bound.
        loss = min(consumed * w.blood_loss_as_life_loss, st.total_dps * contact * w.blood_loss_rate_limit * cycle)
        dps = (st.effective_dps * contact + w.average_damage + loss) / cycle
        if dps <= best.effective_dps:
            continue
        # Use the consuming skill's leech modifiers. Older witnesses only
        # carried the main skill's totals. Killing blows give no sustain here.
        fraction = w.blood_loss_consume_leech
        duration = w.blood_loss_leech_duration
        if fraction is None:
            fraction, duration = st.blood_loss_consume_leech, st.blood_loss_leech_duration
        instant = min(fraction, w.blood_loss_instant_leech)
        # Instant recovery is independent of the strongest ongoing instance.
        leech = consumed * (fraction - instant) / max(cycle, duration)
        leech = max(st.life_leech_rate * duty, leech) + consumed * instant / cycle

        def paid_cost(resource):
            per_use, per_sec = resource + "_cost", resource + "_per_second_cost"
            rate = st.speed / max(1.0, st.average_burst_hits)
            main = max(getattr(st, per_use) * rate, getattr(st, per_sec))
            extra = max(getattr(w, per_use), getattr(w, per_sec) / w.speed)
            return (main * contact + extra) / (cycle * rate)

        best = replace(st, effective_dps=dps, life_leech_rate=leech,
                       mana_leech_rate=st.mana_leech_rate * duty, mana_on_hit_rate=st.mana_on_hit_rate * duty,
                       life_on_hit_rate=st.life_on_hit_rate * duty, life_cost=paid_cost("life"),
                       mana_cost=paid_cost("mana"), life_per_second_cost=0, mana_per_second_cost=0)
        note = f"{w.gem_name} every {cycle:.2f}s, {consumed:.0f} Blood Loss consumed"
    return best, note


def spec_attack(worker, spec, ev, gem, supports, *, pack=False, allow_consumer=False):
    from copy import deepcopy

    def probe(part, config):
        candidate = deepcopy(spec)
        candidate.update(includeExports=False, config={**spec.get("config", {}), **config})
        if part:
            candidate["skills"][int(candidate.get("mainSocketGroup", 1)) - 1]["gems"][0]["statSet"] = part
        result = worker.evaluate_spec(candidate)
        if (result.ok and result.main_skill_name == gem.name and result.active_weapon_set == ev.active_weapon_set
                and result.stats.spirit_unreserved >= 0):
            return result.stats
        return None

    stats, note = sustained_attack(ev.stats, gem, supports, probe, pack=pack)
    if allow_consumer and not pack:
        stats, consumer = paid_blood_loss(stats, ev.group_witnesses, ev.active_weapon_set,
                                          int(spec.get("mainSocketGroup", 1)))
        note = ", ".join(filter(None, (note, consumer)))
    return (replace(ev, stats=stats), note) if note else (ev, "")
