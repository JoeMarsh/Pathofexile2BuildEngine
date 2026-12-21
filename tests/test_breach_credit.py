"""Unearned Purple Flame uptime stays outside scored paths and exported XML."""
from contextlib import closing
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from poe2_engine.config import POB_SRC
from poe2_engine.data_extractor import load_game_data
from poe2_engine.lifecycle_curve import recheck_site_conditions
from poe2_engine.optimizer import infer_earned_config
from poe2_engine.pob_optimizer import _upsert_xml_config_inputs
from poe2_engine.pob_runtime import BuildStats, PoBWorker
from poe2_engine.progression_skills import _environment
from poe2_engine.verifier import witness_earned_config


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.mark.parametrize("names", [
    [], ["Waking Dream"], ["Waking Dream", "Lucid Dreaming"], ["Waking Dream", "Choice of Power"],
    ["Waking Dream", "Choice of Mana"], ["Waking Dream", "Choice of Life"],
])
def test_breach_presence_is_not_collection(gd, names):
    stats = BuildStats.from_dict({"allocatedAscNotables": names})
    gem = gd.find_gem("Comet")
    stale = {"purpleFlameStacks": 10, "enemyLevel": 81}
    for groups in ([], [{"gems": [{"name": "Into the Breach"}]}]):
        proposal = infer_earned_config(stale, gem, [], groups, eval_stats=stats)
        witness, _ = witness_earned_config(stale, gem, [], groups, stats, game_data=gd)
        for cfg in (proposal, witness, _environment({"config": stale}, 95)):
            assert cfg["purpleFlameStacks"] == 0
            assert cfg["enemyLevel"] == 81
    assert stale["purpleFlameStacks"] == 10


def test_site_rechecks_stale_export_before_early_return(gd):
    ev = SimpleNamespace(ok=True)
    failed = SimpleNamespace(ok=False)
    seen = []

    def evaluate(spec):
        seen.append(spec["config"]["purpleFlameStacks"])
        return failed

    spec = {"config": {"purpleFlameStacks": 6}}
    result = recheck_site_conditions(SimpleNamespace(evaluate_spec=evaluate), gd, spec, ev,
                                     gd.find_gem("Comet"), [], False)
    assert seen == [0] and result is failed


@pytest.mark.skipif(not (POB_SRC / "Modules/ConfigOptions.lua").exists(), reason="Requires local PoB2")
def test_breach_research_override_and_zero_xml_roundtrip(gd):
    # Diagnostic controls only. Explicit manual PoB probes must remain possible.
    if "purpleFlameStacks" not in (POB_SRC / "Modules/ConfigOptions.lua").read_text(encoding="utf-8"):
        pytest.skip("This PoB2 does not support a fixed Purple Flame count")
    spec = dict(classId=10, ascendancyId=3, level=95, nodes=[50098], mainSocketGroup=1,
                skills=[dict(gems=[dict(name=name, level=20, quality=0)])
                        for name in ("Comet", "Into the Breach")], includeExports=True)
    stats = BuildStats.from_dict({"allocatedAscNotables": ["Waking Dream"]})
    stale = {"purpleFlameStacks": 10}
    earned = infer_earned_config(stale, gd.find_gem("Comet"), [], [], eval_stats=stats)
    with closing(PoBWorker()) as worker:
        on = worker.evaluate_spec(dict(spec, config=dict(earned, purpleFlameStacks=10)))
        off = worker.evaluate_spec(dict(spec, config=earned))
        assert on.ok and off.ok and on.stats.effective_dps > off.stats.effective_dps
        node = ET.fromstring(off.pob_xml).find(".//Input[@name='purpleFlameStacks']")
        assert node is not None and float(node.get("number")) == 0
        for xml in (off.pob_xml, _upsert_xml_config_inputs(on.pob_xml, {"purpleFlameStacks": 0})):
            result = worker.evaluate_xml(xml)
            assert result.ok and result.stats.effective_dps == pytest.approx(off.stats.effective_dps)



@pytest.mark.parametrize("old_input", ["", '<Input name="purpleFlameStacks" number="6"/>'])
def test_import_neutralizes_active_set_before_baseline(gd, monkeypatch, old_input):
    from poe2_engine import pob_optimizer

    source = ('<PathOfBuilding><Build mainSocketGroup="1" level="95"/>'
              '<Skills><Skill><Gem nameSpec="Comet" level="20"/></Skill></Skills>'
              '<Config activeConfigSet="2"><ConfigSet id="1"/>'
              '<ConfigSet id="2"><Input name="enemyLevel" number="82"/>'
              + old_input + '</ConfigSet></Config></PathOfBuilding>')
    seen = []

    def inspect(text):
        seen.append(ET.fromstring(text).find(".//ConfigSet[@id='2']"))
        return SimpleNamespace(ok=False, error="Stop after baseline")

    monkeypatch.setattr(pob_optimizer, "PoBWorker",
                        lambda: SimpleNamespace(evaluate_xml=inspect, close=lambda: None))
    pob_optimizer.optimize_pob_xml(source, game_data=gd, workers=1)
    assert seen[0].find("Input[@name='purpleFlameStacks']").get("number") == "0"
    assert seen[0].find("Input[@name='enemyLevel']").get("number") == "82"
