"""Verify imports and returns through the same XML calls used by the browser."""
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from poe2_engine.pob_optimizer import _price_xml_rotation, _upsert_xml_config_inputs, optimize_pob_xml
from poe2_engine.pob_runtime import EvaluationResult
from poe2_engine.pob_xml import decode_pob_code


@pytest.fixture(scope="module")
def gd():
    from poe2_engine.data_extractor import load_game_data
    return load_game_data(auto_extract=False)


XML = """<PathOfBuilding><Build mainSocketGroup="2"/><Config activeConfigSet="2">
<ConfigSet id="1"><Input name="multiplierRage" number="21"/></ConfigSet>
<ConfigSet id="2"><Input name="conditionLeeching" boolean="true"/>
<Input name="multiplierRage" number="30"/></ConfigSet></Config></PathOfBuilding>"""


class XmlWorker:
    def __init__(self, gain=5, ignore=False):
        self.calls = []
        self.gain = gain
        self.ignore = ignore

    def inspect_xml(self, text):
        cfg = ET.fromstring(text).find("Config")
        assert cfg.find("ConfigSet[@id='1']/Input").get("number") == "21"
        active = cfg.find("ConfigSet[@id='2']")
        assert active.find("Input[@name='conditionLeeching']").get("boolean") == "true"
        n = 30 if self.ignore else int(active.find("Input[@name='multiplierRage']").get("number"))
        self.calls.append(n)
        dps = (100 + n) * (2 if n >= 10 else 1)
        return dict(ok=True, mainSkillName="Earthquake", activeWeaponSet=2,
                    stats=dict(effectiveDPS=dps, currentRage=n, maximumRage=30, speed=1, hitChance=100),
                    groupWitnesses=[
                        dict(index=1, gemName="Heavy Swing", weaponSet=1, speed=3, rageOnHit=30),
                        dict(index=2, gemName="Earthquake", weaponSet=2, speed=1, hitChance=100,
                             rageCost=10, rageOnHit=self.gain, ownDPS=dps)])

    def evaluate_xml(self, text):
        return EvaluationResult.from_raw(self.inspect_xml(text))


def test_paid_xml_owns_witnesses_and_restores_representative(gd):
    worker = XmlWorker()
    gem = gd.find_gem("Earthquake")
    adjusted, ev, damage, _, report = _price_xml_rotation(worker, gd, gem, [], XML, 2)
    assert 105 < damage < 220
    assert [g.index for g in ev.group_witnesses] == [1]
    assert worker.calls[-1] == int(report["mean"]) == ev.stats.current_rage
    assert 0 < report["bonus_by_group"]["2"] < 1
    assert _price_xml_rotation(worker, gd, gem, [], adjusted, 2)[2] == pytest.approx(damage)
    # A proposed edit loses the generator. No inherited witnesses or Rage.
    worker.gain = 0
    _, ev, damage, _, report = _price_xml_rotation(worker, gd, gem, [], adjusted, 2)
    assert ev.stats.current_rage == 0 and damage == 100
    assert report["bonus_by_group"]["2"] == 0


def test_refuse_unverified_xml_sample_and_skip_probes_for_non_rage(gd):
    gem = gd.find_gem("Earthquake")
    with pytest.raises(ValueError, match="Unverified"):
        _price_xml_rotation(XmlWorker(ignore=True), gd, gem, [], XML, 2)
    worker = XmlWorker(gain=0)
    neutral = _upsert_xml_config_inputs(XML, {"multiplierRage": 0})
    adjusted, _, damage, _, summary = _price_xml_rotation(worker, gd, gem, [], neutral, 2)
    assert worker.calls == [0] and adjusted == neutral
    assert damage == 100 and summary is None


