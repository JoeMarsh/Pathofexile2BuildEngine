# T15 map bosses and rare monster modifiers

This note answers two questions for the T15 map model. How many bosses and extra uniques can a map have? Which modifiers do rare monsters roll at level 79 to 80? It is a research note only. Nothing here changes the simulator or the registry, and nothing here earns training or ranking credit.

"The file states" means a client record says it. "I infer" means I worked it out. Files show what can happen, not how often.

One part has been applied since. Speed, attack time and damage of ordinary monsters, rares and map bosses in the simulator now come from the same client tables (rule `map_monster_contact`). Each skill's damage was read with `scripts/client_files.mjs` and weighted by the packs of 148 maps. The number of packs in a map, the time monsters wait between attacks and the extra uniques below are still assumptions or missing.

## Short answers

- **Bosses.** 98 ordinary maps are placed on the 1.0 Atlas. 94 list one map boss and 4 list two. Two more, Mausoleum and Ghetto, list one boss that summons a second unique with its own life bar.
- **Extra uniques.** Rogue exiles, summoning circles, tablets, map content icons, Delirium, Abyssal Depths and Atlas passives can all add uniques that are not map bosses. The footage extras all match one of these.
- **Rare modifiers.** 71 monster modifiers can roll at level 79 to 80: 36 prefixes and 35 suffixes. The file states that rares have "up to 4 by default" and that magic monsters normally have one.
- **Not in the files.** The real roll weights, the usual number of modifiers and the trigger rules are server-side.

## Client build and how it was read

| Item | Value |
|---|---|
| Steam build | 27491293, as expected. `game_index.py info` matched the installed client |
| Local index | 231,145 rows, schema version 7, `index_bytes` 142300195 |
| Schema SHA-256 | `232de549d8cc2851cd1d96be8591c9316722b0f517d765c6a949d35465ec1623` |
| Engine commit | `f606a7f7` |

The local index has no area or monster tables. I read the same client files with `pathofexile-dat` 15.2.0 into the scratch folder and left the index alone. Of 1,002 tables, two had a column width mismatch (`EndgameMapContentVisualIdentity`, `MapPins`). Neither is used here.

Monster behaviour scripts (`.ais`) and server scripts (`.ots`) are not in the client. I searched all 5.03 million paths and found none. Client object files (`.ot`) are present.

## Which maps are in use

`EndgameMaps` links each map to a `WorldAreas` row. `WorldAreas.Bosses_MonsterVarietiesKeys` lists its bosses.

Two columns have no name in the schema, so their meaning is my guess. I tested both.

| Column | Meaning I use | Test |
|---|---|---|
| `EndgameMaps` column 9 | Kind of map. 0 is ordinary, 5 citadel, 6 tower, 7 hidden | The groups line up with the named citadels, towers and hidden maps |
| `EndgameMapLocations` column 5 | Placement weight for each biome | Its length matches the `Biomes` list in 262 of 310 rows. The ten maps that patch 1.0.0c brought back all have a positive weight. Ten other new maps that the patch does not name all have weight 0 |

I count an ordinary map as in use when it has a positive placement weight. That gives 97 maps of kind 0. `MapPrecipice` has kind 14 but a positive weight, so I include it. The total is 98 map ids with 89 distinct names.

**Doubtful, left out.** These have weight 0: Ashlands, Crossing, Chateau, Catacombs, Asylum, Docks, Domes, Archives, Circuit, Amphitheatre, Mortuary, Inferno, Vaal Village, Outlands, The Monument, Chasm, Orbala's Crossing and Swarm. Inferno and Vaal Village have a placeholder boss marked unused. Weight 0 does not mean unused for towers and citadels, which are placed in another way.

## Maps with more than one boss

### Two bosses on the area list

| Map | Bosses | `MonsterVarieties` ids | Life multiplier each |
|---|---|---|---|
| Sulphuric Caverns (`MapSulphuricCaverns`) | The Bone Colossus and Lord of the Pit | `MastodonBossMAP`, `BoneCultist_NecromancerBossMAP` | 188% |
| Woodland (`MapWoodland`) | Murtagh and Colm | `SwollenMillerBossMAPDuo_`, `SwollenMillerBossMAPDuo2_` | 313% |
| Razed Fields (`MapRazedFields`) | Elvara and Rael | `IgnagdukBogWitchHagBattleMap2`, `UrchinHagBossHagBattleMap2` | 150% |
| Arid Plains (`MapAridPlains`) | Akthi and Anundr | `ShakariDuoMAP_`, `DevourerBossDuoHeadMAP_` | 200% |

