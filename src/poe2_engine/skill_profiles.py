"""PoB2-Native Active Skill Profile Probe & Disk Cache (`skill_profiles_v2.json`).

Sweeps `mainActiveSkill x statSet x skillPart` directly inside Headless PoB2 via
`ENGINE_PROBE_SKILL_PROFILE` once per patch (`~3s` total for the entire active gem catalog)
and caches empirical damage-share vectors, primary combat sub-skills, payoff conditions,
crossbow reload stats, and `skillFlags` for `O(1)` (`0 ms`) lookup everywhere in Engine v2.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from poe2_engine.config import CACHE_DIR, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import GameData, GemInfo
from poe2_engine.pob_runtime import PoBWorker

SKILL_PROFILES_FILENAME = "skill_profiles_v2.json"
SKILL_PROFILES_VERSION = 2


@dataclass(frozen=True)
class SubSkillRecord:
    main_active_skill: int
    active_skill_name: str
    stat_set: int
    stat_set_label: str
    skill_part: int
    part_name: str
    effective_dps: float
    damage_shares: dict[str, float]
    skill_flags: dict[str, bool]
    speed: float = 0.0
    firing_rate: float = 0.0
    reload_time: float = 0.0
    bolt_count: float = 0.0
    freeze_buildup_avg: float = 0.0
    shock_chance: float = 0.0
    ignite_chance: float = 0.0
    poison_chance: float = 0.0
    bleed_chance: float = 0.0

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "SubSkillRecord":
        return cls(
            main_active_skill=int(d.get("mainActiveSkill", 1) or 1),
            active_skill_name=str(d.get("activeSkillName", "") or ""),
            stat_set=int(d.get("statSet", 1) or 1),
            stat_set_label=str(d.get("statSetLabel", "") or ""),
            skill_part=int(d.get("skillPart", 1) or 1),
            part_name=str(d.get("partName", "") or ""),
            effective_dps=float(d.get("effectiveDPS", 0.0) or 0.0),
            damage_shares={str(k): float(v or 0.0) for k, v in (d.get("damageShares") or {}).items()},
            skill_flags={str(k): bool(v) for k, v in (d.get("skillFlags") or {}).items()},
            speed=float(d.get("speed", 0.0) or 0.0),
            firing_rate=float(d.get("firingRate", 0.0) or 0.0),
            reload_time=float(d.get("reloadTime", 0.0) or 0.0),
            bolt_count=float(d.get("boltCount", 0.0) or 0.0),
            freeze_buildup_avg=float(d.get("freezeBuildupAvg", 0.0) or 0.0),
            shock_chance=float(d.get("shockChance", 0.0) or 0.0),
            ignite_chance=float(d.get("igniteChance", 0.0) or 0.0),
            poison_chance=float(d.get("poisonChance", 0.0) or 0.0),
            bleed_chance=float(d.get("bleedChance", 0.0) or 0.0),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "mainActiveSkill": self.main_active_skill,
            "activeSkillName": self.active_skill_name,
            "statSet": self.stat_set,
            "statSetLabel": self.stat_set_label,
            "skillPart": self.skill_part,
            "partName": self.part_name,
            "effectiveDPS": round(self.effective_dps, 3),
            "damageShares": {k: round(v, 4) for k, v in self.damage_shares.items()},
            "skillFlags": dict(self.skill_flags),
            "speed": round(self.speed, 4),
            "firingRate": round(self.firing_rate, 4),
            "reloadTime": round(self.reload_time, 4),
            "boltCount": round(self.bolt_count, 2),
            "freezeBuildupAvg": round(self.freeze_buildup_avg, 3),
            "shockChance": round(self.shock_chance, 3),
            "igniteChance": round(self.ignite_chance, 3),
            "poisonChance": round(self.poison_chance, 3),
            "bleedChance": round(self.bleed_chance, 3),
        }


def classify_part_condition(stat_set_label: str, part_name: str, gem_desc: str = "") -> str:
    """Data-driven classification of gated payoff sub-skills from PoB2's `statSet.label` & `partName`."""
    lbl = f"{stat_set_label} {part_name}".strip().lower()
    dlow = (gem_desc or "").lower()
    if any(k in lbl for k in ("frozen", "icy blast", "shatter")):
        return "freeze"
    if ("explosion" in lbl or "improved bolt" in lbl) and ("consumes the freeze" in dlow or "freeze on enemies" in dlow):
        return "freeze"
    if "shock" in lbl and ("consum" in dlow or "vs shocked" in lbl or "shocked enemy" in lbl):
        return "shock"
    if "ambushing" in lbl:
        return "stealth"
    if "empowered" in lbl and "power charge" in dlow:
        return "power_charges"
    if "frenzy" in lbl and "consumes a frenzy charge" in dlow:
        return "frenzy_charges"
    if any(k in lbl for k in ("fire-infused", "cold-infused", "lightning-infused", "ignited ground", "firebolts", "lightning bolts")) and "infusion" in dlow:
        return "infusion"
    if "vs armour broken" in lbl:
        return "armour_break"
    if "enraged" in lbl and "rage" in dlow:
        return "rage"
    if "blood-enhanced" in lbl:
        return "blood_ground"
    if ("explosion" in lbl or "shockwave" in lbl) and "parried" in dlow:
        return "parried"
    if "shockwave" in lbl and any(
        k in dlow for k in ("primed for stun", "heavy stunning", "striking the anvil", "destroy the bells", "ethereal bell", "bell")
    ):
        return "stun_or_proxy"
    if "final burst" in lbl:
        return "final_burst"
    if any(k in lbl for k in ("wall", "crystal", "explosion")) and ("ice crystal" in dlow or "ice-crystal" in dlow):
        return "ice_crystal"
    if lbl.strip() == "beam" and "nearby enemies" in dlow:
        return "nearby_secondary"
    if lbl.strip() == "shards" and ("cone behind" in dlow or "behind the" in dlow or "ice shards" in dlow):
        return "behind_secondary"
    if "explosion" in lbl and ("blood loss" in dlow or "suffered blood loss" in dlow):
        return "bleed"
    if "serpent" in lbl and ("heavily poisoned" in dlow or "poisoned" in dlow):
        return "poison_proc"
    if "explosion" in lbl and any(k in dlow for k in ("detonator", "ignited", "ignite", "detonate")):
        return "detonator"
    if lbl.strip() in ("aftershock", "bolt", "shard") and any(
        k in dlow for k in ("aftershock", "after a short delay", "after a duration", "lightning bolt", "crystal", "shard")
    ):
        return "delayed_detonation"
    if "explosion" in lbl and any(k in dlow for k in ("after a short delay", "after a duration", "after a delay", "fuse")):
        return "delayed_detonation"
    return ""