def test_live_xml_uses_paid_dps_without_claiming_a_configuration_only_upgrade(gd):
    path = Path("site/data/exports/smith_of_kitava_shield_wall.json")
    if not path.exists():
        pytest.skip("local catalog unavailable")
    source = json.loads(path.read_bytes())["variants"]["hardcore"]["pobCode"]
    xml = _upsert_xml_config_inputs(decode_pob_code(source), {
        "multiplierRage": 30, "conditionEnemyArmourBroken": True, "conditionLeeching": True,
    })
    result = optimize_pob_xml(
        xml, game_data=gd, playstyle="hardcore", override_main_skill="Shield Wall",
        optimize_supports=False, optimize_tree=False, optimize_anoint=False,
    )
    assert result["ok"] and not result["improved"]
    before, after = result["original"], result["optimized"]
    assert before["stats"] == after["stats"]
    assert round(after["rage"]["dps"]) == after["stats"]["dps"]
    payment = after["rage"]["payment"]
    assert payment == before["rage"]["payment"]
    assert payment["cycles"] > 0 and payment["overlap_hits"] == 1
    assert payment["wall_cost"] > 0 and payment["slam_cost"] > 0
    assert payment["waiting"] > 0 and payment["uptime"] < 1
    assert payment["dps"] == after["rage"]["dps"]
    optimized = ET.fromstring(decode_pob_code(after["pob_code"]))
    for key in ("conditionLeeching", "conditionEnemyArmourBroken"):
        assert optimized.find(f".//Input[@name='{key}']").get("boolean") == "false"
    def stacks(snapshot):
        root = ET.fromstring(decode_pob_code(snapshot["pob_code"]))
        return int(root.find(".//Input[@name='multiplierRage']").get("number"))
    assert stacks(before) == 30
    assert stacks(after) == int(after["rage"]["mean"]) < 30


def test_an_imported_incinerate_keeps_the_spell_that_refuels_it(gd):
    """The spell sat on the other weapon set and was dropped, so the best build of its lane showed no damage."""
    class Worker:
        def inspect_xml(self, text):
            return dict(ok=True, mainSkillName="Incinerate", activeWeaponSet=2,
                        stats=dict(effectiveDPS=1e6, igniteDPS=1e6, speed=5, mana=1000, manaRegen=300, hitChance=100),
                        groupWitnesses=[
                            dict(index=1, gemName="Incinerate", weaponSet=2, speed=5, manaFuel=2, igniteDuration=5, flammability=8),
                            dict(index=2, gemName="Elemental Weakness", weaponSet=fuel, speed=2, manaCost=300, isCurse=True)])
    paid = {}
    for fuel in (1, 2):
        _, ev, paid[fuel], _, _ = _price_xml_rotation(Worker(), gd, gd.find_gem("Incinerate"), [], XML, 1)
        assert [g.gem_name for g in ev.group_witnesses] == ["Incinerate", "Elemental Weakness"]
    assert 0 < paid[1] <= paid[2], "the other weapon set costs a swap and not the flame"


PAIR_XML = """<PathOfBuilding><Build level="95" mainSocketGroup="1"/><Tree activeSpec="1"><Spec nodes=""/></Tree>
<Config activeConfigSet="1"><ConfigSet id="1"/></Config><Skills activeSkillSet="1"><SkillSet id="1">
<Skill enabled="true"><Gem nameSpec="Eviscerate" enabled="true"/></Skill>
<Skill enabled="true"><Gem nameSpec="Engage" enabled="true"/></Skill></SkillSet></Skills>
<Items activeItemSet="1"><Item id="1">Rarity: UNIQUE
{sword}
Shortsword</Item><ItemSet id="1"><Slot name="Weapon 1 Swap" itemId="1"/><Slot name="Weapon 2 Swap" itemId="1"/></ItemSet></Items>
</PathOfBuilding>"""


def test_an_imported_eviscerate_finds_the_pair_that_refills_it(gd):
    """Players leave Engage enabled in every set. All five imported characters showed no damage at all."""
    from poe2_engine.pob_optimizer import _bind_worn_pair_xml
    text = _bind_worn_pair_xml(PAIR_XML.format(sword="Greentusk"), gd)
    spender, engage = ET.fromstring(text).iter("Skill")
    assert [engage.get(f"set{k}", "true") for k in (1, 2, 3)] == ["false", "true", "false"]
    assert not any(spender.get(f"set{k}") for k in (1, 2, 3))
    other = PAIR_XML.format(sword="Redbeak")
    assert _bind_worn_pair_xml(other, gd) == other, "without the pair nothing changes"


def test_an_imported_charge_skill_is_priced_at_its_full_charge(gd):
    """All five Flameblast players had left the number of stages empty, which Preview reads as one of ten."""
    from poe2_engine.pob_optimizer import _full_charge_xml
    xml = "<Skill><Gem nameSpec=\"Flameblast\"{}/><Gem nameSpec=\"Sigil of Power\"/><Gem nameSpec=\"\"/><Gem nameSpec=\"Unknown\"/></Skill>"
    text, notes = _full_charge_xml(xml.format(""), gd)
    assert [g.get("skillStageCount") for g in ET.fromstring(text)] == ["10", None, None, None] and notes == ["Flameblast at 10 stages"]
    typed = xml.format(' skillStageCount="4"')
    assert _full_charge_xml(typed, gd) == (typed, [])


