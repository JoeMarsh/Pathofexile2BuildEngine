"""Compare transient headless candidate probes with Preview's full desktop passes."""
from contextlib import closing

from poe2_engine.config import LUA_BRIDGE_PATH
from poe2_engine.pob_runtime import PoBWorker


def test_transient_candidate_scores_and_restoration(tmp_path):
    reference = tmp_path / "full.lua"
    source = LUA_BRIDGE_PATH.read_text(encoding="utf8")
    marker = "local function probeCandidateOutput()"
    assert marker in source
    reference.write_text(source.replace(marker, marker + "\n\tdo return build.calcsTab:BuildOutput() end"),
                         encoding="utf8")

    def trial(path):
        with closing(PoBWorker(bridge_path=path)) as w:
            res = w.evaluate_spec(dict(
                classId=2, ascendancyId=0, level=90, nodes=[], mainSocketGroup=1,
                skills=[{"gems": [{"name": name, "level": 15}], "includeInFullDPS": True}
                        for name in ("Comet", "Fireball")]))
            assert res.ok, res.error
            items = [
                {"id": str(i), "slot": "Ring 1",
                 "raw": f"Rarity: MAGIC\nGold Ring\nImplicits: 0\n+{i} to maximum Life"}
                for i in (20, 60)]
            def supports():
                return w.score_supports(["Concentrated Area", "Amplification", "not a gem"])

            rows = [supports(), w.score_items(items, force_full=True), supports()]
            for row in rows:
                assert row["ok"] and row["scores"]
                row.pop("elapsedMs", None)
            assert rows[1]["scores"]["60"]["physMaxHit"] > rows[1]["scores"]["20"]["physMaxHit"]
            assert rows[0] == rows[2]
            return rows

    assert trial(LUA_BRIDGE_PATH) == trial(reference)
