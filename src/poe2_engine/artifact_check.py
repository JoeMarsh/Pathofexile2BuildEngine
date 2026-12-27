"""Q2: one recommendation maps to one reopened artifact.

Identity is the SHA-256 of the final serialized XML, taken after every edit, in canonical form. PoB writes
an element's attributes in a different order from one process to the next, so the order (and other spelling
with no meaning in XML, such as quote style) is not identity. Every name, value, text and element order is.
`structure` reads those same bytes without PoB, so a changed weapon set, skill, support, tree, stage or config input
changes the recorded digest. `reopen` loads the bytes in PoB and reports what it dropped or disabled.
`verify` compares a stored record with the bytes a user would actually import.

Rare items carry affix witnesses (`affix_witness.py`). Prices carry their basis. An affordability
claim is suppressed when the feed is empty or stale or a pivotal item has no quote.
"""

from __future__ import annotations

import hashlib
import json
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

from .pob_xml import decode_pob_code

# PoB reports attribute and Spirit balances as floats. A shortfall smaller than this is rounding.
BALANCE_TOLERANCE = 1e-4
# Reopened damage may differ from the exporting evaluation by float formatting in the XML only.
DPS_RELATIVE_TOLERANCE = 1e-4
WEAPON_SLOTS = ("Weapon 1", "Weapon 2", "Weapon 1 Swap", "Weapon 2 Swap")
PRICE_BASES = ("quoted", "floor", "estimate", "unknown")


class ArtifactMismatch(ValueError):
    """The bytes offered are not the artifact the record describes."""


def _bytes(xml: str | bytes) -> bytes:
    return xml if isinstance(xml, bytes) else xml.encode("utf-8")


