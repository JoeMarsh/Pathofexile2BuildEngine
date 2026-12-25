"""A saved entry holds the loadout that was priced. Replay and the published guide use it instead of rebuilding one."""
import base64
import copy
import json
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from poe2_engine import archive_reprice, data_extractor, site_exporter, trainer
from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_constants, load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive, saved_priced_spec

SAVED = json.loads((Path(__file__).parent / "fixtures" / "saved_loadouts.json").read_text(encoding="utf-8"))["entries"]
TRAP, LANCE = "Assassin::Poison Trap", "Amazon::Glacial Lance"


def entry(key, **changes):
    raw = dict(copy.deepcopy(SAVED[key]), **{k: 0.0 for k in (
        "estimated_divines", "pob_score", "sim_combined", "sim_bosser", "sim_mapper", "sim_tank", "effective_dps", "total_ehp",
        "pinnacle_ttk", "pinnacle_kill_rate", "maps_per_hour", "map_survival_rate", "fitness")})
    raw.update(changes)
    return ArchiveEntry.from_dict(raw)


@pytest.fixture(scope="module")
def gd():
    return load_game_data(CACHE_DIR, auto_extract=False)


@pytest.fixture(scope="module")
def econ():
    return load_economy_snapshot(allow_network=False)


def test_the_priced_loadout_survives_the_archive_and_any_change_to_the_score(tmp_path):
    e = entry(TRAP)
    spec = saved_priced_spec(e)
    assert spec["skills"][0]["gems"][0]["name"] == "Poison Trap" and spec["jewelTemplate"]
    assert not {"includeExports", "includeGroupWitness", "exportMeta"} & set(spec)
    e.fitness, e.certified, e.qualification = 50.0, True, {"stage": "x"}
    assert saved_priced_spec(ArchiveEntry.from_dict(json.loads(json.dumps(e.to_dict())))) == spec
    archive = MAPElitesArchive(path=tmp_path / "a.json")
    archive.archetypes[TRAP] = e
    archive.total_episodes = 1
    archive.save()
    assert saved_priced_spec(MAPElitesArchive(path=tmp_path / "a.json").archetypes[TRAP]) == spec


@pytest.mark.parametrize("change", [dict(supports=["Brutality I"]), dict(budget_tier="mid"), dict(one_button=True), dict(main_nodes=[1]),
                                    dict(verified=False), dict(priced_spec=None)])
def test_an_edited_or_unverified_entry_does_not_keep_a_stale_loadout(change):
    e = entry(TRAP, **change)
    assert saved_priced_spec(e) is None
    assert not archive_reprice.saves_exact_loadout(e, e.budget_tier, e.one_button)


def test_a_damaged_loadout_is_refused():
    e = entry(TRAP)
    other = base64.b64decode(entry(LANCE).priced_spec["data"])
    for data in ("", "!!", base64.b64encode(b"nonsense").decode(), base64.b64encode(other).decode()):
        e.priced_spec = dict(e.priced_spec, data=data)
        assert saved_priced_spec(e) is None


@pytest.mark.parametrize("key", [TRAP, LANCE])
def test_restoring_an_entry_returns_the_priced_loadout_not_a_new_synthesis(gd, econ, monkeypatch, key):
    e = entry(key)
    want = saved_priced_spec(e)
    monkeypatch.setattr("poe2_engine.gear.synthesize_rare_jewel_pool", lambda *a, **kw: ["Rarity: RARE\nOther\nRuby"])
    spec, gear, *_ = site_exporter._reconstruct_spec_and_gear(gd, econ, e, e.budget_tier, e.one_button, include_exports=False)
    assert {k: v for k, v in spec.items() if k not in ("includeExports", "exportMeta")} == want
    assert gear.items == want["items"] and gear.jewel_raw == want.get("jewelTemplate", "")
    # Another budget or control scheme is a different build, so that one is still rebuilt.
    other, *_ = site_exporter._reconstruct_spec_and_gear(gd, econ, e, "league_start", e.one_button, include_exports=False)
    assert other["items"] != want["items"] and other["jewelTemplate"] != want["jewelTemplate"]


