"""poe.ninja PoE2 Economy client with local caching and offline fallback."""

from __future__ import annotations

import json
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
    "UniqueWeapon",
    "UniqueArmour",
    "UniqueAccessory",
    "UniqueJewel",
    "UniqueFlask",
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

    def price_of_unique(self, name: str, default_divines: float = 3.0) -> float:
        """Return live poe.ninja Divine price, known floor price, or conservative 3.0 Div fallback for unpriced/new uniques."""
        if name in self.unique_prices_divine:
            return self.unique_prices_divine[name]
        low = name.lower()
        for k, v in self.unique_prices_divine.items():
            if k.lower() == low:
                return v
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
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "EconomySnapshot":
        return cls(
            league=str(d.get("league", "Standard")),
            fetched_at=float(d.get("fetched_at", 0.0)),
            divine_in_exalts=float(d.get("divine_in_exalts", 100.0)),
            unique_prices_divine={k: float(v) for k, v in d.get("unique_prices_divine", {}).items()},
            source=str(d.get("source", "cache")),
        )


def _cache_path(league: str, cache_dir: Path = CACHE_DIR) -> Path:
    safe = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in league)
    return cache_dir / f"economy_{safe}.json"


def fetch_economy_snapshot(
    league: str = "Standard",
    cache_dir: Path = CACHE_DIR,
    timeout: float = 10.0,
) -> EconomySnapshot:
    """Fetch public poe.ninja PoE2 economy pricing, falling back cleanly if unreachable."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    prices: dict[str, float] = {}
    divine_in_exalts = 100.0
    fetched_any = False

    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    try:
        with httpx.Client(headers=headers, timeout=timeout, follow_redirects=True) as client:
            # 1. Currency exchange rate (poe.ninja primaryValue is in Divines; exalted line gives Exalts/Divine)
            r_cur = client.get(POE2_NINJA_EXCHANGE, params={"league": league, "type": "Currency"})
            if r_cur.status_code == 200:
                data = r_cur.json()
                for line in data.get("lines", []):
                    ident = str(line.get("id", "")).lower()
                    if ident == "exalted" and line.get("primaryValue"):
                        pv = float(line["primaryValue"])
                        if pv > 0:
                            divine_in_exalts = round(1.0 / pv, 1)
                            fetched_any = True

            # 2. Unique item prices
            for cat in UNIQUE_CATEGORIES:
                r = client.get(POE2_NINJA_BASE, params={"league": league, "type": cat})
                if r.status_code != 200:
                    continue
                payload = r.json()
                for line in payload.get("lines", []):
                    name = line.get("name")
                    div_val = line.get("divineValue")
                    ex_val = line.get("exaltedValue") or line.get("chaosValue")
                    if name:
                        if div_val is not None:
                            prices[name] = float(div_val)
                            fetched_any = True
                        elif ex_val is not None:
                            prices[name] = float(ex_val) / divine_in_exalts
                            fetched_any = True
    except Exception:
        pass

    snap = EconomySnapshot(
        league=league,
        fetched_at=time.time(),
        divine_in_exalts=divine_in_exalts,
        unique_prices_divine=prices,
        source="poe.ninja" if fetched_any else "offline_fallback",
    )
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
            if not allow_network or (time.time() - snap.fetched_at) < max_age_seconds:
                return snap
        except Exception:
            pass
    if allow_network:
        return fetch_economy_snapshot(league=league, cache_dir=cache_dir)
    return EconomySnapshot(league=league, fetched_at=time.time(), source="offline_fallback")
