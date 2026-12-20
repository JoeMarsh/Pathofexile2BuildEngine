"""Read-only local PoE2 game data lookups. No dependency on PoB or ladder exports."""
from __future__ import annotations

import json
from pathlib import Path
import re
try:
    import sqlite3
except ImportError:  # Pyodide / WASM stdlib unvendors sqlite3
    sqlite3 = None  # type: ignore[assignment]


FORMAT = 1
APP_ID = 0x504F4532


def normalized(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.casefold())


def client_stamp(steam: Path) -> dict:
    """Cheap patch detection on Steam. Also check the bundle index if no manifest exists."""
    index = (steam / "Bundles2/_.index.bin").stat()
    manifest = steam.parent.parent / "appmanifest_2694490.acf"
    stamp = dict(index_bytes=index.st_size, index_mtime_ns=index.st_mtime_ns)
    if manifest.exists():
        fields = dict(re.findall(r'"(\w+)"\s+"([^"]+)"', manifest.read_text(encoding="utf8")))
        if fields.get("StateFlags") != "4" or not fields.get("buildid"):
            raise ValueError("Steam installation is incomplete or changing")
        if fields.get("installdir") != steam.name:
            raise ValueError("Steam manifest belongs to a different installation")
        stamp["steam_build"] = fields["buildid"]
    return stamp


class GameIndex:
    """An optional offline evidence source. Use as a context manager, one reader per thread."""

    def __init__(self, path: Path, *, steam: Path | None = None):
        if sqlite3 is None:
            raise RuntimeError("sqlite3 is not available in this Python runtime")
        self.db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        self.db.row_factory = sqlite3.Row
        try:
            if self.db.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
                raise ValueError("Unrecognized game index")
            if self.db.execute("PRAGMA user_version").fetchone()[0] != FORMAT:
                raise ValueError("Game index format changed, rebuild it")
            self.meta = json.loads(self.db.execute("SELECT data FROM metadata").fetchone()[0])
            if steam and self.meta["client"] != client_stamp(steam):
                raise ValueError("Game index is stale, rebuild it for this installation")
        except Exception:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.db.close()

    def row(self, table: str, index: int) -> dict:
        raw = self.db.execute("SELECT data FROM records WHERE source=? AND rid=?", (table, index)).fetchone()
        if raw is None:
            raise KeyError((table, index))
        return json.loads(raw[0])

    def search(self, text: str, *, table: str | None = None, limit: int = 20) -> list[dict]:
        """Match labels and internal identifiers. Prioritize exact and then prefix results."""
        key = normalized(text)
        if not key or limit <= 0:
            raise ValueError("Supply a name or ID and a positive result limit")
        found = {}
        for condition, term in [("term=?", key), ("term GLOB ?", key + "*"), ("instr(term,?)>0", key)]:
            rows = self.db.execute(
                f"SELECT source,rid,label FROM names WHERE {condition} AND (? IS NULL OR source=?) "
                "ORDER BY term,source,rid LIMIT ?", (term, table, table, limit + len(found)))
            for row in rows:
                found.setdefault((row["source"], row["rid"]), dict(row))
                if len(found) >= limit:
                    return list(found.values())
            if found and condition == "term=?":
                break
        return list(found.values())

    def facts(self, table: str, index: int, level: int | None = None) -> list[dict]:
        """Return raw, unscaled values. Null on a flag indicates presence, never a numeric zero."""
        rows = self.db.execute("""
            SELECT f.source,f.rid,f.level,f.kind,s.name AS stat,f.low,f.high,
                   main.name AS main_hand,off.name AS off_hand
            FROM facts f JOIN stats s ON s.rid=f.stat
            LEFT JOIN stats main ON main.rid=s.main LEFT JOIN stats off ON off.rid=s.off
            WHERE f.owner=? AND f.owner_id=? AND (f.level IS NULL OR f.level=? OR ? IS NULL)
            ORDER BY f.level,f.rid,f.rowid
        """, (table, index, level, level))
        return [{k: v for k, v in dict(row).items() if v is not None} for row in rows]

    def sources(self, stat: str, *, limit: int = 50) -> list[dict]:
        """Reverse lookup by the exact client stat ID including punctuation."""
        if limit < 1:
            raise ValueError("limit must be positive")
        return [dict(row) for row in self.db.execute("""
            SELECT f.owner, f.owner_id, r.label, f.kind, f.level, f.low, f.high, f.source, f.rid
            FROM stats s JOIN facts f ON f.stat=s.rid
            JOIN records r ON r.source=f.owner AND r.rid=f.owner_id
            WHERE s.name=? ORDER BY f.owner,f.owner_id,f.level LIMIT ?
        """, (stat, limit))]

    def skill(self, name: str, *, level: int = 20) -> dict:
        """Resolve a gem name or effect ID. Keep main and additional stat sets separate."""
        if level <= 0:
            raise ValueError("level must be positive")
        # Display names can be shared with monsters or exile variants. Prefer
        # the primary effects linked to a socketable gem via its base item.
        key = normalized(name)
        exact = self.db.execute("SELECT effect FROM gem_aliases WHERE term=?", (key,)).fetchall()
        if not exact:
            exact = self.db.execute(
                "SELECT rid FROM names WHERE term=? AND source='GrantedEffects'", (key,)
            ).fetchall()
        if len(exact) != 1:
            raise ValueError(f"Expected a unique skill name or effect ID for {name!r}. Use search to disambiguate.")
        rid = exact[0][0]
        effect = self.row("GrantedEffects", rid)
        levels = {l: i for l, i in self.db.execute(
            "SELECT level,rid FROM effect_levels WHERE effect=?", (rid,))}
        if effect["IsSupport"] and set(levels) == {1}:
            level = 1
        if level not in levels:
            raise ValueError(f"{effect['Id']} has no level {level}")
        parts = []
        for index in [effect["StatSet"], *effect["AdditionalStatSets"]]:
            if index is None:
                continue
            table = "GrantedEffectStatSets"
            parts.append(dict(id=self.row(table, index)["Id"], rid=index, stats=self.facts(table, index, level)))
        return dict(effect=effect, rid=rid, level=self.row("GrantedEffectsPerLevel", levels[level]),
                    parts=parts, quality=self.facts("GrantedEffects", rid))
