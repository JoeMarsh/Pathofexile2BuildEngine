"""Convert measured Preview instances into the simulator's per-skill parameters."""
from functools import lru_cache
import json
from pathlib import Path


@lru_cache(maxsize=1)
def _definitions():
    return json.loads(Path(__file__).with_name("combat_mechanics.json").read_bytes())["skill_stats"]


def combat_parameters(instances):
    """Preserve zero values, effective level and multiple effects of one reservation."""
    definitions = _definitions()
    result = {}
    for instance in instances:
        name = instance["name"]
        if name not in definitions:
            continue
        params = result.setdefault(name, {})
        stats = instance.get("stats") or {}
        timers = instance.get("timers") or {}
        for key, field in definitions[name].items():
            if field in stats:
                params[key] = stats[field]
        for key in ("duration", "cooldown", "radius", "storedUses", "SpiritReservedBase"):
            if key in timers:
                params[key] = timers[key]
    return result


def training_verified(rule_id):
    """Only registry-confirmed interactions may earn resources or damage."""
    from .mechanic_primitives import load_verified_interactions

    rule = load_verified_interactions().get(rule_id)
    return bool(rule and rule.is_verified)


def requires_fire_infusion(gem):
    return any("fire-infused" in str(part.get("label", "")).lower()
               for part in (getattr(gem, "stat_sets", None) or ()))


def restrict_unproven_config(cfg, gem):
    """A socket or allocated grant is not evidence of recent activation."""
    cfg.pop("Unbound", None)
    if requires_fire_infusion(gem):
        cfg.pop("conditionInfusionConsumedRecently", None)


class ManaRemnantCycle:
    """Single-target estimate. Assume immediate collection of earned remnants."""

    def __init__(self, rule, crit):
        self.mana = rule["mana"]
        self.period = rule["period"] / 1000
        self.ailments = [(p / 100, duration) for p, duration in rule["ailments"] if p > 0 and duration > 0]
        self.crit = crit / 100
        self.ready = self.afflicted = self.progress = 0.0

    def advance(self, dt):
        self.ready = max(0, self.ready - dt)
        self.afflicted = max(0, self.afflicted - dt)

    def paid_hits(self, hits, rng):
        self.progress += hits
        gain = 0
        while self.progress >= 1:
            self.progress -= 1
            if self.afflicted > 0 and self.ready <= 1e-9 and rng.random() < self.crit:
                self.ready = self.period
                gain += self.mana
            for chance, duration in self.ailments:
                if rng.random() < chance:
                    self.afflicted = max(self.afflicted, duration)
        return gain


def infusion_encounter(stats, cycle, multiplier, witnessed):
    """Replace steady-state mana throttling with the live encounter debit."""
    from dataclasses import replace

    if not cycle.priced_infusion:
        return stats, multiplier, witnessed
    stats = replace(stats, mana_cost=stats.mana_cost + cycle.infusion_mana_per_use)
    eta = cycle.mana_throttle_mult
    if 0 < eta < 1:
        return stats, min(1.0, multiplier / eta), witnessed / eta
    return stats, multiplier, witnessed


def seed_cycle_seconds(*, hit, threshold, threshold_pct, duration, delay, rate, action_rate, cooldown):
    """Diagnostic single seed, mean direct hits, wait for impact before replanting.

    No movement, secondary hits, mana starvation or hit variance. The
    detonation cannot feed the cast that triggered it. Zero means no payout.
    """
    from math import ceil
    if min(hit, threshold, threshold_pct, duration, rate, action_rate) <= 0:
        return 0.0
    hits = ceil(threshold * threshold_pct / 100 / hit)
    impact = hits / rate + delay
    if impact >= duration:
        return 0.0
    return max(cooldown, 1 / action_rate + impact)


def fire_infusion_cycle(main, groups, casts_per_second, *, one_button, max_mana,
                        diagnostic=False, seed=None):
    """Bound an infused stat set by compatible, paid sources on a single boss.

    Return (DPS multiplier, extra mana per main cast). This never adds DPS
    above the witness. A missed detonation or pickup can lower actual uptime.
    Use the uninfused ignite chance to avoid bootstrapping from the payoff.
    """
    if main.infusion_element != "fire" or main.own_dps <= 0 or main.infusion_base_dps <= 0:
        return 1.0, 0.0
    rate = max(.01, casts_per_second)
    plain = min(1.0, main.infusion_base_dps / main.own_dps)
    siphon = diagnostic or training_verified("siphon_fire_pickup")
    manual = not one_button and (diagnostic or training_verified("living_bomb_fire_pickup"))
    if not siphon and not manual:
        return plain, 0.0
    rule = combat_rules()["fire_infusion"]
    chance = max((g.siphon_fire for g in groups if g.gem_name == rule["passive"]), default=0)
    passive = min(1.0, main.infusion_base_ignite / 100) * min(1.0, chance / 100) if siphon else 0.0
    supply, setup, cost = 0.0, 0.0, 0.0
    if manual and seed:
        for g in groups:
            if g.gem_name != rule["manual"] or g.speed <= 0 or g.mana_cost > max_mana:
                continue
            cycle = seed_cycle_seconds(**seed, rate=rate, action_rate=g.action_rate, cooldown=g.cooldown)
            if not cycle:
                continue
            # Project casts and setup onto the same wall-clock interval.
            casts = max(1, round((cycle - 1 / g.action_rate - seed["delay"]) * rate))
            supply = min(1 / casts, 1 - passive)
            setup = max(0, cycle * rate / casts - 1)
            cost = supply * g.mana_cost
            break
    fraction = min(1.0, passive + supply)
    return (plain + fraction * (1 - plain)) / (1 + setup), cost


