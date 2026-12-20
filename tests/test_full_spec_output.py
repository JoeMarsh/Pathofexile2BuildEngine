"""Compare spec loading against full PoB calculations before equipment and after OnFrame."""

import json
from contextlib import closing

from poe2_engine.config import LUA_BRIDGE_PATH
from poe2_engine.pob_runtime import PoBWorker


def test_full_spec_rebuild_matches_redundant_passes(tmp_path):
    source = LUA_BRIDGE_PATH.read_text(encoding="utf8")
    start = source.index("local function applyBuildSpec(spec)")
    end = source.index("function ENGINE_EVAL_SPEC(", start)
    body = source[start:end]
    guard = "if not revision or build.outputRevision == revision or build.buildFlag then"
    assert body.count(guard) == body.count("probeCandidateOutput()") == 1
    body = body.replace(guard, "do").replace("probeCandidateOutput()", "build.calcsTab:BuildOutput()")
    reference = tmp_path / "full.lua"
    reference.write_text(source[:start] + body + source[end:], encoding="utf8")

    def replay(bridge):
        results = []
        with closing(PoBWorker(bridge_path=bridge)) as worker:
            for name in ("Comet", "Shield Wall", "Skeletal Sniper", "Seismic Cry", "Sunder", "Fireball"):
                weapon_set = 2 if name == "Sunder" else 1
                spec = dict(
                    classId=6, ascendancyId=0, level=95, nodes=[], mainSocketGroup=1,
                    includeExports=True, includeGroupWitness=True, activeWeaponSet=weapon_set,
                    skills=[dict(gems=[dict(name=name, level=15)], includeInFullDPS=True)],
                    items=[
                        dict(slot="Weapon 2", raw="Rarity: NORMAL\nSplintered Tower Shield\nQuality: 20"),
                        dict(slot="Weapon 1 Swap", raw="Rarity: NORMAL\nWooden Club"),
                        dict(slot="Ring 1", raw="Rarity: RARE\nStat Ring\nRuby Ring\n+250 to Strength"),
                    ],
                )
                result = worker._call_json("ENGINE_EVAL_SPEC", json.dumps(spec))
                assert result["ok"] and result["activeWeaponSet"] == weapon_set
                assert result["stats"]["effectiveDPS"] > 0
                assert result["pobXml"] and result["groupWitnesses"]
                # PoB iterates inventory slots in Lua hash order across worker states.
                exported = json.loads(result["poe2BuildJson"])
                exported["inventory_slots"].sort(key=lambda row: json.dumps(row, sort_keys=True))
                result["poe2BuildJson"] = exported
                results.append(result)
        return results

    assert replay(LUA_BRIDGE_PATH) == replay(reference)
