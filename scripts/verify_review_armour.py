"""Verify Armour Break, refresh and sustained costs using Preview without engine overrides."""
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
local function test(g,mods,weapon,dual,index)
    newBuild()
    for i=1,dual and 2 or 1 do
    build.itemsTab:CreateDisplayItemFromRaw("Rarity: NORMAL\n"..(weapon or "Spiked Club"))
    build.itemsTab:AddDisplayItem()
    runCallback("OnFrame")
    end
    build.skillsTab:PasteSocketGroup(g)
    runCallback("OnFrame")
    build.mainSocketGroup = #build.skillsTab.socketGroupList
    if index then build.skillsTab.socketGroupList[build.mainSocketGroup].gemList[1].statSet=index end
    build.configTab.input.customMods = mods
    build.configTab.input.conditionEnemyArmourBroken = true
    build.configTab.input.conditionEnemySunderedArmour = true
    build.configTab:BuildModList()
    build.buildFlag = true
    runCallback("OnFrame")
    local out=build.calcsTab.mainOutput


    local e=build.calcsTab.mainEnv.enemy.modDB
    return out,e:Sum("INC",{flags=ModFlag.Hit},"PhysicalDamageTaken","DamageTaken"),e:Sum("INC",{flags=ModFlag.Dot},"PhysicalDamageTaken","DamageTaken"),e:Sum("INC",{flags=ModFlag.Hit},"FireDamageTaken","DamageTaken")
end

local function check(actual,expected)
    assert(math.abs(actual-expected)<1e-6,string.format("expected %g got %g",expected,actual))
end
for _,g in ipairs({"Armour Demolisher II","Uruk's Smelting"}) do
    local out=test("Armour Breaker 20/20 1\n"..g.." 1/0 1","")
    check(out.ArmourBreakPerHit,4918*1.7*1.2)
    check(out.ArmourBreakCritMax,4918*1.7*1.2)
end
local out=test("Armour Breaker 20/0 1","25% increased Armour Break Duration")
check(out.ArmourBreakDuration,18.75)
check(out.ArmourBreakPerHit,4918)
out=test("Leap Slam 20/0 1","")
assert(out.ConsumesArmourBreak and not out.RefreshesArmourBreak)
for _,g in ipairs({"Sunder 20/0 1","Armour Breaker 20/0 1\nMeginord's Pride 1/0 1"}) do
    local out,h,d,f=test(g,"50% increased effect of Fully Broken Armour\nFully Broken Armour you inflict increases all Damage taken from Hits instead")
    assert(not out.ConsumesArmourBreak and out.RefreshesArmourBreak)
    check(h,75)
    check(d,0)
    check(f,75)
end
local out,h,d,f=test("Sunder 20/0 1","Fully Broken Armour you inflict also increases Fire Damage taken from Hits")
check(h,50)
check(d,0)
check(f,50)
for i=1,2 do
    local out=test("High Velocity Rounds 20/0 1","","Makeshift Crossbow",false,{HighVelocityRoundsPlayer=i})
    assert(not out.ConsumesArmourBreak and out.RefreshesArmourBreak)
end
for i=1,3 do
    local out=test("Cyclone 20/0 1","50% increased Attack Speed","Shortsword",true,{CyclonePlayer=i})
    check(out.ManaPerSecondCost,2957/60*1.5)
end
out=test("Perfect Strike 20/0 1","50% increased Attack Speed\nBlood Magic")
check(out.LifePerSecondCost,2515/60*1.5)
check(out.ManaPerSecondCost,0)
out=test("Perfect Strike 20/0 1","50% increased Attack Speed\n20% reduced Mana Cost of Skills")
check(out.ManaPerSecondCost,2515/60*1.5*.8)
out=test("Perfect Strike 20/0 1","")
check(out.ManaPerSecondCost,2515/60)
function ENGINE_INIT() return '{"ok":true}' end
"""


if __name__ == "__main__":
    with TemporaryDirectory() as directory, chdir(Path.cwd()):
        bridge = Path(directory) / "check.lua"
        bridge.write_text(CHECKS, encoding="utf-8")
        with closing(PoBWorker(bridge_path=bridge)):
            print("15 armour and cost checks passed.")
