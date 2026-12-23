"""The strikes of a build pay for the shockwaves of its Tempest Bell, so the finished loadout has to deal them."""
import copy
import inspect

import pytest

from poe2_engine import archive_reprice, trainer
from poe2_engine.verifier import select_bell_shockwaves, verify_build_spec
from test_imported_fights import gd, worker  # noqa: F401 (fixtures)

STAFF = "Rarity: RARE\nTest\nRazor Quarterstaff\nImplicits: 0\n+300 to Strength\n+300 to Dexterity\n+300 to Intelligence\n+3000 to maximum Mana"


def test_the_final_loadout_deals_the_shockwaves_that_the_verifier_priced(gd, worker):  # noqa: F811
    """PoB opens the Bell on its first part, which deals no damage. The verifier prices the third."""
    gem = lambda name: dict(name=name, id=gd.find_gem(name).id, level=20, quality=0)
    spec = dict(classId=gd.find_class("Monk").id if hasattr(gd, "find_class") else 10, level=95, nodes=[], mainSocketGroup=1,
                items=[dict(slot="Weapon 1", raw=STAFF)], config=dict(enemyIsBoss="Pinnacle"), includeGroupWitness=True, skills=[
                    dict(label="Main Skill", includeInFullDPS=True, gems=[gem("Ice Strike")]),
                    dict(label="Co-DPS (Tempest Bell [tempest_bell])", includeInFullDPS=True, gems=[gem("Tempest Bell")])])
    report = verify_build_spec(worker, gd, copy.deepcopy(spec), gd.find_gem("Ice Strike"),
                               run_partner_ablation=False, inspect_roundtrip_xml=False)
    spec["config"] = dict(report.witnessed_config)
    silent = worker.evaluate_spec(spec).stats.effective_dps
    select_bell_shockwaves(spec["skills"][1:])
    assert worker.evaluate_spec(spec).stats.effective_dps == pytest.approx(report.raw_pob_dps, rel=1e-4)
    assert silent < .99 * report.raw_pob_dps
    for final_price in (archive_reprice.restore_priced_build, trainer._run_loadout):
        assert "select_bell_shockwaves(" in inspect.getsource(final_price)
