"""Build or query an optional local Steam game-data index."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile

from poe2_engine.game_index import APP_ID, FORMAT, GameIndex, client_stamp, normalized

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "build/game-index/game.sqlite"
DEFAULT_TOOLS = ROOT / "build/game-index/tools"


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def rows(tables, key):
    cols = tables[key]
    for rid, vals in enumerate(zip(*cols.values(), strict=True)):
        yield rid, dict(zip(cols, vals))


def stat_rows(tables):
    for source in ("GrantedEffectStatSets", "GrantedEffectStatSetsPerLevel", "GrantedEffectQualityStats",
                   "PassiveSkills", "Mods"):
        for rid, row in rows(tables, source):
            owner, owner_id, level = source, rid, None
            if source == "GrantedEffectStatSets":
                groups = [("implicit", row["ImplicitStats"], None),
                          ("constant", row["ConstantStats"], row["ConstantStatsValues"])]
            elif source == "GrantedEffectStatSetsPerLevel":
                owner, owner_id, level = "GrantedEffectStatSets", row["StatSet"], row["GemLevel"]
                groups = [("flag", row["AdditionalFlags"], None),
                          ("additional", row["AdditionalStats"], row["AdditionalStatsValues"]),
                          ("float", row["FloatStats"], row["FloatStatsValues"])]
            elif source == "GrantedEffectQualityStats":
                owner, owner_id = "GrantedEffects", row["GrantedEffect"]
                groups = [("quality_permille", row["Stats"], row["StatsValuesPermille"]),
                          ("alt_quality_permille", row["AltStats"], row["AltStatValuesPermille"])]
            elif source == "PassiveSkills":
                groups = [("passive", row["Stats"], [row[f"Stat{i+1}Value"] for i in range(len(row["Stats"]))])]
            else:
                groups = [("modifier", [row[f"Stat{i}"]], [row[f"Stat{i}Value"]]) for i in range(1, 9)]
            for kind, keys, values in groups:
                if values is None:
                    values = [None] * len(keys)
                for stat, val in zip(keys, values, strict=True):
                    if stat is None:
                        continue
                    low, high = val if isinstance(val, list) else (val, None)
                    yield owner, owner_id, stat, level, kind, low, high, source, rid


PROJECTILE_SPEED_TO_MPS = 0.0092


def label_for(table, row, tables):
    if table == "UniqueStashLayout" and row["WordsKey"] is not None:
        return tables["Words"]["Text"][row["WordsKey"]]
    if table == "GrantedEffects" and row["ActiveSkill"] is not None:
        return tables["ActiveSkills"]["DisplayedName"][row["ActiveSkill"]] or row["Id"]
    if table == "GroundEffects" and row.get("GroundEffectTypesKey") is not None and "GroundEffectTypes" in tables:
        return tables["GroundEffectTypes"]["Id"][row["GroundEffectTypesKey"]]
    if table == "GeometryProjectiles":
        proj = row.get("Projectile")
        if proj is not None and "Projectiles" in tables:
            return tables["Projectiles"]["Id"][proj]
        return str(row["Id"]) if row.get("Id") is not None else None
    val = row.get("Name") or row.get("DisplayedName") or row.get("Text") or row.get("Id")
    return str(val) if val is not None else None


def populate(db, tables, meta):
    db.executescript(f"""
        PRAGMA application_id={APP_ID};
        PRAGMA user_version={FORMAT};
        PRAGMA foreign_keys=ON;
        CREATE TABLE metadata(data TEXT NOT NULL);
        CREATE TABLE records(source TEXT, rid INTEGER, label TEXT, data TEXT NOT NULL,
            PRIMARY KEY(source,rid)) WITHOUT ROWID;
        CREATE TABLE names(term TEXT, source TEXT, rid INTEGER, label TEXT,
            PRIMARY KEY(term,source,rid), FOREIGN KEY(source,rid) REFERENCES records) WITHOUT ROWID;
        CREATE TABLE stats(rid INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, main INTEGER, off INTEGER);
        CREATE TABLE effect_levels(effect INTEGER,level INTEGER,rid INTEGER, PRIMARY KEY(effect,level));
        CREATE TABLE gem_aliases(term TEXT, effect INTEGER, PRIMARY KEY(term,effect)) WITHOUT ROWID;
        CREATE TABLE facts(owner TEXT, owner_id INTEGER, stat INTEGER REFERENCES stats,
            level INTEGER, kind TEXT, low NUMERIC, high NUMERIC, source TEXT, rid INTEGER,
            FOREIGN KEY(owner,owner_id) REFERENCES records, FOREIGN KEY(source,rid) REFERENCES records);
        CREATE TABLE skill_types(active_skill INTEGER, type_id TEXT,
            PRIMARY KEY(active_skill, type_id)) WITHOUT ROWID;
        CREATE TABLE projectiles(rid INTEGER PRIMARY KEY, tail TEXT NOT NULL, id TEXT UNIQUE NOT NULL,
            speed_raw INTEGER, speed_mps REAL, collision_radius_m REAL,
            use_target_location INTEGER, bounce_override_id TEXT);
    """)
    counts = Counter()
    for table in tables:
        def records():
            for rid, row in rows(tables, table):
                counts[table] += 1
                yield table, rid, label_for(table, row, tables), dumps(row)
        db.executemany("INSERT INTO records VALUES(?,?,?,?)", records())
    db.executemany("INSERT INTO stats VALUES(?,?,?,?)", (
        (idx,r["Id"],r["MainHandAlias_Stat"],r["OffHandAlias_Stat"]) for idx,r in rows(tables,"Stats")))
    db.executemany("INSERT INTO effect_levels VALUES(?,?,?)", (
        (r["GrantedEffect"],r["Level"],idx) for idx,r in rows(tables,"GrantedEffectsPerLevel")))
    if "ActiveSkillType" in tables and "ActiveSkills" in tables and "ActiveSkillTypes" in tables["ActiveSkills"]:
        type_names = tables["ActiveSkillType"]["Id"]
        skill_type_rows = set()
        for as_rid, as_row in rows(tables, "ActiveSkills"):
            for tid in as_row.get("ActiveSkillTypes") or ():
                if tid is not None and 0 <= tid < len(type_names) and type_names[tid]:
                    skill_type_rows.add((as_rid, type_names[tid]))
        db.executemany("INSERT OR IGNORE INTO skill_types VALUES(?,?)", sorted(skill_type_rows))
    if "Projectiles" in tables:
        bounces = tables["BallisticBounceOverride"]["Id"] if "BallisticBounceOverride" in tables else []
        proj_rows = []
        for rid, prow in rows(tables, "Projectiles"):
            pid = prow.get("Id") or ""
            tail = normalized(pid.rsplit("/", 1)[-1]) if pid else ""
            raw_spd = prow.get("ProjectileSpeed")
            spd_mps = round(raw_spd * PROJECTILE_SPEED_TO_MPS, 4) if isinstance(raw_spd, (int, float)) else None
            coll = prow.get("CollisionRadius")
            coll_m = round(coll / 10.0, 4) if isinstance(coll, (int, float)) else None
            b_idx = prow.get("BounceOverride")
            b_id = bounces[b_idx] if b_idx is not None and 0 <= b_idx < len(bounces) else None
            proj_rows.append((rid, tail, pid, raw_spd, spd_mps, coll_m, 1 if prow.get("UseTargetLocation") else 0, b_id))
        db.executemany("INSERT INTO projectiles VALUES(?,?,?,?,?,?,?,?)", proj_rows)
        db.execute("CREATE INDEX by_projectile_tail ON projectiles(tail)")
    names = set()
    for table in tables:
        for rid, row in rows(tables, table):
            cands = [label_for(table, row, tables), row.get("Id")]
            if table == "Projectiles" and isinstance(row.get("Id"), str) and "/" in row["Id"]:
                cands.append(row["Id"].rsplit("/", 1)[-1])
            for name in cands:
                if isinstance(name, str) and name and normalized(name):
                    names.add((normalized(name), table, rid, name))
    for _, gem in rows(tables, "SkillGems"):
        if gem["BaseItemType"] is None:
            continue
        name = tables["BaseItemTypes"]["Name"][gem["BaseItemType"]]
        for key in gem["GemEffects"]:
            if key is None:
                continue
            effect = tables["GemEffects"]["GrantedEffect"][key]
            if name and effect is not None:
                names.add((normalized(name), "GrantedEffects", effect, name))
                db.execute("INSERT OR IGNORE INTO gem_aliases VALUES(?,?)", (normalized(name), effect))
    db.executemany("INSERT OR IGNORE INTO names VALUES(?,?,?,?)", sorted(names))
    db.executemany("INSERT INTO facts VALUES(?,?,?,?,?,?,?,?,?)", stat_rows(tables))
    db.execute("CREATE INDEX by_owner ON facts(owner,owner_id,level)")
    db.execute("CREATE INDEX by_stat ON facts(stat)")
    meta.update(counts=dict(counts), rows=sum(counts.values()), facts=db.execute("SELECT count(*) FROM facts").fetchone()[0])
    db.execute("INSERT INTO metadata VALUES(?)", (dumps(meta),))
    db.commit()
    if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise ValueError("Game index failed integrity check")


def build(steam, tooling, dest):
    if not steam or not tooling:
        raise ValueError("Supply the Steam installation and schema tooling directory")
    if dest.resolve().is_relative_to(steam.resolve()):
        raise ValueError("Keep the cache outside the game installation")
    before = client_stamp(steam)
    if dest.exists():
        with GameIndex(dest):
            pass  # Never replace an unrelated file.
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as work:
        raw = Path(work) / "tables.jsonl"
        temp_db = Path(work) / "game.sqlite"
        schema_hash = sha256((tooling / "schema.json").read_bytes()).hexdigest()
        subprocess.run(["node", Path(__file__).with_name("read_game_tables.mjs"), steam, tooling, raw], check=True)
        with raw.open(encoding="utf-8") as stream:
            meta = json.loads(next(stream))
            meta.update(client=before, schema_sha256=schema_hash, reader_sha256=sha256(
                Path(__file__).with_name("read_game_tables.mjs").read_bytes()).hexdigest())
            tables = dict(map(json.loads, stream))
        with closing(sqlite3.connect(temp_db)) as db:
            populate(db, tables, meta)
        if client_stamp(steam) != before or sha256((tooling / "schema.json").read_bytes()).hexdigest() != schema_hash:
            raise ValueError("Client or schema changed mid-build")
        os.replace(temp_db, dest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--steam", type=Path, help="Game directory for import or a patch freshness check")
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("build").add_argument("--tools", type=Path, default=DEFAULT_TOOLS)
    subs.add_parser("info").add_argument("--inventory", action="store_true")
    for cmd in ("search", "skill", "sources", "row"):
        sub = subs.add_parser(cmd)
        sub.add_argument("query")
        if cmd == "skill":
            sub.add_argument("--level", type=int, default=20)
        elif cmd == "row":
            sub.add_argument("index", type=int)
        elif cmd == "search":
            sub.add_argument("--table")
    args = parser.parse_args()
    if args.command == "build":
        build(args.steam, args.tools, args.db)
    with GameIndex(args.db, steam=args.steam) as index:
        if args.command in ("info", "build"):
            answer = dict(index.meta, bytes=args.db.stat().st_size)
            if not getattr(args, "inventory", False):
                answer["recognized"] = len(answer["recognized"])
        elif args.command == "skill":
            answer = index.skill(args.query, level=args.level)
        elif args.command == "sources":
            answer = index.sources(args.query)
        elif args.command == "row":
            answer = dict(record=index.row(args.query, args.index), stats=index.facts(args.query, args.index))
        else:
            answer = index.search(args.query, table=args.table)
        print(json.dumps(answer, indent=2))


if __name__ == "__main__":
    main()
