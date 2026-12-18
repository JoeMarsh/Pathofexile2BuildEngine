"""poe.ninja PoE2 Economy client with local caching and offline fallback."""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import httpx
except Exception:  # pragma: no cover - optional in offline browser WASM (Pyodide)
    httpx = None  # type: ignore[assignment]

from poe2_engine.config import CACHE_DIR


USER_AGENT = "PoE2BuildEngine/0.1.0 (local build optimizer)"

# Public poe.ninja PoE2 economy endpoints
POE2_NINJA_BASE = "https://poe.ninja/poe2/api/economy/stash/current/item/overview"
POE2_NINJA_EXCHANGE = "https://poe.ninja/poe2/api/economy/exchange/current/overview"

UNIQUE_CATEGORIES = [
    "UniqueWeapons",
    "UniqueArmours",
    "UniqueAccessories",
    "UniqueJewels",
    "UniqueFlasks",
    "UniqueCharms",
]

# Realistic PoE2 chase/meta unique floor prices (in Divines) used when offline or when a league snapshot
# lacks a listing, ensuring endgame chase uniques never leak into super_budget or league_start builds,
# while keeping affordable 0.5.5 workhorses (Skysliver, Painter's Servant) accessible in League Start/Mid-Game.
CHASE_UNIQUE_FLOOR_DIVINES: dict[str, float] = {
    "astramentis": 110.0,
    "temporalis": 140.0,
    "headhunter": 70.0,
    "ingenuity": 32.0,
    "dream fragments": 30.0,
    "morior invictus": 14.0,
    "kalandra's touch": 95.0,
    "hand of wisdom and action": 12.0,
    "choir of the storm": 10.0,
    "melting maelstrom": 15.0,
    "against the darkness": 18.0,
    "controlled metamorphosis": 8.0,
    "mahuxotl's machination": 14.0,
    "the everlasting gaze": 2.5,
    "ghostwrithe": 0.15,
    "pillar of the caged god": 0.2,
    "widowhail": 0.25,
    "goldrim": 0.08,
    "wanderlust": 0.05,
    "lifesprig": 0.06,
    "enfolding dawn": 0.1,
    "blackbraid": 0.1,
    "thief's torment": 1.2,
    "ventor's gamble": 3.0,
    "polcirkeln": 0.4,
    "atziri's disdain": 1.8,
    "kitoko's current": 0.6,
    "trampletoe": 0.5,
    "svalinn": 8.0,
    "the surrender": 6.0,
    "olroth's resolve": 12.0,
    "rite of passage": 10.0,
    "tabula rasa": 1.5,
    "queen of the forest": 3.5,
    "cloak of flame": 0.35,
    "ming's heart": 1.8,
    "snakepit": 2.5,
    "call of the brotherhood": 1.5,
    "original sin": 130.0,
    "mageblood": 140.0,
    "prism of belief": 25.0,
    "heart of the well": 20.0,
    "megalomaniac": 15.0,
    "beacon of azis": 8.0,
    "tangletongue": 6.0,
    # PoE2 0.5 / 0.5.5 Meta Uniques
    "constricting command": 12.0,
    "yoke of suffering": 4.0,
    "the taming": 8.0,
    "hyrri's ire": 6.0,
    "alpha's howl": 6.0,
    "darkness enthroned": 5.0,
    "skysliver": 1.0,
    "painter's servant": 1.1,
    "sacred flame": 14.0,
    "essentia sanguis": 1.5,
    "from nothing": 15.0,
    "voices": 40.0,
    "the adorned": 35.0,
    # Wave 2 Verified 0.5.5 Meta Uniques
    "crown of eyes": 4.0,
    "leopold's applause": 5.0,
    "duality": 8.0,
    "serpent's egg": 6.0,
    "vestige of darkness": 5.0,
    "forgotten warden": 3.0,
    # Wave 3 Verified 0.5.5 Meta Uniques
    "plaguefinger": 2.5,
    "ryslatha's coil": 5.0,
    "pariah's embrace": 1.0,
    "the flesh poppet": 1.5,
    # Wave 4 Verified 0.5 Meta Uniques
    "bones of ullr": 1.5,
    "evergrasping ring": 2.0,
    "atziri's rule": 10.0,
    "heatshiver": 2.5,
    "seed of cataclysm": 3.0,
    "amor mandragora": 4.0,
    "atziri's step": 4.0,
    "cadiro's gambit": 3.0,
    "grip of kulemak": 8.0,
}