@lru_cache(maxsize=1)
def combat_rules():
    """Data shared by rotation pricing, skill measurement and interactive replay."""
    return json.loads(Path(__file__).with_name("combat_mechanics.json").read_bytes())["rules"]


def measure_secondary_skills(worker, xml, *, attack_row=None):
    """Sample each configured group as primary to recover costs, rates and disable reasons.

    Intended for detailed evaluation and audits, not per-candidate training.
    An animation rate (CastRate) must not be replaced with cooldown-limited Speed.
    """
    import xml.etree.ElementTree as ET

    rules = combat_rules()
    root = ET.fromstring(xml)
    build = root.find("Build")
    result = {}
    fields = ("ManaCost", "ManaPercentCost", "ManaPercentPerSecondCost", "LifeCost",
              "LifePercentCost", "Cooldown", "Duration", "CastSpeed", "CastRate",
              "Speed", "AverageHit", "AreaOfEffectRadiusMetres")
    skills = root.find("Skills")
    if skills is None or build is None:
        return result
    sets = skills.findall("SkillSet")
    active = next((s for s in sets if s.get("id") == skills.get("activeSkillSet")), None)
    if active is None:
        active = sets[0] if sets else skills
    for index, group in enumerate(active.findall("Skill"), 1):
        if not len(group) or group.get("enabled") == "false" or group[0].get("enabled") == "false":
            continue
        name = group[0].get("nameSpec")
        parts = rules["measured_parts"].get(name, 0)
        if not parts:
            continue
        build.set("mainSocketGroup", str(index))
        original = group.get("mainActiveSkill", "1")
        for part in range(1, parts + 1):
            group.set("mainActiveSkill", str(part))
            evaluation = worker.evaluate_xml(ET.tostring(root, encoding="unicode"))
            if not evaluation.ok:
                continue
            raw = worker.skill_output()
            row = raw["stats"]
            key = name + " command" if raw["name"] == "Command" else raw["name"]
            if key in result and part == 1:
                continue
            values = {k: row[k] for k in fields if k in row}
            if raw.get("disabled"):
                values["disabled"] = raw["disabled"]
            if evaluation.stats.minion_hit_dps:
                values["minionDps"] = evaluation.stats.minion_hit_dps
            if attack_row and key in ("Gale Force", "Whirlwind") and row.get("AverageHit"):
                values["attack"] = attack_row(row)
            result[key] = values
        group.set("mainActiveSkill", original)
    tree = root.find("Tree/Spec")
    if tree is not None and str(rules["rupture_node"]) in tree.get("nodes", "").split(","):
        if not worker.evaluate_xml(xml).ok:
            raise ValueError("Cannot restore the source build to measure on-kill explosions")
        rule = worker.explosion_rule(rules["rupture_node"])
        if rule:
            result["EnemyExplode"] = rule
    return result


def apply_combat_measurements(mechanics, secondary, max_mana):
    """Attach the effective timing, resource costs, skill origins and command grants."""
    instances = mechanics.pop("instances", [])
    if instances:
        mechanics["params"] = combat_parameters(instances)
        fields = ("id", "name", "level", "quality", "source", "supports", "set")
        mechanics["sources"] = [{k: g[k] for k in fields if k in g} for g in instances]
    if secondary is None:
        return
    mechanics["costs"] = secondary
    if secondary.get("Elemental Conflux", {}).get("Duration"):
        mechanics["conflux"] = secondary["Elemental Conflux"]["Duration"]
    extra = mechanics.setdefault("extraSkills", {})
    params = mechanics.setdefault("params", {})
    for name, row in secondary.items():
        if name in extra:
            extra[name]["cost"] = row.get("ManaCost", 0) + round(row.get("ManaPercentCost", 0)*max_mana/100)
    for action, owner in combat_rules()["commands"].items():
        command = secondary.get(owner + " command")
        if command and command.get("Speed"):
            params[action] = {"owner": owner}
            extra[action] = {"cost": command.get("ManaCost", 0),
                             "rate": command.get("CastRate") or command["Speed"]}