def artifact_id(xml: str | bytes) -> str:
    """Identity of a build file. Unreadable bytes are identified as they are, and never equal a readable file."""
    raw = _bytes(xml)
    try:
        canonical = ET.canonicalize(xml_data=raw.decode("utf-8"), with_comments=True)
    except (ET.ParseError, UnicodeDecodeError, ValueError):
        return hashlib.sha256(b"unreadable\0" + raw).hexdigest()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def code_artifact_id(pob_code: str) -> str:
    """Identity of the XML inside an import code. The code's own compression bytes are not identity."""
    return artifact_id(decode_pob_code(pob_code))


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def structure(xml: str | bytes) -> dict[str, Any]:
    """Canonical content of a PoB2 build file, read from the bytes alone."""
    root = ET.fromstring(_bytes(xml))
    build = root.find("Build")
    tree = root.find("Tree")
    spec = None
    if tree is not None:
        specs = tree.findall("Spec")
        active = int(tree.get("activeSpec", "1") or 1)
        spec = specs[active - 1] if 0 < active <= len(specs) else None
    items_el = root.find("Items")
    raw_items = {}
    slots: dict[str, str] = {}
    runes: dict[str, str] = {}
    if items_el is not None:
        for item in items_el.findall("Item"):
            raw_items[item.get("id", "")] = "\n".join(
                line.strip() for line in (item.text or "").strip().splitlines() if line.strip())
        sets = items_el.findall("ItemSet")
        chosen = next((s for s in sets if s.get("id") == items_el.get("activeItemSet", "1")), sets[0] if sets else None)
        if chosen is not None:
            for slot in chosen.findall("Slot"):
                item_id = slot.get("itemId", "0")
                if item_id not in ("", "0"):
                    slots[slot.get("name", "")] = raw_items.get(item_id, f"missing item {item_id}")
            for rune in chosen.findall("RuneSlot"):
                if rune.get("runeName", "None") != "None":
                    runes[rune.get("slotName", "")] = rune.get("runeName", "")
    groups = []
    skills_el = root.find("Skills")
    if skills_el is not None:
        sets = skills_el.findall("SkillSet")
        chosen = next((s for s in sets if s.get("id") == skills_el.get("activeSkillSet", "1")), sets[0] if sets else None)
        for skill in (chosen.findall("Skill") if chosen is not None else ()):
            groups.append({
                "enabled": skill.get("enabled", "true"), "slot": skill.get("slot", ""),
                "sets": [skill.get(k, "") for k in ("set1", "set2", "set3")],
                "includeInFullDPS": skill.get("includeInFullDPS", ""),
                "mainActiveSkill": skill.get("mainActiveSkill", ""),
                "gems": [{k: gem.get(k, "") for k in ("nameSpec", "level", "quality", "enabled", "count", "skillPart",
                                                      "skillId", "variantId")}
                         for gem in skill.findall("Gem")],
            })
    config = {}
    cfg = root.find("Config")
    if cfg is not None:
        sets = cfg.findall("ConfigSet")
        chosen = next((s for s in sets if s.get("id") == cfg.get("activeConfigSet", "1")), sets[0] if sets else None)
        for inp in (chosen.findall("Input") if chosen is not None else cfg.findall("Input")):
            config[inp.get("name", "")] = next((inp.get(k) for k in ("number", "string", "boolean") if inp.get(k) is not None), "")
    out = {
        "class": build.get("className", "") if build is not None else "",
        "ascendancy": build.get("ascendClassName", "") if build is not None else "",
        "level": build.get("level", "") if build is not None else "",
        "mainSocketGroup": build.get("mainSocketGroup", "") if build is not None else "",
        "tree": {
            "version": spec.get("treeVersion", "") if spec is not None else "",
            "nodes": sorted(int(n) for n in (spec.get("nodes", "") if spec is not None else "").split(",") if n.strip()),
            "overrides": sorted(ET.tostring(el, encoding="unicode").strip()
                                for el in (spec.findall("./Overrides/*") if spec is not None else ())),
            "weaponSetNodes": sorted(
                (el.tag, tuple(sorted(el.attrib.items()))) for el in (spec.findall("./WeaponSet*") if spec is not None else ())),
        },
        "weaponSets": {name: slots.get(name, "") for name in WEAPON_SLOTS},
        "useSecondWeaponSet": items_el.get("useSecondWeaponSet", "") if items_el is not None else "",
        "slots": dict(sorted(slots.items())),
        "runes": dict(sorted(runes.items())),
        "skillGroups": groups,
        "config": dict(sorted(config.items())),
    }
    out["tree"]["weaponSetNodes"] = [[tag, list(map(list, attrs))] for tag, attrs in out["tree"]["weaponSetNodes"]]
    return out


def section_digests(struct: dict[str, Any]) -> dict[str, str]:
    """One digest per claim boundary, so a mismatch names what changed."""
    return {
        "character": _digest([struct["class"], struct["ascendancy"], struct["level"]]),
        "tree": _digest(struct["tree"]),
        "weapon_set_1": _digest([struct["weaponSets"]["Weapon 1"], struct["weaponSets"]["Weapon 2"]]),
        "weapon_set_2": _digest([struct["weaponSets"]["Weapon 1 Swap"], struct["weaponSets"]["Weapon 2 Swap"]]),
        "equipment": _digest([struct["slots"], struct["runes"]]),
        "skills": _digest([struct["mainSocketGroup"], struct["skillGroups"]]),
        "config": _digest(struct["config"]),
    }