# Realistic PoE2 0.5 Endgame Pinnacle / Beast Rune & Soul Core floor prices (in Divines).
ENDGAME_RUNE_FLOOR_DIVINES: dict[str, float] = {
    "farrul's rune of the hunt": 5.0,
    "saqawal's rune of the sky": 4.0,
    "fenumus' rune of agony": 3.5,
    "countess seske's rune of archery": 4.0,
    "farrul's rune of the chase": 3.5,
    "the greatwolf's rune of claws": 3.0,
    "craiceann's rune of recovery": 2.5,
    "hedgewitch assandra's rune of wisdom": 4.0,
    "jiquani's soul core of munitions": 3.5,
    "ancient rune of detonation": 3.0,
    "xipocado's soul core of dominion": 3.5,
    "atmohua's soul core of retreat": 3.5,
    "legacy of blackbraid": 3.5,
    "idol of greust": 2.5,
    "idol of thruldana": 3.0,
    "soul core of opiloti": 2.0,
    "soul core of tacati": 1.5,
    "soul core of ticaba": 2.0,
    "soul core of citaqualotl": 1.0,
}


def price_of_rune(name: str, default_divines: float = 0.0) -> float:
    """Return conservative Divine floor price for an Endgame PoE2 0.5 Rune or Soul Core."""
    return ENDGAME_RUNE_FLOOR_DIVINES.get((name or "").strip().lower(), default_divines)

# Realistic PoE2 0.5 Pinnacle / Breachlord Lineage support gem floor prices (in Divines).
LINEAGE_SUPPORT_FLOOR_DIVINES: dict[str, float] = {
    "rakiata's flow": 12.0,
    "rigwald's ferocity": 10.0,
    "garukhan's resolve": 10.0,
    "vorana's siege": 8.0,
    "vilenta's propulsion": 8.0,
    "ixchel's torment": 8.0,
    "dialla's desire": 8.0,
    "atalui's bloodletting": 8.0,
    "uul-netol's embrace": 8.0,
    "paquate's pact": 8.0,
    "uhtred's constellation": 7.0,
    "atziri's impatience": 7.0,
    "trickster's shard": 7.0,
    "oisin's oath": 6.0,
    "uhtred's augury": 6.0,
    "xoph's pyre": 6.0,
    "esh's radiance": 6.0,
    "tul's stillness": 6.0,
    "uruk's smelting": 6.0,
    "sione's temper": 6.0,
    "breachlord's amalgam": 6.0,
    "scouring flame": 5.0,
    "kurgal's leash": 5.0,
}


def is_lineage_allowed_for_tier(tier_name: str, char_level: int = 90) -> bool:
    """Return True only when Pinnacle/Breachlord Lineage supports are budget-legal for `tier_name`."""
    tlow = (tier_name or "").strip().lower()
    return tlow in ("mid_game", "mid", "endgame") and int(char_level) >= 90


def price_of_lineage_support(
    name: str,
    economy: "EconomySnapshot | None" = None,
    default_divines: float = 5.0,
) -> float:
    """Return conservative Divine floor price for a PoE2 0.5 Lineage support gem."""
    if economy is not None:
        return economy.price_of_lineage_support(name, default_divines=default_divines)
    low = (name or "").strip().lower()
    return LINEAGE_SUPPORT_FLOOR_DIVINES.get(low, default_divines)


