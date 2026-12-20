"""Standalone read-only CLI for emergent PoE2 1.0 Tier 1 / Tier 2 combo discovery.

Strictly read-only: NEVER mutates caches, archives, training state, or exports.
Pairs explicit mechanic primitives extracted from `game.sqlite` across skills,
supports, ascendancies, and uniques, prices destructible-object rotations with
`proxy_rotation.price_proxy_rotation(..., allow_tier2=True)`, skips `disproved`
interactions, and prints exact 1-2 yes/no verification questions for a 30-second
live in-game server check.

Usage:
    python scripts/combo_hypotheses.py
    python scripts/combo_hypotheses.py --tier 2 --top 15
    python scripts/combo_hypotheses.py --filter chayula
    python scripts/combo_hypotheses.py --tier 2 --scope comet --json
    python scripts/combo_hypotheses.py --json
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Ensure repo `src/` is importable when invoked directly as `python scripts/combo_hypotheses.py`
_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from poe2_engine.mechanic_primitives import (
    DestructibleObjectSpec,
    InteractionRegistry,
    PayoffPrimitiveSpec,
    PrimitiveCatalog,
    VerifiedInteraction,
    classify_interaction_tier,
    extract_mechanic_primitives,
    load_verified_interactions,
)
from poe2_engine.proxy_rotation import ProxyActor, ProxyRotationResult, price_proxy_rotation


@dataclass(frozen=True)
class HypothesisEntry:
    rule_id: str
    tier: int
    status: str
    producer: str
    consumer: str
    interaction_mode: str
    summary: str
    stat_ids: tuple[str, ...]
    conservative: ProxyRotationResult | None
    optimistic: ProxyRotationResult | None
    verification_questions: tuple[str, ...]
    sort_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "tier": self.tier,
            "status": self.status,
            "producer": self.producer,
            "consumer": self.consumer,
            "interaction_mode": self.interaction_mode,
            "summary": self.summary,
            "stat_ids": list(self.stat_ids),
            "conservative_lift": self.conservative.dps_lift if self.conservative else None,
            "optimistic_lift": self.optimistic.dps_lift if self.optimistic else None,
            "k_overlap": self.conservative.k_overlap if self.conservative else 0,
            "n_spawned": self.conservative.n_spawned if self.conservative else 0,
            "hits_to_break": self.conservative.hits_to_break if self.conservative else 0,
            "cycle_seconds": self.conservative.cycle_seconds if self.conservative else 0.0,
            "cycle_mana": self.conservative.cycle_mana if self.conservative else 0.0,
            "note": self.conservative.note if self.conservative else "",
            "verification_questions": list(self.verification_questions),
        }


def _benchmark_actors(
    obj: DestructibleObjectSpec,
    consumer_name: str,
    payoff: PayoffPrimitiveSpec | None,
    rule: VerifiedInteraction,
    *,
    aoe_mod: float = 1.0,
) -> tuple[ProxyActor, ProxyActor]:
    """Build normalized Lv20 benchmark actors (100k DPS consumer baseline) for relative lift pricing."""
    mode = rule.pricing_constraints.interaction_mode
    spawner_speed = (1.0 / obj.cast_time_s) if obj.cast_time_s > 0 else 1.25
    # Representative endgame hit scale: ~50k hit at 2.0/s (100k solo DPS)
    consumer_speed = 2.0 if mode not in ("shatter_burst", "ailment_consume") else 1.4
    consumer_hit = 50_000.0
    consumer_dps = consumer_hit * consumer_speed
    # Representative spawner explosion/shockwave hit relative to consumer
    spawner_hit = 75_000.0 if obj.object_kind in ("barricade_wall", "ice_crystal") else 45_000.0
    if mode == "decay_detonation":
        # Benchmark 15k Decay hit per hit * 1.0 chaos damage per decay
        decay_on_hit = 1.0
        payoff_per_decay = 35_000.0
    else:
        decay_on_hit = 0.0
        payoff_per_decay = 0.0

    spawner = ProxyActor(
        name=obj.skill_name,
        average_hit=spawner_hit,
        own_dps=spawner_hit * spawner_speed,
        speed=spawner_speed,
        cast_time_s=obj.cast_time_s,
        cooldown_s=obj.cooldown_s,
        mana_cost=obj.mana_cost,
        blast_radius_m=obj.blast_radius_m or 2.0,
        aoe_mod=aoe_mod,
        tags=obj.tags,
        stat_ids=obj.stat_ids,
    )
    consumer = ProxyActor(
        name=consumer_name,
        average_hit=consumer_hit,
        own_dps=consumer_dps,
        speed=consumer_speed,
        cast_time_s=(payoff.cast_time_s if payoff and payoff.cast_time_s > 0 else 0.5),
        cooldown_s=(payoff.cooldown_s if payoff else 0.0),
        mana_cost=(payoff.mana_cost if payoff and payoff.mana_cost > 0 else 45.0),
        blast_radius_m=(payoff.blast_radius_m if payoff and payoff.blast_radius_m > 0 else 2.0),
        aoe_mod=aoe_mod,
        chains=(payoff.chain_count if payoff else 0),
        forks=(payoff.forks if payoff else False),
        decay_on_hit=decay_on_hit,
        payoff_per_decay=payoff_per_decay,
        overkill_splash_frac=0.30 if "trampletoe" in consumer_name.lower() else (0.49 if "ash" in consumer_name.lower() else 0.30),
        destroy_on_hit=(payoff is not None and payoff.primitive_kind == "destroy_object_trigger"),
        tags=(payoff.tags if payoff else ()),
        stat_ids=(payoff.stat_ids if payoff else ()),
    )
    return spawner, consumer


def generate_hypotheses(
    catalog: PrimitiveCatalog,
    registry: InteractionRegistry,
    *,
    tier_filter: int | None = None,
    name_filter: str = "",
) -> list[HypothesisEntry]:
    """Enumerate and price Tier 1 & Tier 2 hypotheses across `catalog` and `registry`."""
    entries: list[HypothesisEntry] = []
    payoff_by_low = {p.source_name.lower(): p for p in catalog.payoffs}
    filt = name_filter.strip().lower()

    # 1. Price every non-disproved rule in verified_interactions.json against real game.sqlite specs
    for rule in registry.interactions:
        if rule.is_disproved:
            continue
        if tier_filter is not None and rule.tier != tier_filter:
            continue

        # Pick representative producer object from game.sqlite (if destructible-object rule)
        matched_objs: list[DestructibleObjectSpec] = []
        for obj_name, obj in catalog.destructible_objects.items():
            if rule.producer.matches(
                obj_name,
                tags=set(obj.tags),
                stats=set(obj.stat_ids),
                primitives={"spawns_destructible_object"},
            ):
                matched_objs.append(obj)

        consumer_label = rule.consumer.tokens[0] if rule.consumer.tokens else rule.consumer.name
        payoff = payoff_by_low.get(consumer_label.lower())

        if matched_objs:
            # Price each distinct matched destructible object (e.g., Frost Wall, Glacial Bolt, Grim Pillars)
            for obj in matched_objs:
                text_blob = f"{rule.id} {obj.skill_name} {rule.consumer.name} {rule.summary}".lower()
                if filt and filt not in text_blob:
                    continue
                sp_c, co_c = _benchmark_actors(obj, consumer_label, payoff, rule, aoe_mod=1.0)
                sp_o, co_o = _benchmark_actors(obj, consumer_label, payoff, rule, aoe_mod=1.6)
                res_c = price_proxy_rotation(
                    obj,
                    sp_c,
                    co_c,
                    registry=registry,
                    interaction=rule,
                    allow_tier2=True,
                    mana_pool=900.0,
                    mana_regen=60.0,
                )
                res_o = price_proxy_rotation(
                    obj,
                    sp_o,
                    co_o,
                    registry=registry,
                    interaction=rule,
                    allow_tier2=True,
                    mana_pool=1400.0,
                    mana_regen=120.0,
                    segment_spacing_m=max(0.55, rule.pricing_constraints.default_segment_spacing_m * 0.8),
                )
                score = max(res_c.dps_lift, res_o.dps_lift)
                ev_stats = tuple(dict.fromkeys([*rule.evidence.get("stat_ids", ()), *obj.stat_ids[:5]]))
                entries.append(
                    HypothesisEntry(
                        rule_id=rule.id,
                        tier=rule.tier,
                        status=rule.status,
                        producer=obj.skill_name,
                        consumer=rule.consumer.name,
                        interaction_mode=rule.pricing_constraints.interaction_mode,
                        summary=rule.summary,
                        stat_ids=ev_stats,
                        conservative=res_c,
                        optimistic=res_o,
                        verification_questions=rule.verification_questions,
                        sort_score=score,
                    )
                )
        else:
            # Non-object state-bridge rule (e.g., Herald of Chayula Decay -> Soulrend / Soul Extraction)
            text_blob = f"{rule.id} {rule.producer.name} {rule.consumer.name} {rule.summary}".lower()
            if filt and filt not in text_blob:
                continue
            ev_stats = tuple(rule.evidence.get("stat_ids", ()))
            # State-bridge rules get a conservative synthetic lift indicator when Decay 10x DoT applies
            score = 2.5 if rule.pricing_constraints.interaction_mode == "debuff_feed" else 1.5
            entries.append(
                HypothesisEntry(
                    rule_id=rule.id,
                    tier=rule.tier,
                    status=rule.status,
                    producer=rule.producer.name,
                    consumer=rule.consumer.name,
                    interaction_mode=rule.pricing_constraints.interaction_mode,
                    summary=rule.summary,
                    stat_ids=ev_stats,
                    conservative=None,
                    optimistic=None,
                    verification_questions=rule.verification_questions,
                    sort_score=score,
                )
            )

    # 2. Discover emergent unregistered Tier 2 pairings from catalog primitives
    #    (e.g., new uniques/ascendancies with on_kill_explosion or bell modifiers paired with objects)
    if tier_filter in (None, 2):
        known_pairs = {
            (e.producer.lower(), tok.lower())
            for e in entries
            for tok in e.consumer.split("|")
        }
        emergent_consumers = [
            p for p in catalog.payoffs
            if p.source_kind in ("unique", "ascendancy")
            and p.primitive_kind == "on_kill_explosion"
            and p.trigger_event in ("on_kill", "on_overkill")
        ]
        # Focus emergent on-kill scan on HP-bearing ice crystals / pillars (12,714 / 9,536 HP)
        hp_objects = [
            obj for obj in catalog.destructible_objects.values()
            if obj.object_kind == "ice_crystal" and obj.object_hp and obj.object_hp > 0
        ]
        for obj in hp_objects[:2]:  # Representative crystal spawners (e.g. Frost Wall, Grim Pillars)
            for p in emergent_consumers:
                if (obj.skill_name.lower(), p.source_name.lower()) in known_pairs:
                    continue
                # Skip if already covered by an existing rule (like Trampletoe)
                tier_chk, matched_rule = classify_interaction_tier(
                    obj.skill_name,
                    p.source_name,
                    registry=registry,
                    producer_tags=set(obj.tags),
                    consumer_tags=set(p.tags),
                    producer_primitives={"spawns_destructible_object"},
                    consumer_primitives={p.primitive_kind},
                )
                if matched_rule is not None:
                    continue
                text_blob = f"{obj.skill_name} {p.source_name} {p.detail}".lower()
                if filt and filt not in text_blob:
                    continue
                slug = f"emergent_{obj.skill_name.lower().replace(' ', '_')}_{p.source_name.lower().replace(' ', '_').replace(':', '').replace(chr(39), '')}"
                entries.append(
                    HypothesisEntry(
                        rule_id=slug,
                        tier=2,
                        status="unverified_hypothesis",
                        producer=obj.skill_name,
                        consumer=f"{p.source_name} ({p.source_kind})",
                        interaction_mode="overkill_splash" if p.trigger_event == "on_overkill" else "on_kill_explosion",
                        summary=f"Emergent client pairing: {obj.skill_name} (HP={obj.object_hp:.0f}) + {p.source_name} ({p.detail[:110]}).",
                        stat_ids=tuple(dict.fromkeys([*obj.stat_ids[:3], *p.stat_ids[:3]])),
                        conservative=None,
                        optimistic=None,
                        verification_questions=(
                            f"Spawn {obj.skill_name} beside a lone boss with {p.source_name} equipped/allocated and destroy a segment: does it count as a killed enemy and trigger {p.source_name}'s explosion onto the boss?",
                            f"If yes, does the explosion scale off the segment's {obj.object_hp:.0f} HP / overkill and overlap across multiple segments?",
                        ),
                        sort_score=1.25,
                    )
                )

    entries.sort(key=lambda e: (e.tier, -e.sort_score, e.rule_id, e.producer))
    return entries


def format_report(entries: list[HypothesisEntry], catalog: PrimitiveCatalog, *, top: int = 25) -> str:
    lines: list[str] = []
    counts = catalog.summary_counts()
    lines.append("=== PoE2 1.0 Emergent Combo Hypotheses (READ-ONLY) ===")
    lines.append(
        f"Source: {catalog.db_path} | Objects={counts['destructible_objects']} | "
        f"Payoffs={counts['payoffs']} | StateEdges={counts['state_edges']} | Constants={counts['game_constants']}"
    )
    lines.append("")

    for tier_num, heading in (
        (1, "[TIER 1 — VERIFIED (Active in Normal Training & Exports)]"),
        (2, "[TIER 2 — UNVERIFIED HYPOTHESES (0 DPS in Training; 30-Second In-Game Check Required)]"),
    ):
        bucket = [e for e in entries if e.tier == tier_num][:top]
        if not bucket:
            continue
        lines.append(heading)
        for idx, e in enumerate(bucket, 1):
            lift_str = ""
            if e.conservative is not None and e.optimistic is not None:
                lift_str = (
                    f" | lift={e.conservative.dps_lift:.2f}x..{e.optimistic.dps_lift:.2f}x "
                    f"(k={e.conservative.k_overlap}/{e.conservative.n_spawned}, "
                    f"hits={e.conservative.hits_to_break}, cycle={e.conservative.cycle_seconds:.2f}s, "
                    f"mana={e.conservative.cycle_mana:.0f})"
                )
            lines.append(f"  {idx}. {e.producer}  +  {e.consumer}  [{e.rule_id}]{lift_str}")
            lines.append(f"     Summary : {e.summary}")
            if e.stat_ids:
                lines.append(f"     Stats   : {', '.join(e.stat_ids[:8])}")
            if e.tier == 2 and e.verification_questions:
                for q_i, q in enumerate(e.verification_questions, 1):
                    lines.append(f"     Check Q{q_i}: {q}")
                lines.append(
                    f"     Action  : After 30s live test, update id='{e.rule_id}' in "
                    f"src/poe2_engine/verified_interactions.json -> status='verified' or 'disproved'."
                )
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=None, help="Path to game.sqlite (auto-detected if omitted)")
    parser.add_argument("--interactions", type=Path, default=None, help="Path to verified_interactions.json")
    parser.add_argument("--tier", type=int, choices=(1, 2), default=None, help="Filter to Tier 1 or Tier 2 only")
    parser.add_argument("--filter", type=str, default="", help="Case-insensitive substring filter (e.g. chayula, frost, bell)")
    parser.add_argument("--scope", help="Limit results to registered entries with this evidence scope")
    parser.add_argument("--top", type=int, default=25, help="Maximum entries printed per tier")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON to stdout")
    args = parser.parse_args(argv)

    catalog = extract_mechanic_primitives(db_path=args.db)
    registry = load_verified_interactions(args.interactions)
    entries = generate_hypotheses(catalog, registry, tier_filter=args.tier, name_filter=args.filter)

    if args.scope:
        entries = [e for e in entries if (rule := registry.get(e.rule_id))
                   and rule.evidence.get("scope") == args.scope]
    if args.json:
        payload = {
            "db_path": catalog.db_path,
            "counts": catalog.summary_counts(),
            "game_patch": registry.game_patch,
            "total_entries": len(entries),
            "entries": [
                {**e.to_dict(), "evidence": rule.evidence if (rule := registry.get(e.rule_id)) else {},
                 "registered": rule is not None}
                for e in entries[: args.top * 2]
            ],
        }
        print(json.dumps(payload, indent=2))
    else:
        print(format_report(entries, catalog, top=args.top))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
