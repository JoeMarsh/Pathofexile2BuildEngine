"""Verify native Preview triggers, Decay and detonation eligibility headlessly."""
from contextlib import chdir, closing
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from poe2_engine.pob_runtime import PoBWorker


CHECKS = r"""
arg = {}
io.read = function() return "" end
dofile("HeadlessWrapper.lua")
assert(newBuild, __mainObject__.promptMsg)

local function config(key, value)
    build.configTab.input[key] = value
    build.configTab:BuildModList()
end

local function fixture(base, groups)
    newBuild()
    build.characterLevelAutoMode = false
    build.characterLevel = 90
    local weapon = new("Item"):Item("Rarity: Normal\n" .. base)
    build.itemsTab:AddItem(weapon, true)
    build.itemsTab.slots["Weapon 1"]:SetSelItemId(weapon.id)
    for _, name in ipairs(groups) do build.skillsTab:PasteSocketGroup(name .. " 20/0  1") end
    config("customMods", "+500 to Spirit")
    build.buildFlag = true
    runCallback("OnFrame")
    runCallback("OnFrame")
end

local function main(index, part, effect)
    local group = build.skillsTab.socketGroupList[index]
    group.mainActiveSkill = effect or 1
    local id = group.displaySkillList[group.mainActiveSkill].activeEffect.grantedEffect.id
    group.gemList[1].statSet = { [id] = part or 1 }
    group.gemList[1].statSetCalcs = { [id] = part or 1 }
    build.mainSocketGroup = index
    build.buildFlag = true
    runCallback("OnFrame")
    runCallback("OnFrame")
    local skill = build.calcsTab.mainEnv.player.mainSkill
    assert(skill.activeEffect.grantedEffect.id == id and not skill.disableReason, id)
    return build.calcsTab.mainOutput, skill.skillCfg.skillCond
end

local function close(value, expected)
    assert(value and math.abs(value - expected) < 1e-6, tostring(value) .. " expected " .. expected)
end

local function detonation(group, expected)
    for part, eligible in ipairs(expected) do
        local _, conditions = main(group, part)
        assert((conditions.DetonatablePayload or false) == eligible,
            build.calcsTab.mainEnv.player.mainSkill.activeEffect.grantedEffect.id .. " part " .. part)
    end
end

fixture("Crude Bow", {"Gas Arrow", "skillId:HeraldOfChayulaPlayer Herald of Chayula", "Toxic Growth"})
detonation(1, {false, false, true})
detonation(3, {false, true})
assert(main(1, 1).DecayOnHit == 108)
assert(not main(1, 2).DecayOnHit)
assert(main(1, 3).DecayOnHit == 108)
close(main(2, 1, 2).Time, 0.5)
fixture("Wooden Club", {"Earthquake", "Frost Bomb", "Fireball"})
detonation(1, {false, true})
detonation(2, {true})
detonation(3, {false})

fixture("Basket Trap", {"skillId:ReleaseDartsPlayer Dart Traps", "Freezing Trap",
    "Freezing Trap 20/0  1\nRearm II", "Freezing Trap 20/0  1\nMultitrap 1/0  1\nRearm II",
    "Cluster Trap", "Poison Trap"})
detonation(5, {false, true})
detonation(6, {false, true})
for _, n in ipairs({0, 2, 9, 0}) do
    config("hazardTriggersPerSecond", n)
    local darts, conditions = main(1)
    assert(conditions.SkillIsTriggered)
    close(darts.Speed, math.min(n, 1 / darts.EffectiveCooldown))
    close(darts.SkillTriggerRate, darts.Speed)
    if n == 0 then assert(darts.CombinedDPS == 0 and darts.Time == 0) end
end

local source
for _, skill in ipairs(build.calcsTab.mainEnv.player.activeSkillList) do
    if skill.activeEffect.grantedEffect.id == "ShrapnelTrapPlayer" then
        source = getImpaleSourceId(skill, build.calcsTab.mainEnv)
    end
end
config("impaleSource", assert(source))
for _, mods in ipairs({"", "Hazards have 115% Surpassing Chance to Rearm", "2000% increased Cooldown Recovery Rate"}) do
    config("customMods", mods)
    for _, uptime in ipairs({0, 50, 100}) do
        config("impaleUptime", uptime)
        for i = 2, 4 do
            local trap = main(i)
            local throws = trap.MainHand.CastRate
            local traps = math.min(throws * (i == 4 and 2 or 1), 1 / trap.Cooldown)
            close(trap.Speed, traps)
            local expected = traps * (1 + trap.HazardRearmChance / 100) * trap.HitChance / 100 * uptime / 100
            local ice = main(i, 1, 2)
            close(ice.SkillTriggerRate, expected)
            close(ice.Speed, expected)
            if uptime == 0 then assert(ice.CombinedDPS == 0 and ice.Time == 0) end
        end
    end
end
function ENGINE_INIT() return '{"ok":true}' end
"""


if __name__ == "__main__":
    with TemporaryDirectory() as directory, chdir(Path.cwd()):
        bridge = Path(directory) / "trigger_checks.lua"
        bridge.write_text(CHECKS, encoding="utf-8")
        with closing(PoBWorker(bridge_path=bridge)):
            print("Preview trigger, Decay and detonation checks passed")