@dataclass
class EconomySnapshot:
    league: str
    fetched_at: float
    divine_in_exalts: float = 100.0
    unique_prices_divine: dict[str, float] = field(default_factory=dict)
    source: str = "fallback"
    jewel_offers: list[dict[str, Any]] = field(default_factory=list)
    pooled_uniques: set[str] = field(default_factory=set)

    def price_of_unique(self, name: str, default_divines: float = 3.0) -> float:
        """Return live poe.ninja Divine price, known floor price, or conservative 3.0 Div fallback for unpriced/new uniques."""
        low = name.lower()
        # An overview with optional modifiers pools different outcomes. Keep
        # the market value in the snapshot, but budget for a usable variant.
        base_name = low.partition("|")[0]
        floor = CHASE_UNIQUE_FLOOR_DIVINES.get(base_name, 0.) if base_name in self.pooled_uniques else 0.
        if name in self.unique_prices_divine:
            return max(floor, self.unique_prices_divine[name])
        for k, v in self.unique_prices_divine.items():
            if k.lower() == low:
                return max(floor, v)
        if low in CHASE_UNIQUE_FLOOR_DIVINES:
            return CHASE_UNIQUE_FLOOR_DIVINES[low]
        return default_divines

    def price_of_lineage_support(self, name: str, default_divines: float = 5.0) -> float:
        """Return live poe.ninja price (if present) or conservative Divine floor for a Lineage support gem."""
        if name in self.unique_prices_divine:
            return self.unique_prices_divine[name]
        low = (name or "").strip().lower()
        for k, v in self.unique_prices_divine.items():
            if k.lower() == low:
                return v
        return LINEAGE_SUPPORT_FLOOR_DIVINES.get(low, default_divines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "league": self.league,
            "fetched_at": self.fetched_at,
            "divine_in_exalts": self.divine_in_exalts,
            "unique_prices_divine": self.unique_prices_divine,
            "source": self.source,
            "jewel_offers": self.jewel_offers,
            "pooled_uniques": sorted(self.pooled_uniques),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "EconomySnapshot":
        return cls(
            league=str(d.get("league", "Standard")),
            fetched_at=float(d.get("fetched_at", 0.0)),
            divine_in_exalts=float(d.get("divine_in_exalts", 100.0)),
            unique_prices_divine={k: float(v) for k, v in d.get("unique_prices_divine", {}).items()},
            source=str(d.get("source", "cache")),
            jewel_offers=[dict(raw=str(r["raw"]), divines=float(r["divines"])) for r in d.get("jewel_offers", [])],
            pooled_uniques={str(name).lower() for name in d.get("pooled_uniques", [])},
        )


def _cache_path(league: str, cache_dir: Path = CACHE_DIR) -> Path:
    safe = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in league)
    return cache_dir / f"economy_{safe}.json"


def _positive(value: Any) -> float | None:
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if math.isfinite(n) and n > 0 and not isinstance(value, bool) else None


