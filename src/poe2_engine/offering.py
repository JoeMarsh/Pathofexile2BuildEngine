"""Check skeleton availability before allowing PoB's unconditional offering aura."""

from typing import Any

from .data_extractor import GameData, _GRANTS_SKILL_RE


def _weapon_set(slot: str) -> int:
    if not slot.startswith("Weapon "):
        return 0
    return 3 if slot.endswith(" Set 3") else 2 if slot.endswith(" Swap") else 1


def missing_offering_targets(
    data: GameData, skills: list[dict[str, Any]], active_set: int = 1, items: list[dict[str, Any]] | None = None,
) -> dict[int, tuple[int, int]]:
    """Return group index -> (available, required) on the cast set.

    This proves eligibility for one cast only. It doesn't establish uptime.
    Counts are explicit reservations, never inferred from unspent Spirit.
    """
    sources = {1: 0, 2: 0, 3: 0}
    explicit = {g["grantSlot"] for g in skills if g.get("grantSlot")}
    offerings = {}
    for idx, group in enumerate(skills):
        gems = group.get("gems") or []
        if not group.get("enabled", True) or not gems or not gems[0].get("enabled", True):
            continue
        lead = gems[0]
        name = str(lead.get("name") or "")
        gem = data.gems_by_name.get(name) or data.gems_by_id.get(lead.get("id"))
        grant = group.get("grantSlot") or ""
        if grant and not gem:
            gem = data.gems_by_name.get(name.removesuffix(" Minion"))
        if not gem:
            continue
        sets = [i for i in sources if group.get(f"set{i}", True)
                and (i != 3 or active_set == 3 or group.get("set3"))
                and _weapon_set(grant) in (0, i)]
        if not sets:
            continue
        if data.gem_has_skill_type(gem, "CreatesSkeletonMinion"):
            for i in sets:
                sources[i] += max(0, int(lead.get("count", 1) or 0))
        elif data.gem_has_skill_type(gem, "Offering"):
            cast_set = active_set if active_set in sets else sets[0]
            required = 1
            for link in gems[1:]:
                if not link.get("enabled", True):
                    continue
                support = data.support_gems_by_name.get(link.get("name")) or data.gems_by_id.get(link.get("id"))
                if support and (
                    any(part.get("additionalSkeleton") for part in support.stat_sets)
                    or "target an additional skeletal minion" in support.description.lower()
                ):
                    required += 1
            offerings[idx] = cast_set, required
    if not offerings:
        return {}
    # PoB regenerates unlinked item skills. Count only the initial free
    # reservation from the skill's stat set, never the entire Spirit pool.
    for item in items or ():
        slot = item.get("slot") or ""
        if not slot or slot in explicit or not item.get("enabled", True):
            continue
        for match in _GRANTS_SKILL_RE.finditer(item.get("raw") or ""):
            name = match[1].strip()
            gem = data.gems_by_name.get(name) or data.gems_by_name.get(name.removesuffix(" Minion"))
            if not gem or not gem.from_item or not data.gem_has_skill_type(gem, "CreatesSkeletonMinion"):
                continue
            count = max((part.get("freeInitialMinions", 0) for part in gem.stat_sets), default=0)
            for i in sources:
                if _weapon_set(slot) in (0, i):
                    sources[i] += count
    return {
        idx: (sources[slot], required)
        for idx, (slot, required) in offerings.items() if sources[slot] < required
    }