PART_XML = """<PathOfBuilding><Build level="95" mainSocketGroup="1"/><Config activeConfigSet="1"><ConfigSet id="1">{config}</ConfigSet></Config>
<Skills activeSkillSet="1"><SkillSet id="1"><Skill enabled="true" mainActiveSkill="1">
<Gem nameSpec="{gem}" skillId="{skill}" enabled="true" statSetIndex="{part}"/></Skill></SkillSet></Skills></PathOfBuilding>"""


@pytest.mark.parametrize("earned, kept", [(40., False), (4000., True), (0., True)])
def test_an_import_is_not_paid_for_a_part_that_nothing_sets_off(gd, earned, kept):
    """A file with Pestilent Volley's gas explosion selected and no Detonator was paid 25 times its real damage."""
    from types import SimpleNamespace as S
    from poe2_engine.pob_optimizer import _earned_part
    part = lambda text: next(ET.fromstring(text).iter("Gem")).get("statSetIndex")

    class Worker:
        def evaluate_xml(self, text):
            self.last = part(text)
            return S(ok=True, stats=S(effective_dps={"3": 1000.}.get(self.last, earned)))

    worker, xml = Worker(), PART_XML.format(gem="Pestilent Volley", skill="PestilentVolleyPlayer", part=3, config="")
    text, ev, note = _earned_part(worker, gd, xml, worker.evaluate_xml(xml))
    assert (part(text) == "3") is kept and ev.stats.effective_dps == (1000. if kept else earned) and bool(note) is not kept
    assert worker.last == part(text), "the worker keeps the build that is priced"


def test_the_part_of_an_import_reads_its_numbers_and_switches(gd):
    from poe2_engine.pob_optimizer import _training_part_xml
    rage = '<Input name="multiplierRage" number="25"/>'
    slam = lambda part, config: PART_XML.format(gem="Furious Slam", skill="FuriousSlamPlayer", part=part, config=config)
    assert _training_part_xml(slam(2, rage), gd)[1] == "", "Rage pays for the enraged slam"
    assert "(Base)" in _training_part_xml(slam(2, rage.replace("25", "0")), gd)[1]
    assert _training_part_xml(PAIR_XML.format(sword="Greentusk"), gd)[1] == ""


def test_an_import_gets_the_charges_of_one_refill(gd):
    class Worker:
        pair = True

        def inspect_xml(self, text):
            field = ET.fromstring(text).find(".//Input[@name='overrideFrenzyCharges']")
            charges = int(field.get("number")) if field is not None else full
            return dict(ok=True, mainSkillName="Eviscerate", activeWeaponSet=1,
                        stats=dict(effectiveDPS=1e5 * (1 + charges), speed=1, mana=1000, manaUnreserved=1000,
                                   manaRegen=300, hitChance=100, life=2000, frenzyCapacity=5, removableFrenzy=charges),
                        groupWitnesses=[
                            dict(index=1, gemName="Eviscerate", weaponSet=1, speed=1, hitChance=100),
                            dict(index=2, gemName="Engage", weaponSet=2, speed=2, hitChance=100, manaCost=10,
                                 frenzyOnParriedConsumption=3, appliesParriedOnHit=self.pair,
                                 countsAsConsumingParried=self.pair)])
    paid = set()
    for full in (0, 3, 5):
        text, ev, dps, duty, _ = _price_xml_rotation(Worker(), gd, gd.find_gem("Eviscerate"), [], PAIR_XML, 1)
        assert ev.stats.removable_frenzy == 3 and 0 < duty < 1
        paid.add(round(dps))
        assert _price_xml_rotation(Worker(), gd, gd.find_gem("Eviscerate"), [], text, 1)[2] == dps
    assert len(paid) == 1, "what the export shows as charges does not matter"
    Worker.pair, full = False, 5
    assert _price_xml_rotation(Worker(), gd, gd.find_gem("Eviscerate"), [], PAIR_XML, 1)[2] == 0


def _skill(name, skill_id, *supports, **attrs):
    fields = "".join(f' {k}="{v}"' for k, v in attrs.items())
    gems = f'<Gem nameSpec="{name}" skillId="{skill_id}" level="20" enabled="true"/>' + "".join(
        f'<Gem nameSpec="{s}" skillId="Support" level="1" enabled="true"/>' for s in supports)
    return f'<Skill enabled="true"{fields}>{gems}</Skill>'


BLADES = _skill("Blade Vortex", "BladeVortexPlayer", "Excision", set1="true", set2="false")
KNIVES = _skill("Whirling Blades", "WhirlingBladesPlayer", "Ricochet II")
HERALD = _skill("Herald of Chayula", "HeraldOfChayulaPlayer", "Deadly Herald")
SOURCE = _skill("Herald of Chayula", "HeraldOfChayulaPlayer", source="Tree:34817")