def _market_snapshot(league: str, feeds: dict, previous: EconomySnapshot | None = None) -> EconomySnapshot:
    """Parse public PoE 2 overviews (https://poe.ninja/docs/api).

    Each category has its own reference rates. Exchange lines need an id join
    with items. Stash lines have a base and may aggregate many possible rolls.
    """
    if previous and previous.league != league:
        previous = None
    prices = dict(previous.unique_prices_divine) if previous else {}
    pooled = set(previous.pooled_uniques) if previous else set()
    rate = None
    received = set()
    for category in ("Currency", "LineageSupportGems", *UNIQUE_CATEGORIES):
        payload = feeds.get(category)
        if not isinstance(payload, dict) or not isinstance(payload.get("lines"), list):
            continue
        core = payload.get("core") or {}
        if not isinstance(core, dict) or (core.get("rates") and not isinstance(core["rates"], dict)):
            continue
        primary = core.get("primary", "divine")
        if not isinstance(primary, str):
            continue
        units = dict(core.get("rates") or {})
        units[primary] = 1.
        divine = _positive(units.get("divine"))
        exalt = _positive(units.get("exalted"))
        if not rate and divine and exalt:
            rate = round(exalt / divine, 1)
        if category == "Currency" and rate:
            received.add(category)
        items = payload.get("items") or []
        names = {i["id"]: i.get("name") for i in items
                 if isinstance(i, dict) and isinstance(i.get("id"), str)} if isinstance(items, list) else {}
        for row in payload["lines"]:
            if not isinstance(row, dict):
                continue
            value = _positive(row.get("primaryValue"))
            if category == "Currency":
                if not rate and row.get("id") == "exalted" and value and divine:
                    rate = round(1 / (value * divine), 1)
                    received.add(category)
                continue
            if category == "LineageSupportGems":
                name = names.get(str(row.get("id")))
            else:
                name = row.get("name")
            if not isinstance(name, str) or not name.strip() or row.get("variant"):
                continue
            if "listingCount" in row and not _positive(row["listingCount"]):
                continue
            price = value * divine if value and divine else _positive(row.get("divineValue"))
            if not price and rate and (ex := _positive(row.get("exaltedValue"))):
                price = ex / rate
            if not price or not math.isfinite(price):
                continue
            base = row.get("baseType")
            if base:
                prices[f"{name}|{base}"] = price
            # Preserve upgraded quotes under their exact bases. They must
            # never replace the ordinary item just because of response order.
            if not str(base).startswith(("Runemastered ", "Runeforged ")):
                prices[name] = price
            modifiers = row.get("explicitModifiers")
            if isinstance(modifiers, list) and any(isinstance(m, dict) and m.get("optional") for m in modifiers):
                pooled.add(name.lower())
            received.add(category)
    if not received and previous:
        return previous
    source = "offline_fallback"
    if received:
        source = "poe.ninja" if len(received) == len(UNIQUE_CATEGORIES) + 2 else "poe.ninja (partial)"
    return EconomySnapshot(
        league=league, fetched_at=time.time(), source=source,
        divine_in_exalts=rate or (previous.divine_in_exalts if previous else 100.),
        unique_prices_divine=prices, pooled_uniques=pooled,
        jewel_offers=list(previous.jewel_offers) if previous else [],
    )


def fetch_economy_snapshot(
    league: str = "Standard",
    cache_dir: Path = CACHE_DIR,
    timeout: float = 10.0,
) -> EconomySnapshot:
    """Fetch independent categories, retaining cached prices on partial outages."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    previous = None
    if _cache_path(league, cache_dir).exists():
        previous = load_economy_snapshot(league=league, cache_dir=cache_dir, allow_network=False)
    feeds = {}
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if httpx is not None:
        with httpx.Client(headers=headers, timeout=timeout, follow_redirects=True) as client:
            for category in ("Currency", "LineageSupportGems", *UNIQUE_CATEGORIES):
                url = POE2_NINJA_BASE if category in UNIQUE_CATEGORIES else POE2_NINJA_EXCHANGE
                try:
                    response = client.get(url, params={"league": league, "type": category})
                    if response.status_code == 429:
                        break
                    if response.status_code == 200:
                        feeds[category] = response.json()
                except (httpx.HTTPError, ValueError, OSError):
                    continue
    snap = _market_snapshot(league, feeds, previous)
    _cache_path(league, cache_dir).write_text(json.dumps(snap.to_dict(), indent=2), encoding="utf-8")
    return snap


def load_economy_snapshot(
    league: str = "Standard",
    cache_dir: Path = CACHE_DIR,
    max_age_seconds: float = 6 * 3600,
    allow_network: bool = False,
) -> EconomySnapshot:
    """Load cached economy snapshot or return a deterministic offline snapshot."""
    p = _cache_path(league, cache_dir)
    if p.exists():
        try:
            snap = EconomySnapshot.from_dict(json.loads(p.read_text(encoding="utf-8")))
            if snap.league == league and (not allow_network or (time.time() - snap.fetched_at) < max_age_seconds):
                return snap
        except Exception:
            pass
    if allow_network:
        return fetch_economy_snapshot(league=league, cache_dir=cache_dir)
    return EconomySnapshot(league=league, fetched_at=time.time(), source="offline_fallback")


def equipped_lineage_cost(gd, spec, economy):
    """Charge for equipped support gems after all replacements, including auxiliary skills."""
    return sum(price_of_lineage_support(gem.name, economy)
               for group in spec.get("skills", ()) if group.get("enabled", True)
               for item in group.get("gems", ()) if item.get("enabled", True)
               if (gem := gd.support_gems_by_name.get(item.get("name"))) and gem.is_lineage)