The usual single map boss has a 250% life multiplier. The range is 250% to 350%, apart from the Core of the Blight at 100%.

These four maps are 4 of 98 by count. If the unnamed weight is a simple relative weight, they are about 6% of placement weight in the two main sets and none of the third. How the server uses the sets is unknown.

### One boss listed, second unique summoned

The area list can understate a fight. I read the object files of all 101 listed boss records and looked for other life-bar monsters that they load.

| Map | Listed boss | Second unique | Evidence | Confidence |
|---|---|---|---|---|
| Mausoleum | Core of the Blight, 100% life | Ravaging Blightfiend (`PrimordialBlightBossMAP_`), 288% life | The Core has the skill `EASPrimordialBlightedCoreSummonBoss`. Its object file loads `PrimordialBlightBoss` | High that a second stage exists |
| Ghetto | Margot, the Castrator, 281% life | The Unwanted (`BabyBoss_MAP`), 150% life | Margot has `EASMidwifeSummonBabies1` and `EASMidwifeSummonBabies2`. Her object file loads `BabyBoss__` | Medium. No outside source confirms it |
| Necropolis | Tycho | Asinia, apparition with a life bar | Object file only | Low that it is a full second fight |
| Epitaph, Grimhaven | Saphira | Draven, apparition with a life bar | Object file and `EASWifeSummon90` | Low. The Epitaph footage notes name only Saphira |
| Colony | Chetza | Plagueling, 38% life, life bar | Summon skills and object file | Minor add |
| Trenches | Gorian | A second Gorian record, `MudBurrowerHeadBossMAP_clone_` | The record exists. Nothing I found links it to this map | Doubtful |
| Mezzanine | Acheron | `TwilightOrderHighPriestBossDemonClone` | A summon skill and an unnamed clone record | Doubtful |

### Special maps

| Map | Bosses listed | Reading |
|---|---|---|
| Jade Isles (`MapUberBoss_JadeCitadel`) | Three Manoki records: Chosen, Fevered, Defiled | Forms of one boss. Each file loads the later forms |
| Iron Citadel | Count Geonor and Geonor, the Putrid Wolf | Two forms |
| Stone Citadel | Doryani and Doryani's Triumph | Two forms |
| Copper Citadel | Jamanra | One |
| Alpine Ridge tower | Ignatia and Gelida | Two |
| Five `MapPrecursorTower` maps | Precursor Displacer and Precursor Extractor | Two |
| Lost Towers, Sinking Spire, Mesa, Bluff | One each | One |
| Hive Colony (`ChayulaLeague_TowerBoss`) | It That Was Tul and It That Was Esh | Two |
| Lazarin Castle, Morukoa Castle | Rithva, Laukoto | One each |
| Derelict Mansion, Sealed Vault (hidden maps) | Varloch and Avelyne, Ytzara and Maztli | Two |
| Sacred Reservoir (hidden map) | Zahmir | One listed. His object file also loads a clone with a life bar |

The files do not say whether listed bosses fight at the same time. The Sulphuric Caverns footage shows both life bars together.

### Trying to break this

