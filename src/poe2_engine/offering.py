"""Check skeleton availability before allowing PoB's unconditional offering aura."""

from typing import Any

from .data_extractor import GameData, _GRANTS_SKILL_RE


def _weapon_set(slot: str) -> int:
    if not slot.startswith("Weapon "):
        return 0
    return 3 if slot.endswith(" Set 3") else 2 if slot.endswith(" Swap") else 1


UNWILLING_OFFERING_NODE = 36863  # PassiveSkills 6900: Lich Unwilling Offering targets cullable enemies instead of Skeletons.


def missing_offering_targets(
    data: GameData, skills: list[dict[str, Any]], active_set: int = 1, items: list[dict[str, Any]] | None = None,
    *, nodes: Any = None,
) -> dict[int, tuple[int, int]]:
    """Return group index -> (available, required) on the cast set.

    A skewered Skeleton stands on the spike and then revives, so it misses the next cast. An Offering that never stops
    needs twice as many Skeletons as it takes, and a Skeleton build one more that still fights.
    Counts are explicit reservations, never inferred from unspent Spirit.
    Lich `Unwilling Offering` (node 36863) targets cullable enemies instead of Skeletons.
    """
    if nodes and UNWILLING_OFFERING_NODE in {int(n) for n in nodes}:
        return {}
    return {
        idx: (have, 2 * taken + skeleton_build)
        for idx, (have, taken, skeleton_build) in _offerings(data, skills, active_set, items).items()
        if have < 2 * taken + skeleton_build
    }


def fit_offerings(
    data: GameData, skills: list[dict[str, Any]], active_set: int = 1, items: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Leave out a second Skeleton per cast, or the whole Offering, where it costs more than it gives.

    Measured on 20 saved Skeleton builds. One Skeleton per cast paid from six Skeletons on, two paid from ten on but
    never clearly more than one. A build that buffs other minions loses nothing by the second one if it lasts, unless
    it is paid for an army of Skeletons as well.
    """
    skills = list(skills)
    army = any(
        group.get("includeInFullDPS") and group.get("enabled", True) and group.get("gems")
        and (gem := data.gems_by_name.get(group["gems"][0].get("name")))
        and data.gem_has_skill_type(gem, "CreatesSkeletonMinion") for group in skills)
    for _ in range(2):  # a lone Skeleton per cast may still be affordable
        drop = []
        for idx, (have, taken, skeleton_build) in _offerings(data, skills, active_set, items).items():
            if taken > 1 and (skeleton_build or army or have < 2 * taken):
                gems = skills[idx]["gems"]
                skills[idx] = {**skills[idx], "gems": [gems[0], *(g for g in gems[1:] if not _takes_another(data, g))]}
            elif have < (6 if skeleton_build else 2 * taken):
                drop.append(idx)
        skills = [group for idx, group in enumerate(skills) if idx not in drop]
    return skills


def _takes_another(data: GameData, link: dict[str, Any]) -> bool:
    if not link.get("enabled", True):
        return False
    support = data.support_gems_by_name.get(link.get("name")) or data.gems_by_id.get(link.get("id"))
    return bool(support and (
        any(part.get("additionalSkeleton") for part in support.stat_sets)
        or "target an additional skeletal minion" in support.description.lower()))


def _offerings(data, skills, active_set, items) -> dict[int, tuple[int, int, bool]]:
    """Group index -> (Skeletons on the cast set, Skeletons per cast, main skill is a Skeleton)."""
    sources = {1: 0, 2: 0, 3: 0}
    explicit = {g["grantSlot"] for g in skills if g.get("grantSlot")}
    offerings = {}
    skeleton_build = False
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
            skeleton_build = skeleton_build or idx == 0
            for i in sets:
                sources[i] += max(0, int(lead.get("count", 1) or 0))
        elif data.gem_has_skill_type(gem, "Offering"):
            cast_set = active_set if active_set in sets else sets[0]
            offerings[idx] = cast_set, 1 + sum(_takes_another(data, link) for link in gems[1:])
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
        idx: (sources[slot], taken, skeleton_build)
        for idx, (slot, taken) in offerings.items()
    }
