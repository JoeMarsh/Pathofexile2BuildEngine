"""Use active variant sockets and the equipment slot that actually applies rune bonuses."""
from contextlib import closing

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.uniques import format_unique_for_pob


RAW = """Example
Decorated Helm
Variant: Current
Variant: Legacy
{variant:1}Has 4 Augment Sockets
{variant:1}This item gains bonuses from Socketed Items as though it was a Body Armour
{variant:2}Has 2 Augment Sockets"""


def test_variant_sockets_obey_budget_and_ignore_inherited_helmet_limit():
    for tier in ("campaign_early", "super_budget", "starter", "endgame"):
        raw = format_unique_for_pob(RAW, "Sockets: S\nRune: Soul Core of Zalatl",
                                    slot="Helmet", tier_name=tier, defense_profile="life_armour")
        assert "Sockets: S S S S" in raw
        assert "Soul Core of Zalatl" not in raw
        assert raw.count("Rune: ") == (0 if tier == "campaign_early" else 4)
        assert raw.count("Soul Core of Jiquani") == (1 if tier == "endgame" else 0)
        assert format_unique_for_pob(raw, slot="Helmet", tier_name=tier) == raw
    explicit = format_unique_for_pob(RAW + "\nSockets: S\nRune: Iron Rune", slot="Helmet")
    assert explicit.endswith("Sockets: S\nRune: Iron Rune")


def test_preview_applies_the_active_slot_override_and_all_four_runes():
    gd = load_game_data(auto_extract=False)
    raws = [format_unique_for_pob(gd.uniques_by_name[name]["raw"], slot="Helmet",
                                  defense_profile="life_armour") for name in ("The Bringer of Rain", "Greymake")]
    assert all(raw.count("Rune: ") == 4 for raw in raws)
    assert "Soul Core of Jiquani" not in raws[1]
    with closing(PoBWorker()) as worker:
        def probe(raw):
            ev = worker.evaluate_spec(dict(classId=2, ascendancyId=0, level=90, nodes=[],
                                           items=[{"slot": "Helmet", "raw": raw}],
                                           skills=[{"gems": [{"name": "Fireball", "level": 1}]}],
                                           mainSocketGroup=1))
            assert ev.ok, ev.error
            return ev.stats

        full = probe(raws[0])
        assert full.life > probe(raws[0].replace("Rune: Soul Core of Jiquani", "Rune: None")).life
        assert full.armour > probe(raws[0].replace("Rune: Greater Iron Rune", "Rune: None", 1)).armour
