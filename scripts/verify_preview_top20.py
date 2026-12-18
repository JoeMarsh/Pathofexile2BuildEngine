"""Run with python scripts/verify_preview_top20.py against a patched PoB2 preview checkout.

Set POE2_POB_ROOT to override vendor/PathOfBuilding-PoE2. Use the worker's Lua
loader with a standalone test bridge to avoid applying engine calculation shims.
"""

import math
import sys
from contextlib import chdir, closing
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from poe2_engine.config import POB_ROOT
from poe2_engine.pob_runtime import PoBWorker


CHECKS = r"""
arg = {}
io.read = function() return "" end
dofile("HeadlessWrapper.lua")
assert(newBuild, __mainObject__.promptMsg)

local function reset()
    newBuild()
    build.characterLevelAutoMode = false
    build.characterLevel = 90
end

local function recalculate()
    build.buildFlag = true
    runCallback("OnFrame")
    runCallback("OnFrame")
    return build.calcsTab.mainOutput
end

local function checkHcMechanics()
    local function fixture(base, names)
        reset()
        build.configTab.input.customMods = "+500 to Spirit"
        build.configTab:BuildModList()
        local weapon = new("Item"):Item("Rarity: Normal\n" .. base)
        build.itemsTab:AddItem(weapon, true)
        build.itemsTab.slots["Weapon 1"]:SetSelItemId(weapon.id)
        for _, name in ipairs(names) do build.skillsTab:PasteSocketGroup(name .. " 20/0  1") end
        recalculate()
    end
    local function config(key, value)
        build.configTab.input[key] = value
        build.configTab:BuildModList()
    end
    local function main(i, ss, j)
        local group = build.skillsTab.socketGroupList[i]
        local id = group.displaySkillList[j or 1].activeEffect.grantedEffect.id
        group.gemList[1].statSet = { [id] = ss or 1 }
        group.gemList[1].statSetCalcs = { [id] = ss or 1 }
        build.mainSocketGroup = i
        group.mainActiveSkill = j or 1
        local out = recalculate()
        assert(build.calcsTab.mainEnv.player.mainSkill.activeEffect.grantedEffect.id == id)
        return out
    end
    local function close(value, expected)
        assert(value and math.abs(value - expected) < 1e-6, tostring(value) .. " expected " .. expected)
    end

    fixture("Mortuary Sword", {"skillId:WeaponmasterBloodLossReservationPlayer Blood of the Arena", "Rending Dash", "Perforate"})
    local hit = main(3)
    assert(hit.PhysicalHitBloodLoss == 20 and hit.ConsumedBloodLossLifeLeech > 0 and hit.KilledBloodLossLifeLeech > 0)
    local dash = main(2)
    assert(dash.BloodLossConsumed == 100 and dash.BloodLossAsLifeLoss == 50 and dash.BloodLossRateLimit == 10)
    build.skillsTab.socketGroupList[1].enabled = false
    assert(main(3).PhysicalHitBloodLoss == 0)

    fixture("Crude Bow", {"skillId:HeraldOfChayulaPlayer Herald of Chayula", "Ice Shot", "Spark"})
    assert(not main(1).DecayOnHit and not main(3).DecayOnHit)
    local ice = main(2)
    assert(ice.DecayOnHit == 108 and (ice.DecayInflictedTotal or 0) == 0)
    local wrath = main(1, 1, 2)
    assert(wrath.Time == 0.5 and wrath.ManaCost == 0 and not wrath.DecayOnHit and wrath.TotalDPS == 0)
    assert(main(1, 2).AverageDamage == 0)
    config("decayConsumed", 500)
    local explosion = main(1, 2)
    close(explosion.AverageDamage, 570)
    assert(not explosion.DecayOnHit and main(2).DecayOnHit == 108)
    config("decayConsumed", 250)
    close(main(1, 2).AverageDamage, 285)
    fixture("Crude Bow", {"Ice Shot"})
    assert(not main(1).DecayOnHit)
    config("customMods", "Critical Hits inflict Impale")
    assert(main(1).ImpaleSourceWeight > 0)

    fixture("Crude Bow", {"skillId:BlazingVortexPlayer Blazing Vortex", "Tornado Shot"})
    local fire = main(1, 2)
    assert(fire.ProjectileCount == 7 and fire.VortexCopies == 7 and fire.VortexLimit == 8)
    assert(fire.VortexMaxHits == 3 and fire.VortexCooldown == 0.5)
    close(fire.VortexCopyDamageMultiplier, 0.87)
    local tornado = main(2, 2)
    assert(tornado.ProjectileCount == 3 and tornado.VortexCopies == 3 and tornado.VortexLimit == 1)
    assert(tornado.VortexMaxHits == 8 and not tornado.VortexCooldown)
    close(tornado.VortexCopyDamageMultiplier, 0.59)

    fixture("Glass Shank", {"Blade Vortex", "Blade Vortex 20/0  1\nDurability II"})
    config("customMods", "Critical Hits inflict Impale")
    local extraction = main(1)
    assert(not extraction.BladeHits and extraction.ImpaleSourceWeight == 0)
    for _, set in ipairs({2, 3}) do
        local blade = main(1, set)
        assert(blade.BladeHits == 8 and blade.BladeLimit == 50 and blade.BladeHitRate == 1.5)
        close(blade.BladeDurabilityCostNormal, 0.35)
        assert(blade.BladeDamagePerAdditionalImpale == 1 and blade.ImpaleSourceWeight == 0)
        assert(main(2, set).BladeHits == 11)
    end

    fixture("Glass Shank", {"Blade Vortex", "Blade Vortex 20/0  1\nExcision"})
    assert(main(1, 2).ImpaleExtractionsPerHit == 1 and main(1, 2).ImpaleLimit == 20)
    local excision = main(2, 2)
    assert(excision.ImpaleExtractionsPerHit == 2 and excision.ImpalesPerHit == 0)

    fixture("Glass Shank", {"Whirling Blades", "Spark", "skillId:HeraldOfChayulaPlayer Herald of Chayula"})
    config("decayConsumed", 3000)
    local spark = main(2).AverageDamage
    assert(main(1).PhysicalStoredCombinedAvg > 0)
    assert((main(3, 2).IgniteDPS or 0) == 0)
    config("customMods", "Chaos Incarnate")
    local converted = main(1)
    assert(converted.ChaosStoredCombinedAvg > 0 and converted.PhysicalStoredCombinedAvg == 0)
    assert(main(3, 2).IgniteDPS > 0)
    close(main(2).AverageDamage, spark)

    fixture("Wooden Club", {"Sunder", "Armour Breaker"})
    local before = main(2).AverageDamage
    config("conditionEnemySunderedArmour", true)
    close(main(2).AverageDamage, before)
    config("conditionEnemyArmourBroken", true)
    local after = main(2).AverageDamage
    config("conditionEnemySunderedArmour", false)
    close(after, main(2).AverageDamage * 150 / 125)
    config("conditionEnemySunderedArmour", true)
    config("multiplierArmourBreak", 5)
    local partial = main(2).AverageDamage
    config("conditionEnemySunderedArmour", false)
    close(main(2).AverageDamage, partial)

    fixture("Basket Trap", {"skillId:ReleaseDartsPlayer Dart Traps", "Cluster Trap"})
    assert(main(1).CombinedDPS == 0)
    config("hazardTriggersPerSecond", 0.6)
    local darts = main(1)
    close(darts.SkillTriggerRate, 0.6)
    close(darts.TotalDPS, darts.AverageDamage * 0.6)
    config("hazardTriggersPerSecond", 15)
    darts = main(1)
    close(darts.Speed, 1 / darts.EffectiveCooldown)
    config("hazardTriggersPerSecond", 0)
    assert(main(1).CombinedDPS == 0)
    local trap = main(2)
    assert(trap.ImpaleApplicationsPerHit == 3 and trap.ImpaleSourceWeight > 0)
    local bombs = main(2, 2)
    assert(bombs.ImpaleApplicationsPerHit == 1 and bombs.ProjectileCount == 15)
    close(bombs.TotalDPS, bombs.AverageDamage / bombs.Cooldown)
    fixture("Basket Trap", {"Freezing Trap", "Freezing Trap 20/0  1\nRearm II",
                            "Freezing Trap 20/0  1\nMultitrap"})
    local plain = main(1)
    local rearmed = main(2)
    assert(rearmed.HazardRearmChance == 35)
    close(rearmed.TotalDPS, plain.TotalDPS * 1.35)
    local batch = main(3)
    assert(batch.TrapBatchSize == 2 and batch.AverageDamage < plain.AverageDamage)
    close(batch.Speed, plain.Speed)
    config("customMods", "Hazards have 115% Surpassing Chance to Rearm")
    close(main(2).TotalDPS, plain.TotalDPS * 2.50)
    fixture("Mortuary Sword", {"Cyclone", "Perforate"})
    local off = new("Item"):Item("Rarity: Normal\nMortuary Sword")
    build.itemsTab:AddItem(off, true)
    build.itemsTab.slots["Weapon 2"]:SetSelItemId(off.id)
    for i = 1, 2 do
        local dual = main(i)
        assert(dual.OffHand)
        close(dual.TotalDPS, dual.AverageDamage * dual.Speed * 2)
    end
    print("HC mechanics checked")
end

checkHcMechanics()

local function checkTrap(id, out)
    assert(out.Cooldown and out.AverageDamage > 0, id)
    local rate = out.HitSpeed or out.Speed
    print(id, "cooldown", out.Cooldown, "hits/s", rate, "DPS", out.TotalDPS)
    assert(math.abs(rate * out.Cooldown - 1) < 1e-6, id .. " hit rate")
    assert(math.abs(out.TotalDPS - out.AverageDamage / out.Cooldown) < 1e-6, id .. " DPS")
end

reset()
local base = data.getItemBase("Basket Trap")
local item = new("Item"):Item("Rarity: Normal\n" .. base.name .. "\nImplicits: 1\n" .. base.implicit)
build.itemsTab:AddItem(item, true)
build.itemsTab.slots["Weapon 1"]:SetSelItemId(item.id)
recalculate()
for _, name in ipairs({"Fire", "Freezing", "Concussive", "Cluster", "Poison", "Null", "Electrocution"}) do
    build.skillsTab:PasteSocketGroup(name .. " Trap 20/0  1")
end
recalculate()
local hits, throws, clouds = 0, 0, 0
local freezingGroup, explosion, fragments, shrapnelId
for i, group in ipairs(build.skillsTab.socketGroupList) do
    for j, skill in ipairs(group.displaySkillList) do
        build.mainSocketGroup = i
        group.mainActiveSkill = j
        local out = recalculate()
        local id = skill.activeEffect.grantedEffect.id
        if id:match("TrapThrowPlayer$") then
            assert(out.TotalDPS == 0, id)
            throws = throws + 1
        elseif id == "PoisonTrapPlayer" then
            assert(out.HitSpeed == 2 and out.CombinedDPS > 0, id)
            clouds = clouds + 1
        elseif id == "IceFragmentsFreezingTrapPlayer" then
            fragments = j
            assert(out.TotalDPS == 0, "Ice Fragments require an Impale source")
        elseif id:match("TrapPlayer$") then
            checkTrap(id, out)
            hits = hits + 1
            if id == "FreezingTrapPlayer" then
                freezingGroup, explosion = i, j
            elseif id == "ShrapnelTrapPlayer" then
                shrapnelId = getImpaleSourceId(skill, build.calcsTab.mainEnv)
                local cooldown = out.Cooldown
                build.configTab.input.customMods = "100% increased Cooldown Recovery Rate"
                build.configTab:BuildModList()
                local faster = recalculate()
                assert(faster.Cooldown == cooldown / 2)
                checkTrap(id, faster)
                build.configTab.input.customMods = ""
                build.configTab:BuildModList()
                recalculate()
            end
        end
    end
end
assert(hits == 7 and throws == 8 and clouds == 1, "Missing trap effects")

assert(freezingGroup and explosion and fragments and shrapnelId)
build.mainSocketGroup = freezingGroup
local group = build.skillsTab.socketGroupList[freezingGroup]
group.includeInFullDPS = true
for _, percent in ipairs({100, 50, 0}) do
    build.configTab.input.impaleSource = shrapnelId
    build.configTab.input.impaleUptime = percent
    build.configTab:BuildModList()
    group.mainActiveSkill = explosion
    local primary = recalculate()
    assert(math.abs(primary.ImpalesPerHit - 2 * percent / 100) < 1e-6)
    group.mainActiveSkill = fragments
    local ice = recalculate()
    local expected = primary.Speed * primary.HitChance / 100 * percent / 100
    assert(math.abs(ice.SkillTriggerRate - expected) < 1e-6)
    assert((ice.TotalDPS > 0) == (percent > 0))
    assert(math.abs(ice.FullDPS - primary.TotalDPS - ice.TotalDPS) < 1e-6)
end

for _, case in ipairs({{8, 3}, {9, 4}, {16, 4}, {17, 5}, {20, 5}, {20, 10, "Raging Spirits"}}) do
    reset()
    build.configTab.input.customMods = "+500 to Spirit"
    build.configTab:BuildModList()
    local gem = (case[3] or "Ravenous Swarm") .. " " .. case[1] .. "/0  1"
    build.skillsTab:PasteSocketGroup(gem)
    build.skillsTab.socketGroupList[1].includeInFullDPS = true
    local out = recalculate()
    print(gem, "limit", out.ActiveMinionLimit)
    assert(out.ActiveMinionLimit == case[2], gem)
    if not case[3] then
        assert(out.Minion.PoisonChance == 100, gem)
        assert(math.abs(out.FullDPS - out.Minion.CombinedDPS) < 1e-6, "Single swarm DPS")
        build.skillsTab.socketGroupList[1].gemList[1].count = case[2]
        local pack = recalculate()
        assert(pack.SpiritUnreserved == out.SpiritUnreserved, "One swarm reservation")
        assert(math.abs(pack.FullDPS - out.FullDPS - (case[2] - 1) * out.Minion.TotalDPS) < 1e-6,
               "Extra swarms add hits while the best poison counts once")
    end
end

for _, case in ipairs({
    {"Wooden Club", "Perfect Strike", 0.35},
    {"Razor Quarterstaff", "Gathering Storm", 0.85},
    {"Crude Bow", "Ice Shot"},
    {"Crude Bow", "Snipe", 1.33},
}) do
    reset()
    local weapon = new("Item"):Item("Rarity: Normal\n" .. case[1])
    build.itemsTab:AddItem(weapon, true)
    build.itemsTab.slots["Weapon 1"]:SetSelItemId(weapon.id)
    build.skillsTab:PasteSocketGroup(case[2] .. " 20/0  1")
    local out = recalculate()
    assert(out.TotalDPS > 0, case[2])
    if case[3] then
        assert(math.abs(out.ChannelTime * out.Speed - case[3]) < 1e-6, case[2])
        assert(math.abs(out.HitSpeed * out.ChannelTime - 1) < 1e-6, case[2])
    else
        assert(not out.ChannelTime, case[2])
    end
end

function SNIPE_CASE()
    return require("dkjson").encode({xml = build:SaveDB("test"), dps = build.calcsTab.mainOutput.TotalDPS})
end

function ENGINE_INIT() return '{"ok":true}' end
"""


if __name__ == "__main__":
    print(f"Testing {POB_ROOT}", flush=True)
    with TemporaryDirectory() as directory, chdir(Path.cwd()):
        bridge = Path(directory) / "preview_checks.lua"
        bridge.write_text(CHECKS, encoding="utf-8")
        with closing(PoBWorker(bridge_path=bridge)) as native:
            snipe = native._call_json("SNIPE_CASE")
        with closing(PoBWorker()) as engine:
            result = engine.evaluate_xml(snipe["xml"])
            if not result.ok or not math.isclose(result.stats.total_dps, snipe["dps"]):
                raise AssertionError(result.error or f"Snipe DPS {result.stats.total_dps} != {snipe['dps']}")
    print("Preview checks passed.")
