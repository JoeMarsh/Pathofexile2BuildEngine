"""Incremental patches must leave the next PoB calculation on the new build."""
from contextlib import closing

from poe2_engine.config import LUA_BRIDGE_PATH
from poe2_engine.pob_runtime import PoBWorker


def test_fast_patch_survives_skill_tree_scoring_and_export(tmp_path):
    source = LUA_BRIDGE_PATH.read_text(encoding="utf8")
    marker = "local function buildPatchOutput(patch)"
    assert marker in source
    reference = tmp_path / "full.lua"
    reference.write_text(source.replace(marker, marker + "\n\tdo return build.calcsTab:BuildOutput() end"),
                         encoding="utf8")

    def trial(path):
        skills = [dict(gems=[dict(name=name, level=15)], includeInFullDPS=True)
                  for name in ("Comet", "Fireball")]
        results = []
        with closing(PoBWorker(bridge_path=path)) as worker:
            ring = dict(slot="Ring 1", raw="Rarity: MAGIC\nGold Ring\nImplicits: 0\n+20 to maximum Life")
            initial = worker.evaluate_spec(dict(classId=2, ascendancyId=0, level=90, nodes=[], items=[ring],
                                                mainSocketGroup=1, skills=skills))
            assert initial.ok, initial.error

            def score():
                mods = worker.score_candidate_mods(["25% increased Fire Damage", "+30 to maximum Life"])
                assert mods["ok"] and mods["scores"], mods
                mods.pop("elapsedMs", None)
                groups = worker.witness_groups()
                assert len(groups) >= 2
                results.append((mods, groups))

            for main in (2, 1):
                result = worker.evaluate_skills_fast(skills, main)
                assert result.ok and result.main_skill_name == skills[main - 1]["gems"][0]["name"]
                results.append(result)
                score()
                tree = worker.evaluate_tree_fast(2, 0, [])
                assert tree.ok
                results.append(tree)
                score()
            result = worker.evaluate_skills_fast(skills, 2, include_group_witness=True)
            assert result.ok and result.group_witnesses
            results.append(result)
            exported = worker.evaluate_tree_fast(2, 0, [], include_exports=True)
            assert exported.ok and exported.pob_xml
            results.append(exported.stats)
        return results

    assert trial(LUA_BRIDGE_PATH) == trial(reference)