@dataclass(frozen=True)
class SkillProfile:
    gem_id: str
    gem_name: str
    best: SubSkillRecord
    base: SubSkillRecord
    payoff_condition: str = ""
    parts: tuple[SubSkillRecord, ...] = field(default_factory=tuple)

    def active_record(
        self,
        has_freeze_enabler: bool = True,
        has_detonator: bool = False,
        has_power_charges: bool = False,
        has_shock_enabler: bool = True,
        has_frenzy_charges: bool = False,
        has_infusion: bool = False,
        has_armour_break: bool = False,
        has_rage: bool = False,
        has_bleed: bool = False,
        has_blood_ground: bool = False,
        has_parried: bool = False,
        has_poison_enabler: bool = False,
    ) -> SubSkillRecord:
        if not self.payoff_condition:
            return self.best
        cond_map = {
            "freeze": has_freeze_enabler,
            "detonator": has_detonator,
            "power_charges": has_power_charges,
            "shock": has_shock_enabler,
            "frenzy_charges": has_frenzy_charges,
            "infusion": has_infusion,
            "armour_break": has_armour_break,
            "rage": has_rage,
            "bleed": has_bleed,
            "blood_ground": has_blood_ground,
            "parried": has_parried,
            "poison_proc": has_poison_enabler,
        }
        if cond_map.get(self.payoff_condition, False):
            return self.best
        return self.base

    def damage_shares(self, **kwargs: bool) -> dict[str, float]:
        return dict(self.active_record(**kwargs).damage_shares)

    @property
    def flags(self) -> dict[str, bool]:
        return dict(self.best.skill_flags) if self.best is not None else {}

    def primary_element(self, **kwargs: bool) -> str | None:
        shares = self.damage_shares(**kwargs)
        best_elem = None
        best_val = 0.25
        for elem in ("Fire", "Cold", "Lightning", "Chaos", "Physical"):
            v = float(shares.get(elem, 0.0) or 0.0)
            if v > best_val:
                best_val = v
                best_elem = elem
        if best_elem == "Physical" or best_elem == "Chaos":
            return None
        return best_elem

    def effective_element_tags(self, gem: GemInfo, **kwargs: bool) -> set[str]:
        tags = {t.lower() for t in gem.tags}
        shares = self.damage_shares(**kwargs)
        for elem_cap, tag_low in (
            ("Fire", "fire"),
            ("Cold", "cold"),
            ("Lightning", "lightning"),
            ("Chaos", "chaos"),
            ("Physical", "physical"),
        ):
            if float(shares.get(elem_cap, 0.0) or 0.0) >= 0.25:
                tags.add(tag_low)
        flags = self.active_record(**kwargs).skill_flags
        for fk in ("attack", "spell", "melee", "projectile", "area", "trap", "totem", "minion", "channel", "merging", "crossbow", "duration"):
            if flags.get(fk):
                tags.add(fk)
        return tags

    def to_dict(self) -> dict[str, Any]:
        return {
            "gemId": self.gem_id,
            "gemName": self.gem_name,
            "payoffCondition": self.payoff_condition,
            "best": self.best.to_dict(),
            "base": self.base.to_dict(),
            "parts": [p.to_dict() for p in self.parts],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "SkillProfile":
        parts = tuple(SubSkillRecord.from_dict(p) for p in (d.get("parts") or ()))
        best = SubSkillRecord.from_dict(d["best"]) if d.get("best") else (parts[0] if parts else SubSkillRecord(1, "", 1, "", 1, "", 0.0, {}, {}))
        base = SubSkillRecord.from_dict(d["base"]) if d.get("base") else best
        return cls(
            gem_id=str(d.get("gemId", "")),
            gem_name=str(d.get("gemName", "")),
            best=best,
            base=base,
            payoff_condition=str(d.get("payoffCondition", "") or ""),
            parts=parts,
        )


def _fallback_profile_from_gem_metadata(gem: GemInfo) -> SkillProfile:
    """Zero-worker deterministic fallback from extracted PoB2 `gems.json` metadata when disk cache isn't built yet."""
    tags = {t.lower() for t in gem.tags}
    dlow = (gem.description or "").lower()
    shares = {"Physical": 0.0, "Fire": 0.0, "Cold": 0.0, "Lightning": 0.0, "Chaos": 0.0}
    for el_cap, el_low in (("Fire", "fire"), ("Cold", "cold"), ("Lightning", "lightning"), ("Chaos", "chaos"), ("Physical", "physical")):
        if el_low in tags:
            shares[el_cap] = 1.0
    # Detect explicit conversion mentions in statSet labels / description when gem lacks element tag
    if sum(shares.values()) == 0.0 or (shares["Physical"] > 0 and sum(shares.values()) == shares["Physical"]):
        for ss in (gem.stat_sets or ()):
            lbl = str(ss.get("label", "")).lower()
            if "frozen" in lbl or "icy" in lbl or "cold" in dlow:
                shares = {"Physical": 0.0, "Fire": 0.0, "Cold": 1.0, "Lightning": 0.0, "Chaos": 0.0}
                break
            if "lightning" in dlow or "shock" in lbl:
                shares = {"Physical": 0.0, "Fire": 0.0, "Cold": 0.0, "Lightning": 1.0, "Chaos": 0.0}
                break
            if "fire" in dlow or "ignit" in lbl:
                shares = {"Physical": 0.0, "Fire": 1.0, "Cold": 0.0, "Lightning": 0.0, "Chaos": 0.0}
                break
            if "chaos" in dlow or "poison" in dlow:
                shares = {"Physical": 0.0, "Fire": 0.0, "Cold": 0.0, "Lightning": 0.0, "Chaos": 1.0}
                break
    tot = sum(shares.values())
    if tot > 0:
        shares = {k: v / tot for k, v in shares.items()}
    flags = {
        "attack": "attack" in tags or gem.gem_type == "Attack",
        "spell": "spell" in tags or gem.gem_type == "Spell",
        "melee": "melee" in tags,
        "projectile": "projectile" in tags,
        "area": "area" in tags,
        "trap": "trap" in tags,
        "totem": "totem" in tags or gem.gem_type == "Totem",
        "minion": "minion" in tags or gem.gem_type == "Minion",
        "channel": "channelling" in tags,
        "crossbow": "ammunition" in tags or any("crossbow" in w.lower() for w in (gem.weapon_types or ())),
        "merging": "merging" in tags,
        "duration": "duration" in tags,
    }
    ss_idx = 1
    ss_lbl = ""
    payoff = ""
    for i, ss in enumerate(gem.stat_sets or ()):
        idx = int(ss.get("index", i + 1))
        lbl = str(ss.get("label", ""))
        cond = classify_part_condition(lbl, "", dlow)
        if cond:
            ss_idx = idx
            ss_lbl = lbl
            payoff = cond
            break
    rec = SubSkillRecord(1, gem.name, ss_idx, ss_lbl, 1, "", 0.0, shares, flags)
    base_rec = SubSkillRecord(1, gem.name, 1, "", 1, "", 0.0, shares, flags)
    return SkillProfile(gem.id, gem.name, best=rec, base=base_rec, payoff_condition=payoff, parts=(base_rec, rec) if payoff else (rec,))


def build_skill_profile_cache(
    game_data: GameData,
    cache_dir: Path = CACHE_DIR,
    worker: PoBWorker | None = None,
) -> dict[str, SkillProfile]:
    """Sweep all active skills in Headless PoB2 grouped by weapon setup and persist `skill_profiles_v2.json`."""
    from poe2_engine.gear import synthesize_gear_plan

    own_worker = worker is None
    w = worker or PoBWorker()
    profiles: dict[str, SkillProfile] = {}
    cls = next(iter(game_data.classes.values()))
    asc = cls.ascendancies[0]

    cfg = dict(HONEST_BOSS_CONFIG)
    cfg["conditionEnemyFrozen"] = True
    cfg["conditionEnemyChilled"] = True
    cfg["conditionEnemyShocked"] = True
    cfg["conditionEnemyIgnited"] = True
    cfg["usePowerCharges"] = True
    cfg["useFrenzyCharges"] = True

    try:
        by_wkey: dict[str, list[GemInfo]] = {}
        for gem in game_data.active_gems:
            if gem.spirit_cost > 0 and "minion" not in set(gem.tags) and gem.gem_type not in ("Attack", "Spell", "Minion", "Totem"):
                continue
            wkey = "|".join(sorted(gem.weapon_types or ()))
            by_wkey.setdefault(wkey, []).append(gem)

        for _wkey, glist in by_wkey.items():
            rep_gem = glist[0]
            try:
                gear = synthesize_gear_plan(game_data, rep_gem, tier_name="mid", char_level=90, ascendancy_name=asc.name)
            except Exception:
                continue
            items = []
            added_attr = False
            for it in gear.items:
                if not added_attr and it["slot"] in ("Ring 1", "Amulet", "Belt"):
                    items.append({"slot": it["slot"], "raw": it["raw"] + "\n+400 to all Attributes"})
                    added_attr = True
                else:
                    items.append(dict(it))
            base_spec = {
                "level": 90,
                "classId": cls.id,
                "ascendancyId": asc.id,
                "nodes": [cls.start_node_id],
                "items": items,
                "skills": [
                    {
                        "label": "Probe",
                        "enabled": True,
                        "includeInFullDPS": True,
                        "autoBestMinionSkill": True,
                        "gems": [{"id": rep_gem.id, "name": rep_gem.name, "level": 20, "quality": 20}],
                    }
                ],
                "mainSocketGroup": 1,
                "config": cfg,
                "includeExports": False,
            }
            ev0 = w.evaluate_spec(base_spec)
            if not ev0.ok:
                continue

            for gem in glist:
                w.evaluate_skills_fast(
                    [
                        {
                            "label": "Probe",
                            "enabled": True,
                            "includeInFullDPS": True,
                            "autoBestMinionSkill": "minion" in set(gem.tags),
                            "gems": [{"id": gem.id, "name": gem.name, "level": 20, "quality": 20}],
                        }
                    ],
                    main_socket_group=1,
                )
                res = w.probe_skill_profile(spec=None, socket_group_index=1)
                if not res.get("ok") or not res.get("parts"):
                    continue
                parts = tuple(SubSkillRecord.from_dict(p) for p in res["parts"])
                best = SubSkillRecord.from_dict(res["best"])
                cond = classify_part_condition(best.stat_set_label, best.part_name, gem.description or "")
                ungated = [
                    p for p in parts
                    if not classify_part_condition(p.stat_set_label, p.part_name, gem.description or "")
                ]
                primary_ungated = [p for p in ungated if p.stat_set == 1 and p.effective_dps > 0.0]
                base_rec = primary_ungated[0] if primary_ungated else (max(ungated, key=lambda p: p.effective_dps) if ungated else parts[0])
                prof = SkillProfile(
                    gem_id=gem.id,
                    gem_name=gem.name,
                    best=best,
                    base=base_rec,
                    payoff_condition=cond,
                    parts=parts,
                )
                profiles[gem.name.lower()] = prof
    finally:
        if own_worker:
            w.close()

    target_dir = Path(cache_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = target_dir / SKILL_PROFILES_FILENAME
    payload = {
        "version": SKILL_PROFILES_VERSION,
        "tree_version": str(game_data.tree_version),
        "generated_at": time.time(),
        "count": len(profiles),
        "profiles": {k: v.to_dict() for k, v in sorted(profiles.items())},
    }
    tmp = out_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(out_path)
    setattr(game_data, "_skill_profiles_v2_cache", profiles)
    return profiles


_GLOBAL_PROFILE_CACHE: dict[tuple[str, str], dict[str, SkillProfile]] = {}


def load_skill_profiles(game_data: GameData | None = None, cache_dir: Path = CACHE_DIR) -> dict[str, SkillProfile]:
    """Load `skill_profiles_v2.json` into memory (`0 ms` on subsequent lookups, even when `game_data` is omitted)."""
    if game_data is not None:
        cached = getattr(game_data, "_skill_profiles_v2_cache", None)
        if isinstance(cached, dict) and cached:
            return cached
    tree_ver = str(game_data.tree_version) if game_data is not None else ""
    gkey = (str(Path(cache_dir).resolve()), tree_ver)
    if gkey in _GLOBAL_PROFILE_CACHE:
        profs = _GLOBAL_PROFILE_CACHE[gkey]
        if game_data is not None:
            setattr(game_data, "_skill_profiles_v2_cache", profs)
        return profs
    path = Path(cache_dir) / SKILL_PROFILES_FILENAME
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if (
                isinstance(raw, dict)
                and int(raw.get("version", 0)) == SKILL_PROFILES_VERSION
                and (not tree_ver or str(raw.get("tree_version", "")) == tree_ver)
            ):
                profs = {
                    str(k).lower(): SkillProfile.from_dict(v)
                    for k, v in (raw.get("profiles") or {}).items()
                    if isinstance(v, dict)
                }
                _GLOBAL_PROFILE_CACHE[gkey] = profs
                if game_data is not None:
                    setattr(game_data, "_skill_profiles_v2_cache", profs)
                return profs
        except Exception:
            pass
    return {}


def get_skill_profile(
    game_data: GameData | None,
    gem: GemInfo,
    cache_dir: Path = CACHE_DIR,
) -> SkillProfile:
    """Return PoB2-probed `SkillProfile` in `0 ms` (with safe metadata fallback if uncached)."""
    profs = load_skill_profiles(game_data, cache_dir=cache_dir)
    hit = profs.get(gem.name.lower())
    if hit is not None:
        return hit
    return _fallback_profile_from_gem_metadata(gem)
