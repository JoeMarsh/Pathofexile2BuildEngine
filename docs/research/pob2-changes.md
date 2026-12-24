# PoB2 changes: our branch and the official project

This log tracks every calculation change we make to Path of Building for PoE2 and what still has to go to the official project.

- **Our branch:** Preview, [`poeengine-1.0`](https://github.com/JoeMarsh/PathOfBuilding-PoE2/tree/poeengine-1.0), pinned at `41e35bb34` (21 December 2026).
- **Official:** [`dev`](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/tree/dev). Compared at `4ca8cb203` (20 December 2026). Preview was 234 commits ahead and 60 behind.
- **Bridge:** `lua/engine_bridge.lua` corrects Preview while it runs, without changing its files. Those corrections reach neither Preview nor official users.

Last checked: 24 December 2026.

## Keep this log current

1. Add a line in the same change that touches Preview or a PoB calculation in the bridge. Give the commit or function, the evidence and the registry rule.
2. State where it stands: `bridge only`, `in Preview`, `PR open`, `merged`, `not for PoB2`.
3. When a PR merges, move its line to "Merged". When Preview takes a new official version, remove workarounds that the official code now covers.
4. Refresh the PR states with:

```
gh pr list --repo PathOfBuildingCommunity/PathOfBuilding-PoE2 --author JoeMarsh --state all --limit 100
gh api "repos/JoeMarsh/PathOfBuilding-PoE2/compare/PathOfBuildingCommunity:dev...poeengine-1.0" --jq '.ahead_by, .behind_by'
```

## Needs an answer or a decision

| PR | What is needed |
|---|---|
| [#2971](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2971) Kurgal's Leash, draft | Stays open as a draft. Official merged the same two lines in [#2888](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2888). Mine only adds `value = true`. |
| [#2933](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2933) Vampirism | The requested change is made. I asked for another review on 23 December. |

Many open PRs show failed checks. Official repaired its tests in [#2974](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2974) after they were opened. Merge `dev` into each branch and let the checks run again before asking for a review.

## Open PRs

| PR | Change |
|---|---|
| [#2984](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2984) | Restore passive choices saved as VariantOverride entries |
| [#2983](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2983) | Unbound Avatar for elemental hits and Ailments |
| [#2964](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2964) | Ignore actors without damage for the Culling multiplier |
| [#2963](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2963) | Kalandra's Touch sign, old Ritualist cache lines |
| [#2962](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2962) | Elemental Confluence stats, Stoicism cap 30% |
| [#2961](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2961) | Long Fuse damage for Detonations only. Corrected on 23 December, Preview (`6d35175ed`) still raises every part and the bridge limits it |
| [#2957](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2957) | Extra Limit for totem skills with a Limit. Uses the official `SkillLimit` since 23 December, Preview still has `AdditionalSkillLimit` |
| [#2956](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2956) | Charge Regulation, Power Charge critical chance |
| [#2953](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2953) | No leech from skills that do not hit |
| [#2947](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2947) | Weapon rules of items and Giant's Blood before slot checks |
| [#2940](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2940) | Summon level for built-in minion skills |
| [#2939](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2939) | Zenith above 90% mana |
| [#2938](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2938) | Dark Effigy, no extra first hit |
| [#2931](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2931) | Unusable off-hand items in tree comparisons |
| [#2910](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2910) | Rage loss and delay from game values |
| [#2883](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2883) | Uruk's Smelting |
| [#2875](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2875) | Incendiary Shot, Heat and Fragment Ignite stats |
| [#2874](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2874) | Shield Wall shatter multiplier and option |

These four, open since 23 December, are in no Preview commit. The bridge corrects the same faults, except #3056: the engine first needs the share of a fight that is spent within 4 metres.

| PR | Change | Rule |
|---|---|---|
| [#3055](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3055) | Trap Limit read from the game constants | `trap_limit` |
| [#3056](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3056) | Threshold stats of Overwhelming Presence | `overwhelming_presence_threshold` |
| [#3058](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3058) | Damage penalty for additional Aftershocks of Molten Fissures | `fissure_aftershock_damage` |
| [#3059](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3059) | "Targets that are not Poisoned" follows the Poisoned condition, and a number of Poisons counts as Poisoned | `unpoisoned_target_bonus` |

## Corrections in the bridge that need a PR

None of these has a PR yet. The first group has clear game data. The second needs one more source first.

### Ready to write

| Change | Evidence | Rule |
|---|---|---|
| Spectres and Tamed Beasts: the level table raises only the base Physical Damage of Attacks, not Spells or flat added damage. In `CalcActiveSkill.lua` (line 1134) and `CalcPerform.lua` (1381) `hiddenDamageFixup` still applies to all damage. Official has the same lines | [1.0.0 notes](https://pathofexile2.com/community/post/683), 25%, 55% and 70% less at gem levels 10, 20 and 30. A Vaal Skeletal Priest deals 0.74, 0.44 and 0.29 of the old damage in the bridge | `captured_monster_values` |
| Spectres cost less Spirit since 1.0.0, up to 35%. `Export/Scripts/minions.lua` (line 323) has the formula of 0.4 | Same notes. Gem panels show 19, 32, 39, 58 and 84 where Preview asks 29, 50, 55, 67 and 84. The curve between 39 and 84 is my fit, the exact formula is open | `captured_monster_values` |
| (Not alone, `PhysicalDamageAsArmourBreak` exists only in Preview. Send it with our Armour Break work.) Styrn's Ferocity breaks Armour by 10% of the Physical damage of a hit against a Crushed enemy. `SkillStatMap.lua` maps `crushed_target_%_physical_damage_taken_as_armour_break` to the flag only, without an amount. Add `PhysicalDamageAsArmourBreak` with the Crushed condition | Client stat value 10 and GemEffects 1217. In the bridge a linked Shield Wall breaks exactly 10% of a landed hit, checked with a test | `armour_between_consumptions` |
| Controlled Destruction raises spell hits only. Official gives it to every hit | Stat `support_controlled_destruction_spell_damage_+%_final`, required types Hit and Spell, 1.0.0 notes. Its ban on critical hits should also skip attacks it cannot support | `controlled_destruction_spells_only` |
| "Your Critical Hit Chance cannot be Rerolled" (Maligaro's Virtuosity): neither version reads the line. Parse it in `ModParser.lua` and skip Inevitable and Bifurcated Critical Hits in `calcs.offence`. Skip Lucky and Unlucky too, keyword 673 names all four as rerolls | Client stat 24325, keyword 673. Not in the bridge. One of 29 saved builds with the gloves keeps 0.69 | none yet |
| Ruzhan's Living Bomb: three Brands at most, each explodes after its detonation time | Stat `living_bomb_base_number_of_bombs_allowed`, not mapped in official. Kept damage 0.26 to 0.48 | `ruzhan_brand_limit` |
| Crossbow ammo skills pay their cost for each use. Two faults in official: the cost shows 0 ([#2924](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/issues/2924), fixed by our open #2878), and cost per second counts one payment per clip. After #2878 delete the `EffectiveReloadTime` branch, `CalcOffence.lua` 6738 to 6740 | 1.0 wording "pay their costs on skill use (previously on reload)". `output.Speed` includes the reload already | `crossbow_cost_per_bolt` |
| Strongest Poisons, Bleeds and Ignites: average the damage roll and the critical chance together. `calcDamagingAilmentOutputs` raises both separately, as if the best rolls were also the critical ones | Arithmetic, checked by simulation. Kept Poison 0.83 to 1.00. The bridge loads `CalcOffence.lua` with one line replaced (`exactAilments`), and that block can move into the file as it is | `poison_top_rolls` |
| (Covered by the open [#2534](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2534) of another author, nothing to send.) Ember Fusillade: a recast resets the wait of all Embers, and each Ember fired adds 5% damage to the next | Client text "Recasting this spell resets the duration for all active Embers", stats `ember_fusillade_damage_+%_final_per_ember_fired` and `blazing_cluster_maximum_number_of_projectiles_allowed`, both not mapped. A calculator would need the number of casts before a pause as an option | `ember_fusillade_launch_at_cap` |
| Rain of Arrows: quality "Arrows fall 1% faster" is not read. It shortens the time between landings, 20% more hits at 20% quality | Stats `rain_of_arrows_arrow_speed_+%` and `virtual_rain_of_arrows_delay_per_arrow_display_ms`, the game's own panel shows 0.06 s instead of 0.08 | `rain_bolt_spread` |
| Pinnacle preset: 50% resistance to fire, cold and lightning, though no 1.0 Pinnacle boss we checked has that. The bridge (`useLadderBossResists`) uses the mean of our five ladder bosses, 24/0/12/0. For the official project a preset per boss is better than one mean | Client MonsterResistances and [PoE2DB](https://poe2db.tw/us/The_Arbiter_of_Ash): Hask 75/0/0/0, Sevira 0/0/0/0, Xesht 15/15/15/0, Divinity -15/0/45/0, Ash 45/-15/0/0. Ask first why the preset has 50 | `ladder_boss_resistances` |
| Flameblast shows no radius. Its map in `Data/Skills/act_int.lua` sets only `radiusExtra` for each stage, and `CalcOffence.lua` (line 837) works out a radius only when `skillData.radius` exists. Damage is right. The engine uses its own radius | Client: 0.6 m for each of ten stages, 6 m in all, as on 1.0 film | `burst_around_player_contact` |
| Merging crossbow bolts: the whole Hit sizes the chance to Ignite. Both versions take it from one fragment, so real Incendiary Shot characters show 11 to 37% where they reach 99 to 100% | Keyword Merging: fragments "combine their damage into a single Hit". Film after 1.0: the Flammability icon rises 19, 33 and 30% on shots of 807, about 1,400 and about 1,250 damage. A patch for the bridge is tested and not applied yet, it waits for the rule | `overlap_single_ignite` |

### Needs a source or a design choice

| Change | What is missing | Rule |
|---|---|---|
| Let the player choose the skill of the Infiltrator's Cadigan's Forge. Three modules read `forgeRunes` and nothing sets it, so the skill never loses its reservation. Since 1.0.1 only its own base reservation is free and what supports add counts | Preview source, 1.0.1 notes |  |
| Captured monsters act for the length of their animation, not for one second where the cast time is empty. `monster.ot` sets `action_attack_or_cast_time_uses_animation_length`. The bridge carries a table of clip lengths | How PoB2 should export clip lengths. 150 of 872 pairs name no animation | `captured_monster_values` |
| Oil Ground: an Ignite that lights it grows by 150% of the Fire damage of Oil Grenade. The stat `skill_main_hand_total_attack_fire_damage_permyriad_to_add_as_unscalable_damage_to_oil_ground_ignite` is in the data of both versions and mapped nowhere. The bridge reads it and hands the damage to the engine, the calculator itself does not change | Six films show 2 to 20 additions for one lit pool when the fragments of a shot merge. How often a calculator should count it is open, one addition is certain | `oil_ground_ignite` |
| "Skills that have consumed a Frenzy Charge Gain 15% of Damage as Extra Cold, Fire or Lightning Damage": neither version reads the three passives | All three lines have no result in `ModCache.lua`. Tie them to skills with `SkillConsumesFrenzyChargesOnUse` and a charge to spend, or to an option | none yet |
| "Parried lasts for an additional +2 second" (Greentusk): neither version reads it, only the longer wording "Parried Debuff lasts for an additional". Both already offer the 50% more attack damage as an option | No result in `ModCache.lua`. A 1.0 film shows 4 s with two swords, 2 s base plus their two seconds | none yet |
| The burst of Poisonburst Arrow rolls no critical hit. Both versions let it, although gas clouds with the same flag never do | Stat `display_skill_poisons_without_hit` on both parts. The 1.0 panel of Gas Arrow's cloud shows no critical section, a panel of the burst is missing. Kept damage of our leaders 0.41 to 0.56 | `poison_top_rolls` |
| Incinerate: Ignites compound and the newest replaces the last | Whether they can be critical. The bridge prices them without. The Flammability of one tick, which the bridge adds, counts every damage type that can ignite, also the Chaos Damage of Blackflame Covenant. The stat `active_skill_compounding_ignites` is not mapped in official | `incinerate_ground_and_compounding` |
| Shattering Palm: one explosion for two strikes, with the strike's attack speed | A 1.0 source for one explosion per two strikes, so far only a 0.2.0 note. [#2772](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2772) does not cover it. One explosion per strike can go in now: add `ShatteringPalmExplosionPlayer` to `configTable` in `CalcTriggers.lua`. Both versions price 1.33 | `shattering_palm_explosion_rate` |
| Firestorm, Icestorm and Rain of Arrows: a lone enemy takes only the bolts that land near it | An option for enemy size or overlap, as for other skills | `rain_bolt_spread` |
| Oil Barrage outside its Empowered state pays for each group of projectiles | Footage of a held button | `oil_barrage_empowered_supply` |
| Two weapons, one strike: Perforate, Haemorrhage and Charged Slash hit with both on only some attacks (1.5, 1.5 and 1.67 hits, not 2), Shadow Assault on two of three (1.67, not 1) | In the bridge. Shadow Assault pays 3 main and 2 off hand Hits for three attacks. Preview doubles every part with the dual wield damage penalty or the text "Both weapons Hit separately". Official doubles only the first kind, so it halves Eviscerate, Earthquake and others. Open official PR #2995 of another author fixes that and leaves the partial skills at 1. Nothing of mine to open, a comment there with the partial counts would help. Client stats: `display_attack_X_hits_with_both_weapons_while_dual_wielding`, `display_hits_X_additional_times_while_dual_wielding` | `dual_wield_hits_per_attack` |
| Several strikes in one use: Bloodied Blade "performs two slashing Strikes", Shadow Extraction hits "targets around you twice", both have an additional main hand Hit with two weapons. Both versions pay one Hit | In the bridge since rules v3.22, each strike paid to its own hand: main, off, main. Client sets 717 and 977, stat 27358, three films, two auditors. After #2995, which touches the same map | `dual_wield_hits_per_attack` |
| Shadow Assault: a Shade dashes with nearly every strike instead of at its own speed. Shadow Extraction and Bloodied Blade hit twice with one weapon and three times with two, both versions pay one | Whether Shades live beside a boss is open. The hit counts of the other two come from the animation file alone. Not in the bridge | `conditional_triggered_parts` |
| Conditions for Virulent Burst, Grasp of Darkness of Blade of Night (explodes on a kill, Immobilise or Consume, both versions pay it on every strike), the backstab of Shadow Extraction, Ice Fragments of Shred and the Buried Blade of Earthrend and Blade Plunge (radius 1 m at the end of a fissure, films show it miss a lone boss, both versions pay it on every use) | Options in the Configuration tab, not a silent zero | see registry |
| Chill below 30% counts as Chilled. The client ignores such a Chill (KeywordPopups 13, "Chills smaller than 30% will be ignored"), both versions count any above 1%. The bridge reports the chance of a Chill of 30% or more | A test for the 30% threshold in both versions | none, the client text settles it |
| A part with Perfect Timing (Snipe, Perfect Strike, Gathering Storm) is reported together with the damage of a plain release, so that a share of missed windows can be priced. No calculation changes | Nothing, the parts are right. Bridge only, no PR | `perfect_timing_release` |
| The damage of Snipe's Icy Blast on a Frozen enemy is reported for a Snipe beside another main skill. No calculation changes | Nothing, the part is right. Bridge only, no PR | `boss_frozen_uptime` |
| Gathering Storm: the next use starts after 85% of the attack time, the charge. The flip back and the dash take none. The bridge pays one use in twice the attack time, as in the fastest series on film. Our [#2909](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2909) brought the 85% into official | A second player whose attack time can be read. One film shows 1.55 to 1.65 s at 0.77 s | `perfect_timing_release` |
| Event Horizon, "Lose 3% of maximum Life and Energy Shield when you use a Chaos Skill": `ModCache.lua` (line 10319 in Preview) reads it as 3 less flat Life and drops the rest, so the loss is missing from the cost of a Chaos skill. The bridge adds it to the Life cost and to the Energy Shield lost per use, once per channel, and not for totems, whose uses are their own | Client text of passive 3318. Whether a channelled skill loses it once or on every tick is still to be seen on film | `event_horizon_use_cost` |
| Doedre's Undoing: 4 explosions a second for each area, for free. A new area holds 4 living toads, the Curse has its activation delay and costs Mana, Life and time. `sup_int.lua` (line 3161) counts only the interval of 250 ms. The bridge reports areas, casts and costs, and the engine pays 1.35 a second for two areas at most | An option for the toads that hit. Two auditors counted them | `doedre_toads` |
| Imminent Doom on a Curse with areas: both versions pay one Doom Blast for each cast (`doomBlastRate` in `CalcTriggers.lua`, from official PR [#2923](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2923), merged on 19 December 2026), also without Spell Cascade, with a raised limit of areas and with an activation delay. Players explain it with three areas against a limit of two, and film shows about one for each cast in that case only. The bridge keeps these blasts out of Full DPS and reports the average hit, and the engine would pay 0.8 for each cast once the rule is open | Compare the areas of one cast with the limit before the rate is one for each cast. A boss fight without Spell Cascade has to settle the rest | `doom_blast_on_recast` |
| Elemental Discharge: a check box says that an Ignite was consumed, nothing asks how often. The wand suffix "Trigger Elemental Discharge when you Consume Ignite" is not read at all, and most players use that one. The bridge reports the damage of one blast after a consumed Ignite | Reading the suffix can go in now, the skill `TriggeredElementalDischargeOnConsumeIgnitePlayer` is in the data. The rate needs an option | `elemental_discharge` |
| Ancestral Warrior Totem rests for half of its attack time after every slam, so it slams a third less often. Both versions list the slams without the pause, count every totem for the whole fight and show the Mana of one totem. The bridge only reports reservation, duration and placement time, the engine applies the rest and pays nothing while the rule is closed | Map `ancestral_warrior_totem_total_use_time_%_as_idle_after_animation` (stat set 150, value 50, in `act_str.lua` of both versions and mapped nowhere) to the use time. The pause can go in now, the share of time in reach is not a matter for a calculator | `conditional_totem_placement_budget` |
| Ice Nova and Spark next to a Frost Bomb: the bridge also reports the damage of the Cold-Infused part, so that the few infused casts can be priced. No calculation changes | Nothing for the parts, they are right. A user picks one part for all casts, a share of infused casts would need an option | `frost_bomb_cold_pickup` |
| Open Weakness: inherent 20% more damage is missing, and it covers 45% of the enemy's life | Which part belongs in a calculator | `open_weakness_window` |

### Not for PoB2

These are assumptions of our engine about a fight: Mana Tempest for three quarters of the time, the share of Fresh Clip and Rapid Clip, pauses for an Energy Shield cost, the hits that set off a Living Bomb, minion Commands that need fallen Skeletons, Kurgal's Leash on Storm Mages and Arsonists, gas clouds without a Detonator, the Medallion charm slot as default, and all savings for headless use. Since rules v3.19 the bridge also reports the damage of the part of a skill that takes a Frenzy Charge and the cooldown of Combat Frenzy. It changes no result of Path of Building. Also since v3.19 the bridge reports how long each Leech runs on after its hit (`runningLeech`, from PoB2's own `LeechDuration`), for the way to the next pack. It pays nothing yet. Since v3.21 a search can count the paid Decay explosion of Herald of Chayula through Full DPS (`searchedPayoff`), so that passives, gear and supports are chosen for it. Finished builds are priced without it. Also since v3.21 it reports the share of life loss that PoB2 counts as prevented in the largest hits (`preventedLifeLoss`, from Restraint and Grasping Wounds). The engine takes that life over the next 4 seconds, now in maps as well. The same goes for a damage curse cast by hand, which counts at 49% of its size on a boss (rules v3.30, `manual_curse_boss_uptime`).

### Can go once Preview takes the current official version

- Cold Exposure stat `support_apply_exposure_for_X_ms_on_freeze`: official maps it now.
- Uniques Sable Edge, Reins of the Lord, Winter's Bite (`0c2493d6a`) and Greentusk: official has them now.
- Three charm slots: official allows six since [#2661](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2661).

### Bugs that only our bridge had

Several gems share a name, such as Ember Fusillade and the one a unique staff triggers. The bridge took a random one when it was given a name without an id. It now takes the player's gem. PoB2 itself always uses ids, so there is nothing to send.

The client marks 167 skills to show the damage of one Hit in place of damage per second (`base_skill_show_average_damage_instead_of_dps`). PoB2 then puts that Hit into `CombinedDPS`, which is right for its own display. The bridge read it as a rate. It now drops the mark (22 December). Of the 63 skills in saved builds it changes Flameblast without a large Ignite (0.42 to 0.60), Whirling Assault (0.39), Sunder (0.68), Thunderous Leap (0.86) and Skewer (1.11, all its Impales count). Rule `flameblast_release_time`. Not for PoB2.

### Errors in Preview that official does not have

| Error | Evidence | Fix |
|---|---|---|
| Long Fuse raises every part of a skill, also the slam of Earthquake, the throw of Explosive Spear and the impact of Toxic Growth. The open #2961 had the same fault and is corrected | Client text "Detonations from supported Skills deal 35% more Damage". The three first hits land before the detonation. They were paid 1.35 times too high | The bridge limits it to the detonating part. Correct `support_long_fuse_detonation_damage_+%_final` in Preview (`6d35175ed`) the same way. The same holds for the knives and clouds of Pestilent Volley, the trap of Cluster Trap, the clouds of Gas Grenade, burning Oil and the thrown Graven Stake (rule `long_fuse_detonation_only`). Whether a lit cloud or the trap's own hit counts as a detonation is open |
| Herald of Ice and Herald of Thunder are priced as attacks without a weapon. Their hits come out 4.8 to 21 times too low, without attack modifiers or critical hits | Client table ActiveSkills gives both the type Attack and not NonWeaponAttack, unlike Herald of Ash and Herald of Blood. Official has `attack = true` | Remove `nonWeaponAttack -attack` for both in `src/Export/Skills/act_int.txt` and `act_dex.txt` (`0c2493d6a`) and export the skills again. No PR. The engine pays no Herald hits, so the bridge has no correction |

## In Preview without a PR

Compared line by line with official `dev` on 22 December 2026. Official has none of these changes, though it may solve a point in another way. Many touch the same functions, so send one area at a time, each with a test.

| Area | Commits |
|---|---|
| Curse auras reserved only on the inactive weapon set | `41e35bb34` |
| Rage: gains per hit, Ignite and kill, by skill type and by the minion that hit | `551c7cdd0` `654925983` `13be4028f` |
| Costs: sustained channels across damage parts, attack speed, optional Rage costs | `ab1504ece` `b4a4a0a0a` `7b8910f68` |
| Armour Break: per hit, after conversion, Sundered and Riven Armour | `bfa357c44` `7aeabbeef` `df7e92724` |
| Decay, Herald of Chayula and Dreamer's Wrath | `0fec7d7ff` `97a3b6d6f` `a96579ba8` |
| Impale: eligibility by hand, extraction, capacity, Ice Fragments of Freezing Trap | `19afd31c3` `664fa2b95` `b079127e7` `d20bddcc1` `78dea66f6` |
| Blood Loss: from physical hits, instant recovery | `d10719f89` `4fc224488` |
| Blazing Vortex: copies, hits, limit, cooldown and damage of a copy as outputs | in the base commit `0c2493d6a` |
| Traps and hazards: rearm, activations, cooldown, Multitrap, Cluster Trap | `0b4046a57` `54b917f57` `c9326cd1b` `cd94b3ab0` `2414de0ef` `6673d20b3` `83e5e1e28` `83050cbec` `262575142` |
| Detonator bonus and detonation limits | `2f91edd9b` `03a2674c5` `b78880d85` |
| Blade Vortex orbits and Durability | `6e312f604` |
| Ravenous Swarm limit | `864917959` `e3b92485c` |
| Equipment affinity thresholds (official has its own version, `AffinityItem`, compare first) | `67444e70c` |
| Free allocations in weapon set point totals | `e7915437c` |
| Wall placement limits and timing | `682a3a666` |

Commits that only expose numbers to our engine need no PR: `5c6c35bc5` `931dd70a7`.

## Merged

| PR | Change |
|---|---|
| [#3057](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3057) | 30% for Exposure without its own value (`exposure_default_value`), 24 December. Not in Preview, the bridge corrects it |
| [#2878](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2878) | Mana cost of crossbow skills whose ammo skill has none, 24 December. The bridge carries the same fix |
| [#2960](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2960) | Low Life with Chaos Inoculation |
| [#2958](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2958) | Inactive charms counted as unequipped |
| [#2946](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2946) | Searing Flame |
| [#2941](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2941) | Free minion count from sceptres |
| [#2932](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2932) | Blazing Critical |
| [#2913](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2913) | Travel attributes in planner notes |
| [#2912](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2912) | Number of augment sockets |
| [#2911](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2911) | Fixed projectile counts |
| [#2909](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2909) | Channel timing for Snipe, Perfect Strike and Gathering Storm |
| [#2880](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2880) | The Vertex |

## Closed without merging

| PR | Reason |
|---|---|
| [#2959](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2959) | No proof that the game works this way. Maligaro's Virtuosity is the only item with a fixed Critical Damage Bonus, and it forbids rerolls |
| [#2948](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2948) | #2779 already covers Viper Strike's extra poison |
| [#2945](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2945) | Sigil of Power should show its effect at once. Our branch keeps zero stages for training |
| [#2882](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2882) | Taken up in #2726 |
| [#2881](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2881) | #2861 solves Flameblast |
| [#2879](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2879) | Wrong. Support gems still need 5 of an attribute. Reverted in Preview |

## Official against Preview, 24 December 2026

Official `dev` at `99167851c`, Preview at `41e35bb34`, merge base `2e216b11f`. Read only, nothing merged yet. Official has 99 commits that Preview lacks and Preview 234 that official lacks. A trial merge conflicts in 26 files, among them `CalcOffence.lua`, `CalcTriggers.lua`, `ModParser.lua` and four skill files.

- Official now has the 1.0.1 passive tree ([#3066](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3066)) and the 1.0.1 skill export (`3e66e132e`). Preview still has 1.0.0 of both. Item mods and uniques have no 1.0.1 export yet.
- Stay on Preview: official has no cooldown on trap explosions, no Multitrap and no rearm wording.

Before `dev` goes into Preview:

- [#2985](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2985) makes each Barrage repeat count as a whole attack. The buff applies to every attack while it is on, so the engine has to limit it to the attacks that Barrage empowers first. Otherwise bow builds are overrated.
- [#2951](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2951) and [#2970](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2970) turned the quest options into passive nodes. `engine_bridge.lua` (Medallion charm slot) and `campaign_boss_benchmark.py` still set the options, which would do nothing without an error.
- `AdditionalSkillLimit` in Preview and `SkillLimit` in official are the same limit. Keep one name.

Official took these on 24 December, so the merge brings them: [#2999](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2999), [#3046](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3046), [#2995](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2995), [#3020](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3020), [#3048](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3048), [#3044](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3044), [#3019](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3019), [#3011](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3011), [#2988](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2988), [#3049](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3049), and [#3047](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3047).

Still open and worth taking: [#3050](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3050), [#2572](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2572). [#2663](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2663) (Benevolence) does what the bridge already does. [#2696](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2696) moves many skills, so test it in a step of its own, together with [#2588](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2588), which replaces the closed [#3021](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3021). [#2846](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2846) (Impale) overlaps our Impale commits.

## Merge with official 1.0.1, 24 December 2026

Local branch `test/preview-1.0.1`, not pushed and not in use: Preview `41e35bb34` with official `dev` at `b949cfcb0` (24 December, release 0.28.0 and the 1.0.1 data). It holds every official commit up to there. Until it replaces Preview, the sections above describe Preview.

What won in a conflict: official's version for data exports, uniques and every place where official merged our own PR or the same fix, our version for features that official lacks. Dropped as doubled or outdated: `AdditionalSkillLimit` (now `SkillLimit`), our Unbound Avatar block, our rule for reserved Life with Chaos Inoculation (official [#2960](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2960)), the Pact options, older copies of support and skill maps such as Mark for Death, Infernal Legion and Elemental Confluence.

### Errors found in Preview

| Error | State |
|---|---|
| The merge `3cc5e3ecb` (16 December) dropped the part of [#2825](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2825) in `CalcSetup.lua`: the base limit of one Infernal Hound, Manifold Mastery, the Smith's rule for body armour, free runes of Cadigan's Forge | Fixed in the merged branch, still open in the Preview in use |
| The export `87e5135b3` dropped the duration of Blazing Critical | Same |
| Our rule for "Surpassing chance for Slam Skills you use yourself to cause an Aftershock" set only a value for display, so the slams of a Titan missed 16 to 20% | Same |

### Errors found in official

None has a PR yet. All three are fixed with a test in the merged branch.

| Error | Evidence | Commit |
|---|---|---|
| Magma Barrier and Fortifying Cry are switched off with any main hand weapon. [#2844](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2844) exports Buckler and Targe as their usable weapons, and `CalcActiveSkill.lua` compares the main hand with that list | A spear and a tower shield give "Main Hand weapon is not usable with this skill" | `d107af711` |
| Charged Staff adds no Lightning damage. Its map in `act_int.txt` still names `ModFlag.Staff`, quarterstaves have a flag of their own since #2844 | `LightningMaxBase` of Tempest Flurry falls by 15% | `d107af711` |
| Thunderstorm hits once in 500 seconds. The shared map of `lightning_storm_hit_prevention_duration_ms` from [#3010](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3010) has no `div = 1000` | `HitTime` 500 instead of 0.5 | `d107af711` |

Patch 1.0.1 renamed the damage stat of Multitrap to `support_multithrow_damage_+%_final`. Our mapping named the old one, so the 20% less damage was lost until it was renamed too. No other mapped stat of a skill was cut off like this.

### In the bridge

| Change | Why |
|---|---|
| Quest rewards are passives since #2951 and #2970. The bridge translates the old options, also for files that were saved before | Both versions of PoB give the same rewards |
| Barrage pays for the attacks it can empower: one for each cooldown of 2 seconds plus its share of the attack time (410% at level 20). Repeats for Frenzy Charges are left out, because they consume the charges | Official [#2985](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/2985) adds the repeats to every attack, twice the damage for a bow. Not for PoB2 as it is, an option for the share would be |
| Quarterstaves and the four kinds of shields keep the names Staff and Shield | The engine plans gear with these names |

No correction of the bridge applies twice. These now do nothing on the merged branch and can go once it replaces Preview: Exposure of 30% ([#3057](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/pull/3057)), the condition for Poisoned, the doubling of Perforate, Haemorrhage and Charged Slash inside the dual wield penalty. The trap limit is read from the game constants and is 7 there.

## Other people's PRs that Preview took early

Still open in the official project, so an update of Preview has to keep them: #2864, #2869, #2908, #2866, #2867, #2794, #2791, #2825, #2826, #2808, #2775, #2770, #2763. Closed there: #2756, #2828, #2773.
