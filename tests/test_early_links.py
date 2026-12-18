from copy import deepcopy
import pytest

from poe2_engine.data_extractor import load_game_data, support_family_keys
from poe2_engine.progression_links import _options, _proposals, optimize_early_links
from poe2_engine.progression_skills import _skill_group, _support_list


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def test_options_keep_resource_links_available(gd):
    wall = gd.find_gem("Shield Wall")
    slam = gd.find_gem("Earthquake")
    later = [gd.find_gem("Heavy Swing")]
    a = {g.name for g in _options(gd, wall, later, 22)}
    b = {g.name for g in _options(gd, slam, later, 22)}
    assert "Mana Leech" in a
    assert "Rage I" in b
    assert "Heavy Swing" not in a | b
    assert "Heavy Swing" in {g.name for g in _options(gd, wall, later, 45)}


def test_proposals_have_no_conflicting_families_or_illegal_sockets(gd):
    wall = gd.find_gem("Shield Wall")
    active = _skill_group(wall, 45, "Main Skill", [gd.find_gem("Brutality II"), gd.find_gem("Rage I")])
    before = deepcopy(active)
    options = list(_options(gd, wall, [], 45))
    for slots in (2,3):
        samples = list(_proposals(gd, active, options, 45, slots))
        assert samples and active == before
        assert {len(g["gems"]) for g in samples} == set(range(2, slots + 2))
        for g in samples:
            sups = _support_list(gd, g)
            for i, sup in enumerate(sups):
                assert all(not support_family_keys(sup) & support_family_keys(o) for o in sups[:i])


def test_unsupported_rows_unchanged_and_missing_partner_guard():
    row = dict(spec=dict(level=22, skills=[]))
    result = optimize_early_links(None, None, row)
    assert result == row and result is not row
    row["rotation"] = dict(partner="Missing")
    with pytest.raises(ValueError, match="Missing partner"):
        optimize_early_links(None, None, row)
    row["spec"]["level"] = 80
    assert optimize_early_links(None, None, row) == row
