"""A one-button page shows the better of the dedicated build and the general build played with one skill."""

from __future__ import annotations

from types import SimpleNamespace

from poe2_engine.site_exporter import _drop_idle_pages, _one_button_copy, _settle_rivals


def _record(score):
    return None if score is None else {"variants": {"balanced": {"score": score}}}


def _settle(own, rival):
    builds = {"1b_x": "own", "1b_x:general": "general", "y": "y"}
    alts = {"1b_x": {"softcore": "a"}, "1b_x:general": {"hardcore": "h"}}
    shown = _settle_rivals({"1b_x": "1b_x:general"}, builds, alts,
                           lambda key: _record({"1b_x": own, "1b_x:general": rival}[key]))
    return builds, alts, shown


def test_the_better_general_build_takes_the_page():
    builds, alts, shown = _settle(30.0, 41.0)
    assert builds == {"1b_x": "general", "y": "y"} and shown == {"1b_x": "1b_x:general"}
    assert alts == {"1b_x": {"hardcore": "h"}}


def test_the_dedicated_build_keeps_the_page_when_it_is_as_good_or_the_other_has_no_price():
    for own, rival in ((41.0, 30.0), (30.0, 30.0), (30.0, None)):
        builds, alts, shown = _settle(own, rival)
        assert builds == {"1b_x": "own", "y": "y"} and shown == {}
        assert alts == {"1b_x": {"softcore": "a"}}


def test_a_stripped_build_loses_its_assessment_and_a_pure_one_keeps_it():
    def entry(**kw):
        return SimpleNamespace(**{**dict(one_button=False, clear_skill="", combo_partner="Snipe",
                                         combo_mechanic="freeze", qualification={"ok": True}), **kw})

    before = entry()
    after, derived = _one_button_copy(before)
    assert derived and after.one_button and after.combo_partner == "" and after.qualification is None
    assert before.combo_partner == "Snipe" and before.qualification == {"ok": True}
    pure, derived = _one_button_copy(entry(one_button=True, combo_partner="", combo_mechanic=""))
    assert not derived and pure.qualification == {"ok": True}


def test_a_page_without_damage_is_dropped_and_its_links_go_to_the_general_page():
    dps = {"1b_x": 0.0, "x": 900.0, "1b_y": 500.0, "y": 800.0, "1b_alone": 0.0}
    builds, aliases = dict.fromkeys(dps, "row"), {"endgame_softcore_1b_x": "1b_x", "endgame_softcore_1b_y": "1b_y"}
    idle = _drop_idle_pages(builds, aliases, lambda bid: {"variants": {"balanced": {"dps": dps[bid]}}})
    assert idle == ["1b_x"] and set(builds) == {"x", "1b_y", "y", "1b_alone"}
    assert aliases == {"endgame_softcore_1b_x": "x", "1b_x": "x", "endgame_softcore_1b_y": "1b_y"}