- The first pass, from area lists alone, missed Mausoleum and Ghetto. The object file scan found them.
- Campaign areas have the same gap. The Act 5 areas that use these two bosses also list one boss.
- An older rule says only some maps have a boss. It is out of date. `KeywordPopups` row `MapBoss` states "Endgame Maps each contain a Map Boss".
- [PoE2DB's map list](https://poe2db.tw/us/Waystones) shows the same four ordinary pairs and no others. PoE2DB also reads client files, so this is only a partial check.
- [GGG's 0.5.0b Hotfix 7 notes](https://www.pathofexile.com/forum/view-thread/3940858) fix a bug about killing Akthi before Anundr in the Arid Plains map. That confirms one pair without using the tables.

## Other sources of extra uniques

All rows below are stated in the client. Whether a given map gets one is decided by the server.

| Source | Record | Effect |
|---|---|---|
| Base map chance | `WorldAreaLeagueChances` row `Maps` | `StoneCirclesChance` is 4. An unnamed column is 6 and is probably rogue exiles, by elimination. The unit is not named. I read both as percent |
| Rogue exiles | `RogueExiles` | 17 rows, 14 with usable names |
| Exile tablet | `TowerAdditionalExile1` | `map_spawn_extra_exiles` 1 |
| Summoning circle tablet | `TowerAdditionalStoneCircle` | `map_num_extra_stone_circles` 1 |
| Chance tablets | `TowerAdditionalExileChance`, `TowerStoneCircleChance` | 70 to 100% increased chance |
| League boss tablets | `TowerDeliriumBossChance`, `TowerBreachBossChance`, `TowerIncursionBossChance`, `TowerExpeditionFrozenBosses` | More league bosses |
| Map icons for exiles and circles | `EndgameMapContent` rows `RogueExileHuntingGrounds`, `RogueExileTwin`, `StoneCircleExtras`, `StoneCircleDoubleBoss`, `OneOfAll` | 1 to 3 extra encounters. Some are doubled |
| Power Struggle icon | `MapBossesInArea` | Replaces 3 rares with random map bosses |
| Eight "Domain of" icons | `ConquerorsAdditionalPacksCrowbell` and seven others | One extra standalone boss each |
| Abyssal Depths icon | `AbyssDepths` | `map_contains_abyss_depths`. The help text says it can lead to a powerful boss fight |
| Atlas passives | `YellowBiomeNotable5_`, `YellowRogueExilesNotable`, `WhiteStoneCircleNotable` | 15% that one swamp rare becomes a map boss, 10% paired exiles, 10% double circle boss |
| Atlas class passive | `HildaKeystone10` | 25% that one rare and 5% that three rares become map bosses |
| Delirium fog | `KeywordPopups` and the Delirium boss records | Demons and Delirium bosses can appear |

`StandaloneBosses` has 78 rows. I infer that it is the pool for random and summoned bosses.

A powerful map boss is not an extra boss. It is a stronger version of the normal one. The Overseer tablet sets it through `map_contains_powerful_map_boss`. `EndgameMapConstants.PowerfulMapBossChance` is 2000, which I read as 20%.

## How many modifiers monsters get

| Monster | What the client states | Where |
|---|---|---|
| Magic | Normally a single modifier | `KeywordPopups` row `MonsterModifiers` |
| Rare | "up to 4 by default" | Same row |
| Rare with Atlas passives | Maximum +1 from each of two passives, so 6 | `WhiteUpgradedRaresGeneric1` and `2`, both on the current Atlas tree |
| Minions of a rare | One modifier from each rare in the pack | `KeywordPopups` rows 710 and 743 |
| Abyssal Depths rares | All have an Abyssal modifier. The last one also has a Lichborn modifier | `KeywordPopups` row 606 |

The same text says that modifier chance raises the number a rare can have. Each modifier above 4 needs twice as much chance. Essences, Azmeri Spirits and Delirium add their own modifiers on top.

Sources of extra modifier chance:

- Five waystone modifier groups give 18 to 25% more: `MapMonsterDamageIncrease`, `MapMonsterLifeIncrease`, `MapMonsterArmoured`, `MapMonsterArmourBreak` and `MapMonstersBaseSelfCriticalMultiplier`.
- The tablet modifier `TowerMonsterRarityIncrease1` gives 15 to 20%.
- `HildaKeystone1` gives 25%.
- `MapRareMonstersAdditionalModifier1` and `TowerRareAdditionalModChance` have weight 0, so they do not roll.

**The normal count is not in the client.** The minimum and the odds of 2, 3 or 4 are server-side. One hint points to a minimum of 2. The passive `AtlasRareMonsterModifiersMin1` adds 1 to the minimum and prints "at least 3". That passive is not on the current Atlas tree, so this is weak evidence.

Three and four modifiers do happen in maps. [GGG's 0.2.0 notes](https://www.pathofexile.com/forum/view-thread/3740562) say they "increased the chances for Rare monsters to have 3 or 4 Modifiers in Maps". They give no numbers, and that patch is older than 1.0.

Magic monsters can roll any of the 35 suffixes if their tags allow it, but only 7 of the 36 prefixes. These are the three "Periodically unleashes" rows, both Shroud Walker rows and both Proximal Tangibility rows.

## Rare modifiers in use at level 79 to 80

A row counts as in use when all of these hold in `Mods`:

- `Domain` is 3 (monster) and `GenerationType` is 1 (prefix) or 2 (suffix).
- `Level` is at most 79 and `MaxLevel` is at least 80.
- At least one spawn weight is above 0.
- The id does not start with `PlayerMonster`, which marks copies for player minions.

The same 71 rows are open at level 79 and level 80. All of them have `MaxLevel` 100.

**Weights.** Every one of the 71 has client weight 1. Across all 18,698 `Mods` rows the client holds only 0 and 1, so these are on or off flags. The real weights are not in the client.

**Exclusions.** The prefixes fall into 17 families and the suffixes into 32. I infer that a monster cannot have two from one family, as with item modifiers. That allows only one of the 12 aura prefixes. The only family on both sides is `MonsterModGroundEffect`, so a "Periodically unleashes" prefix should not appear with a Trail suffix.

### Prefixes that add damage

"Level 1 value" is the client value. "At 79" is my projection. It uses the Path of Building spell scaling formula, which matched all 12 multi-level rows of `MonsterModMagmaBarrier` and its player copy. The other skills have only a level 1 row, so scaling them with monster level is an assumption. The figures leave out rarity, map modifiers, resistances and the 67% damage value on the helper monsters.

| On-screen name | `Mods` ids | Effect class | Skill and stats | Level 1 value | At 79 |
|---|---|---|---|---:|---:|
| Periodic Fire, Cold, Lightning Explosions | `MonsterFlameBeacons1`, `MonsterFrostBeacons1`, `MonsterLightningBeacons1` | Repeated area hit, 8 s cooldown | `GSMonsterModsOnDeathFireExplosion` and the Cold and Lightning versions. `spell_minimum_base_fire_damage` and equivalents, `is_area_damage` | 28 to 42, lightning 17 to 52 | 950 to 1,430, lightning 580 to 1,770 |
| Periodically unleashes Fire, Ice, Lightning | `MonsterBurningGroundOnDeath1`, `MonsterChilledGroundOnDeath1`, `MonsterShockedGroundOnDeath1` | Repeated area hit plus 6 s ground, 10 s cooldown | `GSMonsterModBurningGroundNova`, `GSMonsterModChillGroundNova`, `GSMonsterModShockedGroundNova`. Burning ground uses `base_fire_damage_to_deal_per_minute` | 13 to 20, 12 to 18, 8 to 25. Burning 220 a minute | 440 to 680, 410 to 610, 270 to 850. Burning about 125 a second |
| Conjures Lightning Storms | `MonsterLightningStorms1` | Repeated area hit, 3.25 s cooldown | `GSMonsterModLightningStorm` | 7 to 22 | 240 to 750 |
| Conjures Flamewalls | `MonsterFlamewaller1` | Area hazard, 10 s cooldown | `GTMonsterModFlamewaller`, `SOMonsterModFlamewaller` | Not in client | Unknown |
| Explodes Nearby Corpses | `MonsterCorpseExploder1` | Delayed area hit, 0.6 s cooldown | `MonsterDetonateDeadArchnemesis`, also `corpse_explosion_monster_life_%` 1 | 16 to 23 | 540 to 780 plus corpse life |
| Volatile Plants, and the empowering version | `MonsterVolatilePlants1`, `MonsterVolatilePlants2` | Delayed area hit from chasing orbs, 10 s cooldown | `MonsterModPlantVolatile`, `MonsterModPlantVolatile2`. `spell_minimum_base_chaos_damage` | 12 to 18, 15 to 22 | 410 to 610, 510 to 750 |
| Volatile Crag, and the empowering version | `MonsterVolatileRocks1`, `MonsterVolatileRocks2` | Delayed area hit | `GSMonsterModVolatileRockExplode`, `GSMonsterModVolatileRockExplode2` | 19 to 28 | 650 to 950 |
| Lightning Mirages When Hit | `MonsterLightningMirage2` | Extra area hits when you hit it, 2 s cooldown | `GSMonsterModLightningMirageAOE`, `GSMonsterModLightningMirageAOE2` | 8 to 23 | 270 to 780 |
| Magma Barrier | `MonsterMagmaBarrier1` | Shield, then an area burst | `MonsterModMagmaBarrier`. `quick_guard_damage_absorbed_%` 90 | Client level 80: 626 to 939 | 610 to 910 |
| Siphons Mana and Deals Lightning Damage | `MonsterManaSiphonAura1`, `MonsterManaSiphonAura2` | Damage over time in an area | `MonsterModManaSiphoner`. `base_lightning_damage_to_deal_per_minute`, `mana_degeneration_per_minute_%` 2400 | 648 a minute | About 370 a second |

**On-death effects.** The beacon and ground nova rows carry "OnDeath" in their ids, but the on-screen names say "Periodic" and the skills have cooldowns. I class them as periodic. The client cannot show whether they also fire on death. `MonsterLastGasp1` has no on-screen name, and I list it as doubtful.

### Prefixes that do not add damage of their own

| Group | `Mods` ids | Main stats |
|---|---|---|
| Buffs to it or its pack | `MonsterPhysicalDamageAura1`, `MonsterIncreasedSpeedAura1`, `MonsterEnergyShieldAura1`, `MonsterResistanceAura1`, `MonsterPeriodicEnrage2`, `MonsterStrongerMinions1` | 40% physical damage, 25% speed, 30% energy shield, 35% resistance |
| Hard to kill | `MonsterImmuneAura2`, `MonsterProximalTangibility1`, `MonsterMinionsTakeLifeInstead1`, `MonsterRevivesMinions2`, `MonsterHealingNova1`, `MonsterShroudWalker1`, `MonsterShroudWalker2` | 50% of damage goes to minions. Others are cooldown skills |
| Debuffs on you | `MonsterTemporalAura1`, `MonsterHinderAura1`, `MonsterPreventRecoveryAura1`, `MonsterFlaskRemovalAura1` | 25% slower actions, no recovery above 50%, 3 flask charges lost a minute |
| No on-screen name, doubtful | `MonsterLastGasp1`, `MonsterProximalTangibilityHidden1` | |

### Suffixes

| Effect class | `Mods` ids | Stats |
|---|---|---|
| Bigger hits | `MonsterDamageGainedAsFire1`, `Cold1`, `Lightning1`, `Chaos1` | `non_skill_base_all_damage_%_to_gain_as_fire` and equivalents, 40 |
| More hits | `MonsterIncreasedSpeed1`, `MonsterAdditionalProjectiles1`, `MonsterAdditionalChains1` | `attack_and_cast_speed_+%` 30, `number_of_additional_projectiles` 4 |
| Larger area | `MonsterAreaOfEffect1` | `rare_monster_mod_area_of_effect_+%_final` 100 |
| Critical hits | `MonsterCriticalStrikeChance1` | `critical_strike_chance_+%` 300 |
| Damaging ground | `MonsterBurningGroundTrail1` | `base_fire_damage_to_deal_per_minute` 518 at level 1, about 290 a second at 79 |
| Other ground | `MonsterChilledGroundTrail1`, `MonsterShockedGroundTrail1` | Chill and shock only |
| Ailments and debuffs | `MonsterAlwaysPoison1`, `MonsterAlwaysBleed1`, `MonsterIgniteChanceIncrease1`, `MonsterFreezeDamageIncrease1`, `MonsterShockChanceIncrease1`, `MonsterImpaleChance1`, `MonsterArmourPenetration1`, `MonsterStunDamageIncrease1` | `global_poison_on_hit` 1, `global_bleed_on_hit` 1 and similar |
| Accuracy and projectile damage | `MonsterIncreasedAccuracy1`, `MonsterProjectilesGainDamage1` | 200 and 60 |
| Defence | `MonsterExtraArmour1`, `MonsterExtraEvasion1`, `MonsterExtraEnergyShield1`, `MonsterStunResilience1`, four `Monster...Resistance1` rows, `MonsterLifeRegenerationRatePercentage1`, `MonsterImmuneToSlow1`, `MonsterCannotLeech1`, `MonsterIsHexproof1`, `MonsterModReducedCritMulti1` | |

Poison needs a physical or chaos monster. Bleed needs a physical one. The projectile suffixes need a projectile monster. The area suffix needs one with area skills. Trails exclude ranged and immobile monsters.

**Doubtful or not in use.** `MonsterImmuneAura1`, `MonsterRevivesMinions1`, `MonsterPeriodicEnrage1` and `MonsterLightningMirage1` stop at level 44. `MonsterPrismaticBeacons1`, `MonsterBlindingAura1`, `MonsterGlacialPrison1`, `MonsterElementalWaller1`, `MonsterBombardier1` and `MonsterSoulEater1` have weight 0. The Nemesis and Bloodlines rows have no on-screen name and look like PoE1 leftovers. Some weight 0 rows, such as the Abyssal ones, are still given by league content.

## Comparison with the footage

The footage inputs are `comparison.md` and `maps.json` in `build/t15-footage-1.0.0/`.

| Seen | Files | Result |
|---|---|---|
| Sulphuric Caverns, two bosses together | Two listed | Explained |
| Digsite, Epitaph, Headland, Plantation, Deserted, one map boss named | One listed | Explained. Deserted uses a solo version of Lord of the Pit |
| Jade Isles, two forms | Three Manoki records | Explained. The third form was not seen |
| Adrienne, Raok | `RogueExiles` | Explained |
| Omniphobia, Kosis | Delirium boss records | Explained |
| Vandroth in Sulphuric Caverns | Boss of `Abyss_Boss2`, also in `StandaloneBosses` | Explained as Abyss content, not the map boss |
| 32 modifiers on 16 named rares | All in the list of 71 | 16 of 16 explained |

Every one of the 16 rares had exactly one prefix and one suffix. If the side were random, all 16 matching would have a chance of about 1 in 50,000. So a rare with two modifiers takes one of each.

None of the 16 had three or more. That puts the share with three or more below about 17% on those two maps, at 95% confidence. Both maps were semi-juiced. The Deserted map had 148% increased modifier chance, but its rares' modifiers were not recorded.

The footage also tests how to draw modifiers. Five of the 16 prefixes were auras. That fits an equal chance per row (12 of 36). It does not fit an equal chance per family (1 of 17, a chance of about 0.2%). This is a small sample.

Ten of the 16 had an area, delayed or retaliation prefix, or 11 with the mana siphon. Equal chance per row predicts about 7. The gap is within chance (about 8%).

One outside source goes beyond the footage. GGG's 0.2.0 notes say rares in maps can have 3 or 4 modifiers, and the 16 footage rares show only two. Both can be true, because the sample is small. No footage or outside source contradicted the boss or modifier lists. [PoE2DB's modifier page](https://poe2db.tw/us/Monster_Modifiers) repeats the same count text. It also agrees on 40% extra damage, 100% more area and poison on hit.

## What the files cannot answer

- Real modifier weights, and the odds of 2, 3 or 4 modifiers.
- Whether extra modifiers go to prefixes or suffixes.
- When effects trigger, how many orbs or storms appear, and whether "Periodic" effects also fire on death.
- What multiplies the damage of the helper monsters behind each modifier.
- Whether paired bosses are fought together, apart from Sulphuric Caverns.
- How often exiles, circles, Delirium bosses or Abyssal Depths bosses appear.

## Recommendation for the simulator

This is the smallest model that covers the evidence. It should start as an opt-in sensitivity test. It should not change scoring until it has been checked against footage.

Today `MapProfile` in `src/poe2_engine/sim.py` holds one `boss_profile`, a rare count, one rare life value and one rare hit. `generate_map` in `src/poe2_engine/map_device.py` picks no map name. It already reads exile and circle tablets, but they only add ordinary packs.

**Bosses**

1. Replace the single `boss_profile` with a short list. Give each entry a life share and a timing: `together`, `next form` or `summoned`.
2. Draw the encounter type from the placed maps. Use 92 of 98 single, 4 of 98 pairs together and 2 of 98 with a summoned second. Label the draw as an assumption, because real play picks maps.
3. Set life shares from the client multipliers relative to 250%. Sulphuric Caverns is 0.75 each, Woodland 1.25, Razed Fields 0.6 and Arid Plains 0.8.
4. Keep forms for Jade Isles and the citadels, which are separate encounters.

**Extra uniques**

1. Add an `extra_uniques` count, with one generic profile.
2. Raise it by 1 for each exile or circle tablet that `map_device.py` already reads. Those should become unique fights, not packs.
3. Leave the base chance at 0 and test 4% and 6% as a sensitivity case.

**Rares**

1. Give each rare one prefix and one suffix, drawn with an equal chance per row and no shared family.
2. Always run a sensitivity case with a third and fourth modifier. GGG says they occur, but there is no rate to use as a default.
3. Reduce the 71 rows to seven effect classes: repeated area hit, delayed area hit, retaliation, damage over time, hit multiplier, tougher and debuff. Only the first five change incoming damage.
4. Let these effects overlap with packs and with other rares. The current loop fights rares one at a time after all packs are dead, which would hide most of their danger. The opt-in interleaved route is the natural place to start.
5. Treat the "At 79" figures as relative sizes, not final damage.

**Next evidence, without in-game tests.** Read the rares' modifiers in the existing Deserted video, which had 148% increased modifier chance. That tests the count at high chance. Then look for footage of Mausoleum, Ghetto, Woodland, Razed Fields and Arid Plains to see whether the bosses overlap.

## Placed maps with one listed boss

Life is the `MonsterVarieties.LifeMultiplier`.

| Boss | `MonsterVarieties` id | Life | Maps |
|---|---|---:|---|
| Acheron, Priest of the Damned | `TwilightOrderHighPriestBossMAP_` | 325% | Mezzanine (`MapMezzanine`) |
| Aurelian, the Grand Adjudicator | `TwilightOrderOverlordMAP_` | 269% | Digsite (`MapExcavation`) |
| Bahlak, the Sky Seer | `ChaosGodOwlBossMAP_` | 250% | Cenotes (`MapCenotes`) |
| Brakka, the Withered Crone | `IgnagdukBogWitchMap` | 250% | Sump (`MapSump`) |
| Brakkus, the Juggernaut | `TwilightOrderGuardBossMap` | 288% | Cliffside (`MapCliffside`), Pit (`MapPit`) |
| Brughor, the Insatiable | `GoblinGiantBossMAP_` | 350% | Rockpools (`MapRockpools`), Sinter Rift (`MapSinterRift`) |
| Caedron, the Hyena Lord | `RathbreakerBossMap` | 250% | Savannah (`MapSavanna`), Wetlands (`MapWetlands`) |
| Chetza, the Feathered Plague | `MutantBird2Map` | 250% | Colony (`MapBirdColony`) |
| Connal, the Tormented | `BitterGuyBossMap` | 250% | Willow (`MapWillow`) |
| Core of the Blight | `PrimordialBlightedCoreMAP_` | 100% | Mausoleum (`MapMausoleum`) |
| Gorian, the Moving Earth | `MudBurrowerHeadBossMAP2__` | 250% | Bloodwood (`MapBloodwood`) |
| Gorian, the Moving Earth | `MudBurrowerHeadBossMAP_` | 313% | Trenches (`MapTrenches`) |
| Gozen, Rebellious Rustlord | `TheRustKingBossMAP` | 250% | Steppe (`MapSteppe`), Rustbowl (`MapRustbowl`) |
| Gressor-Kul, the Apex | `ChimeraUltimatumBossMap` | 250% | Augury (`MapAugury`) |
| Grudgelash, Vile Thorn | `DredgeFiendShamanBossMap` | 250% | Burial Bog (`MapBurialBog`), Reservoir (`MapReservoir`) |
| Gulzal, the Living Furnace | `VaalForgemasterMAP` | 350% | Molten Vault (`MapVaalFoundry`) |
| Hask, the Fallen Son | `ForsakenSonMap` | 250% | Headland (`MapHeadland`), Channel (`MapChannel`) |
| Incarnation of Death | `GuillotineExecutionerMap` | 250% | Penitentiary (`MapPenitentiary`) |
| Ishtaroth, the Perennial | `PerennialKingHumanBossMAP` | 250% | Oasis (`MapOasis`) |
| Lord of the Pit | `BoneCultist_NecromancerBossMAPSOLO` | 250% | Deserted (`MapDeserted`), Wayward Isle (`MapWaywardIsle`), Deserted (`MapKingdomsEdge`) |
| Malgor, the Nautilord | `CaptainRothBossMAP` | 288% | Flotsam (`MapFlotsam`), Port (`MapPort`) |
| Manassa, the Serpent Queen | `SerpentClanCasterBossMap` | 250% | Steaming Springs (`MapSteamingSprings`), Confluence (`MapSevenWaters`) |
| Manassa, the Serpent Queen | `SerpentClanCasterBossMapSpring` | 275% | Spring (`MapSpring_`) |
| Margot, the Castrator | `MidwifeBossMAP_` | 281% | Ghetto (`MapGhetto`) |
| Meltwax, Mockery of Faith | `ManorGargoyleBossMap` | 250% | Crypt (`MapCrypt`) |
| Morvak, the Infernal | `FireBeastBossMAP__` | 313% | Canyon (`MapCanyon`) |
| Morwyn, the Kinslayer | `ViperNapuatziAzmeriMap_` | 250% | Azmerian Ranges (`MapAzmerianRanges`), Deforestation (`MapDeforestation`) |
| Netor, the Gem-Crusted | `GemlingBossMAP_` | 300% | Domicile (`MapDomicile`) |
| Oloton, the Remorseless | `BlackJawMap` | 263% | Lofty Summit (`MapLoftySummit`), Lofty Summit (`MapDivineHeights`) |
| Pirasha, the Forgotten Prisoner | `BalbalaMAP` | 250% | Fortress (`MapFortress`), Sanctuary (`MapSanctuary`) |
| Raynor, the Subjugator | `HarbourGuardBossMAP_` | 268% | Wharf (`MapWharf`) |
| Remius, Auria's Chosen Son | `FallenGodMinibossMAP_` | 325% | Cloister (`MapCloister`) |
| Riona, Winter's Cackle | `UrchinHagBossMap` | 250% | Mire (`MapMire`) |
| Rootgrasp, the Hateful Forest | `CarnivorousPlantEaterOldForestMap` | 250% | Spider Woods (`MapSpiderWoods`), Greenhouse (`MapGreenhouse`) |
| Saphira, The Dread Consort | `WifeMonsterMap_` | 250% | Grimhaven (`MapGrimhaven`), Epitaph (`MapEpitaph`), Epitaph (`MapAcademy`) |
| Serath, the Scaled One | `CaptainSandstormMAP_` | 288% | Ornate Chambers (`MapOrnateChambers`) |
| Syvora, Daughter of the Deep | `SirenBossMAP_` | 288% | Rugosa (`MapRugosa`) |
| Tetzcatl, the Blazing Guardian | `VaalStatueBossMAP` | 250% | Ravine (`MapRavine`), The Assembly (`MapVaalFactory`) |
| Tetzcatl, the Blazing Guardian | `VaalStatueBossMAP2` | 250% | Overgrown (`MapOvergrown`) |
| Thariel, the Umbral Wraith | `EzomyteReaperBossMAP` | 263% | Snowfall (`MapSnowfall`), Riverhold (`MapRiverhold`), Riverhold (`MapUrbanPark`) |
| The Black Crow | `CrowBellBossMap_` | 250% | Blooming Field (`MapBloomingField`) |
| The Black Crow | `CrowBellBossEnragedMap_` | 250% | Slash (`MapSlash`) |
| The Frostborn Fiend | `IcyQuadrillaBossMap` | 250% | Ice Cave (`MapIceCave`) |
| The Fungus Behemoth | `FungusBehemothMap` | 250% | Seepage (`MapSeepage`), Decay (`MapDecay`), Hive (`MapHive`) |
| The Heinous Violation | `FountainStatueBossMAP_` | 350% | Plaza (`MapPlaza`) |
| The Rabid King | `RatKingMAP_` | 313% | Septic (`MapSeptic`) |
| The Ravenous Fang | `ArenaBeastBossMAP_` | 300% | Caldera (`MapCaldera`) |
| The Sandstrider | `GreatWhiteOneMAP_` | 288% | Sandspit (`MapSandspit`), Sandspit (`MapMarooned`) |
| The Shackled Horror | `PrisonerBossMAP_` | 350% | Stronghold (`MapStronghold`) |
| Thraeven, Wing of Winter | `IcyOwlBossMap` | 250% | Frozen Falls (`MapFrozenFalls`) |
| Tierney, the Hateful | `SwollenMillerBossMAP` | 313% | Creek (`MapCreek`), Creek (`MapTrail`) |
| Tonqui, Seer of the Sun | `VaalSunWorshipperMAP` | 250% | Sun Temple (`MapSunTemple`) |
| Tycho, the Black Praetor | `HusbandMonsterMAP` | 250% | Necropolis (`MapNecropolis`), Necropolis (`MapSuburb`) |
| Valentino, the Bohemian | `DwarvenPipeBossMAP_` | 275% | Cabaret (`MapCabaret`) |
| Varloch, the Ashen Lord | `BloodKnightBossMAP2_` | 275% | Plantation (`MapPlantation`) |
| Vastweld, the Colossal Guardian | `TitanBossMap` | 300% | Forge (`MapForge`), Forge (`MapPrecipice`) |
| Veynar, the Frostbane | `FrozenOneBossMAP_` | 288% | Bastille (`MapBastille`) |
| Viper Napuatzi | `ViperNapuatziMAP` | 250% | Vaal City (`MapVaalCity`), Bazaar (`MapBazaar`), Vaal City (`MapOverlook`) |
| Volkhar, the Emberborn | `SaltGolemBossMAP` | 250% | Crimson Shores (`MapCrimsonShores`) |
| Vorrik, The Infernal Engineer | `RudjaDreadEngineerMAP` | 250% | Slick (`MapSlick`), Mineshaft (`MapMineshaft`) |
| Yama The White | `YamaBossMAP_` | 263% | Sinkhole (`MapSinkhole`) |
| Yaota, the Loathsome | `QueenofFilfthBossMap` | 250% | Backwash (`MapBackwash`) |
| Zar Wali, the Bone Tyrant | `GiantSkeletonSnakeBossMap` | 300% | Marrow (`MapMarrow`), Hidden Grotto (`MapHiddenGrotto`) |
| Zekoa, the Headcrusher | `QuadrillaBossMAP` | 250% | Riverside (`MapRiverside`), Rupture (`MapRupture`) |

## Scripts and output

Everything is in `build/t15-map-content/` under the main checkout, outside the repository's tracked files. `env.sh` sets the paths.

| Question | Script | Output |
|---|---|---|
| Map and boss table | `q26_boss_table.py` | `q26.txt` |
| Maps in use and placement weights | `q11_in_use.py`, `q12_weights.py`, `q22_share.py` | `q11.txt`, `q12.txt`, `q22.txt` |
| Hidden second bosses | `q20_preload.py` | `q19.txt`, `q20.txt` |
| Extra uniques | `q13_extra_sources.py`, `q14_league_chances.py` | `q13.txt`, `q14.txt`, `q21.txt`, `q23.txt` |
| Atlas passives on the current tree | `q24_tree.py` | `q24.txt` |
| Modifier list and effects | `q15_effects.py` | `q15.txt`, `q25_modlist.txt` |
| Damage scaling check | `q16_scale.py` | Printed |
| Footage check | `q27_footage_fit.py` | `q27.txt` |
