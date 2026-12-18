"""Match a league snapshot to individual listings without assigning base prices to rare items."""
from collections import defaultdict
from dataclasses import replace
from hashlib import sha256
from math import isfinite
import re

from .economy import EconomySnapshot


def identity(raw):
    """Preserve all rolls, quality, socket and corruption details. Rare names are cosmetic."""
    lines = [line.strip() for line in raw.strip().splitlines() if line.strip()
             and not line.startswith(("Unique ID:", "Note:"))]
    if len(lines) < 3 or lines[0] not in ("Rarity: UNIQUE", "Rarity: RARE"):
        raise ValueError("An exact quote requires a rare or unique PoB item")
    if lines[0] == "Rarity: RARE":
        lines[1] = ""
    return sha256("\n".join(lines).encode()).hexdigest()


def listing_book(economy: EconomySnapshot, listings, jewel_bases):
    """Use priced PoB text from one independent market sample. One listing buys one item."""
    prices = defaultdict(list)
    jewels = {}
    seen = set()
    for row in listings:
        if row["league"] != economy.league:
            raise ValueError("League mismatch")
        key = str(row["listing_id"]).strip()
        if not key or key in seen:
            raise ValueError("Missing or duplicate listing identity")
        seen.add(key)
        raw = row["raw"].strip().replace("\r\n", "\n")
        item = identity(raw)
        lines = raw.splitlines()
        if (len(lines) < 4 or not any(re.match(r"^Implicits: [0-9]+$", line) for line in lines)
                or re.search(r"\(-?\d+(?:\.\d+)?--?\d+(?:\.\d+)?\)|^Variant:|^Unidentified$", raw, re.M)):
            raise ValueError("Provide the resolved item, not ranges or a template")
        cost = float(row["amount"])
        if row["currency"] == "exalted" and economy.divine_in_exalts > 0:
            cost /= economy.divine_in_exalts
        elif row["currency"] != "divine":
            raise ValueError("Unsupported or unconvertible currency")
        if not isfinite(cost) or cost <= 0 or isinstance(row["amount"], bool):
            raise ValueError("Invalid listing price")
        prices[item].append(cost)
        if lines[0] == "Rarity: UNIQUE" and lines[2] in jewel_bases:
            jewels[item] = raw
    book = {key:sorted(values) for key, values in prices.items()}
    offers = [dict(raw=raw, divines=book[key][0]) for key, raw in sorted(jewels.items())]
    return replace(economy, jewel_offers=offers), book


def appraisal(gear, groups, gd, economy, listings=None):
    """Return comparable equipment and lineage subtotals. No implicit zero-priced rares."""
    exact = {k:list(reversed(v)) for k,v in (listings or {}).items()}
    rows = []
    for slot, raw in sorted(gear.items()):
        text = raw.strip().splitlines()
        if len(text) < 3 or text[0] not in ("Rarity: RARE", "Rarity: UNIQUE"):
            continue
        rarity, name, base = text[:3]
        digest = identity(raw)
        available = exact.get(digest)
        status, amount = "unquoted", None
        if available:
            status, amount = "exact", available.pop()
        elif rarity == "Rarity: UNIQUE":
            amount = economy.unique_prices_divine.get(name + "|" + base)
            if amount is not None:
                status = "base"
        rows.append(dict(slot=slot, name=name, base=base, kind=rarity.split()[-1], status=status,
                         divines=amount, fingerprint=digest))
    for index, (gems, _) in enumerate(groups):
        for name in gems[1:]:
            gem = gd.support_gems_by_name.get(name)
            if gem and gem.is_lineage:
                amount = economy.unique_prices_divine.get(name)
                rows.append(dict(slot=f"Link {index+1}", name=name, kind="SUPPORT",
                                 status="exchange" if amount else "unquoted", divines=amount))
    return dict(rows=rows, subtotal=round(sum(r["divines"] or 0 for r in rows), 5),
                unquoted_rares=sum(r["kind"]=="RARE" and r["status"]=="unquoted" for r in rows),
                unquoted_other=sum(r["kind"]!="RARE" and r["status"]=="unquoted" for r in rows),
                base_only=sum(r["status"]=="base" for r in rows),
                exact_items=sum(r["status"]=="exact" for r in rows))