def grant_xml(*groups, main=1):
    return f"""<PathOfBuilding><Build level="97" mainSocketGroup="{main}"/><Tree activeSpec="1"><Spec nodes=""/></Tree>
<Config activeConfigSet="1"><ConfigSet id="1"/></Config><Skills activeSkillSet="1"><SkillSet id="1">{"".join(groups)}
</SkillSet></Skills><Items activeItemSet="1" weaponSet="2"><Item id="1">Rarity: NORMAL
Glass Shank</Item><ItemSet id="1" weaponSet="2"><Slot name="Weapon 1" itemId="1"/></ItemSet></Items></PathOfBuilding>"""


class GrantWorker:
    """PoB's answers for one main skill, a setup volley and a granted herald. Only the herald's second part explodes."""

    def __init__(self, spirit=0):
        self.spirit, self.calls = spirit, []

    def inspect_xml(self, text):
        root = ET.fromstring(text)
        self.calls.append(text)
        cfg = {i.get("name"): i.get("number") or i.get("string") or i.get("boolean") for i in root.iter("Input")}
        groups, main = root.findall("Skills/SkillSet/Skill"), int(root.find("Build").get("mainSocketGroup"))
        weapon = int(root.find("Items").get("weaponSet"))
        rows = []
        for n, group in enumerate(groups, 1):
            gem = group.find("Gem")
            part = gem.find("StatSetIndex")
            row = dict(index=n, gemName=gem.get("nameSpec"), hitChance=100, speed=2, averageDamage=50, weaponSet=1,
                       decayOnHit=100, includedInFullDPS=n == main)
            if n == main:
                row.update(speed=10, bladeHits=10, bladeHitRate=1.5, bladeLimit=50, impaleExtractionsPerHit=2, impaleLimit=20)
            elif row["gemName"] == "Whirling Blades":
                row.update(impaleApplicationsPerHit=1, projectileCount=20)
            else:
                blast = float(cfg.get("decayConsumed") or 0) if part is not None and part.get("index") == "2" else 0
                row.update(weaponSet=weapon, decayOnHit=0, averageDamage=10 * blast, isReservation=True,
                           speed=4 if group.get("mainActiveSkill") == "2" else 2)
            rows.append(row)
        pack = cfg.get("enemyIsBoss") == "None"
        return dict(ok=True, mainSkillName="Blade Vortex", activeWeaponSet=1, groupWitnesses=rows,
                    stats=dict(effectiveDPS=600 if pack else 500, speed=10, mana=900, manaUnreserved=900, manaRegen=900,
                               hitChance=100, spiritUnreserved=self.spirit))

    def evaluate_xml(self, text):
        return EvaluationResult.from_raw(self.inspect_xml(text))


def test_an_import_earns_the_decay_its_blades_feed(gd):
    """Players of this skill deal their damage with the granted herald. The import paid five of them 42 to 3,385."""
    from poe2_engine.pob_optimizer import _granted_pack, _join_granted_xml, _price_own_rotation
    gem, worker = gd.find_gem("Blade Vortex"), GrantWorker()
    xml = _join_granted_xml(grant_xml(BLADES, KNIVES, HERALD, SOURCE), gd)
    blades, _, herald = groups = ET.fromstring(xml).findall("Skills/SkillSet/Skill")
    assert len(groups) == 3 and len(herald.findall("Gem")) == 2 and herald.get("source") == "Tree:34817"
    assert [g.find("Gem/StatSetIndex").get("index") for g in (blades, herald)] == ["2", "2"], "the parts training prices"
    assert {n.get("weaponSet") for n in ET.fromstring(xml).iter() if n.tag in ("Items", "ItemSet")} == {"1"}
    own = _price_own_rotation(worker, gd, gem, [], xml, 1)[2]
    _, ev, boss, _, _ = _price_xml_rotation(worker, gd, gem, [], xml, 1)
    assert 0 < own <= 500 and boss > 10 * own
    raw, pack, _, _ = _granted_pack(worker, gd, gem, xml, True)
    assert own < pack < boss, "a pack moves on before the blades wear out"
    assert ev.stats.skill_flags["granted_rotation"] and raw.stats.skill_flags["granted_rotation"]
    assert worker.calls[-1] == xml, "the next fast pass starts from the build itself"


