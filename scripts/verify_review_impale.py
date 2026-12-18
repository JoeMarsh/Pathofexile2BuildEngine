"""Verify conditional extraction, Blood Loss recovery and hazard timing in native Preview."""

import sys
from contextlib import chdir, closing
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from poe2_engine.pob_runtime import PoBWorker


CHECKS = r"""
arg = {}
io.read = function() return "" end
dofile("HeadlessWrapper.lua")
assert(newBuild, __mainObject__.promptMsg)

local function fixture(weapon, skill)
    newBuild()
    build.characterLevelAutoMode = false
    build.characterLevel = 90
    build.itemsTab:CreateDisplayItemFromRaw("New Item\n" .. weapon)
    build.itemsTab:AddDisplayItem()
    build.skillsTab:PasteSocketGroup(skill)
    build.mainSocketGroup = 1
end

local function evaluate(mods, flag)
    build.configTab.input.customMods = mods
    build.configTab:BuildModList()
    if flag then build.configTab.modList:NewMod(flag, "FLAG", true, "Test") end
    build.buildFlag = true
    runCallback("OnFrame")
    runCallback("OnFrame")
    return build.calcsTab.mainOutput
end

local function close(actual, expected)
    assert(actual and math.abs(actual - expected) < 1e-6,
        tostring(actual) .. " expected " .. tostring(expected))
end

fixture("Mortuary Sword", "Cyclone 20/0  1")
local spectral = "Impales inflicted are Spectral\n"
local crit = spectral .. "Critical Hits inflict Impale"
close(evaluate(spectral).ImpaleExtractionsPerHit, 1)
local mixed = evaluate(crit)
assert(mixed.ImpaleSourceWeight > 0 and mixed.ImpaleApplicationsPerHit == 1)
close(mixed.ImpaleExtractionsPerHit, 1 - mixed.CritChance / 100)
close(evaluate(crit .. "\nNever deal Critical Hits").ImpaleExtractionsPerHit, 1)
close(evaluate(spectral .. "5% chance to Impale Enemies on Hit").ImpaleExtractionsPerHit, 0)
close(evaluate(spectral .. "150% Surpassing Chance to Extract an additional Impale").ImpaleExtractionsPerHit, 2.5)

fixture("Mortuary Sword", "Rending Dash 20/0  1")
build.skillsTab:PasteSocketGroup("skillId:WeaponmasterBloodLossReservationPlayer Blood of the Arena 20/0  1")
local aura = "+500 to Spirit"
local base = evaluate(aura)
assert(base.ConsumedBloodLossLifeLeech > 0)
local blocked = "UnaffectedByNonInstantLifeLeech"
close(evaluate(aura, blocked).ConsumedBloodLossLifeLeech, 0)
local instant = evaluate(aura .. "\nLife Leech is instant", blocked)
close(instant.ConsumedBloodLossInstantLifeLeech, base.ConsumedBloodLossLifeLeech)
close(instant.ConsumedBloodLossLifeLeech, base.ConsumedBloodLossLifeLeech)
close(instant.KilledBloodLossLifeLeech, base.KilledBloodLossLifeLeech)

fixture("Basket Trap", "Fire Trap 20/0  1\nMultitrap 1/0  1")
local slow = evaluate("95% reduced Attack Speed")
close(slow.TrapBatchSize, 2)
local actionRate = slow.MainHand.CastRate
assert(actionRate < 1 / slow.Cooldown)
close(slow.Speed, math.min(2 * actionRate, 1 / slow.Cooldown))
close(evaluate("Hazards have 215% Surpassing Chance to Rearm").HazardRearmChance, 215)
close(evaluate("Hazards have 215% chance to rearm after they are triggered").HazardRearmChance, 100)
fixture("Heavy Trap", "Fire Trap 20/0  1\nDelayed Reaction 1/0  1")
local rearm = "Trap Rearm time is 4 seconds\nTraps have 100% Surpassing Chance to Rearm\n"
local tie = evaluate(rearm .. "100% increased Hazard Duration")
close(tie.HazardDuration, 4)
close(tie.HazardRearmChance, 0)
local valid = evaluate(rearm .. "101% increased Hazard Duration")
close(valid.HazardRearmChance, 100)
close(valid.TotalDPS, 2 * tie.TotalDPS)
function ENGINE_INIT() return '{"ok":true}' end
"""

if __name__ == "__main__":
    with TemporaryDirectory() as directory, chdir(Path.cwd()):
        bridge = Path(directory) / "checks.lua"
        bridge.write_text(CHECKS, encoding="utf-8")
        with closing(PoBWorker(bridge_path=bridge)):
            pass
    print("Conditional Impale, Blood Loss and hazard checks passed.")
