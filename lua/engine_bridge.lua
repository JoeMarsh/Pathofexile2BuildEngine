-- Headless Path of Building 2 Engine Bridge
-- Loaded inside PoB2's bundled lua51.dll (LuaJIT 2.1 with PoB syntax extensions)

arg = arg or {}
io.read = function() return "" end

-- PoB's LuaJIT build accepts a leading "#@ SimpleGraphic" directive line (Launch.lua,
-- HeadlessWrapper.lua); stock LuaJIT (used on Linux/macOS) rejects it. Blank out a
-- leading '#' line ourselves so the same sources load on every platform.
do
	local l_loadfile = loadfile
	function loadfile(path, ...)
		if path == nil then return l_loadfile(path, ...) end
		local f = io.open(path, "rb")
		if not f then return l_loadfile(path, ...) end
		local src = f:read("*a")
		f:close()
		if src:sub(1, 1) ~= "#" then return l_loadfile(path, ...) end
		return loadstring((src:gsub("^#[^\n]*", "", 1)), "@" .. path)
	end
	function dofile(path)
		local chunk, err = loadfile(path)
		if not chunk then error(err, 2) end
		return chunk()
	end
end

local dkjson = require("dkjson")
-- Milliseconds of one action of each captured monster (Spectre or tamed beast): the clip that its .act file names for the
-- animation of the skill, from the rig's .amd file, Steam build 27491293. "skill usual ms@monster ...". Where the client
-- names no animation, another action of the monster sets the skill off, so its longest action stands in as a floor. A 0
-- marks a spell that nothing with a known length sets off (the discharge of a charged beetle): no rate, so no pay.
local CAPTURED_ACTION_MS = [[
ABTTProcessionBannerDrain 1000
AzmeriFabricationDespair 1000
AzmeriFabricationEnfeeble 1000
AzmeriFabricationTemporalChains 1000
AzmeriPictBowRainOfSpores 1933
BlackStriderMassMortar 1333
BlackStriderWebProjectile 1333
BloodMageBloodTendrils 3000
BoneCultistZealotFirestorm 3000
BoneCultistZealotLightningstorm 2000
BurdenedWretchSlam 4800
BurdenedWretchSlamUnique 4800
CGEAbyssCocoon3FlameGeyser 1166
CGEArenaBeastBossSulpurGas 6766
CGEBloodPriestBoilingBlood 2266
CGEMudBurrowerVomit 5666
CGEQuillCrabCausticGround 1666
CGEQuillCrabFireGround 1666
CGESanctifiedMonstrosityPusGround 4400
CGESanctumBlackStriderWeb 3066
CGEStarFishSpitCausticGround 2133
CoffinWretchBabySoulrend1 1500
CultistBeastSunder 2333
DTTHellscapeStabbySkyStab 2666
DTTKaruiBloodFeverButcherLeap 2266
DTTMantisRatLeap 1266
DTTParasiteSwarmLeap 1617 1033@ParasiteMonsters/ParasiteMonster02
DTTParasiteSwarmLeapAttach 124
DeathKnightSlamEAA 2166
EDSAbyssMorayClanFlamethrower 1666
EDSGolemancerReapLeft 1800
EDSPyramidHandLightningLance 1500
EDSShellMonsterFlamethrower 3000
EDSShellMonsterPoisonSpray 3000
ExpeditionGroundLaser 2000
FarudinWarlockBugRend 1333
FungalArtilleryMortar 1333
GAArenaBeastBossBigSlam 1666
GAArenaBeastBossFissureDamage 6766
GAArenaBeastBossFissureExplosion 6766
GAArenaBeastBossPunchLeft 6766
GAArenaBeastBossPunchLeftEmpowered 6766
GAArenaBeastBossPunchRight 6766
GAArenaBeastBossPunchRightEmpowered 6766
GAArenaBeastBossShockwave 1666
GAArenaBeastLeapSlam 6766
GAArenaBeastLeapSlamEnraged 6766
GAArenaBeastLeapSlamEnragedKick 6766
GAArenaBeastSlam 1666
GAArenaBeastSlamEmpowered 6766
GABlackStriderWebMortarImpact 2333
GACenobiteBloaterSlam 4000
GADeathKnightOverheadslamforward 2505
GADrownedCrawlerSwipe 1170
GAExpeditionShakariMonsterSlam 2000
GAFigureheadSlamGhostFlame 4800
GAFirebreatherFireSlam 0
GAGoblinArenaBeastGroundSlash 6766
GAGoblinArenaBeastGroundSlashLightning 6766
GAGoblinArenaBeastHeadbutt 6766
GAGoblinArenaBeastHeadbuttEmpowered 6766
GAGullGoliathSlam 2333
GAHellscapeFleshLeapImpact 2250
GAHellscapePaleEliteSkyStab 2666
GAIcyQuadrillaBossRectSlam 5900
GAKaruiSpiritTurtleSlam 2433
GAKaruiTuataraTailSlam 1766
GAMantisRatDualStrike 1335
GAMediumBeetleChargedSunder 2000
GAMediumBeetleSunder 2000
GAMudBurrowerBloodProj 5666
GAMudBurrowerDivePush 5666
GAMudBurrowerGoopSmallImpact 5666
GAMudBurrowerHeadSlam 5666
GAMudBurrowerSpraySmallImpact 5666
GAMutewindWomanSpearStab1 1666
GAQuadrillaBossRectSlam 5900
GARathbreakerEnrageSlam 7000
GASaltGolemMelee 2400
GATwilightOfficerSmite 2166
GATwilightOrderSoldierChargeImpact 1755
GATwilightSoldierStab 1500
GATwoHeadedTitanSlam 3066
GATwoHeadedTitanStomp 2966
GPAPorcupineAntSpikeNova 1200
GPAPorcupineAntSpikeNovaSanctum 2266
GPSCaveDwellerSuperProjectileSanctum 2000
GPSPaleWalkerWave 2600
GSAbyssCarrionWingBeamImpact 2000
GSAbyssCocoon3BallSpitImpact 1666
GSAbyssCocoon3BallSpitSmallImpact 1666
GSAbyssPaleEliteBeam 2633
GSAbyssPaleEliteSnowBallImpact 4700
GSAbyssPitArtilleryMortarImpact 1333
GSAbyssPrimordialMonsterScreech 2000
GSArmourCasterVolatileExplode 3200
GSBeetleLightningNova 0
GSCaveDwellerSonicPulse 2266
GSCaveDwellerSuperProjectile 2266
GSCenobiteBloaterOnDeath 4666
GSDesertBatZap 1000
GSExcavatorOrbDonutExplosion 0
GSExcavatorOrbExplosion 0
GSExcavatorRaptorTriangleSlam 5000
GSExpeditionBoneCultistEggExplosion 3000
GSHellscapeDemonEliteBeamNuke 3500
GSHellscapePaleEliteBoltImpact 2633
GSHellscapePaleEliteOmegaBeam 2633
GSMercurialCasterBlast 2500
GSPlagueNymphLaser 2366
GSProwlingShadeIceBeam 3200
GSRaptorDefenderRailShot 3333
GSSerpentClanAcidSpit 2000 1666@MorayClanMonster/MorayClan
GSShrikeScreech 1866
GSStarFishSpitImpact 2133
GSTwilightOrderPlagueNymphLaser 2366
GSVaalConstructSkitterbotGrenadeExplode 1000 1800@LeagueIncursionNew/Constructs/VaalConstructSkitterbotIncursion
GSVaalZealotLightningBlast 1250
GSWarlockRaiseBugs 4000
GoreChargerCharge 1065
GraveyardGhostDashToTarget 933
GraveyardSpookyGhostExplode 2500
HellscapeDemonFodderFaceLaser 2400
HuhuGrubLarvaeMortar 1300
HyenaCentaurMeleeStab 1100
HyenaCentaurMeleeSwipe 1233
HyenaCentaurSpearThrow 2166
HyenaCentaurSpearThrowCliff 2166
JellyfishNettlerArc 2000
MAASBaronEndgameBasic 1083 1500@Baron/BaronWerewolfProwlerSummon
MAASExpedition2ShakariBasicMelee 1700
MAASExpedition2ShakariTailSwipe 2266
MASExtraAttackDistance20 1500 5866@TitanWalker/TitanWalker
MASExtraAttackDistance6 1200 2466@Anchorite/AnchoriteFlathead 1266@KaruiTuatara/KaruiTuatara_ 1233@Sanctified/Snake/SanctifiedSnake 1500@TwilightOrder/TwilightOrderExcavators/Cleaver/ExcavatorCleaver 2066@TwilightOrderStigmata/TwilightOrderStigmataAxe_ 1233@VaalHumanoids/VaalHumanoidSwordShield/VaalHumanoidSwordShield_
MASFireConvertAltArtFireArrow 1500
MASKelpDregCrossbow 1733
MASKelpDregCrossbowIce 1733
MASKelpDregCrossbowPhys 1733
MASStatueWretchPush 4800
MMAPorcupineAntSpikeball 1200
MMAPorcupineAntSpikeballSanctum 2266
MMSBaneSapling 1766
MMSBoneRabbleMortar 1866
MMSHellscapeDemonEliteTripleMortar 1500
MMSVaalGuardGrenade 1500
MMSVaalGuardOilTrap 1500
MPAMudBurrowerBloodProj 1500
MPAMudBurrowerGoopBigBall 1500
MPAMudBurrowerGoopSmallBall 1500
MPAMudBurrowerSprayProj 3500
MPAMudBurrowerVomitProj 3500
MPAVaalHumanoidCannon 1600
MPSAbyssCocoon3BallSpit 1466
MPSAbyssCocoon3BallSpitSmall 1166
MPSAbyssPaleEliteFireball 1500
MPSAbyssPaleEliteSnowBall 1633
MPSAbyssPaleWalker2Fireball 2433
MPSAbyssPitArtillery 1333
MPSArmourCasterBasic 1200
MPSAzmeriPictStaffProj 1933
MPSAzmeriPictStaffProj2 2333
MPSBloodMageBloodProjectile 2666
MPSBoneCultistNecromancerLightning 1500
MPSBoneCultistZealotFire 1333
MPSBoneCultistZealotLightning 1333
MPSBoneRabbleBurningArrow 2000
MPSBreachEliteBoneProjectile 1416
MPSBrineMaidenIceProjectile 1433
MPSChaosGodTriHeadLizardBasicProjectile 2000
MPSCrawGullSpit 1266
MPSElectricStingRayProjectile 1466
MPSExpeditionBoneCultistProjectiles 1333
MPSGoblinMinerRockThrow 1500
MPSGoblinShamanBasicProj 1100
MPSHellscapeDemonFodderProj 1333
MPSHellscapeFleshEliteBasicProj 1166
MPSHellscapePaleHammerhead 1266
MPSKaruiCasterProjectile 1500
MPSMercurialCasterEnrage 1333
MPSPlagueNymphRailGun 2366
MPSRaptorDefenderExplosiveShot 2866
MPSRedSkeletonCaster 1733
MPSSkeletonMancerBasicProj 1650
MPSSpearfisherSpearThrow 3166
MPSStarfishVomit 2133
MPSTwilightClericProjectile 1333
MPSTwilightOrderPlagueNymphRailGun 2366
MPSTwilightSorcerorFireball 1200
MPSVaalBloodPriestProj 2200
MPSVaalConstructCannon 1000
MPSVaalHumanoidCannonNapalmMiniBlob 1600
MPSVaalSunApparitionBasicProj 1500
MPWAzmeriPitifulFabricationSkullThrow 1500
MPWBlackStriderWebProjectile 2333
MPWBlackStriderWebProjectileSanctum 3066
MPWCleansedMonstrosityRailgun 4400
MPWDrudgeExplosiveGrenade 1733
MPWExpeditionArbalestProjectile 1500
MPWExpeditionArbalestSnipe 2000
MPWFarudinSpearThrow 3000
MPWGoblinSpearThrow 1400
MPWKelpDregPuncture 2666
MPWKelpDregPunctureIce 2666
MPWVaalSavageBlowDart 2000
MeleeAtAnimationSpeed 1500 1633@Anchorite/AnchoriteFlathead 1450@Anchorite/AnchoriteSpawn_ 1166@ArmadilloDemon/ArmadilloDemon 1966@AscendancyBatMonster/AscendancyBat 1083@Baron/BaronWerewolfSummon 1800@BloodBathers/BloodBatherDualWield/BloodBatherDualWield 1277@BloodChieftain/MonkeyChiefJungle 1133@BloodClan/BloodClanBird 833@BloodClan/BloodClanBirdFisherman 1000@BloodClan/BloodClanCaster 1000@BloodClan/BloodClanHarpooner 1133@BloodClan/BloodClanTrapper 1033@BloodClan/BloodClanVaulter 1133@BloodClan/BloodClanVillager 1200@BloodFeverKarui/BloodFeverBoar 4000@BloodFeverKarui/BloodFeverDrunk 1283@BloodFeverKarui/BloodFeverKarui1HAxe_ 1283@BloodFeverKarui/BloodFeverKarui1HMace 1766@BloodFeverKarui/BloodFeverKarui2HAxe 1433@BloodFeverKarui/BloodFeverMedicineWoman 1266@BloodMonsters/BloodCourtesan1 1200@BloodMonsters/BloodCretin1 2500@BogBodies/BogCorpseOneHandAxe 2500@BogBodies/BogCorpseUnarmed 1333@BoneCultists/BoneCultists_Savage/BoneCultists_Savage__ 1000@BoneStalker/TombStalker1 1266@BrainWorm/DuneLurker_ 1533@Breach/BreachFodderCorruptedEliteRanger 1100@Breach/BreachFodderCorruptedEliteToothy__ 1000@BrineMaiden/BrineMaiden 1000@Bugbot/BugbotRockyNoEmerge 1067@CarrionWing/CarrionWing_ 1716@CauldronCrone/CauldronCrone 1000@CaveDweller/CaveDweller 1000@CaveDweller/CaveDwellerSanctumTrial__ 4666@Cenobite/CenobiteBloater/CenobiteBloater 1000@Cenobite/CenobiteHighborn/CenobitePawn 1666@Cenobite/CenobiteLeash/CenobiteLeash 1600@Cenobite/CenobiteSlam/CenobiteSlam 1466@Cenobite/CenobiteStoneThrower/CenobiteStoneThrower 1466@Cenobite/CenobiteSwarmUgly/CenobiteSwarm 1716@ChaosGodGorilla/ChaosGodGorilla_ 1466@ChaosGodRangedFodder/ChaosGodRangedFodder_ 1300@ChaosGodTriHeadBat/ChaosGodTri-headBat_ 2000@ChaosGodTriceratops/ChaosGodTriceratops_ 1000@ChawMongrel/ChawMongrel 1000@ChawMongrel/ChawMongrelLeashBoss 1400@ConstrictorCorpse/ConstrictorCorpse 1400@ConstrictorCorpse/ConstrictorCorpseRanged_ 1000@CrabMonsters/CrabCoconut 1599@CrazedCannibalPicts/PictBigMale 1066@Crow/CrowCarrion 1166@DeliriumTangmazu/Minions/DeliriumMinionFury 666@DeliriumTangmazu/Minions/DeliriumMinionMalice 1333@DeliriumTangmazu/Minions/DeliriumMinionRage 1300@DemonSpiders/MeleeSpider 1066@DemonSpiders/SpiderSabre 333@DrownedCrew/DrownedCrewGhost 2500@DrownedCrew/DrownedCrewSword_ 2533@DrudgeMiners/DrudgeBedrockBlaster 1200@ElectricStingray/ElectricStingray_ 1600@ElephantRhino/ElephantRhino 1000@EtchedBeetles/LargeEtchedBeetleBossMinion 1167@EtchedBeetles/MediumEtchedBeetleArmouredDull 1167@EtchedBeetles/MediumEtchedBeetleArmouredTuskWide 1800@EtchedBeetles/MediumEtchedBeetleArmouredTuskWideSanctumTrial 833@EtchedBeetles/SmallEtchedBeetleArmoured 833@EtchedBeetles/SmallEtchedBeetleArmouredDull 1400@EtchedBeetles/SmallEtchedBeetleArmouredDullSanctumScorpionBoss 1166@FallenGods/FallenGodsCrawlerFoundry_ 1600@FallenGods/FallenHooksFoundry 1333@FallenKarui/FallenKaruiArcher_______ 1733@FallenKarui/FallenKaruiOneHandMace 1724@FallenKarui/FallenKaruiShieldAxe 1750@FallenKarui/FallenKaruiTwoHandAxe 1066@FaridunLizards/FaridunLizard_ 1066@FaridunLizards/FaridunLizard_Armoured_ 666@Frog/PaleFrog1 1366@FungusZombie/FungusZombieFungalmancer 1366@FungusZombie/FungusZombieMedium 1266@Ghouls/FarudinCrawler 1266@Ghouls/Ghoul 1000@Goblins/GoblinDrummer/GoblinDrummer 1066@Goblins/GoblinMiner/GoblinMinerMining 1000@Goblins/GoblinStiltsFighter/GoblinStiltsFighter 1167@Goblins/GoblinTusker/GoblinTusker 2000@GoldenOnes/GoldenOnesTwoHandSword 1065@GoreCharger/GoreCharger 1066@GullCarrion/GullCarrion 1833@GullGoliath/GullGoliath_ 1289@GullMen/GullMen 2000@Hags/TrenchHag 1466@HarpyMonster/GullHarpy 1200@HuhuGrub/HuhuGrubLarvaeRanged1Spectre 1000@HuhuGrub/HuhuGrubLarvaeSpectre 1000@HyenaMonster/HyenaMonster 1000@HyenaMonster/HyenaMonsterHighAggro 1200@KaruiBoar/ExplosivePig 866@KaruiTuatara/KaruiTuatara_ 3000@KaruiWarriorHorn/KaruiWarriorHorn_ 2500@Knight/DeathKnight1 2500@Knight/DeathKnightNecropolisElite 1200@LeagueAbyss/Blackblood/CretinSpectre 1333@LeagueAbyss/Blackblood/RumCarrierSpectre 1000@LeagueAbyss/Fodder/HuhuGrubLarvaeLargeAbyssSpectre 1583@LeagueAbyss/Fodder/PaleWalker1/KulemaksGripSpectre 1633@LeagueAbyss/Fodder/PaleWalker3/KulemaksClutchSpectre 1633@LeagueAbyss/Fodder/PaleWalker3/KulemaksClutch_Strongbox_ 1067@LeagueAbyss/Lightless/CarrionWingAbyssSpectre 1200@LeagueAbyss/Lightless/Cocoon3Spectre 1266@LeagueAbyss/Lightless/MorayClanCasterSpectre 1266@LeagueAbyss/Lightless/SerpentClanCasterAbyssSpectre 1133@LeagueAbyss/Pit/PrimordialMonster2LargeSpectre 1133@LeagueAbyss/Pit/PrimordialMonster2Spectre 1417@LeagueAbyss/Pit/PrimordialMonster3AbyssSpectre 1966@LeagueAncestral/StandaloneNgamahu/FirebreatherStandalone 1000@LeagueAncestral/StandaloneTasalio/TrawlerStandalone_ 1200@LeagueAncestral/StandaloneTawhoa/Boar/TawhoaBoarStandalone 1400@LeagueAncestral/StandaloneTawhoa/MedicineWoman/TawhoaMedicineWomanStandalone__ 1066@LeagueAncestral/StandaloneTawhoa/Tuatata/TawhoaTuataraStandalone 1333@LeagueDelirium/DeliriumMinion1 666@LeagueDelirium/DeliriumMinion4 1166@LeagueDelirium/DeliriumMinion5_ 1166@LeagueDelirium/DeliriumMinion6_ 2500@LeagueExpeditionNew/DeathKnight/ExpeditionDeathKnight 1200@LeagueExpeditionNew/Expedition2/AntFaction/AntCarrierExpedition 1416@LeagueExpeditionNew/Expedition2/AntFaction/HoneyAntExpedition 700@LeagueExpeditionNew/Expedition2/AntFaction/NettleAntExpedition 1333@LeagueExpeditionNew/Expedition2/ArachnidFaction/TumourSpiderExpedition 1100@LeagueExpeditionNew/Expedition2/CrustaceanFaction/AnglerFishParasiteExpedition 1050@LeagueExpeditionNew/Expedition2/Fodder/PlagueMorph2Expedition_ 2000@LeagueExpeditionNew/Expedition2/Fodder/PlagueMorph3Expedition 1083@LeagueExpeditionNew/Expedition2/Fodder/PlagueNymphExpedition 1100@LeagueExpeditionNew/Expedition2/Fodder/TumourStatueSnakeExpedition 1300@LeagueExpeditionNew/Expedition2/HumanoidFaction/GoldenOnesUnarmedExpedition_ 1233@LeagueExpeditionNew/Expedition2/HumanoidFaction/IceCasterExpedition 1900@LeagueExpeditionNew/Expedition2/HumanoidFaction/MassGoldSkeletonExpedition 1666@LeagueExpeditionNew/Expedition2/ParasiteFaction/MantaRayParasiteExpedition 1166@LeagueExpeditionNew/MercurialArmour/MercurialArmourAxeShield 1417@LeagueExpeditionNew/Zombies/ExpeditionBasicZombie 1366@LeagueExpeditionNew/Zombies/ExpeditionZombieLarge 2666@LeagueHellscape/FleshFaction/HellscapeFleshElite2_ 1166@LeagueHellscape/FleshFaction/HellscapeFleshFodder2_ 1066@LeagueHellscape/PaleFaction/HellscapePaleFodder3_ 1333@LeagueIncursionNew/CommanderNew/VaalGuardSpearIncursion 1333@LeagueIncursionNew/CommanderOld/UndeadVaalGuardSpearIncursion 1000@LeagueIncursionNew/Constructs/VaalConstructPyramidIncursion 1066@LeagueIncursionNew/Doctor/DoctorIncursionTier1_ 1716@LeagueIncursionNew/Smithy/ProcessionSwordShieldIncursion 1065@LeagueIncursionNew/Thaumaturge/GoreChargerExperiment 1000@LeagueIncursionNew/Thaumaturge/SpittingSnakeExperiment 1333@LeagueIncursionNew/Thaumaturge/VaalThaumaturgeSpear 1466@LeagueIncursionNew/ViperLegionnaire/ViperLegionnaireSwordIncursion 1000@LeagueRitual/DemonFaction/CaveDweller_ 1833@LeagueRitual/DemonFaction/DemonBurrower 1000@LeagueRitual/DemonFaction/DemonMonkey 800@LeagueRitual/DemonFaction/DemonRat 1233@LeagueRitual/DemonFaction/DemonRhoa 1417@LeagueRitual/DemonFaction/PrimordialMonster3_ 1366@LeagueRitual/DryadFaction/FungalZombie/DruidicFungusZombieTree 1600@LeagueRitual/DryadFaction/HooksMonster/HooksMonster 1333@LeagueRitual/DryadFaction/RootMonster/TwigMonsterCasterRitual2 1333@LeagueRitual/DryadFaction/RootMonster/TwigMonsterCasterRitual_ 1333@LeagueRitual/DryadFaction/RootMonster/TwigMonsterMeleeRitual_ 1800@LeagueRitual/DryadFaction/SplitMonster/SplitMonsterSpectre 1333@LiquidElementals/LiquidElementalBlood 1417@MaggotHusks/MaggotHusk 2766@ManOWar/ManoWar 1100@MantisRat/MantisRat 1583@Mercenary/Infected/InfectedMercenaryAxe__ 1000@MineBat/MineBatDesertCaveNoEmerge 1000@Monkeys/Bramble/BrambleMonkey1 1266@MorayClanMonster/MorayClan 1833@MudBurrower/BrambleBurrower 833@Mutewind/MutewindWomanJavelin 1333@NecromancerRemakeBook/SpinedNecromancer 700@NettleAnt/NettleAntSummoned 1266@PaleFishman/PaleFisherman 1583@PaleWalker/PaleWalkerMirage 1633@PaleWalker/PaleWalkerShield_ 1583@PaleWalker/PaleWalkerWave 1050@ParasiteMonsters/AngerfishParasite 1666@ParasiteMonsters/MantaRayParasite 1266@ParasiteMonsters/OctopusParasite 1617@ParasiteMonsters/ParasiteMonster01 1033@ParasiteMonsters/ParasiteMonster02 1617@ParasiteMonsters/TurtleParasite__ 1166@Parasites/FishParasite 1166@Parasites/PirateFishParasite 2133@Pirates/PirateBarrel 1833@Pirates/PirateBootyBlaster 3133@Pirates/PirateCannon 1166@PitifulFabrications/PitifulFabrication03_ 1083@PlagueNymph/PlagueNymphFoundry 1083@PlagueNymph/PlagueNymph_ 1083@PlagueNymph/TwilightOrderPlagueNymph 1000@PlagueSwarm/BloodDrone 1000@PlagueSwarm/PlagueSwarm 1000@PlagueSwarm/TwilightOrderPlagueSwarm 1000@PorcupineAnt/PorcupineAntLarge 2000@PorcupineAnt/PorcupineAntLargeSanctumTrial 1000@PorcupineAnt/PorcupineAntMedium 2000@PorcupineAnt/PorcupineAntMediumSanctumTrial 1000@PorcupineAnt/PorcupineAntSmall 1399@PrisonTorturerZombieMonster/ZombieTorturer 2500@Procession/ProcessionBow 1633@Procession/ProcessionDagger 1716@Procession/ProcessionSpear_ 1675@ProwlerLeviathan/ProwlerLeviathan 2000@Quadrilla/Quadrilla 1133@RabidFeralDogMonster/RabidDog 1133@RabidFeralDogMonster/RabidDogLargeFarmlandsNoName 2500@RamGiant/RamGiant 2500@RamGiant/RamGiantQuarry 800@RatMonster/RatMonster 800@RatMonster/RatMonsterPoison__ 800@RatMonster/RatMonsterPrison 1333@RumCarrier/PaleCrawler_ 1078@Sanctified/Floppy/SanctifiedFloppy 1700@Sanctified/Monstrosity/SanctifiedMonstrosity 1100@Sanctified/Snake/SanctifiedSnake 1033@Sanctified/Writhing/SanctifiedWrithing 1800@SandGolemancer/SandGolemancer 1000@SandLeaper02/DesertLeaper1_ 1333@SaplingMonster/TwigMonsterArchnemesis 2333@ScarecrowBeast/ScarecrowBeast 1149@Sentinels/TendrilSentinel1__ 1266@SerpentClanMonster/SerpentClan1 1266@SerpentClanMonster/SerpentClanCaster 1366@SerpentHusk/SerpentHusk__ 2249@SkeletalReaper/SkeletalReaper 1333@SkeletonProwler/SkeletonProwler_ 1333@SkeletonSnake 1333@SkeletonSnake/SandSkeletonSnake 1166@SnakeFlowerMan/BloomSerpent1 1633@SnakeHulk/SnakeHulk 2366@Spiker/Spiker3SanctumTrial__ 1042@Spiker/Spiker3_ 1000@SpittingSnake/SpittingSnake 1233@StonebackRhoa/BrambleRhoa 1233@StonebackRhoa/GoblinStonebackRhoa 1233@StonebackRhoa/StonebackRhoa 1166@SummonedPhantasm/DesertPhantasm 967@TentacleDemonFemale/TentacleWhipper 1166@TerracottaGuardians/TerracottaGuardianSceptre 1166@TerracottaGuardians/TerracottaGuardianSceptreAmbush__ 1750@TheCountsEliteGuardCorrupted/MeleeVariantB/CorruptedEliteBloater 1550@TheCountsEliteGuardCorrupted/VariantA/CorruptedEliteSpear_ 1100@TheCountsEliteGuardCorrupted/VariantB/CorruptedEliteToothy 2500@TheCountsGuardEliteCorruptedMageLessCorrupted/CorruptedEliteGuard 1700@TumourMonsters/Statue07/QimarMonstrositySpectre 1333@TwigMonsters/canopy/TwigMonster 1533@TwilightOrder/TwilightOrderExcavators/Cleaver/ExcavatorCleaver 1166@TwilightOrderSoldiers/TwilightOrderOfficer_ 1166@TwilightOrderSoldiers/TwilightOrderSoldier 1000@TwilightOrderSorceror/TwilightOrderSorcerer 1200@TwilightOrderStigmata/TwilightOrderStigmataAxe_ 1433@TwilightOrderStigmata/TwilightOrderStigmataMace_ 2666@TwoheadedTitan/TwoHeadedTitan_ 1266@VaalConstructs/Golem/VaalConstructGolem 2000@VaalConstructs/Golem/VaalConstructGolemAncient 1666@VaalConstructs/Sentinel/VaalConstructSentinelGoldenNoEmerge 1666@VaalConstructs/Sentinel/VaalConstructSentinelNoEmerge_ 1000@VaalHumanoids/VaalHumanoidShieldLegs/VallHumanoidShieldLegs 1100@VaalHumanoids/VaalHumanoidSwordShield/VaalHumanoidSwordShield_ 2249@VaalMonsters/Living/BloodPriests/VaalBloodPriestFemale 2249@VaalMonsters/Living/BloodPriests/VaalBloodPriestMale 1050@VaalMonsters/Living/Minions/VaalMonkeyMinion_ 500@VaalMonsters/Living/Minions/VaalSnakeMinion 1866@VaalMonsters/Living/VaalArchivistLiving 1950@VaalMonsters/Living/VaalAxeThrower_ 1917@VaalMonsters/Living/VaalGoliathLiving_ 1166@VaalMonsters/Living/VaalGuardMortarLiving 1066@VaalMonsters/Living/VaalShapeshifter_ 1066@VaalMonsters/Living/VaalStormcaller 1733@VaalMonsters/Zealots/VaalFlayedDaggersBloodUltimatium 1433@VaalMonsters/Zealots/VaalFlayedKnifestickBloodUltimatium 1433@VaalMonsters/Zealots/VaalFlayedKnifestickChaosUltimatium 1433@VaalMonsters/Zealots/VaalFlayedKnifestickColdUltimatium 1433@VaalMonsters/Zealots/VaalFlayedKnifestickFireUltimatium 1433@VaalMonsters/Zealots/VaalFlayedKnifestickLightning__Ultimatium 1250@VaalMonsters/Zealots/VaalFlayedSpearBloodUltimatium 1733@VaalMonsters/Zealots/VaalZealotDaggersBannerPatrolSpectre 1733@VaalMonsters/Zealots/VaalZealotDaggersBlood 1733@VaalMonsters/Zealots/VaalZealotDaggersChaos 1733@VaalMonsters/Zealots/VaalZealotDaggersCold_ 1733@VaalMonsters/Zealots/VaalZealotDaggersFire 1733@VaalMonsters/Zealots/VaalZealotDaggersLightning 1866@VaalSavage/CannibalTribeShaman 1000@VaalSavage/VaalSavageBeastMaster 1000@VaalSavage/VaalSavageBrute 1866@VaalSavage/VaalSavageShaman 1400@VaalSavage/VaalSavageStalker 1483@VaseMonster/VaseMonsterSpectre 1200@VultureRegurgitator/VultureRegurgitator_ 1516@VultureZombie/VultureDemonSpectre 733@WereCat/TigerChimeral 1125@Werewolves/WerewolfMoonClan1 1166@Werewolves/WerewolfPack1 1333@WingedCreature/WingedCreature 1266@WingedFiend/CrawGull 1266@WingedFiend/WingedFiend 866@Wolves/FungalWolf1_ 866@Wolves/RottenWolf1_ 866@Wolves/Wolf1 1966@ZombieTreasureHunters/IllFatedExplorer1 2500@Zombies/CourtGuardZombieAxe 2500@Zombies/Farmer/FarmerZombieMedium 2500@Zombies/Lumberjack/LumberingDrownedDryUnarmed 2500@Zombies/Lumberjack/LumberingDrownedUnarmed 2500@Zombies/Maraketh/MarakethZombie 2500@Zombies/UpperPrison/PrisonZombieUnarmed_
MeleeAtAnimationSpeed2 1166 1500@ChaosGodJaguar/ChaosGodJaguar_ 1167@PrisonTorturerZombieMonster/ZombieTorturer 3000@TitanWalker/TitanWalker 1866@VaalMonsters/Living/VaalGoliathLiving_
MeleeAtAnimationSpeedBoss 2000 1544@ChaosGodOwlBoss/ChaosGodOwlBossMinion 1544@ChaosGodOwlBoss/IcyOwlBossMinion1 1544@ChaosGodOwlBoss/IcyOwlBossMinion2 1433@GreatWhiteOne/GreatWhiteOneMinion1 1433@GreatWhiteOne/GreatWhiteOneMinion2 1633@HyenaMonster/RathbreakerBossMinion1 1633@HyenaMonster/RathbreakerBossMinion2 2266@LeagueIncursionNew/MiniBosses/SoulCoreQuadrillaBoss/SoulCoreQuadrillaMinion
MeleeAtAnimationSpeedBow 1583 1500@Skeletons/Basic/GraveSkeletonBowHusbandWife 1000@VaalMonsters/ViperLegionnaire/ViperLegionnaireBow_
MeleeAtAnimationSpeedCold 1250 1333@LeagueAncestral/StandaloneTasalio/RiptideStandalone
MeleeAtAnimationSpeedComboTEMP 1166 1350@BloodFeverKarui/BloodFeverHook 1416@BloodFeverKarui/BloodFeverSpear 1417@BloodMonsters/BloodCarrier1 3133@BoneCultists/BoneCultists_Beast/BoneCultistBeast 1367@Breach/BreachFodderDemonicSpikeThrower 1400@Breach/Monsters/FingerDemon/FingerDemon 1066@Breach/Monsters/HandSpider/HandSpider 1133@CageSkeleton/CageSkeleton_ 1333@CrazedCannibalPicts/PictFemaleDaggerDagger 1500@CrazedCannibalPicts/PictMaleAxe 1583@DemonSpiders/BlackStrider 2200@DemonSpiders/BlackStriderSanctumTrial 1000@FallenGods/FallenGodsStalkerFoundry_ 1016@Goblins/GoblinSpearman/GoblinSpearman 1599@Goblins/GoblinStabber 1599@Goblins/GoblinStabberNoSkull 1666@Goblins/GoblinStiltsFighter/GoblinStiltsFighter 1466@HarpyMonster/MagmaHarpy/MagmaHarpy 1466@HarpyMonster/RavenHarpyShrikeIsland 2333@IgguranRaider/BladeStalker 2333@IgguranRaider/BladeStalkerPale 2666@KaruiSpiritTortoise/SpiritTortoise_ 1833@LeagueExpeditionNew/Expedition2/Fodder/TumourStatue2Expedition 1266@LeagueExpeditionNew/Expedition2/ParasiteFaction/OctopusParasiteExpedition 1200@LeagueExpeditionNew/RatMonster/ExpeditionRat 683@LeagueHellscape/FleshFaction/HellscapeFleshFodder3_ 1050@LeagueIncursionNew/Thaumaturge/MonkeyExperiment 1833@LeagueIncursionNew/Transcended/VaalHumanoidBladeHandsIncursion 1266@LeagueIncursionNew/Transcended/VaalHumanoidStalkerIncursion 1050@Monkeys/MonkeyJungle 1000@Monkeys/MonkeyJungleTamed 1311@Mutewind/MutewindBoy 1333@Mutewind/MutewindMan2HSpear 1300@Mutewind/MutewindManDualSword 1500@Mutewind/MutewindManSpearShield_ 1641@Mutewind/MutewindWomanDualDaggerCorroded__ 1442@Mutewind/MutewindWomanDualSword 1333@Mutewind/MutewindWomanSpearCorrodedEliteSpectre_ 1333@Mutewind/MutewindWomanSpearCorroded__ 1500@Mutewind/MutewindWomanSpearShield 1000@PrisonStalker/UpperPrisonStalker 1466@Sanctified/Spider/SanctifiedSpider 1833@Sanctified/Tentacle/SanctifiedTentacle 967@ShellMonster/ShellMonster 967@ShellMonster/ShellMonsterPoison_ 1000@Stalker/Stalker 1149@Taniwha/RiverTaniwhaNoJank 1533@TheCountsEliteGuardCorrupted/Ranged/CorruptedEliteRanger_ 1333@Urchins/SlingUrchin1 1833@VaalHumanoids/VaalHumanoidBladeHands/VaalHumanoidBladeHands 1266@VaalHumanoids/VaalHumanoidStalker/VaalHumanoidStalker 1466@VaalMonsters/Living/VaalEagleKnightLiving 1750@VaalMonsters/Living/VaalOverseerLiving_ 1500@VaalMonsters/Machinarium/VaalGuards/UndeadGuardDaggers 1366@VaalMonsters/Machinarium/Wraith/ProwlingShade 766@VaalSavage/CannibalTribeDagger 1245@VaalSavage/CannibalTribeSpearMelee 2333@VaalSavage/CannibalTribeSpearThrower 1000@VaalSavage/VaalSavageBrute 766@VaalSavage/VaalSavageDagger_ 1500@VaalSavage/VaalSavageSpearMelee 799@VaalSavage/VaalSavageSpearThrower_
MeleeAtAnimationSpeedFire 1400 2378@Goblins/Beast/FireBeastBoss/FireBeastBossMinion2 1066@Goblins/GoblinMiner/GoblinMinerTorch 1750@LeagueAncestral/StandaloneNgamahu/BlackbarkDemolisherStandalone 1166@LeagueHellscape/DemonFaction/HellscapeDemonElite1_ 900@LeagueHellscape/DemonFaction/HellscapeDemonFodder3_ 1500@MarAcolyte/MarAcolyte 2333@UndeadMarakethPriest/UndeadMarakethPriest 1250@VaalMonsters/Zealots/VaalFlayedSpearFireUltimatium 2500@Zombies/Burned/BurnedLumberjackUnarmed
MeleeAtAnimationSpeedFireCombo35 1333
MeleeAtAnimationSpeedLightning 1333 1166@LeagueHellscape/FleshFaction/HellscapeFleshFodder4_ 7133@TwilightOrder/TwilightOrderExcavators/Maul/ExcavatorMaulSpectre 1250@VaalMonsters/Zealots/VaalFlayedSpearLightningUltimatium_ 1250@VaalMonsters/Zealots/VaalZealotSpearLightning
MeleeAtAnimationSpeedUnique 1466 1500@Bird2/MutantBird2Minion1 1500@Bird2/MutantBird2Minion2 1666@LeagueExpeditionNew/Expedition2/ParasiteFaction/ParasiteHostMonsterExpedition 1700@MarakethSanctumTrial/Boss/Shakari/ShakariDuoMinion 1700@MarakethSanctumTrial/Boss/Shakari/ShakariMinion1_ 1700@MarakethSanctumTrial/Boss/Shakari/ShakariMinion2 2266@Quadrilla/IcyQuadrillaBossMinion2 2266@Quadrilla/QuadrillaBossMinion1 2266@Quadrilla/QuadrillaBossMinion2
MeleeGiantStarfishTentacle1 2133
MeleeMudBurrowerBite 1500
MeleeMudBurrowerLeftCleave 2000
MeleeMudBurrowerRightCleave 2000
MudBurrowerGoopExplode 5666
MudBurrowerMaggotSummon 5666
MutewindBanditWomanLeap 1666
QuillCrabSpikeBurst 1995
QuillCrabSpikeBurstPoison 1995
QuillCrabSpikeBurstTropical 1995
QuillCrabSpikeShrapnel 1995
QuillCrabSpikeShrapnelPoison 1995
RisenArbalestBasicProjectile 1500
RisenArbalestRainOfArrows 2000
RisenArbalestSnipe 2000
SSMJellyfishNettlerMinions 2000
SerpentClanCurse 2433
SerpentClanTailWhip 2433
ShellMonsterDeathMortar 3000
ShellMonsterDeathMortarPoison 3000
ShellMonsterFirehose 3000
ShellMonsterSprayMortar 3000
ShellMonsterSprayMortarPoison 3000
SkelemancerSkelenado 3000
SpookyGhostLightningBounce 1500
SpookyWraithProjectileExplosionCold 2500
TBAbyssCarrionWingBeam 2000
TBBreachElitePaleLightningBoltSpammableLeft 1633
TBExcavatorSceptreErraticBeam 3111
TBHellscapePaleLightningBoltSpammableLeft 1633
TBVaalPyramidBeam 3000 1166@VaalConstructs/Pyramid/VaalConstructPyramidAncientActivated
TCExcavatorOrbCharge 1500
TCHellscapePaleElite2Charge 1000
TCRathbreakerDrivebyCharge 1300
TCTwilghtOrderSoldierCharge 1755
UrchinSlingProjectile 1733
VaalBloodPriestDetonateDead 2266
VaalBloodPriestExsanguinate 2200
VaalBloodPriestSoulrend 3466
VaalHumanoidShockRifle 4266
VaalZealotLightningSpark 1250
VaalZealotLightningSparkNova 1250
]]
local _initialized = false
local _BuildExportPoE2 = nil
local _currentJewelTemplate = nil
local _currentUniqueJewel = nil
local _currentUniqueJewelSocket = nil
local _autoJewelPool = {}
local _socketJewels, _socketJewelIds = {}, {}
local _autoUniqueJewelId = nil
local _pristineDefaultConfig = nil
-- Set while a search counts a paid explosion of Decay through Full DPS: the Decay each use consumes and the Decay per
-- hit which that amount assumes. A finished build is priced without it.
local _searchedPayoff = nil

-- Read calculated local item data without toggling any flask effect on in PoB.
local function equippedRecoveryFlasks(build, modDB, activeWs)
    local result = { equipped = true }
    local tab = build.itemsTab
    local out = build.calcsTab and build.calcsTab.mainOutput or {}
    local mainEnv = build.calcsTab and build.calcsTab.mainEnv
    -- Separate Alchemist's Boon's Aura FlaskChargesGenerated out of verified belt/passive regen
    -- so Official mode pays 0.0 from Alchemist's Boon and Experimental mode uses gem-scaled regen once.
    local boonInModDB = 0
    if modDB and modDB.Tabulate then
        for _, row in ipairs(modDB:Tabulate("BASE", nil, "FlaskChargesGenerated") or {}) do
            local m = row and row.mod
            if m and m.source == "Skill:AlchemistsBoonPlayer" and type(row.value) == "number" then
                boonInModDB = boonInModDB + row.value
            end
        end
    end
    local boonLegal = 0
    if boonInModDB > 0 and (tonumber(out.SpiritUnreserved) or 0) >= 0 then
        local dexVal = tonumber(out.Dex) or 0
        local boonGroupOk = false
        for _, grp in ipairs(build.skillsTab and build.skillsTab.socketGroupList or {}) do
            if grp.enabled ~= false and (not activeWs or grp["set" .. activeWs] ~= false) then
                for _, g in ipairs(grp.gemList or {}) do
                    if g.enabled ~= false and g.gemData and g.gemData.grantedEffectId == "AlchemistsBoonPlayer" then
                        local reqDex = tonumber(g.reqDex) or 0
                        if reqDex <= dexVal then
                            boonGroupOk = true
                            break
                        end
                    end
                end
                if boonGroupOk then break end
            end
        end
        if boonGroupOk then
            local skillDisabled = false
            for _, sk in ipairs(mainEnv and mainEnv.player and mainEnv.player.activeSkillList or {}) do
                local eff = sk and sk.activeEffect
                if eff and eff.grantedEffect and eff.grantedEffect.id == "AlchemistsBoonPlayer" then
                    if sk.disableReason then
                        skillDisabled = true
                    else
                        skillDisabled = false
                        break
                    end
                end
            end
            if not skillDisabled then
                boonLegal = boonInModDB
            end
        end
    end
    result.alchemistsBoonRegen = boonLegal
    -- Belts and passives. Each name also covers the matching life-only or mana-only stat.
    local function total(modType, name, kind)
        if not modDB then return 0 end
        return modDB:Sum(modType, nil, name, kind .. name) or 0
    end
    for index, kind in ipairs({"life", "mana"}) do
        local slot = tab and tab.slots and tab.slots["Flask " .. index]
        local item = slot and tab.items[slot.selItemId]
        local f = item and item.flaskData
        if f and f[kind .. "Total"] and f.chargesUsed > 0 then
            local prefix = kind == "life" and "Life" or "Mana"
            -- The same sum as the item tooltip: belts, passives and the recovery rate, which counts for the part over time.
            local function faster(name) return math.max(0.01, 1 + (modDB and modDB:Sum("INC", nil, name) or 0) / 100) end
            local lasting = 1 + total("INC", "FlaskDuration", prefix) / 100
            local base = f[kind .. "Base"] * (1 + (modDB and modDB:Sum("INC", nil, "Flask" .. prefix .. "Recovery") or 0) / 100)
                * (modDB and modDB:More(nil, "Flask" .. prefix .. "Recovery") or 1)
                * (1 + (modDB and modDB:Sum("INC", { actor = "player" }, "FlaskEffect") or 0) / 100)
            local instantly = math.min(1, ((f.instantPerc or 0) + total("BASE", "FlaskInstantRecovery", prefix)) / 100)
            local gradual = base * (1 - instantly) * lasting * (out[prefix .. "RecoveryRateMod"] or 1)
            result[kind] = {
                capacity = f.chargesMax,
                duration = f.duration * lasting / faster("FlaskRecoveryRate") / faster("Flask" .. prefix .. "RecoveryRate"),
                cost = math.max(1, math.floor(f.chargesUsed * (1 + total("INC", "FlaskChargesUsed", prefix) / 100))),
                regen = math.max(0, total("BASE", "FlaskChargesGenerated", prefix) - boonInModDB),
                alchemistsBoonRegen = boonLegal,
                amount = base * instantly + gradual, instant = base * instantly,
                gain = (1 + ((f.gainInc or 0) + total("INC", "FlaskChargesGained", prefix)) / 100) * (f.gainMod or 1),
                -- An ordinary flask stops when the resource is full.
                lasts = (f[kind .. "EffectNotRemoved"] or (modDB and modDB:Flag(nil, prefix .. "FlaskEffectNotRemoved"))) and true or false,
                base = item.base.name, unique = item.rarity == "UNIQUE"
            }
        end
    end
    return result
end

local function safeNum(v)
	if type(v) == "number" then
		if v ~= v or v == math.huge or v == -math.huge then
			return 0
		end
		return v
	end
	return 0
end

-- Bolts of a rain fall anywhere in its area, so a lone target only takes the share that lands near enough. Preview lets
-- every bolt hit. The largest ladder bosses have a radius of about half a metre. The numbers are the storms allowed.
local RAINS = { FirestormPlayer = 1, IcestormPlayer = 3, RainOfArrowsPlayer = 1 }
local RAIN_TARGET = 5
local allowRainBoltSpread = false
local allowCovenantBuff = false
local COVENANT_BUFF_SKILLS = {
	CovenantOfBeidatPlayer = true,
	CovenantOfGhorrPlayer = true,
	CovenantOfKtashPlayer = true,
}
local COVENANT_BUFF_NAMES = {
	["Covenant of Beidat"] = true,
	["Covenant of Ghorr"] = true,
	["Covenant of K'Tash"] = true,
}

local function rainStormLimit(geId)
	local base = RAINS[geId]
	if not base then return nil end
	if geId == "IcestormPlayer" and not allowRainBoltSpread then
		return 1
	end
	return base
end

local function spreadRain(activeSkill)
	local effect, skill = activeSkill.activeEffect, activeSkill.skillData
	local geId = effect and effect.grantedEffect and effect.grantedEffect.id
	local limit = geId and rainStormLimit(geId)
	if not (effect and limit and skill and skill.radius) then
		return
	end
	local r2 = skill.radiusSecondary
	-- Icestorm statSet 2 ("Improved Bolt") omits radiusSecondary & hitTimeOverride; inherit statSet 1 so it cannot bypass bolt spread!
	if geId == "IcestormPlayer" and (not r2 or not skill.hitTimeOverride) then
		r2 = r2 or 26
	end
	if not r2 then
		return
	end
	if not activeSkill.rainDelay then
		local baseDelay = skill.hitTimeOverride
		if geId == "IcestormPlayer" and (not baseDelay or baseDelay <= 0) then
			baseDelay = 0.15
		end
		activeSkill.rainDelay = baseDelay
		if not activeSkill.rainDelay then
			return
		end
		if geId == "RainOfArrowsPlayer" then
			-- Quality: "Arrows fall 1% faster". The game's panel shows the shorter interval. Preview does not read the stat.
			activeSkill.rainDelay = activeSkill.rainDelay / (1 + safeNum(effect.quality) / 100)
		end
	end
	local scale = math.sqrt(math.max(0.01, calcLib.mod(activeSkill.skillModList, activeSkill.skillCfg, "AreaOfEffect")))
	local rawImpact = math.min(skill.radius, r2)
	local rawStorm = math.max(skill.radius, r2)
	-- Fire-Infused Firestorm widens storm radius by +1.5 m (30 -> 45, 2.25x area); account for it when active.
	if geId == "FirestormPlayer" then
		local infused = (activeSkill.skillModList and activeSkill.skillModList:Flag(activeSkill.skillCfg, "Condition:FirestormFireInfused"))
			or (activeSkill.actor and activeSkill.actor.modDB and activeSkill.actor.modDB:Flag(nil, "Condition:FirestormFireInfused"))
		if infused and rawStorm < 45 then
			rawStorm = rawStorm + 15
		end
	end
	local impact = rawImpact * scale
	local storm = rawStorm * scale
	local delay = activeSkill.rainDelay / math.min(1, ((impact + RAIN_TARGET) / storm) ^ 2)
	delay = math.max(delay / limit, math.min(activeSkill.rainDelay, skill.maxHitRatePerEnemy or 0))
	-- CalcOffence reads the base list last.
	activeSkill.baseSkillModList:NewMod("SkillData", "LIST", { key = "hitTimeOverride", value = delay }, "Rain")
end

-- How long one use keeps falling, shared by the storms allowed at once. More uses than that add nothing.
local function stormSeconds(activeSkill, out)
	local geId = activeSkill and activeSkill.activeEffect and activeSkill.activeEffect.grantedEffect and activeSkill.activeEffect.grantedEffect.id
	local limit = activeSkill and activeSkill.rainDelay and geId and rainStormLimit(geId)
	if not limit then
		return 0
	end
	local arrows = geId == "RainOfArrowsPlayer"
	return (arrows and safeNum(out.ProjectileCount) * activeSkill.rainDelay or safeNum(out.Duration)) / limit
end

-- "Recasting this spell resets the duration for all active Embers", so they only launch once the player stops casting.
-- Then they leave 0.1 seconds apart, each stronger than the one before. The pause is shared out over the casts that give
-- the most damage per second. Preview lets every Ember launch at once and leaves out the bonus.
-- Covers EmberFusilladePlayer (incl. Spell Totem / Trigger invocations), Dusk Vigil, His Scattering Calamity,
-- ShardOfWinterPlayer, and ArohonguiBloodMoonPlayer so none can bypass the hover pause for 1.30x-1.64x free DPS.
local EMBER_HOVER_SKILLS = {
	EmberFusilladePlayer = { baseBonus = 0.05, qualBonus = 0.001, qualSets = { [1] = true, [2] = true } },
	UniqueDuskVigilTriggeredBlazingClusterPlayer = { baseBonus = 0.05, qualBonus = 0.0 },
	ScatteringCalamityPlayer = { baseBonus = 0.10, qualBonus = 0.001 },
	ShardOfWinterPlayer = { baseBonus = 0.0, qualBonus = 0.0 },
	ArohonguiBloodMoonPlayer = { baseBonus = 0.0, qualBonus = 0.0 },
}
local function holdEmbers(env, activeSkill)
	local effect = activeSkill.activeEffect
	local geId = effect and effect.grantedEffect and effect.grantedEffect.id
	local spec = geId and EMBER_HOVER_SKILLS[geId]
	local set = spec and effect.statSet and effect.statSet.statSet
	if not set then
		return
	end
	local mods, cfg = activeSkill.skillModList, activeSkill.skillCfg
	local limit = 10
	for i, stat in ipairs(set.stats or {}) do
		if stat == "blazing_cluster_maximum_number_of_projectiles_allowed" then
			limit = (set.levels[effect.level] or {})[i] or limit
		end
	end
	for _, cs in ipairs(set.constantStats or {}) do
		if cs[1] == "blazing_cluster_maximum_number_of_projectiles_allowed" and tonumber(cs[2]) then
			limit = tonumber(cs[2])
		end
	end
	local repeats = 1 + math.max(0, safeNum(mods:Sum("BASE", cfg, "RepeatCount")))
	local per = math.max(1, mods:Sum("BASE", cfg, "ProjectileCount") * mods:More(cfg, "ProjectileCount") * repeats)
	local ssIdx = tonumber(effect.statSet and effect.statSet.index) or 1
	local qRate = spec.qualBonus or 0
	if spec.qualSets and not spec.qualSets[ssIdx] then
		qRate = 0
	end
	local bonus = (spec.baseBonus or 0) + qRate * safeNum(effect.quality)
	local hold = calcSkillDuration(mods, cfg, activeSkill.skillData, env, env.enemyDB)
	local action = math.max(0.01, tonumber(env.player.output.ActionSpeedMod) or 1)
	local cast = (effect.grantedEffect.castTime or 1) / math.max(0.01, calcLib.mod(mods, cfg, "Speed")) / action
	local best, extra, more = 0, 0, 0
	for casts = 1, math.ceil(limit / per) do
		local embers = math.min(limit, casts * per)
		local wait = hold + (embers - 1) * 0.1
		local gain = bonus * (embers - 1) / 2
		local rate = embers * (1 + gain) / (casts * cast + wait)
		if rate > best then
			-- A cast over the limit adds no Ember.
			best, extra, more = rate, wait / casts, (1 + gain) * embers / (casts * per) - 1
		end
	end
	mods:ReplaceMod("TotalCastTime", "BASE", extra * action, "Embers")
	if more ~= 0 then
		mods:ReplaceMod("Damage", "MORE", more * 100, "Embers")
	end
end

-- Mean total of the strongest `limit` out of `attempts` applications. Each one inflicts with its chance, rolls every
-- damage type on its own and is critical as a whole. This is the integral of E[min(limit, number above x)] over x.
local function strongestAilments(spans, low, critMult, critChance, chanceHit, chanceCrit, attempts, limit)
	local big, keep, prod, fact = 0, {}, 1, 1
	for _, width in ipairs(spans) do
		big = math.max(big, width)
	end
	local high = low
	for _, width in ipairs(spans) do
		if width > 0.02 * big then
			table.insert(keep, width)
			prod, fact, high = prod * width, fact * #keep, high + width
		else
			low, high = low + width / 2, high + width / 2 -- too narrow to matter
		end
	end
	local n = #keep
	local function above(x)
		if x <= low then return 1 elseif x >= high or n == 0 then return 0 end
		local total = 0
		for set = 0, 2 ^ n - 1 do
			local rest, sign, bits = x - low, 1, set
			for i = 1, n do
				if bits % 2 == 1 then rest, sign = rest - keep[i], -sign end
				bits = math.floor(bits / 2)
			end
			if rest > 0 then total = total + sign * rest ^ n end
		end
		return 1 - total / fact / prod
	end
	local function counted(count, x)
		local s = (1 - critChance) * chanceHit * above(x) + critChance * chanceCrit * above(x / critMult)
		if s <= 0 then return 0 elseif s >= 1 then return math.min(limit, count) end
		local p, missing = (1 - s) ^ count, 0
		for j = 0, math.min(limit - 1, count) do
			missing = missing + (limit - j) * p
			p = p * (count - j) / (j + 1) * s / (1 - s)
		end
		return limit - missing
	end
	local top = critChance > 0 and high * critMult or high
	local function total(count)
		if count <= 0 then return 0 end
		local sum, steps = 0, 128
		local h = (top - low) / steps
		for i = 0, steps do
			sum = sum + counted(count, low + i * h) * ((i == 0 or i == steps) and 1 or i % 2 == 1 and 4 or 2)
		end
		return low * counted(count, 0) + sum * h / 3
	end
	local whole = math.floor(attempts)
	local rest = attempts - whole
	return total(whole) * (1 - rest) + (rest > 0 and total(whole + 1) * rest or 0)
end

-- Since official #2844 PoB names quarterstaves and each kind of shield as item types of their own.
-- The engine keeps the names it has always used: Staff (subtype Warstaff) and Shield.
function ENGINE_ITEM_TYPE(itemType)
	if itemType == "Quarterstaff" then return "Staff" end
	if itemType == "Buckler" or itemType == "Targe" or itemType == "Tower Shield" or itemType == "Crest Shield" then return "Shield" end
	return itemType
end

-- Preview raises the roll and the critical chance of the strongest Poisons, Bleeds and Ignites separately, as if the best
-- rolls were also the critical ones. Its file stays untouched: the corrected source is loaded in its place. A PoB2
-- whose text differs keeps its own estimate.
local AILMENT_BASE = "local baseVal = calcAilmentDamage(ailment, ailmentCritChance, hitAvg, critAvg) * ailmentPercentBase"
local AILMENT_EXACT = AILMENT_BASE .. [[ if not gasCloud and not necrotic and configStacks <= 0 and baseVal > 0 and ailmentStacks > 0 and output.HitChance > 0 and maxStacks < math.huge and hitMax > 0 then
	local spans = {}
	for _, damageType in ipairs(dmgTypeList) do
		local low, high = output[ailment .. damageType .. "Min"], output[ailment .. damageType .. "Max"]
		if low and high and high > low and canDoAilment(ailment, damageType, defaultDamageTypes) then
			table.insert(spans, high - low)
		end
	end
	local hit = output.HitChance / 100
	local sum = ENGINE_STRONGEST_AILMENTS(spans, hitMin, critMax > 0 and critMax / hitMax or 1, output.CritChance / 100,
		hit * output[ailment .. "ChanceOnHit"] / 100, hit * (critMax > 0 and output[ailment .. "ChanceOnCrit"] or 0) / 100,
		ailmentStacks / hit / ailmentChance, math.floor(maxStacks + 0.5))
	local exact = sum / math.min(ailmentStacks, maxStacks) * ailmentPercentBase
	globalOutput[ailment .. "TopRatio"] = exact / baseVal
	baseVal = exact
end]]
-- 1.0.0 notes: "all skills which create Molten Fissures now deal 70% less damage with Aftershocks". The client keeps that
-- on the part with the fissures. Preview has no mapping for the stat and pays every Aftershock like the first hit.
local AFTERSHOCK_FULL = "output.AftershockEffect = 1 + output.AftershockChance / 100"
local AFTERSHOCK_PAID = AFTERSHOCK_FULL .. [[ * skillModList:More(cfg, "AftershockDamage")]]
-- Preview reads the DPS multiplier of a skill without the hand. Extra strikes can belong to one hand (STRIKES_PER_USE).
local HAND_DPS = [[calcLib.mod(skillModList, skillCfg, "DPS") * output.AftershockEffect]]
local HAND_STRIKES = [[calcLib.mod(skillModList, skillCfg, "DPS") * skillModList:More(cfg, "StrikesPerUse") * output.AftershockEffect]]
-- Barrage empowers "your next" attack to repeat. Since #2985 Path of Building repeats every attack.
local BARRAGE_ALWAYS = [[skillModList:NewMod("DPS", "MORE", barrageRepeats * repeatDamage * 100, "Barrage Repeats")]]
local BARRAGE_SHARED = [[skillData.barrageRepeats = barrageRepeats * repeatDamage]]
-- "{0}% of Empowered Skill's attack time is added to this skill's cooldown, to a maximum of {1} seconds". Each cooldown pays
-- for one repeated attack, and casting Barrage takes the time of others. A player who would lose by it leaves it out.
local function barrageShare(env, skillData, useRate)
	local repeats = skillData.barrageRepeats
	if not repeats or not useRate or useRate <= 0 then return 1 end
	for _, skill in ipairs(env.player.activeSkillList) do
		if skill.activeEffect.grantedEffect.id == "BarragePlayer" and skill.skillData.barrageCooldown then
			local mods, cfg, level = skill.skillModList, skill.skillCfg, skill.activeEffect.grantedEffectLevel
			local cast = skill.activeEffect.grantedEffect.castTime / calcLib.mod(mods, cfg, "Speed")
			local cooldown = (level.cooldown or 2) + math.min(30, skill.skillData.barrageCooldown / 100 / useRate)
			cooldown = math.max(cooldown / calcLib.mod(mods, cfg, "CooldownRecovery"), cast + 1 / useRate)
			return 1 + math.max(0, (repeats / useRate - cast) / cooldown)
		end
	end
	return 1
end
local function exactAilments()
	local name = "Modules.CalcOffence"
	if package.preload[name] or package.loaded[name] then
		return
	end
	local file = io.open("Modules/CalcOffence.lua", "rb")
	local source = file and file:read("*a") or ""
	if file then
		file:close()
	end
	-- Each text must occur once. A PoB2 whose text differs keeps its own estimate.
	local function swap(old, new)
		local first, last = source:find(old, 1, true)
		if not first or source:find(old, last, true) then
			return false
		end
		source = source:sub(1, first - 1) .. new:gsub("%s*\n%s*", " ") .. source:sub(last + 1)
		return true
	end
	local ailments, aftershocks = swap(AILMENT_BASE, AILMENT_EXACT), swap(AFTERSHOCK_FULL, AFTERSHOCK_PAID)
	local strikes = swap(HAND_DPS, HAND_STRIKES)
	if strikes and swap(BARRAGE_ALWAYS, BARRAGE_SHARED) then
		swap(HAND_STRIKES, HAND_STRIKES .. " * ENGINE_BARRAGE_SHARE(env, skillData, globalOutput.Speed)")
	end
	if not ailments and not aftershocks and not strikes then
		return
	end
	local chunk = loadstring(source, "@Modules/CalcOffence.lua")
	if chunk then
		ENGINE_STRONGEST_AILMENTS = strongestAilments
		ENGINE_BARRAGE_SHARE = barrageShare
		package.preload[name] = chunk
	end
end

-- Preview keeps a curse on the boss for the whole fight. Cast by hand it is there for a share of the time (registry rule
-- manual_curse_boss_uptime, set by ENGINE_CURSE_BY_HAND). Lower Resistances raise the damage in a straight line, so the
-- curse at this share of its size gives the mean damage. A curse that is the attack itself stays whole.
local DAMAGE_CURSES = { Despair = true, Vulnerability = true, ["Elemental Weakness"] = true, Flammability = true,
	Conductivity = true, Hypothermia = true }
local curseShare = 1
local function isCastByHand(env, activeSkill)
	local types = activeSkill.skillTypes
	if curseShare >= 1 or not DAMAGE_CURSES[activeSkill.activeEffect.grantedEffect.name or ""] or types[SkillType.Aura]
		or types[SkillType.Triggered] or (env.configInput or {}).enemyIsBoss == "None" then return false end
	-- A curse of the other weapon set is the main skill of its own calculation, so ask for the group of the build.
	local main = build.skillsTab.socketGroupList[tonumber(build.mainSocketGroup) or 1]
	return not (main and activeSkill.socketGroup == main)
end

local allowDemonMagusSpells = false
local allowSpectreSpiritDiscount = false
local spectreSpiritCosts = {}
local allowManaTempest = false
local manaTempestOrigBaseMods = {}
local allowIceBiteBuff = false
local iceBiteOrigStatMap = {}
local allowOverwhelmingPresence = false
local overwhelmingPresenceOrigStatMap = {}
local allowKurgalsLeash = false
local allowGasCloudDetonation = false
local allowConditionalTriggeredParts = false
local condTrigBaseMods = {}
local allowRuzhanBrandLimit = false
local allowHollowFocusBell = false
local hollowFocusBellMod = nil

local COMMAND_ONLY_MINION_HOSTS = {
	SummonSandDjinnPlayer = true,
	SummonFireDjinnPlayer = true,
	SummonWaterDjinnPlayer = true,
	CorpseBeetlesPlayer = true,
}

local COMMAND_ONLY_MINION_SKILLS = {
	KnifeThrowSandDjinn = true,
	ExplosiveTeleportSandDjinn = true,
	HandSlamSandDjinn = true,
	LivingBombFireDjinn = true,
	FireRuneFireDjinn = true,
	MeteorFireDjinn = true,
	MassFusilladeFireDjinn = true,
	CorpseBeetleExplode = true,
}

-- Resolve real client Command Mana cost for Disciple of Varashta Command-only minions whose
-- persistent summon gem reports ManaCost = 0 in PoB2 (and whose 5 sibling Command skills are omitted
-- from PoB2 Preview Data/Skills/other.lua). Returns (perUseManaCost, perSecondManaCost).
local function djinnCommandManaCost(mainSkill)
	local ge = mainSkill and mainSkill.activeEffect and mainSkill.activeEffect.grantedEffect
	local geId = ge and ge.id
	if not (geId and COMMAND_ONLY_MINION_HOSTS[geId] and data and data.skills) then
		return 0, 0
	end
	local lvl = tonumber(mainSkill.activeEffect and mainSkill.activeEffect.level) or 20
	local cmdId = (geId == "SummonSandDjinnPlayer" and "CommandSandDjinnKnifeThrowPlayer")
		or (geId == "SummonFireDjinnPlayer" and "CommandFireDjinnLivingBombPlayer")
		or (geId == "CorpseBeetlesPlayer" and "CommandCorpseBeetleExplodePlayer")
		or nil
	local cmdGe = cmdId and data.skills[cmdId]
	local lvlData = cmdGe and cmdGe.levels and (cmdGe.levels[lvl] or cmdGe.levels[#cmdGe.levels] or cmdGe.levels[1])
	local baseMana = safeNum(lvlData and lvlData.cost and lvlData.cost.Mana)
	if baseMana <= 0 then
		baseMana = (geId == "SummonSandDjinnPlayer" and 37)
			or (geId == "SummonFireDjinnPlayer" and 29)
			or (geId == "CorpseBeetlesPlayer" and 78)
			or 0
	end
	if baseMana <= 0 then return 0, 0 end
	local manaMult = (calcLib and mainSkill.skillModList)
		and safeNum(calcLib.mod(mainSkill.skillModList, mainSkill.skillCfg, "ManaCost")) or 1
	if manaMult <= 0 then manaMult = 1 end
	local minSk = mainSkill.minion and mainSkill.minion.mainSkill
	local minId = minSk and minSk.activeEffect and minSk.activeEffect.grantedEffect and minSk.activeEffect.grantedEffect.id or ""
	if minId == "HandSlamSandDjinn" then
		-- Kelari's Judgement (`GE[339]`): channelled 39.52 Mana/s @ L20 (vs 37 Mana Brutality).
		return 0, baseMana * (39.52 / 37.0) * manaMult
	end
	local ratio = 1.0
	if minId == "ExplosiveTeleportSandDjinn" then
		ratio = 58.0 / 37.0
	elseif minId == "FireRuneFireDjinn" then
		ratio = 47.0 / 29.0
	elseif minId == "MeteorFireDjinn" then
		ratio = 68.0 / 29.0
	elseif minId == "MassFusilladeFireDjinn" then
		ratio = 41.0 / 29.0
	end
	return baseMana * ratio * manaMult, 0
end

-- Non-viable, suicidal, or prerequisite-gated Commands that a lone boss fight cannot sustain for Kurgal's Leash.
local KURGAL_BLOCKED_MINIONS = {
	["Skeletal Storm Mage"] = true,
	["Skeletal Arsonist"] = true,
	["Summon Infernal Hound"] = true,
	["Spiralling Conspiracy"] = true,
	["Navira, the Last Mirage"] = true,
	["Skeletal Reaver"] = true,
}

-- Parts that need something a lone boss does not supply. Nothing in the engine witnesses it, so they earn nothing.
--   Death Storm: "Lightning bolts strike all fallen Skeletons in the area". The army has to be dead for it.
--   Explosive Demise: "Detonate an allied Minion whose current Life is below a threshold". It spends the army.
--   Bonebreaker, second part: "Upon causing a Heavy Stun it will also create a Shockwave".
--   Shattering Roar: consumes Freeze on enemies/allies (SkillConsumesFreeze); guarded ahead of PoB2 level-table fix.
local UNSUPPLIED_MINION_SKILLS = {
	DeathStormSkeletonStormMageMinion = 0,
	DestructiveLinkSkeletonBombadierMinion = 0,
	BoneshatterBruteMinion = 2,
	ShatteringRoarSkeletalBruteMinion = 0,
}

local function isUnsuppliedMinionSkill(mGe, part)
	local which = mGe and UNSUPPLIED_MINION_SKILLS[mGe.id]
	return which == 0 or (which ~= nil and which == part)
end

local function applyManaTempestRule(on)
	if not (data and data.skills and modLib and modLib.createMod) then return end
	for _, sid in ipairs({ "ManaTempestPlayer", "EternalManaTempestPlayer", "DarkTempestPlayer" }) do
		local sk = data.skills[sid]
		local ss = sk and sk.statSets and sk.statSets[1]
		if ss then
			ss.statMap = ss.statMap or {}
			if manaTempestOrigBaseMods[sid] == nil then
				local copy = {}
				for i, m in ipairs(ss.baseMods or {}) do copy[i] = m end
				manaTempestOrigBaseMods[sid] = copy
			end
			if on then
				ss.statMap["non_skill_base_all_damage_%_to_gain_as_lightning_with_spells_from_buff"] = {
					modLib.createMod("DamageGainAsLightning", "BASE", nil, "", ModFlag.Spell, 0,
						{ type = "GlobalEffect", effectType = "Buff" }, { type = "StatThreshold", stat = "ManaCost", threshold = 1 }),
					div = 4 / 3,
				}
				local restored = {}
				for i, m in ipairs(manaTempestOrigBaseMods[sid]) do restored[i] = m end
				ss.baseMods = restored
			else
				ss.statMap["non_skill_base_all_damage_%_to_gain_as_lightning_with_spells_from_buff"] = {}
				local filtered = {}
				for _, m in ipairs(manaTempestOrigBaseMods[sid]) do
					if type(m) ~= "table" or m.name ~= "Empowered" then
						table.insert(filtered, m)
					end
				end
				ss.baseMods = filtered
			end
		end
	end
end

local function applyIceBiteRule(on)
	if not (data and data.skills) then return end
	for _, sid in ipairs({ "SupportIceBitePlayer", "SupportIceBitePlayerTwo" }) do
		local sk = data.skills[sid]
		local ss = sk and sk.statSets and sk.statSets[1]
		if ss and ss.statMap then
			local key = "support_ice_bite_buff_grant_%_added_cold_attack_damage"
			if iceBiteOrigStatMap[sid] == nil and ss.statMap[key] ~= nil then
				iceBiteOrigStatMap[sid] = ss.statMap[key]
			end
			if on then
				if iceBiteOrigStatMap[sid] ~= nil then
					ss.statMap[key] = iceBiteOrigStatMap[sid]
				end
			else
				ss.statMap[key] = {}
			end
		end
	end
end

local function applyOverwhelmingPresenceRule(on)
	if not (data and data.skillStatMap) then return end
	for _, key in ipairs({
		"skill_overwhelming_pressure_aura_enemy_ailment_threshold_+%_final",
		"skill_overwhelming_pressure_aura_enemy_stun_threshold_+%_final",
	}) do
		if overwhelmingPresenceOrigStatMap[key] == nil and data.skillStatMap[key] ~= nil then
			overwhelmingPresenceOrigStatMap[key] = data.skillStatMap[key]
		end
		if on then
			if overwhelmingPresenceOrigStatMap[key] ~= nil then
				data.skillStatMap[key] = overwhelmingPresenceOrigStatMap[key]
			end
		else
			data.skillStatMap[key] = {}
		end
	end
end

function ENGINE_CURSE_BY_HAND(share)
	curseShare = tonumber(share) or 1
	return '{"ok":true}'
end

function ENGINE_DEMON_MAGUS_SPELLS(on)
	allowDemonMagusSpells = (on == true or on == "true" or on == "1")
	wipeGlobalCache()
	return '{"ok":true}'
end

function ENGINE_MANA_TEMPEST(on)
	allowManaTempest = (on == true or on == "true" or on == "1")
	pcall(applyManaTempestRule, allowManaTempest)
	wipeGlobalCache()
	return '{"ok":true}'
end

function ENGINE_ICE_BITE(on)
	allowIceBiteBuff = (on == true or on == "true" or on == "1")
	pcall(applyIceBiteRule, allowIceBiteBuff)
	wipeGlobalCache()
	return '{"ok":true}'
end

function ENGINE_OVERWHELMING_PRESENCE(on)
	allowOverwhelmingPresence = (on == true or on == "true" or on == "1")
	pcall(applyOverwhelmingPresenceRule, allowOverwhelmingPresence)
	wipeGlobalCache()
	return '{"ok":true}'
end

function ENGINE_KURGALS_LEASH(on)
	allowKurgalsLeash = (on == true or on == "true" or on == "1")
	wipeGlobalCache()
	return '{"ok":true}'
end

function ENGINE_GAS_DETONATION(on)
	allowGasCloudDetonation = (on == true or on == "true" or on == "1")
	wipeGlobalCache()
	return '{"ok":true}'
end

local function applyConditionalTriggeredPartsRule(on)
	if not (data and data.skills and modLib and modLib.createMod) then return end
	-- 1) ShadowAssaultShadeStabPlayer (~79% of Shadow Assault DPS): block in Official mode until Shade survival is verified!
	local shadeGe = data.skills["ShadowAssaultShadeStabPlayer"]
	local shadeSet = shadeGe and shadeGe.statSets and shadeGe.statSets[1]
	if shadeSet then
		shadeSet.baseMods = shadeSet.baseMods or {}
		local existing = condTrigBaseMods["ShadowAssaultShadeStabPlayer"]
		if on then
			if existing then
				for i = #shadeSet.baseMods, 1, -1 do
					if shadeSet.baseMods[i] == existing then table.remove(shadeSet.baseMods, i) end
				end
				condTrigBaseMods["ShadowAssaultShadeStabPlayer"] = nil
			end
		elseif not existing then
			local m = modLib.createMod("DealNoDamage", "FLAG", true, "", 0, 0)
			table.insert(shadeSet.baseMods, m)
			condTrigBaseMods["ShadowAssaultShadeStabPlayer"] = m
		end
	end
	-- 2) IceFragmentsPlayer (Shred): unconditional DealNoDamage in Official mode; Frozen-gated in Experimental mode!
	local iceGe = data.skills["IceFragmentsPlayer"]
	local iceSet = iceGe and iceGe.statSets and iceGe.statSets[1]
	if iceSet then
		iceSet.baseMods = iceSet.baseMods or {}
		local existing = condTrigBaseMods["IceFragmentsPlayer"]
		if existing then
			for i = #iceSet.baseMods, 1, -1 do
				if iceSet.baseMods[i] == existing then table.remove(iceSet.baseMods, i) end
			end
			condTrigBaseMods["IceFragmentsPlayer"] = nil
		end
		local tag = on and { type = "ActorCondition", actor = "enemy", var = "Frozen", neg = true } or nil
		local m = modLib.createMod("DealNoDamage", "FLAG", true, "", 0, 0, tag)
		table.insert(iceSet.baseMods, m)
		condTrigBaseMods["IceFragmentsPlayer"] = m
	end
end

function ENGINE_CONDITIONAL_TRIGGERED_PARTS(on)
	allowConditionalTriggeredParts = (on == true or on == "true" or on == "1")
	pcall(applyConditionalTriggeredPartsRule, allowConditionalTriggeredParts)
	wipeGlobalCache()
	return '{"ok":true}'
end

function ENGINE_RAIN_BOLT_SPREAD(on)
	allowRainBoltSpread = (on == true or on == "true" or on == "1")
	wipeGlobalCache()
	return '{"ok":true}'
end

function ENGINE_COVENANT_BUFF(on)
	allowCovenantBuff = (on == true or on == "true" or on == "1")
	wipeGlobalCache()
	return '{"ok":true}'
end

local function applyHollowFocusBellRule(on)
	if not (data and data.skills and modLib and modLib.createMod) then return end
	local hfGe = data.skills["HollowFocusPlayer"]
	local hfSet = hfGe and hfGe.statSets and hfGe.statSets[2]
	if not hfSet then return end
	hfSet.baseMods = hfSet.baseMods or {}
	if on then
		if hollowFocusBellMod then
			for i = #hfSet.baseMods, 1, -1 do
				if hfSet.baseMods[i] == hollowFocusBellMod then table.remove(hfSet.baseMods, i) end
			end
			hollowFocusBellMod = nil
		end
	elseif not hollowFocusBellMod then
		local m = modLib.createMod("DealNoDamage", "FLAG", true, "", 0, 0)
		table.insert(hfSet.baseMods, m)
		hollowFocusBellMod = m
	end
end

function ENGINE_HOLLOW_FOCUS_BELL(on)
	allowHollowFocusBell = (on == true or on == "true" or on == "1")
	pcall(applyHollowFocusBellRule, allowHollowFocusBell)
	wipeGlobalCache()
	return '{"ok":true}'
end

function ENGINE_RUZHAN_BRAND_LIMIT(on)
	allowRuzhanBrandLimit = (on == true or on == "true" or on == "1")
	wipeGlobalCache()
	return '{"ok":true}'
end

function ENGINE_SPECTRE_SPIRIT_DISCOUNT(on)
	allowSpectreSpiritDiscount = (on == true or on == "true" or on == "1")
	if data and data.spectres then
		for monster, pair in pairs(spectreSpiritCosts) do
			local entry = data.spectres[monster]
			if entry then
				entry.spectreReservation = allowSpectreSpiritDiscount and pair[2] or pair[1]
			end
		end
	end
	wipeGlobalCache()
	return '{"ok":true}'
end

-- Preview assumes that the strongest of all overlapping Ignites burns. A compounding Ignite replaces the last one even
-- when it is weaker, so its average hit counts. A critical Ignite is priced as an ordinary one: the game text allows
-- critical Ignites here, but 82 filmed ones show none (registry rule incinerate_ground_and_compounding).
local function compoundIgnites()
	local loadModule = LoadModule
	function LoadModule(name, ...)
		if name ~= "Modules/Calcs" then
			return loadModule(name, ...)
		end
		local calcs = loadModule(name, ...)
		if calcs.compoundsIgnites then
			return calcs -- every new build gets the same table
		end
		calcs.compoundsIgnites = true
		-- Guard off-set Weapon-Set-2 persistent Spirit buffs (Elemental Conflux, Archmage, Trinity,
		-- Withering Presence, Berserk, Wind Dancer, Heralds, etc.): Preview CalcPerform.lua only
		-- suppresses off-set Aura+AppliesCurse (Blasphemy), leaking 0-Spirit persistent buffs onto Set 1!
		local origGetSkillBuffs = calcs.getSkillBuffs
		if origGetSkillBuffs then
			function calcs.getSkillBuffs(env, activeSkill, skillModList)
				local geId = activeSkill and activeSkill.activeEffect and activeSkill.activeEffect.grantedEffect and activeSkill.activeEffect.grantedEffect.id
				if geId and COVENANT_BUFF_SKILLS[geId] and not allowCovenantBuff then
					return { }
				end
				local types = activeSkill and activeSkill.skillTypes
				local grp = activeSkill and activeSkill.socketGroup
				if types and grp and env and env.weaponSet and grp["set" .. env.weaponSet] == false then
					if types[SkillType.HasReservation] or types[SkillType.Persistent] or types[SkillType.OngoingSkill] then
						return { }
					end
				end
				return origGetSkillBuffs(env, activeSkill, skillModList)
			end
		end
		-- Planned Fuse (`grenade_only_detonate_from_detonators`, Stats[22687]): grenades supported by Planned Fuse
		-- CANNOT detonate on timer and require a separate, armed, active-weapon-set, non-triggered, non-1-button Detonator!
		local origPerform = calcs.perform
		if origPerform then
			local PF_NEEDS_MORE = { ["detonate dead"] = true, ["detonate minion"] = true, ["detonate"] = true }
			function calcs.perform(env, ...)
				if env and env.player and env.player.modDB and env.player.modDB.conditions then
					local mainSk = env.player.mainSkill
					local mainGrp = mainSk and mainSk.socketGroup
					local isOneBtn = (mainGrp and mainGrp._oneButton == true) or false
					if not isOneBtn and env.build and env.build.skillsTab and env.build.skillsTab.socketGroupList then
						for _, gchk in ipairs(env.build.skillsTab.socketGroupList) do
							if gchk and gchk._oneButton == true then isOneBtn = true; break end
						end
					end
					local activeWs = env.weaponSet or 1
					local hasDet = false
					if not isOneBtn then
						for _, sk in ipairs(env.player.activeSkillList or {}) do
							local sg = sk.socketGroup
							local ge = sk.activeEffect and sk.activeEffect.grantedEffect
							local part = sk.activeEffect and sk.activeEffect.statSet
							local flags = (part and part.skillFlags) or sk.skillFlags or {}
							local skWs = sg and (sg.usingSkillSet or activeWs) or activeWs
							local wsOk = (skWs == activeWs)
							if sg and activeWs == 1 and sg.set1 == false then wsOk = false end
							if sg and activeWs == 2 and sg.set2 == false then wsOk = false end
							local isTrig = flags.triggered == true
								or (sk.skillTypes and sk.skillTypes[SkillType.Triggered] == true)
							if not isTrig and sg and sg.gemList then
								for _, gitem in ipairs(sg.gemList) do
									local gge = gitem.gemData and gitem.gemData.grantedEffect
									local gts = gge and gge.skillTypes
									if gitem.enabled ~= false and gts and (gts[SkillType.Meta] or gts[SkillType.HasReservation]) then
										isTrig = true
										break
									end
								end
							end
							local armed = not (ge and ge.weaponTypes) or flags.weapon1Attack or flags.weapon2Attack
							if ge and armed and wsOk and not isTrig and sg ~= mainGrp and not flags.disable
								and ge.skillTypes and ge.skillTypes[SkillType.Detonator]
								and not PF_NEEDS_MORE[string.lower(ge.name or "")]
								and not ge.skillTypes[SkillType.CreatesMinion] then
								hasDet = true
								break
							end
						end
					end
					env.player.modDB.conditions["HasGrenadeDetonator"] = hasDet
					-- Guard PoB2 `CalcPerform.lua:318` (`doDecay`) which sums `decayPerSecond` across EVERY skill
					-- in `activeSkillList` regardless of disabled/inactive weapon set or 1-button mode (closes
					-- +81.5% free WS2 / 1-button Essence Drain Decay leak onto Soul Extraction / Soulrend!).
					local decaySaved = {}
					for _, sk in ipairs(env.player.activeSkillList or {}) do
						if sk and sk ~= mainSk then
							local sg = sk.socketGroup
							local skFlags = sk.skillFlags or {}
							local skWs = sg and (sg.usingSkillSet or activeWs) or activeWs
							local wsBad = (skWs ~= activeWs)
								or (sg and activeWs == 1 and sg.set1 == false)
								or (sg and activeWs == 2 and sg.set2 == false)
							local disabledSk = (skFlags.disable == true) or (sk.disableReason ~= nil)
							local skTypes = sk.skillTypes or {}
							local isPassiveBuff = (SkillType and (
								skTypes[SkillType.HasReservation] or skTypes[SkillType.Persistent]
								or skTypes[SkillType.Aura] or skTypes[SkillType.Herald] or skTypes[SkillType.Triggered]
							)) or false
							local uncastOneBtn = isOneBtn and sg ~= mainGrp and not isPassiveBuff
							if disabledSk or wsBad or uncastOneBtn then
								local sd = sk.skillData
								local prevCache = sk.decaySkillDataCache
								local prevDps = sd and sd.decayPerSecond
								local prevGrant = sd and sd.grantDecayOnAttackHit
								if sd then
									sd.decayPerSecond = nil
									if disabledSk or wsBad then
										sd.grantDecayOnAttackHit = nil
									end
								end
								local ae = sk.activeEffect
								if ae then
									sk.decaySkillDataCache = { level = ae.level, quality = ae.quality, skillData = {} }
								end
								table.insert(decaySaved, {
									sk = sk, prevCache = prevCache, prevDps = prevDps, prevGrant = prevGrant,
									clearGrant = (disabledSk or wsBad),
								})
							end
						end
					end
					if #decaySaved > 0 then
						local okP, r1, r2, r3 = pcall(origPerform, env, ...)
						for _, rec in ipairs(decaySaved) do
							rec.sk.decaySkillDataCache = rec.prevCache
							if rec.sk.skillData then
								rec.sk.skillData.decayPerSecond = rec.prevDps
								if rec.clearGrant then
									rec.sk.skillData.grantDecayOnAttackHit = rec.prevGrant
								end
							end
						end
						if not okP then error(r1, 0) end
						return r1, r2, r3
					end
				end
				return origPerform(env, ...)
			end
		end
		-- Which skill fills the Energy of a triggered spell, and whether nothing does. Preview then shows the spell as if
		-- it were cast by hand, but a spell in an Energy gem cannot be.
		local triggers = calcs.triggers
		function calcs.triggers(env, actor)
			triggers(env, actor)
			local skill = actor.mainSkill
			if skill and skill.skillData then
				actor.output.TriggerSource = skill.skillData.triggerSourceUUID
				actor.output.NeverTriggered = skill.triggeredBy and skill.infoMessage2 == "DPS reported assuming Self-Cast" or nil
			end
		end
		-- 1.0.0 notes: the scaling meant for the base Physical Attack Damage of a Spectre or Tamed Beast "were instead
		-- applying to all of their damage". Fixed, Spells and flat added damage lose about 25% at gem level 10, 55% at 20
		-- and 70% at 30, which is the ratio of the ally and the monster damage table that Preview still pays on
		-- everything. Reading the ally table for the weapon leaves only the server's 25% on the rest.
		local buildMods = calcs.buildActiveSkillModList
		function calcs.buildActiveSkillModList(env, activeSkill)
			local name = activeSkill.activeEffect.grantedEffect.name or ""
			if not (name:match("^Spectre") or name:match("^Companion")) then
				buildMods(env, activeSkill)
				if not allowDemonMagusSpells then
					local ge = activeSkill.activeEffect and activeSkill.activeEffect.grantedEffect
					if ge and ge.id == "DemonMagusPlayer" then
						if activeSkill.skillData then
							activeSkill.skillData.minionCastsSocketedSpells = nil
						end
						activeSkill.skillFlags = activeSkill.skillFlags or {}
						activeSkill.skillFlags.disable = true
						activeSkill.disableReason = "Demon Magus socketed spells are unverified in Official mode"
					end
				end
				if isCastByHand(env, activeSkill) then
					activeSkill.skillModList:NewMod("CurseEffect", "MORE", (curseShare - 1) * 100, "Cast by hand")
				end
				return
			end
			local tables = env.data
			local monster = tables.monsterDamageTable
			tables.monsterDamageTable = tables.monsterAllyDamageTable
			local ok, err = pcall(buildMods, env, activeSkill)
			tables.monsterDamageTable = monster
			if not ok then error(err, 0) end
		end
		local createMinion = calcs.createMinionSkills
		if createMinion then
			function calcs.createMinionSkills(env, activeSkill)
				if not allowDemonMagusSpells and activeSkill then
					local ge = activeSkill.activeEffect and activeSkill.activeEffect.grantedEffect
					if ge and ge.id == "DemonMagusPlayer" then
						if activeSkill.skillData then
							activeSkill.skillData.minionCastsSocketedSpells = nil
						end
						if activeSkill.minion and activeSkill.minion.modDB then
							activeSkill.minion.modDB:NewMod("Damage", "MORE", -100, "DemonMagusGated")
						end
					end
				end
				return createMinion(env, activeSkill)
			end
		end
		local offence = calcs.offence
		function calcs.offence(env, actor, activeSkill)
			local mods, cfg = activeSkill.skillModList, activeSkill.skillCfg
			local effect = activeSkill.activeEffect
			spreadRain(activeSkill)
			holdEmbers(env, activeSkill)
			-- A part that poisons without a Hit (gas clouds, Poisonburst Arrow's burst) rolls no critical hit. The panel of
			-- Gas Arrow's cloud shows no critical section (registry rule poison_top_rolls).
			local part = effect and effect.statSet and effect.statSet.statSet
			if part and isValueInArray(part.stats or {}, "display_skill_poisons_without_hit") then
				mods:ReplaceMod("NeverCrit", "FLAG", true, "No Hit")
			end
			if not mods:Flag(cfg, "CompoundingIgnites") then
				-- Official `ruzhan_brand_limit` guard: never let Short Fuse / reduced DetonationTime shorten
				-- LivingBombFireDjinn below base 3.0s to gain unverified >1.0/s brand rate while keeping
				-- Long Fuse's conservative >3.0s slowdown intact.
				local ruzhanDetClamp = nil
				if not allowRuzhanBrandLimit and effect and effect.grantedEffect
					and effect.grantedEffect.id == "LivingBombFireDjinn" and calcLib
				then
					local baseDet = safeNum(mods:Sum("BASE", cfg, "DetonationTime"))
					if baseDet > 0 then
						local incDet, moreDet = calcLib.mods(mods, cfg, "DetonationTime")
						local effScale = (incDet or 1) * (moreDet or 1)
						if effScale > 0 and effScale < 0.9999 then
							ruzhanDetClamp = modLib.createMod("DetonationTime", "MORE", (1.0 / effScale - 1.0) * 100.0, "RuzhanBrandLimitOfficial")
							mods:AddMod(ruzhanDetClamp)
						end
					end
				end
				offence(env, actor, activeSkill)
				if ruzhanDetClamp and mods.mods and mods.mods["DetonationTime"] then
					local dlist = mods.mods["DetonationTime"]
					for ri = #dlist, 1, -1 do
						if dlist[ri] == ruzhanDetClamp then table.remove(dlist, ri); break end
					end
				end
				-- "Channelling ends after one group of Projectiles", so the ordinary barrage pays its cost for each group.
				-- The cost per second belongs to the Empowered one. A group takes 5.5 attack times (scoring.OIL_BARRAGE_USE).
				local set = effect and effect.statSet and effect.statSet.statSet
				if effect and effect.grantedEffect.id == "OilBarragePlayer" and not (set and (set.label or ""):find("Empowered")) then
					for _, resource in ipairs({ "Mana", "Life", "ES" }) do
						if safeNum(actor.output[resource .. "PerSecondCost"]) > 0 then
							actor.output[resource .. "PerSecondCost"] =
								safeNum(actor.output[resource .. "Cost"]) * safeNum(actor.output.Speed) / 5.5
						end
					end
				end
				return
			end
			local enemy = actor.enemy.modDB
			enemy:NewMod("Multiplier:IgniteStacks", "BASE", 1, "Compounding")
			local override = mods.Override
			function mods:Override(modCfg, name, ...)
				local critType = type(name) == "string" and name:match("^Ignite(%a+)CritDamage$")
				if critType then
					local out = actor.output
					return override(self, modCfg, "Ignite" .. critType .. "HitDamage")
						or (safeNum(out[critType .. "StoredHitMin"]) + safeNum(out[critType .. "StoredHitMax"])) / 2
				end
				return override(self, modCfg, name, ...)
			end
			offence(env, actor, activeSkill)
			mods.Override = nil -- back to the method of the class
			local list = enemy.mods["Multiplier:IgniteStacks"]
			table.remove(list)
			-- Flammability of one tick in percent. Damage that is not from a Hit gives 80% of it, and only ignites from 50%.
			local out = actor.output
			local hit = 0 -- every type that contributes, such as the Chaos Damage of Blackflame Covenant
			for _, damageType in ipairs({ "Physical", "Lightning", "Cold", "Fire", "Chaos" }) do
				hit = hit + (safeNum(out["Ignite" .. damageType .. "Min"]) + safeNum(out["Ignite" .. damageType .. "Max"])) / 2
			end
			local base = hit / math.max(1, safeNum(out.EnemyAilmentThreshold)) * data.gameConstants.IgniteChanceMultiplier
				+ mods:Sum("BASE", cfg, "EnemyIgniteChance", "AilmentChance") + enemy:Sum("BASE", nil, "SelfIgniteChance")
			out.FlammabilityPerTick = 0.8 * base
				* (1 + (mods:Sum("INC", cfg, "EnemyIgniteChance", "AilmentChance") + enemy:Sum("INC", nil, "SelfIgniteChance")) / 100)
				* mods:More(cfg, "EnemyIgniteChance", "AilmentChance") * enemy:More(nil, "SelfIgniteChance")
		end
		return calcs
	end
end

-- All Ignite, Poison and Bleeding of a skill, what its first use causes, and how long the largest lasts. Preview's DPS is
-- the strongest of many overlapping ones, which a monster that has just been hit does not have yet.
local function ailmentsOfOneUse(out)
	local total, first, largest, seconds, firstPoison = 0, 0, 0, 0, 0
	for _, name in ipairs({ "Ignite", "Poison", "Bleed" }) do
		local dps, lasts = safeNum(out[name .. "DPS"]), safeNum(out[name .. "Duration"])
		if dps > 0 and lasts > 0 then
			local one = math.min(dps, safeNum(out[name .. "UnmitigatedDamage"]) / lasts * (tonumber(out[name .. "EffMult"]) or 1))
			total, first = total + dps, first + one
			if name == "Poison" then
				firstPoison = one
			end
			if one > largest then
				largest, seconds = one, lasts
			end
		end
	end
	return total, first, seconds, firstPoison
end

-- Since patch 1.0 crossbow ammo skills "pay their costs on skill use (previously on reload)". Preview still bills one
-- cost for each clip. `Speed` counts bolts and includes the reload.
-- Hailstorm Rounds (`SkillType.Rain` / `active_skill_cannot_manually_reload`) fires its entire 50-bolt volley for ONE
-- Mana payment (163 Mana), so never multiply its cost by `EffectiveBoltCount` (~50x overcharge).
local function isSinglePaymentCrossbowVolley(skill)
	if not skill then return false end
	local ge = skill.activeEffect and skill.activeEffect.grantedEffect
	if ge and (ge.id == "HailstormRoundsPlayer" or ge.id == "HailstormRoundsAmmoPlayer") then
		return true
	end
	local st = skill.skillTypes
	if st and SkillType and st[SkillType.Rain] then
		return true
	end
	local ss = skill.activeEffect and skill.activeEffect.statSet
	if ss and ss.stats and isValueInArray(ss.stats, "active_skill_cannot_manually_reload") then
		return true
	end
	return false
end

local function costPerSecond(out, resource, skill)
	local rate = tonumber(out[resource .. "PerSecondCost"]) or 0
	if rate > 0 and out.EffectiveReloadTime and out.EffectiveBoltCount and out.TotalFiringTime
		and not isSinglePaymentCrossbowVolley(skill)
	then
		local clips = 1 / (out.TotalFiringTime + out.EffectiveReloadTime)
		rate = rate + (tonumber(out[resource .. "Cost"]) or 0) * ((tonumber(out.Speed) or 0) - clips)
	end
	return rate
end

-- Fresh Clip and Rapid Clip grow with the bolts reloaded in the last seconds. Preview takes a gun that never stops firing.
local function clipBonus(skill)
	local more, parts = 1, {}
	for _, entry in ipairs(skill and skill.skillModList and skill.skillModList:Tabulate("MORE", skill.skillCfg, "Damage") or {}) do
		for _, tag in ipairs(entry.mod) do
			if type(tag.var) == "string" and tag.var:match("^BoltsReloadedPast") then
				more = more * (1 + safeNum(entry.value) / 100)
				table.insert(parts, { tag.var:find("Four") and 4 or 8, safeNum(entry.mod.value) })
			end
		end
	end
	return { more - 1, parts }
end

-- An Offering skewers one Skeleton. Danse Macabre takes a second one.
local function offeringTargets(grp)
	local count = 1
	for i, gem in ipairs(grp.gemList or {}) do
		local ge = i > 1 and gem.enabled ~= false and gem.gemData and gem.gemData.grantedEffect
		for _, set in ipairs(ge and ge.statSets or {}) do
			if isValueInArray(set.stats or {}, "skill_offering_targets_an_additional_skeleton") then
				count = count + 1
			end
		end
	end
	return count
end

local function safeMaxHit(v)
	if type(v) == "number" then
		if v ~= v then return 0 end
		if v == math.huge then return 1e9 end
		if v == -math.huge then return 0 end
		return v
	end
	return 0
end

-- Uses per second of Snipe, Perfect Strike and Gathering Storm, where Speed is only the rate of the attack time. A skill
-- charged in stages has no such rate, because players release it early on weak monsters.
local function releasesPerSecond(skill, o)
	local set = skill and skill.activeEffect and skill.activeEffect.statSet
	local flags = set and set.skillFlags or skill and skill.skillFlags or { }
	local fixed = skill and skill.skillData and skill.skillData.channelPercentOfAttackTime
	return fixed and flags.channelRelease and safeNum(o.HitSpeed) or 0
end

-- The toads of Doedre's Undoing count only as the main skill, where the engine prices them. They would enter Full DPS
-- as a second effect of any curse that holds the support. So would the Doom Blasts of Imminent Doom.
local TOADS, DOOM, DOOM_IMPENDING = "ChaosFrogExplosionPlayer", "DoomBlastPlayerTwo", "DoomBlastPlayer"

-- Secondary (`socketGroup ~= mainGrp`) skills that must NEVER leak raw unbudgeted PoB2 DPS into FullDPS:
-- 1) Meta-triggered spells (Cast on Elemental Ailment / Cast on Critical / Spellslinger / NeverTriggered self-cast
--    fallbacks) — priced solely through registry-gated `energy_trigger.paid_stats` with full Mana/Life billing.
-- 2) Secondary charge-conditional totems (`Ancestral Warrior Totem`, `Spell Totem`) — priced solely through
--    `conditional_totem_placement_budget` (0.30 rate, pause, Ancestral Bond Spirit, count Mana scaling).
local function isBlockedSecondaryFullDpsSkill(sk, mainGrp)
	if not sk or not sk.socketGroup or sk.socketGroup == mainGrp then
		return false
	end
	if sk.triggeredBy ~= nil then
		return true
	end
	local st = sk.skillTypes
	if st and SkillType and st[SkillType.SummonsTotem] and st[SkillType.RequiresCharges] then
		return true
	end
	local ge = sk.activeEffect and sk.activeEffect.grantedEffect
	if ge and (ge.id == "AncestralWarriorTotemPlayer" or ge.id == "SpellTotemPlayer") then
		return true
	end
	-- Spell Totem and Ancestral Warrior Totem host another active skill (e.g. Fireball / Rolling Slam)
	-- inside their socketGroup, so check the group's gems too!
	for _, gm in ipairs(sk.socketGroup.gemList or {}) do
		if gm.enabled ~= false then
			local gge = gm.gemData and gm.gemData.grantedEffect
			if gge then
				if gge.id == "AncestralWarriorTotemPlayer" or gge.id == "SpellTotemPlayer" then
					return true
				end
				local gst = gge.skillTypes
				if gst and SkillType and gst[SkillType.SummonsTotem] and gst[SkillType.RequiresCharges] then
					return true
				end
			end
		end
	end
	return false
end

local function resolveChannelAdjustedDps(o, mainEnv, mainGrp)
	local totalDps = safeNum(o.TotalDPS)
	local totalDotDps = safeNum(o.TotalDotDPS)
	local combinedDps = safeNum(o.CombinedDPS)
	local fullDps = safeNum(o.FullDPS)
	if _searchedPayoff and fullDps > 0 then
		for _, skill in ipairs(o.SkillDPS or {}) do
			if skill.name == _searchedPayoff.name then
				local change = safeNum(o.DecayOnHit) / _searchedPayoff.hit - 1
				fullDps = fullDps + change * safeNum(skill.dps) * (tonumber(skill.count) or 1)
			end
		end
	end
	local blockedSecNames = nil
	if mainEnv and mainEnv.player and mainEnv.player.activeSkillList and mainGrp then
		local mainName = nil
		local mainSk = mainEnv.player.mainSkill
		if mainSk and mainSk.activeEffect and mainSk.activeEffect.grantedEffect then
			mainName = mainSk.activeEffect.grantedEffect.name
		end
		for _, sk in ipairs(mainEnv.player.activeSkillList) do
			if sk.socketGroup and sk.socketGroup.includeInFullDPS and isBlockedSecondaryFullDpsSkill(sk, mainGrp) then
				local ge = sk.activeEffect and sk.activeEffect.grantedEffect
				local nm = ge and ge.name
				if nm and nm ~= mainName then
					blockedSecNames = blockedSecNames or {}
					blockedSecNames[nm] = true
				end
			end
		end
	end
	for _, part in ipairs(o.SkillDPS or {}) do
		local isToadOrDoom = (data.skills[TOADS] and part.name == data.skills[TOADS].name)
			or (data.skills[DOOM] and part.name == data.skills[DOOM].name)
			or (data.skills[DOOM_IMPENDING] and part.name == data.skills[DOOM_IMPENDING].name)
		local isBlockedSec = blockedSecNames and blockedSecNames[part.name] == true
		if isToadOrDoom or isBlockedSec then
			fullDps = math.max(0, fullDps - safeNum(part.dps) * (part.count or 1))
		end
	end
	local chanTime = safeNum(o.ChannelTime)
	local spd = safeNum(o.Speed)
	-- CalcOffence already uses HitSpeed for skills such as Snipe. Only convert
	-- attack/cast rate to release rate if PoB did not supply a separate hit rate.
	if not o.HitSpeed and chanTime > 0 and spd > 0 and (chanTime * spd) > 1.25 then
		local ratio = 1.0 / (chanTime * spd)
		local oldHit = totalDps
		totalDps = totalDps * ratio
		local delta = oldHit - totalDps
		if combinedDps >= oldHit then
			combinedDps = math.max(totalDps + totalDotDps, combinedDps - delta)
		end
		if fullDps >= oldHit then
			fullDps = math.max(totalDps + totalDotDps, fullDps - delta)
		end
	end
	return totalDps, totalDotDps, combinedDps, fullDps
end

-- Work that only the desktop window reads. Preview's own files stay untouched. ENGINE_SKIP_SCREEN_WORK(false) restores
-- the original functions, so tests can compare every answer with and without these savings.
local _screenWork = nil
local _skipScreenWork = false
local _deferDependsDepth = 0
local _treeFastCache = nil

local function invalidateTreeFastCache()
	_treeFastCache = nil
end

local function specHasClusterJewelWork(spec)
	if not spec then return false end
	if (spec.subGraphs and next(spec.subGraphs)) or spec.jewel_data or (spec.allocSubgraphNodes and #spec.allocSubgraphNodes > 0) then
		return true
	end
	local tree = spec.tree
	if tree and tree.sockets and tree.nodes then
		if tree._engineHasExpansionJewels == nil then
			local found = false
			for nid in pairs(tree.sockets) do
				local nd = tree.nodes[nid]
				if nd and nd.expansionJewel then
					found = true
					break
				end
			end
			tree._engineHasExpansionJewels = found
		end
		return tree._engineHasExpansionJewels
	end
	return false
end

local function jewelHasTreeGraphEffect(item)
	local jd = item and item.jewelData
	if not jd then return false end
	return (jd.alternateClassStart ~= nil)
		or (jd.intuitiveLeapLike == true)
		or (jd.conqueredBy ~= nil)
		or (jd.fromNothingKeystone ~= nil)
		or (jd.fromNothingKeystones ~= nil)
		or (jd.jewelIncEffectFromClassStart ~= nil)
end

local function specHasSpecialJewels(spec)
	if not (spec and spec.jewels and spec.build and spec.build.itemsTab and spec.build.itemsTab.items) then
		return false
	end
	local items = spec.build.itemsTab.items
	for nodeId, itemId in pairs(spec.jewels) do
		if itemId and itemId > 0 and spec.allocNodes and spec.allocNodes[nodeId] then
			if jewelHasTreeGraphEffect(items[itemId]) then
				return true
			end
		end
	end
	return false
end

local function getTreeSwitchableIds(tree)
	if not tree then return {} end
	if not tree._engineSwitchableIds then
		local ids = {}
		for id, nd in pairs(tree.nodes or {}) do
			if nd and nd.isSwitchable then
				table.insert(ids, id)
			end
		end
		tree._engineSwitchableIds = ids
	end
	return tree._engineSwitchableIds
end

-- Fast O(|allocNodes|) connectivity check matching PassiveSpec:FindStartFromNode's allocMode rules.
-- Returns true iff every allocated node is connected to ClassStart / AscendClassStart (or isFreeAllocate).
local function allAllocNodesConnected(spec)
	local alloc = spec.allocNodes
	if not alloc then return true end
	local roots = {}
	local hasMode = {}
	local totalNeedCheck = 0
	for id, node in pairs(alloc) do
		if node.type == "ClassStart" or node.type == "AscendClassStart" then
			roots[#roots + 1] = node
		elseif not node.isFreeAllocate then
			totalNeedCheck = totalNeedCheck + 1
			local am = node.allocMode or 0
			if am > 0 then
				hasMode[am] = true
			end
		end
	end
	if totalNeedCheck == 0 then
		return true
	end
	-- BFS over allocMode == 0 nodes from ClassStart / AscendClassStart
	local reached0 = {}
	local q = {}
	local head, tail = 1, 0
	for i = 1, #roots do
		local r = roots[i]
		reached0[r.id] = true
		tail = tail + 1
		q[tail] = r
	end
	local reachedCount = 0
	while head <= tail do
		local cur = q[head]
		head = head + 1
		if cur.type ~= "Mastery" then
			local linked = cur.linked
			if linked then
				for i = 1, #linked do
					local other = linked[i]
					if other and other.alloc and (other.allocMode or 0) == 0 and not reached0[other.id] then
						reached0[other.id] = true
						if other.type ~= "ClassStart" and other.type ~= "AscendClassStart" and not other.isFreeAllocate then
							reachedCount = reachedCount + 1
						end
						tail = tail + 1
						q[tail] = other
					end
				end
			end
		end
	end
	-- For each active weapon-set allocMode > 0, BFS from reached mode-0 nodes through mode-0 or mode-ws nodes
	for ws in pairs(hasMode) do
		local reachedWs = {}
		local qWs = {}
		local hWs, tWs = 1, 0
		for id in pairs(reached0) do
			local nd = alloc[id]
			if nd then
				reachedWs[id] = true
				tWs = tWs + 1
				qWs[tWs] = nd
			end
		end
		while hWs <= tWs do
			local cur = qWs[hWs]
			hWs = hWs + 1
			if cur.type ~= "Mastery" then
				local linked = cur.linked
				if linked then
					for i = 1, #linked do
						local other = linked[i]
						if other and other.alloc and not reachedWs[other.id] then
							local om = other.allocMode or 0
							if om == 0 or om == ws then
								reachedWs[other.id] = true
								if om == ws and not other.isFreeAllocate then
									reachedCount = reachedCount + 1
								end
								tWs = tWs + 1
								qWs[tWs] = other
							end
						end
					end
				end
			end
		end
	end
	return reachedCount == totalNeedCheck
end

-- Headless fast-path for PassiveSpec:BuildAllDependsAndPaths.
-- Skips the 4x 5,459-node UI sweeps, ~360 DFS node.depends loops, and 5,459-node hover-path BFS
-- while keeping allocNodes, switchable nodes, hashOverrides, notable counters, timeLostJewelRadiusIncrease,
-- and orphan pruning 100% identical (automatically falling back to origRebuild for any special case or orphan).
local function fastBuildDependsAndPaths(self, origRebuild)
	self._engineDependsDirty = nil
	if (self.ignoredNodes and next(self.ignoredNodes))
		or (self.masterySelections and next(self.masterySelections))
		or (self.subGraphs and next(self.subGraphs))
		or (self.allocExtendedNodes and #self.allocExtendedNodes > 0)
		or self._engineHadSpecialJewels
		or specHasSpecialJewels(self)
	then
		self._engineHadSpecialJewels = specHasSpecialJewels(self)
		self._engineModifiedNodes = nil
		return origRebuild(self)
	end

	-- 1. Variant visibility check (PassiveSpec.lua:1652)
	for _, node in pairs(self.allocNodes) do
		if node.variantRequirement and (not node.variantRequirement.effectId or not self:IsNodeVariantVisible(node)) then
			self:DeallocSingleNode(node)
		end
	end

	-- 2. Check AlternateClassStart, AllocateFromNodeRadius, ascendancy ProcessStats, timeLostJewelRadiusIncrease
	if self.intuitiveLeapLikeNodes then
		wipeTable(self.intuitiveLeapLikeNodes)
	end
	self.timeLostJewelRadiusIncrease = 0
	for _, node in pairs(self.allocNodes) do
		if node.modList and (node.modList:HasMod("LIST", nil, "AlternateClassStart") or node.modList:HasMod("LIST", nil, "AllocateFromNodeRadius")) then
			self._engineModifiedNodes = nil
			return origRebuild(self)
		end
		if node.ascendancyName then
			self.tree:ProcessStats(node)
			if node.modList:HasMod("LIST", nil, "AllocateFromNodeRadius") then
				self._engineModifiedNodes = nil
				return origRebuild(self)
			end
			self.timeLostJewelRadiusIncrease = self.timeLostJewelRadiusIncrease + node.modList:Sum("INC", nil, "NonUniqueTimeLostJewelRadius")
		end
	end

	-- 3. Connectivity check: if ANY allocated node is orphaned, fall back to exact PoB2 orphan pruning
	if not allAllocNodesConnected(self) then
		self._engineModifiedNodes = nil
		return origRebuild(self)
	end

	-- 4. Restore previously replaced nodes and apply switchable nodes + hashOverrides (O(|modified|) instead of O(5459))
	local prevMod = self._engineModifiedNodes
	local nextMod = {}
	if prevMod then
		for id in pairs(prevMod) do
			local nd = self.nodes[id]
			local tnd = self.tree.nodes[id]
			if nd and tnd then
				self:ReplaceNode(nd, tnd)
			end
		end
	end
	self.switchableNodes = {}
	for _, id in ipairs(getTreeSwitchableIds(self.tree)) do
		local nd = self.nodes[id]
		local tnd = self.tree.nodes[id]
		if nd and tnd and tnd.options then
			local rep = tnd
			if tnd.options[self.curClassName] then
				rep = tnd.options[self.curClassName]
			elseif tnd.options[self.curAscendClassName] then
				rep = tnd.options[self.curAscendClassName]
			end
			self.switchableNodes[rep.id] = nd
			self:ReplaceNode(nd, rep)
			nextMod[id] = true
		end
	end
	if self.hashOverrides then
		local invalidOverrides = nil
		for id, overrideNode in pairs(self.hashOverrides) do
			local nd = self.nodes[id]
			if nd then
				if not nd.isAttribute or self:IsUnlockedAttributeForNodeId(id, overrideNode.dn) then
					self:ReplaceNode(nd, overrideNode)
					nextMod[id] = true
				else
					invalidOverrides = invalidOverrides or {}
					invalidOverrides[#invalidOverrides + 1] = id
				end
			end
		end
		if invalidOverrides then
			for _, id in ipairs(invalidOverrides) do
				self.hashOverrides[id] = nil
				local nd = self.nodes[id]
				local tnd = self.tree.nodes[id]
				if nd and tnd then
					self:ReplaceNode(nd, tnd)
				end
			end
		end
	end
	self._engineModifiedNodes = nextMod

	-- 5. Update allocated counters (PassiveSpec.lua:1978-2019)
	self.allocatedMasteryCount = 0
	self.allocatedNotableCount = 0
	self.allocatedSmithBodyArmourNodeCount = 0
	self.allocatedMasteryTypes = {}
	self.allocatedMasteryTypeCount = 0
	for _, node in pairs(self.allocNodes) do
		if node.type == "Notable" and node.alloc then
			self.allocatedNotableCount = self.allocatedNotableCount + 1
			if node.applyToArmour then
				self.allocatedSmithBodyArmourNodeCount = self.allocatedSmithBodyArmourNodeCount + 1
			end
		end
	end
end

-- Exact IEEE-754 bit-identical helpers mirroring Modules/Calcs.lua:152-200 & 525-580
local _FULL_DPS_HARVEST_FIELDS = { "TotalDPS", "BleedDPS", "IgniteDPS", "BurningGroundDPS", "PoisonDPS", "CausticGroundDPS", "ImpaleDPS", "DecayDPS", "TotalDot", "CullMultiplier" }
local function captureFullDPSFields(output)
	local captured = {}
	for i = 1, #_FULL_DPS_HARVEST_FIELDS do
		local f = _FULL_DPS_HARVEST_FIELDS[i]
		captured[f] = output[f]
	end
	if output.GasCloudPoison then
		captured.GasCloudPoisonDPS, captured.PoisonDPS = captured.PoisonDPS, nil
	elseif output.NecroticPoison then
		captured.NecroticPoisonDPS, captured.PoisonDPS = captured.PoisonDPS, nil
	end
	return captured
end

local function newFullDPSAccum()
	return {
		combinedDPS = 0,
		TotalDotDPS = 0,
		skills = {},
		poisonDPS = 0,
		gasCloudPoisonDPS = 0,
		necroticPoisonDPS = 0,
		causticGroundDPS = 0,
		impaleDPS = 0,
		igniteDPS = 0,
		burningGroundDPS = 0,
		bleedDPS = 0,
		decayDPS = 0,
		dotDPS = 0,
		cullingMulti = 0,
		sources = {},
	}
end

local function mergeActorOutputIntoFullDPS(fullDPS, out, name, count, trigger, skillPart, sourceName, dotScale)
	if out.TotalDPS and out.TotalDPS > 0 then
		table.insert(fullDPS.skills, { name = name, dps = out.TotalDPS, count = count, trigger = trigger, skillPart = skillPart })
		fullDPS.combinedDPS = fullDPS.combinedDPS + out.TotalDPS * count
	end
	local sources = fullDPS.sources
	local v = out.BleedDPS
	if v and v > fullDPS.bleedDPS then fullDPS.bleedDPS = v; sources.bleedDPS = sourceName end
	v = out.IgniteDPS
	if v and v > fullDPS.igniteDPS then fullDPS.igniteDPS = v; sources.igniteDPS = sourceName end
	v = out.BurningGroundDPS
	if v and v > fullDPS.burningGroundDPS then fullDPS.burningGroundDPS = v; sources.burningGroundDPS = sourceName end
	v = out.PoisonDPS
	if v and v > fullDPS.poisonDPS then fullDPS.poisonDPS = v; sources.poisonDPS = sourceName end
	v = out.GasCloudPoisonDPS
	if v and v > fullDPS.gasCloudPoisonDPS then fullDPS.gasCloudPoisonDPS = v; sources.gasCloudPoisonDPS = sourceName end
	v = out.NecroticPoisonDPS
	if v and v > 0 then fullDPS.necroticPoisonDPS = fullDPS.necroticPoisonDPS + v * count end
	v = out.CausticGroundDPS
	if v and v > fullDPS.causticGroundDPS then fullDPS.causticGroundDPS = v; sources.causticGroundDPS = sourceName end
	v = out.ImpaleDPS
	if v and v > 0 then fullDPS.impaleDPS = fullDPS.impaleDPS + v * count end
	v = out.DecayDPS
	if v and v > 0 then fullDPS.decayDPS = fullDPS.decayDPS + v end
	v = out.CullMultiplier
	if v and (out.TotalDPS or 0) > 0 and v > 1 and v > fullDPS.cullingMulti then
		fullDPS.cullingMulti = v
	end
	if out.TotalDot and out.TotalDot > 0 and dotScale then
		fullDPS.dotDPS = fullDPS.dotDPS + out.TotalDot * dotScale
	end
end

local function mergeSkillEnvIntoFullDPS(calcsMod, fullDPS, activeSkill, usedEnv, activeSkillCount)
	local skillName = calcsMod.getActiveSkillDisplayName(activeSkill)
	local dotCanStack = activeSkill.activeEffect.statSet.skillFlags.DotCanStack
	local minionOut
	if activeSkill.minion or usedEnv.minion then
		minionOut = captureFullDPSFields(usedEnv.minion.output)
		local minionNamePrefix = (activeSkill.minion and activeSkill.minion.minionData.name .. ": ") or (usedEnv.minion and usedEnv.minion.minionData.name .. ": ") or ""
		mergeActorOutputIntoFullDPS(fullDPS, minionOut, skillName, activeSkillCount, activeSkill.infoTrigger, minionNamePrefix .. activeSkill.skillPartName, skillName, 1)
		if activeSkill.activeEffect.grantedEffect.name == "Absolution" and usedEnv.modDB:Flag(false, "Condition:AbsolutionSkillDamageCountedOnce") then
			activeSkillCount = 1
			activeSkill.infoMessage2 = "Skill Damage"
		end
	end
	local playerOut = captureFullDPSFields(usedEnv.player.output)
	local minionContributed = minionOut and minionOut.TotalDPS and minionOut.TotalDPS > 0
	mergeActorOutputIntoFullDPS(fullDPS, playerOut, skillName, activeSkillCount, activeSkill.infoTrigger, minionContributed and activeSkill.infoMessage2 or activeSkill.skillPartName, skillName, dotCanStack and activeSkillCount or 1)
end

local function finalizeFullDPSAccum(fullDPS)
	local sources = fullDPS.sources
	fullDPS.TotalDotDPS = 0
	if fullDPS.bleedDPS > 0 then
		table.insert(fullDPS.skills, { name = "Best Bleed DPS", dps = fullDPS.bleedDPS, count = 1, source = sources.bleedDPS or "" })
		fullDPS.TotalDotDPS = fullDPS.TotalDotDPS + fullDPS.bleedDPS
	end
	if fullDPS.igniteDPS > 0 then
		table.insert(fullDPS.skills, { name = "Best Ignite DPS", dps = fullDPS.igniteDPS, count = 1, source = sources.igniteDPS or "" })
		fullDPS.TotalDotDPS = fullDPS.TotalDotDPS + fullDPS.igniteDPS
	end
	if fullDPS.burningGroundDPS > 0 then
		table.insert(fullDPS.skills, { name = "Best Burning Ground DPS", dps = fullDPS.burningGroundDPS, count = 1, source = sources.burningGroundDPS or "" })
		fullDPS.TotalDotDPS = fullDPS.TotalDotDPS + fullDPS.burningGroundDPS
	end
	if fullDPS.poisonDPS > 0 then
		table.insert(fullDPS.skills, { name = "Best Poison DPS", dps = fullDPS.poisonDPS, count = 1, source = sources.poisonDPS or "" })
		fullDPS.TotalDotDPS = fullDPS.TotalDotDPS + fullDPS.poisonDPS
	end
	if fullDPS.gasCloudPoisonDPS > 0 then
		table.insert(fullDPS.skills, { name = "Best Gas Cloud DPS", dps = fullDPS.gasCloudPoisonDPS, count = 1, source = sources.gasCloudPoisonDPS })
		fullDPS.TotalDotDPS = fullDPS.TotalDotDPS + fullDPS.gasCloudPoisonDPS
	end
	if fullDPS.necroticPoisonDPS > 0 then
		table.insert(fullDPS.skills, { name = "Necrotic Poison DPS", dps = fullDPS.necroticPoisonDPS, count = 1 })
		fullDPS.TotalDotDPS = fullDPS.TotalDotDPS + fullDPS.necroticPoisonDPS
	end
	if fullDPS.causticGroundDPS > 0 then
		table.insert(fullDPS.skills, { name = "Best Caustic Ground DPS", dps = fullDPS.causticGroundDPS, count = 1, source = sources.causticGroundDPS or "" })
		fullDPS.TotalDotDPS = fullDPS.TotalDotDPS + fullDPS.causticGroundDPS
	end
	if fullDPS.impaleDPS > 0 then
		table.insert(fullDPS.skills, { name = "Full Impale DPS", dps = fullDPS.impaleDPS, count = 1 })
		fullDPS.combinedDPS = fullDPS.combinedDPS + fullDPS.impaleDPS
	end
	if fullDPS.decayDPS > 0 then
		table.insert(fullDPS.skills, { name = "Full Decay DPS", dps = fullDPS.decayDPS, count = 1 })
		fullDPS.TotalDotDPS = fullDPS.TotalDotDPS + fullDPS.decayDPS
	end
	if fullDPS.dotDPS > 0 then
		table.insert(fullDPS.skills, { name = "Full DoT DPS", dps = fullDPS.dotDPS, count = 1 })
		fullDPS.TotalDotDPS = fullDPS.TotalDotDPS + fullDPS.dotDPS
	end
	fullDPS.TotalDotDPS = math.min(fullDPS.TotalDotDPS, data.misc.DotDpsCap)
	fullDPS.combinedDPS = fullDPS.combinedDPS + fullDPS.TotalDotDPS
	if fullDPS.cullingMulti > 0 then
		fullDPS.cullingDPS = fullDPS.combinedDPS * (fullDPS.cullingMulti - 1)
		table.insert(fullDPS.skills, { name = "Full Culling DPS", dps = fullDPS.cullingDPS, count = 1 })
		fullDPS.combinedDPS = fullDPS.combinedDPS + fullDPS.cullingDPS
	end
	return fullDPS
end

-- When a build has 0 FullDPS skills or exactly 1 FullDPS skill that IS env.player.mainSkill
-- (same weapon set, ordinary non-Hound/non-UniqueBeast/non-LivingLightning/non-DemonMagus/no-impaleSource),
-- compute exact FullDPS directly from env.player.output without a duplicate initEnv + perform!
local function tryFastMainSkillFullDPS(calcsMod, env)
	if env.configInput and env.configInput.impaleSource and env.configInput.impaleSource ~= "" then
		return nil
	end
	local singleSkill = nil
	local fullCount = 0
	for _, sk in ipairs(env.player.activeSkillList or {}) do
		if sk.socketGroup and sk.socketGroup.includeInFullDPS then
			fullCount = fullCount + 1
			if fullCount > 1 then
				return nil
			end
			singleSkill = sk
		end
	end
	if fullCount == 0 then
		return newFullDPSAccum()
	end
	if singleSkill ~= env.player.mainSkill then
		return nil
	end
	if singleSkill.socketGroup.usingSkillSet ~= env.weaponSet then
		return nil
	end
	if singleSkill.skillData and singleSkill.skillData.minionCastsSocketedSpells then
		return nil
	end
	if calcsMod.isLivingLightningSkill and calcsMod.isLivingLightningSkill(singleSkill) then
		return nil
	end
	if singleSkill.activeEffect and singleSkill.activeEffect.grantedEffect and singleSkill.activeEffect.grantedEffect.id == "SummonInfernalHoundPlayer" then
		return nil
	end
	if singleSkill.uniqueBeast then
		return nil
	end
	local activeSkillCount, enabled = calcsMod.getActiveSkillCount(singleSkill)
	local fullDPS = newFullDPSAccum()
	if enabled then
		mergeSkillEnvIntoFullDPS(calcsMod, fullDPS, singleSkill, env, activeSkillCount)
	end
	return finalizeFullDPSAccum(fullDPS)
end

local function populateMainExtraStats(env)
	local output = env.player.output
	output.ExtraPoints = env.modDB:Sum("BASE", nil, "ExtraPoints")
	output.WeaponSetPassivePoints = env.modDB:Sum("BASE", nil, "WeaponSetPassivePoints")
	output.PassivePointsToWeaponSetPoints = env.modDB:Sum("BASE", nil, "PassivePointsToWeaponSetPoints")
	local specCfg = { source = "Tree" }
	output["Spec:LifeInc"] = env.modDB:Sum("INC", nil, "Life")
	output["Spec:ManaInc"] = env.modDB:Sum("INC", specCfg, "Mana")
	output["Spec:ArmourInc"] = env.modDB:Sum("INC", specCfg, "Armour", "ArmourAndEvasion")
	output["Spec:EvasionInc"] = env.modDB:Sum("INC", specCfg, "Evasion", "ArmourAndEvasion")
	output["Spec:EnergyShieldInc"] = env.modDB:Sum("INC", specCfg, "EnergyShield")
end

-- Check the 3 charge multipliers read by Calcs.lua:895-909 ONLY when their output count > 0
local function populateChargeMultipliersUsed(env)
	local output = env.player.output
	local want = nil
	if (output.InspirationCharges or 0) > 0 then want = want or {}; want["InspirationCharge"] = true end
	if (output.BloodCharges or 0) > 0 then want = want or {}; want["BloodCharge"] = true end
	if (output.SpiritCharges or 0) > 0 then want = want or {}; want["SpiritCharge"] = true end
	if not want then return end
	local mu = env.multipliersUsed
	local function scanMod(mod)
		for i = 1, #mod do
			local tag = mod[i]
			if tag.type == "IgnoreCond" then
				break
			elseif (tag.type == "Multiplier" or tag.type == "MultiplierThreshold") and not tag.actor then
				if tag.varList then
					for _, v in ipairs(tag.varList) do
						if want[v] then mu[v] = mu[v] or {}; table.insert(mu[v], mod) end
					end
				elseif want[tag.var] then
					mu[tag.var] = mu[tag.var] or {}
					table.insert(mu[tag.var], mod)
				end
			end
		end
	end
	for _, actor in ipairs({ env.player, env.minion }) do
		if actor and actor.modDB and actor.modDB.mods then
			for _, ml in pairs(actor.modDB.mods) do
				for _, mod in ipairs(ml) do if mod.source ~= "Base" then scanMod(mod) end end
			end
		end
	end
	for _, activeSkill in ipairs(env.player.activeSkillList or {}) do
		for _, mod in ipairs(activeSkill.baseSkillModList or {}) do
			if mod.source ~= "Base" then scanMod(mod) end
		end
	end
end

local computeFastFullDPS

local function installHeadlessBuildOutput(calcsMod, kept)
	if not calcsMod or not calcsMod.buildOutput then return end
	if not kept.buildOutput then
		kept.calcsMod = calcsMod
		kept.buildOutput = calcsMod.buildOutput
	end
	if calcsMod.buildActiveSkill and not kept.buildActiveSkill then
		kept.buildActiveSkill = calcsMod.buildActiveSkill
	end
	if calcsMod.initEnv and not kept.initEnv then
		kept.initEnv = calcsMod.initEnv
	end
	if kept.initEnv then
		calcsMod.initEnv = function(b, mode, override, specEnv)
			local env, cP, cE, cM = kept.initEnv(b, mode, override, specEnv)
			local acc = specEnv and specEnv.accelerate
			-- CalcSetup.lua writes item.spiritValue / item.charmLimit directly onto env.modDB
			-- inside `if not accelerate.requirementsItems`, so wipeEnv drops them on accelerated
			-- re-runs unless persisted into env.itemModDB.
			if env and env.modDB and env.itemModDB and not (acc and (acc.requirementsItems or acc.everything)) then
				for _, mName in ipairs({ "Spirit", "CharmLimit" }) do
					local mList = env.modDB.mods[mName]
					if mList then
						local inItem = {}
						for _, im in ipairs(env.itemModDB.mods[mName] or {}) do
							inItem[im] = true
						end
						for i = 1, #mList do
							local m = mList[i]
							if m and not inItem[m] and type(m.source) == "string" and m.source:sub(1, 5) == "Item:" then
								env.itemModDB:AddMod(m)
								inItem[m] = true
							end
						end
					end
				end
				for _, multName in ipairs({ "CorruptedMagicJewelEffect", "CorruptedRareJewelEffect" }) do
					if env.modDB.multipliers[multName] ~= nil then
						env.itemModDB.multipliers[multName] = env.modDB.multipliers[multName]
					end
				end
			end
			return env, cP, cE, cM
		end
	end
	if calcsMod.buildActiveSkill then
		calcsMod.buildActiveSkill = function(env, mode, skill, targetUUID, limitedProcessingFlags, impaleSourceOnly)
			local pool = env and env._engineSkillPool
			if not pool or mode ~= "CALCULATOR" or impaleSourceOnly or env.weaponSetEnvs ~= nil then
				return kept.buildActiveSkill(env, mode, skill, targetUUID, limitedProcessingFlags, impaleSourceOnly)
			end
			local socketGroup = skill and skill.socketGroup
			if socketGroup and socketGroup.usingSkillSet ~= env.weaponSet then
				return kept.buildActiveSkill(env, mode, skill, targetUUID, limitedProcessingFlags, impaleSourceOnly)
			end
			local skillOverride = {}
			if env.override then
				for k, v in pairs(env.override) do
					skillOverride[k] = v
				end
			end
			if socketGroup then
				skillOverride.weaponSet = socketGroup.usingSkillSet
				skillOverride.mainSocketGroup = isValueInArray(env.build.skillsTab.socketGroupList, socketGroup)
			end
			targetUUID = targetUUID or cacheSkillUUID(skill, env)
			local poolKey = (skill and skill.activeEffect and skill.activeEffect.srcInstance) or targetUUID
			local prevEnv = pool.envs[poolKey]
			local fullEnv = calcsMod.initEnv(env.build, mode, skillOverride, {
				cachedPlayerDB = pool.cP,
				cachedEnemyDB = pool.cE,
				cachedMinionDB = pool.cM,
				env = prevEnv,
				accelerate = prevEnv and pool.accel or nil,
			})
			pool.envs[poolKey] = fullEnv
			fullEnv.buildBreakdown = false
			fullEnv.impaleSourceOnly = impaleSourceOnly or env.impaleSourceOnly
			fullEnv._engineSkillPool = pool
			fullEnv.triggerSourceCache = env.triggerSourceCache
			fullEnv.limitedSkills = {}
			for uuid, _ in pairs(env.limitedSkills or {}) do
				fullEnv.limitedSkills[uuid] = true
			end
			for uuid, _ in pairs(limitedProcessingFlags or {}) do
				fullEnv.limitedSkills[uuid] = true
			end
			for _, activeSkill in ipairs(fullEnv.player.activeSkillList) do
				local activeSkillUUID = cacheSkillUUID(activeSkill, fullEnv)
				if activeSkillUUID == targetUUID then
					fullEnv.player.mainSkill = activeSkill
					calcsMod.perform(fullEnv, true)
					return fullEnv
				end
			end
			return kept.buildActiveSkill(env, mode, skill, targetUUID, limitedProcessingFlags, impaleSourceOnly)
		end
	end
	calcsMod.buildOutput = function(b, mode)
		if mode ~= "MAIN" then
			return kept.buildOutput(b, mode)
		end
		if GlobalCache and GlobalCache.cachedData and GlobalCache.cachedData.MAIN then
			wipeTable(GlobalCache.cachedData.MAIN)
		end
		local env, cachedPlayerDB, cachedEnemyDB, cachedMinionDB = calcsMod.initEnv(b, "MAIN")
		env.buildBreakdown = false
		env.triggerSourceCache = {}
		calcsMod.perform(env)

		-- Mirror Calcs.lua:653-662 + CalcSetup.lua:2656,2686:
		-- non-deferred groups initialize mainActiveSkill, and non-deferred alt-weapon-set groups
		-- populate displaySkillList for that weapon set (fixes XML & poe2BuildJson without running 9x buildActiveSkill).
		local visitedAltWs = nil
		for _, skill in ipairs(env.player.activeSkillList or {}) do
			local group = skill.socketGroup
			local deferred = group and group.source == "Default Attack" and #group.gemList == 1
				and not group.includeInFullDPS and group.usingSkillSet ~= env.weaponSet
			if group and not deferred and group.usingSkillSet ~= env.weaponSet then
				visitedAltWs = visitedAltWs or {}
				visitedAltWs[group.usingSkillSet] = true
			end
		end
		if visitedAltWs then
			local byGroup = {}
			for _, skill in ipairs(env.player.activeSkillList or {}) do
				local group = skill.socketGroup
				if group and visitedAltWs[group.usingSkillSet] then
					local list = byGroup[group]
					if not list then list = {}; byGroup[group] = list end
					list[#list + 1] = skill
				end
			end
			for group, list in pairs(byGroup) do
				group.displaySkillList = list
			end
		end
		for _, skill in ipairs(env.player.activeSkillList or {}) do
			local group = skill.socketGroup
			local deferred = group and group.source == "Default Attack" and #group.gemList == 1
				and not group.includeInFullDPS and group.usingSkillSet ~= env.weaponSet
			if group and not deferred and group.displaySkillList and #group.displaySkillList > 0 then
				group.mainActiveSkill = math.min(#group.displaySkillList, group.mainActiveSkill or 1)
			end
		end

		local output = env.player.output
		local fullDPS = tryFastMainSkillFullDPS(calcsMod, env)
		if not fullDPS and computeFastFullDPS then
			fullDPS = computeFastFullDPS(calcsMod, b, env, cachedPlayerDB, cachedEnemyDB, cachedMinionDB, {}, nil)
		end
		if not fullDPS then
			fullDPS = calcsMod.calcFullDPS(b, "CALCULATOR", {}, {
				cachedPlayerDB = cachedPlayerDB,
				cachedEnemyDB = cachedEnemyDB,
				cachedMinionDB = cachedMinionDB,
				env = nil,
				triggerSourceCache = env.triggerSourceCache,
			})
		end
		output.SkillDPS = fullDPS.skills
		output.FullDPS = fullDPS.combinedDPS
		output.FullDotDPS = fullDPS.TotalDotDPS
		output.MinionManaPaidPerSecond = fullDPS.minionManaPaidPerSecond

		populateMainExtraStats(env)

		env.skillsUsed = {}
		env.conditionsUsed = {}
		env.enemyConditionsUsed = {}
		env.minionConditionsUsed = {}
		env.multipliersUsed = {}
		env.enemyMultipliersUsed = {}
		env.perStatsUsed = {}
		env.enemyPerStatsUsed = {}
		env.tagTypesUsed = {}
		env.modsUsed = {}
		populateChargeMultipliersUsed(env)
		env._engineCachedDBs = { cachedPlayerDB, cachedEnemyDB, cachedMinionDB }
		return env
	end
end

function ENGINE_SKIP_SCREEN_WORK(on)
	local view, spec = common.classes.PassiveTreeView, common.classes.PassiveSpec
	if not _screenWork then
		_screenWork = { draw = view.Draw, import = spec.ImportFromNodeList, rebuild = spec.BuildAllDependsAndPaths,
			rebuildCluster = spec.BuildClusterJewelGraphs,
			SelectClass = spec.SelectClass, SelectAscendClass = spec.SelectAscendClass,
			SelectSecondaryAscendClass = spec.SelectSecondaryAscendClass, load = LoadModule,
			modules = {}, chunks = {} }
	end
	local kept = _screenWork
	_skipScreenWork = on ~= false
	invalidateTreeFastCache()
	if not _skipScreenWork then
		view.Draw, spec.ImportFromNodeList, spec.BuildAllDependsAndPaths, spec.BuildClusterJewelGraphs, LoadModule =
			kept.draw, kept.import, kept.rebuild, kept.rebuildCluster, kept.load
		for _, name in ipairs({ "SelectClass", "SelectAscendClass", "SelectSecondaryAscendClass" }) do
			spec[name] = kept[name]
		end
		if kept.calcsMod and kept.buildOutput then
			kept.calcsMod.buildOutput = kept.buildOutput
		end
		if kept.calcsMod and kept.buildActiveSkill then
			kept.calcsMod.buildActiveSkill = kept.buildActiveSkill
		end
		if kept.calcsMod and kept.initEnv then
			kept.calcsMod.initEnv = kept.initEnv
		end
		return
	end
	view.Draw = function() end
	-- An import picks the class, then the ascendancy, then the passives, and rebuilds every path after each step.
	-- Only the last rebuild is ever read. Headless rebuild uses O(|allocNodes|) fastBuildDependsAndPaths.
	local importing, skipping = false, false
	spec.BuildAllDependsAndPaths = function(self)
		if skipping or _deferDependsDepth > 0 then
			self._engineDependsDirty = true
			return
		end
		return fastBuildDependsAndPaths(self, kept.rebuild)
	end
	spec.BuildClusterJewelGraphs = function(self)
		if specHasClusterJewelWork(self) then
			return kept.rebuildCluster(self)
		end
		if skipping or _deferDependsDepth > 0 then
			self._engineDependsDirty = true
			return
		end
		if self._engineHadSpecialJewels or specHasSpecialJewels(self) then
			return self:BuildAllDependsAndPaths()
		end
	end
	for _, name in ipairs({ "SelectClass", "SelectAscendClass", "SelectSecondaryAscendClass" }) do
		spec[name] = function(self, id)
			local before = skipping
			skipping = importing
			kept[name](self, id)
			skipping = before
		end
	end
	spec.ImportFromNodeList = function(...)
		importing = true
		local ok, err = pcall(kept.import, ...)
		importing, skipping = false, false
		if not ok then error(err, 0) end
	end
	-- Every new build compiles these files again. Calcs.lua & CalcBreakdown.lua hold only stateless functions.
	LoadModule = function(name, ...)
		if name == "Modules/Calcs" or name == "Modules/CalcBreakdown" then
			kept.modules[name] = kept.modules[name] or kept.load(name, ...)
			if name == "Modules/Calcs" then
				installHeadlessBuildOutput(kept.modules[name], kept)
			end
			return kept.modules[name]
		elseif name == "Modules/CalcSections" or name == "Modules/BuildDisplayStats" then
			kept.chunks[name] = kept.chunks[name] or assert(loadfile(name .. ".lua"))
			return kept.chunks[name](...)
		end
		return kept.load(name, ...)
	end
	if build and build.calcsTab and build.calcsTab.calcs then
		kept.modules["Modules/Calcs"] = build.calcsTab.calcs
		installHeadlessBuildOutput(build.calcsTab.calcs, kept)
	end
end

function ENGINE_SET_SAVINGS(mode)
	ENGINE_INIT()
	ENGINE_SKIP_SCREEN_WORK(mode ~= "off")
	return dkjson.encode({ ok = true, savings = _skipScreenWork })
end

-- Strikes of one use that the client text names and Preview pays once: { part, with one weapon, of the main hand with two, of
-- the off hand with two }. Bloodied Blade performs "two slashing Strikes", Shadow Extraction hits "targets around you twice",
-- and both perform "an additional main hand Hit while Dual Wielding": the animations strike main, off, main. Shadow Assault:
-- "First and third Attack Hit separately with both weapons", so three attacks are 3 main and 2 off hand Hits. The engine names
-- the skills that the registry rule pays (dual_wield_hits_per_attack), the others keep the one Hit of Preview.
local STRIKES_PER_USE = { ChannelledBloodiedBladePlayer = { 1, 2, 2, 1 }, ShadowExtractionPlayer = { 1, 2, 2, 1 },
	ShadowAssaultPlayer = { 1, 1, 1, 2 / 3 } }
function ENGINE_STRIKES_PER_USE(open)
	ENGINE_INIT()
	for id, row in pairs(STRIKES_PER_USE) do
		local set = data.skills[id].statSets[row[1]]
		set.baseMods = set.baseMods or { }
		for i = #set.baseMods, 1, -1 do
			if set.baseMods[i].strikesPerUse then table.remove(set.baseMods, i) end
		end
		-- Preview halves the sum of both hands, so the strikes of each hand count double.
		for i, strikes in ipairs((open or ""):find(id, 1, true) and { row[2], 2 * row[3], 2 * row[4] } or { }) do
			local more = modLib.createMod("StrikesPerUse", "MORE", 100 * (strikes - 1), "", 0, 0,
				{ type = "Condition", var = "DualWielding", neg = i == 1 or nil },
				i > 1 and { type = "Condition", var = i == 2 and "MainHandAttack" or "OffHandAttack" } or nil)
			more.strikesPerUse = true
			table.insert(set.baseMods, more)
		end
	end
	wipeGlobalCache()
	return dkjson.encode({ ok = true, open = open })
end

-- Percent of hits that Chill. The client ignores a Chill below 30% (KeywordPopups 13), Preview counts any above 1%.
local function chillChance(o, group, effect)
	local threshold, more = safeNum(o.EnemyAilmentThreshold), 1
	if threshold <= 0 then return 0 end
	for _, skill in ipairs(build.calcsTab.mainEnv.player.activeSkillList) do
		if skill.socketGroup == group and skill.activeEffect.grantedEffect == effect and skill.skillModList then
			more = skill.skillModList:More(skill.skillCfg, "ChillAsThoughDealing")
			break
		end
	end
	local best = 0
	for _, part in ipairs({ o, o.MainHand or o, o.OffHand or o, o.Minion or o }) do
		local scale = 100 * more * safeNum(part.ChillEffectMod) -- nil when it cannot Chill
		if safeNum(part.ColdHitAverage) * scale >= 30 * threshold then
			return 100
		elseif safeNum(part.ColdCritAverage) * scale >= 30 * threshold then
			best = math.max(best, safeNum(part.CritChance), safeNum(o.CritChance))
		end
	end
	return best
end

-- Two conditions Preview can only switch fully on or off.
-- An Open Weakness covers 45% of the enemy's life (OpenWeaknessHealthPercentage). That part dies faster, so it lasts
-- about a third of the fight, and its bonuses count for that share.
-- "Targets that are not Poisoned" compares a stack count nothing fills in, so the bonus also applied to a target the
-- configuration calls Poisoned.
local OPEN_WEAKNESS_SHARE = 0.34
function ENGINE_ADJUST_PARTIAL_CONDITIONS()
	local done = {}
	local function adjust(mod)
		if type(mod) ~= "table" or done[mod] or mod._engineAdjusted then return end
		done[mod] = true
		mod._engineAdjusted = true
		for i, tag in ipairs(mod) do
			if tag.type == "Condition" and not tag.neg
				and (tag.var == "EnemyHasOpenWeakness" or tag.var == "OpenWeaknessEnemyPresence") then
				if type(mod.value) == "number" then mod.value = round(mod.value * OPEN_WEAKNESS_SHARE, 1) end
			elseif tag.type == "MultiplierThreshold" and tag.actor == "enemy" and tag.var == "PoisonStacks"
				and tag.upper and tag.threshold == 1 then
				mod[i] = { type = "ActorCondition", actor = "enemy", var = "Poisoned", neg = true }
			elseif tag.type == "Condition" and not tag.neg and tag.var == "EldritchEmpowermentSacrifice"
				and SkillType and SkillType.UsedByTotem then
				-- Eldritch Empowerment sacrifices player ES "when you Cast a Spell" — never boost Spell Totems (Dark Effigy)!
				local hasTotemNeg = false
				for _, t2 in ipairs(mod) do
					if type(t2) == "table" and t2.type == "SkillType" and t2.skillType == SkillType.UsedByTotem and t2.neg then
						hasTotemNeg = true
						break
					end
				end
				if not hasTotemNeg then
					table.insert(mod, { type = "SkillType", skillType = SkillType.UsedByTotem, neg = true })
				end
			end
		end
	end
	-- "Magnitude of Ignite inflicted with this weapon" (Benevolence) asks for a weapon flag that no ailment carries, so it
	-- never counted. Its condition already names the hand that struck.
	local parse = modLib.parseMod
	modLib.parseMod = function(line, ...)
		local mods, extra = parse(line, ...)
		if type(mods) == "table" and type(line) == "string" then
			local low = line:lower()
			if low:find("inflicted with this weapon", 1, true) then
				for _, mod in ipairs(mods) do
					if mod.name == "AilmentMagnitude" then
						mod.flags = bit.band(mod.flags or 0, bit.bnot(ModFlag.Weapon))
					end
				end
			end
			if low:find("sacrifice was fully made", 1, true)
				or line:find("Open Weakness", 1, true)
				or line:find("not Poisoned", 1, true)
			then
				for _, mod in ipairs(mods) do adjust(mod) end
			end
		end
		return mods, extra
	end
	for line, entry in pairs(modLib.parseModCache or {}) do
		if type(entry[1]) == "table" and (
			line:find("Open Weakness", 1, true)
			or line:find("not Poisoned", 1, true)
			or line:lower():find("sacrifice was fully made", 1, true)
		) then
			for _, mod in ipairs(entry[1]) do adjust(mod) end
		end
	end
	for _, tree in pairs(main.tree or {}) do
		for _, node in pairs(tree.nodes or {}) do
			for _, mod in ipairs(node.modList or {}) do adjust(mod) end
		end
	end
end

function ENGINE_INIT()
	if _initialized then
		return dkjson.encode({ ok = true, cached = true })
	end
	exactAilments()
	dofile("HeadlessWrapper.lua")
	if __mainObject__ and __mainObject__.promptMsg then
		return dkjson.encode({ ok = false, error = tostring(__mainObject__.promptMsg) })
	end
	compoundIgnites()
	-- As a developer copy, Path of Building saves the open build before it opens another one. That save fails for a build
	-- that was never priced. The next build then stays unopened without an error, and the numbers are those of the old one.
	main.disableDevAutoSave = true
	newBuild()
	-- Runtime shim for upstream PoB2 unmapped Cold Exposure Support stat (`support_apply_exposure_for_X_ms_on_freeze`)
	pcall(function()
		if data and data.skills and data.skills["SupportColdExposurePlayer"] and modLib and modLib.createMod then
			local ss = data.skills["SupportColdExposurePlayer"].statSets and data.skills["SupportColdExposurePlayer"].statSets[1]
			if ss then
				ss.statMap = ss.statMap or {}
				if not ss.statMap["support_apply_exposure_for_X_ms_on_freeze"] then
					ss.statMap["support_apply_exposure_for_X_ms_on_freeze"] = {
						modLib.createMod("ExposureDuration", "BASE", nil, "", 0, { type = "ActorCondition", actor = "enemy", var = "Frozen" }),
						modLib.createMod("InflictExposure", "FLAG", true, "", 0, { type = "ActorCondition", actor = "enemy", var = "Frozen" }),
						div = 1000,
					}
					-- Re-process statMap on the loaded skill if needed
					if calcLib and calcLib.validateGemLevel then
						data.skills["SupportColdExposurePlayer"].statMap = ss.statMap
					end
				end
			end
		end
	end)
	-- Exposure lowers Elemental Resistances by 30% unless its source names another value (1.0.0 notes, client keyword 152).
	-- Preview still takes 20%. Its half effect on a Unique monster is applied later and stays.
	pcall(function()
		local function default(value)
			if type(value) ~= "table" then return end
			if type(value.name) == "string" and value.name:match("^%a+Exposure$") and value.type == "BASE" and value.value == 20 then
				value.value = 30
			end
			for _, inner in pairs(value) do default(inner) end
		end
		for _, option in ipairs(require("Modules.ConfigOptions")) do
			if type(option.var) == "string" and option.var:match("^conditionEnemy%a+Exposure$") and not option.enginePaid then
				local apply = option.apply
				option.enginePaid = true
				option.apply = function(val, modList, enemyModList, ...)
					apply(val, modList, { NewMod = function(_, name, type, value, ...)
						enemyModList:NewMod(name, type, value == 20 and 30 or value, ...)
					end }, ...)
				end
			end
		end
		for line, parsed in pairs(modLib.parseModCache) do
			if line:find("Exposure", 1, true) and not line:find("%d") then default(parsed[1]) end
		end
		local parse = modLib.parseMod
		modLib.parseMod = function(line, ...)
			local mods, extra = parse(line, ...)
			if type(line) == "string" and line:lower():find("exposure", 1, true) and not line:find("%d") then default(mods) end
			return mods, extra
		end
	end)
	-- Incinerate ignites every 0.075 seconds, and each new Ignite of one use removes the last one and multiplies its own
	-- magnitude by the number compounded. Preview has no mapping for that. This is the 67th Ignite, the most that fit in
	-- the 5 seconds of a full tank. combat_mechanics.CompoundingBurn pays the share of it that a build keeps up.
	pcall(function()
		data.skills["IncineratePlayer"].statSets[1].statMap["active_skill_compounding_ignites"] = {
			modLib.createMod("AilmentMagnitude", "MORE", nil, "", 0, KeywordFlag.Ignite),
			modLib.createMod("CompoundingIgnites", "FLAG", nil, "", 0, 0), value = 6600,
		}
	end)
	-- "Creates a fiery Brand ... After a delay or when Detonated". Three may be active, and each takes 3 seconds before
	-- duration mods. Preview lets one explode with every cast. Its own rule for Earthquake fits.
	pcall(function()
		data.skills["LivingBombFireDjinn"].statSets[1].statMap["living_bomb_base_number_of_bombs_allowed"] = {
			modLib.createMod("ActiveEarthquakeLimit", "BASE", nil, "", 0, 0),
			modLib.createMod("SkillData", "LIST", { key = "hitRateLimitedByDetonation" }, "", 0, 0),
		}
	end)
	-- A release of Gathering Storm comes after 85% of the attack time, and Preview pays the next one at once. The flip back
	-- and the dash take time too. The fastest releases on film lie 1.55 to 1.65 seconds apart at an attack time of 0.77.
	pcall(function()
		local ge = data.skills["GatheringStormPlayer"]
		local charge = ge.preDamageFunc
		ge.preDamageFunc = function(activeSkill, ...)
			charge(activeSkill, ...)
			activeSkill.skillData.hitTimeMultiplier = math.max(2, activeSkill.skillData.hitTimeMultiplier or 0)
		end
	end)
	-- Gate Mana Tempest (ManaTempestPlayer, EternalManaTempestPlayer, DarkTempestPlayer) behind
	-- `mana_tempest_step_out` (0% official credit while unverified; 75% `div=4/3` when allowed) and
	-- gate Ice Bite I/II global extra cold behind `ice_bite_linked_freeze_buff`.
	pcall(applyManaTempestRule, allowManaTempest)
	pcall(applyIceBiteRule, allowIceBiteBuff)
	pcall(applyOverwhelmingPresenceRule, allowOverwhelmingPresence)
	pcall(function()
		data.skillStatMap["active_skill_aftershock_damage_+%_final"] = {
			modLib.createMod("AftershockDamage", "MORE", nil, "", 0, 0),
		}
	end)
	-- A display choice of the client: Path of Building then shows one Hit in place of damage per second. This engine reads
	-- the combined value as a rate, so a skill used less than once a second got a whole Hit for every second, and one used
	-- more often lost the Impales of all Hits but one.
	pcall(function()
		data.skillStatMap["base_skill_show_average_damage_instead_of_dps"] = { }
	end)
	-- The stat is more spell damage. Preview gives it to every hit, so attacks of supported Minions got it too.
	pcall(function()
		data.skills["SupportControlledDestructionPlayer"].statSets[1].statMap["support_controlled_destruction_spell_damage_+%_final"] = {
			modLib.createMod("Damage", "MORE", nil, "", bit.bor(ModFlag.Hit, ModFlag.Spell), 0),
		}
	end)
	-- Styrn's Ferocity: Physical Hits against a Crushed enemy break its Armour by 10% of their damage. Preview only knows
	-- that the supported skill can break Armour, not by how much.
	pcall(function()
		local map = data.skillStatMap["crushed_target_%_physical_damage_taken_as_armour_break"]
		for _, mod in ipairs(map) do
			if mod.name == "PhysicalDamageAsArmourBreak" then return end
		end
		table.insert(map, modLib.createMod("PhysicalDamageAsArmourBreak", "BASE", nil, "", 0, 0,
			{ type = "ActorCondition", actor = "enemy", var = "Crushed" }))
	end)
	-- "Your Trap Limit is 7" (PoE2 1.0.1). Preview looks for the constant in the wrong table and starts at zero.
	-- Also enforce WeaponRequirements = 61 (Trap/TrapTool) on Weaver's Trap, Contingency Plan, and Detonate
	-- (omitted from Preview Data.lua:999-1018).
	pcall(function()
		local constants = data.characterConstants
		constants.base_number_of_traps_allowed = constants.base_number_of_traps_allowed or data.gameConstants.TrapBaseLimit
		for _, id in ipairs({ "WeaverTrapThrowPlayer", "ContingencyPlanPlayer", "DetonatePlayer" }) do
			local sk = data.skills and data.skills[id]
			if sk and (not sk.weaponTypes or not next(sk.weaponTypes)) then
				sk.weaponTypes = { ["Trap"] = true, ["TrapTool"] = true }
			end
		end
	end)
	-- The cooldown that barrageShare reads. The repeats for each Frenzy Charge consume charges which a build keeps for damage.
	pcall(function()
		local map = data.skills["BarragePlayer"].statSets[1].statMap
		map["empower_barrage_cooldown_%_of_attack_time"] = {
			modLib.createMod("SkillData", "LIST", { key = "barrageCooldown" }, "", 0, 0),
		}
		map["empower_barrage_number_of_barrage_repeats_per_frenzy_charge"] = { }
	end)
	-- The strike has 25% less attack speed, its explosion inherits none of it, so Preview pays more explosions than
	-- strikes. A strike that breaks the ice cannot apply new ice (0.2.0), so one explosion needs two strikes.
	pcall(function()
		local ge = data.skills["ShatteringPalmExplosionPlayer"]
		for _, level in pairs(ge.levels) do
			level.attackSpeedMultiplier = level.attackSpeedMultiplier or -25
		end
		ge.statSets[1].baseMods = ge.statSets[1].baseMods or { }
		table.insert(ge.statSets[1].baseMods, modLib.createMod("DPS", "MORE", -50, "", 0, 0))
	end)
	-- Conditional triggered child parts that Preview pays on every strike:
	-- - Always blocked: Virulent Burst (Viper Strike), Backstab (Shadow Extraction), Grasp of Darkness (Blade of Night +
	--   Conqueror's Dagger variant EngulfedInDarknessFromHitWithChaosSkillsPlayer), Buried Blade (Earthrend/Blade Plunge).
	-- - Gated by `conditional_triggered_parts` (`applyConditionalTriggeredPartsRule`): ShadowAssaultShadeStabPlayer (~79%
	--   DPS of Shadow Assault, Shades have 1533 base HP) and IceFragmentsPlayer (Shred, requires Frozen + 2.5s delay).
	pcall(function()
		for _, id in ipairs({
			"TriggeredViperStrikeNovaPlayer", "ShadowExtractionBackstabPlayer",
			"EngulfedInDarknessPlayer", "EngulfedInDarknessFromHitWithChaosSkillsPlayer",
			"TriggeredBladePillarPlayer",
		}) do
			local ge = data.skills[id]
			local set = ge and ge.statSets and ge.statSets[1]
			if set then
				set.baseMods = set.baseMods or { }
				table.insert(set.baseMods, modLib.createMod("DealNoDamage", "FLAG", true, "", 0, 0))
			end
		end
		applyConditionalTriggeredPartsRule(allowConditionalTriggeredParts)
		applyHollowFocusBellRule(allowHollowFocusBell)
	end)
	-- Long Fuse and Planned Fuse: "Detonations from supported Skills deal 35% more Damage". Preview raises every part. The
	-- first hit of a spear, stake, knife, pustule or slam lands before the detonation, a trap is set off by an enemy, and
	-- Gas Clouds and burning Oil outlast it. A cloud lit by a Detonator stays unraised until a source counts it.
	-- Planned Fuse (`grenade_only_detonate_from_detonators`, Stats[22687]) ALSO prevents grenades from exploding on timer,
	-- so detonating grenade parts deal zero damage without a separate legal Detonator (`Condition:HasGrenadeDetonator`).
	pcall(function()
		data.skillStatMap["support_long_fuse_detonation_damage_+%_final"] = {
			modLib.createMod("Damage", "MORE", nil, "", 0, 0, { type = "Condition", var = "BeforeDetonation", neg = true }) }
		data.skillStatMap["grenade_only_detonate_from_detonators"] = {
			modLib.createMod("DealNoDamage", "FLAG", true, "", 0, 0,
				{ type = "Condition", var = "BeforeDetonation", neg = true },
				{ type = "Condition", var = "HasGrenadeDetonator", neg = true }) }
		for id, parts in pairs({ EarthquakePlayer = { 1 }, ExplosiveSpearPlayer = { 1 }, ToxicGrowthPlayer = { 1 },
				GravenStakesPlayer = { 1 }, PestilentVolleyPlayer = { 1, 2, 3 }, ClusterTrapPlayer = { 1 },
				ToxicGrenadePlayer = { 2, 3 }, OilGrenadePlayer = { 2 } }) do
			for _, part in ipairs(parts) do
				local set = data.skills[id].statSets[part]
				set.baseMods = set.baseMods or { }
				table.insert(set.baseMods, modLib.createMod("Condition:BeforeDetonation", "FLAG", true, "", 0, 0))
			end
		end
	end)
	-- Preview lets every strike hit with both weapons if the skill only has the dual wield damage penalty. The client says
	-- it per part: "Both weapons Hit separately", "First Attack Hits separately with both weapons", "2 additional Hits".
	pcall(function()
		local map, both = data.skillStatMap, "doubleHitsWhenDualWielding"
		local penalty = map["active_skill_damage_+%_final_while_dual_wielding"]
		for i = #penalty, 1, -1 do
			if type(penalty[i].value) == "table" and penalty[i].value.key == both then table.remove(penalty, i) end
		end
		local function average(id, set, stat, more)
			data.skills[id].statSets[set].statMap[stat] = {
				modLib.createMod("DPS", "MORE", nil, "", 0, 0, { type = "Condition", var = "DualWielding" }), value = more }
		end
		local some = "display_attack_X_hits_with_both_weapons_while_dual_wielding"
		average("PerforatePlayer", 1, some, 50) -- the second of two strikes, the Drill is the third
		average("HaemorrhagePlayer", 1, some, 50) -- the first of two
		average("ChargedSlashPlayer", 2, "display_hits_X_additional_times_while_dual_wielding", 200 / 3) -- five hits, not three
	end)
	-- A captured monster acts for as long as its animation plays. The client's monster.ot sets
	-- action_attack_or_cast_time_uses_animation_length = 1 for every monster, and playersummonedminionbase.ot takes it
	-- back for summoned Minions with the remark that this "should not apply to all minions (eg spectres)". Preview knows
	-- only the CastTime column, 1 second wherever nobody filled it, and the attack time of the monster. Only a longer
	-- animation counts: that a shorter one speeds a monster up has not been seen.
	pcall(function()
		local function timed(id, ms)
			local key, src = id .. "@" .. ms, data.skills[id]
			if data.skills[key] or not src then return src and key end
			local copy = { }
			for k, v in pairs(src) do copy[k] = v end
			local rate = src.levels and src.levels[1] and src.levels[1].attackSpeedMultiplier or 0
			copy.statSets = { }
			for i, set in ipairs(src.statSets) do
				local own = { baseMods = { unpack(set.baseMods or { }) } }
				for k, v in pairs(set) do if k ~= "baseMods" then own[k] = v end end
				table.insert(own.baseMods, modLib.createMod("SkillData", "LIST", { key = "castTimeOverride", value = ms / (1000 + 10 * rate) }, "", 0, 0))
				table.insert(own.baseMods, modLib.createMod("SkillData", "LIST", { key = "castTimeOverridesAttackTime", value = true }, "", 0, 0))
				copy.statSets[i] = own
			end
			data.skills[key] = copy
			return key
		end
		local ms, own = { }, { }
		for line in CAPTURED_ACTION_MS:gmatch("[^\n]+") do
			local id, usual, rest = line:match("^(%S+) (%d+)(.*)$")
			ms[id], own[id] = usual, { }
			for t, monster in rest:gmatch("(%d+)@(%S+)") do own[id]["Metadata/Monsters/" .. monster] = t end
		end
		for monster, entry in pairs(data.spectres) do
			-- 1.0.0 notes: flat added Attack Damage now follows the strength of a Spectre or Tamed Beast as well.
			if (entry.damage or 1) ~= 1 and not entry.damageFixup then
				table.insert(entry.modList, modLib.createMod("AddedDamage", "MORE", (entry.damage - 1) * 100, entry.name .. " Damage Multiplier", ModFlag.Attack, 0))
			end
			-- 1.0.0 notes: Bind Spectre costs "up to 35%" less Spirit "for monsters with lower life and damage, scaling to no
			-- change for monsters with very high life and damage". Gem panels: 19 (29 before), 32 (50), 39 (55), 58 (67) and 84
			-- (84). Gated behind ENGINE_SPECTRE_SPIRIT_DISCOUNT (captured_monster_values/spirit) so Official mode stays
			-- conservative until the mid-tier curve is verified.
			if (entry.spectreReservation or 0) > 0 and (entry.companionReservation or 0) > 0 then
				local baseCost = entry.spectreReservation
				local size = math.floor(((entry.companionReservation + 0.15) / 30) ^ 2 * 20 + 0.5) / 20
				local cost = 50 * size ^ 0.75
				local discounted = math.floor(cost * math.min(1, math.max(0.65, 0.65 + 0.35 * (cost - 50) / 30)))
				spectreSpiritCosts[monster] = { baseCost, discounted }
				entry.spectreReservation = allowSpectreSpiritDiscount and discounted or baseCost
			end
			local unpaid = { }
			for i, id in ipairs(entry.skillList or { }) do
				local t = ms[id] and (own[id][monster] or ms[id])
				local src = data.skills[id]
				local attack = src and src.skillTypes and src.skillTypes[SkillType.Attack]
				local known = src and (attack and entry.attackTime or src.castTime) or 0
				entry.skillList[i] = t and tonumber(t) > known * 1000 and timed(id, t) or id
				unpaid[i] = t == "0"
			end
			for i = #(entry.skillList or { }), 1, -1 do if unpaid[i] then table.remove(entry.skillList, i) end end
		end
	end)
	pcall(ENGINE_ADJUST_PARTIAL_CONDITIONS)
	-- Runtime shim for upstream PoB2 CrossbowAmmoSkill ManaCost wipe (`CalcOffence.lua:402 + 1435`):
	-- In PoE2 1.0 skill data, `Load*` CrossbowAmmoSkill entries have `cost = nil` while the paired damaging
	-- `CrossbowSkill` (`additionalGrantedEffectId1`) holds the reload `cost = { Mana = ... }`.
	-- Preserve the reload cost on `Load*` so `CalcOffence` computes true support-multiplied reload ManaCost.
	pcall(function()
		if data and data.gems and data.skills and SkillType then
			for _, gem in pairs(data.gems) do
				local ge1 = gem.grantedEffect
				local ge2 = gem.additionalGrantedEffectId1 and data.skills[gem.additionalGrantedEffectId1]
				if ge1 and ge2 and ge1.skillTypes and ge1.skillTypes[SkillType.CrossbowAmmoSkill] and ge1.levels and ge2.levels then
					for lv, lrow2 in pairs(ge2.levels) do
						if type(lrow2) == "table" and lrow2.cost and type(ge1.levels[lv]) == "table" and not ge1.levels[lv].cost then
							ge1.levels[lv].cost = lrow2.cost
						end
					end
				end
			end
		end
	end)
	local okExp, modExp = pcall(require, "Modules.BuildExportPoE2")
	if okExp then
		_BuildExportPoE2 = modExp
	end
	ENGINE_SKIP_SCREEN_WORK(true)
	-- Raise LuaJIT's trace & mcode budgets above PoB2's ~6,300-trace working set to stop cache flushes.
	if jit and jit.opt then
		jit.opt.start("maxtrace=8000", "maxrecord=16000", "maxmcode=8192", "sizemcode=256", "hotloop=56", "hotexit=10", "maxsnap=1000", "tryside=16")
	end
	collectgarbage("setpause", 115)
	collectgarbage("setstepmul", 400)
	collectgarbage("collect")
	_initialized = true
	return dkjson.encode({
		ok = true,
		treeVersion = build.spec.treeVersion,
		pobVersion = launch and launch.versionNumber or "unknown",
	})
end

local function writeJsonFile(path, tbl)
	local f, err = io.open(path, "wb")
	if not f then
		return false, "Failed to open " .. tostring(path) .. ": " .. tostring(err)
	end
	f:write(dkjson.encode(tbl))
	f:close()
	return true
end

function ENGINE_EXTRACT_DATA(cacheDir)
	if not _initialized then
		ENGINE_INIT()
	end
	newBuild()

	local tree = build.spec.tree
	-- Patch upstream PoB2 1.0 replacement ascendancies (e.g. Abyssal Lich replace='Lich') when startNodeId was omitted on non-switchable start nodes
	for _, cls in pairs(tree.classes or {}) do
		for _, asc in pairs(cls.classes or {}) do
			if type(asc) == "table" and not asc.startNodeId and asc.replace then
				for _, baseAsc in pairs(cls.classes or {}) do
					if type(baseAsc) == "table" and (baseAsc.id == asc.replace or baseAsc.name == asc.replace) and baseAsc.startNodeId then
						asc.startNodeId = baseAsc.startNodeId
						break
					end
				end
			end
		end
	end
	local orbitRadiiOut = {}
	for _, r in ipairs(tree.orbitRadii or (tree.constants and tree.constants.orbitRadii) or {}) do
		table.insert(orbitRadiiOut, tonumber(r) or 0)
	end
	local classesOut = {}
	for cid, cls in pairs(tree.classes) do
		local ascs = {}
		for aid, asc in pairs(cls.classes or {}) do
			if aid ~= 0 then
				local bg = type(asc.background) == "table" and asc.background or nil
				table.insert(ascs, {
					id = aid,
					name = asc.name,
					internalId = asc.internalId or "",
					bgX = bg and tonumber(bg.x) or nil,
					bgY = bg and tonumber(bg.y) or nil,
					startNodeId = asc.startNodeId,
					replace = asc.replace,
				})
			end
		end
		table.sort(ascs, function(a, b) return a.id < b.id end)
		table.insert(classesOut, {
			id = cid,
			name = cls.name,
			startNodeId = cls.startNodeId,
			baseStr = cls.base_str or 0,
			baseDex = cls.base_dex or 0,
			baseInt = cls.base_int or 0,
			ascendancies = ascs,
		})
	end
	table.sort(classesOut, function(a, b) return a.id < b.id end)

	local nodesOut = {}
	local questRewardNodeIds = {}
	for nid, node in pairs(tree.nodes) do
		-- Quest rewards are settings of a build (see QUEST_PASSIVES), not passives to plan with.
		if type(nid) == "number" and node.isQuestReward then
			table.insert(questRewardNodeIds, nid)
		elseif type(nid) == "number" and node.type ~= "OnlyImage" then
			local linked = {}
			for _, lid in ipairs(node.linkedId or {}) do
				table.insert(linked, lid)
			end
			local stats = {}
			for _, s in ipairs(node.sd or {}) do
				table.insert(stats, s)
			end
			local options = nil
			if node.isAttribute and node.options then
				options = {}
				for idx, opt in ipairs(node.options) do
					table.insert(options, { index = idx, name = opt.name or "", sd = opt.sd or {} })
				end
			end
			local variantOptions = nil
			if node.isMultipleChoiceVariant and type(node.options) == "table" then
				variantOptions = {}
				for idx, opt in ipairs(node.options) do
					if type(opt) == "table" then
						local optSd = {}
						for _, s in ipairs(opt.sd or opt.stats or {}) do
							table.insert(optSd, tostring(s))
						end
						table.insert(variantOptions, {
							index = idx,
							effectId = tonumber(opt.effectId) or idx,
							name = opt.dn or opt.name or "",
							stats = optSd,
						})
					end
				end
			end
			local switchOptions = nil
			if node.isSwitchable and type(node.options) == "table" then
				switchOptions = {}
				for ascKey, opt in pairs(node.options) do
					if type(opt) == "table" then
						switchOptions[tostring(ascKey)] = {
							name = opt.name or opt.dn or "",
							stats = opt.sd or {},
							isNotable = (opt.isNotable == true) or (node.type == "Notable"),
						}
					end
				end
			end
			local recipe = nil
			if node.recipe and #node.recipe > 0 then
				recipe = {}
				for _, oil in ipairs(node.recipe) do
					table.insert(recipe, tostring(oil))
				end
			end
			local connsOut = nil
			if type(node.connections) == "table" and #node.connections > 0 then
				connsOut = {}
				for _, c in ipairs(node.connections) do
					if type(c) == "table" and c.id then
						table.insert(connsOut, { id = tonumber(c.id), orbit = tonumber(c.orbit) or 0 })
					end
				end
			end
			local csOut = nil
			if type(node.classesStart) == "table" and #node.classesStart > 0 then
				csOut = {}
				for _, cname in ipairs(node.classesStart) do
					table.insert(csOut, tostring(cname))
				end
			end
			local ucOut = nil
			if type(node.unlockConstraint) == "table" and type(node.unlockConstraint.nodes) == "table" then
				local ucNodes = {}
				for _, unid in ipairs(node.unlockConstraint.nodes) do
					if tonumber(unid) then
						table.insert(ucNodes, tonumber(unid))
					end
				end
				if #ucNodes > 0 then
					ucOut = {
						ascendancy = tostring(node.unlockConstraint.ascendancy or ""),
						nodes = ucNodes,
					}
				end
			end
			local vrOut = nil
			if type(node.variantRequirement) == "table" and tonumber(node.variantRequirement.nodeId) then
				vrOut = {
					nodeId = tonumber(node.variantRequirement.nodeId),
					effectId = tonumber(node.variantRequirement.effectId) or 0,
				}
			end
			nodesOut[tostring(nid)] = {
				id = nid,
				name = node.dn or "",
				stringId = node.stringId or "",
				x = (type(node.x) == "number") and (math.floor(node.x * 10 + 0.5) / 10) or nil,
				y = (type(node.y) == "number") and (math.floor(node.y * 10 + 0.5) / 10) or nil,
				type = node.type or "Normal",
				ascendancyName = node.ascendancyName,
				isNotable = node.type == "Notable",
				isKeystone = node.type == "Keystone",
				isJewelSocket = node.type == "Socket",
				isAttribute = node.isAttribute == true,
				isClassStart = node.type == "ClassStart",
				isAscendancyStart = node.isAscendancyStart == true,
				isMultipleChoice = node.isMultipleChoice == true,
				isMultipleChoiceOption = node.isMultipleChoiceOption == true,
				isMultipleChoiceVariant = node.isMultipleChoiceVariant == true,
				isFreeAllocate = node.isFreeAllocate == true,
				isQuestReward = node.isQuestReward == true,
				isSwitchable = node.isSwitchable == true,
				containJewelSocket = node.containJewelSocket == true,
				stats = stats,
				linked = linked,
				connections = connsOut,
				classesStart = csOut,
				options = options,
				variantOptions = variantOptions,
				switchOptions = switchOptions,
				recipe = recipe,
				unlockConstraint = ucOut,
				variantRequirement = vrOut,
			}
		end
	end

	table.sort(questRewardNodeIds)
	local ok1, err1 = writeJsonFile(cacheDir .. "/tree.json", {
		treeVersion = build.spec.treeVersion,
		orbitRadii = orbitRadiiOut,
		classes = classesOut,
		nodes = nodesOut,
		questRewardNodeIds = questRewardNodeIds,
	})
	if not ok1 then return dkjson.encode({ ok = false, error = err1 }) end

	-- Gems (active, spirit/meta, support)
	local activeGems = {}
	local supportGems = {}
	for gid, gem in pairs(data.gems) do
		local ge = gem.grantedEffect
		if ge then
			local weaponTypes = {}
			if ge.weaponTypes then
				for wt, _ in pairs(ge.weaponTypes) do
					local known = ENGINE_ITEM_TYPE(wt)
					-- Shields are no weapon the engine plans for: such skills list none.
					if known ~= "Shield" then table.insert(weaponTypes, known) end
				end
				table.sort(weaponTypes)
			end
			local tags = {}
			if gem.tags then
				for tag, val in pairs(gem.tags) do
					if val then table.insert(tags, tag) end
				end
				table.sort(tags)
			end
			local tierIdx = tonumber(gem.Tier) or 1
			local reqLevel = 1
			if ge.levels then
				local lrow = (tierIdx >= 1 and ge.levels[tierIdx]) or ge.levels[1]
				if lrow and lrow.levelRequirement and lrow.levelRequirement > 0 then
					reqLevel = lrow.levelRequirement
				elseif ge.levels[1] and ge.levels[1].levelRequirement and ge.levels[1].levelRequirement > 0 then
					reqLevel = ge.levels[1].levelRequirement
				end
			end
			local gemFamily = {}
			if type(ge.gemFamily) == "table" then
				for _, fam in ipairs(ge.gemFamily) do
					if type(fam) == "string" and #fam > 0 then
						table.insert(gemFamily, fam)
					end
				end
			end
			local isLineage = (ge.isLineage == true) or (gem.tags and gem.tags.lineage == true) or false
			local spCost = 0
			local gemCooldown = 0
			if ge.levels then
				for lv = 1, 20 do
					local lrow = ge.levels[lv]
					if lrow and lrow.spiritReservationFlat and lrow.spiritReservationFlat > 0 and spCost == 0 then
						spCost = lrow.spiritReservationFlat
					end
					if lrow and lrow.cooldown and tonumber(lrow.cooldown) and tonumber(lrow.cooldown) > 0 and gemCooldown == 0 then
						gemCooldown = tonumber(lrow.cooldown) or 0
					end
				end
			end
			local statSetsOut = {}
			local targetGe = ge
			local hasSecondEffect = false
			if gem.additionalGrantedEffectId1 and data.skills and data.skills[gem.additionalGrantedEffectId1] then
				local ge2 = data.skills[gem.additionalGrantedEffectId1]
				if not ge2.support then
					hasSecondEffect = true
					if ge2.statSets and #ge2.statSets > 0 then
						targetGe = ge2
					end
				end
			end
			local maxStages = 0
			if targetGe and targetGe.statSets then
				for ssIdx, ss in ipairs(targetGe.statSets) do
					local ssAdditionalSkeleton, ssFreeMinions, ssInitialMinions
					local ssCanShotgun = false
					local ssProjNotFired = false
					local ssNeverFreeze = false
					local ssBaseProj = 0
					local ssSpreadStd = 0
					for _, stName in ipairs(ss.stats or {}) do
						if stName == "skill_offering_targets_an_additional_skeleton" then
							ssAdditionalSkeleton = true
						elseif stName == "projectiles_can_shotgun" then
							ssCanShotgun = true
						elseif stName == "projectiles_are_not_fired" then
							ssProjNotFired = true
						elseif stName == "never_freeze" then
							ssNeverFreeze = true
						end
					end
					for _, cs in ipairs(ss.constantStats or {}) do
						if type(cs) == "table" and type(cs[1]) == "string" then
							if (
								string.find(cs[1], "max_stages", 1, true)
								or string.find(cs[1], "maximum_stages", 1, true)
								or string.find(cs[1], "max_number_of_stages", 1, true)
							) then
								maxStages = math.max(maxStages, tonumber(cs[2]) or 0)
							elseif cs[1] == "first_X_minions_have_0_base_spirit_reservation" then
								ssFreeMinions = tonumber(cs[2])
							elseif cs[1] == "skill_desired_initial_amount" then
								ssInitialMinions = tonumber(cs[2])
							elseif cs[1] == "base_number_of_projectiles" then
								ssBaseProj = math.max(ssBaseProj, tonumber(cs[2]) or 0)
							elseif cs[1] == "projectiles_normal_distribution_spread_standard_deviation" then
								ssSpreadStd = tonumber(cs[2]) or 0
							elseif cs[1] == "total_projectile_spread_angle_override" then
								ssSpreadStd = (tonumber(cs[2]) or 0) / math.sqrt(12) -- an even fan of this total angle
							end
						end
					end
					local gasPart
					if targetGe.skillTypes and targetGe.skillTypes[SkillType.CreatesGasCloud] and calcLib.gasSkillPart then
						local partStats = calcLib.buildSkillInstanceStats({ level = 1, quality = 0 }, targetGe, ss)
						gasPart = calcLib.gasSkillPart(partStats)
					end
					table.insert(statSetsOut, {
						index = ssIdx,
						gasPart = gasPart,
						label = ss.label or ("Part " .. tostring(ssIdx)),
						additionalSkeleton = ssAdditionalSkeleton,
						freeInitialMinions = ssFreeMinions and math.min(ssFreeMinions, ssInitialMinions or 0),
						canShotgun = ssCanShotgun,
						projectilesNotFired = ssProjNotFired,
						neverFreeze = ssNeverFreeze,
						baseProjectiles = ssBaseProj,
						spreadStdDev = ssSpreadStd,
					})
				end
			end
			local function setToSortedInts(tbl)
				local out = {}
				local seen = {}
				if type(tbl) == "table" then
					for k, v in pairs(tbl) do
						if v == true and type(k) == "number" and not seen[k] then
							seen[k] = true
							table.insert(out, k)
						elseif type(k) == "number" and type(v) == "number" and not seen[v] then
							seen[v] = true
							table.insert(out, v)
						end
					end
					table.sort(out)
				end
				return out
			end
			local function listToInts(tbl)
				local out = {}
				if type(tbl) == "table" then
					for i = 1, #tbl do
						if type(tbl[i]) == "number" then
							table.insert(out, tbl[i])
						end
					end
				end
				return out
			end
			local extraEffectsOut = {}
			for _, addField in ipairs({ "additionalGrantedEffectId1", "additionalGrantedEffectId2" }) do
				local addId = gem[addField]
				if addId and data.skills and data.skills[addId] and not data.skills[addId].support then
					local age = data.skills[addId]
					table.insert(extraEffectsOut, {
						skillTypes = setToSortedInts(age.skillTypes),
						minionSkillTypes = setToSortedInts(age.minionSkillTypes),
						cannotBeSupported = age.cannotBeSupported == true,
					})
				end
			end
			local entry = {
				id = gid,
				gameId = gem.gameId or gid,
				name = gem.name or ge.name or gid,
				grantedEffectId = gem.grantedEffectId,
				additionalGrantedEffectId1 = gem.additionalGrantedEffectId1,
				hasSecondEffect = hasSecondEffect,
				statSets = statSetsOut,
				maxStages = maxStages,
				gemType = gem.gemType or "",
				tier = gem.Tier or 1,
				reqLevel = reqLevel,
				reqStr = gem.reqStr or 0,
				reqDex = gem.reqDex or 0,
				reqInt = gem.reqInt or 0,
				naturalMaxLevel = gem.naturalMaxLevel or 20,
				tags = tags,
				weaponTypes = weaponTypes,
				castTime = ge.castTime or 0,
				description = ge.description or "",
				isSupport = ge.support == true,
				isSpirit = (gem.tags and (gem.tags.buff or gem.tags.persistent or gem.tags.meta)) == true,
				spiritCost = spCost,
				cooldown = gemCooldown,
				gemFamily = gemFamily,
				isLineage = isLineage,
				skillTypes = setToSortedInts(ge.skillTypes),
				addSkillTypes = setToSortedInts(ge.addSkillTypes),
				minionSkillTypes = setToSortedInts(ge.minionSkillTypes),
				extraEffects = extraEffectsOut,
				requireSkillTypes = listToInts(ge.requireSkillTypes),
				excludeSkillTypes = listToInts(ge.excludeSkillTypes),
				ignoreMinionTypes = ge.ignoreMinionTypes == true,
				supportGemsOnly = ge.supportGemsOnly == true,
				fromItem = ge.fromItem == true,
				cannotBeSupported = ge.cannotBeSupported == true,
			}
			if ge.support then
				table.insert(supportGems, entry)
			else
				table.insert(activeGems, entry)
			end
		end
	end
	table.sort(activeGems, function(a, b)
		if a.name ~= b.name then return a.name < b.name end
		return (a.id or "") < (b.id or "")
	end)
	table.sort(supportGems, function(a, b)
		if a.name ~= b.name then return a.name < b.name end
		return (a.id or "") < (b.id or "")
	end)

	local skillTypeMap = {}
	if type(SkillType) == "table" then
		for k, v in pairs(SkillType) do
			if type(k) == "string" and type(v) == "number" then
				skillTypeMap[k] = v
			end
		end
	end

	local ok2, err2 = writeJsonFile(cacheDir .. "/gems.json", {
		skillTypes = skillTypeMap,
		active = activeGems,
		support = supportGems,
	})
	if not ok2 then return dkjson.encode({ ok = false, error = err2 }) end

	-- Item Bases (compatible with both pre-#2652 name-keyed and post-#2652 Metadata-id-keyed data.itemBases)
	local basesOut = {}
	for bkey, base in pairs(data.itemBases or {}) do
		local displayName = (type(base.name) == "string" and #base.name > 0) and base.name or bkey
		local req = base.req or {}
		local baseTags = {}
		if type(base.tags) == "table" then
			for tag, val in pairs(base.tags) do
				if val then table.insert(baseTags, tag) end
			end
			table.sort(baseTags)
		end
		table.insert(basesOut, {
			id = base.id or bkey,
			name = displayName,
			type = ENGINE_ITEM_TYPE(base.type) or "",
			subType = base.type == "Quarterstaff" and "Warstaff" or base.subType or "",
			hidden = base.hidden == true,
			reqLevel = req.level or 1,
			reqStr = req.str or 0,
			reqDex = req.dex or 0,
			reqInt = req.int or 0,
			implicit = base.implicit or "",
			tags = baseTags,
			weapon = base.weapon,
			armour = base.armour,
		})
	end
	table.sort(basesOut, function(a, b)
		if a.name ~= b.name then return a.name < b.name end
		return (a.id or "") < (b.id or "")
	end)
	local ok3, err3 = writeJsonFile(cacheDir .. "/bases.json", { bases = basesOut })
	if not ok3 then return dkjson.encode({ ok = false, error = err3 }) end

	-- Uniques (from PoB2's loaded unique database). Its files follow the item types, see ENGINE_ITEM_TYPE.
	local UNIQUE_CATEGORIES = { quarterstaff = "staff", buckler = "shield", targe = "shield", towershield = "shield", crestshield = "shield" }
	local uniquesOut = {}
	if data.uniques then
		for category, list in pairs(data.uniques) do
			if type(list) == "table" then
				for _, raw in ipairs(list) do
					if type(raw) == "string" and #raw > 0 then
						local lines = {}
						for line in raw:gmatch("[^\r\n]+") do
							table.insert(lines, line)
						end
						if #lines >= 2 then
							local realBase = lines[2]
							for li = 2, math.min(#lines, 12) do
								local l = lines[li]
								if not (string.match(l, "^Variant:") or string.match(l, "^Version:") or string.match(l, "^League:") or string.match(l, "^Source:") or string.match(l, "^Has Alt") or string.match(l, "^Selected ") or string.match(l, "^Implicits:")) then
									realBase = l
									break
								end
							end
							table.insert(uniquesOut, {
								category = UNIQUE_CATEGORIES[category] or category,
								name = lines[1],
								base = realBase,
								raw = raw,
							})
						end
					end
				end
			end
		end
	end
	table.sort(uniquesOut, function(a, b)
		if a.category ~= b.category then return (a.category or "") < (b.category or "") end
		if a.name ~= b.name then return (a.name or "") < (b.name or "") end
		if a.base ~= b.base then return (a.base or "") < (b.base or "") end
		return (a.raw or "") < (b.raw or "")
	end)
	local ok4, err4 = writeJsonFile(cacheDir .. "/uniques.json", { uniques = uniquesOut })
	if not ok4 then return dkjson.encode({ ok = false, error = err4 }) end

	-- Live PoB2 Game Constants & T1 ModItem Affix Ceilings (self-updating across PoE2 patches!)
	local misc = data.misc or {}
	local charConst = data.characterConstants or {}
	local gameConst = data.gameConstants or {}

	local campaignQuestPassives = 0
	if type(data.questRewards) == "table" then
		for _, q in ipairs(data.questRewards) do
			if type(q) == "table" and type(q.questPoints) == "number" then
				campaignQuestPassives = campaignQuestPassives + q.questPoints
			end
		end
	end
	if campaignQuestPassives <= 0 then
		campaignQuestPassives = (type(build.maxWeaponSets) == "number" and build.maxWeaponSets > 0) and build.maxWeaponSets or 24
	end
	local maxWeaponSetPoints = (type(build.maxWeaponSets) == "number" and build.maxWeaponSets > 0) and build.maxWeaponSets or campaignQuestPassives

	local monsterAccByLevel = {}
	if type(data.monsterAccuracyTable) == "table" then
		for lv = 65, 85 do
			local acc = data.monsterAccuracyTable[lv]
			if type(acc) == "number" then
				monsterAccByLevel[tostring(lv)] = acc
			end
		end
	end

	-- Extract live T1 ModItem.lua affix caps respecting PoB2 weightKey precedence & weightVal > 0
	local itemMods = (data.itemMods and data.itemMods.Item) or {}
	local function modWeightForTags(modEntry, tagSet)
		local wks = modEntry.weightKey
		local wvs = modEntry.weightVal
		if type(wks) ~= "table" or type(wvs) ~= "table" then
			return 0
		end
		for i = 1, #wks do
			local wk = wks[i]
			if tagSet[wk] then
				return tonumber(wvs[i]) or 0
			end
		end
		return 0
	end

	local function parseMaxModNumber(statLine)
		if type(statLine) ~= "string" then
			return 0
		end
		local _, hi = string.match(statLine, "%(([%d%.]+)%-([%d%.]+)%)")
		if hi then
			return tonumber(hi) or 0
		end
		local single = string.match(statLine, "%+?([%d%.]+)")
		return tonumber(single) or 0
	end

	local function maxItemModCap(groupName, tagList, isFloat, fallbackVal)
		local tagSet = {}
		for _, t in ipairs(tagList) do
			tagSet[t] = true
		end
		local best = 0
		for _, modEntry in pairs(itemMods) do
			if type(modEntry) == "table" and modEntry.group == groupName then
				if modWeightForTags(modEntry, tagSet) > 0 then
					local line = modEntry[1]
					local v = parseMaxModNumber(line)
					if v > best then
						best = v
					end
				end
			end
		end
		if best <= 0 then
			return fallbackVal
		end
		if isFloat then
			return math.floor(best * 100 + 0.5) / 100
		end
		return math.floor(best + 0.5)
	end

	local modItemCaps = {
		chaos_res = maxItemModCap("ChaosResistance", { "ring", "default" }, false, 27),
		all_attr_amulet = maxItemModCap("AllAttributes", { "amulet", "default" }, false, 24),
		all_attr_ring = maxItemModCap("AllAttributes", { "ring", "default" }, false, 13),
		single_attr_high = maxItemModCap("Strength", { "belt", "default" }, false, 36),
		single_attr_std = maxItemModCap("Strength", { "ring", "default" }, false, 33),
		weapon_phys_pct = maxItemModCap("LocalPhysicalDamagePercent", { "one_hand_weapon", "weapon", "default" }, false, 179),
		ranged_attack_speed = maxItemModCap("LocalIncreasedAttackSpeed", { "bow", "ranged", "weapon", "default" }, false, 19),
		sceptre_minion_lvl = maxItemModCap("GlobalIncreaseMinionSpellSkillGemLevelWeapon", { "sceptre", "default" }, false, 4),
		proj_lvl_bow_spear = maxItemModCap("GlobalIncreaseProjectileSkillGemLevelWeapon", { "bow", "ranged", "weapon", "default" }, false, 4),
		proj_lvl_crossbow = maxItemModCap("GlobalIncreaseProjectileSkillGemLevelWeapon", { "crossbow", "ranged", "two_hand_weapon", "weapon", "default" }, false, 5),
		melee_lvl_1h = maxItemModCap("GlobalIncreaseMeleeSkillGemLevel", { "one_hand_weapon", "weapon", "default" }, false, 4),
		melee_lvl_2h = maxItemModCap("GlobalIncreaseMeleeSkillGemLevelWeapon", { "two_hand_weapon", "weapon", "default" }, false, 5),
		focus_spell_lvl = maxItemModCap("GlobalIncreaseSpellSkillGemLevel", { "focus", "default" }, false, 2),
		amulet_skill_lvl = maxItemModCap("GlobalIncreaseSpellSkillGemLevel", { "amulet", "default" }, false, 3),
		wand_spell_pct = maxItemModCap("WeaponSpellDamage", { "wand", "default" }, false, 119),
		wand_spell_crit = maxItemModCap("SpellCriticalStrikeChance", { "wand", "default" }, false, 73),
		focus_spell_crit = maxItemModCap("SpellCriticalStrikeChance", { "focus", "default" }, false, 59),
		sceptre_allies_dmg = maxItemModCap("AlliesInPresenceAllDamage", { "sceptre", "default" }, false, 119),
		sceptre_allies_spd = maxItemModCap("AlliesInPresenceIncreasedAttackSpeed", { "sceptre", "default" }, false, 16),
		sceptre_spirit_pct = maxItemModCap("LocalIncreasedSpiritPercent", { "sceptre", "default" }, false, 65),
		ring_life = maxItemModCap("IncreasedLife", { "ring", "default" }, false, 119),
		armour_def_pct_body = maxItemModCap("LocalPhysicalDamageReductionRatingPercent", { "body_armour", "str_armour", "armour", "default" }, false, 110),
		armour_def_pct_slot = maxItemModCap("LocalPhysicalDamageReductionRatingPercent", { "helmet", "str_armour", "armour", "default" }, false, 100),
		flat_es_body = maxItemModCap("LocalEnergyShield", { "body_armour", "int_armour", "armour", "default" }, false, 96),
		flat_es_focus = maxItemModCap("LocalEnergyShield", { "focus", "int_armour", "armour", "default" }, false, 90),
		flat_es_helm = maxItemModCap("LocalEnergyShield", { "helmet", "int_armour", "armour", "default" }, false, 73),
		spirit_body = maxItemModCap("BaseSpirit", { "body_armour", "armour", "default" }, false, 61),
		spirit_amulet = maxItemModCap("BaseSpirit", { "amulet", "default" }, false, 50),
		mana_regen_pct = maxItemModCap("ManaRegeneration", { "ring", "default" }, false, 69),
		helmet_crit = maxItemModCap("CriticalStrikeChance", { "helmet", "default" }, false, 34),
		ring_mana_leech = maxItemModCap("ManaLeechPermyriad", { "ring", "default" }, true, 6.9),
	}

	local esRechargeRatePct = 12.5
	if type(misc.EnergyShieldRechargeBase) == "number" and misc.EnergyShieldRechargeBase > 0 then
		esRechargeRatePct = math.floor(misc.EnergyShieldRechargeBase * 10000 + 0.5) / 100
	elseif type(charConst["energy_shield_recharge_rate_per_minute_%"]) == "number" then
		esRechargeRatePct = math.floor((charConst["energy_shield_recharge_rate_per_minute_%"] / 60) * 100 + 0.5) / 100
	end
	local rawMoveSpeed = misc.PlayerMovementSpeed or charConst["base_speed"] or 37
	local baseMoveSpeed = math.floor((rawMoveSpeed / 10.0) * 100 + 0.5) / 100

	local constantsOut = {
		treeVersion = build.spec.treeVersion or "0_5",
		armourRatio = safeNum(misc.ArmourRatio) > 0 and safeNum(misc.ArmourRatio) or 10,
		maxPlayerPDR = safeNum(misc.DamageReductionCap or charConst["maximum_physical_damage_reduction_%"]) > 0
			and safeNum(misc.DamageReductionCap or charConst["maximum_physical_damage_reduction_%"]) or 90,
		evadeChanceCap = safeNum(misc.EvadeChanceCap or gameConst["DefaultMaxEvadeChancePercent"]) > 0
			and safeNum(misc.EvadeChanceCap or gameConst["DefaultMaxEvadeChancePercent"]) or 95,
		baseBlockCap = safeNum(charConst["object_inherent_base_maximum_block_%_from_ot"]) > 0
			and safeNum(charConst["object_inherent_base_maximum_block_%_from_ot"]) or 50,
		deflectChanceCap = safeNum(misc.DeflectionChanceCap) > 0 and safeNum(misc.DeflectionChanceCap) or 95,
		baseDeflectEffect = safeNum(misc.DeflectEffect or gameConst["BasePercentDamageDeflected"]) > 0
			and safeNum(misc.DeflectEffect or gameConst["BasePercentDamageDeflected"]) or 40,
		maxDeflectEffect = 100,
		baseEsRechargeDelay = safeNum(misc.EnergyShieldRechargeDelay) > 0 and safeNum(misc.EnergyShieldRechargeDelay) or 4.0,
		baseEsRechargeRatePct = esRechargeRatePct,
		baseMoveSpeed = baseMoveSpeed,
		chaosEsDamageMult = 2.0,
		campaignQuestPassives = campaignQuestPassives,
		maxWeaponSetPoints = maxWeaponSetPoints,
		maxAscendancyPoints = 8,
		monsterAccuracyByLevel = monsterAccByLevel,
		modItemCaps = modItemCaps,
	}
	local ok5, err5 = writeJsonFile(cacheDir .. "/constants.json", constantsOut)
	if not ok5 then return dkjson.encode({ ok = false, error = err5 }) end

	-- 6. Curated Tamed Companion Beasts & Bindable Spectres from PoB2 Spectres.lua (100% patch-agnostic)
	-- Cross-check against PoB2's `Export/Minions/SpectreList.txt` (generated by `spectreList.lua` AFTER resolving
	-- GGG's `Data/Balance/SpectreOverrides.dat`), so pre-capture Ambush/statue wrappers (e.g. 16-Spirit
	-- `TerracottaGuardianSceptreAmbush__`) resolve to their true post-capture SpectreOverride entity (`53`-Spirit `TerracottaGuardianSceptre`).
	local validSpectreIds = {}
	local hasSpectreListFile = false
	local slFile = io.open("Export/Minions/SpectreList.txt", "r")
	if slFile then
		local slSection = "all"
		for line in slFile:lines() do
			if line:find("^%-%- Spectres Not Yet Imported %-%-") then
				slSection = "not_imported"
			elseif line:find("^%-%- Duplicate Spectre Names %-%-") then
				slSection = "dup"
			elseif (slSection == "all" or slSection == "dup") and line:find("%-%-%-%-") then
				local mid = line:match("^(Metadata/%S+)")
				if mid then
					validSpectreIds[mid] = true
					hasSpectreListFile = true
				end
			end
		end
		slFile:close()
	end

	local areaLevelByKey = {}
	local earliestMonsterSpawn = {}
	local spawnsByName = {}

	local function buildMinionEntry(mid, mObj)
		local isUniqueBoss = false
		if tostring(mid):find("BossMinion", 1, true) or tostring(mid):match("Minion%d?_?$") then
			isUniqueBoss = true
		else
			for _, skName in ipairs(mObj.skillList or {}) do
				if tostring(skName):find("Unique", 1, true) then
					isUniqueBoss = true
					break
				end
			end
		end
		local mName = mObj.name or mid
		local locs = {}
		local seenLoc = {}
		for _, sl in ipairs(mObj.spawnLocation or {}) do
			local sStr = tostring(sl or "")
			if sStr ~= "" and not seenLoc[sStr] then
				seenLoc[sStr] = true
				table.insert(locs, sStr)
			end
		end
		for _, sl in ipairs(spawnsByName[mName] or {}) do
			if not seenLoc[sl] then
				seenLoc[sl] = true
				table.insert(locs, sl)
			end
		end
		local bestIsMap = nil
		local bestAct = 0
		local bestLvl = 0
		local bestZone = ""
		local function considerSpawn(isMapFlag, actNum, lvlNum, zoneStr)
			if lvlNum <= 0 then return end
			if bestIsMap == nil
				or (bestIsMap and not isMapFlag)
				or (bestIsMap == isMapFlag and (actNum < bestAct or (actNum == bestAct and lvlNum < bestLvl)))
			then
				bestIsMap = isMapFlag
				bestAct = actNum
				bestLvl = lvlNum
				bestZone = zoneStr
			end
		end
		local actDefaultLvl = { [1] = 2, [2] = 16, [3] = 33, [4] = 47, [5] = 55, [6] = 61 }
		for _, loc in ipairs(locs) do
			local zBase, aStr = loc:match("^(.-)%s*%(Act%s*(%d+)%)$")
			if zBase and aStr then
				local aNum = tonumber(aStr) or 0
				if aNum >= 1 and aNum <= 6 then
					local kArea = string.lower(zBase) .. "|" .. tostring(aNum)
					local zLvl = areaLevelByKey[kArea] or actDefaultLvl[aNum] or 65
					considerSpawn(false, aNum, zLvl, zBase .. " (Act " .. tostring(aNum) .. ")")
				end
			elseif string.lower(loc):find("map", 1, true) then
				considerSpawn(true, 7, 65, loc)
			end
		end
		local waHit = earliestMonsterSpawn[mName]
		if waHit then
			considerSpawn(waHit.isMap, waHit.act, waHit.level, waHit.zone)
		end
		return {
			id = mid,
			name = mName,
			monsterCategory = mObj.monsterCategory or "",
			isUniqueBoss = isUniqueBoss,
			damage = safeNum(mObj.damage),
			critChance = safeNum(mObj.critChance),
			attackTime = safeNum(mObj.attackTime),
			life = safeNum(mObj.life),
			companionReservation = safeNum(mObj.companionReservation),
			spectreReservation = safeNum(mObj.spectreReservation),
			skillCount = #(mObj.skillList or {}),
			recommended = false,
			minSpawnAct = bestAct,
			minSpawnLevel = bestLvl,
			minSpawnZone = bestZone,
			spawnLocations = locs,
		}
	end

	local worldAreas = data.worldAreas
	if not worldAreas and LoadModule then
		local okWA, waTbl = pcall(LoadModule, "Data/WorldAreas")
		if okWA and type(waTbl) == "table" then
			worldAreas = waTbl
		end
	end
	areaLevelByKey = {}
	earliestMonsterSpawn = {}
	for _, wa in pairs(worldAreas or {}) do
		local actNum = tonumber(wa.act) or 0
		local lvlNum = tonumber(wa.level) or 0
		local isHo = wa.isHideout == true
		local isMap = (wa.isMap == true) or (actNum > 6)
		local bName = tostring(wa.baseName or wa.name or "")
		if not isHo and lvlNum > 0 and bName ~= "" then
			if not isMap and actNum >= 1 and actNum <= 6 then
				local kArea = string.lower(bName) .. "|" .. tostring(actNum)
				if not areaLevelByKey[kArea] or lvlNum < areaLevelByKey[kArea] then
					areaLevelByKey[kArea] = lvlNum
				end
			end
			local effAct = (not isMap and actNum >= 1 and actNum <= 6) and actNum or 7
			local zLbl = (not isMap and actNum >= 1 and actNum <= 6)
				and (bName .. " (Act " .. tostring(actNum) .. ")")
				or (bName .. " (Maps)")
			for _, monNm in ipairs(wa.monsterVarieties or {}) do
				local prev = earliestMonsterSpawn[monNm]
				if not prev
					or (prev.isMap and not isMap)
					or (prev.isMap == isMap and (effAct < prev.act or (effAct == prev.act and lvlNum < prev.level)))
				then
					earliestMonsterSpawn[monNm] = { isMap = isMap, act = effAct, level = lvlNum, zone = zLbl }
				end
			end
		end
	end
	spawnsByName = {}
	for id in pairs(data.spectres or {}) do
		local m = data.minions and data.minions[id]
		if m and m.name and m.spawnLocation then
			local bucket = spawnsByName[m.name]
			if not bucket then
				bucket = {}
				spawnsByName[m.name] = bucket
			end
			for _, sl in ipairs(m.spawnLocation) do
				local sStr = tostring(sl or "")
				if sStr ~= "" then
					table.insert(bucket, sStr)
				end
			end
		end
	end

	local beastsOut = {}
	local seenBeastIds = {}
	local spectresOut = {}
	local seenSpectreIds = {}
	local spectreOverridesOut = {}
	for id in pairs(data.spectres or {}) do
		local m = data.minions and data.minions[id]
		if m and #(m.skillList or {}) > 0 then
			local ef = m.extraFlags or {}
			local isRecBeast = ef.recommendedBeast == true
			local isRecSpec = ef.recommendedSpectre == true
			local mCatLow = string.lower(tostring(m.monsterCategory or ""))
			if safeNum(m.attackTime) > 0.05 and (isRecBeast or (mCatLow == "beast" and safeNum(m.companionReservation) > 0)) and not seenBeastIds[id] then
				seenBeastIds[id] = true
				local bEntry = buildMinionEntry(id, m)
				bEntry.recommended = isRecBeast
				table.insert(beastsOut, bEntry)
			end
			if isRecSpec or safeNum(m.spectreReservation) > 0 then
				local specId = id
				local specMinion = m
				if hasSpectreListFile and not validSpectreIds[id] then
					local bestAltId = nil
					for candId in pairs(data.spectres or {}) do
						if validSpectreIds[candId] then
							local candM = data.minions and data.minions[candId]
							if candM and candM.name == m.name then
								if not bestAltId or #candId < #bestAltId or (#candId == #bestAltId and candId < bestAltId) then
									bestAltId = candId
								end
							end
						end
					end
					if bestAltId then
						spectreOverridesOut[id] = bestAltId
						specId = bestAltId
						specMinion = data.minions[bestAltId]
					else
						specId = nil
						specMinion = nil
					end
				end
				if specId and specMinion and not seenSpectreIds[specId] and safeNum(specMinion.spectreReservation) > 0 and safeNum(specMinion.attackTime) > 0.05 then
					local sEntry = buildMinionEntry(specId, specMinion)
					sEntry.recommended = isRecSpec or ((specMinion.extraFlags and specMinion.extraFlags.recommendedSpectre) == true)
					if sEntry.recommended or not sEntry.isUniqueBoss then
						seenSpectreIds[specId] = true
						table.insert(spectresOut, sEntry)
					end
				end
			end
		end
	end
	table.sort(beastsOut, function(a, b)
		if a.recommended ~= b.recommended then return a.recommended end
		return a.id < b.id
	end)
	table.sort(spectresOut, function(a, b)
		if a.recommended ~= b.recommended then return a.recommended end
		return a.id < b.id
	end)
	local ok6, err6 = writeJsonFile(cacheDir .. "/beasts_spectres.json", {
		treeVersion = build.spec.treeVersion or "0_5",
		beasts = beastsOut,
		spectres = spectresOut,
		spectreOverrides = spectreOverridesOut,
	})
	if not ok6 then return dkjson.encode({ ok = false, error = err6 }) end

	return dkjson.encode({
		ok = true,
		treeVersion = build.spec.treeVersion,
		counts = {
			classes = #classesOut,
			activeGems = #activeGems,
			supportGems = #supportGems,
			bases = #basesOut,
			uniques = #uniquesOut,
			beasts = #beastsOut,
			spectres = #spectresOut,
			modItemCaps = 31,
		},
	})
end

-- Match the reservation and applied curse on the same socket group. The
-- active skill list can contain skills evaluated for another weapon set.
local function blasphemyPayload(env, group, out)
	local result = {}
	if not env or not env.player or safeNum(out.SpiritUnreserved) < 0
		or env.modDB:Flag(nil, "CannotApplyCurses") then return result end
	local reserved = false
	for _, skill in ipairs(env.player.activeSkillList or {}) do
		if skill.socketGroup == group and skill.actor == env.player then
			if skill.skillTypes[SkillType.IsBlasphemy] then
				reserved = safeNum(skill.skillData.SpiritReservedBase) > 0
			elseif skill.skillTypes[SkillType.Aura] and skill.skillTypes[SkillType.AppliesCurse] then
				local ge = skill.activeEffect.grantedEffect
				for _, slot in ipairs(env.curseSlots or {}) do
					if slot.fromPlayer and not slot.isMark and slot.name == ge.name then
						result[ge.name] = true
					end
				end
			end
		end
	end
	return reserved and result or {}
end

-- Read effective Spirit already reserved by this specific active totem.
-- The charge waiver cannot be inferred from free Spirit or a socket label.
local function activeTotemReservation(env)
    if not env or not env.player or not env.modDB:Flag(nil, "AncestralBond") then return end
    local grp = build.skillsTab.socketGroupList[tonumber(build.mainSocketGroup) or 1]
    if not grp or grp.enabled == false then return end
    for _, skill in ipairs(env.player.activeSkillList or {}) do
        if skill.actor == env.player and skill.socketGroup == grp and not skill.disableReason
            and skill.skillTypes[SkillType.SummonsTotem] and skill.skillTypes[SkillType.RequiresCharges] then
            local paid = safeNum(skill.skillData.SpiritReservedBase)
            local ge = skill.activeEffect.grantedEffect
            for _, gem in ipairs(grp.gemList or {}) do
                if paid > 0 and gem.enabled ~= false and gem.gemData and gem.gemData.grantedEffect == ge then
                    local mods, cfg = skill.skillModList, skill.skillCfg
                    local action = safeNum(env.player.output and env.player.output.ActionSpeedMod or 1)
                    local speed = calcLib.mod(mods, cfg, "TotemPlacementSpeed") * (action > 0 and action or 1)
                    return { name = ge.name, reserved = paid, count = tonumber(gem.count) or 1,
                        duration = safeNum(mods:Sum("BASE", cfg, "TotemDuration")) * calcLib.mod(mods, cfg, "TotemDuration"),
                        placement = safeNum(mods:Sum("BASE", cfg, "TotemPlacementTime")) / math.max(0.01, speed) }
                end
            end
        end
    end
end

-- Stacks that the calculator assumes when nobody enters a number. A build has to earn them, so the engine starts at none.
local UNEARNED_DEFAULTS = {
	"multiplierDarkWhisper", "multiplierLeviathanScale", "multiplierSacrificialFlame",
	"demonFormStacks", "multiplierSwarmsAdvance",
	"decayInflictedPerSecond", "decayConsumed", "heraldOfChayulaDecay",
}
local UNVERIFIED_XML_FLAGS = {
	"Unbound", "conditionInfusionConsumedRecently", "conditionHaveFireInfusion",
	"conditionCollectedFireInfusionInPast8Sec", "firestormFireInfused",
	"conditionEnemyAlwaysDecayed",
}
local function dropUnearnedDefaults(explicitInput)
	local set = build.configTab.configSets[build.configTab.activeConfigSetId]
	for _, name in ipairs(UNEARNED_DEFAULTS) do
		set.placeholder[name] = 0
		if explicitInput == nil and (name == "decayInflictedPerSecond" or name == "heraldOfChayulaDecay") then
			set.input[name] = 0
		end
	end
	-- PoB2 defaults inDemonForm=true at 0 Demonflame stacks (free +25-35% Cast Speed & Condition:Shapeshifted with 0 degen).
	-- Clear it unless explicitly requested in spec.config / patch.config.
	if not (explicitInput and explicitInput["inDemonForm"] == true) then
		set.input["inDemonForm"] = false
		set.placeholder["inDemonForm"] = false
	end
	-- PoB2 defaults purpleFlameStacks=10 (free +70%-150% Extra Chaos on omitted XML inputs).
	-- Clear it unless explicitly provided in spec.config / patch.config.
	if not (explicitInput and explicitInput["purpleFlameStacks"] ~= nil) then
		set.input["purpleFlameStacks"] = 0
		set.placeholder["purpleFlameStacks"] = 0
	end
	-- External XML imports (explicitInput == nil) must not sneak unverified Unbound / Fire-Infusion flags past Official scoring.
	if explicitInput == nil then
		for _, flagName in ipairs(UNVERIFIED_XML_FLAGS) do
			set.input[flagName] = false
		end
	end
end

-- Evasion, damage taken, Deflection and attack/cast speed in the four seconds after a hit.
-- The calculator assumes nobody hit or deflected the character yet.
-- The first two and fourth are shares of the shown values. Deflection is nil when nothing changes.
local function afterAHit(modDB, out, mainSkill)
	if not modDB then return 1, 1, nil, 1 end
	local hitAlready = modDB:Flag(nil, "Condition:BeenHitRecently")
	local deflAlready = modDB:Flag(nil, "Condition:DeflectedRecently")
	if hitAlready and deflAlready then return 1, 1, nil, 1 end
	local skillModList = mainSkill and mainSkill.skillModList
	local skillCfg = mainSkill and mainSkill.skillCfg
	local speedModDB = skillModList or modDB
	local function values()
		local spd = skillCfg and calcLib.mod(speedModDB, skillCfg, "Speed") or 1
		return calcLib.mod(modDB, nil, "Evasion", "ArmourAndEvasion", "Defences"),
			calcLib.mod(modDB, nil, "DamageTaken"),
			spd
	end
	local evasion, taken, speedBefore = values()
	local alwaysBefore = modDB:Flag(nil, "AlwaysDeflect")
	local oldHit = modDB.conditions.BeenHitRecently
	local oldDefl = modDB.conditions.DeflectedRecently
	local oldSkillHit = (skillModList and skillModList ~= modDB and skillModList.conditions) and skillModList.conditions.BeenHitRecently or nil
	if not hitAlready then
		modDB.conditions.BeenHitRecently = true
		if skillModList and skillModList ~= modDB and skillModList.conditions then
			skillModList.conditions.BeenHitRecently = true
		end
	end
	if not deflAlready and (alwaysBefore or safeNum(out.DeflectChance) > 0) then
		modDB.conditions.DeflectedRecently = true
	end
	local hitEvasion, hitTaken, speedAfter = values()
	local alwaysAfter = modDB:Flag(nil, "AlwaysDeflect")
	modDB.conditions.BeenHitRecently = oldHit
	modDB.conditions.DeflectedRecently = oldDefl
	if skillModList and skillModList ~= modDB and skillModList.conditions then
		skillModList.conditions.BeenHitRecently = oldSkillHit
	end
	local share = evasion > 0 and hitEvasion / evasion or 1
	local takenShare = taken > 0 and hitTaken / taken or 1
	local speedShare = speedBefore > 0 and speedAfter / speedBefore or 1
	local chance
	local lost = safeNum(out.Evasion) * (1 - share) * modDB:Sum("BASE", nil, "EvasionGainAsDeflection") / 100
	if alwaysBefore and not alwaysAfter and safeNum(out.DeflectChance) >= 100 then
		-- PoB2 CalcDefence bakes `1 - DeflectEffect/100` into MaxHit & TotalEHP when AlwaysDeflect is active
		-- (e.g. Bait and Switch). After a deflected hit, AlwaysDeflect drops and only rating-based Deflect remains.
		local defEff = safeNum(out.DeflectEffect)
		if defEff <= 0 then defEff = 40 end
		local bakedMult = math.max(0.05, 1 - defEff / 100)
		takenShare = takenShare / bakedMult
		local accuracy = round(calcLib.val(build.calcsTab.mainEnv.enemyDB, "Accuracy"))
		local rating = safeNum(out.DeflectionRating) - lost * calcLib.mod(modDB, nil, "DeflectionRating")
		local deflect = build.calcsTab.calcs.deflectChance
		local afterDef = deflect(math.max(0, rating), accuracy)
		if modDB:Flag(nil, "DeflectIsLucky") then
			local p = 1 - afterDef / 100
			afterDef = (1 - p * p) * 100
		end
		chance = afterDef
	elseif lost ~= 0 and safeNum(out.DeflectChance) > 0 and out.DeflectChance < 100 then
		local accuracy = round(calcLib.val(build.calcsTab.mainEnv.enemyDB, "Accuracy"))
		local rating = safeNum(out.DeflectionRating) - lost * calcLib.mod(modDB, nil, "DeflectionRating")
		local deflect = build.calcsTab.calcs.deflectChance
		local before, after = deflect(out.DeflectionRating, accuracy), deflect(math.max(0, rating), accuracy)
		chance = before > 0 and out.DeflectChance * after / before or 0
	end
	return share, takenShare, chance, speedShare
end

-- What a hit deals after the projectile chained or forked, as a share of the first hit (Chain III: 40% less).
local function laterHitShare(skill, stat)
	local mods, cfg = skill and skill.skillModList, skill and skill.skillCfg
	local values = mods and cfg and mods.actor and mods.actor.output
	if not values then return 1 end
	local hit = setmetatable({ flags = bit.bor(cfg.flags or 0, ModFlag.Hit) }, { __index = cfg })
	local old = values[stat]
	values[stat] = 0
	local first = mods:More(hit, "Damage")
	values[stat] = 1
	local later = mods:More(hit, "Damage")
	values[stat] = old
	return first > 0 and later / first or 1
end

-- The average hit of another skill in the main group, which the shown skill sets off.
local function hitBeside(id, conditions)
	local group = build.skillsTab.socketGroupList[build.mainSocketGroup or 1]
	for i, skill in ipairs(group and group.displaySkillList or {}) do
		if skill.activeEffect.grantedEffect.id == id then
			local shown = group.mainActiveSkill
			group.mainActiveSkill = i
			local out = build.calcsTab:GetMiscCalculator()({ conditions = conditions }, false)
			group.mainActiveSkill = shown
			return safeNum(out.AverageDamage)
		end
	end
	return 0
end

-- Doedre's Undoing lets a curse spawn toads. Path of Building lists 4 of them a second for each area, whatever the client's
-- limit of 4 living toads and the activation delay of the curse say, and charges nothing for the curse. Return what the
-- engine needs to price them itself. The curse stays the main skill, the toads are only its damage.
local function toadCurse(skill, out)
	local effect = skill and skill.activeEffect and skill.activeEffect.grantedEffect
	if not effect or effect.id ~= TOADS then return end
	local uuid = skill.skillData and skill.skillData.triggerSourceUUID
	local cached = uuid and GlobalCache.cachedData[build.calcsTab.mainEnv.mode][uuid]
	local curse = cached and cached.Env.player.output or {}
	local interval = skill.skillModList:Sum("BASE", skill.skillCfg, "ToadSpawnInterval") / 1000
	local cascade = false
	for _, link in ipairs(cached and cached.ActiveSkill.effectList or {}) do
		cascade = cascade or link.grantedEffect.id == "SupportSpellCascadePlayer"
	end
	local name = cached and cached.ActiveSkill.activeEffect.grantedEffect.name or ""
	local limit = cached and (cached.ActiveSkill.skillData.curseZoneLimit or 1)
		+ cached.ActiveSkill.skillModList:Sum("BASE", cached.ActiveSkill.skillCfg, "SkillLimit", "AdditionalSkillLimit")
	local others = 0
	for _, slot in ipairs(build.calcsTab.mainEnv.curseSlots or {}) do
		if not slot.isMark and slot.name ~= name then others = others + 1 end
	end
	return {
		curse = name, areaLimit = safeNum(limit), otherCurses = others,
		usesChaos = not cached or cached.ActiveSkill.skillTypes[SkillType.Chaos] or false,
		areas = safeNum(out.Speed) * interval, castRate = safeNum(cached and cached.Speed),
		duration = safeNum(curse.Duration), delay = safeNum(curse.CurseDelay),
		manaCost = safeNum(curse.ManaCost), lifeCost = safeNum(curse.LifeCost), esCost = safeNum(curse.ESCost),
		lifePercentCost = safeNum(curse.LifePercentCost), dps = safeNum(out.TotalDPS),
		doomHit = cascade and hitBeside(DOOM) or 0,
	}
end

-- Elemental Discharge on the main skill: the average blast after it consumed an Ignite. Path of Building leaves it to a
-- check box whether anything was consumed. The box stays empty and the engine pays for the Ignite.
local function igniteDischarge()
	return hitBeside("TriggeredElementalDischargePlayer", { "IgniteConsumed" })
end

local function modHasEnemyInPresenceTag(mod)
	if type(mod) ~= "table" then return false end
	for j = 1, #mod do
		local tag = mod[j]
		if type(tag) == "table" and (tag.var == "EnemyInPresence" or tag.effectCond == "EnemyInPresence") and not tag.neg then
			return true
		end
	end
	return false
end

local _PRESENCE_PLAYER_OFFENSE_MODS = {
	"EnemyLightningResistEqualToYours",
	"ElementalDamageUsesLowestResistance",
	"Damage",
	"PhysicalDamage",
	"ElementalDamage",
	"FireDamage",
	"ColdDamage",
	"LightningDamage",
	"ChaosDamage",
	"CritChance",
	"CritMultiplier",
	"Penetration",
	"FirePenetration",
	"ColdPenetration",
	"LightningPenetration",
	"ChaosPenetration",
	"IgniteMagnitude",
	"AilmentMagnitude",
}

local function isOffensivePresenceEnemyMod(inner)
	if type(inner) ~= "table" or type(inner.name) ~= "string" then return false end
	local nm = inner.name
	if nm:match("^%a+Exposure$")
		or nm == "ElementalDamageUsesLowestResistance"
		or nm == "Condition:LowLife"
		or nm == "Condition:Intimidated"
		or nm == "Condition:Blinded"
		or nm == "Condition:Hindered"
		or nm == "LifeReservationPercent"
		or nm:match("CriticalWeakness")
	then
		return true
	end
	if nm:match("Resist$") then
		if inner.type == "OVERRIDE" then
			return (tonumber(inner.value) or 0) <= 0
		end
		return (tonumber(inner.value) or 0) < 0
	end
	if nm == "ActionSpeed" or nm == "LifeRegen" then
		return (tonumber(inner.value) or 0) < 0
	end
	if nm:match("DamageTaken$") then
		return (tonumber(inner.value) or 0) > 0
	end
	return false
end

-- Detects ALL offensive EnemyInPresence modifiers (Exposure, Xoph's Blood -FireRes,
-- The Coming Calamity 0 EleRes, Original Sin 0 ChaosRes, Doryani's Prototype, Sacred Flame,
-- The Deepest Tower LowLife, Perfidy Intimidated, Blood Price LifeReservation, hit damage in presence).
local function hasPresenceOffense(modDB)
	local db = modDB
	while db do
		local mods = db.mods
		if mods then
			local ems = mods.EnemyModifier
			if ems then
				for i = 1, #ems do
					local em = ems[i]
					local val = em and em.value
					local inner = val and val.mod
					if inner and (modHasEnemyInPresenceTag(em) or modHasEnemyInPresenceTag(inner))
						and isOffensivePresenceEnemyMod(inner)
					then
						return true
					end
				end
			end
			for k = 1, #_PRESENCE_PLAYER_OFFENSE_MODS do
				local mList = mods[_PRESENCE_PLAYER_OFFENSE_MODS[k]]
				if mList then
					for i = 1, #mList do
						if modHasEnemyInPresenceTag(mList[i]) then
							return true
						end
					end
				end
			end
		end
		db = db.parent
	end
	return false
end

-- Returns (trinityLevel, trinityGain) for an active, enabled, Spirit-funded Trinity on the current weapon set.
-- Returns (0, 0) if Trinity is absent, disabled, on an inactive weapon set, fails requirements, or Spirit < 0.
local function activeTrinityInfo(mainEnv, out, activeWs)
	if not mainEnv or not mainEnv.player or safeNum(out and out.SpiritUnreserved) < 0 then
		return 0, 0
	end
	local bestLevel, bestGain = 0, 0
	for _, skill in ipairs(mainEnv.player.activeSkillList or {}) do
		local eff = skill and skill.activeEffect
		local ge = eff and eff.grantedEffect
		local grp = skill and skill.socketGroup
		if ge and ge.id == "TrinityPlayer"
			and grp and grp.enabled ~= false
			and (not activeWs or grp["set" .. activeWs] ~= false)
			and not skill.disableReason
			and not (skill.skillFlags and skill.skillFlags.disable)
		then
			local lvl = tonumber(eff.level) or 0
			local ss = (ge.statSets and ge.statSets[1]) or eff.statSet
			local gain = 0
			if ss then
				local okS, stVals = pcall(calcLib.buildSkillInstanceStats, eff, ge, ss, mainEnv.useAltGemQualityStats)
				if okS and type(stVals) == "table" then
					gain = safeNum(stVals.trinity_resonance_to_grant)
				end
			end
			if lvl > bestLevel then
				bestLevel = lvl
				bestGain = gain
			end
		end
	end
	return bestLevel, bestGain
end

local _EXPOSURE_SUPPORT_SOURCES = {
	["Skill:SupportFireExposurePlayer"] = true,
	["Skill:SupportColdExposurePlayer"] = true,
	["Skill:SupportLightningExposurePlayer"] = true,
	["Skill:ExposingCryPlayer"] = true,
}

-- True if any non-Exposure-support, non-Exposing-Cry source (passive, item, ascendancy, or native skill)
-- can inflict Elemental Exposure via ExposureChance / InflictExposure.
local function hasNativeExposureSource(mainEnv, modDB)
	local names = { "FireExposureChance", "ColdExposureChance", "LightningExposureChance", "InflictExposure" }
	if modDB then
		for _, nm in ipairs(names) do
			local db = modDB
			while db do
				local ml = db.mods and db.mods[nm]
				if ml then
					for i = 1, #ml do
						local m = ml[i]
						if m and not _EXPOSURE_SUPPORT_SOURCES[m.source] then
							if (nm == "InflictExposure" and m.type == "FLAG" and m.value)
								or (nm ~= "InflictExposure" and m.type == "BASE" and (tonumber(m.value) or 0) > 0)
							then
								return true
							end
						end
					end
				end
				db = db.parent
			end
		end
	end
	for _, skill in ipairs(mainEnv and mainEnv.player and mainEnv.player.activeSkillList or {}) do
		local ge = skill and skill.activeEffect and skill.activeEffect.grantedEffect
		if ge and ge.id ~= "ExposingCryPlayer"
			and not skill.disableReason
			and not (skill.skillFlags and skill.skillFlags.disable)
			and skill.skillModList and skill.skillModList.mods
		then
			for _, nm in ipairs(names) do
				local ml = skill.skillModList.mods[nm]
				if ml then
					for i = 1, #ml do
						local m = ml[i]
						if m and not _EXPOSURE_SUPPORT_SOURCES[m.source] then
							if (nm == "InflictExposure" and m.type == "FLAG" and m.value)
								or (nm ~= "InflictExposure" and m.type == "BASE" and (tonumber(m.value) or 0) > 0)
							then
								return true
							end
						end
					end
				end
			end
		end
	end
	return false
end

-- Probe Sunder's StatSet 2 (SunderShockwavePlayer) directly so experimental shockwave pack damage
-- reflects Armour mitigation and missing melee scaling rather than a hardcoded 0.40 ratio.
local function sunderShockwaveHit(activeGe, activeSsIdx)
	if not (activeGe and activeGe.id == "SunderPlayer" and activeSsIdx == 1 and activeGe.statSets and activeGe.statSets[2]) then
		return 0
	end
	local mainIdx = tonumber(build.mainSocketGroup) or 1
	local grp = build.skillsTab and build.skillsTab.socketGroupList and build.skillsTab.socketGroupList[mainIdx]
	local g1 = grp and grp.gemList and grp.gemList[1]
	if not g1 then return 0 end
	local savedSet, savedCalcs = g1.statSet, g1.statSetCalcs
	local alt = { [activeGe.id] = 2 }
	g1.statSet, g1.statSetCalcs = alt, alt
	local ok, other = pcall(function()
		local calcsMod = build.calcsTab and build.calcsTab.calcs
		if calcsMod and calcsMod.initEnv and calcsMod.perform then
			local cached = build.calcsTab.mainEnv and build.calcsTab.mainEnv._engineCachedDBs
			local sEnv = calcsMod.initEnv(build, "CALCULATOR", { mainSocketGroup = mainIdx }, cached and {
				cachedPlayerDB = cached[1],
				cachedEnemyDB = cached[2],
				cachedMinionDB = cached[3],
			} or nil)
			calcsMod.perform(sEnv, true)
			return sEnv.player and sEnv.player.output
		end
		local cf = build.calcsTab and build.calcsTab:GetMiscCalculator()
		return cf and cf({ mainSocketGroup = mainIdx }, false, nil, true) or nil
	end)
	g1.statSet, g1.statSetCalcs = savedSet, savedCalcs
	return (ok and other) and safeNum(other.AverageDamage) or 0
end

local function secondaryTotemSpiritReserved(mainEnv, grp, out)
	if not (mainEnv and mainEnv.player and mainEnv.modDB and mainEnv.modDB:Flag(nil, "AncestralBond")) then
		return 0
	end
	if safeNum(out and out.SpiritUnreserved) < 0 then
		return 0
	end
	for _, skill in ipairs(mainEnv.player.activeSkillList or {}) do
		if skill.actor == mainEnv.player and skill.socketGroup == grp and not skill.disableReason
			and not (skill.skillFlags and skill.skillFlags.disable)
			and skill.skillTypes and skill.skillTypes[SkillType.SummonsTotem]
			and skill.skillTypes[SkillType.RequiresCharges]
		then
			local paid = safeNum(skill.skillData and skill.skillData.SpiritReservedBase)
			if paid > 0 then
				return paid
			end
		end
	end
	return 0
end

local function isSpiritReservationGem(g)
	local ge = (g and g.gemData and g.gemData.grantedEffect) or (g and g.grantedEffect)
	if not ge then return false end
	if SkillType and ge.skillTypes and ge.skillTypes[SkillType.HasReservation] then
		return true
	end
	local lvls = ge.levels
	if type(lvls) == "table" then
		local l = lvls[tonumber(g.level) or 1] or lvls[1]
		if type(l) == "table" and safeNum(l.spiritReservationFlat) > 0 then
			return true
		end
	end
	return false
end

local function collectActiveBuffs(mainEnv, out, activeWs, allowDemonMagusSpells)
	local activeBuffs, blasphemyCurses = {}, {}
	local spiritUnreserved = safeNum(out and out.SpiritUnreserved)
	local enabledByGroupGem, disabledByGroupGem = {}, {}
	for _, sk in ipairs(mainEnv and mainEnv.player and mainEnv.player.activeSkillList or {}) do
		local grp = sk and sk.socketGroup
		local eff = sk and sk.activeEffect
		local src = eff and eff.srcInstance
		if grp and src then
			local key = tostring(grp) .. "|" .. tostring(src)
			if sk.disableReason ~= nil or (sk.skillFlags and sk.skillFlags.disable) then
				disabledByGroupGem[key] = true
			else
				enabledByGroupGem[key] = true
			end
		end
	end
	local seenBuffs = {}
	if build.skillsTab and build.skillsTab.socketGroupList then
		for _, grp in ipairs(build.skillsTab.socketGroupList) do
			if grp.enabled ~= false and grp["set" .. activeWs] ~= false then
				local first = grp.gemList and grp.gemList[1]
				local aura = first and first.enabled ~= false and first.gemData and first.gemData.grantedEffectId == "BlasphemyPlayer"
				local isBlockedMagus = (not allowDemonMagusSpells) and first and first.enabled ~= false
					and first.gemData and first.gemData.grantedEffectId == "DemonMagusPlayer"
				local payload = aura and blasphemyPayload(mainEnv, grp, out)
				for _, g in ipairs(grp.gemList or {}) do
					if g.enabled ~= false then
						local isSupport = g.gemData and g.gemData.grantedEffect and g.gemData.grantedEffect.support
						local gKey = tostring(grp) .. "|" .. tostring(g)
						local skillDisabled = (not isSupport) and disabledByGroupGem[gKey] and not enabledByGroupGem[gKey]
						local spiritBlocked = (not isSupport) and spiritUnreserved < -1e-4 and isSpiritReservationGem(g)
						local gname = g.nameSpec or (g.gemData and g.gemData.name)
						if not skillDisabled and not spiritBlocked then
							if payload and payload[gname] then
								table.insert(blasphemyCurses, gname)
							end
							if isBlockedMagus and g ~= first and not isSupport then
								-- Do not leak auto-enabled Demon Magus curses/buffs into activeBuffs while unverified.
							elseif (not allowCovenantBuff) and gname and COVENANT_BUFF_NAMES[gname] then
								-- Unverified Covenant GlobalEffect buffs are suppressed in Official mode.
							elseif gname and not seenBuffs[gname] and (not payload or (next(payload) and
								(g == first or payload[gname] or isSupport))) then
								seenBuffs[gname] = true
								table.insert(activeBuffs, gname)
							end
						end
					end
				end
			end
		end
	end
	return activeBuffs, blasphemyCurses
end

local function collectGhostDanceInfo(mainEnv, out)
	if safeNum(out and out.SpiritUnreserved) < -1e-4 then
		return 0, 0
	end
	for _, sk in ipairs(mainEnv and mainEnv.player and mainEnv.player.activeSkillList or {}) do
		local effect = sk and sk.activeEffect
		if effect and effect.grantedEffect and effect.grantedEffect.id == "GhostDancePlayer"
			and not sk.disableReason and not (sk.skillFlags and sk.skillFlags.disable)
			and effect.statSet
		then
			local baseMs, maxStacks = 10100, 3
			if calcLib and calcLib.buildSkillInstanceStats then
				local okV, vals = pcall(
					calcLib.buildSkillInstanceStats,
					effect,
					effect.grantedEffect,
					effect.statSet.statSet or effect.statSet,
					mainEnv.useAltGemQualityStats
				)
				if okV and type(vals) == "table" then
					local bm = safeNum(vals.base_cooldown_modifiable_repeat_interval_ms)
					if bm > 0 then baseMs = bm end
					local ms = math.floor(safeNum(vals.ghost_dance_max_stacks))
					if ms > 0 then maxStacks = ms end
				end
			end
			local cdRate = 1.0
			if sk.skillModList and calcLib and calcLib.mod then
				local okC, cr = pcall(calcLib.mod, sk.skillModList, sk.skillCfg, "CooldownRecovery")
				if okC and type(cr) == "number" and cr > 0 then
					cdRate = cr
				end
			end
			local interval = (baseMs / 1000.0) / math.max(0.1, cdRate)
			return interval, math.max(1, maxStacks)
		end
	end
	return 0, 0
end

local function parseCritWeakLine(line, outTbl)
	local low = string.lower(string.gsub(tostring(line or ""), "{[^}]*}", ""))
	if not string.find(low, "critical weakness", 1, true) then
		return
	end
	local markN = string.match(low, "apply (%d+) critical weakness to enemies when consuming a mark")
	if markN then
		outTbl.markStacks = math.max(outTbl.markStacks, tonumber(markN) or 0)
		return
	end
	local spellN = string.match(low, "critical hits with spells apply (%d+) stacks? of critical weakness")
	if spellN then
		outTbl.spellCritStacks = math.max(outTbl.spellCritStacks, tonumber(spellN) or 0)
		return
	end
	local presDur = string.match(low, "every second, inflicts critical weakness on enemies in your presence for (%d+) seconds?")
	if presDur then
		outTbl.presenceStacks = math.max(outTbl.presenceStacks, math.min(10, tonumber(presDur) or 0))
		return
	end
	if string.find(low, "enemies in your presence gain critical weakness every second", 1, true) then
		outTbl.presenceStacks = math.max(outTbl.presenceStacks, 8)
		return
	end
	local perSec = string.match(low, "applies critical weakness to enemies every ([%d%.]+) seconds?")
	if perSec then
		local p = tonumber(perSec) or 0
		if p > 0 then
			outTbl.presenceStacks = math.max(outTbl.presenceStacks, math.min(10, math.max(1, math.floor(4.0 / p))))
		end
		return
	end
	if string.find(low, "inflicts critical weakness on hit", 1, true)
		or string.find(low, "inflict critical weakness on hit", 1, true)
		or string.find(low, "apply critical weakness on hit", 1, true)
	then
		outTbl.onHit = true
		return
	end
end

local function collectCriticalWeaknessSources(mainEnv, mainSkill, activeItemList, activeWs)
	local src = { onHit = false, markStacks = 0, presenceStacks = 0, spellCritStacks = 0 }
	local seenNodes = {}
	for id, node in pairs(build.spec and build.spec.allocNodes or {}) do seenNodes[id] = node end
	for id in pairs(mainEnv and mainEnv.grantedPassives or {}) do seenNodes[id] = build.spec and build.spec.tree and build.spec.tree.nodes[id] end
	for _, node in pairs(seenNodes) do
		if type(node) == "table" and ((node.allocMode or 0) == 0 or node.allocMode == activeWs) then
			for _, ln in ipairs(node.sd or {}) do
				parseCritWeakLine(ln, src)
			end
		end
	end
	for _, item in pairs(activeItemList or {}) do
		if type(item) == "table" then
			for _, key in ipairs({ "implicitModLines", "explicitModLines", "enchantModLines", "scourgeModLines", "crucibleModLines" }) do
				for _, ml in ipairs(item[key] or {}) do
					parseCritWeakLine(type(ml) == "table" and ml.line or ml, src)
				end
			end
		end
	end
	local customText = build.configTab and build.configTab.input and build.configTab.input.customMods
	if type(customText) == "string" and customText ~= "" then
		for ln in string.gmatch(customText, "[^\r\n]+") do
			parseCritWeakLine(ln, src)
		end
	end
	-- Active Malice aura grants Critical Weakness inside Presence at its gem-level pulse interval & duration.
	for _, sk in ipairs(mainEnv and mainEnv.player and mainEnv.player.activeSkillList or {}) do
		local eff = sk and sk.activeEffect
		local ge = eff and eff.grantedEffect
		if ge and ge.id == "MalicePlayer" and not sk.disableReason and not (sk.skillFlags and sk.skillFlags.disable) then
			local durMs, periodMs = 4000, 700
			if eff.statSet and calcLib and calcLib.buildSkillInstanceStats then
				local okM, vals = pcall(
					calcLib.buildSkillInstanceStats,
					eff,
					ge,
					eff.statSet.statSet or eff.statSet,
					mainEnv.useAltGemQualityStats
				)
				if okM and type(vals) == "table" then
					local dm = safeNum(vals.base_skill_effect_duration)
					if dm > 0 then durMs = dm end
					local pm = safeNum(vals.critical_chance_against_aura_apply_brittle_every_x_ms)
					if pm > 0 then periodMs = pm end
				end
			end
			local mStacks = math.min(10, math.max(1, math.floor(durMs / math.max(50, periodMs))))
			src.presenceStacks = math.max(src.presenceStacks, mStacks)
		end
	end
	-- Skill-local on-hit ApplyCriticalWeakness on the ACTIVE main skill ONLY (never Clear / Set-2 / utility skills).
	if mainSkill and mainSkill.skillModList and mainSkill.skillModList.mods then
		local cwMods = mainSkill.skillModList.mods.ApplyCriticalWeakness
		if type(cwMods) == "table" then
			for _, m in ipairs(cwMods) do
				local mSrc = tostring(m and m.source or "")
				if string.sub(mSrc, 1, 6) == "Skill:" and mSrc ~= "Skill:MalicePlayer"
					and not string.find(string.lower(mSrc), "mark", 1, true)
				then
					src.onHit = true
					break
				end
			end
		end
	end
	return src
end

local function earthshatterExplosionDamage(ge, g1, gwSsIdx, gIdx, evalWitnessGroup, gOut)
	if not (ge and ge.id == "EarthshatterPlayer") then
		return 0
	end
	if gwSsIdx == 2 then
		return safeNum(gOut and gOut.AverageDamage)
	end
	if not (ge.statSets and ge.statSets[2]) then
		return 0
	end
	local savedSet, savedCalcs = g1.statSet, g1.statSetCalcs
	local alt = { [ge.id] = 2 }
	g1.statSet, g1.statSetCalcs = alt, alt
	local ok, other = pcall(evalWitnessGroup, gIdx, true)
	g1.statSet, g1.statSetCalcs = savedSet, savedCalcs
	return (ok and other) and safeNum(other.AverageDamage) or 0
end

-- Trinity builds Affinity for the highest elemental type of each of the player's own hits.
-- Exclude proxy skills (Totem / Trap / Mine / Minion) and fakeHit skills (Flame Wall) — they are NOT "your Hits".
-- Prefer pre-resistance StoredHitMin/Max so enemy resistances (e.g. Pinnacle 24/0/12) are not baked in.
local function buildElementRolls(skOut, mainSkill, mainGe)
	local rolls = {}
	local skFlags = (mainSkill and mainSkill.skillFlags) or {}
	local skTypes = (mainSkill and mainSkill.skillTypes) or {}
	local isProxyOrFake = (skFlags.totem == true)
		or (skFlags.trap == true)
		or (skFlags.mine == true)
		or (skFlags.minion == true)
		or (skFlags.minionSkill == true)
		or (skFlags.fakeHit == true)
		or (SkillType ~= nil and (
			skTypes[SkillType.SummonsTotem] == true
			or skTypes[SkillType.UsedByTotem] == true
			or skTypes[SkillType.ThrowsTrap] == true
			or skTypes[SkillType.TriggeredByTrap] == true
			or skTypes[SkillType.Minion] == true
			or skTypes[SkillType.CreatesMinion] == true
		))
		or (mainGe ~= nil and mainGe.id == "FlameWallPlayer")
	if isProxyOrFake then
		return rolls
	end
	for _, dtype in ipairs({ "Fire", "Cold", "Lightning" }) do
		local sMinKey, sMaxKey = dtype .. "StoredHitMin", dtype .. "StoredHitMax"
		local hand = (safeNum(skOut[sMaxKey]) > 0 and skOut)
			or (skOut.MainHand and safeNum(skOut.MainHand[sMaxKey]) > 0 and skOut.MainHand)
			or (skOut.OffHand and safeNum(skOut.OffHand[sMaxKey]) > 0 and skOut.OffHand)
		if hand then
			rolls[dtype] = { safeNum(hand[sMinKey]), safeNum(hand[sMaxKey]) }
		else
			local fallback = (safeNum(skOut[dtype .. "Max"]) > 0 and skOut) or skOut.MainHand or skOut.OffHand or skOut
			rolls[dtype] = { safeNum(fallback[dtype .. "Min"]), safeNum(fallback[dtype .. "Max"]) }
		end
	end
	return rolls
end

local function probeTimedPartRatios(activeSsIdx, activeStatSetTbl, activeGe, mainGrpCur, out)
	local isTimed = ((activeSsIdx or 1) > 1 and activeStatSetTbl and isValueInArray(activeStatSetTbl.stats or {}, "perfectly_timed")) or false
	if not isTimed then
		return false, nil, nil
	end
	local ratio, ignRatio = nil, nil
	if activeGe and mainGrpCur and mainGrpCur.gemList and mainGrpCur.gemList[1]
		and build.calcsTab and build.calcsTab.calcs and build.calcsTab.calcs.initEnv and build.calcsTab.calcs.perform
	then
		local mg1 = mainGrpCur.gemList[1]
		local savedSet, savedCalcs = mg1.statSet, mg1.statSetCalcs
		local alt = { [activeGe.id] = 1 }
		mg1.statSet, mg1.statSetCalcs = alt, alt
		local okU, uOut = pcall(function()
			local uEnv = build.calcsTab.calcs.initEnv(build, "CALCULATOR", {})
			uEnv.buildBreakdown = false
			build.calcsTab.calcs.perform(uEnv, true)
			return uEnv and uEnv.player and uEnv.player.output or nil
		end)
		mg1.statSet, mg1.statSetCalcs = savedSet, savedCalcs
		if okU and uOut then
			local mDmg = safeNum(out.AverageDamage)
			local uDmg = safeNum(uOut.AverageDamage)
			ratio = (uDmg > 0 and mDmg > 0 and uDmg < mDmg) and (uDmg / mDmg) or 0
			local mIgn = safeNum(out.IgniteDPS)
			local uIgn = safeNum(uOut.IgniteDPS)
			if mIgn > 0 then
				ignRatio = (uIgn > 0 and uIgn < mIgn) and (uIgn / mIgn) or 0
			else
				ignRatio = ratio
			end
		end
	end
	return true, ratio, ignRatio
end

local function collectBuildMetrics(includeExports, exportMeta)
	local out = build.calcsTab.mainOutput or {}
	local mainSkill = build.calcsTab.mainEnv and build.calcsTab.mainEnv.player and build.calcsTab.mainEnv.player.mainSkill
	local mainSkillName = ""
	local activeSkillCount = 0
	local manaCost = 0
	if mainSkill then
		mainSkillName = (mainSkill.activeEffect and mainSkill.activeEffect.grantedEffect and mainSkill.activeEffect.grantedEffect.name) or ""
	end
	local toads = toadCurse(mainSkill, out)
	if toads and toads.curse ~= "" then mainSkillName = toads.curse end
	if build.calcsTab.mainEnv and build.calcsTab.mainEnv.player and build.calcsTab.mainEnv.player.activeSkillList then
		activeSkillCount = #build.calcsTab.mainEnv.player.activeSkillList
	end
	manaCost = safeNum(out.ManaCost)
	local manaPerSecondCost = safeNum(costPerSecond(out, "Mana", mainSkill))
	if manaCost <= 0 and manaPerSecondCost <= 0 and mainSkill then
		local cmdMana, cmdManaPs = djinnCommandManaCost(mainSkill)
		if cmdMana > 0 then manaCost = cmdMana end
		if cmdManaPs > 0 then manaPerSecondCost = cmdManaPs end
	end

	local rawPassives, usedAsc, _, _, ws1Used, ws2Used, ws3Used = build.spec:CountAllocNodes()
	ws1Used = ws1Used or 0
	ws2Used = ws2Used or 0
	ws3Used = ws3Used or 0
	local sharedPassives = math.max(0, (rawPassives or 0) - ws1Used - ws2Used - ws3Used)
	local usedPassives = sharedPassives + math.max(ws1Used, ws2Used, ws3Used)
	local mainGrpCur = build.skillsTab and build.skillsTab.socketGroupList and build.skillsTab.socketGroupList[build.mainSocketGroup or 1]
	local totalDps, totalDotDps, combinedDps, fullDps = resolveChannelAdjustedDps(out, build.calcsTab.mainEnv, mainGrpCur)
	if out.NeverTriggered then
		local mainGrp = build.skillsTab and build.skillsTab.socketGroupList and build.skillsTab.socketGroupList[build.mainSocketGroup or 1]
		if mainGrp and mainGrp.includeInFullDPS == true then
			fullDps = math.max(0, fullDps - math.max(combinedDps, totalDps + totalDotDps))
		end
		totalDps, totalDotDps, combinedDps = 0, 0, 0
	end
	local ailmentDps, firstAilmentDps, ailmentSeconds, firstPoisonDps = ailmentsOfOneUse(out)
	local detonationTimeMult = (mainSkill and mainSkill.skillModList and calcLib)
		and safeNum(calcLib.mod(mainSkill.skillModList, mainSkill.skillCfg, "DetonationTime"))
		or 1.0
	if detonationTimeMult <= 0 then detonationTimeMult = 1.0 end
	-- Burn per second that one more point of unmitigated Fire damage of the Hit would add to its Ignite.
	local ignitePerDamage = 0
	if mainSkill and mainSkill.igniteCfg and safeNum(out.IgniteMagnitudeEffect) > 0 then
		local mods, enemyDB = mainSkill.skillModList, build.calcsTab.mainEnv.enemyDB
		local cfg = mainSkill.weapon1Cfg or mainSkill.skillCfg
		local rate = (calcLib.mod(mods, cfg, "IgniteFaster") + enemyDB:Sum("INC", nil, "SelfIgniteFaster") / 100) / calcLib.mod(mods, cfg, "IgniteSlower")
		ignitePerDamage = data.misc.IgnitePercentBase * out.IgniteMagnitudeEffect * rate
			* calcLib.mod(mods, mainSkill.igniteCfg, "AilmentEffect") * safeNum(out.IgniteEffMult or 1)
	end
	local armourTarget = build.calcsTab.mainEnv and build.calcsTab.mainEnv.enemy
	local minCombDps = (out.Minion and safeNum(out.Minion.CombinedDPS)) or 0
	-- Block incompatible-weapon FullDPS fallback (e.g. Null Trap + Dagger where main skill cannot fire:
	-- Speed == 0 and direct combined/total/dot DPS == 0, or mainSkill is weapon-disabled).
	local mainGe = mainSkill and mainSkill.activeEffect and mainSkill.activeEffect.grantedEffect
	if mainGrpCur and mainGrpCur._oneButton == true and mainGe and COMMAND_ONLY_MINION_HOSTS[mainGe.id] then
		minCombDps = 0
	end
	local mainDisabled = (mainSkill and (mainSkill.disableReason ~= nil or (mainSkill.skillFlags and mainSkill.skillFlags.disable == true)))
	local mainWeaponRestricted = mainGe and type(mainGe.weaponTypes) == "table" and next(mainGe.weaponTypes) ~= nil
	local mainCannotExecute = mainDisabled or (mainWeaponRestricted and safeNum(out.Speed) <= 0 and combinedDps <= 0 and (totalDps + totalDotDps) <= 0)
	-- Shattering Palm (`Stats[17231]` `shattering_palm_debuff_damage_threshold`, 12,788 @ L20):
	-- If a single strike deals less than the shatter threshold, shattering requires `1 + ceil(threshold / strikeAvg)`
	-- strikes (>= 3) instead of 2 strikes; scale down the explosion's FullDPS share accordingly!
	if not mainCannotExecute and mainGe and mainGe.id == "ShatteringPalmPlayer" and fullDps > combinedDps and calcLib then
		local mainEnvSp = build.calcsTab and build.calcsTab.mainEnv
		local spSet = mainGe.statSets and mainGe.statSets[1]
		local spInst = spSet and mainSkill and mainSkill.activeEffect
			and calcLib.buildSkillInstanceStats(mainSkill.activeEffect, mainGe, spSet, mainEnvSp and mainEnvSp.useAltGemQualityStats)
		local spThresh = spInst and safeNum(spInst["shattering_palm_debuff_damage_threshold"]) or 0
		local strikeAvg = safeNum(out.AverageDamage)
		if spThresh > 0 and strikeAvg > 0 and strikeAvg < spThresh then
			local strikesNeeded = 1 + math.ceil(spThresh / strikeAvg)
			if strikesNeeded > 2 then
				local strikeBase = math.max(combinedDps, totalDps + totalDotDps)
				local explShare = math.max(0, fullDps - strikeBase)
				fullDps = strikeBase + explShare * (2.0 / strikesNeeded)
			end
		end
	end
	local playerEffDps = mainCannotExecute and 0 or math.max(combinedDps, totalDps + totalDotDps, fullDps)
	local effectiveDps = math.max(playerEffDps, minCombDps)

	-- Exact per-damage-type DPS breakdown (hit share + ailment/DoT share; spells store on skOut, weapon attacks on skOut.MainHand/OffHand)
	local skOut = (mainSkill and mainSkill.output) or out
	local minSkOut = (mainSkill and mainSkill.minion and mainSkill.minion.mainSkill and mainSkill.minion.mainSkill.output) or out.Minion
	local dmgOut = (minCombDps > playerEffDps and minSkOut) and minSkOut or skOut
	local function getHitAvgForType(tbl, dtype)
		if not tbl then return 0 end
		local v = safeNum(tbl[dtype .. "HitAverage"])
		if v > 0 then return v end
		local mh = tbl.MainHand and safeNum(tbl.MainHand[dtype .. "HitAverage"]) or 0
		local oh = tbl.OffHand and safeNum(tbl.OffHand[dtype .. "HitAverage"]) or 0
		if (mh + oh) > 0 then
			return (mh > 0 and oh > 0) and ((mh + oh) * 0.5) or (mh + oh)
		end
		local mn = safeNum(tbl[dtype .. "Min"]) + (tbl.MainHand and safeNum(tbl.MainHand[dtype .. "Min"]) or 0)
		local mx = safeNum(tbl[dtype .. "Max"]) + (tbl.MainHand and safeNum(tbl.MainHand[dtype .. "Max"]) or 0)
		return (mn + mx) * 0.5
	end
	local physHitAvg = getHitAvgForType(dmgOut, "Physical")
	local fireHitAvg = getHitAvgForType(dmgOut, "Fire")
	local coldHitAvg = getHitAvgForType(dmgOut, "Cold")
	local lightHitAvg = getHitAvgForType(dmgOut, "Lightning")
	local chaosHitAvg = getHitAvgForType(dmgOut, "Chaos")
	local elementRolls = buildElementRolls(skOut, mainSkill, mainGe)
	local sumHitAvg = physHitAvg + fireHitAvg + coldHitAvg + lightHitAvg + chaosHitAvg
	local baseHitDps = safeNum(dmgOut.TotalDPS)
	if baseHitDps <= 0 then baseHitDps = (minCombDps > playerEffDps) and minCombDps or totalDps end
	local physDotDps = safeNum(dmgOut.PhysicalDot) + safeNum(dmgOut.BleedDPS) + safeNum(dmgOut.ImpaleDPS)
	local fireDotDps = safeNum(dmgOut.FireDot) + safeNum(dmgOut.IgniteDPS)
	local coldDotDps = safeNum(dmgOut.ColdDot)
	local lightDotDps = safeNum(dmgOut.LightningDot)
	local chaosDotDps = safeNum(dmgOut.ChaosDot) + safeNum(dmgOut.PoisonDPS) + safeNum(dmgOut.DecayDPS)
	local physicalDps = ((sumHitAvg > 0) and (baseHitDps * physHitAvg / sumHitAvg) or 0) + physDotDps
	local fireDps = ((sumHitAvg > 0) and (baseHitDps * fireHitAvg / sumHitAvg) or 0) + fireDotDps
	local coldDps = ((sumHitAvg > 0) and (baseHitDps * coldHitAvg / sumHitAvg) or 0) + coldDotDps
	local lightningDps = ((sumHitAvg > 0) and (baseHitDps * lightHitAvg / sumHitAvg) or 0) + lightDotDps
	local chaosDps = ((sumHitAvg > 0) and (baseHitDps * chaosHitAvg / sumHitAvg) or 0) + chaosDotDps

	local physMax = safeMaxHit(out.PhysicalMaximumHitTaken)
	local fireMax = safeMaxHit(out.FireMaximumHitTaken)
	local coldMax = safeMaxHit(out.ColdMaximumHitTaken)
	local lightMax = safeMaxHit(out.LightningMaximumHitTaken)
	local chaosMax = safeMaxHit(out.ChaosMaximumHitTaken)
	local minEleMax = math.min(fireMax, coldMax, lightMax)
	local chaosImmune = (out.ChaosInoculation == true) or (out.ChaosMaximumHitTaken == math.huge)
	local mindOverMatterPct = safeNum(out.sharedMindOverMatter)
	local manaUnreserved = safeNum(out.ManaUnreserved)
	local lifeCost = safeNum(out.LifeCost)
	local lifePerSecondCost = safeNum(costPerSecond(out, "Life", mainSkill))
	local lifePercentCost = safeNum(out.LifePercentCost)
	local lifePercentPerSecondCost = safeNum(out.LifePercentPerSecondCost)
	local esCost = safeNum(out.ESCost)
	local esPerSecondCost = safeNum(costPerSecond(out, "ES", mainSkill))
	local lifeRechargeVal = safeNum(out.LifeRecharge)
	local esRechargeAppliesToEs = out.EnergyShieldRechargeAppliesToEnergyShield ~= false
	local esRechargeAppliesToLife = out.EnergyShieldRechargeAppliesToLife == true

	local itemSet = build.itemsTab and build.itemsTab.activeItemSet
	local activeWs = tonumber(build.calcsTab.mainEnv and build.calcsTab.mainEnv.weaponSet)
		or tonumber(itemSet and itemSet.weaponSet) or ((itemSet and itemSet.useSecondWeaponSet) and 2 or 1)

	-- The simulator consumes linked gems as well as defensive reservations.
	-- Groups restricted to another weapon set, disabled by PoB2, or over-reserved cannot grant buffs.
	local curseByHand = false -- does the boss damage hold a curse at the share of the time it lasts?
	local mainEnv = build.calcsTab.mainEnv
	for _, skill in ipairs(mainEnv and mainEnv.player and mainEnv.player.activeSkillList or {}) do
		curseByHand = curseByHand or isCastByHand(mainEnv, skill)
	end
	local activeBuffs, blasphemyCurses = collectActiveBuffs(mainEnv, out, activeWs, allowDemonMagusSpells)

	local lifeRegenVal = safeNum(out.LifeRegenRecovery)
	if lifeRegenVal == 0 then lifeRegenVal = safeNum(out.LifeRegen) end
	local manaRegenVal = safeNum(out.ManaRegenRecovery)
	if manaRegenVal == 0 then manaRegenVal = safeNum(out.ManaRegen) end
	local esRegenVal = safeNum(out.EnergyShieldRegenRecovery)
	if esRegenVal == 0 then esRegenVal = safeNum(out.NetEnergyShieldRegen) end
	local esDelay = safeNum(out.EnergyShieldRechargeDelay)
	if esDelay <= 0 then esDelay = 4.0 end
	local aoeMod = safeNum(out.AreaOfEffectMod)
	if aoeMod <= 0 then aoeMod = 1.0 end
	local modDB = build.calcsTab.mainEnv and build.calcsTab.mainEnv.modDB
	local function hasFlag(name)
		if not modDB then return false end
		local okF, v = pcall(function() return modDB:Flag(nil, name) == true end)
		return okF and v or false
	end
	local skFlags = (mainSkill and mainSkill.skillFlags) or {}
	local skTypes = (mainSkill and mainSkill.skillTypes) or {}
	local skillFlagsOut = {
		attack = skFlags.attack == true or (SkillType and skTypes[SkillType.Attack] == true) or false,
		spell = skFlags.spell == true or (SkillType and skTypes[SkillType.Spell] == true) or false,
		melee = skFlags.melee == true or (SkillType and skTypes[SkillType.Melee] == true) or false,
		projectile = skFlags.projectile == true or (SkillType and skTypes[SkillType.Projectile] == true) or false,
		area = skFlags.area == true or (SkillType and skTypes[SkillType.Area] == true) or false,
		trap = skFlags.trap == true or (SkillType and skTypes[SkillType.Trap] == true) or false,
		totem = skFlags.totem == true or (SkillType and skTypes[SkillType.Totem] == true) or false,
		mine = skFlags.mine == true or (SkillType and skTypes[SkillType.Mine] == true) or false,
		minion = skFlags.minion == true or (SkillType and skTypes[SkillType.Minion] == true) or (minCombDps > playerEffDps),
		channel = skFlags.channel == true or (SkillType and skTypes[SkillType.Channel] == true) or false,
		crossbow = (SkillType and (skTypes[SkillType.CrossbowSkill] == true or skTypes[SkillType.CrossbowAmmoSkill] == true)) or (safeNum(out.ReloadTime) > 0),
		merging = (SkillType and skTypes[SkillType.Merging] == true) or false,
		consumesFreeze = (SkillType and skTypes[SkillType.SkillConsumesFreeze] == true
			and not skTypes[SkillType.SupportedByElementalDischarge]) or false,
		duration = skFlags.duration == true or (SkillType and skTypes[SkillType.Duration] == true) or false,
		warcry = (SkillType and skTypes[SkillType.Warcry] == true) or false,
		fakeHit = skFlags.fakeHit == true or false,
	}
	local activeEff = mainSkill and mainSkill.activeEffect
	local activeGe = activeEff and activeEff.grantedEffect
	local function _resolveStatSetIdx(gemInst, geObj)
		if not gemInst then return 1 end
		if type(gemInst.statSetCalcs) == "number" then return gemInst.statSetCalcs end
		if type(gemInst.statSet) == "number" then return gemInst.statSet end
		local gid = geObj and geObj.id
		if gid then
			if type(gemInst.statSetCalcs) == "table" and tonumber(gemInst.statSetCalcs[gid]) then
				return tonumber(gemInst.statSetCalcs[gid])
			end
			if type(gemInst.statSet) == "table" and tonumber(gemInst.statSet[gid]) then
				return tonumber(gemInst.statSet[gid])
			end
		end
		if type(gemInst.statSetCalcs) == "table" then
			for _, v in pairs(gemInst.statSetCalcs) do
				if tonumber(v) then return tonumber(v) end
			end
		end
		if type(gemInst.statSet) == "table" then
			for _, v in pairs(gemInst.statSet) do
				if tonumber(v) then return tonumber(v) end
			end
		end
		return 1
	end
	local activeSsIdx = (activeEff and activeEff.statSet and tonumber(activeEff.statSet.index)) or _resolveStatSetIdx(activeEff and activeEff.srcInstance, activeGe)
	local activeStatSetTbl = (activeGe and activeGe.statSets and (activeGe.statSets[activeSsIdx] or activeGe.statSets[1])) or (activeEff and activeEff.statSet)
	if not skillFlagsOut.fakeHit and type(activeStatSetTbl) == "table" and activeStatSetTbl.baseFlags and activeStatSetTbl.baseFlags.fakeHit == true then
		skillFlagsOut.fakeHit = true
	end
	local mainCanShotgun = skillFlagsOut.merging
	local mainProjNotFired = false
	local mainSpreadStdDev = 0
	local finalPart, thirdPart, pulseMs = 0, 0, 0
	if type(activeStatSetTbl) == "table" then
		for _, stName in ipairs(activeStatSetTbl.stats or {}) do
			if stName == "projectiles_can_shotgun" then
				mainCanShotgun = true
			elseif stName == "projectiles_are_not_fired" then
				mainProjNotFired = true
			end
		end
		for _, cs in ipairs(activeStatSetTbl.constantStats or {}) do
			if cs[1] == "statset_index_for_final_animation_combo_index" then finalPart = cs[2] end
			if cs[1] == "statset_index_for_third_animation_combo_index" then thirdPart = cs[2] end
			if cs[1] == "perforate_drill_hit_frequency_ms" then pulseMs = cs[2] end
			if type(cs) == "table" and cs[1] == "projectiles_normal_distribution_spread_standard_deviation" then
				mainSpreadStdDev = tonumber(cs[2]) or 0
			elseif type(cs) == "table" and cs[1] == "total_projectile_spread_angle_override" then
				mainSpreadStdDev = (tonumber(cs[2]) or 0) / math.sqrt(12) -- an even fan of this total angle
			end
		end
	end
	if mainProjNotFired then
		mainCanShotgun = false
	end
	local activeItemList = (mainEnv and mainEnv.player and mainEnv.player.itemList) or {}
	local critWeakSources = collectCriticalWeaknessSources(mainEnv, mainSkill, activeItemList, activeWs)
	local canApplyCritWeak = critWeakSources.onHit
		or (critWeakSources.markStacks > 0)
		or (critWeakSources.presenceStacks > 0)
		or (critWeakSources.spellCritStacks > 0)
	local canCorrode = hasFlag("Condition:CanCorrode")
	local canBlind = hasFlag("Condition:CanBlind")
	local canMaim = hasFlag("Condition:CanMaim")
	local remnantStats, blinkCooldown, blinkCastTime, blinkTravelDistance
	local canImpale = (safeNum(out.ImpaleChance) > 0) or (safeNum(out.ImpaleDPS) > 0)
	local canIntimidate = hasFlag("Condition:CanIntimidate") or hasFlag("Intimidate")
	if build.calcsTab.mainEnv and build.calcsTab.mainEnv.player then
		for _, sk in ipairs(build.calcsTab.mainEnv.player.activeSkillList or {}) do
			local effect = sk and sk.activeEffect
			if effect and effect.grantedEffect.id == "BlinkPlayer" and not sk.disableReason and calcSkillCooldown then
				local ok, cooldown = pcall(calcSkillCooldown, sk.skillModList, sk.skillCfg, sk.skillData)
				blinkCooldown = ok and safeNum(cooldown) or nil
				local baseCast = safeNum(effect.grantedEffect.castTime)
				if baseCast <= 0 then baseCast = 0.7 end
				local castInc = sk.skillModList and sk.skillModList:Sum("INC", sk.skillCfg, "Speed") or 0
				local castMore = sk.skillModList and sk.skillModList:More(sk.skillCfg, "Speed") or 1
				blinkCastTime = baseCast / math.max(0.1, (1 + castInc / 100) * castMore)
				if effect.statSet and calcLib and calcLib.buildSkillInstanceStats then
					local okB, bVals = pcall(calcLib.buildSkillInstanceStats, effect, effect.grantedEffect, effect.statSet.statSet or effect.statSet, build.calcsTab.mainEnv.useAltGemQualityStats)
					local distDm = okB and bVals and safeNum(bVals.blink_travel_distance) or 0
					if distDm > 0 then
						blinkTravelDistance = distDm / 10.0
					end
				end
			end
			if effect and effect.grantedEffect.id == "ManaRemnantsPlayer" and not sk.disableReason and effect.statSet then
				local values = calcLib.buildSkillInstanceStats(effect, effect.grantedEffect, effect.statSet.statSet, build.calcsTab.mainEnv.useAltGemQualityStats)
				remnantStats = {
					mana = safeNum(values.mana_remnants_mana_gain_per_globe),
					period = safeNum(values.mana_remnants_spawn_remnant_on_crit_vs_elemental_ailment_enemy_every_X_ms),
					ailments = {
						{ safeNum(out.ChillChanceOnHit or out.ChillChance), safeNum(out.ChillDuration) },
						{ safeNum(out.ShockChance), safeNum(out.ShockDuration) },
						{ safeNum(out.IgniteChancePerHit or out.IgniteChance), safeNum(out.IgniteDuration) },
					},
				}
			end
			if sk and sk.skillModList then
				local cfgSk = sk.skillCfg
				pcall(function()
					if not canCorrode and sk.skillModList:Flag(cfgSk, "Condition:CanCorrode") then canCorrode = true end
					if not canBlind and (sk.skillModList:Flag(cfgSk, "Condition:CanBlind") or (sk.skillModList:Sum("BASE", cfgSk, "BlindChance") or 0) > 0) then canBlind = true end
					if not canMaim and (sk.skillModList:Flag(cfgSk, "Condition:CanMaim") or (sk.skillModList:Sum("BASE", cfgSk, "MaimChance") or 0) > 0) then canMaim = true end
					if not canImpale and (sk.skillModList:Sum("BASE", cfgSk, "ImpaleChance") or 0) > 0 then canImpale = true end
					if not canIntimidate and (sk.skillModList:Flag(cfgSk, "Condition:CanIntimidate") or sk.skillModList:Flag(cfgSk, "Intimidate")) then canIntimidate = true end
				end)
			end
		end
	end
	local activeTotemLim = safeNum(out.ActiveTotemLimit)
	if activeTotemLim <= 0 and build.calcsTab.mainEnv and build.calcsTab.mainEnv.player then
		for _, sk in ipairs(build.calcsTab.mainEnv.player.activeSkillList or {}) do
			local tl = safeNum(sk.output and sk.output.ActiveTotemLimit)
			if tl <= 0 and sk.skillModList and sk.skillCfg and sk.skillFlags and sk.skillFlags.totem then
				local okSkTl, skTl = pcall(function()
					local ov = sk.skillModList:Override(sk.skillCfg, "ActiveTotemLimit", "ActiveBallistaLimit")
					return ov or sk.skillModList:Sum("BASE", sk.skillCfg, "ActiveTotemLimit", "ActiveBallistaLimit") or 0
				end)
				if okSkTl and type(skTl) == "number" and skTl > tl then
					tl = skTl
				end
			end
			if tl > activeTotemLim then
				activeTotemLim = tl
			end
		end
	end
	if activeTotemLim <= 0 and modDB then
		local okTl, tlVal = pcall(function()
			local best = 0
			local cfgs = {}
			if mainSkill and mainSkill.skillCfg then
				table.insert(cfgs, mainSkill.skillCfg)
			else
				table.insert(cfgs, nil)
				if SkillType and KeywordFlag then
					table.insert(cfgs, { keywordFlags = KeywordFlag.Attack or 0, skillTypes = { [SkillType.Attack] = true, [SkillType.Melee] = true, [SkillType.Ballista] = true } })
					table.insert(cfgs, { skillTypes = { [SkillType.Spell] = true } })
				end
			end
			for _, cfgTry in ipairs(cfgs) do
				local ov = modDB:Override(cfgTry, "ActiveTotemLimit", "ActiveBallistaLimit")
				local extra = modDB:Sum("BASE", cfgTry, "ActiveTotemLimit", "ActiveBallistaLimit") or 0
				local more = modDB:More(cfgTry, "ActiveTotemLimit", "ActiveBallistaLimit") or 1
				local tot = ov or ((1 + extra) * more)
				if tot > best then
					best = tot
				end
			end
			return math.max(1, best)
		end)
		if okTl and type(tlVal) == "number" and tlVal > 0 then
			activeTotemLim = tlVal
		end
	end

	local armourAppliesToElePct = 0
	if modDB then
		local okA, aVal = pcall(function()
			local elemBase = 0
			if not hasFlag("ArmourDoesNotApplyToElementalDamageTaken") then
				elemBase = modDB:Sum("BASE", nil, "ArmourAppliesToElementalDamageTaken") or 0
			end
			local fA = hasFlag("ArmourDoesNotApplyToFireDamageTaken") and 0 or (modDB:Sum("BASE", nil, "ArmourAppliesToFireDamageTaken") or 0)
			local cA = hasFlag("ArmourDoesNotApplyToColdDamageTaken") and 0 or (modDB:Sum("BASE", nil, "ArmourAppliesToColdDamageTaken") or 0)
			local lA = hasFlag("ArmourDoesNotApplyToLightningDamageTaken") and 0 or (modDB:Sum("BASE", nil, "ArmourAppliesToLightningDamageTaken") or 0)
			return elemBase + math.min(fA, cA, lA)
		end)
		if okA and type(aVal) == "number" then
			armourAppliesToElePct = safeNum(aVal)
		end
	end

	-- Data-driven passive downside / delayed-damage stagger scan (patch-agnostic across 0.5 / 1.0+)
	-- What Path of Building counts as prevented in the largest hits is lost over the next 4 seconds, from every source.
	local staggerDelayPct = safeNum(out.preventedLifeLoss)
	local staggerDelaySeconds = staggerDelayPct > 0 and 4 or 0
	local staggerIsDot = staggerDelayPct > 0
	local cannotDodgeRoll = false
	local noLifeFlaskRecovery = false
	local selfIgniteOnCrit = false
	local esSacrificePctOnCast = 0
	local esSacrificeMore = 0
	local hasInfernalFlame = false
	local eternalLife = false
	local eternalYouth = false
	local canAggravateBleed = false
	local strikesDealSplash = false
	local resonanceKeystone = false
	local allocatedAscNotables = {}
	local allocatedKeystones = {}
	if build.spec and build.spec.allocNodes then
		for _, node in pairs(build.spec.allocNodes) do
			if node then
				if node.type == "Keystone" and node.dn then
					table.insert(allocatedKeystones, tostring(node.dn))
				end
				if node.ascendancyName and (node.type == "Notable" or node.isMultipleChoiceOption) and node.dn then
					table.insert(allocatedAscNotables, tostring(node.dn))
				end
			end
			if node and node.sd then
				local nlow = string.lower(tostring(node.dn or node.name or ""))
				if nlow == "resonance" then
					resonanceKeystone = true
				elseif nlow == "eternal youth" then
					eternalYouth = true
				end
				for _, line in ipairs(node.sd) do
					local low = string.lower(tostring(line)):gsub("[\r\n]+", " ")
					local dSec, dPct = string.match(low, "(%d+) seconds? after being damaged by an enemy hit, take damage equal to (%d+)%%")
					if dSec and dPct then
						local hitPct = tonumber(dPct) or 0
						local hitSec = tonumber(dSec) or 0
						if hitPct >= staggerDelayPct then
							staggerIsDot = false
						end
						staggerDelaySeconds = math.max(staggerDelaySeconds, hitSec)
						staggerDelayPct = math.max(staggerDelayPct, hitPct)
					end
					if string.find(low, "cannot dodge roll", 1, true) or string.find(low, "dodge roll cannot avoid damage", 1, true) then
						cannotDodgeRoll = true
					end
					if string.find(low, "cannot recover life other than from leech", 1, true) or string.find(low, "flasks do not recover life", 1, true) then
						noLifeFlaskRecovery = true
					end
					if string.find(low, "become ignited when you deal a critical hit", 1, true) then
						selfIgniteOnCrit = true
					end
					local esSac = string.match(low, "sacrifice (%d+)%% of maximum energy shield when you cast")
					if esSac then
						esSacrificePctOnCast = math.max(esSacrificePctOnCast, tonumber(esSac) or 0)
					end
					local eeMoreVal = tonumber(string.match(low, "sacrifice was fully made deal (%d+)%% more damage")) or 0
					if eeMoreVal > 0 then
						local eeActive = mainEnv and mainEnv.player and mainEnv.player.modDB and mainEnv.player.modDB.conditions
							and (mainEnv.player.modDB.conditions["EldritchEmpowermentSacrifice"] == true)
						if eeActive then
							esSacrificeMore = math.max(esSacrificeMore, eeMoreVal)
						end
					end
					if string.find(low, "when infernal flame reaches maximum", 1, true) then
						hasInfernalFlame = true
					end
					if string.find(low, "life cannot change while you have energy shield", 1, true) then
						eternalLife = true
					end
					if string.find(low, "aggravat", 1, true) then
						canAggravateBleed = true
					end
					if string.find(low, "strikes deal splash damage", 1, true) then
						local allSdLow = string.lower(table.concat(node.sd, " "))
						if not string.find(allSdLow, "overgrown totem", 1, true) then
							strikesDealSplash = true
						end
					end
				end
			end
		end
	end
	if not strikesDealSplash then
		if build.calcsTab and build.calcsTab.mainEnv and build.calcsTab.mainEnv.grantedPassives and build.spec and build.spec.tree and build.spec.tree.nodes then
			for nodeId, _ in pairs(build.calcsTab.mainEnv.grantedPassives) do
				local gnode = build.spec.tree.nodes[nodeId]
				if gnode and gnode.sd then
					local allSdLow = string.lower(table.concat(gnode.sd, " "))
					if string.find(allSdLow, "strikes deal splash damage", 1, true) and not string.find(allSdLow, "overgrown totem", 1, true) then
						strikesDealSplash = true
						break
					end
				end
			end
		end
	end

	-- Event Horizon: "Lose 3% of maximum Life and Energy Shield when you use a Chaos Skill". What a Totem does is no use,
	-- and a channel is one use, however many hits it deals. With toads the player uses the curse, not their explosion.
	local lostOnUse = 0
	local usesChaos = mainSkill and mainSkill.skillTypes and mainSkill.skillTypes[SkillType.Chaos]
	if toads then usesChaos = toads.usesChaos end
	local useFlags = mainSkill and mainSkill.skillFlags or {}
	if usesChaos and not useFlags.totem
			and not mainSkill.skillTypes[SkillType.UsedByTotem] and not mainSkill.skillTypes[SkillType.SummonsTotem] and not (mainSkill.skillTypes[SkillType.Channel] and not useFlags.channelRelease) then
		local env, seen = build.calcsTab and build.calcsTab.mainEnv, {}
		for id, node in pairs(build.spec and build.spec.allocNodes or {}) do seen[id] = node end
		for id in pairs(env and env.grantedPassives or {}) do seen[id] = build.spec.tree.nodes[id] end
		for _, node in pairs(seen) do
			if (node.allocMode or 0) == 0 or node.allocMode == activeWs then
				for _, line in ipairs(node.sd or {}) do
					lostOnUse = lostOnUse + (tonumber(string.match(string.lower(tostring(line)),
						"^lose (%d+)%% of maximum life and energy shield when you use a chaos skill")) or 0)
				end
			end
		end
	end

	-- Witness PoB2-disabled item slots (e.g. The Bringer of Rain disabling Body Armour, illegal Weapon 2 offhand,
	-- Ring 3 without AdditionalRingSlot, CanNotUseHelm, or duplicate Limited-to-1 tree jewels) + armed/HollowPalm state.
	local disabledItemSlots = {}
	if build.itemsTab and build.itemsTab.slots then
		local checkSlots = {
			"Helmet", "Body Armour", "Gloves", "Boots", "Amulet", "Belt", "Ring 1", "Ring 2", "Ring 3",
		}
		-- Equipped slots have a weapon-set suffix, mainEnv.itemList always
		-- indexes the active weapons by their unsuffixed names.
		for hand = 1, 2 do
			local base = "Weapon " .. hand
			local slotName = weaponSetSlotName(base, activeWs)
			local slot = build.itemsTab.slots[slotName]
			if slot and slot.selItemId and slot.selItemId > 0 and build.itemsTab.items[slot.selItemId] and not activeItemList[base] then
				table.insert(disabledItemSlots, slotName)
			end
		end
		for _, sname in ipairs(checkSlots) do
			local sock = build.itemsTab.slots[sname]
			if sock and sock.selItemId and sock.selItemId > 0 and build.itemsTab.items[sock.selItemId] then
				if not activeItemList[sname] then
					table.insert(disabledItemSlots, sname)
				end
			end
		end
		if build.spec and build.spec.allocNodes then
			for nodeId, sock in pairs(build.itemsTab.sockets or {}) do
				if build.spec.allocNodes[nodeId] ~= nil and sock.selItemId and sock.selItemId > 0 then
					local jit = build.itemsTab.items[sock.selItemId]
					if jit and jit.jewelData and jit.jewelData.limitDisabled == true then
						table.insert(disabledItemSlots, "Jewel " .. tostring(nodeId))
					end
				end
			end
		end
	end
	table.sort(disabledItemSlots)
	local augmentLimitWarnings = {}
	do
		local seenWarn = {}
		local existing = mainEnv and mainEnv.itemWarnings and mainEnv.itemWarnings.augmentLimitWarning
		if type(existing) == "table" then
			for _, w in ipairs(existing) do
				if not seenWarn[w] then
					seenWarn[w] = true
					table.insert(augmentLimitWarnings, w)
				end
			end
		end
		if type(activeItemList) == "table" and data and data.itemMods and data.itemMods.Runes then
			local augmentCounts = {}
			for _, item in pairs(activeItemList) do
				if type(item) == "table" and type(item.runes) == "table" then
					local sc = tonumber(item.itemSocketCount) or #item.runes
					for i = 1, sc do
						local rName = item.runes[i]
						if rName and rName ~= "None" then
							augmentCounts[rName] = (augmentCounts[rName] or 0) + 1
						end
					end
				end
			end
			local augmentLimits = {}
			for rName, cnt in pairs(augmentCounts) do
				local dbAug = data.itemMods.Runes[rName] or {}
				local _, dbMod = next(dbAug)
				if dbMod and dbMod.limit then
					local key = dbMod.limitId or rName
					local lim = augmentLimits[key]
					if not lim then
						lim = { count = 0, max = dbMod.limit, names = {} }
						augmentLimits[key] = lim
					end
					lim.count = lim.count + cnt
					table.insert(lim.names, rName)
				end
			end
			for _, lim in pairs(augmentLimits) do
				if lim.count > lim.max then
					table.sort(lim.names)
					local label = table.concat(lim.names, ", ")
					if not seenWarn[label] then
						seenWarn[label] = true
						table.insert(augmentLimitWarnings, label)
					end
				end
			end
		end
		table.sort(augmentLimitWarnings)
	end
	local w1Item = activeItemList["Weapon 1"]
	local w2Item = activeItemList["Weapon 2"]
	local hasEquippedWeapon = (w1Item ~= nil) or (w2Item ~= nil and w2Item.base and w2Item.base.weapon ~= nil)
	local equippedWeapon1Type = ENGINE_ITEM_TYPE(w1Item and w1Item.base and (w1Item.base.type or w1Item.type)) or ""
	local equippedWeapon2Type = ENGINE_ITEM_TYPE(w2Item and w2Item.base and (w2Item.base.type or w2Item.type)) or ""
	local hollowPalmActive = (mainEnv and mainEnv.player and mainEnv.player.modDB and mainEnv.player.modDB.conditions and mainEnv.player.modDB.conditions["HollowPalm"] == true) or false
	local skModList = (mainSkill and mainSkill.skillModList) or modDB
	local skCfg = mainSkill and mainSkill.skillCfg or nil
	local function hasSkillOrGlobalFlag(fname)
		if skModList then
			local okS, vS = pcall(function() return skModList:Flag(skCfg, fname) == true end)
			if okS and vS then return true end
		end
		return hasFlag(fname)
	end
	local hasBloodMagic = hasFlag("BloodMagic")
		or hasFlag("Condition:HaveBloodMagic")
		or hasSkillOrGlobalFlag("CostLifeInsteadOfMana")
		or (safeNum(out.Mana) <= 0 and (
			hasFlag("BloodMagicReserved")
			or (modDB and safeNum(modDB:Sum("BASE", nil, "HybridManaAndLifeCost_Life")) >= 100)
			or (skModList and safeNum(skModList:Sum("BASE", skCfg, "HybridManaAndLifeCost_Life")) >= 100)
		))

	-- A socketed support can be rejected for the triggered payload even if it
	-- supports its host. Report only effects attached to the selected skill.
	local appliedSupports = {}
	for _, effect in ipairs(mainSkill and mainSkill.effectList or {}) do
		if effect.grantedEffect.support and effect.srcInstance then
			table.insert(appliedSupports, effect.srcInstance.nameSpec)
		end
	end
	-- The part of each leech that runs for a second after the hit, per second.
	local runningLeech = {}
	for key, name in pairs({ life = "Life", mana = "Mana", es = "EnergyShield" }) do
		local rate = safeNum(out[name .. "LeechRateTotal"]) - safeNum(out[name .. "LeechRateInstant"])
		local seconds = safeNum(out[name .. "LeechDuration"])
		if name == "EnergyShield" and safeNum(out.LifeLeechRateTotal) == 0 then
			rate = rate - safeNum(out.LifeLeechRateInstant) -- Immortal Ambition moves Life Leech here
			if seconds <= 0 then
				seconds = safeNum(out.LifeLeechDuration) -- CalcOffence transfers rate without copying LifeLeechDuration
			end
		end
		if rate > 0 and seconds > 0 then runningLeech[key] = { rate, seconds } end
	end
	local evasionAfterHit, damageTakenAfterHit, deflectAfterHit, speedAfterHit = afterAHit(modDB, out, mainSkill)
	local isMainTimedPart, topUntimedRatio, topUntimedIgniteRatio = probeTimedPartRatios(
		activeSsIdx, activeStatSetTbl, activeGe, mainGrpCur, out
	)
	local res = {
		ok = true,
		appliedSupports = appliedSupports,
		characterLevel = build.characterLevel or 1,
		className = build.spec.curClassName or "",
		ascendancyName = build.spec.curAscendClassName or "None",
		mainSkillName = mainSkillName,
		usedPassives = usedPassives or 0,
		usedAscendancy = usedAsc or 0,
		weaponSet1Used = ws1Used or 0,
		weaponSet2Used = ws2Used or 0,
		activeWeaponSet = activeWs,
		activeSkillCount = activeSkillCount,
		stats = {
			toads = toads,
			dischargeHit = igniteDischarge(),
			effectiveDPS = effectiveDps,
			totalDPS = totalDps,
			combinedDPS = combinedDps,
			fullDPS = fullDps,
			totalDotDPS = safeNum(out.TotalDotDPS),
			averageDamage = safeNum(out.AverageDamage),
			timedPart = isMainTimedPart,
			untimedRatio = topUntimedRatio,
			untimedIgniteRatio = topUntimedIgniteRatio,
			speed = safeNum(out.Speed),
			releaseSpeed = releasesPerSecond(mainSkill, out),
			minionHitChance = safeNum(out.Minion and out.Minion.HitChance),
			minionRageOnHit = safeNum(out.Minion and out.Minion.RageOnHit),
			minionRage = safeNum(out.Minion and out.Minion.Rage),
			minionMaximumRage = safeNum(out.Minion and out.Minion.MaximumRage),
			minionInherentRageLossDelay = safeNum(out.Minion and out.Minion.InherentRageLossDelay),
			minionInherentRageLoss = safeNum(out.Minion and out.Minion.InherentRageLoss),
			minionRageCost = safeNum(out.Minion and (out.Minion.RageforgedCost or out.Minion.RageCost)),
			minionSummonDuration = safeNum(out.Minion and out.Duration),
			minionArmourBreak = safeNum(out.Minion and not out.Minion.ConsumesArmourBreak and not out.ConsumesArmourBreak
				and safeNum(out.Duration) == 0 and out.Minion.ArmourBreakPerHit),
			minionBreakDuration = safeNum(out.Minion and out.Minion.ArmourBreakDuration),
			minionEnemyArmour = safeNum(out.Minion and armourTarget and armourTarget.modDB
				and armourTarget.modDB:Sum("BASE", { source = "Config" }, "Armour")),
			minionSpeed = safeNum(out.Minion and out.Minion.Speed),
			minionHitDPS = safeNum(out.Minion and out.Minion.TotalDPS),
			minionAreaRadius = safeNum(out.Minion and out.Minion.AreaOfEffectRadius),
			minionChains = safeNum(out.Minion and out.Minion.ChainMax),
			activeMinionLimit = safeNum(out.ActiveMinionLimit),
			skillCooldown = safeNum(out.Cooldown),
			skillTriggerRate = safeNum(out.SkillTriggerRate),
			triggerEnergyPerSecond = safeNum(out.EnergyPerSecond),
			triggerMaxEnergy = safeNum(out.MaxEnergy),
			triggerSource = mainSkill and mainSkill.skillData and mainSkill.skillData.triggerSourceUUID or "",
			critChance = safeNum(out.CritChance),
			critMultiplier = safeNum(out.CritMultiplier),
			hitChance = safeNum(out.HitChance),
			manaCost = manaCost,
			manaPerSecondCost = manaPerSecondCost,
			manaPercentCost = safeNum(out.ManaPercentCost),
			minionManaPaidPerSecond = (function()
				if not allowDemonMagusSpells then return 0 end
				local paid = safeNum(out.MinionManaPaidPerSecond)
				if paid <= 0 and mainSkill and mainSkill.skillData and mainSkill.skillData.minionCostPaidByParent
					and out.Minion
				then
					paid = safeNum(out.Minion.ManaPerSecondCost)
				end
				return paid
			end)(),
			life = safeNum(out.Life),
			lifeUnreserved = safeNum(out.LifeUnreserved),
			energyShield = safeNum(out.EnergyShield),
			mana = safeNum(out.Mana),
			spirit = safeNum(out.Spirit),
			spiritUnreserved = safeNum(out.SpiritUnreserved),
			totalEHP = safeNum(out.TotalEHP),
			physMaxHit = physMax,
			fireMaxHit = fireMax,
			coldMaxHit = coldMax,
			lightningMaxHit = lightMax,
			chaosMaxHit = chaosMax,
			minEleMaxHit = minEleMax,
			fireRes = safeNum(out.FireResist),
			coldRes = safeNum(out.ColdResist),
			lightningRes = safeNum(out.LightningResist),
			chaosRes = safeNum(out.ChaosResist),
			armour = safeNum(out.Armour),
			evasion = safeNum(out.Evasion),
			evadeChance = safeNum(out.EvadeChance),
			deflectChance = safeNum(out.DeflectChance),
			evasionAfterHit = evasionAfterHit,
			damageTakenAfterHit = damageTakenAfterHit,
			deflectAfterHit = deflectAfterHit,
			speedAfterHit = speedAfterHit,
			iceCrystalLife = safeNum(out.IceCrystalLife),
			-- Keep a guarantee that expires on deflection separate from unconditional deflection.
			conditionalDeflect = (function()
				for _, mod in ipairs(modDB and modDB.mods and modDB.mods.AlwaysDeflect or {}) do
					for _, tag in ipairs(mod) do
						if tag.type == "Condition" and tag.var == "DeflectedRecently" and tag.neg then
							return true
						end
					end
				end
				return false
			end)(),
			deflectEffect = safeNum(out.DeflectEffect),
			blockChance = safeNum(out.BlockChance),
			spellBlockChance = safeNum(out.SpellBlockChance),
			lifeRegen = lifeRegenVal,
			manaRegen = manaRegenVal,
			esRegen = esRegenVal,
			lifeLeechRate = safeNum(out.LifeLeechRateTotal or out.LifeLeechRate),
			manaLeechRate = safeNum(out.ManaLeechRateTotal or out.ManaLeechRate),
			esLeechRate = safeNum(out.EnergyShieldLeechRateTotal or out.EnergyShieldLeechRate),
			lifeOnHitRate = safeNum(out.LifeOnHitRate),
			manaRemnants = remnantStats,
			blinkCooldown = blinkCooldown,
			blinkCastTime = blinkCastTime,
			blinkTravelDistance = blinkTravelDistance,
			manaOnHitRate = safeNum(out.ManaOnHitRate),
			lifeOnKill = safeNum(out.LifeOnKill),
			esOnKill = safeNum(out.EnergyShieldOnKill),
			manaOnKill = safeNum(out.ManaOnKill),
			esRechargeRate = safeNum(out.EnergyShieldRecharge),
			esRechargeDelay = esDelay,
			areaOfEffectMod = aoeMod,
			secondaryAreaRadiusM = safeNum(out.AreaOfEffectRadiusSecondaryMetres),
			projectileCount = safeNum(out.ProjectileCount),
			projectileSpeedMod = safeNum(out.ProjectileSpeedMod or 1),
			chainCount = safeNum(out.ChainMax),
			chainedDamage = laterHitShare(mainSkill, "Chain"),
			minionChainedDamage = (mainSkill and mainSkill.minion and laterHitShare(mainSkill.minion, "Chain")) or 1,
			forkedDamage = laterHitShare(mainSkill, "ForkedCount"),
			pierceCount = safeNum(out.PierceCount),
			forkCount = safeNum(out.ForkCountMax),
			activeBuffs = activeBuffs,
			blasphemyCurses = blasphemyCurses,
			curseByHand = curseByHand,
			ghostShroudInterval = (select(1, collectGhostDanceInfo(mainEnv, out))),
			ghostShroudCap = (select(2, collectGhostDanceInfo(mainEnv, out))),
			elementRolls = elementRolls,
			trinityLevel = (select(1, activeTrinityInfo(mainEnv, out, activeWs))),
			trinityGain = (select(2, activeTrinityInfo(mainEnv, out, activeWs))),
			shockChance = safeNum(out.ShockChance),
			igniteChance = (out.IgniteChancePerHit ~= nil) and safeNum(out.IgniteChancePerHit) or safeNum(out.IgniteChance),
			igniteChancePerHit = safeNum(out.IgniteChancePerHit),
			freezeChance = safeNum(out.FreezeBuildupAvg),
			freezeBuildupAvg = safeNum(out.FreezeBuildupAvg),
			electrocuteBuildupAvg = safeNum(out.ElectrocuteBuildupAvg),
			pinBuildupAvg = safeNum(out.PinBuildupAvg),
			heavyStunBuildupAvg = safeNum(out.HeavyStunBuildupAvg),
			damageTakenOnBlock = safeNum(out.DamageTakenOnBlock),
			armourAppliesToElePct = armourAppliesToElePct,
			eternalYouth = eternalYouth or esRechargeAppliesToLife,
			bleedChance = safeNum(out.BleedChance),
			poisonChance = safeNum(out.PoisonChance),
			canGainRage = hasFlag("Condition:CanGainRage"),
			canArmourBreak = hasFlag("Condition:CanArmourBreak"),
			canParry = hasFlag("CanParry"),
			canWither = hasFlag("Condition:CanWither"),
			additionalRingSlot = hasFlag("AdditionalRingSlot"),
			socketRunesOnCharacter = hasFlag("SocketRunesOnCharacter"),
			staggerDelayPct = staggerDelayPct,
			staggerDelaySeconds = staggerDelaySeconds,
			staggerIsDot = staggerIsDot,
			cannotDodgeRoll = cannotDodgeRoll,
			noLifeFlaskRecovery = noLifeFlaskRecovery,
			recoveryFlasks = equippedRecoveryFlasks(build, modDB, activeWs),
			chaosImmune = chaosImmune,
			chaosNotDoubleESDamage = hasFlag("ChaosNotDoubleESDamage"),
			mindOverMatterPct = mindOverMatterPct,
			manaUnreserved = manaUnreserved,
			bloodMagic = hasBloodMagic,
			lifeCost = lifeCost,
			lifePerSecondCost = lifePerSecondCost,
			lifePercentCost = lifePercentCost,
			lifeLostPctOnUse = lostOnUse,
			esLostPctOnUse = lostOnUse,
			lifePercentPerSecondCost = lifePercentPerSecondCost,
			esCost = esCost,
			esPerSecondCost = esPerSecondCost,
			lifeRecharge = lifeRechargeVal,
			esRechargeAppliesToEs = esRechargeAppliesToEs,
			esRechargeAppliesToLife = esRechargeAppliesToLife,
			selfIgniteOnCrit = selfIgniteOnCrit,
			esSacrificePctOnCast = esSacrificePctOnCast,
			esSacrificeMore = esSacrificeMore,
			hasInfernalFlame = hasInfernalFlame,
			eternalLife = eternalLife,
			canAggravateBleed = canAggravateBleed,
			strikesDealSplash = strikesDealSplash or hasSkillOrGlobalFlag("MeleeSplash"),
			resonanceKeystone = resonanceKeystone,
			allocatedAscNotables = allocatedAscNotables,
			allocatedKeystones = allocatedKeystones,
			disabledItemSlots = disabledItemSlots,
			augmentLimitWarnings = augmentLimitWarnings,
			hasEquippedWeapon = hasEquippedWeapon,
			equippedWeapon1Type = tostring(equippedWeapon1Type or ""),
			equippedWeapon2Type = tostring(equippedWeapon2Type or ""),
			hollowPalmActive = hollowPalmActive,
			coldCannotFreeze = hasFlag("ColdCannotFreeze"),
			lightningCanFreeze = hasFlag("LightningCanFreeze"),
			fireCanShock = hasFlag("FireCanShock"),
			coldCanIgnite = hasFlag("ColdCanIgnite"),
			cannotFreeze = hasSkillOrGlobalFlag("CannotFreeze"),
			cannotShock = hasSkillOrGlobalFlag("CannotShock"),
			cannotChill = hasSkillOrGlobalFlag("CannotChill"),
			cannotIgnite = hasSkillOrGlobalFlag("CannotIgnite"),
			cannotStun = hasSkillOrGlobalFlag("CannotStun") or hasSkillOrGlobalFlag("CannotHeavyStun"),
			cannotElectrocute = hasSkillOrGlobalFlag("CannotElectrocute"),
			dealNoPhysical = hasSkillOrGlobalFlag("DealNoPhysical"),
			dealNoElemental = hasSkillOrGlobalFlag("DealNoElemental"),
			dealNoChaos = hasSkillOrGlobalFlag("DealNoChaos"),
			dealNoFire = hasSkillOrGlobalFlag("DealNoFire"),
			dealNoCold = hasSkillOrGlobalFlag("DealNoCold"),
			dealNoLightning = hasSkillOrGlobalFlag("DealNoLightning"),
			activeTotemLimit = activeTotemLim,
			totemReservation = activeTotemReservation(build.calcsTab.mainEnv),
			runningLeech = runningLeech,
			bleedDPS = safeNum(out.BleedDPS),
			bleedDuration = safeNum(out.BleedDuration),
			cullMultiplier = safeNum(out.CullMultiplier or 1),
			bloodLossHitDPS = dmgOut == skOut and safeNum(out.PhysicalHitBloodLoss) / 100 * math.max(0, physicalDps - physDotDps) or 0,
			bloodLossKillLeech = safeNum(out.KilledBloodLossLifeLeech) / 100,
			bloodLossConsumeLeech = safeNum(out.ConsumedBloodLossLifeLeech) / 100,
			bloodLossLeechDuration = safeNum(out.PhysicalHitBloodLoss) > 0 and safeNum(out.LifeLeechDuration) or 0,
			reservationDpsMultiplier = safeNum(out.ReservationDpsMultiplier or 1),
			movingSkillSpeed = safeNum(out.MovementSpeedWhileUsingSkill),
			presenceRadius = safeNum(out.PresenceRadius),
			presenceExposes = hasPresenceOffense(modDB),
			shockwaveAverageDamage = sunderShockwaveHit(activeGe, activeSsIdx),
			areaRadius = safeNum(out.AreaOfEffectRadius),
			skillDuration = safeNum(out.Duration),
			stormSeconds = stormSeconds(mainSkill, out),
			finalComboPart = thirdPart == 1 and finalPart > 1 and finalPart or 0,
			pulseSeconds = pulseMs / 1000,
			ailmentDPS = ailmentDps,
			firstAilmentDPS = firstAilmentDps,
			firstPoisonDPS = firstPoisonDps,
			ailmentSeconds = ailmentSeconds,
			detonationTimeMult = detonationTimeMult,
			igniteDPS = safeNum(out.IgniteDPS),
			ignitePerDamage = safeNum(ignitePerDamage),
			igniteDuration = safeNum(out.IgniteDuration),
			poisonDPS = safeNum(out.PoisonDPS),
			impaleDPS = safeNum(out.ImpaleDPS),
			physicalDPS = physicalDps,
			fireDPS = fireDps,
			coldDPS = coldDps,
			lightningDPS = lightningDps,
			chaosDPS = chaosDps,
			wallLength = safeNum(out.WallMaximumLength),
			wallLimit = safeNum(out.ShieldWallLimit),
			wallDelay = safeNum(out.WallExpandDelay),
			wallRadius = safeNum(mainSkill and mainSkill.skillData and mainSkill.skillData.radiusSecondary),
			wallReach = safeNum(out.AreaOfEffectRadius),
			fissureCount = safeNum(out.FissureCount),
			skillFlags = skillFlagsOut,
			boltCount = safeNum(out.BoltCount),
			effectiveBoltCount = safeNum(out.EffectiveBoltCount),
			chanceToNotConsumeAmmo = safeNum(out.ChanceToNotConsumeAmmo),
			-- Preview includes repeats in Speed but bills one use for the sequence.
			averageBurstHits = safeNum((mainSkill and mainSkill.skillData and mainSkill.skillData.averageBurstHits)
				or (safeNum(out.Repeats) > 1 and out.Repeats)),
			burstMoreSpeed = safeNum(mainSkill and mainSkill.skillData and mainSkill.skillData.flickersMoreSpeed),
			firingRate = safeNum(out.FiringRate),
			clipBonus = clipBonus(mainSkill),
			reloadTime = safeNum(out.ReloadTime),
			effectiveReloadTime = safeNum(out.EffectiveReloadTime),
			canShotgun = mainCanShotgun,
			projectilesNotFired = mainProjNotFired,
			spreadStdDev = mainSpreadStdDev,
			consumesFreeze = skillFlagsOut.consumesFreeze,
			maximumRage = safeNum(out.MaximumRage or data.gameConstants.BaseMaximumRage),
			minimumRage = safeNum(out.MinimumRage),
			currentRage = safeNum(out.Rage),
			vampiricSupportInterval = safeNum(out.VampiricSupportInterval),
			lifeLeechOverflow = out.LifeLeechOverflow == true,
			lifeLeechFullFactor = safeNum(out.LifeLeechFullFactor or 1),
			rageLifeLossOnUse = safeNum(out.RageLifeLossOnUse),
			lifeLossPercentPerFiveRage = safeNum(out.LifeLossPercentPerFiveRage),
			frenzyCapacity = safeNum(out.FrenzyChargesMax) - safeNum(out.FrenzyChargesMin),
			removableFrenzy = safeNum(out.RemovableFrenzyCharges),
			frenzyDuration = safeNum(out.FrenzyChargesDuration),
			rageRegen = safeNum(out.RageRegenRecovery),
			rageLossDelay = safeNum(out.InherentRageLossDelay or data.gameConstants.BaseRageLossDelayMs / 1000),
			rageLossRate = safeNum(out.InherentRageLoss or data.gameConstants.BaseRageLossPerMinute / 60),
			rageHitInterval = 0.5, -- Rage glossary, shared by all hits
			rageOnHit = safeNum(out.RageOnHit),
			gainMaximumRageOnHitChance = safeNum(out.GainMaximumRageOnHitChance),
			rageOnIgnite = safeNum(out.RageOnIgnite),
			rageOnKill = safeNum(out.RageOnKill),
			rageCost = safeNum(out.RageforgedCost or out.RageCost),
			rageSkipChance = safeNum(out.RageSkipChance),
			canApplyFireExposure = hasFlag("Condition:CanApplyFireExposure"),
			canApplyColdExposure = hasFlag("Condition:CanApplyColdExposure"),
			canApplyLightningExposure = hasFlag("Condition:CanApplyLightningExposure"),
			hasNativeExposure = hasNativeExposureSource(mainEnv, modDB),
			canApplyCriticalWeakness = canApplyCritWeak,
			criticalWeaknessSources = critWeakSources,
			canCorrode = canCorrode,
			haveCompanion = hasFlag("Condition:HaveCompanion"),
			canHaveTailwind = hasFlag("Condition:CanHaveTailwind"),
			canBlind = canBlind,
			canMaim = canMaim,
			canImpale = canImpale,
			canIntimidate = canIntimidate,
			cannotApplyCurses = hasFlag("CannotApplyCurses"),
			poisonStacksMax = safeNum(out.PoisonStacksMax),
			-- A strike that hits with both weapons poisons twice. PoisonDPS counts that, the damage of one Poison cannot.
			poisonsPerUse = mainSkill and (mainSkill.activeEffect.statSet.skillFlags or {}).bothWeaponAttack
				and mainSkill.skillData.doubleHitsWhenDualWielding and 2 or 1,
			moveSpeedMod = safeNum(out.EffectiveMovementSpeedMod),
			str = safeNum(out.Str),
			dex = safeNum(out.Dex),
			int = safeNum(out.Int),
			reqStr = safeNum(out.ReqStr),
			reqDex = safeNum(out.ReqDex),
			reqInt = safeNum(out.ReqInt),
		},
	}

	-- Recompute effective reqStr/reqDex/reqInt from mainEnv.requirementsTable to fix PoB2 PoE2 1.0 gaps:
	--   1. PoE2 0.3/1.0 removed the legacy +5 attr per support gem rule (PoB2 CalcSetup still adds "Support Gems").
	--   2. Gemling Legionnaire "Adaptive Capability" satisfies Gem reqs with highest attribute.
	--   3. Unparsed 1.0 passive mods: "Martial Weapons have X% reduced Attribute Requirements" (Manifold Master, Vaal Artefacts).
	--   4. Unparsed 1.0 unique mod: "Ignore Strength Requirements of main hand Weapon" (Treefingers).
	if modDB and mainEnv and mainEnv.requirementsTable then
		local ignoreAttr = modDB:Flag(nil, "IgnoreAttributeRequirements")
		if ignoreAttr then
			res.stats.reqStr, res.stats.reqDex, res.stats.reqInt = 0, 0, 0
		else
			local sVal, dVal, iVal = res.stats.str, res.stats.dex, res.stats.int
			local highestAttr = math.max(sVal, dVal, iVal)
			local gemAttrHighest = modDB:Flag(nil, "GemAttributeRequirementsSatisfiedByHighestAttribute")
			local reqMultItem = safeNum(out.GlobalItemAttributeRequirements)
			if reqMultItem <= 0 then reqMultItem = 1 end
			local reqMultGem = safeNum(out.GlobalGemAttributeRequirements)
			if reqMultGem <= 0 then reqMultGem = 1 end
			local reqMultWeapon = safeNum(out.GlobalWeaponAttributeRequirements)
			if reqMultWeapon <= 0 then reqMultWeapon = 1 end
			local strMelees = modDB:Flag(nil, "StrengthSatisfiesMeleeWeaponsAndSkills")

			-- ModParser.lua already parses "Martial Weapons have X% reduced Attribute Requirements"
			-- into GlobalWeaponAttributeRequirements; do not apply it a second time here.
			local martialRedPct = 0
			local martialMult = 1

			-- Scan equipped items for unparsed 1.0 attribute-requirement mods:
			--   - Treefingers: "Ignore Strength Requirements of main hand Weapon"
			--   - The Vertex: "Equipment has no Attribute Requirements" / "Skill Gems have no Attribute Requirements"
			local ignoreMainHandStr = false
			local ignoreEquipAttr = false
			local ignoreGemAttr = false
			local hasCowardsLegacy = false
			for _, eqItem in pairs(activeItemList or {}) do
				local rawTxt = eqItem and eqItem.raw
				if type(rawTxt) == "string" then
					local lowRaw = rawTxt:lower()
					if lowRaw:find("ignore strength requirements of main hand weapon", 1, true) then
						ignoreMainHandStr = true
					end
					if lowRaw:find("equipment has no attribute requirements", 1, true) then
						ignoreEquipAttr = true
					end
					if lowRaw:find("skill gems have no attribute requirements", 1, true) then
						ignoreGemAttr = true
					end
					if lowRaw:find("you count as on low life", 1, true) then
						hasCowardsLegacy = true
					end
				end
			end

			-- Coward's Legacy ("You count as on Low Life") + poe.ninja's conditionLowLife=true makes PoB2 CalcDefence
			-- evaluate EHP/MaxHit at 35% of Max Life even when the character is at 100% Life! Scale back to true 100% Life pool.
			if hasCowardsLegacy and mainEnv.configInput and mainEnv.configInput["conditionLowLife"] then
				local lifeMax = safeNum(out.Life)
				local lifeUnres = safeNum(out.LifeUnreserved)
				local lifeRec = safeNum(out.LifeRecoverable)
				if lifeMax > 10 and lifeUnres >= lifeMax * 0.65 and lifeRec > 0 and lifeRec < lifeUnres * 0.90 then
					local esPool = safeNum(out.EnergyShield)
					local momFrac = math.min(1, math.max(0, safeNum(mindOverMatterPct) / 100))
					local momPool = safeNum(manaUnreserved) * momFrac
					local curPool = lifeRec + esPool + momPool
					local fullPool = lifeUnres + esPool + momPool
					local llScale = math.min(3.0, math.max(1.0, fullPool / math.max(1, curPool)))
					if res.stats.totalEHP then res.stats.totalEHP = res.stats.totalEHP * llScale end
					if res.stats.physMaxHit then res.stats.physMaxHit = res.stats.physMaxHit * llScale end
					if res.stats.fireMaxHit then res.stats.fireMaxHit = res.stats.fireMaxHit * llScale end
					if res.stats.coldMaxHit then res.stats.coldMaxHit = res.stats.coldMaxHit * llScale end
					if res.stats.lightningMaxHit then res.stats.lightningMaxHit = res.stats.lightningMaxHit * llScale end
					if not chaosImmune and res.stats.chaosMaxHit then
						res.stats.chaosMaxHit = res.stats.chaosMaxHit * llScale
					end
				end
			end

			-- Detect Knight's Cultural Banner Meta skills (e.g. Ezomyte Standard) whose socketed curses
			-- shouldn't impose 116+ INT requirements on a 20-INT Knight, plus The Coming Calamity's
			-- free Lv 18 Heralds (0 attr reqs).
			local bannerExemptGems = {}
			local hasComingCalamity = false
			for _, eqItem in pairs(activeItemList or {}) do
				local rawTxt = eqItem and eqItem.raw
				if type(rawTxt) == "string" then
					local lowRaw = rawTxt:lower()
					if lowRaw:find("the coming calamity", 1, true) or lowRaw:find("herald skills have no reservation", 1, true) then
						hasComingCalamity = true
					end
				end
			end
			if build.skillsTab and build.skillsTab.socketGroupList then
				for _, sg in ipairs(build.skillsTab.socketGroupList) do
					local hasBanner = false
					for _, gm in ipairs(sg.gemList or {}) do
						local skId = tostring(gm.skillId or (gm.gemData and gm.gemData.grantedEffectId) or "")
						if skId:find("CulturalBanner", 1, true) then
							hasBanner = true
							break
						end
					end
					if hasBanner then
						for _, gm in ipairs(sg.gemList or {}) do
							bannerExemptGems[gm] = true
						end
					end
				end
			end

			local casterWeaponTypes = { Wand = true, Staff = true, Sceptre = true }
			local effReq = { Str = 0, Dex = 0, Int = 0 }
			for _, attr in ipairs({ "Str", "Dex", "Int" }) do
				local bestReq = 0
				for _, rSrc in ipairs(mainEnv.requirementsTable) do
					local rawR = safeNum(rSrc[attr])
					if rawR > 0 and rSrc.source ~= "Support Gems" then
						local req = 0
						local skipReq = false
						if rSrc.source == "Item" then
							if ignoreEquipAttr then
								skipReq = true
							else
								local base = rSrc.sourceItem and rSrc.sourceItem.base
								local isWep = base and base.weapon
								if isWep then
									local wType = base.type or ""
									local extraMult = (martialRedPct > 0 and not casterWeaponTypes[wType]) and martialMult or 1
									req = math.floor(rawR * reqMultWeapon * extraMult)
									if ignoreMainHandStr and attr == "Str" and rSrc.sourceSlot and baseWeaponSlotName(rSrc.sourceSlot) == "Weapon 1" then
										skipReq = true
									end
								else
									req = math.floor(rawR * reqMultItem)
								end
							end
						elseif rSrc.source == "Gem" then
							local sgGem = rSrc.sourceGem
							local sgNameLow = tostring((sgGem and sgGem.nameSpec) or ""):lower()
							if ignoreGemAttr or (sgGem and bannerExemptGems[sgGem]) or (hasComingCalamity and (sgNameLow == "herald of ash" or sgNameLow == "herald of ice" or sgNameLow == "herald of thunder")) then
								skipReq = true
							else
								req = math.floor(rawR * reqMultGem)
							end
						else
							req = math.floor(rawR)
						end
						if not skipReq then
							local meleeSat = strMelees and attr ~= "Str" and (
								(rSrc.source == "Item" and rSrc.sourceItem and rSrc.sourceItem.base and rSrc.sourceItem.base.weapon and mainEnv.data and mainEnv.data.weaponTypeInfo and mainEnv.data.weaponTypeInfo[rSrc.sourceItem.base.type] and mainEnv.data.weaponTypeInfo[rSrc.sourceItem.base.type].melee)
								or (rSrc.source == "Gem" and rSrc.sourceGem and rSrc.sourceGem.gemData and rSrc.sourceGem.gemData.tags and rSrc.sourceGem.gemData.tags.melee)
							)
							local satVal = (gemAttrHighest and rSrc.source == "Gem") and highestAttr or bestReq
							if meleeSat then satVal = math.max(satVal, sVal) end
							if req > satVal and req > bestReq then
								bestReq = req
							end
						end
					end
				end
				effReq[attr] = bestReq
			end
			res.stats.reqStr = effReq.Str
			res.stats.reqDex = effReq.Dex
			res.stats.reqInt = effReq.Int
		end
	end

	if includeExports then
		local okXml, xmlOut = pcall(function()
			return build:SaveDB("code")
		end)
		if okXml and type(xmlOut) == "string" then
			res.pobXml = xmlOut
		end
		if _BuildExportPoE2 then
			local meta = exportMeta or { name = "PoE2 Engine Build", author = "PoE2 Build Engine", description = "" }
			local okPoe2, poe2Json = pcall(function()
				return _BuildExportPoE2.Export(build, meta, {
					specIndex = build.treeTab.activeSpec,
					skillSetId = build.skillsTab.activeSkillSetId,
					itemSetId = build.itemsTab.activeItemSetId,
				})
			end)
			if okPoe2 and type(poe2Json) == "string" then
				res.poe2BuildJson = poe2Json
			end
		end
	end

	return res
end

local function recover(out)
    if not out then return nil end
    local r = { LifeLeechFullFactor = safeNum(out.LifeLeechFullFactor or 1) }
    for _,key in ipairs({"LifeLeechOverflow","LifeLeechOnFull","LifeRegenOverflow","LifeFlaskOverflow","ManaRegenOverflow","ManaFlaskOverflow"}) do
        r[key] = out[key] and 1 or 0
    end
    for _,res in ipairs({"Life","Mana","EnergyShield"}) do
        for _,k in ipairs({"LeechAmountPerHit","LeechAmountInstant","LeechDuration","LeechInstantProportion","LeechRateTotal","OnHit","RegenRecovery","Unreserved"}) do
            r[res..k]=safeNum(out[res..k])
        end
    end
    return r
end
local _WITNESS_ACCEL_ALL = { nodeAlloc = true, requirementsItems = true, requirementsGems = true, skills = true, everything = true }
local _WITNESS_ACCEL_NO_SKILLS = { nodeAlloc = true, requirementsItems = true, requirementsGems = true }

local function collectGroupWitnesses(targetIndices)
	local witnesses = {}
	if not (build and build.skillsTab and build.skillsTab.socketGroupList) then
		return witnesses
	end
	local targetSet = nil
	if type(targetIndices) == "table" and #targetIndices > 0 then
		targetSet = {}
		for i = 1, #targetIndices do
			local idx = tonumber(targetIndices[i])
			if idx then
				targetSet[idx] = true
			end
		end
	end
	local savedMainGrp = tonumber(build.mainSocketGroup) or 1
	local calcsMod = build.calcsTab and build.calcsTab.calcs
	local useDirect = _skipScreenWork and calcsMod and calcsMod.initEnv and calcsMod.perform and build.skillsTab.GetSocketGroupWeaponSet
	local calcFunc = nil
	local envByWs = nil
	local nodeModsCache = nil
	local origBuildModList = nil

	local function ensureCalcFunc()
		if not calcFunc then
			if not build.calcsTab or not build.calcsTab.miscCalculator then
				build.calcsTab:BuildOutput()
			end
			local okC, cf = pcall(build.calcsTab.GetMiscCalculator, build.calcsTab)
			if okC and cf then
				calcFunc = cf
			end
		end
		return calcFunc
	end

	local function evalWitnessGroup(gIdx, statSetMutated)
		if useDirect then
			local grp = build.skillsTab.socketGroupList[gIdx]
			local ws = build.skillsTab:GetSocketGroupWeaponSet(grp)
			local mainEnv = build.calcsTab and build.calcsTab.mainEnv
			-- Zero-cost reuse when this group's active skill was ALREADY evaluated by CalcTriggers into triggerSourceCache!
			if not statSetMutated and mainEnv and mainEnv.triggerSourceCache and mainEnv.weaponSet == ws then
				local wantIdx = grp.mainActiveSkill or 1
				local matched = 0
				local targetSk = nil
				for _, sk in ipairs(mainEnv.player.activeSkillList or {}) do
					if sk.socketGroup == grp then
						matched = matched + 1
						targetSk = sk
						if matched == wantIdx then break end
					end
				end
				if targetSk and not targetSk.triggeredBy and not (targetSk.skillData and targetSk.skillData.triggered)
						and not (targetSk.skillModList and targetSk.skillModList:HasMod("BASE", targetSk.skillCfg, "ImpaleChance")) then
					local cached = mainEnv.triggerSourceCache[cacheSkillUUID(targetSk, mainEnv)]
					if cached and cached.Env and cached.ActiveSkill == cached.Env.player.mainSkill
							and cached.ActiveSkill.socketGroup == grp then
						return cached.Env.player.output
					end
				end
			end
			if mainEnv then
				mainEnv._engineWitnessCache = mainEnv._engineWitnessCache or { envByWs = {}, nodeModsCache = {} }
				envByWs = mainEnv._engineWitnessCache.envByWs
				nodeModsCache = mainEnv._engineWitnessCache.nodeModsCache
			else
				envByWs = envByWs or {}
				nodeModsCache = nodeModsCache or {}
			end
			if not origBuildModList then
				origBuildModList = calcsMod.buildModListForNodeList
				calcsMod.buildModListForNodeList = function(envArg, nodeListArg, finishJewels, includeKeystoneMods)
					if envArg and envArg.mode == "CALCULATOR" and nodeListArg == envArg.allocNodes and finishJewels then
						local key = tostring(envArg.weaponSet or 0) .. (includeKeystoneMods and ":K" or ":N")
						local hit = nodeModsCache[key]
						if hit then
							return hit
						end
						local res = origBuildModList(envArg, nodeListArg, finishJewels, includeKeystoneMods)
						nodeModsCache[key] = res
						return res
					end
					return origBuildModList(envArg, nodeListArg, finishJewels, includeKeystoneMods)
				end
			end
			local slot = envByWs[ws]
			if not slot then
				local cachedDBs = mainEnv and mainEnv._engineCachedDBs
				local seedSpec = cachedDBs and {
					cachedPlayerDB = cachedDBs[1],
					cachedEnemyDB = cachedDBs[2],
					cachedMinionDB = cachedDBs[3],
				} or nil
				local env, cP, cE, cM = calcsMod.initEnv(build, "CALCULATOR", { mainSocketGroup = gIdx }, seedSpec)
				cP = cP or (cachedDBs and cachedDBs[1])
				cE = cE or (cachedDBs and cachedDBs[2])
				cM = cM or (cachedDBs and cachedDBs[3])
				local trigCache = {}
				if not statSetMutated and mainEnv and mainEnv.weaponSet == ws and mainEnv.triggerSourceCache then
					for k, v in pairs(mainEnv.triggerSourceCache) do
						trigCache[k] = v
					end
				end
				local skillPool = { cP = cP, cE = cE, cM = cM, accel = _WITNESS_ACCEL_ALL, envs = {} }
				env.triggerSourceCache = trigCache
				env._engineSkillPool = skillPool
				calcsMod.perform(env, true)
				slot = {
					env = env,
					cP = cP,
					cE = cE,
					cM = cM,
					trigCache = trigCache,
					skillPool = skillPool,
					hasSocketOrGroupProps = env.modDB:HasMod("LIST", nil, "SocketProperty") or env.modDB:HasMod("LIST", nil, "GroupProperty"),
					hasWeaponSetEnvs = (env.weaponSetEnvs ~= nil),
					skillsDirty = (statSetMutated == true),
				}
				envByWs[ws] = slot
				return env.player.output
			end
			if not statSetMutated and not slot.skillsDirty and not slot.hasSocketOrGroupProps and not slot.hasWeaponSetEnvs then
				local targetSkill = nil
				local wantIdx = grp.mainActiveSkill or 1
				local matched = 0
				for _, sk in ipairs(slot.env.player.activeSkillList or {}) do
					if sk.socketGroup == grp then
						matched = matched + 1
						targetSkill = sk
						if matched == wantIdx then
							break
						end
					end
				end
				if targetSkill then
					slot.env = calcsMod.initEnv(build, "CALCULATOR", { mainSocketGroup = gIdx }, {
						cachedPlayerDB = slot.cP,
						cachedEnemyDB = slot.cE,
						cachedMinionDB = slot.cM,
						env = slot.env,
						accelerate = _WITNESS_ACCEL_ALL,
					})
					slot.env.player.mainSkill = targetSkill
					slot.env.triggerSourceCache = slot.trigCache
					slot.env._engineSkillPool = slot.skillPool
					calcsMod.perform(slot.env, true)
					return slot.env.player.output
				end
			end
			slot.env = calcsMod.initEnv(build, "CALCULATOR", { mainSocketGroup = gIdx }, {
				cachedPlayerDB = slot.cP,
				cachedEnemyDB = slot.cE,
				cachedMinionDB = slot.cM,
				env = slot.env,
				accelerate = _WITNESS_ACCEL_NO_SKILLS,
			})
			slot.env.triggerSourceCache = statSetMutated and {} or slot.trigCache
			slot.env._engineSkillPool = slot.skillPool
			calcsMod.perform(slot.env, true)
			slot.skillsDirty = (statSetMutated == true)
			return slot.env.player.output
		end
		local cf = ensureCalcFunc()
		if not cf then return nil end
		return cf({ mainSocketGroup = gIdx }, false, nil, true)
	end

	-- The full-break config overrides current Armour to zero. Retain the enemy's
	-- original Config value so rotation pricing is stable on the second pass.
	local enemy = build.calcsTab.mainEnv and build.calcsTab.mainEnv.enemy
	local baseArmour = enemy and enemy.modDB and enemy.modDB:Sum("BASE", { source = "Config" }, "Armour") or 0
	local okLoop, loopErr = pcall(function()
	for gIdx, grp in ipairs(build.skillsTab.socketGroupList) do
		local g1Pre = grp and grp.gemList and grp.gemList[1]
		local g1PreId = g1Pre and ((g1Pre.gemData and g1Pre.gemData.grantedEffectId) or (g1Pre.grantedEffect and g1Pre.grantedEffect.id) or g1Pre.skillId) or ""
		if (not targetSet or targetSet[gIdx]) and grp and grp.enabled ~= false and g1Pre
			and (gIdx == savedMainGrp or not grp.source or grp._engineGrant or #grp.gemList > 1
				or g1PreId == "UniqueWitheringPresencePlayer" or g1PreId == "WitheringPresencePlayer") then
			local g1 = g1Pre
			local gd = g1.gemData
			local ge = (gd and gd.grantedEffect) or g1.grantedEffect or (g1.skillId and data.skills and data.skills[g1.skillId])
			local ge2 = gd and gd.additionalGrantedEffectId1 and data.skills and data.skills[gd.additionalGrantedEffectId1]
			local st1 = (ge and ge.skillTypes) or {}
			local st2 = (ge2 and ge2.skillTypes) or {}
			local gtags = (gd and gd.tags) or {}
			local isXbow = (SkillType and (st1[SkillType.CrossbowAmmoSkill] == true or st1[SkillType.CrossbowSkill] == true or st2[SkillType.CrossbowSkill] == true)) or (gtags.ammunition == true)
			local isReservation = (not isXbow) and ((SkillType and st1[SkillType.HasReservation] == true) or (gtags.persistent == true and (tonumber(gd and gd.spiritCost) or 0) > 0))
			local isHerald = (gtags.herald == true) or (string.find(string.lower(tostring((gd and gd.name) or g1.nameSpec or "")), "^herald of ") ~= nil)
			local isMinion = (SkillType and (st1[SkillType.CreatesMinion] == true or st1[SkillType.Minion] == true)) or (gtags.minion == true)
			local isCurse = (SkillType and st1[SkillType.AppliesCurse] == true) or (gtags.curse == true)
			local isMark = (SkillType and st1[SkillType.Mark] == true) or (gtags.mark == true)
			local isMerging = (SkillType and (st1[SkillType.Merging] == true or st2[SkillType.Merging] == true)) or (gtags.merging == true)
			local isConsumesFreeze = (SkillType and (st1[SkillType.SkillConsumesFreeze] == true or st2[SkillType.SkillConsumesFreeze] == true)) or false
			local isMeta = (SkillType and st1[SkillType.Meta] == true) or (gtags.meta == true)
			local gwGe = (ge2 and ge2.statSets and #ge2.statSets > 0) and ge2 or ge
			local gwSsIdx = 1
			if type(g1.statSetCalcs) == "number" then
				gwSsIdx = g1.statSetCalcs
			elseif type(g1.statSet) == "number" then
				gwSsIdx = g1.statSet
			elseif type(g1.statSetCalcs) == "table" then
				if gwGe and gwGe.id and tonumber(g1.statSetCalcs[gwGe.id]) then
					gwSsIdx = tonumber(g1.statSetCalcs[gwGe.id])
				else
					for _, v in pairs(g1.statSetCalcs) do
						if tonumber(v) then gwSsIdx = tonumber(v); break end
					end
				end
			elseif type(g1.statSet) == "table" then
				if gwGe and gwGe.id and tonumber(g1.statSet[gwGe.id]) then
					gwSsIdx = tonumber(g1.statSet[gwGe.id])
				else
					for _, v in pairs(g1.statSet) do
						if tonumber(v) then gwSsIdx = tonumber(v); break end
					end
				end
			end
			local gwSs = (gwGe and gwGe.statSets and (gwGe.statSets[gwSsIdx] or gwGe.statSets[1])) or nil
			local gwCanShotgun = isMerging
			local gwProjNotFired = false
			local gwSpreadStd = 0
			if type(gwSs) == "table" then
				for _, stName in ipairs(gwSs.stats or {}) do
					if stName == "projectiles_can_shotgun" then
						gwCanShotgun = true
					elseif stName == "projectiles_are_not_fired" then
						gwProjNotFired = true
					end
				end
				for _, cs in ipairs(gwSs.constantStats or {}) do
					if type(cs) == "table" and cs[1] == "projectiles_normal_distribution_spread_standard_deviation" then
						gwSpreadStd = tonumber(cs[2]) or 0
					elseif type(cs) == "table" and cs[1] == "total_projectile_spread_angle_override" then
						gwSpreadStd = (tonumber(cs[2]) or 0) / math.sqrt(12) -- an even fan of this total angle
					end
				end
			end
			if gwProjNotFired then
				gwCanShotgun = false
			end

			local gOut = nil
			local maxStages = 0
			if st1[SkillType.Channel] and ge and ge.name then
				for _, skill in ipairs(build.calcsTab.mainEnv.player.activeSkillList) do
					if skill.socketGroup == grp and skill.activeEffect.grantedEffect == ge and skill.skillModList then
						maxStages = skill.skillModList:Sum("BASE", skill.skillCfg, "Multiplier:" .. ge.name:gsub("%s+", "") .. "MaxStages")
						break
					end
				end
			end
			-- A periodic reservation needs a duration calculation even though
			-- its own DPS is zero. Read the enabled instance with level and
			-- quality bonuses applied, never an item tooltip or a gem name.
			local witherPeriod = 0
			local chaosDebuff, debuffMultiplier = false, 0
			for _, mod in ipairs(gwSs and gwSs.baseMods or {}) do
				if mod.name == "Multiplier:ChaosDebuff" and mod[1] and mod[1].effectType == "Debuff" and not mod[2] then
					chaosDebuff = true
				elseif mod.name == "DPS" and mod.type == "MORE" and mod[1] and mod[1].var == "ChaosDebuff" then
					local count = enemy.modDB:GetMultiplier("ChaosDebuff")
					debuffMultiplier = 1 + (count * mod.value + (mod[1].base or 0)) / 100
				end
			end
			local hasWitherFreq = (gwSs and gwSs.statMap and gwSs.statMap.skill_withering_presence_frequency_ms ~= nil)
				or (gwSs and gwSs.stats and isValueInArray(gwSs.stats, "skill_withering_presence_frequency_ms"))
				or (gwGe and (gwGe.id == "WitheringPresencePlayer" or gwGe.id == "UniqueWitheringPresencePlayer"))
			if hasWitherFreq then
				local env = build.calcsTab.mainEnv
				for _, skill in ipairs(env.player.activeSkillList) do
					if skill.socketGroup == grp and skill.activeEffect.grantedEffect == gwGe and not (skill.skillFlags and skill.skillFlags.disable) then
						local stats = calcLib.buildSkillInstanceStats(skill.activeEffect, gwGe, gwSs, env.useAltGemQualityStats)
						witherPeriod = safeNum(stats.skill_withering_presence_frequency_ms) / 1000
						break
					end
				end
			end
			local mirageDur, mirageCd = 0, 0
			if gIdx == savedMainGrp then
				gOut = build.calcsTab and build.calcsTab.mainOutput
			elseif (witherPeriod > 0 or (not isReservation) or isMinion or isMeta or (isHerald and grp.source) or grp.includeInFullDPS or (ge and ge.id == "HollowFocusPlayer")) then
				local savedActive, savedCalcs = grp.mainActiveSkill, grp.mainActiveSkillCalcs
				local hostName = (gd and gd.name) or g1.nameSpec or ""
				local hostId = (ge and ge.id) or (gd and gd.grantedEffectId) or ""
				local isMirageHost = (hostId == "MetaMirageArcherPlayer" or hostId == "MetaMirageDeadeyePlayer")
				local isFsohHost = (hostId == "MetaCastFireSpellOnHitPlayer")
				local metaTargetIdx = nil
				if isMeta and (tonumber(grp.mainActiveSkill) or 1) <= 1 and #grp.gemList >= 2 then
					if hostName == "Cast on Elemental Ailment" or hostName == "Cast on Critical" then
						metaTargetIdx = 2
					elseif isMirageHost or isFsohHost then
						local dList = grp.displaySkillList or {}
						if isMirageHost then
							-- Read Duration/Cooldown from the Spawn sub-skill (MirageDeadeyeSpawnPlayer / MirageArcherSpawnPlayer,
							-- hidden=true), NOT MetaMirageDeadeyePlayer whose own Duration/Cooldown are 0/0.
							local spawnId = (hostId == "MetaMirageDeadeyePlayer") and "MirageDeadeyeSpawnPlayer" or "MirageArcherSpawnPlayer"
							local envM = build.calcsTab and build.calcsTab.mainEnv
							for _, skM in ipairs(envM and envM.player and envM.player.activeSkillList or {}) do
								local skGe = skM and skM.activeEffect and skM.activeEffect.grantedEffect
								if skM.socketGroup == grp and skGe and skGe.id == spawnId then
									local okSp, child = pcall(build.calcsTab.calcs.buildActiveSkill, envM, "MAIN", skM)
									local spOut = okSp and child and child.player and child.player.output
									if spOut then
										mirageDur = safeNum(spOut.Duration)
										mirageCd = safeNum(spOut.EffectiveCooldown or spOut.Cooldown)
									end
									break
								end
							end
							if (mirageDur <= 0 or mirageCd <= 0) and #dList >= 1 then
								local okBase, oBase = pcall(evalWitnessGroup, gIdx, false)
								if okBase and oBase then
									if mirageDur <= 0 then mirageDur = safeNum(oBase.Duration) end
									if mirageCd <= 0 then mirageCd = safeNum(oBase.EffectiveCooldown or oBase.Cooldown) end
								end
							end
						end
						local skipIds = {
							MetaMirageArcherPlayer = true,
							MirageArcherSpawnPlayer = true,
							MetaMirageDeadeyePlayer = true,
							MirageDeadeyeSpawnPlayer = true,
							MetaCastFireSpellOnHitPlayer = true,
						}
						for di, dSkill in ipairs(dList) do
							local dGe = dSkill and dSkill.activeEffect and dSkill.activeEffect.grantedEffect
							local dId = (dGe and dGe.id) or ""
							local dTypes = (dSkill and dSkill.skillTypes) or {}
							local dPrimaryGe = dSkill and dSkill.activeEffect and dSkill.activeEffect.gemData and dSkill.activeEffect.gemData.grantedEffect
							local dPrimaryTypes = (dPrimaryGe and dPrimaryGe.skillTypes) or {}
							local blockedMirageAmmo = isMirageHost and dPrimaryTypes[SkillType.CrossbowAmmoSkill] and not dPrimaryTypes[SkillType.MirageArcherCanUse]
							if dId ~= "" and not skipIds[dId] and not blockedMirageAmmo and not (dSkill.skillFlags and dSkill.skillFlags.disable) then
								if (not isFsohHost) or (dTypes[SkillType.Spell] and dTypes[SkillType.Fire] and dTypes[SkillType.Triggerable]) then
									local nextSkill = dList[di + 1]
									local nextTypes = (nextSkill and nextSkill.skillTypes) or {}
									if not (dTypes[SkillType.CrossbowAmmoSkill] and nextSkill and not nextTypes[SkillType.CrossbowAmmoSkill]) then
										metaTargetIdx = di
										break
									end
								end
							end
						end
					end
				end
				local switchedMeta = metaTargetIdx ~= nil
				if switchedMeta then
					grp.mainActiveSkill, grp.mainActiveSkillCalcs = metaTargetIdx, metaTargetIdx
				end
				local okG, oTry = pcall(evalWitnessGroup, gIdx, false)
				if switchedMeta then
					grp.mainActiveSkill, grp.mainActiveSkillCalcs = savedActive, savedCalcs
				end
				if okG and oTry then
					gOut = oTry
				end
			end

			-- The placement and its autonomous slam are distinct skills.
			-- Keep the placement's cost and duration, and sample the slam
			-- only for its own attack rate. Do not change the selected skill.
			local totemAttackSpeed = 0
			if gOut and safeNum(gOut.TotemDuration) > 0 and st2[SkillType.Slam] and st2[SkillType.UsedByTotem] then
				local savedActive, savedCalcs = grp.mainActiveSkill, grp.mainActiveSkillCalcs
				grp.mainActiveSkill, grp.mainActiveSkillCalcs = 2, 2
				local ok, slam = pcall(evalWitnessGroup, gIdx, false)
				grp.mainActiveSkill, grp.mainActiveSkillCalcs = savedActive, savedCalcs
				if ok and slam and safeNum(slam.TotemDuration) == 0 then
					totemAttackSpeed = safeNum(slam.Speed)
				end
			end
			-- A Totem that feeds on Chaos debuffs is placed by the first part of its Gem, and the debuff of its partner is
			-- the second part of the partner's Gem. Preview shows one part of each.
			local debuffDps, debuffDuration, placedDuration = 0, 0, 0
			if gOut and not chaosDebuff and (debuffMultiplier > 0 or (grp.includeInFullDPS and ge and ge.statSets and gwSsIdx == 1)) then
				local wantPart, second = false, false
				if debuffMultiplier > 0 then
					if gIdx == savedMainGrp and safeNum(gOut.TotemDuration) == 0 then
						wantPart = true
					end
				else
					for _, mod in ipairs(ge.statSets[2] and ge.statSets[2].baseMods or {}) do
						second = second or (mod.name == "Multiplier:ChaosDebuff" and mod[1] and mod[1].effectType == "Debuff" and not mod[2])
					end
					wantPart = second
				end
				if wantPart then
					local set, calcs, active, activeCalcs = g1.statSet, g1.statSetCalcs, grp.mainActiveSkill, grp.mainActiveSkillCalcs
					if second then
						g1.statSet, g1.statSetCalcs = { [ge.id] = 2 }, { [ge.id] = 2 }
					else
						grp.mainActiveSkill, grp.mainActiveSkillCalcs = 1, 1
					end
					local ok, part = pcall(evalWitnessGroup, gIdx, second)
					g1.statSet, g1.statSetCalcs, grp.mainActiveSkill, grp.mainActiveSkillCalcs = set, calcs, active, activeCalcs
					if ok and part and second then
						debuffDps, debuffDuration = safeNum(part.ChaosDot), safeNum(part.Duration)
					elseif ok and part then
						placedDuration = safeNum(part.TotemDuration)
					end
				end
			end
			local detonationDamage, impactDps = 0, 0
			local terminalStatSet, terminalDps, terminalAvgDmg, terminalAreaRadius = 0, 0, 0, 0
			local isChargeMoveSpeed = type(gwSs) == "table" and isValueInArray(gwSs.stats, "display_charge_speed_is_move_speed")
			local isChargeTerminal, isTimedPart, untimedDamage, untimedIgniteDps = false, false, 0, 0
			local now, future = recover(gOut), nil
			-- Keep use speed, commitment and infusion supply independent. Never
			-- infer a fire remnant from a shock or from an unlinked reservation.
			local infusionElement, infusionBaseDps, infusionBaseIgnite, siphonFire, manaFuel, flammability
			local FIRE_INFUSED_LABELS = { ["Fire-Infused"] = true, ["Ignited Ground"] = true, ["Firebolts"] = true }
			if gwSs and gwSs.stats and gwGe == ge and ge.statSets and #ge.statSets >= 2
				and isValueInArray(gwSs.stats, "active_skill_consumes_a_fire_infusion") then
				infusionElement = (gwSsIdx > 1 and FIRE_INFUSED_LABELS[gwSs.label]) and "fire" or "base"
			end
			if ge and gwSs and (ge.id == "SiphonElementsPlayer" or ge.id == "IncineratePlayer") then
				local env = build.calcsTab.mainEnv
				for _, skill in ipairs(env.player.activeSkillList) do
					if skill.socketGroup == grp and skill.activeEffect.grantedEffect == ge and not skill.disableReason then
						local values = calcLib.buildSkillInstanceStats(skill.activeEffect, ge, gwSs, env.useAltGemQualityStats)
						siphonFire = safeNum(values["infusion_remnants_%_chance_to_spawn_fire_infusion_on_igniting_an_enemy"])
						flammability = safeNum(gOut and gOut.FlammabilityPerTick)
						manaFuel = safeNum(values["incinerate_fuel_gain_per_mana_spent"])
						break
					end
				end
			end
			local alternateSet
			if gOut and st1[SkillType.Attack] and gwGe == ge and ge.statSets then
				if safeNum(gOut.DetonationLimit) > 0 and safeNum(gOut.DetonationTime) > 0
					and st1[SkillType.DetonatesAfterTime] and #ge.statSets == 2 then
					-- The impact and the ensuing patch are separate hits of one use.
					alternateSet = gwSsIdx == 2 and 1 or 2
				elseif st1[SkillType.Slam] and gwSsIdx == 1 and safeNum(gOut.AverageDamage) == 0
					and ge.statSets[2] and isValueInArray(gwSs.stats, "base_deal_no_damage") then
					-- A non-damaging multi-part wrapper still has a first impact.
					-- Do not assume a later, displaced slam also connects.
					for _, stat in ipairs(gwSs.constantStats or {}) do
						if stat[1] == "dps_display_statset_index" and stat[2] == 1 then
							alternateSet = 2
						end
					end
				elseif isChargeMoveSpeed and gwSsIdx == 1 and ge.statSets[2] then
					-- Travel/charge skills whose speed is governed by movement speed
					-- (e.g. charge-then-slam statSets) report travel footsteps/ticks on
					-- statSet 1 while the terminal slam/collision lives on statSet 2.
					alternateSet = 2
					isChargeTerminal = true
				elseif gwSsIdx > 1 and isValueInArray(gwSs.stats, "perfectly_timed") then
					-- A release outside the timing window lands the plain part.
					alternateSet = 1
					isTimedPart = true
				end
			end
			if not alternateSet and infusionElement == "fire" and gIdx == savedMainGrp and gwGe == ge
				and ge.statSets and #ge.statSets >= 2 and gwSsIdx > 1 then
				alternateSet = 1
			end
			-- Ice Nova and Spark take a Cold Infusion. Their infused part is only of interest next to a supplier.
			local infusedDps
			local takesCold = not alternateSet and gIdx == savedMainGrp and gwGe == ge and gwSsIdx == 1 and ge.statSets
				and #ge.statSets == 2 and ge.statSets[2].label == "Cold-Infused"
			if takesCold then
				for _, other in ipairs(build.skillsTab.socketGroupList) do
					for _, gem in ipairs(other.enabled ~= false and other.gemList or {}) do
						if gem.enabled ~= false and gem.gemData and gem.gemData.grantedEffectId == "FrostBombPlayer" then
							alternateSet = 2
						end
					end
				end
			end
			if alternateSet then
				local savedSet, savedCalcs = g1.statSet, g1.statSetCalcs
				local alt = { [ge.id] = alternateSet }
				g1.statSet, g1.statSetCalcs = alt, alt
				local ok, other = pcall(evalWitnessGroup, gIdx, true)
				g1.statSet, g1.statSetCalcs = savedSet, savedCalcs
				if ok and other and infusionElement == "fire" and alternateSet == 1 then
					local h, d, combined = resolveChannelAdjustedDps(other)
					infusionBaseDps = math.max(combined, h + d)
					infusionBaseIgnite = safeNum(other.IgniteChancePerHit or other.IgniteChance)
				elseif ok and other and takesCold then
					local h, d, combined = resolveChannelAdjustedDps(other)
					infusedDps = math.max(combined, h + d)
				elseif ok and other and isChargeTerminal then
					local tHit, tDot, tComb = resolveChannelAdjustedDps(other)
					terminalStatSet = alternateSet
					terminalDps = math.max(tComb, tHit + tDot)
					terminalAvgDmg = safeNum(other.AverageDamage)
					terminalAreaRadius = safeNum(other.AreaOfEffectRadius)
				elseif isTimedPart then
					untimedDamage = ok and other and safeNum(other.AverageDamage) or 0
					untimedIgniteDps = ok and other and safeNum(other.IgniteDPS) or 0
				elseif ok and other and safeNum(gOut.DetonationLimit) == 0 then
					now = recover(other)
					impactDps = safeNum(other.AverageDamage) * safeNum(gOut.Speed)
				elseif ok and other and safeNum(other.DetonationTime) == gOut.DetonationTime then
					local impact = gwSsIdx == 2 and other or gOut
					local delayed = gwSsIdx == 2 and gOut or other
					local hit, dot, combined = resolveChannelAdjustedDps(impact)
					impactDps = math.max(combined, hit + dot)
					-- Only add the hit, never a second copy of sustained ailments.
					now, future = recover(impact), recover(delayed)
					detonationDamage = safeNum(delayed.AverageDamage)
				end
			end
			-- A Snipe beside another main skill shows its plain arrow. Its last part needs a timed release on a Frozen enemy.
			local frozenPartDamage = 0
			if gOut and gIdx ~= savedMainGrp and ge and ge.id == "SnipePlayer" and gwGe == ge and gwSsIdx == 1 and ge.statSets[3] then
				local savedSet, savedCalcs = g1.statSet, g1.statSetCalcs
				g1.statSet, g1.statSetCalcs = { [ge.id] = 3 }, { [ge.id] = 3 }
				local ok, other = pcall(evalWitnessGroup, gIdx, true)
				g1.statSet, g1.statSetCalcs = savedSet, savedCalcs
				frozenPartDamage = ok and other and safeNum(other.AverageDamage) or 0
			end
			-- The main skill takes a Frenzy Charge whenever Combat Frenzy or Engage has given one. That use has a part of its own.
			local frenzyCooldown = gIdx == savedMainGrp and safeNum(build.calcsTab.mainEnv.modDB:Sum("BASE", nil, "CombatFrenzyCooldown")) or 0
			local chargedPartDamage = 0
			local refill = frenzyCooldown > 0
			if not refill and gIdx == savedMainGrp and st1[SkillType.SkillConsumesFrenzyChargesOnUse] then
				for _, other in ipairs(build.skillsTab.socketGroupList) do
					local lead = other.enabled and other.gemList[1]
					local effect = lead and lead.enabled and lead.gemData and lead.gemData.grantedEffect
					refill = refill or effect and effect.skillTypes and effect.skillTypes[SkillType.SkillConsumesParried]
						and effect.skillTypes[SkillType.GeneratesCharges]
				end
			end
			if refill and gOut and ge and ge.statSets and gwGe == ge and gwSsIdx == 1
				and st1[SkillType.SkillConsumesFrenzyChargesOnUse] then
				local chargedSet
				for i = 2, #ge.statSets do
					local setLabel = tostring(ge.statSets[i].label)
					if setLabel == "Frenzy-Charged" or setLabel == "Explosion" and not chargedSet then
						chargedSet = i
					end
				end
				if chargedSet then
					local savedSet, savedCalcs = g1.statSet, g1.statSetCalcs
					g1.statSet, g1.statSetCalcs = { [ge.id] = chargedSet }, { [ge.id] = chargedSet }
					local ok, other = pcall(evalWitnessGroup, gIdx, true)
					g1.statSet, g1.statSetCalcs = savedSet, savedCalcs
					chargedPartDamage = ok and other and safeNum(other.AverageDamage) or 0
				end
			end
			-- Oil Ground adds a share of the Fire damage of the attack that left it to the Ignite that lights it.
			-- That damage belongs to another part of the skill. Preview does not map the stat.
			local oilIgniteDamage, oilSeconds = 0, 0
			for setIdx, set in ipairs(gOut and ge and gwGe == ge and ge.statSets or {}) do
				for _, stat in ipairs(set.constantStats or {}) do
					if stat[1] == "skill_main_hand_total_attack_fire_damage_permyriad_to_add_as_unscalable_damage_to_oil_ground_ignite" then
						local savedSet, savedCalcs = g1.statSet, g1.statSetCalcs
						local alt = { [ge.id] = setIdx }
						g1.statSet, g1.statSetCalcs = alt, alt
						local ok, oil = pcall(evalWitnessGroup, gIdx, true)
						g1.statSet, g1.statSetCalcs = savedSet, savedCalcs
						if ok and oil and oil.MainHand then
							oilIgniteDamage = safeNum(oil.MainHand.FireStoredHitAvg) * stat[2] / 10000
							oilSeconds = safeNum(oil.DurationSecondary or oil.Duration)
						end
					end
				end
			end
			local ownDps, avgDmg, fbAvg, fbUse, ebAvg, ebUse, pbAvg, pbUse, hsAvg = 0, 0, 0, 0, 0, 0, 0, 0, 0
			local shockCh, igniteCh, bleedCh, poisonCh, critCh = 0, 0, 0, 0, 0
			local spd, fireRate, reloadT, boltCnt, mCost, lCost, projCnt, mCostPerSec, lCostPerSec = 0, 0, 0, 0, 0, 0, 1, 0, 0
			if gOut then
				local tD, tDot, comb, _ = resolveChannelAdjustedDps(gOut)
				local minComb = (gOut.Minion and safeNum(gOut.Minion.CombinedDPS)) or 0
				ownDps = math.max(comb, tD + tDot, minComb)
				avgDmg = safeNum(gOut.AverageDamage)
				projCnt = math.max(1, safeNum(gOut.ProjectileCount))
				-- Geometric close-range boss overlap for shotgunning/merging volleys (derived from PoB2 spread_std_dev)
				local overlap = 1
				if gwCanShotgun and projCnt > 1.5 then
					local sigma = (gwSpreadStd > 0) and gwSpreadStd or 11.0
					local hitFrac = math.min(0.85, math.max(0.25, 0.72 * (1.0 - math.exp(-((14.0 / sigma) ^ 1.35)))))
					overlap = math.max(1.0, math.min(projCnt, projCnt * hitFrac))
				end
				fbAvg = safeNum(gOut.FreezeBuildupAvg)
				fbUse = fbAvg * overlap
				ebAvg = safeNum(gOut.ElectrocuteBuildupAvg)
				ebUse = ebAvg * overlap
				pbAvg = safeNum(gOut.PinBuildupAvg)
				pbUse = pbAvg * overlap
				hsAvg = safeNum(gOut.HeavyStunBuildupAvg)
				shockCh = safeNum(gOut.ShockChance)
				igniteCh = (gOut.IgniteChancePerHit ~= nil) and safeNum(gOut.IgniteChancePerHit) or safeNum(gOut.IgniteChance)
				bleedCh = safeNum(gOut.BleedChance)
				poisonCh = safeNum(gOut.PoisonChance)
				critCh = safeNum(gOut.CritChance)
				spd = safeNum(gOut.Speed)
				fireRate = safeNum(gOut.FiringRate)
				local effRel = safeNum(gOut.EffectiveReloadTime)
				reloadT = (effRel > 0) and effRel or safeNum(gOut.ReloadTime)
				boltCnt = safeNum(gOut.BoltCount)
				mCost = safeNum(gOut.ManaCost)
				lCost = safeNum(gOut.LifeCost)
				mCostPerSec = safeNum(costPerSecond(gOut, "Mana", gwSkill))
				lCostPerSec = safeNum(costPerSecond(gOut, "Life", gwSkill))
			end

			local gemNames = {}
			for _, geEntry in ipairs(grp.gemList) do
				if geEntry.enabled ~= false then
					table.insert(gemNames, tostring(geEntry.nameSpec or (geEntry.gemData and geEntry.gemData.name) or ""))
				end
			end

			-- A meta throw can socket several different traps. Evaluate each
			-- payload in its own support context. Exclude its zero-damage throw.
			local nestedHazards = {}
			if isMeta and st1[SkillType.ThrowsTrap] then
				local env = build.calcsTab.mainEnv
				for _, skill in ipairs(env.player.activeSkillList) do
					if skill.socketGroup == grp and skill.skillTypes[SkillType.TriggeredByTrap] then
						local ok, child = pcall(build.calcsTab.calcs.buildActiveSkill, env, "MAIN", skill)
						local out = ok and child and child.player.output
						if out and safeNum(out.AverageDamage) > 0 then
							table.insert(nestedHazards, {
								index = gIdx, gemName = skill.activeEffect.grantedEffect.name,
								weaponSet = tonumber(grp.usingSkillSet) or 0,
								averageDamage = safeNum(out.AverageDamage), speed = safeNum(out.Speed),
								cooldown = safeNum(out.Cooldown), hitChance = safeNum(out.HitChance),
								manaCost = safeNum(out.ManaCost), lifeCost = safeNum(out.LifeCost),
								hazardRearmChance = safeNum(out.HazardRearmChance),
								hazardRearmTime = safeNum(out.HazardDuration or out.HazardRearmTime),
								storedImpaleDamage = safeNum(out.ImpaleSourceDamage),
								impaleSourceWeight = safeNum(out.ImpaleSourceWeight),
								impaleApplicationsPerHit = safeNum(out.ImpaleApplicationsPerHit),
								impaleExtractionsPerHit = safeNum(out.ImpaleExtractionsPerHit),
								spectralHitMultiplier = safeNum(out.SpectralImpaleHitMultiplier),
								spectralAreaMultiplier = safeNum(out.SpectralImpaleAreaMultiplier),
							})
						end
					end
				end
			end
			-- Export chainCount on GroupWitness (probing secondary Beam statSet when primary statSet
			-- carries base_projectiles_cannot_chain, e.g. Lightning Arrow StatSet 2 Beam).
			local gwChainCount = safeNum(gOut and gOut.ChainMax)
			if gwChainCount <= 0 and gOut and ge and ge.statSets and gwGe == ge and gwSsIdx == 1 and #ge.statSets >= 2 then
				local beamIdx = nil
				for si = 2, #ge.statSets do
					local ssC = ge.statSets[si]
					if ssC then
						if isValueInArray(ssC.stats, "number_of_chains") then
							beamIdx = si
							break
						end
						for _, cs in ipairs(ssC.constantStats or {}) do
							if cs[1] == "number_of_chains" then
								beamIdx = si
								break
							end
						end
						if beamIdx then break end
					end
				end
				if beamIdx then
					local savedSet, savedCalcs = g1.statSet, g1.statSetCalcs
					g1.statSet, g1.statSetCalcs = { [ge.id] = beamIdx }, { [ge.id] = beamIdx }
					local okC, beamOut = pcall(evalWitnessGroup, gIdx, true)
					g1.statSet, g1.statSetCalcs = savedSet, savedCalcs
					if okC and beamOut then
						gwChainCount = math.max(gwChainCount, safeNum(beamOut.ChainMax))
					end
				end
			end
			table.insert(witnesses, {
				infusionElement = infusionElement, infusionBaseDps = infusionBaseDps,
				infusionBaseIgnite = infusionBaseIgnite, infusedDps = infusedDps, siphonFire = siphonFire, manaFuel = manaFuel,
				flammability = flammability,
				skeletons = st1[SkillType.CreatesSkeletonMinion] and math.max(0, tonumber(g1.count) or 1) or 0,
				revivalTime = safeNum(gOut and gOut.MinionRevivalSpeed),
				skewered = st1[SkillType.Offering] and offeringTargets(grp) or 0,
				nestedHazards = nestedHazards,
				index = gIdx,
				label = tostring(grp.label or ""),
				gemName = tostring((gd and gd.name) or g1.nameSpec or ""),
				gemId = tostring(g1.gemId or (gd and gd.id) or ""),
				grantedEffectId = tostring((ge and ge.id) or (gd and gd.grantedEffectId) or ""),
				gems = gemNames,
				includedInFullDPS = grp.includeInFullDPS == true,
				weaponSet = tonumber(grp.usingSkillSet) or 0,
				cooldown = (mirageCd > 0) and mirageCd or safeNum(gOut and (gOut.EffectiveCooldown or gOut.Cooldown)),
				decayOnHit = safeNum(gOut and gOut.DecayOnHit),
				appliesParriedOnHit = gOut and gOut.AppliesParriedOnHit or false,
				blazingCriticalDuration = safeNum(gOut and gOut.BlazingCriticalDuration),
				frenzyOnParriedConsumption = safeNum(gOut and gOut.FrenzyOnParriedConsumption),
				preservesParriedOnHit = gOut and gOut.PreservesParriedOnHit or false,
				countsAsConsumingParried = gOut and gOut.CountsAsConsumingParried or false,
				bloodLossConsumed = safeNum(gOut and gOut.BloodLossConsumed) / 100,
				bloodLossConsumeLeech = safeNum(gOut and gOut.ConsumedBloodLossLifeLeech) / 100,
				bloodLossInstantLeech = safeNum(gOut and gOut.ConsumedBloodLossInstantLifeLeech) / 100,
				bloodLossLeechDuration = safeNum(gOut and gOut.LifeLeechDuration),
				bloodLossAsLifeLoss = safeNum(gOut and gOut.BloodLossAsLifeLoss) / 100,
				bloodLossRateLimit = safeNum(gOut and gOut.BloodLossRateLimit) / 100,
				vortexCopies = safeNum(gOut and gOut.VortexCopies),
				vortexMaxHits = safeNum(gOut and gOut.VortexMaxHits),
				vortexLimit = safeNum(gOut and gOut.VortexLimit),
				vortexCooldown = safeNum(gOut and gOut.VortexCooldown),
				vortexCopyDamageMultiplier = safeNum(gOut and gOut.VortexCopyDamageMultiplier),
				hitChance = safeNum(gOut and gOut.HitChance),
				duration = (mirageDur > 0) and mirageDur or safeNum(gOut and gOut.Duration),
				witherPeriod = witherPeriod,
				chaosDebuffDps = chaosDebuff and safeNum(gOut and gOut.ChaosDot) or 0,
				debuffMultiplier = debuffMultiplier,
				debuffDps = debuffDps,
				debuffDuration = debuffDuration,
				curseDelay = safeNum(gOut and gOut.CurseDelay),
				impalesPerHit = safeNum(gOut and gOut.ImpalesPerHit),
				triggerRate = safeNum(gOut and gOut.SkillTriggerRate),
				triggerSource = gOut and safeNum(gOut.SkillTriggerRate) > 0 and gOut.TriggerSource or nil,
			castRepeats = safeNum(gOut and gOut.Repeats),
				actionRate = safeNum(gOut and (gOut.CastRate or gOut.TrapThrowingSpeed or (gOut.MainHand and gOut.MainHand.CastRate))),
				maxStages = safeNum(maxStages),
				channelTime = safeNum(gOut and gOut.ChannelTime),
				detonationTime = safeNum(gOut and gOut.DetonationTime),
				detonationLimit = safeNum(gOut and gOut.DetonationLimit),
				detonationDamage = detonationDamage, recovery = now, future = future,
				impactDPS = impactDps,
				rageOnHit = safeNum(gOut and gOut.RageOnHit),
				gainMaximumRageOnHitChance = safeNum(gOut and gOut.GainMaximumRageOnHitChance),
				rageOnIgnite = safeNum(gOut and gOut.RageOnIgnite),
				rageOnKill = safeNum(gOut and gOut.RageOnKill),
				rageCost = safeNum(gOut and (gOut.RageforgedCost or gOut.RageCost)),
				rageSkipChance = safeNum(gOut and gOut.RageSkipChance),
				bladeHits = safeNum(gOut and (gOut.BladeHits)),
				bladeHitRate = safeNum(gOut and (gOut.BladeHitRate)),
				impaleApplicationsPerHit = safeNum(gOut and (gOut.ImpaleApplicationsPerHit)),
				areaRadius = safeNum(gOut and (gOut.AreaOfEffectRadius)),
				minionAreaRadius = safeNum(gOut and gOut.Minion and gOut.Minion.AreaOfEffectRadius),
				areaOfEffectMod = safeNum(gOut and (gOut.AreaOfEffectMod or 1)),
				moveSpeedMod = safeNum(gOut and (gOut.MovementSpeedMod or 1)),
				movingSkillSpeed = safeNum(gOut and (gOut.MovementSpeedWhileUsingSkill)),
				usesChargeMoveSpeed = isChargeMoveSpeed,
				timedPart = isTimedPart,
				untimedDamage = untimedDamage,
				untimedIgniteDps = untimedIgniteDps,
				chainCount = gwChainCount,
				explosionAverageDamage = earthshatterExplosionDamage(ge, g1, gwSsIdx, gIdx, evalWitnessGroup, gOut),
				totemSpiritReserved = secondaryTotemSpiritReserved(build.calcsTab and build.calcsTab.mainEnv, grp, build.calcsTab and build.calcsTab.mainOutput),
				frozenPartDamage = frozenPartDamage,
				chargedPartDamage = chargedPartDamage,
				frenzyCooldown = frenzyCooldown,
				terminalStatSet = terminalStatSet,
				terminalDPS = terminalDps,
				terminalAverageDamage = terminalAvgDmg,
				terminalAreaRadius = terminalAreaRadius,
				bladeLimit = safeNum(gOut and (gOut.BladeLimit)),
				bladeDamagePerAdditionalImpale = safeNum(gOut and (gOut.BladeDamagePerAdditionalImpale)),
				bladeDurabilityCostNormal = safeNum(gOut and (gOut.BladeDurabilityCostNormal)),
				impaleLimit = safeNum(gOut and (gOut.ImpaleLimit)),
				impaleExtractionsPerHit = safeNum(gOut and (gOut.ImpaleExtractionsPerHit)),
				hazardRearmChance = safeNum(gOut and (gOut.HazardRearmChance)),
				hazardRearmTime = safeNum(gOut and (gOut.HazardDuration or gOut.HazardRearmTime)),
				impaleDamage = safeNum(gOut and (gOut.ImpaleDPS)),
				storedImpaleDamage = safeNum(gOut and (gOut.ImpaleSourceDamage)),
				impaleSourceWeight = safeNum(gOut and (gOut.ImpaleSourceWeight)),
				spectralHit = safeNum(gOut and (gOut.AscSpectralHit)),
				spectralArea = safeNum(gOut and (gOut.AscSpectralArea)),
				triggerDamage = safeNum(gOut and (gOut.TriggerDPS)),
				trapBatch = safeNum(gOut and (gOut.TrapBatchSize)),
				trapLimit = safeNum(gOut and gOut.ActiveTrapLimit),
				igniteDps = safeNum(gOut and (gOut.IgniteDPS)),
				igniteDuration = safeNum(gOut and (gOut.IgniteDuration)),
				oilIgniteDamage = oilIgniteDamage,
				oilSeconds = oilSeconds,
				poisonDps = safeNum(gOut and gOut.PoisonDPS),
				poisonDuration = safeNum(gOut and gOut.PoisonDuration),
				poisonStacksMax = safeNum(gOut and gOut.PoisonStacksMax),
				impaleChance = safeNum(gOut and (gOut.ImpaleChance or (gOut.MainHand and gOut.MainHand.ImpaleChance))),
				spectralHitMultiplier = safeNum(gOut and (gOut.SpectralImpaleHitMultiplier)),
				spectralAreaMultiplier = safeNum(gOut and (gOut.SpectralImpaleAreaMultiplier)),
				ownDPS = ownDps,
				averageDamage = avgDmg,
				armourBreakPerHit = gOut and safeNum(gOut.ArmourBreakPerHit) or 0,
				enemyBaseArmour = baseArmour,
				totemPlacementTime = safeNum(gOut and gOut.TotemPlacementTime),
				totemAttackSpeed = totemAttackSpeed,
				totemDuration = math.max(placedDuration, safeNum(gOut and gOut.TotemDuration)),
				warcryCastTime = safeNum(gOut and gOut.WarcryCastTime),
				storedUses = safeNum(gOut and gOut.StoredUses),
				armourBreakMin = safeNum(gOut and gOut.ArmourBreakMin),
				armourBreakMax = safeNum(gOut and gOut.ArmourBreakMax),
				armourBreakCritMin = safeNum(gOut and gOut.ArmourBreakCritMin),
				armourBreakCritMax = safeNum(gOut and gOut.ArmourBreakCritMax),
				armourBreakDuration = safeNum(gOut and gOut.ArmourBreakDuration),
				consumesArmourBreak = (gOut and gOut.ConsumesArmourBreak) == true,
				refreshesArmourBreak = (gOut and gOut.RefreshesArmourBreak) == true,
				breaksBelowZero = (gOut and gOut.BreaksBelowZero) == true,
				statSet = gwSsIdx or 0,
				freezeBuildupAvg = fbAvg,
				freezeBuildupPerUse = fbUse,
				electrocuteBuildupAvg = ebAvg,
				electrocuteBuildupPerUse = ebUse,
				pinBuildupAvg = pbAvg,
				pinBuildupPerUse = pbUse,
				heavyStunBuildupAvg = hsAvg,
				shockChance = shockCh,
				chillChance = gOut and chillChance(gOut, grp, ge) or 0,
				igniteChance = igniteCh,
				bleedChance = bleedCh,
				poisonChance = poisonCh,
				critChance = critCh,
				speed = spd,
				firingRate = fireRate,
				reloadTime = reloadT,
				boltCount = boltCnt,
				manaCost = mCost,
				lifeCost = lCost,
				manaPerSecondCost = mCostPerSec,
				lifePerSecondCost = lCostPerSec,
				projectileCount = projCnt,
				projectileSpeedMod = safeNum(gOut and (gOut.ProjectileSpeedMod or 1)),
				merging = isMerging,
				canShotgun = gwCanShotgun,
				projectilesNotFired = gwProjNotFired,
				spreadStdDev = gwSpreadStd,
				consumesFreeze = isConsumesFreeze,
				isReservation = isReservation,
				isHerald = isHerald,
				isMinion = isMinion,
				isCurse = isCurse,
				isMark = isMark,
				isMeta = isMeta,
			})
		end
	end
	end)
	if origBuildModList and calcsMod then
		calcsMod.buildModListForNodeList = origBuildModList
	end
	if not okLoop then
		error(loopErr, 0)
	end

	if tonumber(build.mainSocketGroup) ~= savedMainGrp then
		build.mainSocketGroup = savedMainGrp
		build.buildFlag = true
		pcall(function() build.calcsTab:BuildOutput() end)
	end
	return witnesses
end

local function syncAllocatedTreeJewels()
	if not next(_socketJewels) and (not _currentJewelTemplate or #_currentJewelTemplate == 0) and (not _currentUniqueJewel or #_currentUniqueJewel == 0) then
		return
	end
	if not build.itemsTab or not build.itemsTab.sockets or not build.spec or not build.spec.allocNodes then
		return
	end
	if _currentUniqueJewel and #_currentUniqueJewel > 0 and (not _autoUniqueJewelId or not build.itemsTab.items[_autoUniqueJewelId]) then
		local okU, uItem = pcall(function() return new("Item"):Item(_currentUniqueJewel) end)
		if okU and uItem and uItem.baseName then
			build.itemsTab:AddItem(uItem, true)
			_autoUniqueJewelId = uItem.id
		end
	end
	local allocSockets = {}
	for nodeId, _ in pairs(build.itemsTab.sockets) do
		if build.spec.allocNodes[nodeId] ~= nil then
			table.insert(allocSockets, nodeId)
		end
	end
	table.sort(allocSockets)
	-- Pick requested socket for Unique Jewel (e.g. Against the Darkness / Controlled Metamorphosis),
	-- else first non-ascendancy socket so Lich Crystalline Phylactery keeps Basic Rare Jewel!
	local uniqueTargetNodeId = nil
	if _autoUniqueJewelId then
		if _currentUniqueJewelSocket and build.spec.allocNodes[_currentUniqueJewelSocket] ~= nil then
			uniqueTargetNodeId = _currentUniqueJewelSocket
		end
		if not uniqueTargetNodeId then
			for _, nodeId in ipairs(allocSockets) do
				local nd = build.spec.tree and build.spec.tree.nodes and build.spec.tree.nodes[nodeId]
				if not (nd and (nd.containJewelSocket or nd.ascendancyName)) then
					uniqueTargetNodeId = nodeId
					break
				end
			end
		end
	end
	-- Assign a unique Item instance per allocated rare jewel socket (never clone one Item id across sockets!)
	local assignedByNode = {}
	local usedUnique = false
	local rareIdx = 0
	for _, nodeId in ipairs(allocSockets) do
		local raw = _socketJewels[tostring(nodeId)]
		if raw then
			if not _socketJewelIds[nodeId] then
				local jewel = new("Item"):Item(raw)
				assert(jewel and jewel.baseName and jewel.type == "Jewel", "Invalid socket jewel")
				build.itemsTab:AddItem(jewel, true)
				_socketJewelIds[nodeId] = jewel.id
			end
			assignedByNode[nodeId] = _socketJewelIds[nodeId]
		elseif _autoUniqueJewelId and not usedUnique and nodeId == uniqueTargetNodeId then
			assignedByNode[nodeId] = _autoUniqueJewelId
			usedUnique = true
		elseif _currentJewelTemplate and #_currentJewelTemplate > 0 then
			rareIdx = rareIdx + 1
			local poolId = _autoJewelPool[rareIdx]
			if not poolId or not build.itemsTab.items[poolId] then
				local okJ, jItem = pcall(function() return new("Item"):Item(_currentJewelTemplate) end)
				if okJ and jItem and jItem.baseName then
					build.itemsTab:AddItem(jItem, true)
					poolId = jItem.id
					_autoJewelPool[rareIdx] = poolId
				else
					poolId = nil
				end
			end
			if poolId then
				assignedByNode[nodeId] = poolId
			end
		end
	end
	for nodeId, sock in pairs(build.itemsTab.sockets) do
		local targetId = assignedByNode[nodeId] or 0
		if sock.selItemId ~= targetId then
			sock:SetSelItemId(targetId)
			local slotKey = "Jewel " .. tostring(nodeId)
			if build.itemsTab.activeItemSet and build.itemsTab.activeItemSet[slotKey] then
				build.itemsTab.activeItemSet[slotKey].selItemId = targetId
			end
		end
	end
end

-- Several gems can share a name, such as Ember Fusillade and the one a unique staff triggers, and pairs() walks them in
-- a different order in every process. The gem of the player comes first, then the lowest id.
local function betterGem(cand, candId, best, bestId)
	if not best then
		return true
	end
	local fromItem = cand.grantedEffect and cand.grantedEffect.fromItem and true or false
	local bestFromItem = best.grantedEffect and best.grantedEffect.fromItem and true or false
	if fromItem ~= bestFromItem then
		return bestFromItem
	end
	return candId < bestId
end

local function resolveGemDataDeterministic(g)
	if g.id and data.gems[g.id] then
		return data.gems[g.id], g.id
	end
	if g.skillId and #g.skillId > 0 then
		local best, bestId
		for candId, cand in pairs(data.gems) do
			if cand.grantedEffectId == g.skillId and betterGem(cand, candId, best, bestId) then
				best, bestId = cand, candId
			end
		end
		if best then
			return best, bestId
		end
	end
	if g.name then
		local wantSup = g.isSupport
		local best, bestId, fallbackCand, fallbackId
		for candId, cand in pairs(data.gems) do
			if cand.name == g.name then
				local candIsSup = (cand.grantedEffect and cand.grantedEffect.support == true) or false
				if (wantSup == nil or candIsSup == wantSup) and betterGem(cand, candId, best, bestId) then
					best, bestId = cand, candId
				end
				if betterGem(cand, candId, fallbackCand, fallbackId) then
					fallbackCand, fallbackId = cand, candId
				end
			end
		end
		return best or fallbackCand, bestId or fallbackId
	end
	return nil, nil
end

local function applySkillGroups(skillsList, mainSocketGroup)
	if not (skillsList and #skillsList > 0) then
		return
	end
	local activeSkillSet = build.skillsTab.skillSets[build.skillsTab.activeSkillSetId]
	activeSkillSet.socketGroupList = {}
	local mainGrpNum = tonumber(mainSocketGroup) or 1
	local buildOneButton = false
	for _, grpCheck in ipairs(skillsList) do
		if grpCheck and grpCheck.oneButton == true then
			buildOneButton = true
			break
		end
	end
	for grpIdx, grp in ipairs(skillsList) do
		local gemList = {}
		for _, g in ipairs(grp.gems or {}) do
			local gemData, gemId = resolveGemDataDeterministic(g)
			if gemData then
				local gemEntry = {
					enabled = g.enabled ~= false,
					enableGlobal1 = g.enableGlobal1 ~= false,
					enableGlobal2 = g.enableGlobal2 ~= false,
					gemId = gemId or gemData.id,
					gemData = gemData,
					skillId = gemData.grantedEffectId,
					nameSpec = gemData.name,
					level = tonumber(g.level) or 20,
					quality = tonumber(g.quality) or 0,
					count = tonumber(g.count) or 1,
					corrupted = g.corrupted == true,
					corruptLevel = tonumber(g.corruptLevel) or nil,
				}
				local ssIdx = tonumber(g.statSet or grp.statSet)
				if ssIdx and ssIdx >= 1 then
					local ssMap = {}
					local ge1 = data.skills and data.skills[gemData.grantedEffectId]
					if ge1 and ge1.statSets and #ge1.statSets >= ssIdx then
						ssMap[gemData.grantedEffectId] = ssIdx
					end
					if gemData.additionalGrantedEffectId1 then
						local ge2 = data.skills and data.skills[gemData.additionalGrantedEffectId1]
						if ge2 and ge2.statSets and #ge2.statSets >= ssIdx then
							ssMap[gemData.additionalGrantedEffectId1] = ssIdx
						end
					end
					if next(ssMap) ~= nil then
						gemEntry.statSet = ssMap
						gemEntry.statSetCalcs = ssMap
					end
				end
				local stg = tonumber(g.skillStageCount or grp.skillStageCount)
				if stg and stg >= 1 then
					gemEntry.skillStageCount = stg
					gemEntry.skillStageCountCalcs = stg
				end
				local smId = g.skillMinion or grp.skillMinion
				if smId and type(smId) == "string" and #smId > 0 and data.minions and data.minions[smId] then
					gemEntry.skillMinion = smId
					gemEntry.skillMinionCalcs = smId
					if gemData.grantedEffectId == "SummonBeastPlayer" or gemId == "Metadata/Items/Gems/SkillGemSummonBeast" then
						build.beastList = build.beastList or {}
						local found = false
						for _, bid in ipairs(build.beastList) do
							if bid == smId then found = true; break end
						end
						if not found then table.insert(build.beastList, smId) end
					elseif gemData.grantedEffectId == "SummonSpectrePlayer" or gemId == "Metadata/Items/Gems/SkillGemSummonSpectre" then
						build.spectreList = build.spectreList or {}
						local found = false
						for _, sid in ipairs(build.spectreList) do
							if sid == smId then found = true; break end
						end
						if not found then table.insert(build.spectreList, smId) end
					end
				end
				local mSkIdx = tonumber(g.skillMinionSkill or grp.skillMinionSkill)
				if mSkIdx and mSkIdx >= 1 then
					gemEntry.skillMinionSkill = mSkIdx
					gemEntry.skillMinionSkillCalcs = mSkIdx
					local mSsIdx = tonumber(g.skillMinionSkillStatSet or grp.skillMinionSkillStatSet)
					if mSsIdx and mSsIdx >= 1 and gemData.grantedEffectId then
						gemEntry.skillMinionSkillStatSetIndexLookup = { [gemData.grantedEffectId] = { [mSkIdx] = mSsIdx } }
						gemEntry.skillMinionSkillStatSetIndexLookupCalcs = { [gemData.grantedEffectId] = { [mSkIdx] = mSsIdx } }
					end
				end
				table.insert(gemList, gemEntry)
			end
		end
		-- Patch-agnostic PoB2 support-legality filter: strip any support gem in a socket group that
		-- cannot legally support ANY active skill (including additionalGrantedEffects & minionSkillTypes) in that group!
		if #gemList > 1 and calcLib and calcLib.canGrantedEffectSupportActiveSkill then
			local activeEffects = {}
			for _, geItem in ipairs(gemList) do
				local gd = geItem.gemData
				if gd and gd.grantedEffect and not gd.grantedEffect.support then
					table.insert(activeEffects, gd.grantedEffect)
					if gd.additionalGrantedEffectId1 and data.skills and data.skills[gd.additionalGrantedEffectId1] then
						table.insert(activeEffects, data.skills[gd.additionalGrantedEffectId1])
					end
					if gd.additionalGrantedEffectId2 and data.skills and data.skills[gd.additionalGrantedEffectId2] then
						table.insert(activeEffects, data.skills[gd.additionalGrantedEffectId2])
					end
				end
			end
			if #activeEffects > 0 then
				-- Resolve types separately for each active effect before filtering.
				-- A support may supply the type another support requires, in either order.
				local candidates = {}
				for _, ae in ipairs(activeEffects) do
					local st = {}
					for k, v in pairs(ae.skillTypes or {}) do st[k] = v end
					for k, v in pairs(ae.minionSkillTypes or {}) do st[k] = v end
					local ask = { activeEffect = { grantedEffect = ae }, skillTypes = st, skillFlags = {} }
					local changed
					repeat
						changed = false
						for _, linked in ipairs(gemList) do
							local effect = linked.gemData.grantedEffect
							if linked.enabled and effect and effect.support and effect.addSkillTypes
									and next(effect.addSkillTypes) and calcLib.canGrantedEffectSupportActiveSkill(effect, ask) then
								for _, tag in pairs(effect.addSkillTypes) do
									if not st[tag] then
										st[tag] = true
										changed = true
									end
								end
							end
						end
					until not changed
					table.insert(candidates, ask)
				end
				local filtered = {}
				for _, geItem in ipairs(gemList) do
					local gd = geItem.gemData
					if gd and gd.grantedEffect and gd.grantedEffect.support then
						local canSup = false
						for _, ask in ipairs(candidates) do
							if calcLib.canGrantedEffectSupportActiveSkill(gd.grantedEffect, ask) then
								canSup = true
								break
							end
						end
						-- Kurgal's Leash (`kurgals_leash_command_uptime`): gate behind registry rule, block 1-button across ALL groups,
						-- block non-main secondary groups (preventing free global player Unholy Might), and block non-viable Commands.
						local activeName
						for _, ag in ipairs(gemList) do
							local agd = ag.gemData
							if agd and agd.grantedEffect and not agd.grantedEffect.support then
								activeName = agd.name or agd.grantedEffect.name
								break
							end
						end
						local blockKurgal = (gd.grantedEffect.name == "Kurgal's Leash") and (
							(not allowKurgalsLeash)
							or grp.oneButton
							or buildOneButton
							or (grpIdx ~= mainGrpNum)
							or KURGAL_BLOCKED_MINIONS[activeName or ""]
						)
						if canSup and not blockKurgal then
							table.insert(filtered, geItem)
						end
					else
						table.insert(filtered, geItem)
					end
				end
				gemList = filtered
			end
		end
		if #gemList > 0 then
			local reqMainActive = tonumber(grp.mainActiveSkill)
			local grpObj = {
				label = grp.label or "",
				slot = grp.slot or nil,
				enabled = grp.enabled ~= false,
				set1 = grp.set1 ~= false,
				set2 = grp.set2 ~= false,
				set3 = grp.set3 ~= false,
				includeInFullDPS = grp.includeInFullDPS == true,
				mainActiveSkill = reqMainActive or 1,
				mainActiveSkillCalcs = reqMainActive or 1,
				_pinnedMainActiveSkill = (grp.pinMainActiveSkill == true) or (reqMainActive ~= nil and reqMainActive > 1),
				_autoBestMinionSkill = grp.autoBestMinionSkill == true,
				_oneButton = grp.oneButton == true,
				gemList = gemList,
			}
			-- Match the grant PoB creates during calculation. Otherwise a second,
			-- unsupported copy can appear when its actual level differs from our seed.
			if grp.grantDefault and grp.slot then
				grpObj.source = "Default Attack"
				grpObj._engineGrant = true
			elseif grp.grantNode then
				grpObj.source = "Tree:" .. tostring(grp.grantNode)
				grpObj._engineGrant = true
			elseif grp.grantSlot then
				local slot = build.itemsTab.slots[grp.grantSlot]
				local item = slot and build.itemsTab.items[slot.selItemId]
				if item then
					grpObj.slot = grp.grantSlot
					grpObj.source = item.modSource
					grpObj._engineGrant = true
				end
			end
			if grp.skillPart then
				grpObj.skillPart = tonumber(grp.skillPart)
				grpObj.skillPartCalcs = tonumber(grp.skillPart)
			end
			if grp.skillStageCount then
				grpObj.skillStageCount = tonumber(grp.skillStageCount)
				grpObj.skillStageCountCalcs = tonumber(grp.skillStageCount)
			end
			if build.skillsTab and build.skillsTab.ProcessSocketGroup then
				pcall(function() build.skillsTab:ProcessSocketGroup(grpObj) end)
			end
			table.insert(activeSkillSet.socketGroupList, grpObj)
		end
	end
	build.skillsTab.socketGroupList = activeSkillSet.socketGroupList
	build.mainSocketGroup = tonumber(mainSocketGroup) or 1
end

local function resolveAutoBestMinionSkill()
	local grpIdx = tonumber(build.mainSocketGroup) or 1
	local grpObj = build.skillsTab and build.skillsTab.socketGroupList and build.skillsTab.socketGroupList[grpIdx]
	if not (grpObj and grpObj._autoBestMinionSkill) then
		return
	end
	local mainSkill = build.calcsTab and build.calcsTab.mainEnv and build.calcsTab.mainEnv.player and build.calcsTab.mainEnv.player.mainSkill
	if not (mainSkill and mainSkill.minion and mainSkill.minion.activeSkillList and #mainSkill.minion.activeSkillList > 1) then
		return
	end
	local srcInst = mainSkill.activeEffect and mainSkill.activeEffect.srcInstance
	local geId = mainSkill.activeEffect and mainSkill.activeEffect.grantedEffect and mainSkill.activeEffect.grantedEffect.id
	if not (srcInst and geId) then
		return
	end

	-- Honor ascendancy gating: if a minion sub-skill name is explicitly granted by an ascendancy notable
	-- on the current ascendancy tree (e.g. Kelari's Judgment, Navira's Fracturing, Ruzhan's Reckoning),
	-- only allow it if that notable is actually allocated on build.spec!
	local curAscName = build.spec and build.spec.curAscendClassName
	local ascGatedSkills = {}
	local ascUnlockedSkills = {}
	if geId ~= "SummonSpectrePlayer" and geId ~= "SummonBeastPlayer" and curAscName and curAscName ~= "None" and build.spec and build.spec.tree and build.spec.tree.nodes then
		for nid, nd in pairs(build.spec.tree.nodes) do
			if nd.ascendancyName == curAscName and nd.sd then
				local isAlloc = (build.spec.allocNodes and build.spec.allocNodes[nid] ~= nil)
				for _, line in ipairs(nd.sd) do
					local gname = string.match(tostring(line), "Grants Skill:%s*(.+)$")
					if gname then
						local key = string.lower((gname:gsub("^%s+", ""):gsub("%s+$", "")))
						ascGatedSkills[key] = true
						if isAlloc then
							ascUnlockedSkills[key] = true
						end
					end
				end
			end
		end
	end

	local mDefOwner = (mainSkill.minion and mainSkill.minion.minionData)
		or (data.minions and srcInst and srcInst.skillMinion and data.minions[tostring(srcInst.skillMinion)])
		or nil
	local ownerHasParentLauncher = false
	if mDefOwner and type(mDefOwner.skillList) == "table" then
		for _, osid in ipairs(mDefOwner.skillList) do
			local s = tostring(osid or "")
			if string.match(s, "^TC") or string.match(s, "^GPS") or string.match(s, "^GT")
				or string.match(s, "^SO") or string.match(s, "^SpawnObject") or string.match(s, "^EG")
				or string.match(s, "^EAS") or (string.match(s, "^MPS") and string.find(string.lower(s), "railgun", 1, true)) then
				ownerHasParentLauncher = true
				break
			end
		end
	end

	local function isSuicideMinionSkill(mSk, mGe, mId, mName)
		if string.find(mId, "instability", 1, true) or string.find(mName, "instability", 1, true) then
			return true
		end
		if string.find(mId, "suicide", 1, true) or string.find(mName, "suicide", 1, true)
			or string.find(mId, "selfdestruct", 1, true) or string.find(mName, "self-destruct", 1, true)
			or string.find(mName, "self destruct", 1, true) then
			return true
		end
		if string.find(mId, "ondeath", 1, true) or string.find(mId, "on_death", 1, true)
			or string.find(mId, "volatile", 1, true) or string.find(mName, "volatile", 1, true)
			or string.find(mId, "excavatororb", 1, true) or string.find(mId, "abttprocessionbannerdrain", 1, true) then
			return true
		end
		if (string.find(mId, "death", 1, true) and string.find(mId, "explos", 1, true))
			or (string.find(mName, "death", 1, true) and string.find(mName, "explos", 1, true)) then
			return true
		end
		if mSk and mSk.skillData and mSk.skillData.selfFireExplosionLifeMultiplier ~= nil then
			return true
		end
		-- Reject orphaned child GS* (`statDescriptionScope = "geometry_spell"`) payloads with no skill cooldown
		-- when the monster's skillList has a separate parent launcher (e.g. RailGun cd=8, TC* suicide charge, GPS*/GT*/SO* throw),
		-- so PoB2 never evaluates a cooldown-gated or suicide geometry blast as a 1.0s spammable primary spell.
		if ownerHasParentLauncher and mGe and string.sub(tostring(mGe.id or ""), 1, 2) == "GS" then
			local hasOwnCd = mGe.levels and mGe.levels[1] and tonumber(mGe.levels[1].cooldown or 0) > 0
			if not hasOwnCd and mGe.statSets and mGe.statSets[1] and mGe.statSets[1].statDescriptionScope == "geometry_spell" then
				return true
			end
		end
		return false
	end

	local function isCommandOrCooldownMinionSkill(mGe)
		if not mGe then return false end
		if mGe.skillTypes and SkillType then
			if mGe.skillTypes[SkillType.CommandsMinions] or mGe.skillTypes[SkillType.Cooldown] then
				return true
			end
		end
		if mGe.levels and mGe.levels[1] and tonumber(mGe.levels[1].cooldown or 0) > 0 then
			return true
		end
		if mGe.statSets then
			for _, ss in ipairs(mGe.statSets) do
				for _, st in ipairs(ss.stats or {}) do
					if st == "is_commandable_skill" then
						return true
					end
				end
			end
		end
		return false
	end

	local isOneButton = grpObj._oneButton == true

	-- "The cloud will explode if hit by a Detonator Skill." An ignite or another fire hit does not. The skill must work
	-- with the equipped weapon on the active weapon set, must not be Spirit-hosted/triggered, and requires gas_cloud_detonation.
	local NEEDS_MORE = { ["detonate dead"] = true, ["detonate minion"] = true, ["detonate"] = true }
	local function hasUsableDetonator()
		if not allowGasCloudDetonation or isOneButton then
			return false
		end
		local env = build.calcsTab and build.calcsTab.mainEnv
		local activeWs = (env and env.weaponSet) or tonumber(build.itemsTab and build.itemsTab.activeItemSetId) or 1
		for _, sk in ipairs((env and env.player and env.player.activeSkillList) or {}) do
			local ge = sk.activeEffect and sk.activeEffect.grantedEffect
			local part = sk.activeEffect and sk.activeEffect.statSet
			local flags = (part and part.skillFlags) or sk.skillFlags or {}
			local sg = sk.socketGroup
			local skWs = sg and (sg.usingSkillSet or activeWs) or activeWs
			local wsOk = (skWs == activeWs)
			if sg and activeWs == 1 and sg.set1 == false then wsOk = false end
			if sg and activeWs == 2 and sg.set2 == false then wsOk = false end
			local isTriggeredOrHosted = flags.triggered == true
				or (sk.skillTypes and sk.skillTypes[SkillType.Triggered] == true)
			if not isTriggeredOrHosted and sg and sg.gemList then
				for _, gitem in ipairs(sg.gemList) do
					local gge = gitem.gemData and gitem.gemData.grantedEffect
					local gts = gge and gge.skillTypes
					if gitem.enabled ~= false and gts and (gts[SkillType.Meta] or gts[SkillType.HasReservation]) then
						isTriggeredOrHosted = true
						break
					end
				end
			end
			-- PoB leaves a weapon skill enabled next to a sceptre or an empty hand, but then gives it no weapon to attack with.
			local armed = not (ge and ge.weaponTypes) or flags.weapon1Attack or flags.weapon2Attack
			if ge and armed and wsOk and not isTriggeredOrHosted and sg ~= grpObj and not flags.disable
				and ge.skillTypes and ge.skillTypes[SkillType.Detonator] and not NEEDS_MORE[string.lower(ge.name or "")]
				-- The gem of a Skeletal Arsonist carries the type, its ordinary bombs do not. Only Explosive Demise detonates.
				and not ge.skillTypes[SkillType.CreatesMinion] then
				return true
			end
		end
		return false
	end

	local isUnsupplied = isUnsuppliedMinionSkill

	local hasGasArrowDetonator = hasUsableDetonator()
	local mList = {}
	for i, mSk in ipairs(mainSkill.minion.activeSkillList) do
		local mGe = mSk.activeEffect and mSk.activeEffect.grantedEffect
		local mId = string.lower(tostring((mGe and mGe.id) or ""))
		local mName = string.lower(tostring((mGe and mGe.name) or ""))
		local ssCount = (mGe and mGe.statSets and #mGe.statSets) or 1
		local allowed = (not ascGatedSkills[mName]) or (ascUnlockedSkills[mName] == true)
		if allowed and (isSuicideMinionSkill(mSk, mGe, mId, mName) or isUnsupplied(mGe)) then
			allowed = false
		end
		if allowed and isOneButton and ((i > 1 and isCommandOrCooldownMinionSkill(mGe)) or (mGe and COMMAND_ONLY_MINION_SKILLS[mGe.id])) then
			allowed = false
		end
		if allowed then
			local isGasArrow = (string.find(mId, "gasshot", 1, true) ~= nil and string.find(mId, "sniper", 1, true) ~= nil)
				or (mName == "gas arrow")
			table.insert(mList, { idx = i, ssCount = math.max(1, ssCount), mGe = mGe, isGasArrow = isGasArrow })
		end
	end
	if #mList == 0 then
		return
	end

	local function currentDps()
		local out = build.calcsTab.mainOutput or {}
		local td = safeNum(out.TotalDPS)
		local dot = safeNum(out.TotalDotDPS)
		local cd = safeNum(out.CombinedDPS)
		local fd = safeNum(out.FullDPS)
		return math.max(cd, td + dot, fd)
	end

	local bestIdx = mList[1].idx
	local bestSs = 1
	local bestDps = -1
	for _, cand in ipairs(mList) do
		for ss = 1, cand.ssCount do
			local ssObj = cand.mGe and cand.mGe.statSets and cand.mGe.statSets[ss]
			local ssLabel = string.lower(tostring((ssObj and ssObj.label) or ""))
			local blockExplosion = cand.isGasArrow and (not hasGasArrowDetonator)
				and (ss == 3 or string.find(ssLabel, "explos", 1, true) ~= nil)
			if not blockExplosion and not isUnsupplied(cand.mGe, ss) then
				srcInst.skillMinionSkill = cand.idx
				srcInst.skillMinionSkillCalcs = cand.idx
				srcInst.skillMinionSkillStatSetIndexLookup = { [geId] = { [cand.idx] = ss } }
				srcInst.skillMinionSkillStatSetIndexLookupCalcs = { [geId] = { [cand.idx] = ss } }
				build.buildFlag = true
				build.calcsTab:BuildOutput()
				local dps = currentDps()
				if dps > bestDps then
					bestDps = dps
					bestIdx = cand.idx
					bestSs = ss
				end
			end
		end
	end

	srcInst.skillMinionSkill = bestIdx
	srcInst.skillMinionSkillCalcs = bestIdx
	srcInst.skillMinionSkillStatSetIndexLookup = { [geId] = { [bestIdx] = bestSs } }
	srcInst.skillMinionSkillStatSetIndexLookupCalcs = { [geId] = { [bestIdx] = bestSs } }
	build.buildFlag = true
	build.calcsTab:BuildOutput()
end

-- Enforce prerequisite minion skill guards (`UNSUPPLIED_MINION_SKILLS`) and `Kurgal's Leash` gating
-- across ALL socket groups (including secondary `skills[1:]` groups and imported XML via `ENGINE_EVAL_XML`).
local function enforceMinionPolicies()
	local changed = false
	local groups = build.skillsTab and build.skillsTab.socketGroupList or {}
	local mainGrpIdx = tonumber(build.mainSocketGroup) or 1
	local buildOneButton = false
	for _, g in ipairs(groups) do
		if g and g._oneButton == true then
			buildOneButton = true
			break
		end
	end
	for gi, grpObj in ipairs(groups) do
		if grpObj and grpObj.enabled ~= false and grpObj.gemList then
			local activeName
			for _, geItem in ipairs(grpObj.gemList) do
				local gd = geItem.gemData
				if gd and gd.grantedEffect and not gd.grantedEffect.support then
					activeName = gd.name or gd.grantedEffect.name
					break
				end
			end
			local grpChanged = false
			for _, geItem in ipairs(grpObj.gemList) do
				local gd = geItem.gemData
				local gname = (gd and gd.grantedEffect and gd.grantedEffect.name) or geItem.nameSpec
				if geItem.enabled ~= false and gname == "Kurgal's Leash" then
					local blockKurgal = (not allowKurgalsLeash)
						or grpObj._oneButton == true
						or buildOneButton
						or (gi ~= mainGrpIdx)
						or KURGAL_BLOCKED_MINIONS[activeName or ""]
					if blockKurgal then
						geItem.enabled = false
						grpChanged = true
					end
				end
			end
			if grpChanged then
				changed = true
				if build.skillsTab and build.skillsTab.ProcessSocketGroup then
					pcall(function() build.skillsTab:ProcessSocketGroup(grpObj) end)
				end
			end
		end
	end
	local env = build.calcsTab and build.calcsTab.mainEnv
	for _, sk in ipairs((env and env.player and env.player.activeSkillList) or {}) do
		if sk and sk.minion and sk.minion.activeSkillList and #sk.minion.activeSkillList > 0 then
			local srcInst = sk.activeEffect and sk.activeEffect.srcInstance
			local geId = sk.activeEffect and sk.activeEffect.grantedEffect and sk.activeEffect.grantedEffect.id
			if srcInst and geId then
				local curIdx = tonumber(srcInst.skillMinionSkill) or 1
				local curMinSk = sk.minion.activeSkillList[curIdx]
				local curMGe = curMinSk and curMinSk.activeEffect and curMinSk.activeEffect.grantedEffect
				local curSs = (srcInst.skillMinionSkillStatSetIndexLookup
					and srcInst.skillMinionSkillStatSetIndexLookup[geId]
					and srcInst.skillMinionSkillStatSetIndexLookup[geId][curIdx]) or 1
				if isUnsuppliedMinionSkill(curMGe, curSs) then
					local fallbackIdx, fallbackSs = nil, 1
					for mi, mSk in ipairs(sk.minion.activeSkillList) do
						local mGe = mSk.activeEffect and mSk.activeEffect.grantedEffect
						local ssCount = math.max(1, (mGe and mGe.statSets and #mGe.statSets) or 1)
						for ss = 1, ssCount do
							if not isUnsuppliedMinionSkill(mGe, ss) then
								fallbackIdx, fallbackSs = mi, ss
								break
							end
						end
						if fallbackIdx then break end
					end
					if fallbackIdx then
						srcInst.skillMinionSkill = fallbackIdx
						srcInst.skillMinionSkillCalcs = fallbackIdx
						srcInst.skillMinionSkillStatSetIndexLookup = { [geId] = { [fallbackIdx] = fallbackSs } }
						srcInst.skillMinionSkillStatSetIndexLookupCalcs = { [geId] = { [fallbackIdx] = fallbackSs } }
						changed = true
					end
				end
			end
		end
	end
	if changed then
		build.buildFlag = true
		build.calcsTab:BuildOutput()
	end
end

-- A curse that spawns toads deals its damage through them, so they are the part to read. Doom Blast is never the part:
-- without toads the curse itself is.
local function showToads()
	local group = build.skillsTab.socketGroupList[build.mainSocketGroup or 1]
	local show
	for i, skill in ipairs(group and group.displaySkillList or {}) do
		local id = skill.activeEffect.grantedEffect.id
		if id == TOADS then
			show = i
		elseif (id == DOOM or id == DOOM_IMPENDING) and group.mainActiveSkill == i then
			show = show or 1
		end
	end
	if show and group.mainActiveSkill ~= show then
		group.mainActiveSkill, group.mainActiveSkillCalcs = show, show
		build.buildFlag = true
		build.calcsTab:BuildOutput()
	end
end

local function resolveAutoBestWarcrySkill()
	showToads()
	local grpIdx = tonumber(build.mainSocketGroup) or 1
	local grpObj = build.skillsTab and build.skillsTab.socketGroupList and build.skillsTab.socketGroupList[grpIdx]
	if not grpObj or grpObj._pinnedMainActiveSkill then
		return
	end
	local g1 = grpObj.gemList and grpObj.gemList[1]
	local g1Data = g1 and g1.gemData
	if not g1Data then
		return
	end
	local g1Tags = g1Data.tags
	-- Minion warcry skills (e.g. Skeletal Brute) are handled by resolveAutoBestMinionSkill
	if g1Tags and g1Tags.minion == true then
		return
	end
	local g1Ge = g1Data.grantedEffect or (data.skills and g1Data.grantedEffectId and data.skills[g1Data.grantedEffectId])
	local isWarcry = (g1Tags and g1Tags.warcry == true)
		or (g1Data.gemType == "Warcry")
		or (g1Ge and g1Ge.skillTypes and SkillType and g1Ge.skillTypes[SkillType.Warcry] == true)
	if not isWarcry then
		return
	end
	local dList = grpObj.displaySkillList
	if not (dList and #dList > 1) then
		return
	end

	-- Compare active-skill-specific DPS (exclude FullDPS which sums across sub-skills and hides which part deals damage)
	local function currentMainSkillDps()
		local out = build.calcsTab.mainOutput or {}
		local td = safeNum(out.TotalDPS)
		local dot = safeNum(out.TotalDotDPS)
		local cd = safeNum(out.CombinedDPS)
		return math.max(cd, td + dot)
	end

	local bestIdx = grpObj.mainActiveSkill or 1
	local bestDps = currentMainSkillDps()
	local lastProbedIdx = bestIdx
	for idx = 1, #dList do
		if idx ~= (grpObj.mainActiveSkill or 1) or lastProbedIdx ~= idx then
			grpObj.mainActiveSkill = idx
			grpObj.mainActiveSkillCalcs = idx
			build.buildFlag = true
			build.calcsTab:BuildOutput()
			lastProbedIdx = idx
		end
		local dps = currentMainSkillDps()
		if dps > bestDps then
			bestDps = dps
			bestIdx = idx
		end
	end

	if grpObj.mainActiveSkill ~= bestIdx or grpObj.mainActiveSkillCalcs ~= bestIdx then
		grpObj.mainActiveSkill = bestIdx
		grpObj.mainActiveSkillCalcs = bestIdx
		build.buildFlag = true
		build.calcsTab:BuildOutput()
	end
end

local function ensureReplacementAscStartNode(classId, ascendId, nodeList)
	local tree = build.spec and build.spec.tree
	local cls = tree and tree.classes and tree.classes[classId]
	local asc = cls and cls.classes and cls.classes[ascendId]
	if type(asc) == "table" and asc.replace then
		if not asc.startNodeId then
			for _, baseAsc in pairs(cls.classes or {}) do
				if type(baseAsc) == "table" and (baseAsc.id == asc.replace or baseAsc.name == asc.replace) and baseAsc.startNodeId then
					asc.startNodeId = baseAsc.startNodeId
					break
				end
			end
		end
		-- Also include AscendClassStart in nodeList so unpatched desktop PoB2 0.25.0 retains replacement ascendancy nodes on XML import!
		if asc.startNodeId and nodeList then
			local found = false
			for _, id in ipairs(nodeList) do
				if id == asc.startNodeId then found = true; break end
			end
			if not found then
				table.insert(nodeList, 1, asc.startNodeId)
			end
		end
	end
end

-- Quest rewards were options until Path of Building 0.28 made each a passive of its own that needs no path (#2951, #2970).
-- Callers and older files still name the option, so it is translated: { option, end of the passive's id, what it was unset }.
-- The three boons of the Expedition had no option and are not granted.
local QUEST_PASSIVES = {
	{ "questAct 1ClearfellBeira", "CroneDropUsed", true },
	{ "questAct 1FreythornKing In The Mists", "SpiritDraught1Used", true },
	{ "questAct 1Ogham ManorCandlemass", "ManorGargoyleUsed", true },
	{ "questAct 2Spires of DesharSisters of Garukhan Shrine", "KinarhaShrineActivated", true },
	{ "questAct 3Azak BogIgnagduk", "SpiritDraught2Used", true },
	{ "questAct 3Jiquani's MachinariumBlackjaw", "SoulCoreConsumableUsed", true },
	{ "questAct 4Eye of HinekoraSilent Hall", "NavaliCorpseActivated", true },
	{ "questAct 5The CisternsWaterwheel", "WaterWheelVial-TitansHeadUsed", true },
	{ "questAct 5Blighted CryptBlighted Revulsion", "GemcrustSkullUsed", true },
	{ "questAct 2Valley of the TitansMedallion", "Medallion" },
	{ "questAct 3Venom CryptsVenom Draught", "SnakeLadyPotion_" },
	{ "questAct 4Eye of HinekoraTribal Medicine", "Act4Totem" },
	{ "questAct 4Halls Of The DeadTawhoa's Test", "Tattoo1_" },
	{ "questAct 4Halls Of The DeadTasalio's Test", "Tattoo2" },
	{ "questAct 4Halls Of The DeadNgamahu's Test", "Tattoo3" },
	{ "questAct 4Abandoned PrisonGoddess of Justice", "JusticeScaleActive" },
}
local _questPassives = {} -- passive -> true, or the effect of the chosen option
local _questRefused = {} -- passives whose reward is switched off

local function questNodesOf(tree)
	if not tree.engineQuestNodes then
		tree.engineQuestNodes = {}
		for id, node in pairs(tree.nodes) do
			if node.isQuestReward then tree.engineQuestNodes[tostring(node.stringId):gsub("^QuestFlagRewardPassive", "")] = id end
		end
	end
	return tree.engineQuestNodes
end

-- Take the quest options out of a set of inputs and remember the passives they stand for. A Path of Building that still
-- has the options keeps them. Returns whether the passives changed.
local function takeQuestPassives(input)
	local tree = build.spec.tree
	local ids = questNodesOf(tree)
	if next(ids) == nil then return false end
	local chosen = {}
	_questRefused = {}
	for _, row in ipairs(QUEST_PASSIVES) do
		local key, id = row[1], ids[row[2]]
		local value = input[key]
		if id and (value == false or value == "None") then _questRefused[id] = true end
		if value == nil then value = row[3] end
		if id and value == true then
			chosen[id] = true
		elseif id and type(value) == "string" then
			-- The stats of an option may have changed their order and capitals.
			for _, option in ipairs(tree.nodes[id].options or {}) do
				local same = #option.sd > 0
				for _, line in ipairs(option.sd) do
					same = same and value:lower():gsub("global ", ""):find(line:lower(), 1, true) ~= nil
				end
				if same then chosen[id] = option.effectId end
			end
		end
	end
	for key in pairs(copyTable(input, true)) do
		if type(key) == "string" and key:find("^quest") then input[key] = nil end
	end
	local changed = false
	for id, effect in pairs(chosen) do changed = changed or _questPassives[id] ~= effect end
	for id in pairs(_questPassives) do changed = changed or chosen[id] == nil end
	_questPassives = chosen
	return changed
end

local function addQuestPassives(nodeList)
	-- An imported build may list a reward that its settings switch off.
	for i = #nodeList, 1, -1 do
		if _questRefused[nodeList[i]] then table.remove(nodeList, i) end
	end
	for id in pairs(_questPassives) do
		if not isValueInArray(nodeList, id) then table.insert(nodeList, id) end
	end
end

-- Allocate them in a tree that is already loaded.
local function allocateQuestPassives()
	local spec = build.spec
	for _, id in pairs(questNodesOf(spec.tree)) do
		local node, effect = spec.nodes[id], _questPassives[id]
		node.alloc, node.allocMode, spec.allocNodes[id] = effect ~= nil, 0, effect ~= nil and node or nil
		if effect == nil then
			spec.hashOverrides[id] = nil
		elseif effect ~= true then
			spec:SwitchVariantNode(id, effect)
		end
	end
	spec:BuildAllDependsAndPaths()
end

-- Sync currently allocated PoE2 1.0+ quest-reward passives (and their VariantOverride choices)
-- from the loaded tree so subsequent ENGINE_EVAL_TREE_FAST trials preserve them instead of
-- wiping +Spirit / +Res / +Life / Tattoo campaign rewards off the build.
local function syncQuestPassivesFromTree()
	local spec = build and build.spec
	if not spec or not spec.tree or not spec.allocNodes then return false end
	local chosen = {}
	local found = false
	for _, id in pairs(questNodesOf(spec.tree)) do
		if spec.allocNodes[id] then
			found = true
			local ov = spec.hashOverrides and spec.hashOverrides[id]
			if type(ov) == "table" and tonumber(ov.variantEffectId or ov.effectId) then
				chosen[id] = tonumber(ov.variantEffectId or ov.effectId)
			elseif tonumber(ov) then
				chosen[id] = tonumber(ov)
			else
				chosen[id] = true
			end
		end
	end
	if found then
		_questPassives = chosen
		_questRefused = {}
	end
	return found
end

-- A file from before the change carries no such passive. Until now it had the rewards unless it switched them off.
local function allocateQuestPassivesOfOldFile()
	if syncQuestPassivesFromTree() then return false end
	if takeQuestPassives(build.configTab.input) or next(_questPassives) then
		allocateQuestPassives()
		return true
	end
	return false
end

local function buildAttributeHashOverrides(attributeChoices, nodeList)
	build.spec.hashOverrides = {}
	for id, effect in pairs(_questPassives) do
		if effect ~= true then build.spec:SwitchVariantNode(id, effect) end
	end
	local treeNodes = build.spec and build.spec.tree and build.spec.tree.nodes or {}
	if attributeChoices then
		for nidStr, attrIdx in pairs(attributeChoices) do
			local nid = tonumber(nidStr)
			local idx = tonumber(attrIdx)
			if nid and idx then
				local tNode = treeNodes[nid]
				if tNode and tNode.isMultipleChoiceVariant and build.spec.SwitchVariantNode then
					local effId = idx
					if tNode.options and idx >= 1 and idx <= #tNode.options and tNode.options[idx] and tNode.options[idx].effectId then
						effId = tNode.options[idx].effectId
					end
					pcall(function() build.spec:SwitchVariantNode(nid, effId) end)
				else
					pcall(function() build.spec:SwitchAttributeNode(nid, idx) end)
				end
			end
		end
	end
	-- Auto-initialize any allocated PoE2 1.0+ isMultipleChoiceVariant node without an explicit override
	-- to options[1].effectId (matching desktop PoB2 AllocNode behavior and emitting <VariantOverride> in XML).
	if nodeList and build.spec.SwitchVariantNode then
		for _, nid in ipairs(nodeList) do
			if nid and not build.spec.hashOverrides[nid] then
				local tNode = treeNodes[nid]
				if tNode and tNode.isMultipleChoiceVariant and tNode.options and tNode.options[1] and tNode.options[1].effectId then
					pcall(function() build.spec:SwitchVariantNode(nid, tNode.options[1].effectId) end)
				end
			end
		end
	end
	return copyTable(build.spec.hashOverrides, true)
end

local function resolveAscendancyName(classId, ascendId)
	local tree = build and build.spec and build.spec.tree
	local cls = tree and tree.classes and tree.classes[classId]
	local asc = cls and cls.classes and cls.classes[ascendId]
	return (asc and asc.name) or ""
end

local function filterUnlockedNodeList(classId, ascendId, nodeList)
	local treeNodes = build and build.spec and build.spec.tree and build.spec.tree.nodes
	if not treeNodes or not nodeList or #nodeList == 0 then
		return nodeList
	end
	local ascName = resolveAscendancyName(classId, ascendId)
	local present = {}
	for _, nid in ipairs(nodeList) do
		if nid then
			present[nid] = true
		end
	end
	local changed = true
	while changed do
		changed = false
		for nid in pairs(present) do
			local tNode = treeNodes[nid]
			local uc = tNode and tNode.unlockConstraint
			if uc then
				if uc.ascendancy and uc.ascendancy ~= "" and uc.ascendancy ~= ascName then
					present[nid] = nil
					changed = true
				elseif uc.nodes then
					for _, reqId in ipairs(uc.nodes) do
						if not present[reqId] then
							present[nid] = nil
							changed = true
							break
						end
					end
				end
			end
		end
	end
	local filtered = {}
	for _, nid in ipairs(nodeList) do
		if nid and present[nid] then
			table.insert(filtered, nid)
		end
	end
	return filtered
end

local function isSpecNodeUnlocked(specObj, node)
	local uc = node and node.unlockConstraint
	if not uc then
		return true
	end
	if uc.ascendancy and uc.ascendancy ~= "" and specObj.curAscendClassName ~= uc.ascendancy then
		return false
	end
	for _, reqId in ipairs(uc.nodes or {}) do
		local rNode = specObj.nodes and specObj.nodes[reqId]
		if not (rNode and rNode.alloc) then
			return false
		end
	end
	return true
end

local function newBuildWithDefaults()
	invalidateTreeFastCache()
	if _skipScreenWork then
		-- The first frame would price the empty build. Nothing reads that before the real one replaces it.
		local tab = common.classes.CalcsTab
		local output, calculator, refresh = tab.BuildOutput, tab.GetMiscCalculator, build.RefreshStatList
		tab.BuildOutput, tab.GetMiscCalculator, build.RefreshStatList = function() end, function() end, function() end
		_deferDependsDepth = _deferDependsDepth + 1
		local ok, err = pcall(newBuild)
		_deferDependsDepth = _deferDependsDepth - 1
		tab.BuildOutput, tab.GetMiscCalculator, build.RefreshStatList = output, calculator, refresh
		if not ok then error(err, 0) end
	else
		newBuild()
	end
	if not _pristineDefaultConfig and build and build.configTab and build.configTab.input then
		_pristineDefaultConfig = {}
		for k, v in pairs(build.configTab.input) do
			_pristineDefaultConfig[k] = v
		end
	end
end

-- Mean resistances of the five ladder bosses in the 1.0 client: Hask 75 fire, Xesht 15 to all three elements,
-- Divinity -15 fire and 45 lightning, Ash 45 fire and -15 cold, Sevira none. The preset assumes 50 to all three.
local LADDER_BOSS_RESISTS = { enemyFireResist = 24, enemyColdResist = 0, enemyLightningResist = 12, enemyChaosResist = 0 }
local function searchedPayoffOf(skillsList)
	for _, grp in ipairs(skillsList or {}) do
		if grp.searchedPayoff then
			return { name = grp.gems[1].name, decay = tonumber(grp.searchedPayoff[1]), hit = tonumber(grp.searchedPayoff[2]) }
		end
	end
end

local function useLadderBossResists(input)
	if _searchedPayoff then
		input.decayConsumed = _searchedPayoff.decay
	end
	if (input.enemyIsBoss or "Pinnacle") ~= "Pinnacle" then
		return
	end
	for k, v in pairs(LADDER_BOSS_RESISTS) do
		if input[k] == nil then
			input[k] = v
		end
	end
end

-- Both choices of the Act 2 reward "Medallion" give a charm slot. Preview starts with neither, so a character past
-- that act would lack a slot it always has. Belts give one or two. The choice travels in the exported file.
-- Call this before a build's own settings are applied, so an explicit choice wins.
local QUEST_CHARM_SLOT = "questAct 2Valley of the TitansMedallion"
local function grantQuestCharmSlot(input, level)
	local past = (tonumber(level) or 90) >= 26
	input[QUEST_CHARM_SLOT] = past and "30% increased Charm Charges Gained\n\t+1 Charm Slot" or "None"
end

-- Transient probes read only the MAIN calculation. Mirror the MAIN phase of Preview
-- CalcsTab:BuildOutput (including Full DPS and weapon-set validation), skipping
-- the CALCS display and unused incremental calculator. Candidate batches
-- restore the original items or gems with a full BuildOutput afterwards.
local function probeCandidateOutput()
	local tab = build.calcsTab
	if not (build.skillsTab.ReconcileSocketGroupWeaponSets and tab.calcs and tab.calcs.buildOutput) then
		return tab:BuildOutput()
	end
	tab.powerBuildFlag = true
	if not _skipScreenWork then
		for _, node in pairs(build.spec.nodes) do
			node.finalModList = node.modList
		end
	end
	tab.mainEnv = tab.calcs.buildOutput(build, "MAIN")
	local charmsChanged = build.itemsTab and build.itemsTab.ReconcileCharmSlots
		and build.itemsTab:ReconcileCharmSlots(tab.mainEnv.player.output.CharmLimit) or false
	if build.skillsTab:ReconcileSocketGroupWeaponSets(tab.mainEnv) or charmsChanged then
		wipeGlobalCache()
		tab.mainEnv = tab.calcs.buildOutput(build, "MAIN")
		build.skillsTab:CacheSocketGroupWeaponSetValidity(tab.mainEnv)
	end
	tab.mainOutput = tab.mainEnv.player.output
end

-- A non-exporting trial reads MAIN, never the CALCS display. The marginal calculator is built when first asked for.
local function deferMiscCalculator()
	local tab = build.calcsTab
	tab.calcsEnv, tab.calcsOutput = nil, nil
	local preview = build.itemsTab.previewTree
	-- Preview's GetMiscCalculator reads the function and base at indices 1 and 2.
	-- Preserve previewTree even when the first consumer is a later bridge call.
	tab.miscCalculator = setmetatable({}, { __index = function(t, k)
		local previous = build.itemsTab.previewTree
		build.itemsTab.previewTree = preview
		local ok, fn, base = pcall(tab.calcs.getMiscCalculator, build)
		build.itemsTab.previewTree = previous
		if not ok then error(fn) end
		setmetatable(t, nil)
		t[1], t[2] = fn, base
		return t[k]
	end })
end

local function probeMainWithCharms(validateWeaponSets)
	local tab = build.calcsTab
	if not (build.skillsTab.ReconcileSocketGroupWeaponSets and tab.calcs and tab.calcs.buildOutput) then
		return tab:BuildOutput(validateWeaponSets)
	end
	tab.powerBuildFlag = true
	if not _skipScreenWork then
		for _, node in pairs(build.spec.nodes) do
			node.finalModList = node.modList
		end
	end
	tab.mainEnv = tab.calcs.buildOutput(build, "MAIN")
	local charmsChanged = build.itemsTab and build.itemsTab.ReconcileCharmSlots
		and build.itemsTab:ReconcileCharmSlots(tab.mainEnv.player.output.CharmLimit) or false
	if build.skillsTab:ReconcileSocketGroupWeaponSets(tab.mainEnv, validateWeaponSets) or charmsChanged then
		wipeGlobalCache()
		tab.mainEnv = tab.calcs.buildOutput(build, "MAIN")
		build.skillsTab:CacheSocketGroupWeaponSetValidity(tab.mainEnv)
	end
	tab.mainOutput = tab.mainEnv.player.output
end

local function buildMainOutputDeferred()
	local tab = build.calcsTab
	if build.skillsTab.ReconcileSocketGroupWeaponSets
			and tab.calcs and tab.calcs.buildOutput and tab.calcs.getMiscCalculator then
		probeCandidateOutput()
		deferMiscCalculator()
	else
		tab:BuildOutput()
	end
end

local _WEAPON_FLAGS_NONE = { giantsBlood = false, instrumentsOfPower = false, lordOfTheWilds = false, arcaneArchery = false }
local _WEAPON_FLAGS_ALL = { giantsBlood = true, instrumentsOfPower = true, lordOfTheWilds = true, arcaneArchery = true }

local function applyBuildSpec(spec)
	newBuildWithDefaults()
	_searchedPayoff = searchedPayoffOf(spec.skills)
	_currentJewelTemplate = spec.jewelTemplate
	_socketJewels, _socketJewelIds = spec.socketJewels or {}, {}
	_currentUniqueJewel = spec.uniqueJewel
	_currentUniqueJewelSocket = tonumber(spec.uniqueJewelSocketNodeId)
	_autoJewelPool = {}
	_autoUniqueJewelId = nil

	-- 1. Character level
	local lvl = tonumber(spec.level) or 90
	build.characterLevel = lvl
	build.characterLevelAutoMode = false
	if build.controls and build.controls.characterLevel then
		build.controls.characterLevel:SetText(tostring(lvl))
	end

	-- 2. Class, Ascendancy & Passive Nodes (with optional PoE2 Weapon Set passive split)
	local classId = tonumber(spec.classId) or 2
	local ascendId = tonumber(spec.ascendancyId) or 0
	local nodeList = {}
	for _, nid in ipairs(spec.nodes or {}) do
		table.insert(nodeList, tonumber(nid))
	end
	local weaponSets = {}
	if spec.weaponSets then
		for nidStr, wsIdx in pairs(spec.weaponSets) do
			local nid = tonumber(nidStr)
			local ws = tonumber(wsIdx)
			if nid and ws then
				weaponSets[nid] = ws
			end
		end
	end
	-- Imported jewels may unlock a different class start or disconnected
	-- passives. Socket them before the initial connectivity and gear checks.
	local socketed = {}
	_deferDependsDepth = _deferDependsDepth + 1
	local okSock, errSock = pcall(function()
		for _, itemSpec in ipairs(spec.items or {}) do
			local nodeId = tonumber((itemSpec.slot or ""):match("^Jewel (%d+)$"))
			local socket = nodeId and build.itemsTab.sockets[nodeId]
			if socket and itemSpec.raw then
				local ok, jewel = pcall(function() return new("Item"):Item(itemSpec.raw) end)
				if ok and jewel and jewel.baseName and jewel.jewelData then
					build.itemsTab:AddItem(jewel, true)
					socket:SetSelItemId(jewel.id)
					build.spec.jewels[nodeId] = jewel.id
					socketed[itemSpec] = true
				end
			end
		end
	end)
	_deferDependsDepth = _deferDependsDepth - 1
	if not okSock then error(errSock, 0) end
	-- Settings that may name quest rewards. Without the options they decide which passives are allocated.
	local quests = {}
	grantQuestCharmSlot(quests, spec.level)
	for k, v in pairs(spec.config or {}) do
		quests[k] = v
	end
	takeQuestPassives(quests)
	addQuestPassives(nodeList)
	-- Optional attribute node choices: { ["12345"] = 1|2|3 } must be built into hashOverrides BEFORE ImportFromNodeList!
	ensureReplacementAscStartNode(classId, ascendId, nodeList)
	nodeList = filterUnlockedNodeList(classId, ascendId, nodeList)
	local hashOverrides = buildAttributeHashOverrides(spec.attributeChoices, nodeList)
	build.spec:ImportFromNodeList(nil, classId, ascendId, 0, nodeList, weaponSets, hashOverrides, {}, build.spec.treeVersion)

	-- 3. Config (Honest standardized boss / mapping preset)
	grantQuestCharmSlot(build.configTab.input, spec.level)
	if spec.config then
		for k, v in pairs(spec.config) do
			build.configTab.input[k] = v
		end
	end
	if not (spec.config and spec.config.purpleFlameStacks ~= nil) then
		build.configTab.input.purpleFlameStacks = 0
	end
	takeQuestPassives(build.configTab.input)
	dropUnearnedDefaults(spec.config)
	useLadderBossResists(build.configTab.input)
	build.configTab:BuildModList()

	-- 4. Items
	if spec.items then
		local preProbed = false
		for _, itemSpec in ipairs(spec.items) do
			if not socketed[itemSpec] and itemSpec.raw and #itemSpec.raw > 0 then
				local okItem, item = pcall(function() return new("Item"):Item(itemSpec.raw) end)
				if okItem and item and item.baseName then
					local slotName = itemSpec.slot
					if slotName and build.itemsTab.slots and build.itemsTab.slots[slotName] then
						build.itemsTab:AddItem(item, true)
						build.itemsTab.slots[slotName]:SetSelItemId(item.id)
						local isFlaskOrCharm = string.match(slotName, "^Flask ") or string.match(slotName, "^Charm ")
						if isFlaskOrCharm then
							build.itemsTab.slots[slotName].active = false
						end
						if build.itemsTab.activeItemSet and build.itemsTab.activeItemSet[slotName] then
							build.itemsTab.activeItemSet[slotName].selItemId = item.id
							if isFlaskOrCharm then
								build.itemsTab.activeItemSet[slotName].active = false
							end
						end
					else
						if not preProbed then
							build.buildFlag = true
							probeCandidateOutput()
							preProbed = true
						end
						build.itemsTab:AddItem(item, false)
					end
				end
			end
		end
		-- Only pre-build mainEnv.modDB before PopulateSlots() when an equipped Weapon 2
		-- depends on a weapon-rule keystone/ascendancy (Giant's Blood, Instruments of Power,
		-- Lord of the Wilds, Arcane Archery). Ordinary 1H+Shield, Bow+Quiver, Wand+Focus,
		-- 2H-only, and Ring 3 builds do not depend on mainEnv during PopulateSlots().
		if not preProbed and build.itemsTab and build.itemsTab.slots then
			local needWeaponPreProbe = false
			local canCompareFlags = (type(baseWeaponSlotName) == "function")
				and (type(build.itemsTab.CollectItemWeaponFlags) == "function")
			for slotName, slot in pairs(build.itemsTab.slots) do
				if slot.selItemId and slot.selItemId > 0 then
					local isW2 = canCompareFlags
						and (baseWeaponSlotName(slotName) == "Weapon 2")
						or (not canCompareFlags and slotName:match("^Weapon 2") ~= nil)
					if isW2 then
						if not canCompareFlags then
							needWeaponPreProbe = true
							break
						end
						local item = build.itemsTab.items[slot.selItemId]
						if item then
							local vNone = build.itemsTab:IsItemValidForSlot(item, slotName, nil, _WEAPON_FLAGS_NONE) == true
							local vAll = build.itemsTab:IsItemValidForSlot(item, slotName, nil, _WEAPON_FLAGS_ALL) == true
							if vNone ~= vAll then
								needWeaponPreProbe = true
								break
							end
						end
					end
				end
			end
			if needWeaponPreProbe then
				build.buildFlag = true
				probeCandidateOutput()
				preProbed = true
			end
		end
		build.itemsTab:PopulateSlots()
	end
	-- Optional Martial Artist character Chakra Rune slots (must sync BOTH activeItemSet AND runeSlots dropdowns so CalcSetup:GetSelValue() matches XML!)
	if spec.characterRunes and build.itemsTab then
		for slotName, runeName in pairs(spec.characterRunes) do
			if build.itemsTab.activeItemSet and build.itemsTab.activeItemSet[slotName] then
				build.itemsTab.activeItemSet[slotName].runeName = runeName
			end
			if build.itemsTab.runeSlots and build.itemsTab.runeSlots[slotName] then
				build.itemsTab.runeSlots[slotName]:SelByValue(runeName, "name")
			end
		end
	end
	syncAllocatedTreeJewels()
		-- If a spatial radius leap jewel (From Nothing / Controlled Metamorphosis) is socketed
		-- (either via generated _currentUniqueJewel OR on an imported XML build's sockets),
		-- re-import the passive node list AFTER socketing so PoB2 retains disconnected radius notables!
		local hasRadiusLeapJewel = (_currentUniqueJewel and _currentUniqueJewel:lower():find("without being connected", 1, true)) ~= nil
		if not hasRadiusLeapJewel and build.itemsTab and build.itemsTab.sockets and build.itemsTab.items then
			for nidSock, sock in pairs(build.itemsTab.sockets) do
				if sock.selItemId and sock.selItemId > 0 and build.spec.allocNodes and build.spec.allocNodes[nidSock] ~= nil then
					local jit = build.itemsTab.items[sock.selItemId]
					if jit and type(jit.raw) == "string" and jit.raw:lower():find("without being connected", 1, true) then
						hasRadiusLeapJewel = true
						break
					end
				end
			end
		end
		-- Non-jewel items equipped after ImportFromNodeList may also grant AlternateClassStart or AllocateFromNodeRadius.
		local function _modListHas(ml, target)
			if type(ml) ~= "table" then return false end
			if type(ml.HasMod) == "function" then
				return ml:HasMod("LIST", nil, target)
			end
			for _, m in ipairs(ml) do
				if type(m) == "table" and m.name == target then
					return true
				end
			end
			return false
		end
		if not hasRadiusLeapJewel and build.itemsTab and build.itemsTab.slots and build.itemsTab.items then
			for _, slot in pairs(build.itemsTab.slots) do
				local iid = slot and slot.selItemId or 0
				local it = (iid > 0) and build.itemsTab.items[iid] or nil
				if it then
					local rawLow = type(it.raw) == "string" and it.raw:lower() or ""
					if rawLow:find("without being connected", 1, true)
						or _modListHas(it.modList, "AlternateClassStart")
						or _modListHas(it.modList, "AllocateFromNodeRadius")
						or (type(it.slotModList) == "table" and (
							_modListHas(it.slotModList[1], "AlternateClassStart")
							or _modListHas(it.slotModList[1], "AllocateFromNodeRadius")
							or _modListHas(it.slotModList[2], "AlternateClassStart")
							or _modListHas(it.slotModList[2], "AllocateFromNodeRadius")
						)) then
						hasRadiusLeapJewel = true
						break
					end
				end
			end
		end
		if hasRadiusLeapJewel then
			build.spec:ImportFromNodeList(nil, classId, ascendId, 0, nodeList, weaponSets, hashOverrides, {}, build.spec.treeVersion)
			syncAllocatedTreeJewels()
		end
	if build.itemsTab and build.itemsTab.activeItemSet then
		build.itemsTab.activeItemSet.weaponSet = tonumber(spec.activeWeaponSet) or 1
		build.itemsTab.activeItemSet.useSecondWeaponSet = (tonumber(spec.activeWeaponSet) == 2)
	end

	-- 5. Beast Companion / Spectre lists + Skills (socket groups using exact PoB2 gem IDs or names!)
	build.beastList = {}
	build.spectreList = {}
	for _, bid in ipairs(spec.beastList or {}) do
		if type(bid) == "string" and data.minions and data.minions[bid] then
			table.insert(build.beastList, bid)
		end
	end
	for _, sid in ipairs(spec.spectreList or {}) do
		if type(sid) == "string" and data.minions and data.minions[sid] then
			table.insert(build.spectreList, sid)
		end
	end
	applySkillGroups(spec.skills, spec.mainSocketGroup)

	local tab = build.calcsTab
	if _skipScreenWork and spec.includeExports ~= true and build.skillsTab.ReconcileSocketGroupWeaponSets
			and tab.calcs and tab.calcs.buildOutput and tab.calcs.getMiscCalculator then
		wipeGlobalCache()
		build.buildFlag = false
		probeCandidateOutput()
		deferMiscCalculator()
	else
		build.buildFlag = true
		-- OnFrame normally performs the complete BuildOutput, including CALCS,
		-- after clearing the global cache. Repeat only if it did not rebuild,
		-- or if another change during that frame invalidated the result.
		local revision = build.outputRevision
		runCallback("OnFrame")
		if not revision or build.outputRevision == revision or build.buildFlag then
			build.calcsTab:BuildOutput()
		end
	end
	resolveAutoBestMinionSkill()
	enforceMinionPolicies()
	resolveAutoBestWarcrySkill()
end

function ENGINE_EVAL_SPEC(jsonSpec)
	if not _initialized then
		ENGINE_INIT()
	end
	local spec, pos, err = dkjson.decode(jsonSpec)
	if not spec then
		return dkjson.encode({ ok = false, error = "JSON decode failed: " .. tostring(err) })
	end
	local ok, runErr = pcall(applyBuildSpec, spec)
	if not ok then
		return dkjson.encode({ ok = false, error = "Spec eval failed: " .. tostring(runErr) })
	end
	local result = collectBuildMetrics(spec.includeExports == true, spec.exportMeta)
	-- Report dropped nodes and per-node weaponSet drift even on non-roundtrip ENGINE_EVAL_SPEC calls.
	local specDroppedNodes = {}
	local specWsDriftNodes = {}
	local allocMapSpec = (build.spec and build.spec.allocNodes) or {}
	local reqWsMap = {}
	if type(spec.weaponSets) == "table" then
		for k, v in pairs(spec.weaponSets) do
			local nid = tonumber(k)
			local ws = tonumber(v) or 0
			if nid and ws > 0 then
				reqWsMap[nid] = ws
			end
		end
	end
	local reqNodeSet = {}
	for _, rawNid in ipairs(spec.nodes or {}) do
		local nid = tonumber(rawNid)
		if nid then reqNodeSet[nid] = true end
	end
	for nid, _ in pairs(reqWsMap) do reqNodeSet[nid] = true end
	for nid, _ in pairs(reqNodeSet) do
		local tNode = build.spec and build.spec.tree and build.spec.tree.nodes and build.spec.tree.nodes[nid]
		local isSkip = tNode and (
			tNode.type == "ClassStart"
			or tNode.type == "AscendClassStart"
			or (tNode.isFreeAllocate and tNode.isGrantedPassive)
		)
		if not isSkip then
			local alloc = allocMapSpec[nid]
			if alloc == nil then
				table.insert(specDroppedNodes, nid)
			else
				local gotWs = tonumber(alloc.allocMode) or 0
				local wantWs = reqWsMap[nid] or 0
				if gotWs ~= wantWs then
					table.insert(specWsDriftNodes, nid)
				end
			end
		end
	end
	table.sort(specDroppedNodes)
	table.sort(specWsDriftNodes)
	result.droppedNodes = specDroppedNodes
	result.weaponSetDriftNodes = specWsDriftNodes
	-- PopulateSlots can silently unequip an illegal weapon before the XML
	-- snapshot. Compare to the requested active pair while we still have it.
	if result.stats and result.stats.disabledItemSlots then
		local disabled = result.stats.disabledItemSlots
		local active = result.activeWeaponSet or 1
		for _, request in ipairs(spec.items or {}) do
			local name = request.slot
			if request.raw and request.raw ~= "" and (name == weaponSetSlotName("Weapon 1", active) or name == weaponSetSlotName("Weapon 2", active)) then
				local slot = build.itemsTab.slots[name]
				if not slot or not build.itemsTab.items[slot.selItemId] then
					table.insert(disabled, name)
				end
			end
		end
		table.sort(disabled)
	end
	if spec.includeGroupWitness == true then
		result.groupWitnesses = collectGroupWitnesses(spec.witnessGroupIndices)
	end
	return dkjson.encode(result)
end

-- Exact headless port of Calcs.lua:864-975 for <Buffs> attributes in Build:SaveDB("code").
local function buildCalcsBuffListsFromMainEnv(mainEnv, mainOutput)
	local buffList = {}
	local combatList = {}
	local curseList = {}
	local output = mainOutput or {}
	if (output.PowerCharges or 0) > 0 then table.insert(combatList, string.format("%d Power Charges", output.PowerCharges)) end
	if (output.AbsorptionCharges or 0) > 0 then table.insert(combatList, string.format("%d Absorption Charges", output.AbsorptionCharges)) end
	if (output.FrenzyCharges or 0) > 0 then table.insert(combatList, string.format("%d Frenzy Charges", output.FrenzyCharges)) end
	if (output.AfflictionCharges or 0) > 0 then table.insert(combatList, string.format("%d Affliction Charges", output.AfflictionCharges)) end
	if (output.EnduranceCharges or 0) > 0 then table.insert(combatList, string.format("%d Endurance Charges", output.EnduranceCharges)) end
	if (output.BrutalCharges or 0) > 0 then table.insert(combatList, string.format("%d Brutal Charges", output.BrutalCharges)) end
	if (output.SiphoningCharges or 0) > 0 then table.insert(combatList, string.format("%d Siphoning Charges", output.SiphoningCharges)) end
	if (output.ChallengerCharges or 0) > 0 then table.insert(combatList, string.format("%d Challenger Charges", output.ChallengerCharges)) end
	if (output.BlitzCharges or 0) > 0 then table.insert(combatList, string.format("%d Blitz Charges", output.BlitzCharges)) end
	local mu = mainEnv and mainEnv.multipliersUsed or {}
	if mu["InspirationCharge"] then table.insert(combatList, string.format("%d Inspiration Charges", output.InspirationCharges)) end
	if (output.GhostShrouds or 0) > 0 then table.insert(combatList, string.format("%d Ghost Shrouds", output.GhostShrouds)) end
	if (output.CrabBarriers or 0) > 0 then table.insert(combatList, string.format("%d Crab Barriers", output.CrabBarriers)) end
	if mu["BloodCharge"] then table.insert(combatList, string.format("%d Blood Charges", output.BloodCharges)) end
	if mu["SpiritCharge"] then table.insert(combatList, string.format("%d Spirit Charges", output.SpiritCharges)) end
	if mainEnv and mainEnv.player and mainEnv.player.mainSkill and mainEnv.player.mainSkill.baseSkillModList
			and mainEnv.player.mainSkill.baseSkillModList:Flag(nil, "Cruelty") then
		table.insert(combatList, "Cruelty")
	end
	local mdb = mainEnv and mainEnv.modDB
	if mdb then
		if mdb:Flag(nil, "Fortify") then table.insert(combatList, "Fortify") end
		if mdb:Flag(nil, "Onslaught") then table.insert(combatList, "Onslaught") end
		if mdb:Flag(nil, "UnholyMight") then table.insert(combatList, "Unholy Might") end
		if mdb:Flag(nil, "ChaoticMight") then table.insert(combatList, "Chaotic Might") end
		if mdb:Flag(nil, "Bloodwell") then table.insert(combatList, "Bloodwell") end
		if mdb:Flag(nil, "Tailwind") then table.insert(combatList, "Tailwind") end
		if mdb:Flag(nil, "Adrenaline") then table.insert(combatList, "Adrenaline") end
		if mdb:Flag(nil, "AlchemistsGenius") then table.insert(combatList, "Alchemist's Genius") end
		if mdb:Flag(nil, "HerEmbrace") then table.insert(combatList, "Her Embrace") end
		if mdb:Flag(nil, "LesserMassiveShrine") then table.insert(combatList, "Lesser Massive Shrine") end
		if mdb:Flag(nil, "LesserBrutalShrine") then table.insert(combatList, "Lesser Brutal Shrine") end
		if mdb:Flag(nil, "DiamondShrine") then table.insert(combatList, "Diamond Shrine") end
		if mdb:Flag(nil, "MassiveShrine") then table.insert(combatList, "Massive Shrine") end
	end
	for name in pairs((mainEnv and mainEnv.buffs) or {}) do
		table.insert(buffList, name)
	end
	if mdb and mdb:Flag(nil, "Elusive") then
		table.insert(combatList, "Elusive")
	end
	table.sort(buffList)
	for name in pairs((mainEnv and mainEnv.debuffs) or {}) do
		table.insert(curseList, name)
	end
	table.sort(curseList)
	for index, name in ipairs(curseList) do
		local stackCount = mainEnv.debuffs[name]:Sum("BASE", nil, "Multiplier:" .. name .. "Stack")
		if stackCount > 0 then
			curseList[index] = name .. " (" .. stackCount .. " stack" .. (stackCount > 1 and "s" or "") .. ")"
		end
	end
	for _, slot in ipairs((mainEnv and mainEnv.curseSlots) or {}) do
		table.insert(curseList, slot.name)
	end
	return {
		BuffList = table.concat(buffList, ", "),
		CombatList = table.concat(combatList, ", "),
		CurseList = table.concat(curseList, ", "),
	}
end

-- Node safety classifier for incremental tree & node fast-paths.
local _TREE_ITEM_MODS = {
	AdditionalRingSlot = true, EnableProsperosCoins = true, NormalBodyOnly = true,
	SocketRunesOnCharacter = true, CanNotUseHelm = true, CannotGainSpiritFromEquipment = true,
	CanUseBonded = true, GemlingQuality = true, GiantsBlood = true, InstrumentsOfPower = true,
	LordOfTheWilds = true, ArcaneArchery = true, WayOfTheStonefist = true,
	NonUniqueTimeLostJewelRadius = true, ExtraJewelFunc = true, GrantedPassive = true,
	GrantedAscendancyNode = true, ExtraSkill = true, CanExplode = true, ExplodeMod = true,
	SmallPassiveSkillEffect = true, PassiveSkillEffect = true, PassiveSkillHasNoEffect = true,
	AllocatedPassiveSkillHasNoEffect = true, PassiveSkillHasOtherEffect = true,
	ConvertArmourESToLife = true, CanAttackAsOneHandMaceUnarmed = true, UseFacebreakerItemDamage = true,
	CorruptedMagicJewelEffect = true, CorruptedRareJewelEffect = true,
	EffectOfBonusesFromQuiver = true, EffectOfBonusesFromAmulet = true,
	EffectOfBonusesFromWand = true, EffectOfBonusesFromFocus = true,
	EffectOfBonusesFromHelmet = true, EffectOfBonusesFromBodyArmour = true,
	EffectOfBonusesFromGloves = true, EffectOfBonusesFromBoots = true,
	EffectOfBonusesFromBelt = true, EffectOfBonusesFromRing1 = true, EffectOfBonusesFromRing2 = true,
	EffectOfBonusesFromWeapon1 = true, EffectOfBonusesFromWeapon2 = true,
}
local _TREE_SKILL_MODS = {
	FireAreaDetonator = true, SkillData = true, CanTameUnique = true, UniqueBeastLimit = true,
	GemProperty = true, SocketProperty = true, GroupProperty = true, ExtraSupport = true,
	LinkedSupport = true, UseFacebreakerItemDamage = true, UseHollowPalmDamage = true,
	GrenadesUseMainHandMartialWeapon = true, GemlingQuality = true, ExtraSkill = true,
	CanExplode = true, ExplodeMod = true,
}

local function classifyTreeNodeCoupling(node)
	if not node then return true, true, true end
	if node._engineCoupling ~= nil then
		local c = node._engineCoupling
		return c[1], c[2], c[3]
	end
	local itemsDirty, skillsDirty, hasAttr = false, false, false
	if node.type == "Keystone" or node.type == "Socket" or node.containJewelSocket
			or node.applyToArmour or (node.grantedSkills and #node.grantedSkills > 0) then
		itemsDirty, skillsDirty = true, true
	end
	for _, mod in ipairs(node.modList or {}) do
		local nm = mod.name
		if nm then
			if _TREE_ITEM_MODS[nm] or nm:find("^EffectOfBonusesFrom") then
				itemsDirty = true
			end
			if _TREE_SKILL_MODS[nm] or nm:find("^Command:") then
				skillsDirty = true
			end
			if nm == "Str" or nm == "Dex" or nm == "Int" then
				hasAttr = true
			end
		end
	end
	node._engineCoupling = { itemsDirty, skillsDirty, hasAttr }
	return itemsDirty, skillsDirty, hasAttr
end

local function isZeroDpsMetaHost(sk)
	if not sk or sk.minion then return false end
	local ge = sk.activeEffect and sk.activeEffect.grantedEffect
	local st = sk.skillTypes or (ge and ge.skillTypes)
	if not (SkillType and st and st[SkillType.Meta]) then return false end
	local ssFlags = sk.activeEffect.statSet and sk.activeEffect.statSet.skillFlags
	if ssFlags and (ssFlags.hit or ssFlags.dot or ssFlags.minion or ssFlags.attack or ssFlags.spell or ssFlags.totem or ssFlags.trap or ssFlags.mine) then
		return false
	end
	local skFlags = sk.skillFlags
	if skFlags and (skFlags.hit or skFlags.dot or skFlags.minion or skFlags.attack or skFlags.spell or skFlags.totem or skFlags.trap or skFlags.mine) then
		return false
	end
	return true
end

-- Same-weapon-set fast FullDPS evaluator that reuses mainSkill's output AND triggerSourceCache outputs
-- without rebuilding items/skills. When separateFullEnv is provided, mainEnv's modDB/enemyDB stay 100% untouched.
computeFastFullDPS = function(calcsMod, b, mainEnv, cP, cE, cM, override, reuseFullEnv)
	local single = tryFastMainSkillFullDPS(calcsMod, mainEnv)
	if single then
		return single, reuseFullEnv
	end
	if mainEnv.configInput and mainEnv.configInput.impaleSource and mainEnv.configInput.impaleSource ~= "" then
		return nil, reuseFullEnv
	end
	if mainEnv.weaponSetEnvs ~= nil then
		return nil, reuseFullEnv
	end
	if b.partyTab and b.partyTab.enableExportBuffs then
		return nil, reuseFullEnv
	end
	if mainEnv.modDB:HasMod("LIST", nil, "SocketProperty") or mainEnv.modDB:HasMod("LIST", nil, "GroupProperty") then
		return nil, reuseFullEnv
	end
	local fullSkills = {}
	for _, sk in ipairs(mainEnv.player.activeSkillList or {}) do
		if sk.socketGroup and sk.socketGroup.includeInFullDPS then
			if sk.socketGroup.usingSkillSet ~= mainEnv.weaponSet
				or (sk.skillData and sk.skillData.minionCastsSocketedSpells)
				or (calcsMod.isLivingLightningSkill and calcsMod.isLivingLightningSkill(sk))
				or (sk.activeEffect and sk.activeEffect.grantedEffect and sk.activeEffect.grantedEffect.id == "SummonInfernalHoundPlayer")
				or sk.uniqueBeast
			then
				return nil, reuseFullEnv
			end
			fullSkills[#fullSkills + 1] = sk
		end
	end
	if #fullSkills == 0 then
		return newFullDPSAccum(), reuseFullEnv
	end
	local origMainSkill = mainEnv.player.mainSkill
	local origMainOut = mainEnv.player.output
	local origMinion = mainEnv.minion
	local origMinionOut = origMinion and origMinion.output
	local trigCache = mainEnv.triggerSourceCache or {}

	-- Use a separate env if requested (so mainEnv.modDB/enemyDB stay intact for collectBuildMetrics),
	-- or reuse mainEnv in-place (for ENGINE_SCORE_NODES / ENGINE_SCORE_SUPPORTS which only read outputs!).
	local workEnv = reuseFullEnv
	local inPlace = (workEnv == mainEnv)
	local snaps = {}
	local hasOther = false
	for i = 1, #fullSkills do
		local sk = fullSkills[i]
		local cnt, enabled = calcsMod.getActiveSkillCount(sk)
		if enabled then
			if sk == origMainSkill then
				snaps[i] = {
					sk = sk,
					cnt = cnt,
					playerOut = captureFullDPSFields(origMainOut),
					minionOut = (sk.minion or origMinion) and origMinionOut and captureFullDPSFields(origMinionOut) or nil,
					minionName = (sk.minion and sk.minion.minionData.name) or (origMinion and origMinion.minionData.name) or nil,
					absolutionOnce = sk.activeEffect.grantedEffect.name == "Absolution"
						and mainEnv.modDB:Flag(false, "Condition:AbsolutionSkillDamageCountedOnce") or false,
				}
			elseif isZeroDpsMetaHost(sk)
				or isBlockedSecondaryFullDpsSkill(sk, origMainSkill and origMainSkill.socketGroup)
			then
				-- Pure Meta trigger hosts & secondary blocked meta-triggers / conditional totems earn 0 raw FullDPS.
				snaps[i] = nil
			else
				-- Zero-cost reuse when CalcTriggers ALREADY evaluated this non-triggered skill into triggerSourceCache!
				local reused = nil
				if trigCache and not sk.triggeredBy and not (sk.skillData and sk.skillData.triggered)
						and not sk.minion and not (sk.skillModList and sk.skillModList:HasMod("BASE", sk.skillCfg, "ImpaleChance")) then
					local cached = trigCache[cacheSkillUUID(sk, mainEnv)]
					if cached and cached.Env and cached.ActiveSkill and cached.Env.player.mainSkill == cached.ActiveSkill
							and not cached.Env.minion and cached.ActiveSkill.socketGroup == sk.socketGroup then
						reused = cached
					end
				end
				if reused then
					snaps[i] = {
						sk = reused.ActiveSkill,
						cnt = cnt,
						playerOut = captureFullDPSFields(reused.Env.player.output),
						minionOut = nil,
						minionName = nil,
						absolutionOnce = reused.ActiveSkill.activeEffect.grantedEffect.name == "Absolution"
							and reused.Env.modDB:Flag(false, "Condition:AbsolutionSkillDamageCountedOnce") or false,
					}
				else
					hasOther = true
					snaps[i] = { sk = sk, cnt = cnt }
				end
			end
		end
	end

	if hasOther then
		local firstOther = true
		for i = 1, #fullSkills do
			local rec = snaps[i]
			if rec and not rec.playerOut then
				local targetSk = rec.sk
				if not workEnv then
					-- Lazily initialize separate reusable FullDPS env once
					workEnv = calcsMod.initEnv(b, "CALCULATOR", override or {}, {
						cachedPlayerDB = cP,
						cachedEnemyDB = cE,
						cachedMinionDB = cM,
					})
					reuseFullEnv = workEnv
				elseif inPlace then
					workEnv = calcsMod.initEnv(b, "CALCULATOR", override or {}, {
						cachedPlayerDB = cP,
						cachedEnemyDB = cE,
						cachedMinionDB = cM,
						env = workEnv,
						accelerate = _WITNESS_ACCEL_ALL,
					})
				else
					-- Separate workEnv needs updated nodeAlloc on the first other skill of a new tree,
					-- then _WITNESS_ACCEL_ALL for any subsequent other skills!
					local acc = firstOther and { requirementsItems = true, requirementsGems = true, skills = true } or _WITNESS_ACCEL_ALL
					workEnv = calcsMod.initEnv(b, "CALCULATOR", override or {}, {
						cachedPlayerDB = cP,
						cachedEnemyDB = cE,
						cachedMinionDB = cM,
						env = workEnv,
						accelerate = acc,
					})
				end
				firstOther = false
				-- Match the activeSkill instance inside workEnv
				local envSkill = targetSk
				if workEnv ~= mainEnv then
					for _, candSk in ipairs(workEnv.player.activeSkillList or {}) do
						if candSk.socketGroup == targetSk.socketGroup
							and candSk.activeEffect.srcInstance == targetSk.activeEffect.srcInstance
							and candSk.activeEffect.grantedEffect.id == targetSk.activeEffect.grantedEffect.id
						then
							envSkill = candSk
							break
						end
					end
				end
				workEnv.player.mainSkill = envSkill
				workEnv.triggerSourceCache = trigCache
				workEnv._engineSkillPool = mainEnv._engineSkillPool
				calcsMod.perform(workEnv, true)
				rec.playerOut = captureFullDPSFields(workEnv.player.output)
				if envSkill.minion or workEnv.minion then
					rec.minionOut = captureFullDPSFields(workEnv.minion.output)
					rec.minionName = (envSkill.minion and envSkill.minion.minionData.name) or (workEnv.minion and workEnv.minion.minionData.name) or ""
				end
				rec.absolutionOnce = envSkill.activeEffect.grantedEffect.name == "Absolution"
					and workEnv.modDB:Flag(false, "Condition:AbsolutionSkillDamageCountedOnce") or false
				rec.sk = envSkill
			end
		end
		if inPlace then
			mainEnv.player.mainSkill = origMainSkill
			mainEnv.player.output = origMainOut
			mainEnv.minion = origMinion
			if origMinion then origMinion.output = origMinionOut end
		end
	end

	local fullDPS = newFullDPSAccum()
	for i = 1, #fullSkills do
		local rec = snaps[i]
		if rec and rec.playerOut then
			local sk = rec.sk
			local cnt = rec.cnt
			local skillName = calcsMod.getActiveSkillDisplayName(sk)
			local dotCanStack = sk.activeEffect.statSet.skillFlags.DotCanStack
			if rec.minionOut then
				local prefix = (rec.minionName and rec.minionName ~= "") and (rec.minionName .. ": ") or ""
				mergeActorOutputIntoFullDPS(fullDPS, rec.minionOut, skillName, cnt, sk.infoTrigger, prefix .. sk.skillPartName, skillName, 1)
				if rec.absolutionOnce then
					cnt = 1
					sk.infoMessage2 = "Skill Damage"
				end
			end
			local minionContributed = rec.minionOut and rec.minionOut.TotalDPS and rec.minionOut.TotalDPS > 0
			mergeActorOutputIntoFullDPS(fullDPS, rec.playerOut, skillName, cnt, sk.infoTrigger, minionContributed and sk.infoMessage2 or sk.skillPartName, skillName, dotCanStack and cnt or 1)
		end
	end
	return finalizeFullDPSAccum(fullDPS), reuseFullEnv
end

-- A non-exporting tree/skill trial reads MAIN, never the CALCS display.
-- The next trial usually replaces this one without a marginal calculation.
-- Defer only that per-build calculator, discarding the previous one every time.
local function buildPatchOutput(patch)
	local tab = build.calcsTab
	-- The price of the toads comes from the calculation of their curse. A cached one belongs to the previous trial.
	local group = build.skillsTab.socketGroupList[build.mainSocketGroup or 1]
	for _, gem in ipairs(group and group.gemList or {}) do
		if gem.gemData and gem.gemData.additionalGrantedEffectId1 == TOADS then wipeGlobalCache() end
	end
	if patch.includeExports or not (build.skillsTab.ReconcileSocketGroupWeaponSets
			and tab.calcs and tab.calcs.buildOutput and tab.calcs.getMiscCalculator) then
		return tab:BuildOutput()
	end
	probeCandidateOutput()
	deferMiscCalculator()
end

local function hashOverridesEqual(a, b)
	if a == b then return true end
	local cntA, cntB = 0, 0
	for k, va in pairs(a or {}) do
		cntA = cntA + 1
		local vb = b and b[k]
		if not vb or va.dn ~= vb.dn or va.variantEffectId ~= vb.variantEffectId or va.sd ~= vb.sd then
			return false
		end
	end
	for _ in pairs(b or {}) do
		cntB = cntB + 1
	end
	return cntA == cntB
end

-- Try applying a tree patch incrementally to build.spec without ResetNodes/ImportFromNodeList/BuildAllDependsAndPaths.
-- Returns (true, addedList, removedList) on success, or (false) when full ImportFromNodeList is required.
local function tryIncrementalSpecUpdate(classId, ascendId, nodeList, weaponSets, prevHashOverrides, newHashOverrides)
	local spec = build and build.spec
	if not (_skipScreenWork and spec and spec.allocNodes and spec.nodes) then
		return false
	end
	if spec.curClassId ~= classId or spec.curAscendClassId ~= ascendId then
		return false
	end
	if spec._engineHadSpecialJewels or specHasSpecialJewels(spec)
		or (spec.ignoredNodes and next(spec.ignoredNodes))
		or (spec.masterySelections and next(spec.masterySelections))
		or (spec.subGraphs and next(spec.subGraphs))
		or (spec.allocExtendedNodes and #spec.allocExtendedNodes > 0)
	then
		return false
	end
	if not hashOverridesEqual(prevHashOverrides, newHashOverrides) then
		return false
	end
	local wantSet = {}
	for i = 1, #nodeList do
		local id = nodeList[i]
		if id and spec.nodes[id] then
			wantSet[id] = true
		elseif id then
			return false
		end
	end
	-- Keep ClassStart and AscendClassStart nodes
	for id, nd in pairs(spec.allocNodes) do
		if nd.type == "ClassStart" or nd.type == "AscendClassStart" then
			wantSet[id] = true
		end
	end
	local added, removed = {}, {}
	for id, nd in pairs(spec.allocNodes) do
		if not wantSet[id] then
			if nd.type == "Socket" or nd.containJewelSocket or nd.type == "Mastery"
				or nd.isMultipleChoiceVariant or nd.variantRequirement or nd.isSwitchable
				or nd.unlockConstraint or nd.isFreeAllocate or nd.ascendancyName
			then
				return false
			end
			removed[#removed + 1] = nd
		else
			if (weaponSets[id] or 0) ~= (nd.allocMode or 0) then
				return false
			end
		end
	end
	for id in pairs(wantSet) do
		if not spec.allocNodes[id] then
			local nd = spec.nodes[id]
			if not nd or nd.type == "Socket" or nd.containJewelSocket or nd.type == "Mastery"
				or nd.isMultipleChoiceVariant or nd.variantRequirement or nd.isSwitchable
				or nd.unlockConstraint or nd.isFreeAllocate or nd.ascendancyName
				or (weaponSets[id] or 0) ~= 0
			then
				return false
			end
			added[#added + 1] = nd
		end
	end
	-- Apply incremental allocation delta
	local oldNotable = spec.allocatedNotableCount or 0
	local oldSmith = spec.allocatedSmithBodyArmourNodeCount or 0
	for i = 1, #removed do
		local nd = removed[i]
		nd.alloc = false
		nd.allocMode = 0
		spec.allocNodes[nd.id] = nil
		if nd.type == "Notable" then
			spec.allocatedNotableCount = (spec.allocatedNotableCount or 0) - 1
			if nd.applyToArmour then
				spec.allocatedSmithBodyArmourNodeCount = (spec.allocatedSmithBodyArmourNodeCount or 0) - 1
			end
		end
	end
	for i = 1, #added do
		local nd = added[i]
		nd.alloc = true
		nd.allocMode = 0
		spec.allocNodes[nd.id] = nd
		if nd.type == "Notable" then
			spec.allocatedNotableCount = (spec.allocatedNotableCount or 0) + 1
			if nd.applyToArmour then
				spec.allocatedSmithBodyArmourNodeCount = (spec.allocatedSmithBodyArmourNodeCount or 0) + 1
			end
		end
	end
	-- Verify zero orphans via fast O(|allocNodes|) BFS; roll back if any node is disconnected
	if not allAllocNodesConnected(spec) then
		for i = 1, #added do
			local nd = added[i]
			nd.alloc = false
			spec.allocNodes[nd.id] = nil
		end
		for i = 1, #removed do
			local nd = removed[i]
			nd.alloc = true
			spec.allocNodes[nd.id] = nd
		end
		spec.allocatedNotableCount = oldNotable
		spec.allocatedSmithBodyArmourNodeCount = oldSmith
		return false
	end
	return true, added, removed
end

local function buildTreeFastCache(calcsMod)
	local mainEnv = build.calcsTab and build.calcsTab.mainEnv
	local cachedDBs = mainEnv and mainEnv._engineCachedDBs
	local seedSpec = cachedDBs and {
		cachedPlayerDB = cachedDBs[1],
		cachedEnemyDB = cachedDBs[2],
		cachedMinionDB = cachedDBs[3],
	} or nil
	local env, cP, cE, cM = calcsMod.initEnv(build, "CALCULATOR", {}, seedSpec)
	cP = cP or (cachedDBs and cachedDBs[1])
	cE = cE or (cachedDBs and cachedDBs[2])
	cM = cM or (cachedDBs and cachedDBs[3])
	local radiusNodeSet = {}
	for _, rad in ipairs(env.radiusJewelList or {}) do
		for nid in pairs(rad.nodes or {}) do
			radiusNodeSet[nid] = true
		end
	end
	local hasItemGrantedLevelSkills = false
	for _, grp in ipairs(build.skillsTab.socketGroupList or {}) do
		local g1 = grp.gemList and grp.gemList[1]
		if g1 and g1.fromItem and g1.sourceLevel then
			hasItemGrantedLevelSkills = true
			break
		end
	end
	-- Check if any item directly grants passives via CollectGrantedPassiveNodesFromItems (outside GrantedPassive mods)
	local hasDirectItemPassives = false
	if build.spec.CollectGrantedPassiveNodesFromItems then
		local nodesMods = calcsMod.buildModListForNodeList(env, env.allocNodes, true, true)
		local granted = build.spec:CollectGrantedPassiveNodesFromItems(build.itemsTab, env.allocNodes, env.configInput.ignoreJewelLimits, {}, nodesMods, env.weaponSet)
		if granted and next(granted) then
			hasDirectItemPassives = true
		end
	end
	local hasImpaleChance = env.modDB:HasMod("BASE", nil, "ImpaleChance")
		or (env.player.mainSkill and env.player.mainSkill.skillModList and env.player.mainSkill.skillModList:HasMod("BASE", env.player.mainSkill.skillCfg, "ImpaleChance"))
	return {
		build = build,
		mainSocketGroup = tonumber(build.mainSocketGroup) or 1,
		weaponSet = env.weaponSet,
		env = env,
		fullEnv = nil,
		cP = cP,
		cE = cE,
		cM = cM,
		skillPool = { cP = cP, cE = cE, cM = cM, accel = { requirementsItems = true, requirementsGems = true, skills = true }, envs = {} },
		radiusNodeSet = radiusNodeSet,
		hasRadiusJewels = #(env.radiusJewelList or {}) > 0,
		hasWeaponSetEnvs = (env.weaponSetEnvs ~= nil),
		hasSocketOrGroupProps = env.modDB:HasMod("LIST", nil, "SocketProperty") or env.modDB:HasMod("LIST", nil, "GroupProperty"),
		hasItemGrantedLevelSkills = hasItemGrantedLevelSkills,
		hasDirectItemPassives = hasDirectItemPassives,
		hasImpaleOrParty = (hasImpaleChance == true) or (build.partyTab and build.partyTab.enableExportBuffs == true) or false,
	}
end

function ENGINE_EVAL_TREE_FAST(jsonPatch)
	if not _initialized then
		ENGINE_INIT()
	end
	local patch, pos, err = dkjson.decode(jsonPatch)
	if not patch then
		return dkjson.encode({ ok = false, error = "JSON decode failed: " .. tostring(err) })
	end
	-- This is a transient comparison. If a node unlocks an equipment slot,
	-- testing its removal must not delete the item from all later trials.
	local previous = build.itemsTab.previewTree
	build.itemsTab.previewTree = true
	local ok, runErr = pcall(function()
		local classId = tonumber(patch.classId) or build.spec.curClassId
		local ascendId = tonumber(patch.ascendancyId) or build.spec.curAscendClassId
		local nodeList = {}
		for _, nid in ipairs(patch.nodes or {}) do
			table.insert(nodeList, tonumber(nid))
		end
		local weaponSets = {}
		if patch.weaponSets then
			for nidStr, wsIdx in pairs(patch.weaponSets) do
				local nid = tonumber(nidStr)
				local ws = tonumber(wsIdx)
				if nid and ws then
					weaponSets[nid] = ws
				end
			end
		end
		addQuestPassives(nodeList)
		ensureReplacementAscStartNode(classId, ascendId, nodeList)
		nodeList = filterUnlockedNodeList(classId, ascendId, nodeList)
		local prevHashOverrides = _skipScreenWork and copyTable(build.spec.hashOverrides or {}, true) or nil
		local hashOverrides = buildAttributeHashOverrides(patch.attributeChoices, nodeList)

		local curWs = build.itemsTab and build.itemsTab.activeItemSet and (tonumber(build.itemsTab.activeItemSet.weaponSet) or 1) or 1
		local reqWs = patch.activeWeaponSet ~= nil and (tonumber(patch.activeWeaponSet) or 1) or curWs
		local wsChanged = (reqWs ~= curWs)

		local incOk, addedNodes, removedNodes = false, nil, nil
		if not wsChanged then
			incOk, addedNodes, removedNodes = tryIncrementalSpecUpdate(classId, ascendId, nodeList, weaponSets, prevHashOverrides, hashOverrides)
		end

		local group = build.skillsTab.socketGroupList[build.mainSocketGroup or 1]
		local hasToads = false
		for _, gem in ipairs(group and group.gemList or {}) do
			if gem.gemData and gem.gemData.additionalGrantedEffectId1 == TOADS then
				hasToads = true
				break
			end
		end

		local tab = build.calcsTab
		local calcsMod = tab and tab.calcs
		local usedFastCalc = false
		if incOk and not patch.includeExports and not hasToads and _skipScreenWork
				and calcsMod and calcsMod.initEnv and calcsMod.perform and calcsMod.calcFullDPS then
			local cache = _treeFastCache
			local curMainGrp = tonumber(build.mainSocketGroup) or 1
			local itemsDirty, skillsDirty = false, false
			if cache and (cache.build ~= build or cache.mainSocketGroup ~= curMainGrp) then
				cache = nil
				_treeFastCache = nil
			end
			if cache then
				if cache.hasDirectItemPassives or cache.hasImpaleOrParty then itemsDirty = true end
				if cache.hasWeaponSetEnvs or cache.hasSocketOrGroupProps then skillsDirty = true end
				for _, list in ipairs({ addedNodes, removedNodes }) do
					for i = 1, #list do
						local nd = list[i]
						if cache.radiusNodeSet[nd.id] then
							itemsDirty, skillsDirty = true, true
						else
							local iD, sD, hA = classifyTreeNodeCoupling(nd)
							if iD then itemsDirty = true end
							if sD or (hA and cache.hasItemGrantedLevelSkills) then skillsDirty = true end
						end
					end
				end
			else
				-- Check coupling on added/removed nodes before deciding whether to initialize cache
				for _, list in ipairs({ addedNodes, removedNodes }) do
					for i = 1, #list do
						local iD, sD = classifyTreeNodeCoupling(list[i])
						if iD then itemsDirty = true end
						if sD then skillsDirty = true end
					end
				end
			end
			if not itemsDirty and not skillsDirty then
				if not cache then
					cache = buildTreeFastCache(calcsMod)
					if cache.hasDirectItemPassives or cache.hasImpaleOrParty or cache.hasWeaponSetEnvs or cache.hasSocketOrGroupProps then
						cache = nil
					else
						_treeFastCache = cache
						-- Cache init ALREADY called initEnv on the updated spec!
						cache.env.triggerSourceCache = {}
						cache.env._engineSkillPool = cache.skillPool
						calcsMod.perform(cache.env, false)
					end
				else
					cache.env = calcsMod.initEnv(build, "CALCULATOR", {}, {
						cachedPlayerDB = cache.cP,
						cachedEnemyDB = cache.cE,
						cachedMinionDB = cache.cM,
						env = cache.env,
						accelerate = { requirementsItems = true, requirementsGems = true, skills = true },
					})
					cache.env.triggerSourceCache = {}
					cache.env._engineSkillPool = cache.skillPool
					calcsMod.perform(cache.env, false)
				end
			end
			if cache and not itemsDirty and not skillsDirty then
				local fullDPS, newFullEnv = computeFastFullDPS(calcsMod, build, cache.env, cache.cP, cache.cE, cache.cM, {}, cache.fullEnv)
				cache.fullEnv = newFullEnv
				if not fullDPS then
					fullDPS = calcsMod.calcFullDPS(build, "CALCULATOR", {}, {
						cachedPlayerDB = cache.cP,
						cachedEnemyDB = cache.cE,
						cachedMinionDB = cache.cM,
						env = nil,
						triggerSourceCache = cache.env.triggerSourceCache,
					})
				end
				local out = cache.env.player.output
				-- Remove CalcOffence.lua:7373 CALCULATOR-only WithImpaleDPS init so output & SaveDB match MAIN mode 100%
				local msFlags = cache.env.player.mainSkill and cache.env.player.mainSkill.skillFlags
				if not (msFlags and msFlags.impale) then
					out.WithImpaleDPS = nil
				end
				if out.Minion then
					local minFlags = cache.env.minion and cache.env.minion.mainSkill and cache.env.minion.mainSkill.skillFlags
					if not (minFlags and minFlags.impale) then
						out.Minion.WithImpaleDPS = nil
					end
				end
				out.SkillDPS = fullDPS.skills
				out.FullDPS = fullDPS.combinedDPS
				out.FullDotDPS = fullDPS.TotalDotDPS
				out.MinionManaPaidPerSecond = fullDPS.minionManaPaidPerSecond
				populateMainExtraStats(cache.env)
				cache.env.multipliersUsed = cache.env.multipliersUsed or {}
				populateChargeMultipliersUsed(cache.env)
				cache.env._engineCachedDBs = { cache.cP, cache.cE, cache.cM }
				cache.env._engineWitnessCache = nil
				tab.mainEnv = cache.env
				tab.mainOutput = out
				deferMiscCalculator()
				usedFastCalc = true
			end
		end

		if not usedFastCalc then
			invalidateTreeFastCache()
			if not incOk then
				build.spec:ImportFromNodeList(nil, classId, ascendId, 0, nodeList, weaponSets, hashOverrides, {}, build.spec.treeVersion)
				if patch.activeWeaponSet ~= nil and build.itemsTab and build.itemsTab.activeItemSet then
					build.itemsTab.activeItemSet.weaponSet = tonumber(patch.activeWeaponSet) or 1
					build.itemsTab.activeItemSet.useSecondWeaponSet = (tonumber(patch.activeWeaponSet) == 2)
				end
				syncAllocatedTreeJewels()
				-- If a spatial radius leap jewel (From Nothing / Controlled Metamorphosis) is socketed
				-- (either via generated _currentUniqueJewel OR on an imported XML build's sockets),
				-- re-import the passive node list AFTER socketing so PoB2 retains disconnected radius notables!
				local hasRadiusLeapJewel = (_currentUniqueJewel and _currentUniqueJewel:lower():find("without being connected", 1, true)) ~= nil
				if not hasRadiusLeapJewel and build.itemsTab and build.itemsTab.sockets and build.itemsTab.items then
					for nidSock, sock in pairs(build.itemsTab.sockets) do
						if sock.selItemId and sock.selItemId > 0 and build.spec.allocNodes and build.spec.allocNodes[nidSock] ~= nil then
							local jit = build.itemsTab.items[sock.selItemId]
							if jit and type(jit.raw) == "string" and jit.raw:lower():find("without being connected", 1, true) then
								hasRadiusLeapJewel = true
								break
							end
						end
					end
				end
				if hasRadiusLeapJewel then
					build.spec:ImportFromNodeList(nil, classId, ascendId, 0, nodeList, weaponSets, hashOverrides, {}, build.spec.treeVersion)
					syncAllocatedTreeJewels()
				end
			end
			build.buildFlag = true
			buildPatchOutput(patch)
		end
	end)
	build.itemsTab.previewTree = previous
	if not ok then
		invalidateTreeFastCache()
		return dkjson.encode({ ok = false, error = "Fast tree eval failed: " .. tostring(runErr) })
	end
	local exportMeta = nil
	if patch.includeExports == true then
		exportMeta = {
			name = patch.exportName or "PoE2 Engine Optimized Build",
			author = "PoE Engine (M.E.T.A.)",
			description = patch.exportDescription or "",
		}
	end
	local result = collectBuildMetrics(patch.includeExports == true, exportMeta)
	if patch.includeGroupWitness == true then
		result.groupWitnesses = collectGroupWitnesses(patch.witnessGroupIndices)
	end
	return dkjson.encode(result)
end

-- Zero-JSON C-FFI tree evaluation bridge (lazy `pcall(require, "ffi")`).
-- Mirrors ENGINE_EVAL_TREE_FAST without dkjson.decode / dkjson.encode overhead.
local _treeFfiInit = false
local _treeFfi = nil
local function _ensureTreeFfi()
	if _treeFfiInit then
		return _treeFfi
	end
	_treeFfiInit = true
	local ok, ffi = pcall(require, "ffi")
	if not ok or not ffi then
		return nil
	end
	local defOk = pcall(ffi.cdef, [[
		typedef struct {
			int32_t ok;
			int32_t active_weapon_set;
			double total_dps;
			double total_dot;
			double combined_dps;
			double full_dps;
			double total_ehp;
			double phys_max_hit;
			double fire_max_hit;
			double cold_max_hit;
			double lightning_max_hit;
			double chaos_max_hit;
			double life;
			double mana;
			double es;
			double spirit;
			double spirit_unreserved;
			double armour;
			double evasion;
			double str_val;
			double dex_val;
			double int_val;
			double req_str;
			double req_dex;
			double req_int;
			double speed;
			double crit_chance;
			double crit_mult;
			double hit_chance;
			double mana_regen;
			double mana_cost;
			int32_t disabled_slots;
			int32_t _pad;
		} PoE2TreeFfiOut;

		typedef struct {
			int32_t class_id;
			int32_t ascendancy_id;
			int32_t active_weapon_set;
			int32_t node_count;
			const int32_t* nodes;
			int32_t attr_count;
			int32_t ws_count;
			const int32_t* attr_pairs;
			const int32_t* ws_pairs;
			PoE2TreeFfiOut* out;
		} PoE2TreeFfiReq;
	]])
	if not defOk then
		return nil
	end
	_treeFfi = ffi
	return ffi
end

local _TREE_FFI_EMPTY_PATCH = {}

function ENGINE_EVAL_TREE_FAST_FFI(addrStr)
	local ffi = _ensureTreeFfi()
	if not ffi then
		return "no_ffi"
	end
	if not _initialized then
		ENGINE_INIT()
	end
	if type(addrStr) ~= "string" or addrStr == "" then
		return "0:missing_addr"
	end
	local ptrVal
	local hiStr, loStr = addrStr:match("^(%d+):(%d+)$")
	if hiStr then
		ptrVal = ffi.cast("uintptr_t", tonumber(hiStr)) * ffi.cast("uintptr_t", 4294967296) + ffi.cast("uintptr_t", tonumber(loStr))
	else
		local rawNum = tonumber(addrStr)
		if not rawNum then
			return "0:bad_addr"
		end
		ptrVal = ffi.cast("uintptr_t", rawNum)
	end
	local req = ffi.cast("PoE2TreeFfiReq*", ptrVal)
	if req == nil or req.out == nil then
		return "0:null_ptr"
	end
	local out = req.out
	out.ok = 0

	invalidateTreeFastCache()
	local previous = build.itemsTab.previewTree
	build.itemsTab.previewTree = true
	local ok, runErr = pcall(function()
		local classId = (req.class_id >= 0) and tonumber(req.class_id) or build.spec.curClassId
		local ascendId = (req.ascendancy_id >= 0) and tonumber(req.ascendancy_id) or build.spec.curAscendClassId
		local nodeList = {}
		local nNodes = tonumber(req.node_count) or 0
		if nNodes > 0 and req.nodes ~= nil then
			local nodesPtr = req.nodes
			for i = 0, nNodes - 1 do
				nodeList[i + 1] = tonumber(nodesPtr[i])
			end
		end
		local weaponSets = {}
		local nWs = tonumber(req.ws_count) or 0
		if nWs > 0 and req.ws_pairs ~= nil then
			local wsPtr = req.ws_pairs
			for i = 0, nWs - 1 do
				local nid = tonumber(wsPtr[i * 2])
				local ws = tonumber(wsPtr[i * 2 + 1])
				if nid and ws then
					weaponSets[nid] = ws
				end
			end
		end
		local attrChoices = nil
		local nAttr = tonumber(req.attr_count) or 0
		if nAttr > 0 and req.attr_pairs ~= nil then
			attrChoices = {}
			local attrPtr = req.attr_pairs
			for i = 0, nAttr - 1 do
				local nid = tonumber(attrPtr[i * 2])
				local ch = tonumber(attrPtr[i * 2 + 1])
				if nid and ch then
					attrChoices[tostring(nid)] = ch
				end
			end
		end
		addQuestPassives(nodeList)
		ensureReplacementAscStartNode(classId, ascendId, nodeList)
		nodeList = filterUnlockedNodeList(classId, ascendId, nodeList)
		local hashOverrides = buildAttributeHashOverrides(attrChoices, nodeList)
		build.spec:ImportFromNodeList(nil, classId, ascendId, 0, nodeList, weaponSets, hashOverrides, {}, build.spec.treeVersion)
		if req.active_weapon_set >= 0 and build.itemsTab and build.itemsTab.activeItemSet then
			local activeWs = tonumber(req.active_weapon_set) or 1
			build.itemsTab.activeItemSet.weaponSet = activeWs
			build.itemsTab.activeItemSet.useSecondWeaponSet = (activeWs == 2)
		end
		syncAllocatedTreeJewels()
		local hasRadiusLeapJewel = (_currentUniqueJewel and _currentUniqueJewel:lower():find("without being connected", 1, true)) ~= nil
		if not hasRadiusLeapJewel and build.itemsTab and build.itemsTab.sockets and build.itemsTab.items then
			for nidSock, sock in pairs(build.itemsTab.sockets) do
				if sock.selItemId and sock.selItemId > 0 and build.spec.allocNodes and build.spec.allocNodes[nidSock] ~= nil then
					local jit = build.itemsTab.items[sock.selItemId]
					if jit and type(jit.raw) == "string" and jit.raw:lower():find("without being connected", 1, true) then
						hasRadiusLeapJewel = true
						break
					end
				end
			end
		end
		-- Non-jewel items equipped after ImportFromNodeList may also grant AlternateClassStart or AllocateFromNodeRadius.
		local function _modListHas(ml, target)
			if type(ml) ~= "table" then return false end
			if type(ml.HasMod) == "function" then
				return ml:HasMod("LIST", nil, target)
			end
			for _, m in ipairs(ml) do
				if type(m) == "table" and m.name == target then
					return true
				end
			end
			return false
		end
		if not hasRadiusLeapJewel and build.itemsTab and build.itemsTab.slots and build.itemsTab.items then
			for _, slot in pairs(build.itemsTab.slots) do
				local iid = slot and slot.selItemId or 0
				local it = (iid > 0) and build.itemsTab.items[iid] or nil
				if it then
					local rawLow = type(it.raw) == "string" and it.raw:lower() or ""
					if rawLow:find("without being connected", 1, true)
						or _modListHas(it.modList, "AlternateClassStart")
						or _modListHas(it.modList, "AllocateFromNodeRadius")
						or (type(it.slotModList) == "table" and (
							_modListHas(it.slotModList[1], "AlternateClassStart")
							or _modListHas(it.slotModList[1], "AllocateFromNodeRadius")
							or _modListHas(it.slotModList[2], "AlternateClassStart")
							or _modListHas(it.slotModList[2], "AllocateFromNodeRadius")
						)) then
						hasRadiusLeapJewel = true
						break
					end
				end
			end
		end
		if hasRadiusLeapJewel then
			build.spec:ImportFromNodeList(nil, classId, ascendId, 0, nodeList, weaponSets, hashOverrides, {}, build.spec.treeVersion)
			syncAllocatedTreeJewels()
		end
		build.buildFlag = true
		buildPatchOutput(_TREE_FFI_EMPTY_PATCH)
	end)
	build.itemsTab.previewTree = previous
	if not ok then
		return "0:" .. tostring(runErr)
	end
	local okM, result = pcall(collectBuildMetrics, false, nil)
	if not okM or not result or not result.stats then
		return "0:" .. tostring(result)
	end
	local s = result.stats
	-- Doedre's Undoing (`toads`) requires Python `toads.price()` post-processing; fall back to JSON path!
	if s.toads ~= nil then
		return "0:toads_requires_json"
	end
	out.ok = 1
	out.active_weapon_set = tonumber(result.activeWeaponSet) or 1
	out.total_dps = s.totalDPS or 0
	out.total_dot = s.totalDotDPS or 0
	out.combined_dps = s.combinedDPS or 0
	out.full_dps = s.fullDPS or 0
	out.total_ehp = s.totalEHP or 0
	out.phys_max_hit = s.physMaxHit or 0
	out.fire_max_hit = s.fireMaxHit or 0
	out.cold_max_hit = s.coldMaxHit or 0
	out.lightning_max_hit = s.lightningMaxHit or 0
	out.chaos_max_hit = s.chaosMaxHit or 0
	out.life = s.life or 0
	out.mana = s.mana or 0
	out.es = s.energyShield or 0
	out.spirit = s.spirit or 0
	out.spirit_unreserved = s.spiritUnreserved or 0
	out.armour = s.armour or 0
	out.evasion = s.evasion or 0
	out.str_val = s.str or 0
	out.dex_val = s.dex or 0
	out.int_val = s.int or 0
	out.req_str = s.reqStr or 0
	out.req_dex = s.reqDex or 0
	out.req_int = s.reqInt or 0
	out.speed = s.speed or 0
	out.crit_chance = s.critChance or 0
	out.crit_mult = s.critMultiplier or 0
	out.hit_chance = s.hitChance or 0
	out.mana_regen = s.manaRegen or 0
	out.mana_cost = s.manaCost or 0
	out.disabled_slots = (s.disabledItemSlots and #s.disabledItemSlots) or 0
	out._pad = 0
	return "1"
end

function ENGINE_EVAL_SKILLS_FAST(jsonPatch)
	if not _initialized then
		ENGINE_INIT()
	end
	invalidateTreeFastCache()
	local patch, pos, err = dkjson.decode(jsonPatch)
	if not patch then
		return dkjson.encode({ ok = false, error = "JSON decode failed: " .. tostring(err) })
	end
	local ok, runErr = pcall(function()
		if patch.skills ~= nil then
			_searchedPayoff = searchedPayoffOf(patch.skills)
		end
		if patch.config ~= nil then
			local cfgInput = (build.configTab.configSets and build.configTab.activeConfigSetId and build.configTab.configSets[build.configTab.activeConfigSetId] and build.configTab.configSets[build.configTab.activeConfigSetId].input) or build.configTab.input
			for k in pairs(cfgInput) do
				cfgInput[k] = nil
			end
			if _pristineDefaultConfig then
				for k, v in pairs(_pristineDefaultConfig) do
					cfgInput[k] = v
				end
			end
			grantQuestCharmSlot(cfgInput, build.characterLevel)
			for k, v in pairs(patch.config) do
				cfgInput[k] = v
			end
			if patch.config.purpleFlameStacks == nil then
				cfgInput.purpleFlameStacks = 0
			end
			useLadderBossResists(cfgInput)
			if takeQuestPassives(cfgInput) then
				allocateQuestPassives()
			end
			build.configTab.input = cfgInput
			dropUnearnedDefaults(patch.config)
			build.configTab:BuildModList()
		end
		if patch.beastList ~= nil then
			build.beastList = {}
			for _, bid in ipairs(patch.beastList) do
				if type(bid) == "string" and data.minions and data.minions[bid] then
					table.insert(build.beastList, bid)
				end
			end
		end
		if patch.spectreList ~= nil then
			build.spectreList = {}
			for _, sid in ipairs(patch.spectreList) do
				if type(sid) == "string" and data.minions and data.minions[sid] then
					table.insert(build.spectreList, sid)
				end
			end
		end
		if patch.replaceGroupIndex and patch.replaceGroupGems then
			-- Ultra-safe in-place single-group gem swap: leaves all other socket groups
			-- (tree/item-granted skills, Leylines, Spear Throw, Sigil of Power, etc.) 100% untouched!
			local activeSkillSet = build.skillsTab.skillSets[build.skillsTab.activeSkillSetId]
			local sgList = activeSkillSet and activeSkillSet.socketGroupList or nil
			local grpIdx = tonumber(patch.replaceGroupIndex)
			-- Guard against PoB2 stripping/re-indexing item-granted Weapon groups (e.g. Crossbow Shot at Group 1):
			-- if replaceMainSkillName is provided, verify the group contains it or locate the true socketGroupList index!
			if sgList and type(patch.replaceMainSkillName) == "string" and #patch.replaceMainSkillName > 0 then
				local wantLow = patch.replaceMainSkillName:lower()
				local function groupHasSkill(gObj)
					if not gObj then return false end
					local gl = gObj._origGemList or gObj.gemList or {}
					for _, gm in ipairs(gl) do
						local nm = tostring(gm.nameSpec or (gm.gemData and gm.gemData.name) or ""):lower()
						if nm == wantLow then return true end
					end
					return false
				end
				if not groupHasSkill(sgList[grpIdx]) then
					if build.mainSocketGroup and groupHasSkill(sgList[build.mainSocketGroup]) then
						grpIdx = build.mainSocketGroup
					else
						for candI, candGrp in ipairs(sgList) do
							if groupHasSkill(candGrp) then
								grpIdx = candI
								break
							end
						end
					end
				end
			end
			local grpObj = sgList and sgList[grpIdx]
			if grpObj then
				-- Snapshot pristine XML gemList once so keepOriginalIndex stays 100% immutable across probes!
				if not grpObj._origGemList then
					grpObj._origGemList = {}
					for origI, origG in ipairs(grpObj.gemList or {}) do
						grpObj._origGemList[origI] = origG
					end
				end
				local newGemList = {}
				for i, g in ipairs(patch.replaceGroupGems) do
					if g.keepOriginalIndex and grpObj._origGemList[tonumber(g.keepOriginalIndex)] then
						table.insert(newGemList, grpObj._origGemList[tonumber(g.keepOriginalIndex)])
					else
						local gemData, gemId = resolveGemDataDeterministic(g)
						if gemData then
							table.insert(newGemList, {
								enabled = g.enabled ~= false,
								enableGlobal1 = g.enableGlobal1 ~= false,
								enableGlobal2 = g.enableGlobal2 ~= false,
								gemId = gemId or gemData.id,
								gemData = gemData,
								skillId = gemData.grantedEffectId,
								nameSpec = gemData.name,
								level = tonumber(g.level) or 20,
								quality = tonumber(g.quality) or 0,
								count = tonumber(g.count) or 1,
								corrupted = g.corrupted == true,
								corruptLevel = tonumber(g.corruptLevel) or nil,
							})
						end
					end
				end
				grpObj.gemList = newGemList
				if build.skillsTab and build.skillsTab.ProcessSocketGroup then
					pcall(function() build.skillsTab:ProcessSocketGroup(grpObj) end)
				end
				build.mainSocketGroup = grpIdx
			end
		else
			applySkillGroups(patch.skills, patch.mainSocketGroup)
		end
		build.buildFlag = true
		buildPatchOutput(patch)
		resolveAutoBestMinionSkill()
		resolveAutoBestWarcrySkill()
	end)
	if not ok then
		return dkjson.encode({ ok = false, error = "Fast skills eval failed: " .. tostring(runErr) })
	end
	local exportMeta = nil
	if patch.includeExports == true then
		exportMeta = {
			name = patch.exportName or "PoE2 Engine Optimized Build",
			author = "PoE Engine (M.E.T.A.)",
			description = patch.exportDescription or "",
		}
	end
	local result = collectBuildMetrics(patch.includeExports == true, exportMeta)
	if patch.includeGroupWitness == true then
		result.groupWitnesses = collectGroupWitnesses(patch.witnessGroupIndices)
	end
	return dkjson.encode(result)
end

function ENGINE_WITNESS_GROUPS(jsonParams)
	if not _initialized then
		ENGINE_INIT()
	end
	local targetIndices = nil
	if type(jsonParams) == "string" and jsonParams:match("^%s*{") then
		local decoded = dkjson.decode(jsonParams)
		if type(decoded) == "table" and type(decoded.witnessGroupIndices) == "table" then
			targetIndices = decoded.witnessGroupIndices
		end
	end
	local witnesses = nil
	local ok, err = pcall(function()
		witnesses = collectGroupWitnesses(targetIndices)
	end)
	if not ok then
		return dkjson.encode({ ok = false, error = "Group witness failed: " .. tostring(err) })
	end
	return dkjson.encode({ ok = true, groupWitnesses = witnesses or {} })
end

-- Direct XML (and optional PoE2 .build JSON) export from the currently loaded build state
-- WITHOUT re-running CalcsTab:BuildOutput().
function ENGINE_EXPORT_XML(jsonParams)
	if not _initialized then
		ENGINE_INIT()
	end
	local params = {}
	if type(jsonParams) == "string" and jsonParams ~= "" then
		local decoded = dkjson.decode(jsonParams)
		if type(decoded) == "table" then
			params = decoded
		end
	end
	local xmlOut, poe2Json = nil, nil
	local ok, err = pcall(function()
		local tab = build and build.calcsTab
		if not (tab and tab.mainEnv and tab.mainOutput) then
			build.buildFlag = true
			build.calcsTab:BuildOutput()
			tab = build.calcsTab
		end
		-- Ensure Spec:*Inc & ExtraPoints exist on mainOutput for Build:Save()
		if tab.mainOutput["Spec:LifeInc"] == nil and tab.mainEnv and tab.mainEnv.modDB then
			populateMainExtraStats(tab.mainEnv)
		end
		-- Build:Save() only reads BuffList / CombatList / CurseList from calcsOutput.
		-- Synthesize them directly from mainEnv + mainOutput when calcsOutput was deferred.
		local prevCalcsOutput = tab.calcsOutput
		local synthesized = false
		if not prevCalcsOutput then
			local mainEnv = tab.mainEnv
			local mainOut = tab.mainOutput
			local buffMode = (tab.input and tab.input.misc_buffMode) or "EFFECTIVE"
			local calcsGrpIdx = math.min(math.max(#(build.skillsTab.socketGroupList or {}), 1), tonumber(tab.input and tab.input.skill_number) or 1)
			local mainGrpIdx = tonumber(mainEnv.mainSocketGroup) or 1
			local sameContext = (buffMode == "EFFECTIVE")
			if sameContext and calcsGrpIdx ~= mainGrpIdx then
				local calcsGrp = build.skillsTab.socketGroupList[calcsGrpIdx]
				local calcsWs = build.skillsTab.GetSocketGroupWeaponSet and build.skillsTab:GetSocketGroupWeaponSet(calcsGrp) or mainEnv.weaponSet
				if calcsWs ~= mainEnv.weaponSet then
					sameContext = false
				else
					-- Check if either skill has Cruelty (which affects CombatList)
					local mainHasCruelty = mainEnv.player and mainEnv.player.mainSkill and mainEnv.player.mainSkill.baseSkillModList
						and mainEnv.player.mainSkill.baseSkillModList:Flag(nil, "Cruelty")
					if mainHasCruelty then
						sameContext = false
					else
						for _, sk in ipairs((mainEnv.player and mainEnv.player.activeSkillList) or {}) do
							if sk.socketGroup == calcsGrp and sk.baseSkillModList and sk.baseSkillModList:Flag(nil, "Cruelty") then
								sameContext = false
								break
							end
						end
					end
				end
			end
			if sameContext then
				tab.calcsOutput = buildCalcsBuffListsFromMainEnv(mainEnv, mainOut)
				synthesized = true
			else
				tab.calcsEnv = tab.calcs.buildOutput(build, "CALCS")
				tab.calcsOutput = tab.calcsEnv.player.output
			end
		end
		local savedCalcsFields = nil
		if synthesized and build.skillsTab and build.skillsTab.socketGroupList then
			savedCalcsFields = {}
			local calcsGrpIdx = math.min(math.max(#build.skillsTab.socketGroupList, 1), tonumber(tab.input and tab.input.skill_number) or 1)
			local calcsGrp = build.skillsTab.socketGroupList[calcsGrpIdx]
			if calcsGrp and calcsGrp.mainActiveSkillCalcs == nil and calcsGrp.displaySkillList and #calcsGrp.displaySkillList > 0 then
				savedCalcsFields[#savedCalcsFields + 1] = { calcsGrp, "mainActiveSkillCalcs", nil }
				calcsGrp.mainActiveSkillCalcs = math.min(#calcsGrp.displaySkillList, calcsGrp.mainActiveSkill or 1)
			end
			for _, g in ipairs(build.skillsTab.socketGroupList) do
				if g and g.enabled ~= false and g.gemList then
					for _, gm in ipairs(g.gemList) do
						if gm.enabled ~= false then
							if gm.skillMinion ~= nil and gm.skillMinionCalcs == nil then
								savedCalcsFields[#savedCalcsFields + 1] = { gm, "skillMinionCalcs", nil }
								gm.skillMinionCalcs = gm.skillMinion
							end
							if gm.skillMinionSkill ~= nil and gm.skillMinionSkillCalcs == nil then
								savedCalcsFields[#savedCalcsFields + 1] = { gm, "skillMinionSkillCalcs", nil }
								gm.skillMinionSkillCalcs = gm.skillMinionSkill
							end
						end
					end
				end
			end
		end
		local prevWithImpale = nil
		local clearedWithImpale = false
		local prevMinionWithImpale = nil
		local clearedMinionWithImpale = false
		if tab.mainEnv and tab.mainEnv.mode == "CALCULATOR" and tab.mainOutput then
			if tab.mainOutput.WithImpaleDPS ~= nil then
				local msFlags = tab.mainEnv.player and tab.mainEnv.player.mainSkill and tab.mainEnv.player.mainSkill.skillFlags
				if not (msFlags and msFlags.impale) then
					prevWithImpale = tab.mainOutput.WithImpaleDPS
					tab.mainOutput.WithImpaleDPS = nil
					clearedWithImpale = true
				end
			end
			if tab.mainOutput.Minion and tab.mainOutput.Minion.WithImpaleDPS ~= nil then
				local minFlags = tab.mainEnv.minion and tab.mainEnv.minion.mainSkill and tab.mainEnv.minion.mainSkill.skillFlags
				if not (minFlags and minFlags.impale) then
					prevMinionWithImpale = tab.mainOutput.Minion.WithImpaleDPS
					tab.mainOutput.Minion.WithImpaleDPS = nil
					clearedMinionWithImpale = true
				end
			end
		end
		local okSave, resXml = pcall(build.SaveDB, build, "code")
		if clearedWithImpale then
			tab.mainOutput.WithImpaleDPS = prevWithImpale
		end
		if clearedMinionWithImpale then
			tab.mainOutput.Minion.WithImpaleDPS = prevMinionWithImpale
		end
		if savedCalcsFields then
			for i = #savedCalcsFields, 1, -1 do
				local entry = savedCalcsFields[i]
				entry[1][entry[2]] = entry[3]
			end
		end
		if synthesized then
			tab.calcsOutput = prevCalcsOutput
		end
		if not okSave then
			error(resXml, 0)
		end
		if type(resXml) ~= "string" or #resXml == 0 then
			error("SaveDB returned empty XML", 0)
		end
		xmlOut = resXml
		if params.includePoe2BuildJson == true and _BuildExportPoE2 then
			local meta = params.exportMeta or {
				name = params.exportName or "PoE2 Engine Build",
				author = params.exportAuthor or "PoE2 Build Engine",
				description = params.exportDescription or "",
			}
			local okPoe2, resPoe2 = pcall(_BuildExportPoE2.Export, build, meta, {
				specIndex = build.treeTab.activeSpec,
				skillSetId = build.skillsTab.activeSkillSetId,
				itemSetId = build.itemsTab.activeItemSetId,
			})
			if okPoe2 and type(resPoe2) == "string" then
				poe2Json = resPoe2
			end
		end
	end)
	if not ok then
		return dkjson.encode({ ok = false, error = "Export XML failed: " .. tostring(err) })
	end
	local out = { ok = true, pobXml = xmlOut }
	if poe2Json ~= nil then
		out.poe2BuildJson = poe2Json
	end
	return dkjson.encode(out)
end

-- Path of Building raises no error for a build that it cannot open. It keeps the old build, or a half loaded one.
local function openBuildXML(xmlText, name)
	local previous = build.configTab
	__mainObject__.promptMsg = nil
	loadBuildFromXML(xmlText, name)
	if build.configTab == previous or build.abortSave ~= false then
		-- Its message starts with "Error:" and ends with its version and the keys that close the window.
		local reason = StripEscapes(tostring(__mainObject__.promptMsg or "no reason given"))
		reason = reason:gsub("^Error:%s*", ""):gsub("%s*\nv[%d%.]+%s*\n.*$", "")
		-- What is half loaded would break the next build.
		newBuildWithDefaults()
		__mainObject__.promptMsg = nil
		error("Path of Building could not open the build: " .. reason, 0)
	end
end

function ENGINE_EVAL_XML(xmlText)
	_searchedPayoff = nil
	if not _initialized then
		ENGINE_INIT()
	end
	invalidateTreeFastCache()
	local ok, err = pcall(function()
		if not _pristineDefaultConfig then newBuildWithDefaults() end
		openBuildXML(xmlText, "Imported Build")
		allocateQuestPassivesOfOldFile()
		dropUnearnedDefaults()
		build.configTab:BuildModList()
		build.buildFlag = true
		runCallback("OnFrame")
		build.calcsTab:BuildOutput()
		enforceMinionPolicies()
		showToads()
	end)
	if not ok then
		return dkjson.encode({ ok = false, error = "XML eval failed: " .. tostring(err) })
	end
	local result = collectBuildMetrics(false, nil)
	return dkjson.encode(result)
end

-- Read the evaluated skill instances, including item and ascendancy grants.
-- A list preserves sources with identical names across weapon sets.
function ENGINE_EXPLOSION_RULE(nodeId)
 nodeId=tonumber(nodeId)
 local env=build.calcsTab.mainEnv
 local node=nodeId and build.spec.allocNodes[nodeId] or nil
 local mod,sourceName
 for _,m in ipairs(env.player.modDB:Tabulate("LIST",nil,"ExplodeMod")) do
  if node and m.mod.source==("Tree:"..nodeId) then
   mod=m.value
   sourceName=node.dn
   break
  end
 end
 if not mod then
  for _,m in ipairs(env.player.modDB:Tabulate("LIST",nil,"ExplodeMod")) do
   local src=tostring((m.mod and m.mod.source) or "")
   if string.sub(src,1,5)=="Item:" and type(m.value)=="table" and m.value.type=="Chaos" then
    local isCursed=false
    for _,tag in ipairs(m.mod) do
     if tag.type=="ActorCondition" and tag.actor=="enemy" and tag.var=="Cursed" then
      isCursed=true
      break
     end
    end
    if isCursed then
     mod=m.value
     sourceName="Rupture the Soul (Coin)"
     break
    end
   end
  end
 end
 if not mod then return dkjson.encode({ok=true}) end
 for i,g in ipairs(build.skillsTab.socketGroupList) do
  if g.source=="Explode" and #g.gemList==1 then
   local calc=build.calcsTab:GetMiscCalculator()
   local row=calc({mainSocketGroup=i},false)
   local life=env.data.monsterLifeTable[env.enemyLevel]
   if life>0 and row.AverageHit and row.AverageHit>0 and row.ExplodeChance then
    return dkjson.encode({ok=true,rule={source=sourceName,baseType=mod.type,basePct=mod.amount,
       chance=row.ExplodeChance/100,lifeRatio=row.AverageHit/life,radius=row.AreaOfEffectRadiusMetres}})
   end
  end
 end
 return dkjson.encode({ok=true})
end
function ENGINE_SKILL_OUTPUT()
 local env=build.calcsTab.mainEnv
 local player=env.player
 local out=player.output
 local sk=player.mainSkill
 local row={}
 for k,v in pairs(out) do
  if type(v)=='number' and v~=0 then row[k]=safeNum(v) end
 end
 local gem=sk.activeEffect
 row.GemQuality=gem.quality
 row.GemLevel=gem.level
 row.SetIndex=gem.statSet and gem.statSet.index
 local timers={}
 for _,skill in ipairs(player.activeSkillList) do
  local info={}
  for k,v in pairs(skill.skillData or {}) do
   if type(v)=='number' then info[k]=safeNum(v) end
  end
  timers[skill.activeEffect.grantedEffect.name]=info
 end
 return dkjson.encode({ok=true, stats=row,name=gem.grantedEffect.name,timers=timers,disabled=sk.disableReason})
end

function ENGINE_SKILL_INSTANCES()
	local env = build.calcsTab.mainEnv
	local instances = {}
	for _, skill in ipairs(env.player.activeSkillList or {}) do
		local effect = skill.activeEffect
		local ge = effect.grantedEffect
		local set = effect.statSet and effect.statSet.statSet
		local stats = set and calcLib.buildSkillInstanceStats(effect, ge, set, env.useAltGemQualityStats) or {}
		local values, timers, links = {}, {}, {}
		for key, value in pairs(stats) do
			if type(value) == "number" then values[key] = safeNum(value) end
		end
		for key, value in pairs(skill.skillData or {}) do
			if type(value) == "number" then timers[key] = safeNum(value) end
		end
		for _, link in ipairs(skill.effectList or {}) do
			if link ~= effect and link.grantedEffect then
				table.insert(links, link.grantedEffect.name)
			end
		end
		local group = skill.socketGroup or {}
		table.insert(instances, {
			name = ge.name, id = ge.id, level = effect.level, quality = effect.quality,
			source = group.source or "socket", set = effect.statSet and effect.statSet.index,
			stats = values, timers = timers, supports = links,
		})
	end
	return dkjson.encode({ ok = true, instances = instances })
end

function ENGINE_INSPECT_XML(arg)
	if not _initialized then
		ENGINE_INIT()
	end
	invalidateTreeFastCache()
	local xmlText = arg
	local includeGroupWitness = true
	local witnessGroupIndices = nil
	if type(arg) == "string" and arg:match("^%s*{") then
		local decoded = dkjson.decode(arg)
		if type(decoded) == "table" and type(decoded.xml) == "string" then
			xmlText = decoded.xml
			includeGroupWitness = (decoded.includeGroupWitness ~= false)
			if type(decoded.witnessGroupIndices) == "table" then
				witnessGroupIndices = decoded.witnessGroupIndices
			end
		end
	end
	-- Pre-parse expected equipped slots and passive nodes from raw XML before import so dropped items/nodes are witnessed!
	local expectedSlots = {}
	local expectedNodes = {}
	local expectedNodeWs = {}
	if type(xmlText) == "string" then
		local itemSetBlock = string.match(xmlText, "<ItemSet[^>]->(.-)</ItemSet>") or xmlText
		for tag in string.gmatch(itemSetBlock, "<Slot[^>]-/>") do
			local sname = string.match(tag, 'name="([^"]+)"')
			local iid = tonumber(string.match(tag, 'itemId="(%d+)"') or "0") or 0
			if sname and iid > 0 and not string.match(sname, "^Jewel ") then
				sname = sname:gsub("&apos;", "'"):gsub("&quot;", '"'):gsub("&amp;", "&")
				expectedSlots[sname] = iid
			end
		end
		local activeSpecIdx = tonumber(string.match(xmlText, '<Tree[^>]-%sactiveSpec="(%d+)"') or "1") or 1
		local specBlock = nil
		local specCount = 0
		for spOpen, spInner in string.gmatch(xmlText, "(<Spec[^>]->)(.-)</Spec>") do
			specCount = specCount + 1
			if specCount == activeSpecIdx or specBlock == nil then
				specBlock = spOpen .. spInner
			end
		end
		local nodesAttr = string.match(specBlock or xmlText, '<Spec[^>]-%snodes="([^"]*)"')
		if nodesAttr then
			for nidStr in string.gmatch(nodesAttr, "(%d+)") do
				local nid = tonumber(nidStr)
				if nid then
					expectedNodes[nid] = true
				end
			end
		end
		for ws = 1, 3 do
			for wsTag in string.gmatch(specBlock or xmlText, "<WeaponSet" .. tostring(ws) .. "[^>]-/>") do
				local wsNodes = string.match(wsTag, 'nodes="([^"]*)"')
				if wsNodes then
					for nidStr in string.gmatch(wsNodes, "(%d+)") do
						local nid = tonumber(nidStr)
						if nid then
							expectedNodes[nid] = true
							expectedNodeWs[nid] = ws
						end
					end
				end
			end
		end
	end
	local ok, err = pcall(function()
		if GlobalCache and GlobalCache.cachedData then
			wipeGlobalCache()
		end
		if _skipScreenWork then
			-- Defer all intermediate BuildAllDependsAndPaths and skip Build:Init's first BuildOutput
			-- so allocateQuestPassivesOfOldFile() runs BEFORE a single BuildAllDependsAndPaths + single MAIN pass!
			local calcsCls = common.classes.CalcsTab
			local origBuildOutput = calcsCls.BuildOutput
			local origCalcsDraw = calcsCls.Draw
			local origGetMisc = calcsCls.GetMiscCalculator
			local origRefresh = build and build.RefreshStatList
			local origRefreshSkills = build and build.RefreshSkillSelectControls
			calcsCls.BuildOutput = function() end
			calcsCls.Draw = function() end
			calcsCls.GetMiscCalculator = function() end
			if origRefresh then build.RefreshStatList = function() end end
			if origRefreshSkills then build.RefreshSkillSelectControls = function() end end
			_deferDependsDepth = _deferDependsDepth + 1
			local openOk, openErr = pcall(openBuildXML, xmlText, "Audited Build")
			_deferDependsDepth = _deferDependsDepth - 1
			calcsCls.BuildOutput = origBuildOutput
			calcsCls.Draw = origCalcsDraw
			calcsCls.GetMiscCalculator = origGetMisc
			if origRefresh then build.RefreshStatList = origRefresh end
			if origRefreshSkills then build.RefreshSkillSelectControls = origRefreshSkills end
			if not openOk then error(openErr, 0) end

			-- Run quest passives BEFORE the single BuildAllDependsAndPaths + single BuildOutput!
			local questChanged = allocateQuestPassivesOfOldFile()
			dropUnearnedDefaults()
			build.configTab:BuildModList()
			if not questChanged and build.spec and build.spec._engineDependsDirty then
				build.spec:BuildAllDependsAndPaths()
			end
			wipeGlobalCache()
			build.buildFlag = false
			probeMainWithCharms()
			deferMiscCalculator()
		else
			openBuildXML(xmlText, "Audited Build")
			local questChanged = allocateQuestPassivesOfOldFile()
			dropUnearnedDefaults()
			build.configTab:BuildModList()
			local needCalc = true
			if needCalc then
				build.buildFlag = true
				local revision = build.outputRevision
				runCallback("OnFrame")
				if not revision or build.outputRevision == revision or build.buildFlag then
					build.calcsTab:BuildOutput()
				end
			end
		end
	end)
	if not ok then
		return dkjson.encode({ ok = false, error = "XML inspect failed: " .. tostring(err) })
	end
	local res = collectBuildMetrics(false, nil)
	if includeGroupWitness then
		res.groupWitnesses = collectGroupWitnesses(witnessGroupIndices)
	else
		res.groupWitnesses = {}
	end

	local droppedSlots = {}
	for sname, _ in pairs(expectedSlots) do
		local sock = build.itemsTab and build.itemsTab.slots and build.itemsTab.slots[sname]
		local curId = sock and sock.selItemId or 0
		if not (curId and curId > 0 and build.itemsTab.items and build.itemsTab.items[curId]) then
			table.insert(droppedSlots, sname)
		end
	end
	table.sort(droppedSlots)

	local droppedNodes = {}
	local weaponSetDriftNodes = {}
	local allocMap = (build.spec and build.spec.allocNodes) or {}
	for nid, _ in pairs(expectedNodes) do
		local tNode = build.spec and build.spec.tree and build.spec.tree.nodes and build.spec.tree.nodes[nid]
		local isStart = tNode and (tNode.type == "ClassStart" or tNode.type == "AscendClassStart")
		if not isStart then
			local alloc = allocMap[nid]
			if alloc == nil then
				table.insert(droppedNodes, nid)
			else
				local gotWs = tonumber(alloc.allocMode) or 0
				local wantWs = expectedNodeWs[nid] or 0
				if gotWs ~= wantWs then
					table.insert(weaponSetDriftNodes, nid)
				end
			end
		end
	end
	table.sort(droppedNodes)
	table.sort(weaponSetDriftNodes)

	-- Extract slots, items (rarity, runes, catalysts, anoints), skills (links, counts), keystones, and config inputs
	local slotsOut = {}
	if build.itemsTab and build.itemsTab.slots then
		for sname, sock in pairs(build.itemsTab.slots) do
			local iid = sock.selItemId
			if iid and iid > 0 and build.itemsTab.items[iid] then
				local it = build.itemsTab.items[iid]
				table.insert(slotsOut, {
					slot = sname,
					name = it.name or "",
					base = it.baseName or "",
					type = it.type or "",
					rarity = it.rarity or "",
					hasRunes = (it.runeModLines and #it.runeModLines > 0) or false,
					catalyst = it.catalyst or 0,
					catalystQuality = it.catalystQuality or 0,
					hasAnoint = (it.raw and it.raw:find("Allocates ") ~= nil) or false,
				})
			end
		end
	end

	local groupsOut = {}
	if build.skillsTab and build.skillsTab.socketGroupList then
		for _, grp in ipairs(build.skillsTab.socketGroupList) do
			if grp.enabled ~= false then
				local gs = {}
				for _, g in ipairs(grp.gemList or {}) do
					if g.enabled ~= false then
						table.insert(gs, {
							name = g.nameSpec or (g.gemData and g.gemData.name) or "",
							level = g.level or 20,
							quality = g.quality or 0,
							count = g.count or 1,
							isSupport = (g.gemData and g.gemData.grantedEffect and g.gemData.grantedEffect.support == true) or false,
						})
					end
				end
				table.insert(groupsOut, {
					label = grp.label or "",
					includeInFullDPS = grp.includeInFullDPS == true,
					skillPart = grp.skillPart,
					skillStageCount = grp.skillStageCount,
					gems = gs,
				})
			end
		end
	end

	local keystonesOut = {}
	local allocatedVariants = {}
	local allocatedChoices = {}
	local jewelSocketsUsed = 0
	if build.spec and build.spec.allocNodes then
		for nid, node in pairs(build.spec.allocNodes) do
			if node.isMultipleChoiceOption then
				for _, parent in ipairs(node.linked or {}) do
					if parent.isMultipleChoice and allocMap[parent.id] then
						allocatedChoices[tostring(parent.id)] = nid
					end
				end
			end
			local override = build.spec.hashOverrides and build.spec.hashOverrides[nid]
			if override and override.variantEffectId then
				allocatedVariants[tostring(nid)] = override.variantEffectId
			end
			if node.type == "Keystone" then
				table.insert(keystonesOut, node.dn or tostring(nid))
			elseif node.type == "Socket" then
				jewelSocketsUsed = jewelSocketsUsed + 1
			end
		end
	end

	local configOut = {}
	if build.configTab and build.configTab.input then
		for k, v in pairs(build.configTab.input) do
			if type(v) == "boolean" or type(v) == "number" or type(v) == "string" then
				configOut[tostring(k)] = v
			end
		end
	end

	local availSlots = {}
	if build.itemsTab and build.itemsTab.orderedSlots then
		for _, s in ipairs(build.itemsTab.orderedSlots) do
			if not s.slotName:match("Jewel Socket") and not s.slotName:match("^Jewel ") then
				table.insert(availSlots, s.slotName)
			end
		end
	end

	res.inspection = {
		equippedSlots = slotsOut,
		availableBaseSlots = availSlots,
		socketGroups = groupsOut,
		keystones = keystonesOut,
		allocatedVariants = allocatedVariants,
		allocatedChoices = allocatedChoices,
		jewelSocketsAllocated = jewelSocketsUsed,
		configInputs = configOut,
		droppedSlots = droppedSlots,
		droppedNodes = droppedNodes,
		weaponSetDriftNodes = weaponSetDriftNodes,
		disabledItemSlots = (res.stats and res.stats.disabledItemSlots) or {},
	}
	return dkjson.encode(res)
end

-- Fast marginal valuation of main-tree passive nodes using PoB2's native incremental GetMiscCalculator()
-- Deduplicates identical modKeys so ~2,500 passive nodes evaluate in ~150-350ms total!
function ENGINE_SCORE_NODES(jsonParams)
	if not _initialized then
		ENGINE_INIT()
	end
	local params = {}
	if jsonParams and jsonParams ~= "" then
		local decoded = dkjson.decode(jsonParams)
		if type(decoded) == "table" then
			params = decoded
		end
	end
	local t0 = os.clock()
	local outScores = {}
	local uniqueCalls = 0
	local scoredCount = 0
	local baseDpsVal = 0
	local baseEhpVal = 0
	local ok, err = pcall(function()
		local useFast = (params.fast ~= false)
		local calcsMod = build.calcsTab and build.calcsTab.calcs
		local useFastDirect = _skipScreenWork and useFast and calcsMod and calcsMod.initEnv and calcsMod.perform and calcsMod.calcFullDPS and calcsMod.buildModListForNodeList and calcsMod.buildModListForNode
		local calcFunc, calcBase = nil, nil
		if not useFastDirect then
			if not build.calcsTab or not build.calcsTab.miscCalculator then
				build.calcsTab:BuildOutput()
			end
			calcFunc, calcBase = build.calcsTab:GetMiscCalculator()
			if not calcFunc or not calcBase then
				error("miscCalculator unavailable")
			end
		elseif not (build.calcsTab and build.calcsTab.mainOutput) then
			build.calcsTab:BuildOutput()
		end
		local mainOut = (build.calcsTab and build.calcsTab.mainOutput) or calcBase or {}
		local useFullDps = params.useFullDps
		if useFullDps == nil then
			-- Enable calcFullDPS() when multiple socket groups contribute OR when a single group has count > 1 (e.g. 9x Summon Spectre / 3x Totems)!
			local fullCnt = 0
			local hasMultiCount = false
			if build.skillsTab and build.skillsTab.socketGroupList then
				for _, grp in ipairs(build.skillsTab.socketGroupList) do
					if grp.enabled ~= false and grp.includeInFullDPS == true then
						fullCnt = fullCnt + 1
						if grp.gemList then
							for _, gm in ipairs(grp.gemList) do
								if gm.enabled ~= false and (tonumber(gm.count) or 1) > 1 then
									hasMultiCount = true
								end
							end
						end
					end
				end
			end
			local singlePeak = math.max(
				safeNum(mainOut.CombinedDPS),
				safeNum(mainOut.TotalDPS) + safeNum(mainOut.TotalDot),
				(mainOut.Minion and safeNum(mainOut.Minion.CombinedDPS)) or 0
			)
			if safeNum(mainOut.FullDPS) > singlePeak * 1.01 then
				hasMultiCount = true
			end
			useFullDps = (fullCnt > 1 or hasMultiCount) and (safeNum(mainOut.FullDPS) > 0)
		end
		local includeAllocated = (params.includeAllocated ~= false)
		local includeKeystones = (params.includeKeystones == true)
		local nodeFastOpts = useFast and { requirementsItems = true, requirementsGems = true, skills = true } or nil
		local nodeFastNoEhpOpts = useFast and { requirementsItems = true, requirementsGems = true, skills = true, skipEHP = true } or nil
		local modFastOpts = useFast and { nodeAlloc = true, requirementsGems = true, skills = true } or nil

		local function isPureOffenseNode(node)
			if not node or not node.sd then return false end
			for _, line in ipairs(node.sd) do
				local low = string.lower(tostring(line))
				if low:find("life", 1, true)
					or low:find("energy shield", 1, true)
					or low:find("evasion", 1, true)
					or low:find("armour", 1, true)
					or low:find("block", 1, true)
					or low:find("deflect", 1, true)
					or low:find("resist", 1, true)
					or low:find("damage taken", 1, true)
					or low:find("recoup", 1, true)
					or low:find("strength", 1, true)
					or low:find("dexterity", 1, true)
					or low:find("intelligence", 1, true)
					or low:find("attribute", 1, true)
					or low:find("mana", 1, true)
					or low:find("spirit", 1, true)
					or low:find("ward", 1, true)
					or low:find("physical damage reduction", 1, true)
				then
					return false
				end
			end
			return true
		end

		local function extractMetrics(o)
			if not o then return 1, 1, 1, 1, 0, 0 end
			local tD, tDot, comb, full = resolveChannelAdjustedDps(o)
			local tot = tD + tDot
			local minComb = (o.Minion and safeNum(o.Minion.CombinedDPS)) or 0
			local dps = math.max(comb, tot, full, minComb)
			local ehp = safeNum(o.TotalEHP)
			local pMax = safeMaxHit(o.PhysicalMaximumHitTaken)
			local eMax = math.min(
				safeMaxHit(o.FireMaximumHitTaken),
				safeMaxHit(o.ColdMaximumHitTaken),
				safeMaxHit(o.LightningMaximumHitTaken)
			)
			local sp = safeNum(o.Spirit)
			local mr = safeNum(o.ManaRegenRecovery)
			if mr == 0 then mr = safeNum(o.ManaRegen) end
			return math.max(1, dps), math.max(1, ehp), math.max(1, pMax), math.max(1, eMax), sp, mr
		end

		-- Fast Wave-2 node probe evaluator: avoids Calcs.lua:127's calcFullDPS(..., { env = nil }) rebuild
		-- AND caches the unchanged base allocated nodes' ModList for safe added nodes (0.00e+00 drift!).
		local nodeFastEnv, nCP, nCE, nCM = nil, nil, nil, nil
		local fullFallbackEnv = nil
		local nodeSkillPool = nil
		local baseNodesWithK, baseNodesNoK = nil, nil
		local baseSmallPassiveInc = 0
		local radiusNodeSet = nil
		local origBuildModList = nil
		local activeDeltaNode = nil
		local activeDeltaModList = nil
		local perEvalWithK = nil
		local perEvalNoK = nil
		local reusableDeltaList = nil
		local deltaNodeSafeCache = nil

		local function isSafeDeltaAddNode(node)
			if not node or node.type == "Keystone" or node.type == "Socket" or node.containJewelSocket
				or (node.allocMode or 0) ~= 0 or (radiusNodeSet and radiusNodeSet[node.id]) then
				return false
			end
			if deltaNodeSafeCache[node.id] ~= nil then
				return deltaNodeSafeCache[node.id]
			end
			local iD, sD = classifyTreeNodeCoupling(node)
			local safe = (not iD) and (not sD)
			deltaNodeSafeCache[node.id] = safe
			return safe
		end

		local function evalNodeDirect(override, skipEhp, deltaAddNode)
			local acc = override and (skipEhp and nodeFastNoEhpOpts or nodeFastOpts) or nodeFastOpts
			activeDeltaNode = nil
			activeDeltaModList = nil
			perEvalWithK = nil
			perEvalNoK = nil
			if deltaAddNode and isSafeDeltaAddNode(deltaAddNode) then
				activeDeltaNode = deltaAddNode
				local oneNodeMods = calcsMod.buildModListForNode(nodeFastEnv, deltaAddNode, nil, baseSmallPassiveInc, false)
				-- Copy baseNodesNoK pointers into reusableDeltaList + append the single node's 1-3 mods
				local nBase = #baseNodesNoK
				local dst = reusableDeltaList
				for i = 1, nBase do
					dst[i] = baseNodesNoK[i]
				end
				for i = #dst, nBase + 1, -1 do
					dst[i] = nil
				end
				for i = 1, #oneNodeMods do
					dst[nBase + i] = oneNodeMods[i]
				end
				activeDeltaModList = dst
			end
			nodeFastEnv = calcsMod.initEnv(build, "CALCULATOR", override or {}, {
				cachedPlayerDB = nCP,
				cachedEnemyDB = nCE,
				cachedMinionDB = nCM,
				env = nodeFastEnv,
				accelerate = acc,
			})
			nodeFastEnv.override = override
			nodeFastEnv.triggerSourceCache = {}
			nodeFastEnv._engineSkillPool = nodeSkillPool
			calcsMod.perform(nodeFastEnv, skipEhp)
			local out = nodeFastEnv.player.output
			if useFullDps then
				local fullDPS = computeFastFullDPS(calcsMod, build, nodeFastEnv, nCP, nCE, nCM, override or {}, nodeFastEnv)
				if not fullDPS then
					activeDeltaNode = nil
					activeDeltaModList = nil
					perEvalWithK = nil
					perEvalNoK = nil
					if not fullFallbackEnv then
						fullFallbackEnv = calcsMod.initEnv(build, "CALCULATOR", override or {}, {
							cachedPlayerDB = nCP,
							cachedEnemyDB = nCE,
							cachedMinionDB = nCM,
						})
					end
					fullDPS = calcsMod.calcFullDPS(build, "CALCULATOR", override or {}, {
						cachedPlayerDB = nCP,
						cachedEnemyDB = nCE,
						cachedMinionDB = nCM,
						env = fullFallbackEnv,
						accelerate = nodeFastOpts,
						triggerSourceCache = nodeFastEnv.triggerSourceCache,
					})
				end
				out.SkillDPS = fullDPS.skills
				out.FullDPS = fullDPS.combinedDPS
				out.FullDotDPS = fullDPS.TotalDotDPS
				out.MinionManaPaidPerSecond = fullDPS.minionManaPaidPerSecond
			end
			activeDeltaNode = nil
			activeDeltaModList = nil
			perEvalWithK = nil
			perEvalNoK = nil
			return out
		end

		if useFastDirect then
			local mainEnv = build.calcsTab and build.calcsTab.mainEnv
			local cachedDBs = mainEnv and mainEnv._engineCachedDBs
			local seedSpec = cachedDBs and {
				cachedPlayerDB = cachedDBs[1],
				cachedEnemyDB = cachedDBs[2],
				cachedMinionDB = cachedDBs[3],
			} or nil
			nodeFastEnv, nCP, nCE, nCM = calcsMod.initEnv(build, "CALCULATOR", {}, seedSpec)
			nCP = nCP or (cachedDBs and cachedDBs[1])
			nCE = nCE or (cachedDBs and cachedDBs[2])
			nCM = nCM or (cachedDBs and cachedDBs[3])
			nodeSkillPool = { cP = nCP, cE = nCE, cM = nCM, accel = nodeFastOpts, envs = {} }
			radiusNodeSet = {}
			for _, rad in ipairs(nodeFastEnv.radiusJewelList or {}) do
				for nid in pairs(rad.nodes or {}) do
					radiusNodeSet[nid] = true
				end
			end
			baseSmallPassiveInc = 0
			for _, nd in pairs(nodeFastEnv.allocNodes or {}) do
				baseSmallPassiveInc = baseSmallPassiveInc + nd.modList:Sum("INC", nil, "SmallPassiveSkillEffect")
			end
			baseNodesWithK = calcsMod.buildModListForNodeList(nodeFastEnv, nodeFastEnv.allocNodes, true, true)
			baseNodesNoK = calcsMod.buildModListForNodeList(nodeFastEnv, nodeFastEnv.allocNodes, true, false)
			reusableDeltaList = new("ModList"):ModList()
			deltaNodeSafeCache = {}
			origBuildModList = calcsMod.buildModListForNodeList
			calcsMod.buildModListForNodeList = function(envArg, nodeListArg, finishJewels, includeKeystoneMods)
				if envArg and envArg.mode == "CALCULATOR" and nodeListArg == envArg.allocNodes and finishJewels and envArg.weaponSet == nodeFastEnv.weaponSet then
					if activeDeltaNode then
						if includeKeystoneMods then
							return baseNodesWithK
						else
							return activeDeltaModList
						end
					else
						if includeKeystoneMods then
							if perEvalWithK then return perEvalWithK end
							perEvalWithK = origBuildModList(envArg, nodeListArg, finishJewels, true)
							return perEvalWithK
						else
							if perEvalNoK then return perEvalNoK end
							perEvalNoK = origBuildModList(envArg, nodeListArg, finishJewels, false)
							return perEvalNoK
						end
					end
				end
				return origBuildModList(envArg, nodeListArg, finishJewels, includeKeystoneMods)
			end
		end

		local okNodes, errNodes = pcall(function()
		-- Evaluate baseline through the exact same fast evaluator so baseline & node perturbations are 100% apples-to-apples!
		local baseEvalOut
		if useFastDirect then
			-- nodeFastEnv was just initialized for override={}; run perform + FullDPS on baseline
			nodeFastEnv.override = {}
			nodeFastEnv.triggerSourceCache = {}
			nodeFastEnv._engineSkillPool = nodeSkillPool
			perEvalWithK, perEvalNoK = baseNodesWithK, baseNodesNoK
			calcsMod.perform(nodeFastEnv, false)
			baseEvalOut = nodeFastEnv.player.output
			if useFullDps then
				local fullDPS = computeFastFullDPS(calcsMod, build, nodeFastEnv, nCP, nCE, nCM, {}, nodeFastEnv)
				if not fullDPS then
					fullDPS = calcsMod.calcFullDPS(build, "CALCULATOR", {}, {
						cachedPlayerDB = nCP,
						cachedEnemyDB = nCE,
						cachedMinionDB = nCM,
						env = nil,
						triggerSourceCache = nodeFastEnv.triggerSourceCache,
					})
				end
				baseEvalOut.SkillDPS = fullDPS.skills
				baseEvalOut.FullDPS = fullDPS.combinedDPS
				baseEvalOut.FullDotDPS = fullDPS.TotalDotDPS
				baseEvalOut.MinionManaPaidPerSecond = fullDPS.minionManaPaidPerSecond
			end
			perEvalWithK, perEvalNoK = nil, nil
		else
			baseEvalOut = calcFunc({}, useFullDps, nodeFastOpts) or calcBase
		end
		local bDps, bEhp, bPMax, bEMax, bSp, bMr = extractMetrics(baseEvalOut)
		baseDpsVal = bDps
		baseEhpVal = bEhp

		local function round5(x)
			if x ~= x or x == math.huge or x == -math.huge then return 0 end
			return math.floor(x * 100000 + 0.5) / 100000
		end

		local function diffVec(mWith, mWithout)
			return {
				round5(math.log(mWith[1] / mWithout[1])),
				round5(math.log(mWith[2] / mWithout[2])),
				round5(math.log(mWith[3] / mWithout[3])),
				round5(math.log(mWith[4] / mWithout[4])),
				round5(mWith[5] - mWithout[5]),
				round5(mWith[6] - mWithout[6]),
			}
		end

		local baseM = { bDps, bEhp, bPMax, bEMax, bSp, bMr }
		local addCache = {}
		local remCache = {}

		-- Helper: evaluate appending mod line(s) onto an equipped accessory slot via PoB2's native repSlotName/repItem
		local probeSlotName = nil
		local probeOrigItem = nil
		local probeBaseRaw = nil
		if build.itemsTab and build.itemsTab.slots then
			for _, sn in ipairs({ "Ring 1", "Ring 2", "Amulet", "Belt" }) do
				local sock = build.itemsTab.slots[sn]
				local iid = sock and sock.selItemId
				if iid and iid > 0 and build.itemsTab.items[iid] and build.itemsTab.items[iid].raw then
					probeSlotName = sn
					probeOrigItem = build.itemsTab.items[iid]
					probeBaseRaw = probeOrigItem.raw
					break
				end
			end
		end

		-- Optional live jewel socket marginal value (single eval for all Jewel Sockets!)
		local socketVec = nil
		if probeSlotName and probeOrigItem and probeBaseRaw and type(params.jewelRaw) == "string" and params.jewelRaw ~= "" and new then
			local jMods = {}
			local seenImp = false
			for ln in params.jewelRaw:gmatch("[^\r\n]+") do
				if seenImp then
					table.insert(jMods, ln)
				elseif ln:match("^Implicits:") then
					seenImp = true
				end
			end
			if #jMods > 0 then
				if not calcFunc then
					if not build.calcsTab or not build.calcsTab.miscCalculator then
						build.calcsTab:BuildOutput()
					end
					calcFunc, calcBase = build.calcsTab:GetMiscCalculator()
				end
				local okJ, jOut = pcall(function()
					local augItem = new("Item"):Item(probeBaseRaw .. "\n" .. table.concat(jMods, "\n"))
					if augItem and augItem.baseName then
						return calcFunc({ repSlotName = probeSlotName, repItem = augItem }, useFullDps, modFastOpts)
					end
					return nil
				end)
				-- Restore probeOrigItem immediately because PoB2's miscCalculator keeps repSlotName's item in its shared env!
				pcall(function()
					calcFunc({ repSlotName = probeSlotName, repItem = probeOrigItem }, useFullDps, modFastOpts)
				end)
				if okJ and jOut then
					uniqueCalls = uniqueCalls + 1
					local jm = { extractMetrics(jOut) }
					socketVec = diffVec(jm, baseM)
				end
			end
		end

		local targetList = nil
		if type(params.nodeIds) == "table" and #params.nodeIds > 0 then
			targetList = {}
			for _, rawId in ipairs(params.nodeIds) do
				local nid = tonumber(rawId)
				if nid and build.spec.nodes[nid] then
					table.insert(targetList, build.spec.nodes[nid])
				end
			end
		else
			targetList = {}
			for _, node in pairs(build.spec.nodes) do
				if node and not node.ascendancyName and not node.isOnlyImage and node.type ~= "ClassStart" and node.type ~= "AscendClassStart" and node.type ~= "Mastery" and isSpecNodeUnlocked(build.spec, node) then
					if includeKeystones or node.type ~= "Keystone" then
						table.insert(targetList, node)
					end
				end
			end
		end

		for _, node in ipairs(targetList) do
			local nid = node.id
			if node.type == "Socket" and socketVec then
				outScores[tostring(nid)] = socketVec
				scoredCount = scoredCount + 1
			elseif node.modKey and node.modKey ~= "" then
				local mk = tostring(node.modKey)
				if node.alloc then
					if includeAllocated then
						local vec = remCache[mk]
						if not vec then
							local pureOff = useFast and isPureOffenseNode(node)
							local o
							if useFastDirect then
								o = evalNodeDirect({ removeNodes = { [node] = true } }, pureOff, nil)
							else
								o = calcFunc({ removeNodes = { [node] = true } }, useFullDps, pureOff and nodeFastNoEhpOpts or nodeFastOpts)
							end
							uniqueCalls = uniqueCalls + 1
							local mWithout = { extractMetrics(o) }
							if pureOff then
								mWithout[2], mWithout[3], mWithout[4], mWithout[5], mWithout[6] = bEhp, bPMax, bEMax, bSp, bMr
							end
							vec = diffVec(baseM, mWithout)
							remCache[mk] = vec
						end
						outScores[tostring(nid)] = vec
						scoredCount = scoredCount + 1
					end
				else
					local vec = addCache[mk]
					if not vec then
						local pureOff = useFast and isPureOffenseNode(node)
						local o
						if useFastDirect then
							o = evalNodeDirect({ addNodes = { [node] = true } }, pureOff, node)
						else
							o = calcFunc({ addNodes = { [node] = true } }, useFullDps, pureOff and nodeFastNoEhpOpts or nodeFastOpts)
						end
						uniqueCalls = uniqueCalls + 1
						local mWith = { extractMetrics(o) }
						if pureOff then
							mWith[2], mWith[3], mWith[4], mWith[5], mWith[6] = bEhp, bPMax, bEMax, bSp, bMr
						end
						vec = diffVec(mWith, baseM)
						addCache[mk] = vec
					end
					outScores[tostring(nid)] = vec
					scoredCount = scoredCount + 1
				end
			end
		end
		end)
		if origBuildModList and calcsMod then
			calcsMod.buildModListForNodeList = origBuildModList
		end
		if not okNodes then
			error(errNodes, 0)
		end
	end)
	if not ok then
		return dkjson.encode({ ok = false, error = "Node scoring failed: " .. tostring(err) })
	end
	return dkjson.encode({
		ok = true,
		elapsedMs = math.floor((os.clock() - t0) * 1000 + 0.5),
		uniqueModKeys = uniqueCalls,
		scoredCount = scoredCount,
		baseDps = baseDpsVal,
		baseEhp = baseEhpVal,
		scores = outScores,
	})
end

-- Fast marginal valuation of candidate item mod lines via PoB2's native incremental GetMiscCalculator()
-- Evaluates 40 candidate rare affixes in ~160ms total!
function ENGINE_SCORE_MODS(jsonParams)
	if not _initialized then
		ENGINE_INIT()
	end
	local params = dkjson.decode(jsonParams or "{}") or {}
	local modLines = params.modLines or {}
	local t0 = os.clock()
	local outScores = {}
	local ok, err = pcall(function()
		if not build.calcsTab or not build.calcsTab.miscCalculator then
			build.calcsTab:BuildOutput()
		end
		local calcFunc, calcBase = build.calcsTab:GetMiscCalculator()
		if not calcFunc or not calcBase then
			error("miscCalculator unavailable")
		end
		local mainOut = (build.calcsTab and build.calcsTab.mainOutput) or calcBase or {}
		local useFullDps = params.useFullDps
		if useFullDps == nil then
			-- Enable calcFullDPS() when multiple socket groups contribute OR when a single group has count > 1 (e.g. 9x Summon Spectre / 3x Totems)!
			local fullCnt = 0
			local hasMultiCount = false
			if build.skillsTab and build.skillsTab.socketGroupList then
				for _, grp in ipairs(build.skillsTab.socketGroupList) do
					if grp.enabled ~= false and grp.includeInFullDPS == true then
						fullCnt = fullCnt + 1
						if grp.gemList then
							for _, gm in ipairs(grp.gemList) do
								if gm.enabled ~= false and (tonumber(gm.count) or 1) > 1 then
									hasMultiCount = true
								end
							end
						end
					end
				end
			end
			local singlePeak = math.max(
				safeNum(mainOut.CombinedDPS),
				safeNum(mainOut.TotalDPS) + safeNum(mainOut.TotalDot),
				(mainOut.Minion and safeNum(mainOut.Minion.CombinedDPS)) or 0
			)
			if safeNum(mainOut.FullDPS) > singlePeak * 1.01 then
				hasMultiCount = true
			end
			useFullDps = (fullCnt > 1 or hasMultiCount) and (safeNum(mainOut.FullDPS) > 0)
		end

		local function extractM(o)
			if not o then return 1, 1, 1, 1, 0, 0 end
			local tD, tDot, comb, full = resolveChannelAdjustedDps(o)
			local tot = tD + tDot
			local minComb = (o.Minion and safeNum(o.Minion.CombinedDPS)) or 0
			local dps = math.max(comb, tot, full, minComb)
			local ehp = safeNum(o.TotalEHP)
			local pMax = safeMaxHit(o.PhysicalMaximumHitTaken)
			local eMax = math.min(
				safeMaxHit(o.FireMaximumHitTaken),
				safeMaxHit(o.ColdMaximumHitTaken),
				safeMaxHit(o.LightningMaximumHitTaken)
			)
			local sp = safeNum(o.Spirit)
			local mr = safeNum(o.ManaRegenRecovery)
			if mr == 0 then mr = safeNum(o.ManaRegen) end
			return math.max(1, dps), math.max(1, ehp), math.max(1, pMax), math.max(1, eMax), sp, mr
		end

		local function round5(x)
			if x ~= x or x == math.huge or x == -math.huge then return 0 end
			return math.floor(x * 100000 + 0.5) / 100000
		end

		local probeSlotName = nil
		local probeBaseRaw = nil
		if build.itemsTab and build.itemsTab.slots then
			for _, sn in ipairs({ "Ring 1", "Ring 2", "Amulet", "Belt" }) do
				local sock = build.itemsTab.slots[sn]
				local iid = sock and sock.selItemId
				if iid and iid > 0 and build.itemsTab.items[iid] and build.itemsTab.items[iid].raw then
					probeSlotName = sn
					probeBaseRaw = build.itemsTab.items[iid].raw
					break
				end
			end
		end
		if not probeSlotName or not probeBaseRaw then
			error("No equipped accessory slot available for mod probing")
		end

		local modFastOpts = (params.fast ~= false) and { nodeAlloc = true, requirementsGems = true, skills = true } or nil
		local baseM = { extractM(calcFunc({}, useFullDps, modFastOpts) or calcBase) }
		for idx, line in ipairs(modLines) do
			if type(line) == "string" and line ~= "" and new then
				local rawItem = probeBaseRaw .. "\n" .. line
				local okI, mOut = pcall(function()
					local it = new("Item"):Item(rawItem)
					if it and it.baseName then
						return calcFunc({ repSlotName = probeSlotName, repItem = it }, useFullDps, modFastOpts)
					end
					return nil
				end)
				if okI and mOut then
					local mm = { extractM(mOut) }
					outScores[line] = {
						round5(math.log(mm[1] / baseM[1])),
						round5(math.log(mm[2] / baseM[2])),
						round5(math.log(mm[3] / baseM[3])),
						round5(math.log(mm[4] / baseM[4])),
						round5(mm[5] - baseM[5]),
						round5(mm[6] - baseM[6]),
					}
				end
			end
		end
	end)
	if not ok then
		return dkjson.encode({ ok = false, error = "Mod scoring failed: " .. tostring(err) })
	end
	return dkjson.encode({
		ok = true,
		elapsedMs = math.floor((os.clock() - t0) * 1000 + 0.5),
		scores = outScores,
	})
end

-- Export PoB2's exact precomputed spatial jewel radius maps for every Jewel Socket & Keystone
-- (0.00px exact match with PoB2 PassiveTree.lua — patch-agnostic across 0.5 and 1.0+!)
function ENGINE_GET_RADIUS_MAP()
	if not _initialized then
		ENGINE_INIT()
	end
	local socketsOut = {}
	local keystonesOut = {}
	local labelsOut = {}
	local ok, err = pcall(function()
		local tree = build.spec and build.spec.tree
		if not tree or not tree.nodes then
			error("Passive tree unavailable")
		end
		if data and data.jewelRadius then
			for idx, info in ipairs(data.jewelRadius) do
				labelsOut[tostring(idx)] = tostring(info.label or idx)
			end
		end
		for nid, node in pairs(tree.nodes) do
			if node and node.nodesInRadius and not node.ascendancyName then
				local byRad = {}
				local anyRad = false
				for rIdx, nMap in pairs(node.nodesInRadius) do
					local arr = {}
					for targetId, targetNode in pairs(nMap) do
						if targetNode and targetNode.type == "Notable" and not targetNode.ascendancyName then
							table.insert(arr, tonumber(targetId))
						end
					end
					if #arr > 0 then
						byRad[tostring(rIdx)] = arr
						anyRad = true
					end
				end
				if anyRad then
					if node.type == "Socket" then
						socketsOut[tostring(nid)] = byRad
					elseif node.type == "Keystone" then
						keystonesOut[tostring(node.dn or nid)] = { id = tonumber(nid), radii = byRad }
					end
				end
			end
		end
	end)
	if not ok then
		return dkjson.encode({ ok = false, error = "Radius map failed: " .. tostring(err) })
	end
	return dkjson.encode({
		ok = true,
		labels = labelsOut,
		sockets = socketsOut,
		keystones = keystonesOut,
	})
end

-- ============================================================================
-- Engine v2 Fast In-Lua Batch Probes:
--   1. ENGINE_PROBE_SKILL_PROFILE: sweeps statSet x skillPart and extracts exact
--      PoB2 damage-type shares, skillFlags, and crossbow reload dynamics.
--   2. ENGINE_SCORE_ITEMS: batch-evaluates weapon bases & all budget-legal uniques
--      in ~3-10ms/item inside a single Lua call, restoring build state afterward.
--   3. ENGINE_SCORE_SUPPORTS: batch-evaluates all legal support families on any
--      socket group (Main, Partner, or Utility Wrapper) in ~120ms total, including
--      earned debuff capability flags (Exposure, CritWeakness, Corrosion, Freeze).
-- ============================================================================

function ENGINE_PROBE_SKILL_PROFILE(jsonParams)
	if not _initialized then
		ENGINE_INIT()
	end
	invalidateTreeFastCache()
	local params = dkjson.decode(jsonParams or "{}") or {}
	local t0 = os.clock()
	local partsOut = {}
	local bestPart = nil
	local gemNameOut = ""
	local gemIdOut = ""

	local ok, err = pcall(function()
		if params.spec then
			local evalJson = ENGINE_EVAL_SPEC(dkjson.encode(params.spec))
			local evalRes = dkjson.decode(evalJson or "{}") or {}
			if not evalRes.ok then
				error(tostring(evalRes.error or "Spec setup failed"))
			end
		end
		local grpIdx = tonumber(params.socketGroupIndex) or tonumber(build.mainSocketGroup) or 1
		build.mainSocketGroup = grpIdx
		local grp = build.skillsTab and build.skillsTab.socketGroupList and build.skillsTab.socketGroupList[grpIdx]
		if not (grp and grp.gemList and grp.gemList[1]) then
			error("Target socket group unavailable for skill profile probe")
		end
		local gEntry = grp.gemList[1]
		local gd = gEntry.gemData
		gemNameOut = (gd and gd.name) or gEntry.nameSpec or ""
		gemIdOut = gEntry.gemId or (gd and gd.id) or ""

		local origMainAct = grp.mainActiveSkill
		local origMainActCalcs = grp.mainActiveSkillCalcs
		local origStatSet = gEntry.statSet
		local origStatSetCalcs = gEntry.statSetCalcs
		local origPart = grp.skillPart
		local origPartCalcs = grp.skillPartCalcs

		-- If bare screening character lacks attributes to wield the probe weapon/gem, temporarily satisfy requirements on Ring 1
		local restoreSlotName = nil
		local restoreItemId = nil
		local tempAttrItemId = nil
		if params.satisfyRequirements ~= false then
			build.buildFlag = true
			build.calcsTab:BuildOutput()
			local o0 = build.calcsTab.mainOutput or {}
			if (safeNum(o0.ReqStr) > safeNum(o0.Str)) or (safeNum(o0.ReqDex) > safeNum(o0.Dex)) or (safeNum(o0.ReqInt) > safeNum(o0.Int)) then
				if build.itemsTab and build.itemsTab.slots and new then
					for _, sn in ipairs({ "Ring 1", "Ring 2", "Belt", "Amulet" }) do
						local sock = build.itemsTab.slots[sn]
						local iid = sock and sock.selItemId
						if iid and iid > 0 and build.itemsTab.items[iid] and build.itemsTab.items[iid].raw then
							local okTmp, tmpIt = pcall(function()
								return new("Item"):Item(build.itemsTab.items[iid].raw .. "\n+350 to all Attributes")
							end)
							if okTmp and tmpIt and tmpIt.baseName then
								restoreSlotName = sn
								restoreItemId = iid
								build.itemsTab:AddItem(tmpIt, true)
								tempAttrItemId = tmpIt.id
								sock:SetSelItemId(tmpIt.id)
								if build.itemsTab.activeItemSet and build.itemsTab.activeItemSet[sn] then
									build.itemsTab.activeItemSet[sn].selItemId = tmpIt.id
								end
								build.itemsTab:PopulateSlots()
								break
							end
						end
					end
				end
			end
		end

		if build.skillsTab.ProcessSocketGroup then
			pcall(function() build.skillsTab:ProcessSocketGroup(grp) end)
		end
		build.buildFlag = true
		build.calcsTab:BuildOutput()

		local maxAct = (grp.displaySkillList and #grp.displaySkillList) or 1
		if maxAct < 1 then maxAct = 1 end

		local function isSuicidePart(pName)
			local low = string.lower(tostring(pName or ""))
			return (string.find(low, "instability", 1, true) ~= nil)
				or (string.find(low, "suicide", 1, true) ~= nil)
				or (string.find(low, "on death", 1, true) ~= nil)
		end

		for actIdx = 1, maxAct do
			grp.mainActiveSkill = actIdx
			grp.mainActiveSkillCalcs = actIdx
			gEntry.statSet = nil
			gEntry.statSetCalcs = nil
			grp.skillPart = 1
			grp.skillPartCalcs = 1
			if build.skillsTab.ProcessSocketGroup then
				pcall(function() build.skillsTab:ProcessSocketGroup(grp) end)
			end
			build.buildFlag = true
			build.calcsTab:BuildOutput()

			local actSkill = grp.displaySkillList and grp.displaySkillList[actIdx]
			local actGe = (actSkill and actSkill.activeEffect and actSkill.activeEffect.grantedEffect)
				or (gd and gd.grantedEffectId and data.skills and data.skills[gd.grantedEffectId])
			local actGeId = (actGe and actGe.id) or (gd and gd.grantedEffectId)
			local maxStatSets = (actGe and actGe.statSets and #actGe.statSets) or 1
			if maxStatSets < 1 then maxStatSets = 1 end

			for ssIdx = 1, maxStatSets do
				local ssLabel = ""
				if actGe and actGe.statSets and actGe.statSets[ssIdx] then
					ssLabel = tostring(actGe.statSets[ssIdx].label or "")
				end
				if maxStatSets > 1 and gd then
					local ssMap = {}
					if actGeId then
						ssMap[actGeId] = ssIdx
					end
					if gd.grantedEffectId and data.skills and data.skills[gd.grantedEffectId] then
						local ge1 = data.skills[gd.grantedEffectId]
						if ge1.statSets and #ge1.statSets >= ssIdx then
							ssMap[gd.grantedEffectId] = ssIdx
						end
					end
					if gd.additionalGrantedEffectId1 and data.skills and data.skills[gd.additionalGrantedEffectId1] then
						local ge2 = data.skills[gd.additionalGrantedEffectId1]
						if ge2.statSets and #ge2.statSets >= ssIdx then
							ssMap[gd.additionalGrantedEffectId1] = ssIdx
						end
					end
					gEntry.statSet = ssMap
					gEntry.statSetCalcs = ssMap
				end
				grp.skillPart = 1
				grp.skillPartCalcs = 1
				if build.skillsTab.ProcessSocketGroup then
					pcall(function() build.skillsTab:ProcessSocketGroup(grp) end)
				end
				build.buildFlag = true
				build.calcsTab:BuildOutput()

				local ms = build.calcsTab.mainEnv and build.calcsTab.mainEnv.player and build.calcsTab.mainEnv.player.mainSkill
				local partCount = (ms and ms.skillPartList and #ms.skillPartList) or 1
				if partCount < 1 then partCount = 1 end

				for pIdx = 1, partCount do
					if pIdx > 1 then
						grp.skillPart = pIdx
						grp.skillPartCalcs = pIdx
						if build.skillsTab.ProcessSocketGroup then
							pcall(function() build.skillsTab:ProcessSocketGroup(grp) end)
						end
						build.buildFlag = true
						build.calcsTab:BuildOutput()
					end
					local curMs = build.calcsTab.mainEnv and build.calcsTab.mainEnv.player and build.calcsTab.mainEnv.player.mainSkill
					local pName = (curMs and curMs.skillPartName) or (curMs and curMs.skillPartList and curMs.skillPartList[pIdx]) or ""
					local actName = (actGe and actGe.name) or ""
					local m = collectBuildMetrics(false, nil)
					local st = m.stats or {}
					local sumElem = st.physicalDPS + st.fireDPS + st.coldDPS + st.lightningDPS + st.chaosDPS
					local shares = {
						Physical = (sumElem > 0) and (st.physicalDPS / sumElem) or 0,
						Fire = (sumElem > 0) and (st.fireDPS / sumElem) or 0,
						Cold = (sumElem > 0) and (st.coldDPS / sumElem) or 0,
						Lightning = (sumElem > 0) and (st.lightningDPS / sumElem) or 0,
						Chaos = (sumElem > 0) and (st.chaosDPS / sumElem) or 0,
					}
					local rec = {
						mainActiveSkill = actIdx,
						activeSkillName = tostring(actName),
						statSet = ssIdx,
						statSetLabel = ssLabel,
						skillPart = pIdx,
						partName = tostring(pName),
						effectiveDPS = st.effectiveDPS,
						physicalDPS = st.physicalDPS,
						fireDPS = st.fireDPS,
						coldDPS = st.coldDPS,
						lightningDPS = st.lightningDPS,
						chaosDPS = st.chaosDPS,
						damageShares = shares,
						skillFlags = st.skillFlags,
						speed = st.speed,
						firingRate = st.firingRate,
						reloadTime = st.reloadTime,
						boltCount = st.boltCount,
						freezeBuildupAvg = st.freezeBuildupAvg,
						shockChance = st.shockChance,
						igniteChance = st.igniteChance,
						poisonChance = st.poisonChance,
						bleedChance = st.bleedChance,
					}
					table.insert(partsOut, rec)
					if not isSuicidePart(pName) and not isSuicidePart(ssLabel) and not isSuicidePart(actName) then
						if (not bestPart) or (rec.effectiveDPS > bestPart.effectiveDPS) then
							bestPart = rec
						end
					end
				end
			end
		end

		if restoreSlotName and restoreItemId and build.itemsTab and build.itemsTab.slots[restoreSlotName] then
			build.itemsTab.slots[restoreSlotName]:SetSelItemId(restoreItemId)
			if build.itemsTab.activeItemSet and build.itemsTab.activeItemSet[restoreSlotName] then
				build.itemsTab.activeItemSet[restoreSlotName].selItemId = restoreItemId
			end
			if tempAttrItemId and build.itemsTab.items then
				build.itemsTab.items[tempAttrItemId] = nil
			end
			build.itemsTab:PopulateSlots()
		end

		grp.mainActiveSkill = origMainAct
		grp.mainActiveSkillCalcs = origMainActCalcs
		gEntry.statSet = origStatSet
		gEntry.statSetCalcs = origStatSetCalcs
		grp.skillPart = origPart
		grp.skillPartCalcs = origPartCalcs
		if build.skillsTab.ProcessSocketGroup then
			pcall(function() build.skillsTab:ProcessSocketGroup(grp) end)
		end
		build.buildFlag = true
		build.calcsTab:BuildOutput()
	end)

	if not ok then
		return dkjson.encode({ ok = false, error = "Skill profile probe failed: " .. tostring(err) })
	end
	return dkjson.encode({
		ok = true,
		elapsedMs = math.floor((os.clock() - t0) * 1000 + 0.5),
		gemId = gemIdOut,
		gemName = gemNameOut,
		best = bestPart or partsOut[1],
		parts = partsOut,
	})
end

local function _itemNeedsFullBuildOutput(slotName, rawText, hasSecondSlot)
	if hasSecondSlot then
		return true
	end
	if slotName == "Weapon 1" or slotName == "Weapon 2" then
		return true
	end
	local low = string.lower(tostring(rawText or ""))
	if string.find(low, "grants skill:", 1, true)
		or string.find(low, "allocates ", 1, true)
		or string.find(low, "spirit", 1, true)
		or string.find(low, "penetrate", 1, true)
		or string.find(low, "inverted", 1, true)
		or string.find(low, "converted to", 1, true)
		or string.find(low, "chaos inoculation", 1, true)
		or string.find(low, "blood magic", 1, true)
		or string.find(low, "instead of", 1, true)
		or string.find(low, "treat ", 1, true)
		or string.find(low, "ring slot", 1, true)
		or string.find(low, "per ", 1, true)
	then
		return true
	end
	return false
end

local function _packItemEvalSummary(o)
	if not o then
		return nil
	end
	local tD, tDot, comb, full = resolveChannelAdjustedDps(o)
	local minComb = (o.Minion and safeNum(o.Minion.CombinedDPS)) or 0
	local dps = math.max(comb, tD + tDot, full, minComb)
	local fMax = safeMaxHit(o.FireMaximumHitTaken)
	local cMax = safeMaxHit(o.ColdMaximumHitTaken)
	local lMax = safeMaxHit(o.LightningMaximumHitTaken)
	local mr = safeNum(o.ManaRegenRecovery)
	if mr == 0 then mr = safeNum(o.ManaRegen) end
	local rStr, rDex, rInt = safeNum(o.ReqStr), safeNum(o.ReqDex), safeNum(o.ReqInt)
	local sStr, sDex, sInt = safeNum(o.Str), safeNum(o.Dex), safeNum(o.Int)
	local deficit = math.max(0, rStr - sStr) + math.max(0, rDex - sDex) + math.max(0, rInt - sInt)
	return {
		dps = dps,
		ehp = safeNum(o.TotalEHP),
		physMaxHit = safeMaxHit(o.PhysicalMaximumHitTaken),
		minEleMaxHit = math.min(fMax, cMax, lMax),
		chaosMaxHit = safeMaxHit(o.ChaosMaximumHitTaken),
		spirit = safeNum(o.Spirit),
		spiritUnreserved = safeNum(o.SpiritUnreserved),
		manaRegen = mr,
		fireRes = safeNum(o.FireResist),
		coldRes = safeNum(o.ColdResist),
		lightningRes = safeNum(o.LightningResist),
		chaosRes = safeNum(o.ChaosResist),
		str = sStr,
		dex = sDex,
		int = sInt,
		reqDeficit = deficit,
	}
end

function ENGINE_SCORE_ITEMS(jsonParams)
	if not _initialized then
		ENGINE_INIT()
	end
	invalidateTreeFastCache()
	local params = dkjson.decode(jsonParams or "{}") or {}
	local candidates = params.candidates or {}
	local t0 = os.clock()
	local resultsOut = {}
	local baseSummary = nil

	local ok, err = pcall(function()
		if not build.calcsTab or not build.calcsTab.miscCalculator then
			build.calcsTab:BuildOutput()
		end
		local calcFunc, calcBase = build.calcsTab:GetMiscCalculator()
		if not calcFunc or not calcBase then
			error("miscCalculator unavailable")
		end
		local mainOut = (build.calcsTab and build.calcsTab.mainOutput) or calcBase or {}
		baseSummary = _packItemEvalSummary(mainOut)

		local useFullDps = params.useFullDps
		if useFullDps == nil then
			local fullCnt = 0
			if build.skillsTab and build.skillsTab.socketGroupList then
				for _, grp in ipairs(build.skillsTab.socketGroupList) do
					if grp.enabled ~= false and grp.includeInFullDPS == true then
						fullCnt = fullCnt + 1
					end
				end
			end
			useFullDps = (fullCnt > 1) and (safeNum(mainOut.FullDPS) > 0)
		end
		local fastOpts = (params.fast ~= false) and { nodeAlloc = true, requirementsGems = true } or nil

		-- Snapshot all current slot item IDs and items table keys so temporary items are cleaned up
		local origSlotIds = {}
		if build.itemsTab and build.itemsTab.slots then
			for sname, sock in pairs(build.itemsTab.slots) do
				origSlotIds[sname] = sock.selItemId or 0
			end
		end

		local function setSlotTemp(sname, itemId)
			local sock = build.itemsTab and build.itemsTab.slots and build.itemsTab.slots[sname]
			if sock then
				sock:SetSelItemId(itemId or 0)
				if build.itemsTab.activeItemSet and build.itemsTab.activeItemSet[sname] then
					build.itemsTab.activeItemSet[sname].selItemId = itemId or 0
				end
			end
		end

		local dirtyFull = false
		local tempItemIds = {}

		-- Every switch from a full rebuild back to a quick comparison restores and prices the original gear again.
		-- Take the quick ones first, so that happens once. Each candidate is still compared with the same original.
		local ordered, slow = {}, {}
		for _, cand in ipairs(candidates) do
			local pair = cand.slot2 ~= nil and cand.raw2 ~= nil
			local full = params.forceFull == true or _itemNeedsFullBuildOutput(tostring(cand.slot or ""), tostring(cand.raw or ""), pair)
			table.insert(full and slow or ordered, { cand, full })
		end
		for _, row in ipairs(slow) do
			table.insert(ordered, row)
		end
		for _, row in ipairs(ordered) do
			local cand, needFull = row[1], row[2]
			local cid = tostring(cand.id or "")
			local slot1 = tostring(cand.slot or "")
			local raw1 = tostring(cand.raw or "")
			local slot2 = cand.slot2 and tostring(cand.slot2) or nil
			local raw2 = cand.raw2 and tostring(cand.raw2) or nil
			if cid ~= "" and slot1 ~= "" and raw1 ~= "" and new then
				local okIt, it1 = pcall(function() return new("Item"):Item(raw1) end)
				if okIt and it1 and it1.baseName then
					if not needFull then
						if dirtyFull then
							for sname, oid in pairs(origSlotIds) do
								setSlotTemp(sname, oid)
							end
							build.itemsTab:PopulateSlots()
							build.buildFlag = true
							build.calcsTab:BuildOutput()
							calcFunc, calcBase = build.calcsTab:GetMiscCalculator()
							dirtyFull = false
						end
						local okC, mOut = pcall(function()
							return calcFunc({ repSlotName = slot1, repItem = it1 }, useFullDps, fastOpts)
						end)
						if okC and mOut then
							resultsOut[cid] = _packItemEvalSummary(mOut)
						end
					else
						build.itemsTab:AddItem(it1, true)
						table.insert(tempItemIds, it1.id)
						setSlotTemp(slot1, it1.id)
						if slot2 and slot2 ~= "" then
							if raw2 == "__EMPTY__" then
								setSlotTemp(slot2, 0)
							elseif raw2 and raw2 ~= "" then
								local okIt2, it2 = pcall(function() return new("Item"):Item(raw2) end)
								if okIt2 and it2 and it2.baseName then
									build.itemsTab:AddItem(it2, true)
									table.insert(tempItemIds, it2.id)
									setSlotTemp(slot2, it2.id)
								end
							end
						end
						build.itemsTab:PopulateSlots()
						build.buildFlag = true
						local okB = pcall(probeCandidateOutput)
						if okB and build.calcsTab.mainOutput then
							resultsOut[cid] = _packItemEvalSummary(build.calcsTab.mainOutput)
						end
						setSlotTemp(slot1, origSlotIds[slot1] or 0)
						if slot2 and slot2 ~= "" then
							setSlotTemp(slot2, origSlotIds[slot2] or 0)
						end
						dirtyFull = true
					end
				end
			end
		end

		-- Restore exact equipped slots & prune temporary items
		for sname, oid in pairs(origSlotIds) do
			setSlotTemp(sname, oid)
		end
		for _, tid in ipairs(tempItemIds) do
			if build.itemsTab and build.itemsTab.items then
				build.itemsTab.items[tid] = nil
			end
		end
		if dirtyFull then
			build.itemsTab:PopulateSlots()
			build.buildFlag = true
			build.calcsTab:BuildOutput()
		end
	end)

	if not ok then
		return dkjson.encode({ ok = false, error = "Item batch scoring failed: " .. tostring(err) })
	end
	return dkjson.encode({
		ok = true,
		elapsedMs = math.floor((os.clock() - t0) * 1000 + 0.5),
		baseline = baseSummary,
		scores = resultsOut,
	})
end

local _SUPPORT_CLASSIFY_CACHE = {}
local _SUPPORT_FULL_MODS = {
	ExtraSkill = true, Keystone = true, GemProperty = true, SocketProperty = true,
	GroupProperty = true, DisableSkill = true, BloodMagic = true, CostLifeInsteadOfMana = true,
	CanExplode = true, ExplodeMod = true,
}
local _SUPPORT_DEFENCE_MOD_PATTERNS = {
	"ward", "life", "mana", "energyshield", "armour", "evasion", "block", "deflect",
	"resist", "damagetaken", "damagereduction", "recoup", "guard", "aegis", "fortif",
	"endurance", "attribute", "spirit", "reserv", "blind", "enfeeble", "maim", "hinder",
	"suppress", "dodge", "avoid", "sacrifice", "takenfrom", "loyalty",
}
local _SUPPORT_GLOBAL_MOD_PATTERNS = {
	"reserv", "spirit", "aura", "curse", "wither", "exposure", "criticalweakness",
	"intimidate", "armourbreak", "enemy", "ward", "socket", "group", "gemlevel",
}
local _SUPPORT_DEFENCE_VERIFY_KEYS = {
	"Life", "LifeUnreserved", "Mana", "ManaUnreserved", "EnergyShield", "Ward",
	"Armour", "Evasion", "EvadeChance", "BlockChance", "SpellBlockChance",
	"DeflectChance", "DeflectEffect", "FireResist", "ColdResist", "LightningResist",
	"ChaosResist", "PhysicalDamageReduction", "Spirit", "SpiritUnreserved",
}

local function classifySupportGem(gid, gd)
	local cached = _SUPPORT_CLASSIFY_CACHE[gid]
	if cached then return cached end
	local ge = gd and gd.grantedEffect
	local needsFull = false
	local affectsDefence = false
	local affectsGlobal = false
	if not ge then
		needsFull, affectsDefence, affectsGlobal = true, true, true
	else
		-- Color == 4 (Ward / Runic supports like Scouring Flame), Thorns, preDamageFunc, extra active skills -> full pass!
		if ge.color == 4 or ge.grantsThornsDamage == true or ge.preDamageFunc ~= nil
			or gd.additionalGrantedEffectId1 ~= nil
			or (gd.additionalGrantedEffects and #gd.additionalGrantedEffects > 0)
		then
			needsFull, affectsDefence, affectsGlobal = true, true, true
		end
		if ge.hasGlobalEffect == true then
			affectsDefence, affectsGlobal = true, true
		end
		local function scanModName(nm)
			if type(nm) ~= "string" or nm == "" then return end
			if _SUPPORT_FULL_MODS[nm] then
				needsFull, affectsDefence, affectsGlobal = true, true, true
				return
			end
			if nm == "Str" or nm == "Dex" or nm == "Int" then
				affectsDefence = true
				return
			end
			local low = nm:lower()
			if not affectsDefence then
				for i = 1, #_SUPPORT_DEFENCE_MOD_PATTERNS do
					if low:find(_SUPPORT_DEFENCE_MOD_PATTERNS[i], 1, true) then
						affectsDefence = true
						break
					end
				end
			end
			if not affectsGlobal then
				for i = 1, #_SUPPORT_GLOBAL_MOD_PATTERNS do
					if low:find(_SUPPORT_GLOBAL_MOD_PATTERNS[i], 1, true) then
						affectsGlobal = true
						break
					end
				end
			end
		end
		local function scanMod(mod)
			if type(mod) ~= "table" then return end
			if type(mod.name) == "string" then
				scanModName(mod.name)
			end
			for i = 1, #mod do
				local tag = mod[i]
				if type(tag) == "table" then
					if tag.type == "GlobalEffect" then
						affectsDefence = true
						affectsGlobal = true
					elseif tag.actor == "enemy" then
						affectsGlobal = true
					end
				end
			end
		end
		local function scanStatMapEntry(entry)
			if type(entry) ~= "table" then return end
			for _, mod in ipairs(entry) do
				scanMod(mod)
			end
		end
		for _, lv in pairs(ge.levels or {}) do
			if type(lv) == "table" then
				if (lv.spiritReservationFlat and lv.spiritReservationFlat ~= 0)
					or (lv.spiritReservationPercent and lv.spiritReservationPercent ~= 0)
					or (lv.manaReservationFlat and lv.manaReservationFlat ~= 0)
					or (lv.manaReservationPercent and lv.manaReservationPercent ~= 0)
					or (lv.lifeReservationFlat and lv.lifeReservationFlat ~= 0)
					or (lv.lifeReservationPercent and lv.lifeReservationPercent ~= 0)
				then
					affectsDefence = true
					affectsGlobal = true
					break
				end
			end
		end
		local globalStatMap = data and data.skillStatMap
		for _, ss in ipairs(ge.statSets or {}) do
			for _, mod in ipairs(ss.baseMods or {}) do scanMod(mod) end
			for _, st in ipairs(ss.stats or {}) do
				local ent = (ss.statMap and ss.statMap[st]) or (globalStatMap and globalStatMap[st])
				if ent then scanStatMapEntry(ent) end
			end
			for _, cs in ipairs(ss.constantStats or {}) do
				if type(cs) == "table" and cs[1] then
					local ent = (ss.statMap and ss.statMap[cs[1]]) or (globalStatMap and globalStatMap[cs[1]])
					if ent then scanStatMapEntry(ent) end
				end
			end
			for _, entry in pairs(ss.statMap or {}) do
				scanStatMapEntry(entry)
			end
		end
	end
	local info = { needsFull = needsFull, affectsDefence = affectsDefence, affectsGlobal = affectsGlobal }
	_SUPPORT_CLASSIFY_CACHE[gid] = info
	return info
end

local _SUPPORT_ACCEL_OPTS = { nodeAlloc = true, requirementsItems = true, requirementsGems = true }

function ENGINE_SCORE_SUPPORTS(jsonParams)
	if not _initialized then
		ENGINE_INIT()
	end
	invalidateTreeFastCache()
	local params = dkjson.decode(jsonParams or "{}") or {}
	local grpIdx = tonumber(params.socketGroupIndex) or 1
	local candIds = params.candidateIds or {}
	local supLvl = tonumber(params.supportLevel) or 20
	local supQual = tonumber(params.supportQuality) or 0
	local t0 = os.clock()
	local resultsOut = {}
	local baseMetrics = nil

	local ok, err = pcall(function()
		local grp = build.skillsTab and build.skillsTab.socketGroupList and build.skillsTab.socketGroupList[grpIdx]
		if not (grp and grp.gemList and #grp.gemList > 0) then
			error("Socket group " .. tostring(grpIdx) .. " unavailable")
		end

		build.buildFlag = true
		buildMainOutputDeferred()
		baseMetrics = collectBuildMetrics(false, nil).stats

		-- Collect active effects in target socket group for PoB2 native legality gate
		local activeEffects = {}
		local existingIds = {}
		for _, geItem in ipairs(grp.gemList) do
			if geItem.gemId then
				existingIds[geItem.gemId] = true
			end
			local gd = geItem.gemData
			if gd and gd.grantedEffect and not gd.grantedEffect.support then
				table.insert(activeEffects, gd.grantedEffect)
				if gd.additionalGrantedEffectId1 and data.skills and data.skills[gd.additionalGrantedEffectId1] then
					table.insert(activeEffects, data.skills[gd.additionalGrantedEffectId1])
				end
				if gd.additionalGrantedEffectId2 and data.skills and data.skills[gd.additionalGrantedEffectId2] then
					table.insert(activeEffects, data.skills[gd.additionalGrantedEffectId2])
				end
			end
		end

		if #candIds == 0 then
			for kId, candGd in pairs(data.gems or {}) do
				if candGd and candGd.grantedEffect and candGd.grantedEffect.support then
					table.insert(candIds, kId)
				end
			end
		end

		local function packSupportScore(gid, gd, o, mdb)
			local function hf(fn)
				if not mdb then return false end
				local okF, v = pcall(mdb.Flag, mdb, nil, fn)
				return okF and (v == true) or false
			end
			local tD, tDot, comb, full = resolveChannelAdjustedDps(o)
			local minComb = (o.Minion and safeNum(o.Minion.CombinedDPS)) or 0
			local effDps = math.max(comb, tD + tDot, full, minComb)
			return {
				id = gid,
				name = gd.name,
				dps = effDps,
				fullDps = full,
				ehp = safeNum(o.TotalEHP),
				manaCost = safeNum(o.ManaCost),
				lifeCost = safeNum(o.LifeCost),
				manaPerSecondCost = safeNum(costPerSecond(o, "Mana")),
				lifePerSecondCost = safeNum(costPerSecond(o, "Life")),
				speed = safeNum(o.Speed),
				areaOfEffectMod = safeNum(o.AreaOfEffectMod),
				projectileCount = safeNum(o.ProjectileCount),
				projectileSpeedMod = safeNum(o.ProjectileSpeedMod or 1),
				skillDuration = safeNum(o.Duration),
				chainCount = safeNum(o.ChainMax),
				pierceCount = safeNum(o.PierceCount),
				forkCount = safeNum(o.ForkCountMax),
				spiritUnreserved = safeNum(o.SpiritUnreserved),
				freezeBuildupAvg = safeNum(o.FreezeBuildupAvg),
				shockChance = safeNum(o.ShockChance),
				igniteChance = safeNum(o.IgniteChancePerHit or o.IgniteChance),
				poisonChance = safeNum(o.PoisonChance),
				bleedChance = safeNum(o.BleedChance),
				canApplyFireExposure = hf("Condition:CanApplyFireExposure"),
				canApplyColdExposure = hf("Condition:CanApplyColdExposure"),
				canApplyLightningExposure = hf("Condition:CanApplyLightningExposure"),
				canApplyCriticalWeakness = hf("ApplyCriticalWeakness") or hf("Condition:ApplyCriticalWeakness"),
				canCorrode = hf("Condition:CanCorrode"),
				canArmourBreak = hf("Condition:CanArmourBreak"),
				minionArmourBreak = safeNum(o.Minion and o.Minion.ArmourBreakPerHit),
				minionRageOnHit = safeNum(o.Minion and o.Minion.RageOnHit),
				canParry = hf("CanParry"),
				armourBreakColdDamageTaken = hf("ArmourBreakColdDamageTaken"),
				armourBreakLightningDamageTaken = hf("ArmourBreakLightningDamageTaken"),
				canWither = hf("Condition:CanWither"),
				canBlind = hf("Condition:CanBlind"),
				canMaim = hf("Condition:CanMaim"),
				canImpale = (safeNum(o.ImpaleChance) > 0) or (safeNum(o.ImpaleDPS) > 0),
			}
		end

		-- Wave-2 accelerated support scoring: reuse frozen CalcSetup DBs + cached buildModListForNodeList
		-- + triggerSourceCache + fullDPSCache + skipEHP (with self-verifying defence comparison & full fallback).
		local calcsMod = build.calcsTab and build.calcsTab.calcs
		local baseMainEnv = build.calcsTab and build.calcsTab.mainEnv
		local baseOut = build.calcsTab and build.calcsTab.mainOutput or {}
		local useAccel = _skipScreenWork and calcsMod and calcsMod.initEnv and calcsMod.perform
			and calcsMod.calcFullDPS and calcsMod.buildModListForNodeList and baseMainEnv ~= nil
		-- Disable skipEHP globally on builds that redirect damage to spectres/companions (CalcPerform.lua:3823)
		local buildHasAllyRedirect = baseMainEnv and baseMainEnv.modDB
			and baseMainEnv.modDB:HasMod("BASE", nil, "TakenFromSpectresBeforeYou", "TakenFromCompanionBeforeYou", "TakenFromCompanionBeforeYouFromDeflected") or false
		local baseMainDisableReason = baseMainEnv and baseMainEnv.player and baseMainEnv.player.mainSkill and baseMainEnv.player.mainSkill.disableReason
		-- If a Toads curse is in the main group, GlobalCache.MAIN must stay fresh via full pass
		local hasToads = false
		local mainGrpObj = build.skillsTab.socketGroupList[tonumber(build.mainSocketGroup) or 1]
		for _, gm in ipairs((mainGrpObj and mainGrpObj.gemList) or {}) do
			if gm.gemData and gm.gemData.additionalGrantedEffectId1 == TOADS then
				hasToads = true
				break
			end
		end
		if hasToads or (baseMainEnv and baseMainEnv.weaponSetEnvs ~= nil) then
			useAccel = false
		end

		local sEnv, sFullEnv, sCP, sCE, sCM = nil, nil, nil, nil, nil
		local supSkillPool = nil
		local baseTrigCache = nil
		local fullDPSStore = nil
		local baseFullSnaps = nil
		local baseFullOrder = nil
		local grpIsTriggerSource = false
		local grpHasGlobalEffect = false
		local grpHasMultiFullDps = false
		local grpIsMainGroup = (grp == mainGrpObj)
		local nodeModsCache = nil
		local origBuildModList = nil

		if useAccel then
			-- Detect whether target socket group itself emits any GlobalEffect buff/aura/curse/herald/warcry/offering.
			-- Pure Meta trigger hosts like Cast on Elemental Ailment have SkillType.Buff for spirit reservation
			-- without emitting GlobalEffect mods onto other skills (whereas Cast on Critical emits GlobalEffect CritChance).
			for _, sk in ipairs(baseMainEnv.player.activeSkillList or {}) do
				if sk.socketGroup == grp then
					local ge = sk.activeEffect and sk.activeEffect.grantedEffect
					local st = sk.skillTypes or (ge and ge.skillTypes) or {}
					local isPureMeta = SkillType and st[SkillType.Meta] == true
					if SkillType and (st[SkillType.Aura] or st[SkillType.AppliesCurse]
						or st[SkillType.Herald] or st[SkillType.Guard] or st[SkillType.Warcry] or st[SkillType.Offering])
					then
						grpHasGlobalEffect = true
						break
					end
					if not isPureMeta and ((ge and ge.hasGlobalEffect) or (SkillType and st[SkillType.Buff])) then
						grpHasGlobalEffect = true
						break
					end
					for _, mod in ipairs(sk.baseSkillModList or {}) do
						for ti = 1, #mod do
							local tg = mod[ti]
							if type(tg) == "table" and tg.type == "GlobalEffect" then
								grpHasGlobalEffect = true
								break
							end
						end
						if grpHasGlobalEffect then break end
					end
					if grpHasGlobalEffect then break end
				end
			end

			local cachedDBs = baseMainEnv._engineCachedDBs
			local seedSpec = cachedDBs and {
				cachedPlayerDB = cachedDBs[1],
				cachedEnemyDB = cachedDBs[2],
				cachedMinionDB = cachedDBs[3],
			} or nil
			sEnv, sCP, sCE, sCM = calcsMod.initEnv(build, "CALCULATOR", {}, seedSpec)
			sCP = sCP or (cachedDBs and cachedDBs[1])
			sCE = sCE or (cachedDBs and cachedDBs[2])
			sCM = sCM or (cachedDBs and cachedDBs[3])
			supSkillPool = { cP = sCP, cE = sCE, cM = sCM, accel = _SUPPORT_ACCEL_OPTS, envs = {} }
			baseTrigCache = {}
			sEnv.triggerSourceCache = baseTrigCache
			sEnv._engineSkillPool = supSkillPool
			calcsMod.perform(sEnv, true)

			local fullSkillsBase = {}
			local canFastBaseSnaps = not (sEnv.configInput and sEnv.configInput.impaleSource and sEnv.configInput.impaleSource ~= "")
				and sEnv.weaponSetEnvs == nil
				and not (build.partyTab and build.partyTab.enableExportBuffs)
				and not (sEnv.modDB:HasMod("LIST", nil, "SocketProperty") or sEnv.modDB:HasMod("LIST", nil, "GroupProperty"))
			for _, sk in ipairs(sEnv.player.activeSkillList or {}) do
				if sk.socketGroup and sk.socketGroup.includeInFullDPS then
					fullSkillsBase[#fullSkillsBase + 1] = sk
					if sk.socketGroup.usingSkillSet ~= sEnv.weaponSet
						or (sk.skillData and sk.skillData.minionCastsSocketedSpells)
						or (calcsMod.isLivingLightningSkill and calcsMod.isLivingLightningSkill(sk))
						or (sk.activeEffect and sk.activeEffect.grantedEffect and sk.activeEffect.grantedEffect.id == "SummonInfernalHoundPlayer")
						or sk.uniqueBeast
					then
						canFastBaseSnaps = false
					end
				end
			end
			grpHasMultiFullDps = (#fullSkillsBase > 1) or (#fullSkillsBase == 1 and tryFastMainSkillFullDPS(calcsMod, sEnv) == nil)
			if grpHasMultiFullDps then
				if canFastBaseSnaps then
					-- Pre-capture exact baseline FullDPS snapshots for every FullDPS skill NOT in target grp!
					baseFullOrder = {}
					baseFullSnaps = {}
					local workSnapEnv = nil
					for _, sk in ipairs(fullSkillsBase) do
						local cnt, enabled = calcsMod.getActiveSkillCount(sk)
						if sk.socketGroup == grp then
							if sk == sEnv.player.mainSkill or not isZeroDpsMetaHost(sk) then
								baseFullOrder[#baseFullOrder + 1] = { isTarget = true, isMain = (sk == sEnv.player.mainSkill), srcInstance = sk.activeEffect.srcInstance, geId = sk.activeEffect.grantedEffect.id }
							end
						elseif enabled and not isZeroDpsMetaHost(sk) then
							local rec = { isTarget = false, sk = sk, cnt = cnt }
							if sk == sEnv.player.mainSkill then
								rec.playerOut = captureFullDPSFields(sEnv.player.output)
								if sk.minion or sEnv.minion then
									rec.minionOut = captureFullDPSFields(sEnv.minion.output)
									rec.minionName = (sk.minion and sk.minion.minionData.name) or (sEnv.minion and sEnv.minion.minionData.name) or ""
								end
								rec.absolutionOnce = sk.activeEffect.grantedEffect.name == "Absolution"
									and sEnv.modDB:Flag(false, "Condition:AbsolutionSkillDamageCountedOnce") or false
							else
								local reused = nil
								if baseTrigCache and not sk.triggeredBy and not (sk.skillData and sk.skillData.triggered)
										and not sk.minion and not (sk.skillModList and sk.skillModList:HasMod("BASE", sk.skillCfg, "ImpaleChance")) then
									local cached = baseTrigCache[cacheSkillUUID(sk, sEnv)]
									if cached and cached.Env and cached.ActiveSkill == cached.Env.player.mainSkill
											and not cached.Env.minion and cached.ActiveSkill.socketGroup == sk.socketGroup then
										reused = cached
									end
								end
								if reused then
									rec.sk = reused.ActiveSkill
									rec.playerOut = captureFullDPSFields(reused.Env.player.output)
									rec.absolutionOnce = reused.ActiveSkill.activeEffect.grantedEffect.name == "Absolution"
										and reused.Env.modDB:Flag(false, "Condition:AbsolutionSkillDamageCountedOnce") or false
								else
									workSnapEnv = calcsMod.initEnv(build, "CALCULATOR", {}, {
										cachedPlayerDB = sCP,
										cachedEnemyDB = sCE,
										cachedMinionDB = sCM,
										env = workSnapEnv,
										accelerate = workSnapEnv and _WITNESS_ACCEL_ALL or nil,
									})
									local envSk = sk
									for _, candSk in ipairs(workSnapEnv.player.activeSkillList or {}) do
										if candSk.socketGroup == sk.socketGroup
											and candSk.activeEffect.srcInstance == sk.activeEffect.srcInstance
											and candSk.activeEffect.grantedEffect.id == sk.activeEffect.grantedEffect.id
										then
											envSk = candSk
											break
										end
									end
									workSnapEnv.player.mainSkill = envSk
									workSnapEnv.triggerSourceCache = baseTrigCache
									workSnapEnv._engineSkillPool = supSkillPool
									calcsMod.perform(workSnapEnv, true)
									rec.sk = envSk
									rec.playerOut = captureFullDPSFields(workSnapEnv.player.output)
									if envSk.minion or workSnapEnv.minion then
										rec.minionOut = captureFullDPSFields(workSnapEnv.minion.output)
										rec.minionName = (envSk.minion and envSk.minion.minionData.name) or (workSnapEnv.minion and workSnapEnv.minion.minionData.name) or ""
									end
									rec.absolutionOnce = envSk.activeEffect.grantedEffect.name == "Absolution"
										and workSnapEnv.modDB:Flag(false, "Condition:AbsolutionSkillDamageCountedOnce") or false
								end
							end
							baseFullOrder[#baseFullOrder + 1] = rec
						end
					end
				else
					fullDPSStore = {}
					calcsMod.calcFullDPS(build, "CALCULATOR", {}, {
						cachedPlayerDB = sCP,
						cachedEnemyDB = sCE,
						cachedMinionDB = sCM,
						env = nil,
						fullDPSCache = { store = fullDPSStore, capture = true },
						triggerSourceCache = baseTrigCache,
					})
				end
			end
			for _, cached in pairs(baseTrigCache) do
				if type(cached) == "table" and cached.ActiveSkill and cached.ActiveSkill.socketGroup == grp then
					grpIsTriggerSource = true
					break
				end
			end

			nodeModsCache = {}
			origBuildModList = calcsMod.buildModListForNodeList
			calcsMod.buildModListForNodeList = function(envArg, nodeListArg, finishJewels, includeKeystoneMods)
				if envArg and envArg.mode == "CALCULATOR" and nodeListArg == envArg.allocNodes and finishJewels then
					local key = tostring(envArg.weaponSet or 0) .. (includeKeystoneMods and ":K" or ":N")
					local hit = nodeModsCache[key]
					if hit then
						return hit
					end
					local res = origBuildModList(envArg, nodeListArg, finishJewels, includeKeystoneMods)
					nodeModsCache[key] = res
					return res
				end
				return origBuildModList(envArg, nodeListArg, finishJewels, includeKeystoneMods)
			end
		end

		local insertPos = #grp.gemList + 1
		local okLoop, loopErr = pcall(function()
		for _, cid in ipairs(candIds) do
			local gid = tostring(cid or "")
			local gd = data.gems and data.gems[gid]
			if not gd and gid ~= "" then
				for kId, candGd in pairs(data.gems or {}) do
					if candGd.name == gid then
						gd = candGd
						gid = kId
						break
					end
				end
			end
			if gd and gd.grantedEffect and gd.grantedEffect.support and not existingIds[gid] then
				local canSup = true
				if #activeEffects > 0 and calcLib and calcLib.canGrantedEffectSupportActiveSkill then
					canSup = false
					for _, ae in ipairs(activeEffects) do
						local st = {}
						for k, v in pairs(ae.skillTypes or {}) do st[k] = v end
						local mst = {}
						for k, v in pairs(ae.minionSkillTypes or {}) do mst[k] = v end
						local actorStub = {}
						actorStub.enemy = { player = actorStub }
						local ask = {
							activeEffect = { grantedEffect = ae, gemData = (not ae.fromItem) and true or nil },
							skillTypes = st,
							minionSkillTypes = mst,
							skillFlags = {},
							actor = actorStub,
						}
						if calcLib.canGrantedEffectSupportActiveSkill(gd.grantedEffect, ask) then
							canSup = true
							break
						end
					end
				end
				if canSup then
					local candGem = {
						enabled = true,
						enableGlobal1 = true,
						enableGlobal2 = true,
						gemId = gid,
						gemData = gd,
						skillId = gd.grantedEffectId,
						nameSpec = gd.name,
						level = supLvl,
						quality = supQual,
						count = 1,
					}
					grp.gemList[insertPos] = candGem
					if build.skillsTab.ProcessSocketGroup then
						pcall(build.skillsTab.ProcessSocketGroup, build.skillsTab, grp)
					end
					local info = useAccel and classifySupportGem(gid, gd) or nil
					local ranFast = false
					if useAccel and info and not info.needsFull then
						-- Populate supportEffect so CalcSetup.lua:2741 counts R/G/B support colors identically to MAIN!
						candGem.supportEffect = { grantedEffect = gd.grantedEffect }
						local okFast = pcall(function()
							local localOnly = (not grpIsTriggerSource) and (not grpHasGlobalEffect) and (not info.affectsGlobal)
							local canSkipEhp = (not info.affectsDefence) and (not grpHasGlobalEffect) and (not buildHasAllyRedirect)
							local trigCache = {}
							if localOnly then
								for k, v in pairs(baseTrigCache) do
									trigCache[k] = v
								end
							end
							sEnv = calcsMod.initEnv(build, "CALCULATOR", {}, {
								cachedPlayerDB = sCP,
								cachedEnemyDB = sCE,
								cachedMinionDB = sCM,
								env = sEnv,
								accelerate = _SUPPORT_ACCEL_OPTS,
							})
							sEnv.triggerSourceCache = trigCache
							sEnv._engineSkillPool = supSkillPool
							calcsMod.perform(sEnv, canSkipEhp)

							-- If mainSkill disable status changed (weapon-set reconcile could fire), fall back to full pass
							local curDisable = sEnv.player and sEnv.player.mainSkill and sEnv.player.mainSkill.disableReason
							if curDisable ~= baseMainDisableReason then
								return
							end

							local o = sEnv.player.output
							if canSkipEhp then
								-- Self-verifying EHP guard: if ANY live defence output changed, compute exact buildDefenceEstimations!
								local defChanged = false
								for i = 1, #_SUPPORT_DEFENCE_VERIFY_KEYS do
									local dk = _SUPPORT_DEFENCE_VERIFY_KEYS[i]
									if safeNum(o[dk]) ~= safeNum(baseOut[dk]) then
										defChanged = true
										break
									end
								end
								if defChanged then
									calcsMod.buildDefenceEstimations(sEnv, sEnv.player)
								else
									o.TotalEHP = baseOut.TotalEHP
								end
							end

							local fullDPS = tryFastMainSkillFullDPS(calcsMod, sEnv)
							if not fullDPS and localOnly and baseFullOrder then
								-- Fast O(1) FullDPS merge: reuse sEnv.player.output for target mainSkill + cached baseline snapshots for all unchanged FullDPS skills!
								local allResolved = true
								local accFull = newFullDPSAccum()
								local curMainSk = sEnv.player.mainSkill
								for i = 1, #baseFullOrder do
									local entry = baseFullOrder[i]
									if entry then
										if entry.isTarget then
											if entry.isMain and curMainSk and curMainSk.socketGroup == grp then
												local cnt, enabled = calcsMod.getActiveSkillCount(curMainSk)
												if enabled then
													mergeSkillEnvIntoFullDPS(calcsMod, accFull, curMainSk, sEnv, cnt)
												end
											else
												allResolved = false
												break
											end
										else
											local sk = entry.sk
											local cnt = entry.cnt
											local skillName = calcsMod.getActiveSkillDisplayName(sk)
											local dotCanStack = sk.activeEffect.statSet.skillFlags.DotCanStack
											if entry.minionOut then
												local prefix = (entry.minionName and entry.minionName ~= "") and (entry.minionName .. ": ") or ""
												mergeActorOutputIntoFullDPS(accFull, entry.minionOut, skillName, cnt, sk.infoTrigger, prefix .. sk.skillPartName, skillName, 1)
												if entry.absolutionOnce then
													cnt = 1
													sk.infoMessage2 = "Skill Damage"
												end
											end
											local minionContributed = entry.minionOut and entry.minionOut.TotalDPS and entry.minionOut.TotalDPS > 0
											mergeActorOutputIntoFullDPS(accFull, entry.playerOut, skillName, cnt, sk.infoTrigger, minionContributed and sk.infoMessage2 or sk.skillPartName, skillName, dotCanStack and cnt or 1)
										end
									end
								end
								if allResolved then
									fullDPS = finalizeFullDPSAccum(accFull)
								end
							end
							if not fullDPS then
								-- Reuse sEnv.player.output + triggerSourceCache (e.g. Spark on spark_coea_g2_spark!) in-place!
								fullDPS = computeFastFullDPS(calcsMod, build, sEnv, sCP, sCE, sCM, {}, sEnv)
							end
							if not fullDPS then
								local fOpts = {
									cachedPlayerDB = sCP,
									cachedEnemyDB = sCE,
									cachedMinionDB = sCM,
									env = sFullEnv,
									accelerate = sFullEnv and _SUPPORT_ACCEL_OPTS or nil,
									fullDPSCache = fullDPSStore and { store = fullDPSStore } or nil,
									triggerSourceCache = trigCache,
								}
								if not sFullEnv then
									sFullEnv = calcsMod.initEnv(build, "CALCULATOR", {}, {
										cachedPlayerDB = sCP,
										cachedEnemyDB = sCE,
										cachedMinionDB = sCM,
									})
									fOpts.env = sFullEnv
									fOpts.accelerate = _SUPPORT_ACCEL_OPTS
								end
								fullDPS = calcsMod.calcFullDPS(build, "CALCULATOR", {}, fOpts)
							end
							o.SkillDPS = fullDPS.skills
							o.FullDPS = fullDPS.combinedDPS
							o.FullDotDPS = fullDPS.TotalDotDPS
							o.MinionManaPaidPerSecond = fullDPS.minionManaPaidPerSecond
							resultsOut[gid] = packSupportScore(gid, gd, o, sEnv.modDB)
							ranFast = true
						end)
						if not okFast then
							ranFast = false
						end
					end
					if not ranFast then
						build.buildFlag = true
						local okB = pcall(probeCandidateOutput)
						if okB then
							resultsOut[gid] = packSupportScore(gid, gd, build.calcsTab.mainOutput or {}, build.calcsTab.mainEnv and build.calcsTab.mainEnv.modDB)
						end
					end
					grp.gemList[insertPos] = nil
				end
			end
		end
		end)
		if origBuildModList and calcsMod then
			calcsMod.buildModListForNodeList = origBuildModList
		end

		grp.gemList[insertPos] = nil
		if build.skillsTab.ProcessSocketGroup then
			pcall(build.skillsTab.ProcessSocketGroup, build.skillsTab, grp)
		end
		build.buildFlag = true
		buildMainOutputDeferred()
		if not okLoop then
			error(loopErr, 0)
		end
	end)

	if not ok then
		return dkjson.encode({ ok = false, error = "Support batch scoring failed: " .. tostring(err) })
	end
	return dkjson.encode({
		ok = true,
		elapsedMs = math.floor((os.clock() - t0) * 1000 + 0.5),
		baseline = baseMetrics,
		scores = resultsOut,
	})
end

function ENGINE_RANK_CAPTURED_MINIONS(jsonParams)
	if not _initialized then
		ENGINE_INIT()
	end
	invalidateTreeFastCache()
	local params = dkjson.decode(jsonParams or "{}") or {}
	local grpIdx = tonumber(params.socketGroupIndex) or 1
	local candIds = params.candidateIds or {}
	local isBeast = params.isBeast == true
	local maxCountCap = math.max(1, tonumber(params.maxCountCap) or 16)
	local stripSupports = params.stripSupports ~= false
	local t0 = os.clock()
	local freeSpirit0 = 0
	local rankedOut = {}

	local ok, err = pcall(function()
		local grp = build.skillsTab and build.skillsTab.socketGroupList and build.skillsTab.socketGroupList[grpIdx]
		if not (grp and grp.gemList and grp.gemList[1]) then
			error("Socket group " .. tostring(grpIdx) .. " unavailable for captured minion ranking")
		end

		local origMainGrp = build.mainSocketGroup
		local origEnabled = grp.enabled
		local origAutoBest = grp._autoBestMinionSkill
		local origGems = {}
		for i, ge in ipairs(grp.gemList) do
			origGems[i] = ge
		end
		local g1Orig = grp.gemList[1]
		local origGemEnabled = g1Orig.enabled
		local origSkillMinion = g1Orig.skillMinion
		local origSkillMinionCalcs = g1Orig.skillMinionCalcs
		local origSkillMinionSk = g1Orig.skillMinionSkill
		local origSkillMinionSkCalcs = g1Orig.skillMinionSkillCalcs
		local origCount = g1Orig.count
		local origBeastList = build.beastList and copyTable(build.beastList, true) or nil
		local origSpectreList = build.spectreList and copyTable(build.spectreList, true) or nil

		build.mainSocketGroup = grpIdx
		-- 1. Measure exact available Spirit before reserving main captured minion
		-- (Note: in PoB2 CalcSetup, `index == env.mainSocketGroup` ignores `grp.enabled = false`,
		--  so we disable `g1Orig.enabled = false` directly to zero out group 1's reservation!)
		grp.enabled = false
		g1Orig.enabled = false
		if build.skillsTab.ProcessSocketGroup then
			pcall(function() build.skillsTab:ProcessSocketGroup(grp) end)
		end
		build.buildFlag = true
		build.calcsTab:BuildOutput()
		freeSpirit0 = safeNum(build.calcsTab.mainOutput and build.calcsTab.mainOutput.SpiritUnreserved)

		-- 2. Re-enable group & active gem and optionally strip supports so no pre-locked support (e.g. Pure Brutality) biases screening
		grp.enabled = true
		g1Orig.enabled = true
		grp._autoBestMinionSkill = true
		if stripSupports then
			for i = #grp.gemList, 2, -1 do
				grp.gemList[i] = nil
			end
		end

		local function isUnviableSustainedCapturedMinion(midStr, mDefObj)
			local lowId = string.lower(tostring(midStr or ""))
			if string.find(lowId, "excavatororb", 1, true)
				or string.find(lowId, "explosivepig", 1, true)
				or string.find(lowId, "bogcorpse", 1, true)
				or string.find(lowId, "drownedcrewghost", 1, true)
				or string.find(lowId, "vaalconstructskitterbot", 1, true)
				or string.find(lowId, "processionbanner", 1, true)
				or string.find(lowId, "bossminion", 1, true)
				or string.sub(lowId, -8) == "summoned" then
				return true
			end
			if not (mDefObj and type(mDefObj.spawnLocation) == "table" and #mDefObj.spawnLocation > 0) then
				return true
			end
			-- Reject AI dodge/reposition loop traps (>=4 non-damaging DodgeLeft/Right/Flee/Retreat skills, e.g. Crag Leaper 6/10 dodge hops)
			if type(mDefObj.skillList) == "table" and #mDefObj.skillList >= 4 then
				local dodgeCnt = 0
				for _, skName in ipairs(mDefObj.skillList) do
					local sl = string.lower(tostring(skName or ""))
					if string.find(sl, "dodge", 1, true)
						or string.find(sl, "flee", 1, true)
						or string.find(sl, "retreat", 1, true) then
						dodgeCnt = dodgeCnt + 1
					end
				end
				if dodgeCnt >= 4 then
					return true
				end
			end
			return false
		end

		for _, rawMid in ipairs(candIds) do
			local mid = tostring(rawMid or "")
			if mid ~= "" and data.minions and data.minions[mid] and safeNum(data.minions[mid].attackTime) > 0.05 and not isUnviableSustainedCapturedMinion(mid, data.minions[mid]) then
				local mDef = data.minions[mid]
				g1Orig.skillMinion = mid
				g1Orig.skillMinionCalcs = mid
				g1Orig.skillMinionSkill = 1
				g1Orig.skillMinionSkillCalcs = 1
				g1Orig.count = 1
				if isBeast then
					build.beastList = { mid }
				else
					build.spectreList = { mid }
				end
				if build.skillsTab.ProcessSocketGroup then
					pcall(function() build.skillsTab:ProcessSocketGroup(grp) end)
				end
				build.buildFlag = true
				local okB = pcall(function()
					build.calcsTab:BuildOutput()
					resolveAutoBestMinionSkill()
				end)
				if okB and build.calcsTab.mainOutput then
					local o1 = build.calcsTab.mainOutput
					local unres1 = safeNum(o1.SpiritUnreserved)
					local costEach = math.max(0, freeSpirit0 - unres1)
					if unres1 >= -0.05 then
						local legalCnt = 1
						if not isBeast and costEach > 1.0 then
							legalCnt = math.max(1, math.min(maxCountCap, math.floor((freeSpirit0 + 0.05) / costEach)))
						end
						local dps1 = (o1.Minion and safeNum(o1.Minion.CombinedDPS)) or 0
						local armyDps = dps1 * legalCnt
						local mainSk = build.calcsTab.mainEnv and build.calcsTab.mainEnv.player and build.calcsTab.mainEnv.player.mainSkill
						local minMainSk = mainSk and mainSk.minion and mainSk.minion.mainSkill
						local minOut = (minMainSk and minMainSk.output) or o1.Minion or {}
						local subName = (minMainSk and minMainSk.activeEffect and minMainSk.activeEffect.grantedEffect and (minMainSk.activeEffect.grantedEffect.name or minMainSk.activeEffect.grantedEffect.id)) or ""
						local st = (minMainSk and minMainSk.skillTypes) or {}
						local sf = (minMainSk and minMainSk.skillFlags) or {}
						local isSpell = (SkillType and st[SkillType.Spell] == true) or (sf.spell == true)
						local isProj = (SkillType and st[SkillType.Projectile] == true) or (sf.projectile == true)
						local isArea = (SkillType and st[SkillType.Area] == true) or (sf.area == true)
						local isMelee = (SkillType and st[SkillType.Melee] == true) or (sf.melee == true)
						local style = "melee"
						if isSpell and isProj then
							style = "proj_spell"
						elseif isProj then
							style = "proj_attack"
						elseif isSpell and isArea then
							style = "area_spell"
						elseif isSpell then
							style = "spell"
						elseif isArea and not isMelee then
							style = "area_attack"
						end

						local function hitAvg(dt)
							local v = safeNum(minOut[dt .. "HitAverage"])
							if v > 0 then return v end
							local mh = minOut.MainHand and safeNum(minOut.MainHand[dt .. "HitAverage"]) or 0
							local oh = minOut.OffHand and safeNum(minOut.OffHand[dt .. "HitAverage"]) or 0
							if (mh + oh) > 0 then return mh + oh end
							local mn = safeNum(minOut[dt .. "Min"]) + (minOut.MainHand and safeNum(minOut.MainHand[dt .. "Min"]) or 0)
							local mx = safeNum(minOut[dt .. "Max"]) + (minOut.MainHand and safeNum(minOut.MainHand[dt .. "Max"]) or 0)
							return (mn + mx) * 0.5
						end
						local eVals = {
							Physical = hitAvg("Physical") + safeNum(minOut.BleedDPS) + safeNum(minOut.PhysicalDot),
							Fire = hitAvg("Fire") + safeNum(minOut.IgniteDPS) + safeNum(minOut.FireDot),
							Cold = hitAvg("Cold") + safeNum(minOut.ColdDot),
							Lightning = hitAvg("Lightning") + safeNum(minOut.LightningDot),
							Chaos = hitAvg("Chaos") + safeNum(minOut.PoisonDPS) + safeNum(minOut.ChaosDot),
						}
						local domElem = "Physical"
						local domVal = -1
						for _, ek in ipairs({ "Physical", "Fire", "Cold", "Lightning", "Chaos" }) do
							local ev = eVals[ek] or 0
							if ev > domVal then
								domVal = ev
								domElem = ek
							end
						end

						if armyDps > 0 then
							table.insert(rankedOut, {
								id = mid,
								name = mDef.name or mid,
								legalCount = legalCnt,
								spiritCostEach = math.floor(costEach * 100 + 0.5) / 100,
								dpsPerUnit = math.floor(dps1 * 100 + 0.5) / 100,
								armyDps = math.floor(armyDps * 100 + 0.5) / 100,
								bestSubSkillIdx = tonumber(g1Orig.skillMinionSkill) or 1,
								subSkillName = tostring(subName or ""),
								style = style,
								dominantElement = domElem,
							})
						end
					end
				end
			end
		end

		-- Restore exact group state
		for i = 1, math.max(#grp.gemList, #origGems) do
			grp.gemList[i] = origGems[i]
		end
		g1Orig.enabled = origGemEnabled
		g1Orig.skillMinion = origSkillMinion
		g1Orig.skillMinionCalcs = origSkillMinionCalcs
		g1Orig.skillMinionSkill = origSkillMinionSk
		g1Orig.skillMinionSkillCalcs = origSkillMinionSkCalcs
		g1Orig.count = origCount
		grp.enabled = origEnabled
		grp._autoBestMinionSkill = origAutoBest
		build.beastList = origBeastList
		build.spectreList = origSpectreList
		build.mainSocketGroup = origMainGrp
		if build.skillsTab.ProcessSocketGroup then
			pcall(function() build.skillsTab:ProcessSocketGroup(grp) end)
		end
		build.buildFlag = true
		build.calcsTab:BuildOutput()
	end)

	if not ok then
		return dkjson.encode({ ok = false, error = "Captured minion ranking failed: " .. tostring(err) })
	end
	table.sort(rankedOut, function(a, b) return a.armyDps > b.armyDps end)
	return dkjson.encode({
		ok = true,
		elapsedMs = math.floor((os.clock() - t0) * 1000 + 0.5),
		freeSpirit = freeSpirit0,
		ranked = rankedOut,
	})
end

-- Read-only multi-component single-hit evaluator using PoB2's native CalcDefence functions
-- (`calcs.takenHitFromDamage` + `calcs.reducePoolsByDamage`). Does NOT mutate build state.
function ENGINE_EVAL_HIT_TESTS(jsonPayload)
	if not _initialized then
		ENGINE_INIT()
	end
	local req, _, decErr = dkjson.decode(jsonPayload or "{}")
	if not req then
		return dkjson.encode({ ok = false, error = "JSON decode failed: " .. tostring(decErr) })
	end
	local env = build and build.calcsTab and build.calcsTab.mainEnv
	local player = env and env.player
	local output = player and player.output
	local calcsMod = (build and build.calcsTab and build.calcsTab.calcs) or require("Modules.CalcBase")
	if not (player and output and calcsMod and calcsMod.takenHitFromDamage and calcsMod.reducePoolsByDamage) then
		return dkjson.encode({ ok = false, error = "No evaluated player output available for hit tests" })
	end

	local dmgTypes = { "Physical", "Fire", "Cold", "Lightning", "Chaos" }
	local rawKeys = {
		Physical = "physical_raw",
		Fire = "fire_raw",
		Cold = "cold_raw",
		Lightning = "lightning_raw",
		Chaos = "chaos_raw",
	}

	local initPools = calcsMod.reducePoolsByDamage(nil, {}, player)
	local life0 = safeNum(initPools.Life)
	local es0 = safeNum(initPools.EnergyShield)
	local mana0 = safeNum(initPools.Mana)
	local ward0 = safeNum(initPools.Ward)
	local aegis0 = safeNum(output.sharedElementalAegis) + safeNum(output.sharedAegis)
	local hitPool0 = math.max(1, life0 + es0 + ward0 + aegis0)
	local blockPct = safeNum(output.EffectiveBlockChance or output.BlockChance)
	local spellBlockPct = safeNum(output.EffectiveSpellBlockChance or output.SpellBlockChance or blockPct)
	local evadePct = safeNum(output.MeleeEvadeChance or output.EvadeChance)

	local outRows = {}
	local prevPhysOverwhelm = safeNum(output.PhysicalEnemyOverwhelm)
	local okRun, runErr = pcall(function()
		for idx, ht in ipairs(req.hitTests or {}) do
			local penPct = safeNum(ht.phys_reduction_penalty_pct)
			output.PhysicalEnemyOverwhelm = prevPhysOverwhelm + penPct
			local combined = {}
			local mitByType = { Physical = 0, Fire = 0, Cold = 0, Lightning = 0, Chaos = 0 }
			local mitTotal = 0
			local rawTotal = 0
			for _, dt in ipairs(dmgTypes) do
				local rVal = safeNum(ht[rawKeys[dt]])
				if rVal > 0 then
					rawTotal = rawTotal + rVal
					local sumPart, parts = calcsMod.takenHitFromDamage(rVal, dt, player)
					mitTotal = mitTotal + safeNum(sumPart)
					if type(parts) == "table" then
						for convDt, convVal in pairs(parts) do
							local cv = safeNum(convVal)
							if cv > 0 then
								combined[convDt] = (combined[convDt] or 0) + cv
								mitByType[convDt] = (mitByType[convDt] or 0) + cv
							end
						end
					end
				end
			end
			output.PhysicalEnemyOverwhelm = prevPhysOverwhelm
			local after = calcsMod.reducePoolsByDamage(nil, combined, player)
			local lifeAfter = safeNum(after.Life)
			local esAfter = safeNum(after.EnergyShield)
			local manaAfter = safeNum(after.Mana)
			local wardAfter = safeNum(after.Ward)
			local aegisAfter = safeNum(after.Aegis and after.Aegis.sharedElemental) + safeNum(after.Aegis and after.Aegis.shared)
			local overkill = safeNum(after.OverkillDamage)
			local poolRem = math.max(0, lifeAfter + esAfter + wardAfter + aegisAfter)
			local survives = (lifeAfter > 0) and (overkill <= 0)
			local cannotBlock = tonumber(ht.cannot_block_flag or 0) == 1
			local cannotParry = tonumber(ht.cannot_parry_flag or 0) == 1
			local isSpell = tostring(ht.kind or "attack") == "spell"
			local effBlk = isSpell and spellBlockPct or blockPct

			table.insert(outRows, {
				id = ht.id or tostring(idx),
				rawTotal = math.floor(rawTotal * 100 + 0.5) / 100,
				mitigatedTotal = math.floor(mitTotal * 100 + 0.5) / 100,
				mitigatedByType = mitByType,
				lifeAfter = math.floor(lifeAfter * 10 + 0.5) / 10,
				esAfter = math.floor(esAfter * 10 + 0.5) / 10,
				manaAfter = math.floor(manaAfter * 10 + 0.5) / 10,
				wardAfter = math.floor(wardAfter * 10 + 0.5) / 10,
				overkillDamage = math.floor(overkill * 10 + 0.5) / 10,
				hitPoolRemaining = poolRem,
				poolFractionLost = math.floor(math.max(0, math.min(1, 1 - (poolRem / hitPool0))) * 1000 + 0.5) / 1000,
				survivesUnavoided = survives,
				cannotBlock = cannotBlock,
				cannotParry = cannotParry,
				blockApplicable = (not cannotBlock) and (effBlk > 0),
				evadeApplicable = (not isSpell) and (evadePct > 0),
			})
		end
	end)
	output.PhysicalEnemyOverwhelm = prevPhysOverwhelm

	if not okRun then
		return dkjson.encode({ ok = false, error = "ENGINE_EVAL_HIT_TESTS failed: " .. tostring(runErr) })
	end
	return dkjson.encode({
		ok = true,
		initial = {
			life = life0,
			es = es0,
			mana = mana0,
			ward = ward0,
			hitPool = hitPool0,
			blockPct = blockPct,
			spellBlockPct = spellBlockPct,
			evadePct = evadePct,
		},
		results = outRows,
	})
end

-- Read-only ModDB snapshot exporter for the Rust native incremental delta engine (poe2_moddb).
-- Does NOT mutate build state, scoring rules, or calculation behavior.
function ENGINE_EXPORT_MODDB_SNAPSHOT(jsonParams)
	if not _initialized then
		ENGINE_INIT()
	end
	local t0 = os.clock()
	local params = {}
	if jsonParams and jsonParams ~= "" then
		local decoded, _, decErr = dkjson.decode(jsonParams)
		if type(decoded) == "table" then
			params = decoded
		elseif decErr then
			return dkjson.encode({ ok = false, error = "JSON decode failed: " .. tostring(decErr) })
		end
	end
	if not build or not build.calcsTab then
		return dkjson.encode({ ok = false, error = "No build loaded" })
	end

	local snapshot = nil
	local ok, err = pcall(function()
		local env
		if params.useCalculatorEnv == true and calcs and calcs.initEnv and calcs.perform then
			env = calcs.initEnv(build, "CALCULATOR")
			calcs.perform(env)
		else
			if not build.calcsTab.mainEnv or not build.calcsTab.mainOutput then
				build.calcsTab:BuildOutput()
			end
			env = build.calcsTab.mainEnv
		end
		local player = env and env.player
		local output = player and player.output
		if not (player and player.modDB and output) then
			error("Evaluated player env/modDB/output unavailable")
		end
		local enemy = env.enemy
		local enemyDB = env.enemyDB or (enemy and enemy.modDB)
		local mainSkill = player.mainSkill
		local skillCfg = (mainSkill and mainSkill.skillCfg) or {}
		local skillModList = mainSkill and mainSkill.skillModList
		local dmgTypes = { "Physical", "Lightning", "Cold", "Fire", "Chaos" }

		local statNames = {}
		local statMap = {}
		local statOverflow = false
		local function internStat(name)
			local key = tostring(name or "")
			local idx = statMap[key]
			if idx ~= nil then
				return idx
			end
			if #statNames >= 65534 then
				statOverflow = true
				return 65534
			end
			idx = #statNames
			statNames[idx + 1] = key
			statMap[key] = idx
			return idx
		end

		local sourceNames = {}
		local sourceMap = {}
		local function internSource(src)
			local key = tostring(src or "")
			local idx = sourceMap[key]
			if idx ~= nil then
				return idx
			end
			idx = #sourceNames
			sourceNames[idx + 1] = key
			sourceMap[key] = idx
			return idx
		end

		local MOD_TYPE_CODE = {
			BASE = 0,
			INC = 1,
			MORE = 2,
			OVERRIDE = 3,
			FLAG = 4,
			MAX = 5,
			MIN = 6,
			LIST = 7,
		}

		local function cleanNum(v)
			if type(v) == "number" and v == v and v ~= math.huge and v ~= -math.huge then
				return v
			end
			return 0
		end

		local function cleanNumOrNil(v)
			if type(v) == "string" then
				v = tonumber(v)
			end
			if type(v) == "number" and v == v and v ~= math.huge and v ~= -math.huge then
				return v
			end
			return nil
		end

		local function serializeTag(tag)
			if type(tag) ~= "table" then
				return { type = "Unsupported", rawType = type(tag) }
			end
			local tt = tag.type
			if tt == "Condition" then
				local o = { type = "Condition", neg = tag.neg == true or nil }
				if tag.var ~= nil then o.var = tostring(tag.var) end
				if type(tag.varList) == "table" then
					local vl = {}
					for _, x in ipairs(tag.varList) do vl[#vl + 1] = tostring(x) end
					o.varList = vl
				end
				return o
			elseif tt == "ActorCondition" then
				local o = { type = "ActorCondition", neg = tag.neg == true or nil }
				if tag.actor ~= nil then o.actor = tostring(tag.actor) end
				if tag.var ~= nil then o.var = tostring(tag.var) end
				if type(tag.varList) == "table" then
					local vl = {}
					for _, x in ipairs(tag.varList) do vl[#vl + 1] = tostring(x) end
					o.varList = vl
				end
				return o
			elseif tt == "Multiplier" then
				local o = {
					type = "Multiplier",
					div = cleanNumOrNil(tag.div),
					limit = cleanNumOrNil(tag.limit),
					base = cleanNumOrNil(tag.base),
					limitTotal = tag.limitTotal == true or nil,
					limitNegTotal = tag.limitNegTotal == true or nil,
					invert = tag.invert == true or nil,
				}
				if tag.var ~= nil then o.var = tostring(tag.var) end
				if tag.actor ~= nil then o.actor = tostring(tag.actor) end
				if tag.divVar ~= nil then o.divVar = tostring(tag.divVar) end
				if tag.limitVar ~= nil then o.limitVar = tostring(tag.limitVar) end
				if tag.limitActor ~= nil then o.limitActor = tostring(tag.limitActor) end
				if type(tag.varList) == "table" then
					local vl = {}
					for _, x in ipairs(tag.varList) do vl[#vl + 1] = tostring(x) end
					o.varList = vl
				end
				return o
			elseif tt == "MultiplierThreshold" then
				local o = {
					type = "MultiplierThreshold",
					threshold = cleanNumOrNil(tag.threshold),
					upper = tag.upper == true or nil,
					equals = tag.equals == true or nil,
				}
				if tag.var ~= nil then o.var = tostring(tag.var) end
				if tag.actor ~= nil then o.actor = tostring(tag.actor) end
				if tag.thresholdVar ~= nil then o.thresholdVar = tostring(tag.thresholdVar) end
				if tag.thresholdActor ~= nil then o.thresholdActor = tostring(tag.thresholdActor) end
				if type(tag.varList) == "table" then
					local vl = {}
					for _, x in ipairs(tag.varList) do vl[#vl + 1] = tostring(x) end
					o.varList = vl
				end
				return o
			elseif tt == "PerStat" then
				local o = {
					type = "PerStat",
					div = cleanNumOrNil(tag.div),
					limit = cleanNumOrNil(tag.limit),
					base = cleanNumOrNil(tag.base),
					limitTotal = tag.limitTotal == true or nil,
				}
				if tag.stat ~= nil then o.stat = tostring(tag.stat) end
				if tag.actor ~= nil then o.actor = tostring(tag.actor) end
				if tag.divVar ~= nil then o.divVar = tostring(tag.divVar) end
				if tag.limitVar ~= nil then o.limitVar = tostring(tag.limitVar) end
				if type(tag.statList) == "table" then
					local sl = {}
					for _, x in ipairs(tag.statList) do sl[#sl + 1] = tostring(x) end
					o.statList = sl
				end
				return o
			elseif tt == "PercentStat" then
				local o = {
					type = "PercentStat",
					percent = cleanNumOrNil(tag.percent),
					floor = tag.floor == true or nil,
					limit = cleanNumOrNil(tag.limit),
					base = cleanNumOrNil(tag.base),
					limitTotal = tag.limitTotal == true or nil,
				}
				if tag.stat ~= nil then o.stat = tostring(tag.stat) end
				if tag.actor ~= nil then o.actor = tostring(tag.actor) end
				if tag.percentVar ~= nil then o.percentVar = tostring(tag.percentVar) end
				if tag.limitVar ~= nil then o.limitVar = tostring(tag.limitVar) end
				if type(tag.statList) == "table" then
					local sl = {}
					for _, x in ipairs(tag.statList) do sl[#sl + 1] = tostring(x) end
					o.statList = sl
				end
				return o
			elseif tt == "StatThreshold" then
				local o = {
					type = "StatThreshold",
					threshold = cleanNumOrNil(tag.threshold),
					thresholdPercent = cleanNumOrNil(tag.thresholdPercent),
					upper = tag.upper == true or nil,
				}
				if tag.stat ~= nil then o.stat = tostring(tag.stat) end
				if tag.thresholdStat ~= nil then o.thresholdStat = tostring(tag.thresholdStat) end
				if tag.thresholdPercentVar ~= nil then o.thresholdPercentVar = tostring(tag.thresholdPercentVar) end
				if type(tag.statList) == "table" then
					local sl = {}
					for _, x in ipairs(tag.statList) do sl[#sl + 1] = tostring(x) end
					o.statList = sl
				end
				return o
			elseif tt == "SkillType" then
				local o = { type = "SkillType", neg = tag.neg == true or nil }
				if tag.skillType ~= nil then o.skillType = cleanNum(tag.skillType) end
				if type(tag.skillTypeList) == "table" then
					local stl = {}
					for _, x in ipairs(tag.skillTypeList) do stl[#stl + 1] = cleanNum(x) end
					o.skillTypeList = stl
				end
				return o
			elseif tt == "SkillFlag" then
				local o = { type = "SkillFlag", neg = tag.neg == true or nil }
				if tag.skillFlag ~= nil then o.var = tostring(tag.skillFlag)
				elseif tag.var ~= nil then o.var = tostring(tag.var) end
				return o
			elseif tt == "DistanceRamp" and type(tag.ramp) == "table" then
				local pts = {}
				for _, pt in ipairs(tag.ramp) do
					if type(pt) == "table" then
						pts[#pts + 1] = { cleanNum(pt[1]), cleanNum(pt[2]) }
					end
				end
				return { type = "DistanceRamp", ramp = pts }
			elseif tt == "ModFlagOr" then
				return { type = "ModFlagOr", modFlags = cleanNum(tag.modFlags) }
			elseif tt == "KeywordFlagAnd" then
				return { type = "KeywordFlagAnd", keywordFlags = cleanNum(tag.keywordFlags) }
			elseif tt == "Limit" then
				return {
					type = "Limit",
					limit = cleanNumOrNil(tag.limit),
					limitVar = tag.limitVar ~= nil and tostring(tag.limitVar) or nil,
					neg = tag.neg == true or nil,
				}
			elseif tt == "ConditionAny" then
				local o = { type = "ConditionAny", neg = tag.neg == true or nil }
				if tag.actor ~= nil then o.actor = tostring(tag.actor) end
				if tag.var ~= nil then o.var = tostring(tag.var) end
				if type(tag.varList) == "table" then
					local vl = {}
					for _, x in ipairs(tag.varList) do vl[#vl + 1] = tostring(x) end
					o.varList = vl
				end
				return o
			elseif tt == "SlotName" then
				local o = { type = "SlotName", neg = tag.neg == true or nil }
				if tag.slotName ~= nil then o.slotName = tostring(tag.slotName) end
				if tag.slotNumber ~= nil then o.slotNumber = cleanNumOrNil(tag.slotNumber)
				elseif tag.num ~= nil then o.slotNumber = cleanNumOrNil(tag.num) end
				if type(tag.slotNameList) == "table" then
					local sl = {}
					for _, x in ipairs(tag.slotNameList) do sl[#sl + 1] = tostring(x) end
					o.slotNameList = sl
				end
				return o
			elseif tt == "SkillName" or tt == "SkillId" or tt == "SkillPart" or tt == "BaseFlag" or tt == "GemTag" or tt == "SocketedIn" or tt == "ItemCondition" or tt == "MonsterTag" then
				return { type = "Unsupported", rawType = tostring(tt) }
			else
				return { type = "Unsupported", rawType = tostring(tt) }
			end
		end

		-- Confirmed non-gating metadata tags ignored by ModStore.lua:EvalMod.
		local META_NOOP_TAGS = {
			Global = true,
			GlobalEffect = true,
			IgnoreCond = true,
		}

		local function serializeMod(mod)
			if type(mod) ~= "table" then
				return nil
			end
			local sId = internStat(mod.name)
			local tCode = MOD_TYPE_CODE[mod.type]
			local unsupported = false
			if tCode == nil then
				tCode = 255
				unsupported = true
			end
			local vOut = 0
			local vt = type(mod.value)
			if vt == "number" then
				if mod.value == mod.value and mod.value ~= math.huge and mod.value ~= -math.huge then
					vOut = mod.value
				else
					vOut = 0
					unsupported = true
				end
			elseif vt == "boolean" then
				vOut = mod.value
			elseif vt == "nil" then
				vOut = (tCode == 4) and false or 0
			else
				-- LIST entries or table/string values (e.g. SkillData, GrantedEffect, ExtraSkill)
				vOut = 0
				unsupported = true
				if tCode ~= 7 then
					tCode = 255
				end
			end
			if statOverflow then
				unsupported = true
			end
			local entry = {
				s = sId,
				t = tCode,
				v = vOut,
				f = cleanNum(mod.flags),
				k = cleanNum(mod.keywordFlags),
				src = internSource(mod.source),
			}
			if unsupported then
				entry.unsupported = true
			end
			if #mod > 0 then
				local tags = {}
				for i = 1, #mod do
					local rawTag = mod[i]
					if not (type(rawTag) == "table" and META_NOOP_TAGS[rawTag.type]) then
						tags[#tags + 1] = serializeTag(rawTag)
					end
				end
				if #tags > 0 then
					entry.tags = tags
				end
			end
			return entry
		end

		local function exportModStore(store, stopAt)
			local out = {}
			if not store then
				return out
			end
			local visited = {}
			local cur = store
			while cur and cur ~= stopAt and not visited[cur] do
				visited[cur] = true
				if type(cur.mods) == "table" then
					local keys = {}
					for k in pairs(cur.mods) do
						keys[#keys + 1] = tostring(k)
					end
					table.sort(keys)
					for _, statName in ipairs(keys) do
						local list = cur.mods[statName]
						if type(list) == "table" then
							for i = 1, #list do
								local sm = serializeMod(list[i])
								if sm then out[#out + 1] = sm end
							end
						end
					end
				elseif #cur > 0 then
					for i = 1, #cur do
						local sm = serializeMod(cur[i])
						if sm then out[#out + 1] = sm end
					end
				end
				cur = cur.parent
			end
			return out
		end

		local function exportFlatMap(store, fieldName, onlyBool, cfg, stopAt)
			local out = {}
			if not store then
				return out
			end
			local visited = {}
			local cur = store
			while cur and cur ~= stopAt and not visited[cur] do
				visited[cur] = true
				local tbl = cur[fieldName]
				if type(tbl) == "table" then
					for k, v in pairs(tbl) do
						local ks = tostring(k)
						if out[ks] == nil then
							if onlyBool then
								if v == true then
									out[ks] = true
								end
							else
								if type(v) == "number" and v == v and v ~= math.huge and v ~= -math.huge then
									out[ks] = v
								elseif type(v) == "boolean" then
									out[ks] = v and 1 or 0
								end
							end
						end
					end
				end
				cur = cur.parent
			end
			-- Mirror PoB2 ModStore:GetCondition / GetMultiplier: also inspect Condition:<var>
			-- (FLAG) and Multiplier:<var> (BASE/OVERRIDE) entries stored inside store.mods.
			local prefix = onlyBool and "Condition:" or "Multiplier:"
			local prefixLen = #prefix
			local seenModVars = {}
			visited = {}
			cur = store
			while cur and cur ~= stopAt and not visited[cur] do
				visited[cur] = true
				if type(cur.mods) == "table" then
					for k in pairs(cur.mods) do
						if type(k) == "string" and k:sub(1, prefixLen) == prefix then
							local var = k:sub(prefixLen + 1)
							if var ~= "" and not seenModVars[var] then
								seenModVars[var] = true
								if onlyBool then
									if out[var] ~= true and store.GetCondition then
										local okG, gv = pcall(store.GetCondition, store, var, cfg)
										if okG and gv == true then
											out[var] = true
										end
									end
								else
									if store.GetMultiplier then
										local okG, gv = pcall(store.GetMultiplier, store, var, cfg)
										if okG and type(gv) == "number" and gv == gv and gv ~= math.huge and gv ~= -math.huge then
											if gv ~= 0 or out[var] ~= nil then
												out[var] = gv
											end
										end
									end
								end
							end
						end
					end
				end
				cur = cur.parent
			end
			return out
		end

		local playerMods = exportModStore(player.modDB, nil)
		local enemyMods = exportModStore(enemyDB, nil)
		local skillMods = exportModStore(skillModList, player.modDB)

		local conditions = exportFlatMap(player.modDB, "conditions", true, nil, nil)
		local enemyConditions = exportFlatMap(enemyDB, "conditions", true, nil, nil)
		local multipliers = exportFlatMap(player.modDB, "multipliers", false, nil, nil)
		local enemyMultipliers = exportFlatMap(enemyDB, "multipliers", false, nil, nil)

		local activeEff = mainSkill and mainSkill.activeEffect
		local mainFlags = (mainSkill and type(mainSkill.skillFlags) == "table" and next(mainSkill.skillFlags) and mainSkill.skillFlags)
			or (activeEff and activeEff.statSet and activeEff.statSet.skillFlags)
			or (activeEff and activeEff.statSetCalcs and activeEff.statSetCalcs.skillFlags)
			or {}
		local skillFlagsOut = {}
		for k, v in pairs(mainFlags) do
			if v == true then
				skillFlagsOut[tostring(k)] = true
			end
		end
		local skillTypesOut = {}
		if mainSkill and type(mainSkill.skillTypes) == "table" then
			for stId, enabled in pairs(mainSkill.skillTypes) do
				if enabled and type(stId) == "number" then
					skillTypesOut[#skillTypesOut + 1] = stId
				end
			end
			table.sort(skillTypesOut)
		end

		local useFullDps = false
		local fullDpsGroups = 0
		if build.skillsTab and build.skillsTab.socketGroupList then
			for _, grp in ipairs(build.skillsTab.socketGroupList) do
				if grp.enabled ~= false and grp.includeInFullDPS == true then
					fullDpsGroups = fullDpsGroups + 1
				end
			end
		end
		local singlePeak = math.max(
			safeNum(output.CombinedDPS),
			safeNum(output.TotalDPS) + safeNum(output.TotalDot),
			(output.Minion and safeNum(output.Minion.CombinedDPS)) or 0
		)
		if (fullDpsGroups > 1 or safeNum(output.FullDPS) > singlePeak * 1.01) and safeNum(output.FullDPS) > 0 then
			useFullDps = true
		end

		local activeSkillCount = 1
		if mainSkill and calcs and calcs.getActiveSkillCount then
			local okC, cnt = pcall(calcs.getActiveSkillCount, mainSkill)
			if okC and type(cnt) == "number" and cnt >= 1 then
				activeSkillCount = cnt
			end
		end

		local baseDamages = {}
		local offHandBaseDamages = {}
		local sourceDamages = {}
		local convOut = {}
		local gainOut = {}
		local grantedEff = activeEff and activeEff.grantedEffect
		local grantedLvl = activeEff and activeEff.grantedEffectLevel
		local skillData = (mainSkill and mainSkill.skillData) or {}
		local handOut = (mainFlags.attack and output.MainHand) or output
		local offOut = output.OffHand
		local w1 = player.weaponData1 or {}
		local w2 = player.weaponData2 or {}
		local srcDmg = mainFlags.attack and w1 or skillData
		for _, dt in ipairs(dmgTypes) do
			baseDamages[dt] = {
				min = cleanNum(handOut[dt .. "MinBase"] or output[dt .. "MinBase"]),
				max = cleanNum(handOut[dt .. "MaxBase"] or output[dt .. "MaxBase"]),
				summedMin = cleanNum(handOut[dt .. "SummedMinBase"] or output[dt .. "SummedMinBase"]),
				summedMax = cleanNum(handOut[dt .. "SummedMaxBase"] or output[dt .. "SummedMaxBase"]),
				hitMin = cleanNum(handOut[dt .. "Min"] or output[dt .. "Min"]),
				hitMax = cleanNum(handOut[dt .. "Max"] or output[dt .. "Max"]),
				hitAvg = cleanNum(handOut[dt .. "HitAverage"] or output[dt .. "HitAverage"]),
			}
			if type(offOut) == "table" then
				offHandBaseDamages[dt] = {
					min = cleanNum(offOut[dt .. "MinBase"]),
					max = cleanNum(offOut[dt .. "MaxBase"]),
					summedMin = cleanNum(offOut[dt .. "SummedMinBase"]),
					summedMax = cleanNum(offOut[dt .. "SummedMaxBase"]),
					hitMin = cleanNum(offOut[dt .. "Min"]),
					hitMax = cleanNum(offOut[dt .. "Max"]),
					hitAvg = cleanNum(offOut[dt .. "HitAverage"]),
				}
			end
			sourceDamages[dt] = {
				min = cleanNum(srcDmg[dt .. "Min"]),
				max = cleanNum(srcDmg[dt .. "Max"]),
			}
			local cRow = {}
			local srcConv = mainSkill and mainSkill.conversionTable and mainSkill.conversionTable[dt]
			if type(srcConv) == "table" then
				cRow.mult = cleanNum(srcConv.mult)
				for _, dst in ipairs(dmgTypes) do
					cRow[dst] = cleanNum(srcConv[dst])
				end
			else
				cRow.mult = 1
				for _, dst in ipairs(dmgTypes) do
					cRow[dst] = 0
				end
			end
			convOut[dt] = cRow
			local gRow = {}
			local srcGain = mainSkill and mainSkill.gainTable and mainSkill.gainTable[dt]
			for _, dst in ipairs(dmgTypes) do
				gRow[dst] = cleanNum(srcGain and srcGain[dst])
			end
			gainOut[dt] = gRow
		end

		local function extractHandSummary(h)
			if type(h) ~= "table" then return nil end
			return {
				Speed = cleanNum(h.Speed),
				HitSpeed = cleanNum(h.HitSpeed),
				CritChance = cleanNum(h.CritChance),
				PreEffectiveCritChance = cleanNum(h.PreEffectiveCritChance),
				CritMultiplier = cleanNum(h.CritMultiplier),
				Accuracy = cleanNum(h.Accuracy),
				AccuracyHitChance = cleanNum(h.AccuracyHitChance),
				HitChance = cleanNum(h.HitChance),
				AverageHit = cleanNum(h.AverageHit),
				AverageDamage = cleanNum(h.AverageDamage),
				TotalDPS = cleanNum(h.TotalDPS),
				DpsMultiplier = cleanNum(h.DpsMultiplier),
			}
		end

		local weaponBaseTypes = {}
		if w1 and w1.type and w1.type ~= "None" then weaponBaseTypes[#weaponBaseTypes + 1] = tostring(w1.type) end
		if w2 and w2.type and w2.type ~= "None" then weaponBaseTypes[#weaponBaseTypes + 1] = tostring(w2.type) end

		local baseMultiplier = cleanNum((grantedLvl and grantedLvl.baseMultiplier) or skillData.baseMultiplier or 1)
		local dmgEff = cleanNum(skillData.damageEffectiveness or (grantedLvl and grantedLvl.damageEffectiveness) or baseMultiplier)
		local baseTime = 1.0
		if mainFlags.attack then
			local ar = cleanNum(w1.AttackRate)
			if skillData.attackTime and skillData.attackTime > 0 then
				baseTime = cleanNum(skillData.attackTime / 1000)
			elseif ar > 0 then
				baseTime = 1.0 / ar
			end
		elseif grantedEff and type(grantedEff.castTime) == "number" and grantedEff.castTime > 0 then
			baseTime = cleanNum(grantedEff.castTime)
		end
		local baseCrit = cleanNum((mainFlags.attack and w1.CritChance) or skillData.critChance or (grantedLvl and grantedLvl.critChance) or output.CritChance or 0)

		local skillMeta = {
			mainSocketGroup = cleanNum(build.mainSocketGroup or 1),
			skillName = tostring((grantedEff and grantedEff.name) or ""),
			grantedEffectId = tostring((grantedEff and grantedEff.id) or ""),
			isAttack = mainFlags.attack == true,
			isSpell = mainFlags.spell == true,
			isMelee = mainFlags.melee == true,
			isProjectile = mainFlags.projectile == true,
			isArea = mainFlags.area == true,
			isDot = mainFlags.dot == true,
			useFullDps = useFullDps,
			fullDpsGroups = fullDpsGroups,
			activeSkillCount = activeSkillCount,
			showAverage = skillData.showAverage == true,
			isDualWielding = mainFlags.bothWeaponAttack == true,
			skillFlags = skillFlagsOut,
			skillTypes = skillTypesOut,
			baseDamages = baseDamages,
			offHandBaseDamages = offHandBaseDamages,
			sourceDamages = sourceDamages,
			baseMultiplier = baseMultiplier,
			conversionTable = convOut,
			gainTable = gainOut,
			baseCrit = baseCrit,
			baseTime = baseTime,
			attackOrCastTime = cleanNum((output.Speed and output.Speed > 0) and (1 / output.Speed) or baseTime),
			actionSpeedMod = cleanNum(output.ActionSpeedMod or 1),
			dpsMultiplier = cleanNum(handOut.DpsMultiplier or output.DpsMultiplier or 1),
			quantityMultiplier = cleanNum(output.QuantityMultiplier or 1),
			cullMultiplier = cleanNum(output.CullMultiplier or 1),
			reservationDpsMultiplier = cleanNum(output.ReservationDpsMultiplier or 1),
			weaponBaseTypes = weaponBaseTypes,
			mainHandDamage = extractHandSummary(output.MainHand),
			offHandDamage = extractHandSummary(output.OffHand),
			effectiveness = dmgEff,
			damageEffectiveness = dmgEff,
			enemyEvasion = cleanNum(enemyDB and enemyDB:Sum("BASE", nil, "Evasion") or 0),
			enemyAccuracy = cleanNum(enemyDB and enemyDB:Sum("BASE", nil, "Accuracy") or 0),
			enemyBlockChance = cleanNum(handOut.enemyBlockChance or output.enemyBlockChance or 0),
			enemyLevel = cleanNum(env.enemyLevel or output.EnemyLevel or 82),
			damageCategoryConfig = tostring((env.configInput and env.configInput.enemyDamageType) or "Average"),
		}
		do
			local skillConds = exportFlatMap(skillModList, "conditions", true, skillCfg, player.modDB)
			local skillMults = exportFlatMap(skillModList, "multipliers", false, skillCfg, player.modDB)
			skillMeta.skillConditions = skillConds
			skillMeta.skillMultipliers = skillMults

			local skillTypesTbl = (mainSkill and mainSkill.skillTypes) or {}
			local isChannel = (SkillType and skillTypesTbl[SkillType.Channel] == true)
				or (mainFlags.channel == true)
				or (skillData.channelTimeMultiplier ~= nil)
				or (output.ChannelTime ~= nil)
			local nameNoSpace = ((grantedEff and grantedEff.name) or ""):gsub("%s+", "")
			local maxStages = 0
			local activeStages = 0
			if skillModList and nameNoSpace ~= "" then
				maxStages = cleanNum(skillModList:Sum("BASE", skillCfg, "Multiplier:" .. nameNoSpace .. "MaxStages"))
				activeStages = cleanNum(skillModList:Sum("BASE", skillCfg, "Multiplier:" .. nameNoSpace .. "Stage"))
			end
			if activeStages == 0 and mainSkill and type(mainSkill.activeStageCount) == "number" then
				activeStages = cleanNum(mainSkill.activeStageCount + 1)
			end
			if maxStages == 0 and type(skillData.channelTimeMultiplier) == "number" and skillData.channelTimeMultiplier >= 1 and math.floor(skillData.channelTimeMultiplier) == skillData.channelTimeMultiplier then
				maxStages = cleanNum(skillData.channelTimeMultiplier)
			end

			local isTotem = (mainFlags.totem == true)
				or (SkillType and (skillTypesTbl[SkillType.SummonsTotem] == true or skillTypesTbl[SkillType.SummonsAttackTotem] == true or skillTypesTbl[SkillType.UsedByTotem] == true))
				or false
			local isCrossbow = (SkillType and (skillTypesTbl[SkillType.CrossbowSkill] == true or skillTypesTbl[SkillType.CrossbowAmmoSkill] == true))
				or (w1.type == "Crossbow")
				or (output.ReloadTime ~= nil and output.ReloadTime > 0)
				or (skillData.reloadTime ~= nil and skillData.reloadTime > 0)

			skillMeta.isChanneling = isChannel
			skillMeta.maxStages = maxStages
			skillMeta.activeStages = activeStages
			skillMeta.channelSpeed = cleanNum(output.ChannelSpeed)
			skillMeta.channelTime = cleanNum(output.ChannelTime)
			skillMeta.channelTimeMultiplier = cleanNumOrNil(skillData.channelTimeMultiplier)
			skillMeta.minChannelTime = cleanNumOrNil(skillData.minChannelTime)

			skillMeta.isTotem = isTotem
			skillMeta.totemLimit = cleanNum(output.ActiveTotemLimit)
			skillMeta.totemsSummoned = cleanNum(output.TotemsSummoned)
			skillMeta.totemActionSpeed = cleanNum(output.TotemActionSpeed or 1)

			skillMeta.isCrossbow = isCrossbow
			skillMeta.reloadTime = cleanNum(output.ReloadTime or skillData.reloadTime)
			skillMeta.effectiveReloadTime = cleanNum(output.EffectiveReloadTime)
			skillMeta.reloadRate = cleanNum(output.ReloadRate)
			skillMeta.shotsPerReload = cleanNum(output.BoltCount or skillData.boltCount)
			skillMeta.ammoMax = cleanNum(output.BoltCount or skillData.boltCount)
			skillMeta.effectiveBoltCount = cleanNum(output.EffectiveBoltCount)
			skillMeta.firingRate = cleanNum(output.FiringRate)
			skillMeta.totalFiringTime = cleanNum(output.TotalFiringTime)
			skillMeta.chanceToNotConsumeAmmo = cleanNum(output.ChanceToNotConsumeAmmo)
			skillMeta.chanceToReloadInstantly = cleanNum(output.ChanceToReloadInstantly)

			skillMeta.attackTime = cleanNum(skillData.attackTime)
			skillMeta.castTime = cleanNum(skillData.castTimeOverride or (grantedEff and grantedEff.castTime))
			skillMeta.repeatCount = cleanNum(output.Repeats or output.RepeatCount or 1)
			skillMeta.hitsPerUse = cleanNum(skillData.hitsPerUse or skillData.hitCount or output.TrapBatchSize or 1)
			skillMeta.hitTimeMultiplier = cleanNumOrNil(skillData.hitTimeMultiplier)
			skillMeta.hitTimeOverride = cleanNumOrNil(skillData.hitTimeOverride)
			skillMeta.cooldown = cleanNum(output.Cooldown)

			local function extractHandFull(h, bdTbl, wCfg, wData)
				if type(h) ~= "table" or next(h) == nil then return nil end
				local ar = cleanNum(wData and wData.AttackRate)
				local hBaseTime = 1.0
				if skillData.attackTime and skillData.attackTime > 0 then
					hBaseTime = cleanNum(skillData.attackTime / 1000)
				elseif ar > 0 then
					hBaseTime = 1.0 / ar
				end
				return {
					baseDamages = bdTbl,
					Speed = cleanNum(h.Speed),
					HitSpeed = cleanNum(h.HitSpeed),
					Time = cleanNum(h.Time),
					CritChance = cleanNum(h.CritChance),
					PreEffectiveCritChance = cleanNum(h.PreEffectiveCritChance),
					CritMultiplier = cleanNum(h.CritMultiplier),
					Accuracy = cleanNum(h.Accuracy),
					AccuracyHitChance = cleanNum(h.AccuracyHitChance),
					HitChance = cleanNum(h.HitChance),
					AverageHit = cleanNum(h.AverageHit),
					AverageDamage = cleanNum(h.AverageDamage),
					TotalDPS = cleanNum(h.TotalDPS),
					DpsMultiplier = cleanNum(h.DpsMultiplier),
					baseCrit = cleanNum((wData and wData.CritChance) or skillData.critChance or h.CritChance or 0),
					baseTime = hBaseTime,
					attackRate = ar,
					weaponType = tostring((wData and wData.type) or ""),
					modFlags = cleanNum(wCfg and wCfg.flags),
					kwFlags = cleanNum(wCfg and wCfg.keywordFlags),
				}
			end
			skillMeta.mainHandFull = extractHandFull(output.MainHand, baseDamages, mainSkill and mainSkill.weapon1Cfg, w1)
			skillMeta.offHandFull = extractHandFull(output.OffHand, offHandBaseDamages, mainSkill and mainSkill.weapon2Cfg, w2)

			-- Shield / shield-armour metadata (e.g. Shield Wall, shieldAttack skills)
			local shieldItem = player.itemList and player.itemList["Weapon 2"]
			skillMeta.isShieldAttack = mainFlags.shieldAttack == true
			skillMeta.shieldWallLimit = cleanNum(output.ShieldWallLimit)
			if shieldItem and shieldItem.armourData then
				local function getShieldDef(stat)
					if shieldItem.GetArmourDataValue then
						local okS, sv = pcall(shieldItem.GetArmourDataValue, shieldItem, stat, player.level)
						if okS and type(sv) == "number" then
							return cleanNum(sv)
						end
					end
					return cleanNum(shieldItem.armourData[stat])
				end
				skillMeta.shieldArmourData = {
					type = tostring(shieldItem.type or ""),
					Armour = getShieldDef("Armour"),
					Evasion = getShieldDef("Evasion"),
					EnergyShield = getShieldDef("EnergyShield"),
					Ward = getShieldDef("Ward"),
					BlockChance = cleanNum(shieldItem.armourData.BlockChance),
				}
			end

			local effDps = useFullDps and cleanNum(output.FullDPS)
				or math.max(
					cleanNum(output.CombinedDPS),
					cleanNum(output.TotalDPS) + cleanNum(output.TotalDot),
					(output.Minion and cleanNum(output.Minion.CombinedDPS)) or 0
				)
			skillMeta.dotBreakdown = {
				TotalDot = cleanNum(output.TotalDot),
				TotalDotInstance = cleanNum(output.TotalDotInstance),
				TotalDotDPS = cleanNum(output.TotalDotDPS),
				BleedDPS = cleanNum(output.BleedDPS),
				TotalBleedDPS = cleanNum(output.TotalBleedDPS),
				IgniteDPS = cleanNum(output.IgniteDPS),
				TotalIgniteDPS = cleanNum(output.TotalIgniteDPS),
				PoisonDPS = cleanNum(output.PoisonDPS),
				TotalPoisonDPS = cleanNum(output.TotalPoisonDPS),
				CausticGroundDPS = cleanNum(output.CausticGroundDPS),
				BurningGroundDPS = cleanNum(output.BurningGroundDPS),
				DecayDPS = cleanNum(output.DecayDPS),
				ImpaleDPS = cleanNum(output.ImpaleDPS),
				WithBleedDPS = cleanNum(output.WithBleedDPS),
				WithIgniteDPS = cleanNum(output.WithIgniteDPS),
				WithPoisonDPS = cleanNum(output.WithPoisonDPS),
				WithDotDPS = cleanNum(output.WithDotDPS),
				WithImpaleDPS = cleanNum(output.WithImpaleDPS),
				TotalDPS = cleanNum(output.TotalDPS),
				CombinedDPS = cleanNum(output.CombinedDPS),
				FullDPS = cleanNum(output.FullDPS),
				effectiveDPS = effDps,
			}

			local dwFlag = false
			if skillModList and skillModList.Flag then
				local okDw, dwv = pcall(skillModList.Flag, skillModList, skillCfg, "DualWielding")
				dwFlag = okDw and dwv == true
			end
			local skillAtkTimeMore = 1.0
			if skillModList and calcLib and calcLib.mod then
				local okAtm, atmv = pcall(calcLib.mod, skillModList, skillCfg, "SkillAttackTime")
				if okAtm and type(atmv) == "number" then
					skillAtkTimeMore = cleanNum(atmv)
				end
			end
			skillMeta.speedMods = {
				ActionSpeedMod = cleanNum(output.ActionSpeedMod or 1),
				HitSpeed = cleanNum(output.HitSpeed),
				Speed = cleanNum(output.Speed),
				CastRate = cleanNum(output.CastRate),
				Time = cleanNum(output.Time),
				HitTime = cleanNum(output.HitTime),
				skillDataAttackTime = cleanNum(skillData.attackTime),
				skillDataCastTime = cleanNum(skillData.castTimeOverride or (grantedEff and grantedEff.castTime)),
				mainHandTime = cleanNum(output.MainHand and output.MainHand.Time),
				offHandTime = cleanNum(output.OffHand and output.OffHand.Time),
				isDualWieldingFlag = dwFlag,
				bothWeaponAttack = mainFlags.bothWeaponAttack == true,
				combinesHitsWhenDualWielding = skillData.combinesHitsWhenDualWielding == true,
				doubleHitsWhenDualWielding = skillData.doubleHitsWhenDualWielding == true,
				attackSpeedCannotBeModified = (function()
					if skillData.attackSpeedCannotBeModified == true then return true end
					if skillModList and skillModList:Flag(skillCfg, "AttackSpeedCannotBeModified") == true then return true end
					local ss = activeEff and activeEff.statSet
					if ss and type(ss.stats) == "table" then
						for _, stName in ipairs(ss.stats) do
							if stName == "attack_speed_cannot_be_modified" then return true end
						end
					end
					return false
				end)(),
				castTimeOverridesAttackTime = skillData.castTimeOverridesAttackTime == true,
				skillAttackTimeMore = skillAtkTimeMore,
				attackSpeedMultiplier = cleanNum(skillData.attackSpeedMultiplier),
				attackSpeedFinal = cleanNum(skillData.attackSpeedFinal),
				additionalAttackTime = cleanNum(skillData.additionalAttackTime),
				totalAttackTimeFlat = cleanNum(skillModList and skillModList:Sum("BASE", skillCfg, "TotalAttackTime") or 0),
				totalCastTimeFlat = cleanNum(skillModList and skillModList:Sum("BASE", skillCfg, "TotalCastTime") or 0),
			}
		end

		local shiftOut = {}
		if type(player.damageShiftTable) == "table" then
			for _, srcDt in ipairs(dmgTypes) do
				local srcRow = player.damageShiftTable[srcDt]
				local row = {}
				for _, dstDt in ipairs(dmgTypes) do
					row[dstDt] = cleanNum(srcRow and srcRow[dstDt])
				end
				shiftOut[srcDt] = row
			end
		end

		local baselineKeys = {
			"Str", "Dex", "Int", "ReqStr", "ReqDex", "ReqInt",
			"Life", "Mana", "EnergyShield", "MaximumEnergyShield", "Ward",
			"Spirit", "SpiritUnreserved",
			"Armour", "Evasion", "MeleeEvasion", "ProjectileEvasion", "SpellEvasion", "SpellProjectileEvasion",
			"BlockChance", "BlockChanceMax", "SpellBlockChance", "SpellBlockChanceMax",
			"EffectiveBlockChance", "EffectiveSpellBlockChance",
			"DeflectChance", "DeflectionRating", "DeflectEffect",
			"FireResist", "ColdResist", "LightningResist", "ChaosResist",
			"FireResistTotal", "ColdResistTotal", "LightningResistTotal", "ChaosResistTotal",
			"FireResistOverCap", "ColdResistOverCap", "LightningResistOverCap", "ChaosResistOverCap",
			"FireResistMax", "ColdResistMax", "LightningResistMax", "ChaosResistMax",
			"TotalEHP",
			"PhysicalMaximumHitTaken", "FireMaximumHitTaken", "ColdMaximumHitTaken",
			"LightningMaximumHitTaken", "ChaosMaximumHitTaken",
			"Speed", "HitSpeed", "CastRate", "CritChance", "PreEffectiveCritChance", "CritMultiplier",
			"Accuracy", "AccuracyHitChance", "HitChance",
			"AverageDamage", "AverageHit", "TotalDPS", "TotalDot", "TotalDotDPS", "CombinedDPS", "FullDPS",
			"ManaRegen", "ManaRegenRecovery", "ManaCost",
			"LifeRegen", "LifeRegenRecovery", "EnergyShieldRegen", "EnergyShieldRegenRecovery",
			"EnergyShieldRecoveryCap",
			"PhysicalMin", "PhysicalMax", "LightningMin", "LightningMax",
			"ColdMin", "ColdMax", "FireMin", "FireMax", "ChaosMin", "ChaosMax",
			"EnemyLevel", "ArmourDefense",
			"EvadeChance", "MeleeEvadeChance", "ProjectileEvadeChance",
			"SpellEvadeChance", "SpellProjectileEvadeChance",
			"DamageTakenOnBlock",
			"totalEnemyDamageIn", "totalTakenHit", "TotalNumberOfHits",
			"NumberOfDamagingHits", "NumberOfMitigatedDamagingHits",
			"ConfiguredNotHitChance", "ConfiguredDamageChance",
			"ConfiguredEvadeChance", "EnemyCritChance", "EnemyCritEffect",
			"PhysicalTakenHit", "FireTakenHit", "ColdTakenHit", "LightningTakenHit", "ChaosTakenHit",
			"PhysicalTotalHitPool", "FireTotalHitPool", "ColdTotalHitPool", "LightningTotalHitPool", "ChaosTotalHitPool",
			"PhysicalDamageReduction", "PhysicalDamageReductionMax",
			"PhysicalEnemyOverwhelm",
			"PhysicalResistTakenHitMulti", "FireResistTakenHitMulti", "ColdResistTakenHitMulti",
			"LightningResistTakenHitMulti", "ChaosResistTakenHitMulti",
			"PhysicalAfterReductionTakenHitMulti", "FireAfterReductionTakenHitMulti",
			"ColdAfterReductionTakenHitMulti", "LightningAfterReductionTakenHitMulti",
			"ChaosAfterReductionTakenHitMulti",
			"PhysicalEnemyDamage", "FireEnemyDamage", "ColdEnemyDamage", "LightningEnemyDamage", "ChaosEnemyDamage",
			"PhysicalEnemyDamageMult", "FireEnemyDamageMult", "ColdEnemyDamageMult", "LightningEnemyDamageMult", "ChaosEnemyDamageMult",
			"PhysicalEnemyPen", "FireEnemyPen", "ColdEnemyPen", "LightningEnemyPen", "ChaosEnemyPen",
			"PhysicaltakenFlat", "FiretakenFlat", "ColdtakenFlat", "LightningtakenFlat", "ChaostakenFlat",
			"PhysicalEnergyShieldBypass", "FireEnergyShieldBypass", "ColdEnergyShieldBypass", "LightningEnergyShieldBypass", "ChaosEnergyShieldBypass",
			"PhysicalEffectiveAppliedArmour", "FireEffectiveAppliedArmour", "ColdEffectiveAppliedArmour", "LightningEffectiveAppliedArmour", "ChaosEffectiveAppliedArmour",
			"Gear:Armour", "Gear:Evasion", "Gear:EnergyShield", "Gear:Ward",
			"VaalArcticArmourMitigation", "anyRecoup", "preventedLifeLossTotal",
			"SpellSuppressionChance", "SpellSuppressionEffect",
			"ActionSpeedMod", "CullMultiplier", "ReservationDpsMultiplier",
			"MinionCombinedDPS",
		}
		local baseline = {}
		for _, k in ipairs(baselineKeys) do
			baseline[k] = cleanNum(output[k])
		end
		baseline.EnemyLevel = cleanNum(env.enemyLevel or output.EnemyLevel or 82)
		baseline.EnemyPhysicalHitDamage = cleanNum(output.PhysicalEnemyDamage)
		baseline.EnemyFireHitDamage = cleanNum(output.FireEnemyDamage)
		baseline.EnemyColdHitDamage = cleanNum(output.ColdEnemyDamage)
		baseline.EnemyLightningHitDamage = cleanNum(output.LightningEnemyDamage)
		baseline.EnemyChaosHitDamage = cleanNum(output.ChaosEnemyDamage)
		baseline.GearArmour = cleanNum(output["Gear:Armour"])
		baseline.GearEvasion = cleanNum(output["Gear:Evasion"])
		baseline.GearEnergyShield = cleanNum(output["Gear:EnergyShield"])
		baseline.GearWard = cleanNum(output["Gear:Ward"])
		baseline.MindOverMatter = (player.modDB:Sum("BASE", nil, "DamageTakenFromManaBeforeLife") or 0) > 0 or (output.MindOverMatter or 0) > 0
		baseline.ChaosInoculation = output.ChaosInoculation == true or player.modDB:Flag(nil, "ChaosInoculation") == true
		baseline.ChaosNotDoubleESDamage = player.modDB:Flag(nil, "ChaosNotDoubleESDamage") == true
		baseline.CannotHaveES = player.modDB:Flag(nil, "CannotHaveES") == true
		baseline.IronReflexes = player.modDB:Flag(nil, "IronReflexes") == true
		baseline.AnyTakenReflect = player.modDB:Flag(nil, "AnyTakenReflect") == true or safeNum(output.AnyTakenReflect) > 0
		baseline.MinionCombinedDPS = (output.Minion and cleanNum(output.Minion.CombinedDPS)) or 0
		baseline.damageShiftTable = shiftOut

		-- Exact ResistMax evaluated from player.modDB matching CalcDefence.lua:954-1008
		do
			local maxResistCap = (data and data.misc and data.misc.MaxResistCap) or 90
			local isElem = { Fire = true, Cold = true, Lightning = true, Chaos = false }
			local highestElemResistMax = 0
			local useHighest = player.modDB:Flag(nil, "ElementalResistMaxIsHighestResistMax") == true
			if useHighest then
				for _, elem in ipairs({ "Fire", "Cold", "Lightning" }) do
					local rm = player.modDB:Override(nil, elem .. "ResistMax")
						or math.min(maxResistCap, player.modDB:Sum("BASE", nil, elem .. "ResistMax", "ElementalResistMax"))
					if rm > highestElemResistMax then
						highestElemResistMax = rm
					end
				end
			end
			local blockMaxBonus = 0
			if player.modDB:Flag(nil, "MaxBlockChanceModsApplyMaxResist") then
				blockMaxBonus = player.modDB:Override(nil, "BlockChanceMax") and 0 or cleanNum(player.modDB:Sum("BASE", nil, "BlockChanceMax"))
			end
			for _, elem in ipairs({ "Fire", "Cold", "Lightning", "Chaos" }) do
				local rm
				if isElem[elem] and useHighest then
					rm = highestElemResistMax
				else
					rm = player.modDB:Override(nil, elem .. "ResistMax")
						or math.min(maxResistCap, player.modDB:Sum("BASE", nil, elem .. "ResistMax", isElem[elem] and "ElementalResistMax" or nil) + blockMaxBonus)
				end
				local intRm = math.modf(cleanNum(rm))
				baseline[elem .. "ResistMax"] = cleanNum(intRm)
			end
		end

		-- Per-slot Gear:* defence bases and body-armour / conversion flags matching CalcDefence.lua:1256-1430
		do
			local slotDefences = {}
			local defenceSlots = { "Helmet", "Gloves", "Boots", "Body Armour", "Weapon 2", "Weapon 3" }
			for _, slotName in ipairs(defenceSlots) do
				local item = player.itemList and player.itemList[slotName]
				if item and item.armourData then
					local function getDefVal(stat)
						if item.GetArmourDataValue then
							local okV, val = pcall(item.GetArmourDataValue, item, stat, player.level)
							if okV and type(val) == "number" then
								return cleanNum(val)
							end
						end
						return cleanNum(item.armourData[stat])
					end
					slotDefences[slotName] = {
						Armour = getDefVal("Armour"),
						Evasion = getDefVal("Evasion"),
						EnergyShield = getDefVal("EnergyShield"),
						Ward = getDefVal("Ward"),
						BlockChance = cleanNum(item.armourData.BlockChance),
					}
				end
			end
			baseline.slotDefences = slotDefences

			local itemSlotNames = {}
			if type(player.itemList) == "table" then
				for slotName, item in pairs(player.itemList) do
					if item ~= nil then
						itemSlotNames[#itemSlotNames + 1] = tostring(slotName)
					end
				end
				table.sort(itemSlotNames)
			end
			baseline.itemSlotNames = itemSlotNames

			baseline.DoubleBodyArmourDefence = player.modDB:Flag(nil, "DoubleBodyArmourDefence") == true
			baseline.HalfBodyArmour = player.modDB:Flag(nil, "HalfBodyArmour") == true
			baseline.Unbreakable = player.modDB:Flag(nil, "Unbreakable") == true
			baseline.ConvertBodyArmourArmourEvasionToWard = player.modDB:Flag(nil, "ConvertBodyArmourArmourEvasionToWard") == true
			baseline.BodyArmourArmourEvasionToWardPercent = cleanNum(player.modDB:Sum("BASE", nil, "BodyArmourArmourEvasionToWardPercent"))
			baseline.ConvertArmourESToLife = player.modDB:Flag(nil, "ConvertArmourESToLife") == true
			baseline.EnergyShieldToWard = player.modDB:Flag(nil, "EnergyShieldToWard") == true
			baseline.ArmourESRecoveryCap = player.modDB:Flag(nil, "ArmourESRecoveryCap") == true
			baseline.EvasionESRecoveryCap = player.modDB:Flag(nil, "EvasionESRecoveryCap") == true
			baseline.ShieldBlockChance = cleanNum(output.ShieldBlockChance)
			baseline.BlockEffect = cleanNum(output.BlockEffect)
		end

		-- PoE2 elemental armour application & TotalEHP inputs matching CalcDefence.lua:2624-2645, 3364-3545
		do
			local isElem = { Physical = false, Lightning = true, Cold = true, Fire = true, Chaos = false }
			local effectiveAppliedArmour = {}
			local elemArmourPct = (not player.modDB:Flag(nil, "ArmourDoesNotApplyToElementalDamageTaken"))
				and cleanNum(player.modDB:Sum("BASE", nil, "ArmourAppliesToElementalDamageTaken")) or 0
			local armourAppliesTo = {
				Elemental = elemArmourPct,
				ArmourDefendNonPhysical = cleanNum(player.modDB:Sum("BASE", nil, "ArmourDefendNonPhysical")),
			}
			local evasionAppliesTo = {}
			local energyShieldAppliesTo = {}
			for _, dt in ipairs(dmgTypes) do
				effectiveAppliedArmour[dt] = cleanNum(output[dt .. "EffectiveAppliedArmour"])
				local pct = 0
				if not player.modDB:Flag(nil, "ArmourDoesNotApplyTo" .. dt .. "DamageTaken") then
					pct = cleanNum(player.modDB:Sum("BASE", nil, "ArmourAppliesTo" .. dt .. "DamageTaken"))
				end
				if isElem[dt] then
					pct = pct + elemArmourPct
				end
				armourAppliesTo[dt] = pct
				evasionAppliesTo[dt] = (not player.modDB:Flag(nil, "EvasionDoesNotApplyTo" .. dt .. "DamageTaken"))
					and cleanNum(player.modDB:Sum("BASE", nil, "EvasionAppliesTo" .. dt .. "DamageTaken")) or 0
				energyShieldAppliesTo[dt] = (not player.modDB:Flag(nil, "EnergyShieldDoesNotApplyTo" .. dt .. "DamageTaken"))
					and cleanNum(player.modDB:Sum("BASE", nil, "EnergyShieldAppliesTo" .. dt .. "DamageTaken")) or 0
			end
			baseline.effectiveAppliedArmour = effectiveAppliedArmour
			baseline.armourAppliesTo = armourAppliesTo
			baseline.evasionAppliesTo = evasionAppliesTo
			baseline.energyShieldAppliesTo = energyShieldAppliesTo

			local enemyEleResist = {}
			for _, elem in ipairs({ "Fire", "Cold", "Lightning", "Chaos" }) do
				enemyEleResist[elem] = cleanNum(enemyDB and enemyDB:Sum("BASE", nil, elem .. "Resist", isElem[elem] and "ElementalResist" or nil) or 0)
			end
			local lifeRes = cleanNum(output.LifeReserved)
			local manaRes = cleanNum(output.ManaReserved)
			local spiritRes = cleanNum(output.SpiritReserved)
			baseline.ehpDetails = {
				totalEnemyDamageIn = cleanNum(output.totalEnemyDamageIn),
				totalTakenHit = cleanNum(output.totalTakenHit),
				TotalNumberOfHits = cleanNum(output.TotalNumberOfHits),
				NumberOfDamagingHits = cleanNum(output.NumberOfDamagingHits),
				NumberOfMitigatedDamagingHits = cleanNum(output.NumberOfMitigatedDamagingHits),
				ConfiguredNotHitChance = cleanNum(output.ConfiguredNotHitChance),
				ConfiguredDamageChance = cleanNum(output.ConfiguredDamageChance),
				ConfiguredEvadeChance = cleanNum(output.ConfiguredEvadeChance),
				SpellSuppressionChance = cleanNum(output.SpellSuppressionChance),
				SpellSuppressionEffect = cleanNum(output.SpellSuppressionEffect),
				EffectiveSpellSuppressionChance = cleanNum(output.EffectiveSpellSuppressionChance),
				anyRecoup = cleanNum(output.anyRecoup),
				preventedLifeLossTotal = cleanNum(output.preventedLifeLossTotal),
				DamageTakenOnBlock = cleanNum(output.DamageTakenOnBlock),
				BlockEffect = cleanNum(output.BlockEffect),
				EffectiveBlockChance = cleanNum(output.EffectiveBlockChance),
				EffectiveProjectileBlockChance = cleanNum(output.EffectiveProjectileBlockChance),
				EffectiveSpellBlockChance = cleanNum(output.EffectiveSpellBlockChance),
				EffectiveSpellProjectileBlockChance = cleanNum(output.EffectiveSpellProjectileBlockChance),
				DeflectChance = cleanNum(output.DeflectChance),
				DeflectEffect = cleanNum(output.DeflectEffect),
				AvoidAllDamageFromHitsChance = cleanNum(output.AvoidAllDamageFromHitsChance),
				AvoidPhysicalDamageChance = cleanNum(output.AvoidPhysicalDamageChance),
				AvoidFireDamageChance = cleanNum(output.AvoidFireDamageChance),
				AvoidColdDamageChance = cleanNum(output.AvoidColdDamageChance),
				AvoidLightningDamageChance = cleanNum(output.AvoidLightningDamageChance),
				AvoidChaosDamageChance = cleanNum(output.AvoidChaosDamageChance),
				AvoidProjectilesChance = cleanNum(output.AvoidProjectilesChance),
				specificTypeAvoidance = output.specificTypeAvoidance == true,
				AttackDodgeChance = cleanNum(output.AttackDodgeChance),
				SpellDodgeChance = cleanNum(output.SpellDodgeChance),
				LifeOnBlock = cleanNum(output.LifeOnBlock),
				ManaOnBlock = cleanNum(output.ManaOnBlock),
				EnergyShieldOnBlock = cleanNum(output.EnergyShieldOnBlock),
				EnergyShieldOnSpellBlock = cleanNum(output.EnergyShieldOnSpellBlock),
				WardOnBlock = cleanNum(output.WardOnBlock),
				EnergyShieldOnSuppress = cleanNum(output.EnergyShieldOnSuppress),
				LifeOnSuppress = cleanNum(output.LifeOnSuppress),
				DisableEHPGainOnBlock = (env.configInput and env.configInput.DisableEHPGainOnBlock == true) or false,
				EHPUnluckyWorstOf = cleanNum((env.configInput and env.configInput.EHPUnluckyWorstOf) or 1),
				BlockedDamageDoesntBypassES = player.modDB:Flag(nil, "BlockedDamageDoesntBypassES") == true,
				EnemyCritChance = cleanNum(output.EnemyCritChance),
				EnemyCritEffect = cleanNum(output.EnemyCritEffect),
				EnergyShieldRecoveryCap = cleanNum(output.EnergyShieldRecoveryCap),
				lifeReserved = lifeRes,
				lifeReservedPercent = cleanNum(output.LifeReservedPercent),
				lifeUnreserved = cleanNum(output.LifeUnreserved),
				lifeRecoverable = cleanNum(output.LifeRecoverable),
				manaReserved = manaRes,
				manaReservedPercent = cleanNum(output.ManaReservedPercent),
				manaUnreserved = cleanNum(output.ManaUnreserved),
				spiritReserved = spiritRes,
				spiritReservedPercent = cleanNum(output.SpiritReservedPercent),
				spiritUnreserved = cleanNum(output.SpiritUnreserved),
				enemyEleResist = enemyEleResist,
				ArmourRatio = cleanNum((data and data.misc and data.misc.ArmourRatio) or 10),
				AvoidChanceCap = cleanNum((data and data.misc and data.misc.AvoidChanceCap) or 75),
				enemyLevel = cleanNum(env.enemyLevel or output.EnemyLevel or 82),
				damageCategoryConfig = tostring((env.configInput and env.configInput.enemyDamageType) or "Average"),
			}
		end

		local rawOutputs = {}
		for k, v in pairs(output) do
			local tk = type(k)
			local tv = type(v)
			if tk == "string" then
				if tv == "number" and v == v and v ~= math.huge and v ~= -math.huge then
					rawOutputs[k] = v
				elseif tv == "boolean" then
					rawOutputs[k] = v
				end
			end
		end
		baseline.rawOutputs = rawOutputs

		local keystones = {}
		if build.spec and build.spec.allocNodes then
			for _, node in pairs(build.spec.allocNodes) do
				if node and node.type == "Keystone" and node.name then
					keystones[#keystones + 1] = tostring(node.name)
				end
			end
		end
		table.sort(keystones)

		local activeFlasks = 0
		if build.itemsTab and build.itemsTab.activeFlask then
			for _, v in pairs(build.itemsTab.activeFlask) do
				if v then activeFlasks = activeFlasks + 1 end
			end
		end
		local hasTimelessJewel = false
		if build.itemsTab and build.itemsTab.items then
			for _, item in pairs(build.itemsTab.items) do
				if item and item.name and (item.name:find("Timeless", 1, true) or item.name:find("Heroic Tragedy", 1, true) or item.name:find("Undying Hate", 1, true)) then
					hasTimelessJewel = true
				end
			end
		end
		local exoticFlags = {
			hasTriggers = mainFlags.triggered == true or (skillData.triggerRate ~= nil),
			hasMinions = mainFlags.minion == true or ((output.Minion and safeNum(output.Minion.CombinedDPS) or 0) > 0),
			hasCharges = (cleanNum(multipliers.PowerCharge) > 0) or (cleanNum(multipliers.FrenzyCharge) > 0) or (cleanNum(multipliers.EnduranceCharge) > 0),
			activeFlasks = activeFlasks,
			hasRage = cleanNum(multipliers.Rage) > 0,
			hasTimelessJewel = hasTimelessJewel,
			weaponSet = cleanNum(build.spec and build.spec.activeWeaponSet or 1),
			statOverflow = statOverflow,
			hasConversion = false,
			hasKeystones = #keystones > 0,
			hasAilments = (mainFlags.ignite == true) or (mainFlags.bleed == true) or (mainFlags.poison == true),
		}
		for _, dt in ipairs(dmgTypes) do
			if convOut[dt].mult < 0.9999 then
				exoticFlags.hasConversion = true
			end
		end

		local candidateNodes = nil
		if params.includeNodes ~= nil and build.spec and build.spec.nodes then
			candidateNodes = {}
			local allocNodes = build.spec.allocNodes or {}
			local function encodeNode(nid, node)
				if not node then return end
				local mods = {}
				local ml = node.modList
				if type(ml) == "table" then
					for i = 1, #ml do
						local sm = serializeMod(ml[i])
						if sm then mods[#mods + 1] = sm end
					end
				end
				candidateNodes[tostring(nid)] = {
					id = tonumber(nid) or nid,
					name = tostring(node.name or ""),
					type = tostring(node.type or "Normal"),
					isKeystone = node.type == "Keystone" or node.ks == true,
					isJewelSocket = node.type == "Socket" or node.isJewelSocket == true,
					isNotable = node.type == "Notable" or node.notable == true,
					isAttribute = node.isAttribute == true,
					isMastery = node.type == "Mastery",
					isAllocated = allocNodes[nid] ~= nil,
					mods = mods,
				}
			end
			if params.includeNodes == "all" then
				for nid, node in pairs(build.spec.nodes) do
					if type(nid) == "number" then
						encodeNode(nid, node)
					end
				end
			elseif type(params.includeNodes) == "table" then
				for _, rawNid in ipairs(params.includeNodes) do
					local nid = tonumber(rawNid) or rawNid
					encodeNode(nid, build.spec.nodes[nid])
				end
			end
		end

		local candidateMods = nil
		if type(params.includeCandidateModLines) == "table" and modLib and modLib.parseMod then
			candidateMods = {}
			for _, rawLine in ipairs(params.includeCandidateModLines) do
				local line = tostring(rawLine or "")
				local parsed, extra = modLib.parseMod(line)
				local mods = {}
				local unsup = (extra ~= nil and extra ~= "")
				if type(parsed) == "table" then
					for i = 1, #parsed do
						local sm = serializeMod(parsed[i])
						if sm then
							mods[#mods + 1] = sm
							if sm.unsupported then unsup = true end
						end
					end
				else
					unsup = true
				end
				candidateMods[#candidateMods + 1] = {
					line = line,
					extra = extra ~= nil and tostring(extra) or nil,
					unsupported = unsup,
					mods = mods,
				}
			end
		end

		snapshot = {
			ok = true,
			elapsedMs = math.floor((os.clock() - t0) * 1000 + 0.5),
			statNames = statNames,
			sourceNames = sourceNames,
			playerMods = playerMods,
			enemyMods = enemyMods,
			skillMods = skillMods,
			modFlags = cleanNum(skillCfg.flags),
			keywordFlags = cleanNum(skillCfg.keywordFlags),
			skillMeta = skillMeta,
			conditions = conditions,
			enemyConditions = enemyConditions,
			multipliers = multipliers,
			enemyMultipliers = enemyMultipliers,
			baseline = baseline,
			keystones = keystones,
			exoticFlags = exoticFlags,
		}
		if candidateNodes ~= nil then
			snapshot.candidateNodes = candidateNodes
		end
		if candidateMods ~= nil then
			snapshot.candidateMods = candidateMods
		end
	end)

	if not ok or not snapshot then
		return dkjson.encode({ ok = false, error = "ENGINE_EXPORT_MODDB_SNAPSHOT failed: " .. tostring(err) })
	end
	return dkjson.encode(snapshot)
end