def reopen(worker: Any, xml: str | bytes) -> dict[str, Any]:
    """Load the exact bytes in PoB and report what the importer changed or refused."""
    text = _bytes(xml).decode("utf-8")
    raw = worker.inspect_xml(text)
    if not raw.get("ok"):
        return {"ok": False, "problems": ["import_failed"], "error": str(raw.get("error", ""))[:300]}
    from .pob_runtime import BuildStats

    ins = raw.get("inspection") or {}
    stats = raw.get("stats") or {}
    st = BuildStats.from_dict(stats)
    balances = {"str": st.str_val - st.req_str, "dex": st.dex_val - st.req_dex, "int": st.int_val - st.req_int}
    spirit = st.spirit_unreserved
    problems = []
    if ins.get("droppedNodes") or ins.get("weaponSetDriftNodes"):
        problems.append("nodes")
    if ins.get("droppedSlots"):
        problems.append("slots")
    if ins.get("disabledItemSlots") or st.disabled_item_slots:
        problems.append("disabled")
    if min(balances.values()) < -BALANCE_TOLERANCE:
        problems.append("attributes")
    if spirit is not None and float(spirit) < -BALANCE_TOLERANCE:
        problems.append("spirit")
    parsed_tree = (structure(text).get("tree") or {})
    node_digest = _digest([
        sorted(int(n) for n in (parsed_tree.get("nodes") or ())),
        {str(k): sorted(int(n) for n in v) for k, v in sorted((parsed_tree.get("weaponSets") or {}).items())},
        sorted(int(n) for n in (ins.get("droppedNodes") or ())),
        sorted(int(n) for n in (ins.get("weaponSetDriftNodes") or ())),
    ])
    return {
        "ok": True, "problems": problems,
        "droppedNodes": list(ins.get("droppedNodes") or ()),
        "weaponSetDriftNodes": list(ins.get("weaponSetDriftNodes") or ()),
        "passiveNodeDigest": node_digest,
        "droppedSlots": list(ins.get("droppedSlots") or ()),
        "disabledItemSlots": list(ins.get("disabledItemSlots") or ()),
        "attributeBalance": balances, "spiritUnreserved": spirit,
        "mainSkill": raw.get("mainSkillName", ""), "supports": list(raw.get("appliedSupports") or ()),
        "weaponSetsUsed": [int(raw.get("weaponSet1Used") or 0), int(raw.get("weaponSet2Used") or 0)],
        "activeWeaponSet": raw.get("activeWeaponSet"),
        "socketGroups": [{"label": g.get("label", ""), "gems": [gem.get("name", "") for gem in g.get("gems") or ()]}
                         for g in ins.get("socketGroups") or ()],
        "equipped": sorted(s.get("slot", "") for s in ins.get("equippedSlots") or ()),
        "effectiveDPS": float(stats.get("effectiveDPS") or 0.0),
        "usedPassives": raw.get("usedPassives"), "usedAscendancy": raw.get("usedAscendancy"),
    }


@dataclass
class ArtifactRecord:
    """What a recommendation claims about one file. Stored beside the build, never recomputed from the claim."""

    artifact_id: str
    sections: dict[str, str]
    variant: str = ""  # softcore | hardcore | ssf | ...
    stage: str = ""  # campaign stage or "endgame"
    effective_dps: float = 0.0
    rotation_digest: str = ""  # digest of the priced rotation the claim used
    price_digest: str = ""
    witness_digest: str = ""
    problems: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ArtifactRecord":
        return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})


def record(xml: str | bytes, *, variant: str, stage: str, effective_dps: float = 0.0, rotation: Any = None,
           prices: "PriceSummary | None" = None, witnesses: Iterable[dict] | None = None,
           reopened: dict[str, Any] | None = None) -> ArtifactRecord:
    """Create the record from the FINAL bytes. Call it after the last edit, not before."""
    return ArtifactRecord(
        artifact_id=artifact_id(xml), sections=section_digests(structure(xml)), variant=variant, stage=stage,
        effective_dps=float(effective_dps), rotation_digest=_digest(rotation) if rotation is not None else "",
        price_digest=_digest(prices.to_dict()) if prices is not None else "",
        witness_digest=_digest(list(witnesses)) if witnesses is not None else "",
        problems=list((reopened or {}).get("problems") or ()),
    )


