"""Audit the Preview parser against game Affinity stat IDs and the saved public item lines."""
import argparse
from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from audit_discovery import load, reference
from poe2_engine.config import LUA_BRIDGE_PATH
from poe2_engine.pob_runtime import PoBWorker

probe = r"""
function AUDIT_MODS(raw)
    local rows = {}
    local function check(group, text, stat)
        local line = text:gsub("%[[^%]|]+|([^%]]+)%]", "%1"):gsub("%[([^%]]+)%]", "%1")
        local list, extra = modLib.parseMod(line)
        local mods = {}
        for _, m in ipairs(list or {}) do
            table.insert(mods, m.name)
        end
        table.insert(rows, {group=group,line=line,stat=stat,parsed=list and #mods>0 and not extra or false,
                            mods=mods,extra=extra})
    end
    for name, effect in pairs(LoadModule("Data/Affinities")) do
        for i, stats in ipairs(effect) do
            local lines = data.describeStats(stats, "stat_descriptions")
            for _, line in ipairs(lines) do
                check(name, line, next(stats))
            end
            if #lines == 0 then
                table.insert(rows,{group=name,stat=next(stats),line="",parsed=false})
            end
        end
    end
    for _, row in ipairs(dkjson.decode(raw)) do
        check(row.group,row.line)
    end
    return dkjson.encode({rows=rows})
end
"""

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("refs", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    out = args.output.resolve()
    lines = set()
    for file in args.refs.glob("*.json"):
        hero = reference(load(file), "Eviscerate")
        for item in hero["gear"].values():
            raw = item.splitlines()
            if raw[0] != "Rarity: UNIQUE":
                continue
            start = next((i for i,l in enumerate(raw) if l.startswith("Implicits:")), None)
            if start is not None:
                lines.update((raw[1], line.split("}")[-1]) for line in raw[start+1:]
                             if line and line not in {"Corrupted", "Mirrored"} and not line.startswith("Grants Skill:"))
    with TemporaryDirectory() as temp:
        path = Path(temp)/"inspect.lua"
        path.write_bytes(LUA_BRIDGE_PATH.read_bytes() + probe.encode())
        with closing(PoBWorker(bridge_path=path)) as w:
            result = w._call_json("AUDIT_MODS", json.dumps([dict(group=k,line=v) for k,v in sorted(lines)]))
    rows = sorted(result["rows"], key=lambda r:(r["group"],r["line"]))
    out.write_text(json.dumps(rows, indent=2, ensure_ascii=False)+"\n",encoding="utf8")
    print(len(rows), sum(r["parsed"] for r in rows))