def test_only_a_verified_and_legal_grant_earns_anything(gd, monkeypatch):
    from poe2_engine import combat_mechanics
    from poe2_engine.pob_optimizer import _granted_pack, _join_granted_xml, _price_own_rotation
    gem = gd.find_gem("Blade Vortex")
    xml = _join_granted_xml(grant_xml(BLADES, KNIVES, HERALD, SOURCE), gd)

    def same(text, spirit=0, extra=0):
        old, new = GrantWorker(spirit), GrantWorker(spirit)
        assert _price_xml_rotation(new, gd, gem, [], text, 1) == _price_own_rotation(old, gd, gem, [], text, 1)
        assert len(new.calls) == len(old.calls) + extra
        assert _granted_pack(new, gd, gem, text, False) is None

    same(xml, spirit=-1, extra=1)
    for text in (grant_xml(BLADES, KNIVES), grant_xml(BLADES, KNIVES, HERALD),
                 grant_xml(BLADES, KNIVES, _skill("Dart Traps", "DartPlayer", "Chain III", source="Tree:38263"))):
        assert _join_granted_xml(text, gd) == text, "no grant, a herald without its passive or another grant"
        same(text)
    gem, text = gd.find_gem("Cyclone"), grant_xml(_skill("Cyclone", "CyclonePlayer"), KNIVES, HERALD, SOURCE)
    assert _join_granted_xml(text, gd) == text, "the rule is verified for Blade Vortex, not for every attack"
    same(text)
    gem = gd.find_gem("Blade Vortex")
    monkeypatch.setattr(combat_mechanics, "training_verified", lambda rule: False)
    same(xml)
    text = grant_xml(BLADES, KNIVES, HERALD, SOURCE)
    assert _join_granted_xml(text, gd) == text


def test_a_split_weapon_skill_keeps_its_place(gd):
    """PoB removes one half while it loads. The group behind it was then priced as the main skill."""
    from poe2_engine.pob_optimizer import _join_granted_xml
    trap = _skill("Shrapnel Trap", "ShrapnelTrapPlayer", "Heft", source="Default Attack", slot="Weapon 1", set2="false")
    loose = _skill("Shrapnel Trap", "ShrapnelTrapPlayer")
    for order, main in (((loose, KNIVES, trap), 3), ((loose, KNIVES, trap), 1), ((trap, KNIVES, loose), 1)):
        root = ET.fromstring(_join_granted_xml(grant_xml(*order, main=main), gd))
        groups = root.findall("Skills/SkillSet/Skill")
        head = groups[int(root.find("Build").get("mainSocketGroup")) - 1]
        assert len(groups) == 2 and head.get("source") == "Default Attack" and len(head.findall("Gem")) == 2


def test_an_import_and_training_price_the_same_herald(gd):
    from contextlib import closing
    from poe2_engine.pob_runtime import PoBWorker
    from poe2_engine.trigger_rotation import apply_granted_rotation
    gem = gd.find_gem("Blade Vortex")
    dagger = "Rarity: NORMAL\nGlass Shank"
    monk = next(c for c in gd.classes.values() if any(a.name == "Acolyte of Chayula" for a in c.ascendancies))
    path = [n for n in gd.ascendancy_graphs["Acolyte of Chayula"]]
    spec = dict(classId=monk.id, ascendancyId=next(a.id for a in monk.ascendancies if a.name == "Acolyte of Chayula"),
                level=95, nodes=path, items=[dict(slot="Weapon 1", raw=dagger)], mainSocketGroup=1, activeWeaponSet=1,
                config=dict(enemyIsBoss="Pinnacle", enemyLevel=82, customMods="+500 to Spirit\n+400 to all Attributes"),
                includeGroupWitness=True, includeExports=True, skills=[
                    dict(gems=[dict(name="Blade Vortex", level=20, statSet=2)], includeInFullDPS=True),
                    dict(gems=[dict(name="Whirling Blades", level=20), dict(name="Ricochet II", level=1)]),
                    dict(gems=[dict(name="Herald of Chayula", level=20, statSet=2), dict(name="Deadly Herald", level=1)],
                         grantNode=34817)])
    with closing(PoBWorker()) as worker:
        base = worker.evaluate_spec(spec)
        assert base.ok, base.error
        paid, note = apply_granted_rotation(worker, gd, gem, spec, base)
        assert "Decay" in note
        _, ev, _, _, _ = _price_xml_rotation(worker, gd, gem, [], base.pob_xml, 1)
        assert ev.stats.effective_dps == pytest.approx(paid.stats.effective_dps, rel=1e-3)
        assert ev.stats.mana_cost == pytest.approx(paid.stats.mana_cost, rel=1e-3)
