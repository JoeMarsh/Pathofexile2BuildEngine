"""Verify live effect limits and fissure counts using Preview without engine overrides."""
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
local function check(gem, mods, weapon, field, expected)
    newBuild()
    build.itemsTab:CreateDisplayItemFromRaw("Rarity: NORMAL\n"..weapon)
    build.itemsTab:AddDisplayItem()
    runCallback("OnFrame")
    build.skillsTab:PasteSocketGroup(gem)
    runCallback("OnFrame")
    build.mainSocketGroup = #build.skillsTab.socketGroupList
    build.configTab.input.customMods = mods
    build.configTab:BuildModList()
    build.buildFlag = true
    runCallback("OnFrame")
    local output = build.calcsTab.mainOutput
    local skill = build.calcsTab.mainEnv.player.mainSkill
    local uses = skill.skillModList:Sum("BASE", skill.skillCfg, "AdditionalCooldownUses")
    print("LIMIT", gem, mods, field, output[field], "cooldown uses", uses)
    assert(output[field] == expected, gem .. " expected " .. expected .. ", observed " .. tostring(output[field]))
    assert(uses == (mods == "+1 Cooldown Use" and 1 or 0), "skill limit changed cooldown uses")
end
local mace, shield = "Spiked Club", "Splintered Tower Shield"
check("Earthquake 20/0 1", "", mace, "DetonationLimit", 4)
check("Earthquake 20/20 1", "Skills have +1 to Limit", mace, "DetonationLimit", 7)
check("Earthquake 20/0 1\nOverabundance I 1/0 1", "", mace, "DetonationLimit", 5)
check("Earthquake 20/0 1", "+1 Cooldown Use", mace, "DetonationLimit", 4)
check("Earthquake 20/0 1", "Fissure Skills have +1 to Limit", mace, "DetonationLimit", 4)
check("Shield Wall 20/0 1", "Skills have +1 to Limit", shield, "ShieldWallLimit", 3)
check("Shield Wall 20/0 1\nAhn's Citadel 1/0 1\nKaom's Madness 1/0 1", "", shield, "FissureCount", 4)
check("Forge Hammer 20/0 1", "", mace, "FissureCount", 5)
check("Blade Plunge 20/0 1", "", "Corroded Longsword", "FissureCount", 3)
check("Blade Plunge 20/20 1", "", "Corroded Longsword", "FissureCount", 4)
function ENGINE_INIT() return '{"ok":true}' end
"""


if __name__ == "__main__":
    with TemporaryDirectory() as directory, chdir(Path.cwd()):
        bridge = Path(directory) / "check.lua"
        bridge.write_text(CHECKS, encoding="utf-8")
        with closing(PoBWorker(bridge_path=bridge)):
            print("Effect limits and fissures passed.")