def test_partner_is_found_in_its_own_group_or_inside_the_trap_that_throws_it():
    has = archive_reprice._has_partner
    group = lambda *names, **kw: dict(gems=[dict(name=n) for n in names], **kw)
    main = group("Poison Trap")
    assert has(dict(skills=[main, group("Fire Trap", "Heft")]), "Fire Trap")
    assert has(dict(skills=[main, group("Weaver's Trap", "Fire Trap")]), "Fire Trap")
    assert not has(dict(skills=[main, group("Weaver's Trap", "Fire Trap", enabled=False)]), "Fire Trap")
    assert not has(dict(skills=[main, group("Comet", "Fire Trap")]), "Fire Trap")
    assert not has(dict(skills=[group("Fire Trap")]), "Fire Trap")
    off = dict(gems=[dict(name="Weaver's Trap", enabled=False), dict(name="Fire Trap")])
    assert not has(dict(skills=[main, off]), "Fire Trap")


def test_sockets_replaced_by_a_later_partner_swap_are_not_priced_again():
    report = SimpleNamespace(charge_payment=None)
    e = entry(LANCE)
    chosen = ("Sniper's Mark", "Herald of Thunder")
    assert archive_reprice._socket_choice(e, report) == chosen
    e.combo_partner = "Barrage"
    assert archive_reprice._socket_choice(e, report) == chosen  # the final links still hold both
    links = e.verified_utilities["groups"]
    e.verified_utilities["groups"] = [g for g in links if g["gems"][0]["name"] != "Herald of Thunder"]
    assert archive_reprice._socket_choice(e, report) is None


@pytest.mark.parametrize("key", [TRAP, LANCE])
def test_the_published_guide_is_the_priced_build(gd, econ, key):
    from poe2_engine.rare_affix_optimizer import RARE_ROLLS
    from poe2_engine.trainer import pack_priced_spec
    e = entry(key)
    e.priced_spec = pack_priced_spec(e, {**saved_priced_spec(e), "rareRolls": RARE_ROLLS})  # as after any rescoring since
    with closing(PoBWorker()) as worker:
        build = site_exporter._priced_site_build(worker, gd, econ, e, e.budget_tier, e.one_button)
        assert build is not None and build.evaluation.pob_xml
        want = saved_priced_spec(e)
        names = lambda spec: [[g["name"] for g in grp["gems"]] for grp in spec["skills"]]
        # The guide may add the skill that clears the packs, which the current rules choose. Nothing else may change.
        extra = [[g["name"] for g in build.encounter.clear_group["gems"]]] if build.encounter.clear_group else []
        assert names(build.spec) in (names(want), names(want) + extra) and build.spec["items"] == want["items"]
        assert build.spec["nodes"] == want["nodes"] and build.report.witnessed_effective_dps > 0
        again = archive_reprice.restore_priced_build(worker, gd, econ, e)
        assert again.report.witnessed_effective_dps == build.report.witnessed_effective_dps
        assert site_exporter._priced_site_build(worker, gd, econ, e, "mid", e.one_button) is None


def test_constants_come_from_the_catalogue_that_was_loaded(tmp_path, monkeypatch):
    """A pinned run once read its patch version from the default folder and made items for another patch."""
    monkeypatch.setattr(data_extractor, "_loaded_catalogue", None)
    default = load_game_constants()
    for name in ("tree.json", "gems.json", "bases.json", "uniques.json", "beasts_spectres.json"):
        (tmp_path / name).write_bytes((CACHE_DIR / name).read_bytes())
    (tmp_path / "constants.json").write_text(json.dumps(dict(treeVersion="9_9")), encoding="utf-8")
    pinned = load_game_data(tmp_path, auto_extract=False)
    assert pinned.constants["treeVersion"] == load_game_constants()["treeVersion"] == "9_9"
    assert load_game_constants(CACHE_DIR) == default
    (tmp_path / "constants.json").unlink()
    assert load_game_constants() == default