def verify(rec: ArtifactRecord, xml: str | bytes, *, variant: str | None = None, stage: str | None = None,
           rotation: Any = None, prices: "PriceSummary | None" = None, witnesses: Iterable[dict] | None = None,
           reopened: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """Every discrepancy between a record and the bytes on offer. Empty means the claim still stands.

    Each row names the claim it invalidates: `artifact` (any content differs), a structural section,
    `variant`, `stage`, `rotation`, `price`, `rare_witness`, `import` or `damage`.
    """
    out: list[dict[str, str]] = []
    add = lambda claim, detail: out.append({"claim": claim, "detail": detail})  # noqa: E731
    if artifact_id(xml) != rec.artifact_id:
        now = section_digests(structure(xml))
        changed = sorted(k for k in now if now[k] != rec.sections.get(k))
        add("artifact", "content differs from the recorded artifact"
            + (f"; changed: {', '.join(changed)}" if changed else "; content sections equal (formatting or metadata only)"))
        for name in changed:
            add(name, f"{name} differs from the recorded artifact")
    if variant is not None and variant != rec.variant:
        add("variant", f"recorded {rec.variant!r}, offered {variant!r}")
    if stage is not None and stage != rec.stage:
        add("stage", f"recorded {rec.stage!r}, offered {stage!r}")
    if rotation is not None and _digest(rotation) != rec.rotation_digest:
        add("rotation", "priced rotation differs from the one the claim used")
    if prices is not None and _digest(prices.to_dict()) != rec.price_digest:
        add("price", "price evidence differs from the one the claim used")
    if witnesses is not None and _digest(list(witnesses)) != rec.witness_digest:
        add("rare_witness", "rare item witnesses differ from the ones the claim used")
    if reopened is not None:
        if not reopened.get("ok"):
            add("import", "PoB could not load the artifact")
        else:
            for problem in reopened.get("problems") or ():
                add("import", f"PoB reopened the artifact with a problem: {problem}")
            if rec.effective_dps > 0:
                rel = abs(reopened.get("effectiveDPS", 0.0) - rec.effective_dps) / max(1.0, rec.effective_dps)
                if rel > DPS_RELATIVE_TOLERANCE:
                    add("damage", f"reopened damage differs by {rel:.4%} (tolerance {DPS_RELATIVE_TOLERANCE:.2%}, "
                                  "which covers number formatting in the file only)")
    return out


def require_exact(rec: ArtifactRecord, xml: str | bytes, **kw: Any) -> None:
    found = verify(rec, xml, **kw)
    if found:
        raise ArtifactMismatch("; ".join(f"{d['claim']}: {d['detail']}" for d in found))


# --- rare item witnesses ---------------------------------------------------------------------------


def rare_witnesses(spec: dict[str, Any], bases: dict[str, Any], *, max_item_level: int = 82) -> list[dict[str, Any]]:
    """One row per generated rare, including weapon swaps. Nothing is skipped silently.

    state: `resolved` (every explicit line explained by a legal affix combination within `max_item_level`),
    `unexplained` (no legal combination), `too_high_level` or `unresolved_base` (base not in the catalogue).
    """
    from .affix_witness import explain_explicit

    rows = []
    for item in spec.get("items") or ():
        raw = str(item.get("raw", "")).splitlines()
        if not raw or raw[0].strip() != "Rarity: RARE":
            continue
        slot = item.get("slot", "")
        base_name = raw[2].strip() if len(raw) > 2 else ""
        row = {"slot": slot, "base": base_name, "swap": "Swap" in slot, "lines": [], "witness": None,
               "required_item_level": None, "state": "unresolved_base"}
        base = bases.get(base_name)
        start = next((i + 1 + int(line.split(":")[1]) for i, line in enumerate(raw) if line.startswith("Implicits:")), None)
        if base is None or start is None:
            row["reason"] = "base not in catalogue" if base is None else "no implicit count in item text"
            rows.append(row)
            continue
        lines = [line.strip() for line in raw[start:] if line.strip()]
        mods = explain_explicit(lines, base["tags"], include_veiled=True)
        level = max((m["level"] for m in mods or []), default=None)
        row.update(lines=lines, witness=mods, required_item_level=level)
        if mods is None:
            row["state"] = "unexplained"
        elif level is not None and level > max_item_level:
            row["state"] = "too_high_level"
        else:
            row["state"] = "resolved"
        rows.append(row)
    return rows


def witness_summary(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    rows = list(rows)
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    open_rows = [f"{r['slot']}: {r['state']}" for r in rows if r["state"] != "resolved"]
    return {"rares": len(rows), "counts": counts, "unresolved": open_rows, "all_resolved": not open_rows}


# --- price provenance ------------------------------------------------------------------------------


@dataclass(frozen=True)
class PriceLine:
    name: str
    kind: str  # unique | rune | support | rare | currency
    divines: float
    basis: str  # quoted | floor | estimate | unknown
    note: str = ""

    def __post_init__(self) -> None:
        if self.basis not in PRICE_BASES:
            raise ValueError(f"Unsupported price basis {self.basis!r}")


def price_unique(snapshot: Any, name: str) -> PriceLine:
    """Where `EconomySnapshot.price_of_unique` would get its number, stated instead of merged."""
    from .economy import CHASE_UNIQUE_FLOOR_DIVINES

    low = name.lower()
    quoted = next((v for k, v in (snapshot.unique_prices_divine or {}).items() if k == name or k.lower() == low), None)
    floor = CHASE_UNIQUE_FLOOR_DIVINES.get(low.partition("|")[0])
    if quoted is not None:
        pooled = low.partition("|")[0] in (snapshot.pooled_uniques or ())
        if pooled and floor and floor > quoted:
            return PriceLine(name, "unique", float(floor), "floor", "pooled listing below the usable-variant floor")
        return PriceLine(name, "unique", float(quoted), "quoted", f"feed {snapshot.source}")
    if floor is not None:
        return PriceLine(name, "unique", float(floor), "floor", "no listing, engine floor table")
    return PriceLine(name, "unique", 0.0, "unknown", "no listing and no floor")


@dataclass
class PriceSummary:
    lines: list[PriceLine]
    feed_source: str
    feed_age_hours: float | None
    feed_listings: int
    route: str = "trade"  # trade | ssf

    @property
    def subtotals(self) -> dict[str, float]:
        return {b: round(sum(line.divines for line in self.lines if line.basis == b), 4) for b in PRICE_BASES}

    def to_dict(self) -> dict[str, Any]:
        return {"lines": [asdict(line) for line in self.lines], "feed_source": self.feed_source,
                "feed_age_hours": self.feed_age_hours, "feed_listings": self.feed_listings, "route": self.route,
                "subtotals": self.subtotals, "unknown_items": [line.name for line in self.lines if line.basis == "unknown"]}


def price_summary(snapshot: Any, lines: Iterable[PriceLine], *, route: str = "trade", now: float | None = None) -> PriceSummary:
    fetched = float(getattr(snapshot, "fetched_at", 0.0) or 0.0)
    age = None if fetched <= 0 else max(0.0, ((now if now is not None else time.time()) - fetched) / 3600.0)
    return PriceSummary(list(lines), str(getattr(snapshot, "source", "") or ""), age,
                        len(getattr(snapshot, "unique_prices_divine", {}) or {}), route)


def affordability_claim(summary: PriceSummary, budget_divines: float, *, max_feed_age_hours: float = 48.0,
                        pivotal_share: float = 0.25) -> dict[str, Any]:
    """Whether "fits this budget" may be shown, and why not.

    Unknown items are never treated as free. Floors and estimates are shown apart from quotes. The
    claim is suppressed when the feed is empty, offline or stale, when any item has no price, or when
    unquoted items make up more than `pivotal_share` of the total.
    """
    sub = summary.subtotals
    total = sub["quoted"] + sub["floor"] + sub["estimate"]
    reasons = []
    if summary.route == "ssf":
        reasons.append("ssf_has_no_market_price")
    if summary.feed_listings == 0 or summary.feed_source in ("", "fallback", "offline"):
        reasons.append("feed_empty_or_offline")
    elif summary.feed_age_hours is None or summary.feed_age_hours > max_feed_age_hours:
        reasons.append("feed_stale")
    unknown = [line.name for line in summary.lines if line.basis == "unknown"]
    if unknown:
        reasons.append("unpriced_items:" + "|".join(sorted(unknown)))
    unquoted = sub["floor"] + sub["estimate"]
    if total > 0 and unquoted / total > pivotal_share:
        reasons.append(f"unquoted_share_{unquoted / total:.0%}_exceeds_{pivotal_share:.0%}")
    allowed = not reasons and total <= budget_divines
    if not reasons and total > budget_divines:
        reasons.append("over_budget")
    return {"claim_allowed": allowed, "reasons": reasons, "known_total_divines": round(total, 4),
            "quoted": sub["quoted"], "floor": sub["floor"], "estimate": sub["estimate"],
            "unknown_items": unknown, "budget_divines": budget_divines,
            "feed": {"source": summary.feed_source, "age_hours": summary.feed_age_hours, "listings": summary.feed_listings}}


def ssf_route(witness_rows: Iterable[dict[str, Any]], uniques: Iterable[str], known_ssf_sources: dict[str, str] | None = None
              ) -> dict[str, Any]:
    """SSF needs a way to obtain each item without trade. A rare needs a resolved witness. A unique needs a
    recorded source (boss, league mechanic). Anything else is unresolved and blocks an SSF claim."""
    sources = {k.lower(): v for k, v in (known_ssf_sources or {}).items()}
    open_items = [f"{r['slot']}: {r['state']}" for r in witness_rows if r["state"] != "resolved"]
    routes = {}
    for name in uniques:
        src = sources.get(name.lower())
        if src:
            routes[name] = src
        else:
            open_items.append(f"{name}: no recorded SSF source")
    return {"attainable": not open_items, "unresolved": open_items, "unique_sources": routes}


# --- exported records ------------------------------------------------------------------------------


def _export_rows(payload: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    rows = [("default", payload)]
    rows += [(name, v) for name, v in (payload.get("variants") or {}).items() if isinstance(v, dict)]
    for role, pmap in (payload.get("partnerVariants") or {}).items():
        if isinstance(pmap, dict):
            for partner, pv in pmap.items():
                if isinstance(pv, dict):
                    rows.append((f"partner:{role}:{partner}", pv))
    return rows


def attach_export_artifacts(payload: dict[str, Any]) -> dict[str, Any]:
    """Stamp each exported variant that carries an import code with the identity of its final XML."""
    for name, row in _export_rows(payload):
        code = row.get("pobCode")
        if not code:
            row.pop("artifact", None)
            continue
        try:
            xml = decode_pob_code(code)
            row["artifact"] = {"id": artifact_id(xml), "sections": section_digests(structure(xml)), "variant": name}
        except Exception as exc:  # an undecodable code is a finding, never a silent pass
            row["artifact"] = {"error": f"{type(exc).__name__}: {str(exc)[:160]}", "variant": name}
    return payload


def verify_export(payload: dict[str, Any], worker: Any = None) -> list[dict[str, str]]:
    """Reimport check for one export record: every code must decode to the artifact it is stamped with.

    With a worker, each distinct artifact is also reopened in PoB and its problems reported.
    """
    out: list[dict[str, str]] = []
    reopened: dict[str, dict[str, Any]] = {}
    for name, row in _export_rows(payload):
        code, art = row.get("pobCode"), row.get("artifact")
        if not code:
            if art:
                out.append({"variant": name, "claim": "artifact", "detail": "artifact stamp without an import code"})
            continue
        if not isinstance(art, dict) or "id" not in art:
            out.append({"variant": name, "claim": "artifact",
                        "detail": (art or {}).get("error", "import code has no artifact stamp")})
            continue
        try:
            xml = decode_pob_code(code)
        except Exception as exc:
            out.append({"variant": name, "claim": "artifact", "detail": f"import code does not decode: {exc}"})
            continue
        rec = ArtifactRecord(artifact_id=art["id"], sections=art.get("sections") or {}, variant=art.get("variant", name))
        found = verify(rec, xml, variant=name)
        if worker is not None and not found:
            key = rec.artifact_id
            if key not in reopened:
                reopened[key] = reopen(worker, xml)
            found = verify(rec, xml, variant=name, reopened=reopened[key])
        out += [{"variant": name, **d} for d in found]
    return out
